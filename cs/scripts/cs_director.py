"""Director connectivity and endpoint configuration."""
import json
import re
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request

from _atomic_write import write_atomic
from cs_pair import _loopback, _origin, data_dir, director_opener, read_record, warn_plain_http


def probe(url, token=None, expected_installation=None):
    result = {"url": url, "reachable": False, "http": 0}
    opener = director_opener(url)

    def get(token):
        headers = {"Authorization": "Bearer " + token} if token else {}
        request = Request(url.rstrip("/") + "/api/v1/nodes/me/status", headers=headers)
        try:
            response = opener.open(request, timeout=3)
        except HTTPError as error:
            response = error
        with response:
            installation = response.headers.get("ContextStack-Installation")
            try:
                body = json.loads(response.read(65536))
            except ValueError:
                body = {}
            return response.code, installation, body if isinstance(body, dict) else {}

    try:
        code, installation, body = get(None)
        result.update(http=code, reachable=bool(installation) and code in (200, 401))
        if result["reachable"]:
            result["installation"] = installation
            result.update({key: body[key] for key in ("version", "schema_version") if key in body})
            if expected_installation and installation != expected_installation:
                result["installation_mismatch"] = expected_installation
            elif token and code == 200:
                status, authenticated_installation, identity = get(token)
                if status == 200 and authenticated_installation == installation and "last_seen_at" in identity:
                    result["last_seen_at"] = identity.get("last_seen_at")
    except (OSError, HTTPException, ValueError):
        pass
    return result


def summary(result):
    fields = ["reachable" if result["reachable"] else "unreachable"]
    if result.get("installation_mismatch"):
        fields.append(f"installation mismatch (expected {result['installation_mismatch']}, got {result['installation']})")
    for key, label in (("version", "version"), ("schema_version", "schema")):
        if result.get(key) is not None:
            fields.append(f"{label} {result[key]}")
    seen = result.get("last_seen_at") or ("never" if "last_seen_at" in result else "unavailable")
    fields.append(f"node last seen {seen}")
    return ", ".join(fields)


