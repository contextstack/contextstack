"""cs pair: pair a desktop app, phone or another command line with the Director.

`cs pair NAME` asks the Director this machine is configured for (local or remote) for a
one-time pairing code and app link (`POST /api/v1/client/pairings`). `cs pair --accept CODE`
redeems such a code on a machine away from the Director host and saves this command line's
own credential, so later `cs pair NAME` runs work from there. Codes are printed, never
stored; tokens are stored owner-only and never printed. Stdlib only; loaded by scripts/cs.
"""
import argparse
import ipaddress
import json
import os
import plistlib
import re
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

DEFAULT_URL = "http://127.0.0.1:8780"
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}\Z")


def add_arguments(parser):
    parser.add_argument("name", nargs="?", metavar="NAME", help="a name for the device being paired")
    parser.add_argument("--accept", metavar="CODE",
                        help="redeem a pairing code and save this command line's credential")
    parser.add_argument("--director", help="Director URL (default: the one this machine is configured for)")
    parser.add_argument("--credential-file",
                        help="your credential (default: the host credential, or the one --accept saved)")
    parser.add_argument("--url", help="Director address the new device should use, when it differs")
    parser.add_argument("--json", action="store_true", help="emit JSON")


def read_record(path):
    try:
        record = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return record if isinstance(record, dict) else {}


def _origin(url, flag):
    if any(c.isspace() or ord(c) < 32 for c in url.strip()):
        raise ValueError(f"{flag}: Director URL contains whitespace or control characters")
    parts = urllib.parse.urlsplit(url.strip())
    try:
        parts.port  # raises on a malformed port
    except ValueError:
        parts = urllib.parse.urlsplit("")
    if parts.scheme not in ("http", "https") or not parts.hostname or "@" in parts.netloc \
            or parts.path not in ("", "/") or parts.query or parts.fragment:
        raise ValueError("%s needs an http or https address such as https://director.example.ts.net" % flag)
    host = parts.hostname
    port = parts.port
    if ":" in host:
        host = f"[{host}]"
    if port is not None and port != (443 if parts.scheme == "https" else 80):
        host += f":{port}"
    return f"{parts.scheme}://{host}"


def _host(url):
    return urllib.parse.urlsplit(url).hostname or ""


def _loopback(url):
    host = _host(url)
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _wildcard(url):
    return _host(url) in ("0.0.0.0", "::")


def warn_plain_http(url):
    host = _host(url)
    if urllib.parse.urlsplit(url).scheme != "http" or _loopback(url) or host.rstrip(".").endswith(".ts.net"):
        return
    try:
        if ipaddress.ip_address(host) in ipaddress.ip_network("100.64.0.0/10"):
            return
    except ValueError:
        pass
    print(f"Warning: {url} uses plain HTTP. Use HTTPS to protect Director credentials in transit.", file=sys.stderr)


def local_listen(cs):
    """URLs the Director installed on this machine listens on; empty when it runs elsewhere."""
    record = cs.read_json(cs.CONFIG / "install.json", {}) or {}
    _, plist = cs.load_plist(cs.DIRECTOR)
    return listen_urls(record, plist)


def listen_urls(record, plist):
    addresses = record.get("director_rs_listen") or []
    if isinstance(addresses, str):
        addresses = [addresses]
    args = [str(a) for a in (plist or {}).get("ProgramArguments") or []]
    addresses = addresses or [args[i + 1] for i, a in enumerate(args[:-1]) if a == "--listen"]
    if not addresses and (record.get("serve_director_rs") or plist):
        addresses = [DEFAULT_URL.split("//", 1)[1]]
    scheme = "https" if "--tls-cert" in args else "http"
    return ["%s://%s" % (scheme, a) for a in addresses]


def data_dir(cs):
    """The Director's data dir: the service's --data-dir, else the install's state/director."""
    _, plist = cs.load_plist(cs.DIRECTOR)
    args = [str(a) for a in (plist or {}).get("ProgramArguments") or []]
    found = [args[i + 1] for i, a in enumerate(args[:-1]) if a == "--data-dir"]
    return Path(found[0] if found else cs.ROOT / "state/director")


