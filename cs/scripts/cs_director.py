"""Director connectivity and endpoint configuration."""
import json
import re
import sqlite3
import sys
from contextlib import closing
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request

from _atomic_write import write_atomic
from cs_pair import _loopback, _origin, advertised_url, data_dir, director_opener, read_record, warn_plain_http


def open_readonly(db):
    # Avoid creating sidecars for a stopped Director. Read live WAL entries when present.
    mode = "mode=ro" if db.with_name(db.name + "-wal").exists() else "mode=ro&immutable=1"
    return sqlite3.connect(f"{db.absolute().as_uri()}?{mode}", uri=True, timeout=2)


def revision(connection):
    # store.rs assigns changes.seq across all orgs, including credential_revoked in access.rs.
    if not connection.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='changes'").fetchone():
        return 0  # Archives predating the change log.
    return connection.execute("SELECT COALESCE(MAX(seq), 0) FROM changes").fetchone()[0]


def database_position(directory, *, include_revision=True):
    """Read identity and revision from the same SQLite snapshot, including committed WAL entries."""
    db = directory / "director.sqlite"
    try:
        try:
            db.lstat()
        except FileNotFoundError:
            return None
        with closing(open_readonly(db)) as connection:
            connection.execute("BEGIN")
            if not any(column[1].lower() == "key" for column in connection.execute("PRAGMA table_info(meta)")):
                return None
            row = connection.execute("SELECT value FROM meta WHERE key = 'installation'").fetchone()
            if row:
                position = {"installation": str(row[0])}
                if include_revision:
                    position["revision"] = revision(connection)
                return position
    except (OSError, sqlite3.Error) as error:
        raise OSError(f"Cannot read Director database {db}: {error}") from error


def rollback_warning(directory, record):
    stopped = record.get("director_stop_position")
    if not stopped:
        return
    current = database_position(directory)
    if not current or current["installation"] != stopped["installation"]:
        return
    gap = stopped["revision"] - current["revision"]
    if gap > 0:
        unit = "revision" if gap == 1 else "revisions"
        return (f"Director database revision {current['revision']} is {gap} {unit} behind "
                f"the stopped revision {stopped['revision']}. Later work would be lost and devices revoked "
                "since the snapshot would be valid again.")


def installation_id(data_dir):
    """The installation ID from the Director's database, opened read-only; None before its first start."""
    position = database_position(data_dir, include_revision=False)
    return position["installation"] if position else None


def installation_error(directory, expected):
    try:
        actual = installation_id(directory)
    except OSError as error:
        return str(error)
    if expected and actual != expected:
        found = f"installation {actual}" if actual else "no readable installation ID"
        return (f"Expected Director installation {expected}, found {found} in {directory}/director.sqlite. "
                "Restore the matching backup before starting. For a separate Director, initialize its "
                "database with cs-director node register and activate with --installation NEW_ID.")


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
                if data.get("installation") and data["installation"] != installation:
                    raise cs.Stop(f"Saved Director installation in {path} does not match {url}")
            if target.get(key) != url:
                target[key] = url
                changes[path.resolve()] = old, (json.dumps(data, indent=2) + "\n").encode()
        env_path, env = cs.client_web_env()
        settings = env.get("CLIENT_WEB_SETTINGS") or (
            Path(env.get("LARAVEL_STORAGE_PATH") or cs.ROOT / "state/client-web")
            / "app/private/client-web/connection.json")
        settings = Path(settings)
        leads = [cs.CONFIG / "hosted-lead.json", *sorted(sessions_dir(cs.ROOT).glob("*/meta.json"))]
        paired = cs.CONFIG / "client-credential.json"
        records = [(paired, "director"),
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
            saved = record.get("installation")
            if (path == paired or record[key] == url) and saved and saved != installation:
                raise cs.Stop(f"Saved Director installation in {path} does not match {url}")
            if path in leads and not saved:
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
            elif record[key] == url and saved == installation:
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
        # Each tick reads node.env and policy/spool.json at startup.
        labels = [services.LISTEN_LABEL]
        if web_bound and env_url:
            labels.append(services.CLIENT_WEB_LABEL)
        restart_failed = False
        for label in labels:
            try:
                if services.our_agent(backend.path(label)):
                    backend.restart_if_loaded(label)
            except (services.Refused, OSError) as error:
                restart_failed = True
                print(f"warning: could not restart {label}: {error}", file=sys.stderr)
    for path in changes:
        print(f"Updated {path}")
    for path in skipped_leads:
        print(f"Skipped {path}: could not verify it belongs to the Director installation at {url}")
    if not changes:
        print(f"Director URL already set to {url}")
    if needs_pairing:
        print(f"pair again: cs pair --accept CODE --director {url}")
    offer_retirement(cs, read_record(cs.CONFIG / "install.json"), url)
    if restart_failed:
        raise cs.Stop(f"Retry cs director set-url {url}")


def offer_retirement(cs, install, url):
    if (url and not _loopback(url) and not install.get("serve_director_rs")
            and (data_dir(cs) / "local-credential").is_file()):
        print("On this old host run cs director retire-local-owner to remove its local credential file.")


def confirm_advertised_url(cs):
    cs.need_install()
    _, service = cs.service_config(cs.DIRECTOR)
    marker = cs.restored_url_marker(service)
    if not marker.is_file():
        return
    try:
        with closing(open_readonly(marker.parent / "director.sqlite")) as connection:
            address = advertised_url(connection)
    except sqlite3.Error as error:
        raise ValueError(f"cannot read the advertised URL: {error}") from error
    marker.unlink()
    if address:
        print(f"Confirmed Director advertised URL: {address}")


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