def _wake_installation(sessions, path, record):
    from _lead_wake import read_wake_installation

    if path.name == "hosted-lead.json":
        cid = record.get("conversation_id")
        if not isinstance(cid, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", cid):
            return None
        session = sessions / cid
    else:
        session = path.parent
    return read_wake_installation(session)


def set_url(cs, raw):
    try:
        url = _origin(raw, "cs director set-url")
    except ValueError as error:
        raise cs.Stop(str(error)) from None
    warn_plain_http(url)
    connection = probe(url)
    if not connection["reachable"]:
        raise cs.Stop(f"Director API unreachable at {url}")

    from _node_layout import install_lock
    from cs_lead import sessions_dir

    with install_lock("cs director set-url"):
        spool = cs.CONFIG / "policy/spool.json"
        paths = [cs.CONFIG / "install.json", spool]
        changes = {}
        existing = [path for path in paths if path.is_file()]
        if not existing:
            raise cs.Stop("No Director configuration found on this machine")
        needs_pairing = False
        installation = connection["installation"]
        receiver_url = receiver_installation = None
        for path in existing:
            old = path.read_bytes()
            data = json.loads(old)
            if not isinstance(data, dict):
                raise cs.Stop(f"Expected a JSON object in {path}")
            if path.name == "spool.json":
                target = data.get("receiver")
                if not isinstance(target, dict) or target.get("kind") != "director":
                    continue
                key = "url"
                receiver_installation = target.get("installation")
                try:
                    receiver_url = _origin(target.get(key), "node receiver")
                except (AttributeError, ValueError):
                    receiver_url = None
                if ((receiver_installation or receiver_url != url)
                        and receiver_installation != installation):
                    raise cs.Stop(f"Node credential does not belong to the Director at {url}. "
                                  "Register the node with that Director and install its node credential.")
            else:
                target, key = data, "director"
            if target.get(key) != url:
                target[key] = url
                changes[path.resolve()] = old, (json.dumps(data, indent=2) + "\n").encode()
        env_path, env = cs.client_web_env()
        settings = env.get("CLIENT_WEB_SETTINGS") or (
            Path(env.get("LARAVEL_STORAGE_PATH") or cs.ROOT / "state/client-web")
            / "app/private/client-web/connection.json")
        settings = Path(settings)
        leads = [cs.CONFIG / "hosted-lead.json", *sorted(sessions_dir(cs.ROOT).glob("*/meta.json"))]
        records = [(cs.CONFIG / "client-credential.json", "director"),
                   *((path, "director") for path in leads), (settings, "url")]
        verified = {url: installation}
        skipped_leads = []
        web = {}
        for path, key in records:
            try:
                old = path.read_bytes()
                record = json.loads(old)
            except (OSError, ValueError):
                continue
            if not isinstance(record, dict):
                continue
            if path == settings:
                web = record.copy()
            if not record.get(key):
                continue
            if path in leads and not record.get("installation"):
                try:
                    old_url = _origin(record[key], "hosted lead")
                except (AttributeError, ValueError):
                    old_url = None
                proof = _wake_installation(sessions_dir(cs.ROOT), path, record)
                if not proof and old_url == receiver_url:
                    proof = receiver_installation
                if not proof and old_url:
                    if old_url not in verified:
                        verified[old_url] = probe(old_url).get("installation")
                    proof = verified[old_url]
                if not old_url or proof != installation:
                    skipped_leads.append(path)
                    needs_pairing = True
                    continue
                record["installation"] = installation
            elif record[key] == url:
                continue
            if record.get("installation") != installation or (path == settings and record.get("mode") != "device"):
                if path in leads:
                    skipped_leads.append(path)
                needs_pairing = True
                continue
            record[key] = url
            changes[path.resolve()] = old, (json.dumps(record, indent=2) + "\n").encode()
        env_url = env.get("DIRECTOR_URL")
        web_bound = (web.get("mode") == "device" and web.get("installation") == installation
                     and web.get("url") in (env_url, url))
        if env_url and env_url != url:
            if web_bound:
                old = env_path.read_bytes()
                new = re.sub(rb"(?m)^[ \t]*DIRECTOR_URL=[^\r\n]*", lambda _: b"DIRECTOR_URL=" + url.encode(), old)
                # Forgetting the device must never send the old host's local token to the new URL.
                if "DIRECTOR_LOCAL_CREDENTIAL" in env:
                    new = re.sub(rb"(?m)^[ \t]*DIRECTOR_LOCAL_CREDENTIAL=[^\r\n]*",
                                 b'DIRECTOR_LOCAL_CREDENTIAL=""', new)
                else:
                    new = new.rstrip(b"\r\n") + b'\nDIRECTOR_LOCAL_CREDENTIAL=""\n'
                changes[env_path.resolve()] = old, new
            else:
                needs_pairing = True
        # Keep the old receiver as proof for legacy leads until all other writes finish.
        spool = spool.resolve()
        if spool in changes:
            changes[spool] = changes.pop(spool)
        written = []
        try:
            for path, (old, new) in changes.items():
                if path.read_bytes() != old:
                    raise OSError(f"{path} changed during the Director update; retry set-url")
                written.append(path)
                write_atomic(path, new)
        except OSError:
            for path in reversed(written):
                old, new = changes[path]
                if path.read_bytes() == new:
                    write_atomic(path, old)
            raise
        services = cs.service_module()
        backend = cs.service_backend()
        # Also retry restarts if a previous invocation wrote the URL before a service manager error.
        labels = [services.LISTEN_LABEL, services.NODE_LABEL]
        if web_bound and env_url:
            labels.append(services.CLIENT_WEB_LABEL)
        for label in labels:
            if services.our_agent(backend.path(label)):
                backend.restart_if_loaded(label)
    for path in changes:
        print(f"Updated {path}")
    for path in skipped_leads:
        print(f"Skipped {path}: could not verify it belongs to the Director installation at {url}")
    if not changes:
        print(f"Director URL already set to {url}")
    if needs_pairing:
        print(f"pair again: cs pair --accept CODE --director {url}")
    offer_retirement(cs, read_record(cs.CONFIG / "install.json"), url)


def offer_retirement(cs, install, url):
    if (url and not _loopback(url) and not install.get("serve_director_rs")
            and (data_dir(cs) / "local-credential").is_file()):
        print("On this old host run cs director retire-local-owner to remove its local credential file.")


def retire_local_owner(cs):
    from _node_layout import install_lock

    with install_lock("cs director retire-local-owner"):
        install = read_record(cs.CONFIG / "install.json")
        services = cs.service_module()
        if install.get("serve_director_rs") or services.our_agent(cs.service_backend().path(services.DIRECTOR_RS_LABEL)):
            raise cs.Stop("Stop serving the Director with --no-serve-director-rs before retiring its owner credential.")
        owner = data_dir(cs) / "local-credential"
        if not owner.is_file():
            print("No local owner credential to retire.")
            return
        owner.unlink()
        print(f"Removed {owner}. The old token no longer works on the new Director after a backup restore.")


def credential_mismatch(config, url):
    saved_url = read_record(config / "client-credential.json").get("director")
    if saved_url and saved_url != _origin(url, "--director"):
        return f"saved client credential belongs to {saved_url}"
    return None