def local_owner_matches(url, listen):
    def endpoint(origin):
        parts = urllib.parse.urlsplit(origin)
        host = "127.0.0.1" if parts.hostname == "localhost" else ipaddress.ip_address(parts.hostname).compressed
        return parts.scheme, host, parts.port or (443 if parts.scheme == "https" else 80)

    return _loopback(url) and any(_loopback(address) and endpoint(address) == endpoint(url)
                                  for address in listen)


def client_token(root, url, explicit=None, *, config=None, state=None, listen=None):
    """Read a token for this origin. Paired tokens and their origins are saved together."""
    config = config or root / "config"
    state = state or root / "state"
    url = _origin(url, "--director")
    install = read_record(config / "install.json")
    serves_director = install.get("serve_director_rs")
    if listen is None and serves_director:
        agent = Path.home() / "Library/LaunchAgents/com.contextstack.director-rs.plist"
        try:
            plist = plistlib.loads(agent.read_bytes())
        except (OSError, ValueError, plistlib.InvalidFileException):
            plist = None
        listen = listen_urls(install, plist)
    local = serves_director and local_owner_matches(url, listen)
    owner = state / "director/local-credential"
    paired = config / "client-credential.json"
    path = Path(explicit).resolve() if explicit else paired

    def checked(token):
        if isinstance(token, str) and token.startswith("csl_") and not _loopback(url):
            raise ValueError(f"this is a local owner credential; pair this machine: cs pair --accept CODE --director {url}")
        return token

    if ((not explicit or path == owner.resolve()) and (local or explicit or not paired.is_file())
            and owner.is_file()):
        token = checked(owner.read_text().strip())
        if local and token:
            return token
    if path.name == "lead-credential":
        token = checked(path.read_text().strip())
        meta = config / "hosted-lead.json" if path.parent == config.resolve() else path.with_name("meta.json")
        bound = read_record(meta).get("director")
        if not bound or _origin(bound, "lead credential") != url:
            raise ValueError(f"hosted lead credential is not bound to {url}")
        if token.startswith("cslead_"):
            return token
        raise ValueError(f"invalid hosted lead credential for {url}")
    if explicit and path.is_file():
        token = checked(path.read_text().strip())
        if token and not token.startswith("{") and path not in (owner.resolve(), paired.resolve()):
            return token
    saved = read_record(paired if path.name in (owner.name, "client-credential") else path)
    token = checked(saved.get("token"))
    if saved.get("director") == url and isinstance(token, str) and token:
        return token
    detail = (f"saved client credential belongs to {saved['director']}, not {url}; "
              if saved.get("director") and saved["director"] != url else f"no credential for {url}; ")
    raise ValueError(f"{detail}pair this machine: cs pair --accept CODE --director {url}")


def resolve(cs, args):
    """(Director URL, credential token) for this run. The host credential never leaves for another address."""
    record = cs.read_json(cs.CONFIG / "install.json", {}) or {}
    saved = read_record(cs.CONFIG / "client-credential.json")
    listen = local_listen(cs)
    local = next((u for u in listen if _loopback(u)), listen[0] if listen else None)
    url = args.director or record.get("director") or local or saved.get("director")
    if not url:
        raise cs.Stop("cs pair: no Director is configured on this machine. Run cs init, or pass --director URL.")
    url = _origin(url, "--director")
    try:
        return url, client_token(cs.ROOT, url, args.credential_file, config=cs.CONFIG, listen=listen)
    except (OSError, ValueError) as error:
        raise cs.Stop(str(error)) from None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # a redirect must never carry a credential or code elsewhere


def director_opener(url):
    handlers = [_NoRedirect()]
    if _loopback(url):
        handlers.append(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(*handlers)


def post(cs, url, path, body, headers):
    request = urllib.request.Request(url + path, data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json", **headers})
    try:
        with director_opener(url).open(request, timeout=30) as response:
            answer = json.load(response)
    except urllib.error.HTTPError as error:
        try:
            doc = json.load(error)
            detail = " ".join(str(doc[k]) for k in ("error", "detail") if doc.get(k))
        except (ValueError, OSError, TypeError, AttributeError):
            detail = ""
        raise cs.Stop("cs pair: the Director at %s refused (HTTP %d %s)" % (url, error.code, detail))
    except (OSError, ValueError) as error:
        raise cs.Stop("cs pair: the Director at %s does not answer: %s. Check cs status."
                      % (url, getattr(error, "reason", error)))
    if not isinstance(answer, dict):
        raise cs.Stop("cs pair: the Director at %s sent an unexpected answer" % url)
    return answer


def issue(cs, args):
    """Ask the Director for a one-time code; returns {name, code, expires_at, link, director}."""
    url, token = resolve(cs, args)
    warn_plain_http(url)
    reachable = [u for u in local_listen(cs) if not _loopback(u) and not _wildcard(u)]
    if args.url:
        device_url = _origin(args.url, "--url")
    elif _loopback(url) and reachable:
        device_url = reachable[0]
    else:
        device_url = url
    answer = post(cs, url, "/api/v1/client/pairings", {"name": args.name}, {
        "Authorization": "Bearer " + token, "Idempotency-Key": str(uuid.uuid4()),
        "X-ContextStack-Invite-Origin": device_url})
    if not answer.get("code") or not answer.get("link"):
        raise cs.Stop("cs pair: the Director at %s sent no pairing code" % url)
    # The Director's advertised URL, when set, wins over the address requested here.
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(answer["link"]).query)
    answer["director"] = (query.get("url") or [device_url])[0]
    if args.url and answer["director"] != device_url:
        print("cs pair: the Director's advertised address overrides --url", file=sys.stderr)
    return answer


def show(answer, say):
    say("Pairing code for %s: %s" % (answer["name"], answer["code"]))
    say("Director address: %s" % answer["director"])
    say("App link: %s" % answer["link"])
    say("Works once, until %s." % answer.get("expires_at"))
    if _loopback(answer["director"]):
        say("That address only works on the Director host. For another device, serve the Director on a "
            "reachable address or pass --url ADDRESS.")


def save(path, text):
    """Replace path atomically with an owner-only file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".client-credential.", dir=str(path.parent))  # mode 0600
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(text)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def accept(cs, args):
    record = cs.read_json(cs.CONFIG / "install.json", {}) or {}
    url = args.director or record.get("director")
    if not url:
        raise cs.Stop("cs pair: pass --director URL with --accept", 2)
    url = _origin(url, "--director")
    warn_plain_http(url)
    record_path = cs.CONFIG / "client-credential.json"
    # Prove the destination is writable before spending the one-time code.
    probe = record_path.with_name("client-credential.check")
    try:
        save(probe, "")
        probe.unlink()
    except OSError as error:
        raise cs.Stop("cs pair: cannot write under %s: %s" % (cs.CONFIG, error.strerror))
    answer = post(cs, url, "/api/v1/pair", {"code": args.accept}, {})
    if not answer.get("token"):
        raise cs.Stop("cs pair: the Director at %s sent no credential" % url)
    installation = answer.get("installation")
    if not installation:
        from cs_director import probe as probe_director

        installation = probe_director(url).get("installation")
    save(record_path, json.dumps({"director": url, "token": answer["token"], "name": answer.get("name"),
                                  "credential_id": answer.get("credential_id"),
                                  "installation": installation}) + "\n")
    if args.json:
        print(json.dumps({"director": url, "name": answer.get("name"), "credential_file": str(record_path)}))
    else:
        print("This command line is paired with %s as %s." % (url, answer.get("name")))
        print("Credential saved to %s" % record_path)
        print("Use it with: cs mcp --director %s" % url)
    return 0


def run(args, cs):
    try:
        if bool(args.name) == bool(args.accept):
            raise cs.Stop("usage: cs pair NAME | cs pair --accept CODE --director URL", 2)
        if args.accept:
            return accept(cs, args)
        if not NAME.match(args.name):
            raise cs.Stop("cs pair: NAME may use letters, digits, dot, underscore and hyphen (100 at most)", 2)
        answer = issue(cs, args)
    except ValueError as error:
        raise cs.Stop("cs pair: %s" % error, 2)
    if args.json:
        print(json.dumps(answer, indent=2, sort_keys=True))
    else:
        show(answer, print)
        print("In the desktop or phone app, add a Director with this link, or the address and code.")
    return 0
