"""Encrypted off-machine backups of the Director (database, objects, credential) and evals."""
import base64
from contextlib import closing
from datetime import datetime, timezone
import fcntl
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile

from _atomic_write import write_atomic
from _backup_s3 import BackupError, S3
from cs_director import installation_id, open_readonly, revision
from cs_pair import ADVERTISED_URL_GUIDANCE, RESTORED_URL, advertised_url
import _node_services as services

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ops/bin"))
from _cli_native import _credential_read

KEY = "backup-encryption-key"
ACCESS = "backup-s3-access-key"
SECRET = "backup-s3-secret-key"
STAMP = "%Y%m%dT%H%M%S.%fZ"
SUFFIX = ".tar.csenc"
STATUS = "backup-status.json"
DB = "director.sqlite"
OBJECTS = "objects"
CREDENTIAL = "local-credential"
MANIFEST = "manifest.json"
RESTORE_INFO = "restore.json"
SHA256 = re.compile(r"[0-9a-f]{64}")
COMPONENT = re.compile(r"[A-Za-z0-9._-]+")
OBJECT = re.compile(r"\d{8}T\d{6}\.\d{6}Z" + re.escape(SUFFIX))


def add_arguments(parser):
    actions = parser.add_subparsers(dest="action", required=True)
    init = actions.add_parser("init", help="create the recovery key and install the nightly schedule")
    init.add_argument("--no-load", action="store_true", help="write the schedule without loading it")
    run = actions.add_parser("run", help="snapshot, encrypt, upload, and prune backups")
    run.add_argument("--allow-missing-objects", action="store_true",
                     help="record missing referenced objects and create an incomplete backup")
    actions.add_parser("status", help="show the nightly backup result and the newest backup's contents (JSON)")
    restore = actions.add_parser("restore", help="restore a backup into a new or empty directory")
    restore.add_argument("object", help="latest, object basename, key, or s3:// URI")
    restore.add_argument("--to", type=Path, required=True)
    restore.add_argument("--allow-missing-objects", action="store_true",
                         help="restore with missing object references and list them in missing-objects.json")
    check = actions.add_parser("check-restore", allow_abbrev=False,
                               help="compare a recovery folder with the stopped Director before swapping")
    check.add_argument("directory", type=Path)
    check.add_argument("--accept-rollback", action="store_true",
                       help="accept lost changes and reactivation of devices revoked since the snapshot")


def read_json(path):
    try:
        value = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        raise BackupError(f"cannot read {path.name}") from None
    if not isinstance(value, dict):
        raise BackupError(f"invalid {path.name}")
    return value


def credential(root, name):
    try:
        home = root.parent.resolve()
        value, revision = _credential_read(home / root.name / "credentials" / name, trusted_directory=home)
        if revision[5] & 0o077:
            raise BackupError(f"credential {name} must be private (chmod 600)")
    except FileNotFoundError:
        raise BackupError(f"missing credential {name}") from None
    except (OSError, ValueError):
        raise BackupError(f"cannot read credential {name}") from None
    if not value.strip():
        raise BackupError(f"empty credential {name}")
    return value.strip()


def recovery_key(root):
    try:
        key = base64.b64decode(credential(root, KEY), validate=True)
    except ValueError:
        key = b""
    if len(key) != 32:
        raise BackupError(f"invalid credential {KEY} (expected a base64-encoded 32-byte key)")
    return key


def initialize(root, no_load):
    directory = root / "credentials"
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    if directory.is_symlink() or root.is_symlink():
        raise BackupError("credential store must be a local directory")
    try:
        fd = os.open(directory / KEY, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        recovery_key(root)
    else:
        with os.fdopen(fd, "wb") as stream:
            stream.write(base64.b64encode(secrets.token_bytes(32)) + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
    print(f"Save a copy of {directory / KEY} in your password manager. Without it the backups are unreadable.")
    if not no_load and not (services.CURRENT / "cs/scripts/cs").is_file():
        raise BackupError("install ContextStack before loading the nightly schedule (or use --no-load)")
    services.install_backup_schedule(no_load)
    print("Nightly backup at 03:00 local time" + (" (schedule files written)" if no_load else " installed") + ".")


def component(value):
    return isinstance(value, str) and COMPONENT.fullmatch(value) and value not in (".", "..")


def destination(root):
    config_dir = root / "config"
    config = read_json(config_dir / "backup.json")
    if not config:
        raise BackupError("configure endpoint, bucket and prefix in config/backup.json")
    if not isinstance(config.get("endpoint"), str) or not component(config.get("bucket")):
        raise BackupError("backup.json requires an endpoint and a valid bucket name")
    prefix = config.get("prefix")
    if not isinstance(prefix, str):
        raise BackupError("backup.json requires a prefix")
    parts = prefix.strip("/").split("/") if prefix.strip("/") else []
    if any(not component(part) for part in parts):
        raise BackupError("backup prefix components must use letters, digits, dots, underscores or hyphens")
    machine = config.get("machine") or read_json(config_dir / "install.json").get("node") or socket.gethostname()
    if not component(machine):
        raise BackupError("set a valid machine name in backup.json")
    access = credential(root, ACCESS)
    if not re.fullmatch(rb"[A-Za-z0-9_-]+", access):
        raise BackupError(f"invalid credential {ACCESS}")
    s3 = S3(config, access.decode("ascii"), credential(root, SECRET))
    return s3, "/".join([*parts, machine, ""])


def stamped(key, prefix):
    name = key.removeprefix(prefix)
    if key.startswith(prefix) and OBJECT.fullmatch(name):
        try:
            return datetime.strptime(name.removesuffix(SUFFIX), STAMP).date()
        except ValueError:
            pass
    return None


def objects(s3, prefix):
    return sorted({key for key in s3.list(prefix) if stamped(key, prefix)}, reverse=True)


def prune(s3, prefix, uploaded):
    keys = objects(s3, prefix)
    if uploaded not in keys:
        raise BackupError("uploaded backup is missing from the S3 listing")
    days, weeks, keep = set(), set(), set()
    for key in keys:
        day = stamped(key, prefix)
        week = day.isocalendar()[:2]
        if len(days) < 14 and day not in days:
            days.add(day)
            keep.add(key)
        if len(weeks) < 8 and week not in weeks:
            weeks.add(week)
            keep.add(key)
    if uploaded not in keep:
        raise BackupError("uploaded backup is older than retention permits; check the machine clock")
    for key in keys:
        if key not in keep:
            with s3.request("DELETE", key):
                pass
    return len(keep)


def snapshot(source, target):
    if not source.is_file():
        raise BackupError("Director database is missing")
    # SQLite may need to create WAL sidecars even for a read transaction on a stopped Director.
    with closing(sqlite3.connect(source.as_uri() + "?mode=rw", uri=True)) as live:
        live.execute("PRAGMA query_only=ON")
        # Pin the read view so a continuously writing WAL cannot restart the backup.
        live.execute("BEGIN")
        live.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        with closing(sqlite3.connect(target)) as copy:
            live.backup(copy, pages=256)
            copy.execute("PRAGMA journal_mode=DELETE")


def archive_evals(tar, evals):
    if not evals.is_symlink() and not evals.exists():
        return
    if evals.is_symlink() or not evals.is_dir():
        raise BackupError("evals must be a local directory")
    def walk_error(error):
        raise error

    for path, dirs, files, fd in os.fwalk(evals, onerror=walk_error, follow_symlinks=False):
        base = Path("evals") / Path(path).relative_to(evals)
        tar.addfile(directory_entry(base))
        for name in dirs:
            if not stat.S_ISDIR(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode):
                raise BackupError("unsupported evals entry: %s" % (base / name))
        for name in files:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise BackupError("unsupported evals entry: %s" % (base / name))
            source_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            with os.fdopen(source_fd, "rb") as stream:
                current = os.fstat(stream.fileno())
                if (not stat.S_ISREG(current.st_mode) or current.st_nlink != 1
                        or (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino)):
                    raise BackupError("evals changed while reading")
                entry = tarfile.TarInfo((base / name).as_posix())
                entry.size = current.st_size
                entry.mode = 0o600
                tar.addfile(entry, stream)


def directory_entry(base):
    entry = tarfile.TarInfo(base.as_posix())
    entry.type = tarfile.DIRTYPE
    entry.mode = 0o700
    return entry


def director_binary(root):
    binary = root / "current/bin/cs-director"
    if not binary.is_file():
        binary = Path(__file__).resolve().parents[2] / "target/release/cs-director"
    if not binary.is_file():
        raise BackupError("cs-director is unavailable (build or install the current release)")
    return binary


def crypto(root, mode, key, source, target):
    """Run source (a file, or a function writing to a stream) through the cipher into a private file."""
    binary = director_binary(root)
    with open(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as output:
        with subprocess.Popen([binary, "backup-crypto", mode], stdin=subprocess.PIPE,
                              stdout=output, stderr=subprocess.DEVNULL) as process:
            try:
                with process.stdin as pipe:
                    pipe.write(key)
                    if callable(source):
                        source(pipe)
                    else:
                        with source.open("rb") as stream:
                            shutil.copyfileobj(stream, pipe)
            except BrokenPipeError:
                pass
            if process.wait():
                raise BackupError("backup encryption failed" if mode == "encrypt"
                                  else "backup decryption failed (wrong key or damaged archive)")


def read_local_credential(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise BackupError("local-credential must be a regular file")
        return stream.read()


def local_objects(directory):
    """Yield (sha256, path) for every stored object; interrupted temporary writes are not objects."""
    if not directory.is_symlink() and not directory.exists():
        return
    if directory.is_symlink() or not directory.is_dir():
        raise BackupError("Director objects must be a local directory")
    for shard in sorted(directory.iterdir()):
        if shard.is_symlink():
            raise BackupError("unsupported Director objects entry: %s" % shard.name)
        if not shard.is_dir():
            continue
        for path in sorted(shard.iterdir()):
            if SHA256.fullmatch(path.name) and path.name[:2] == shard.name:
                if path.is_symlink() or not path.is_file():
                    raise BackupError("unsupported Director objects entry: %s" % path.name)
                yield path.name, path


def object_key_for(prefix, key, sha):
    # Keyed names hide content hashes, and a new recovery key never reuses unreadable uploads.
    return f"{prefix}{OBJECTS}/{hmac.digest(key, sha.encode(), 'sha256').hex()}.csenc"


def upload_objects(root, s3, prefix, key, found, work):
    """Upload the objects the target lacks; return {sha256: size} for all of them."""
    present = set(s3.list(f"{prefix}{OBJECTS}/")) if found else set()
    sizes = {}
    for sha, path in found:
        sizes[sha] = path.stat().st_size
        remote = object_key_for(prefix, key, sha)
        if remote in present:
            continue
        digest = hashlib.sha256()

        def feed(pipe):
            with path.open("rb") as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(block)
                    pipe.write(block)

        cipher = work / "object.csenc"
        crypto(root, "encrypt", key, feed, cipher)
        if digest.hexdigest() != sha:
            raise BackupError(f"Director object {sha} does not match its name")
        with cipher.open("rb") as body, s3.request("PUT", remote, body=body):
            pass
    return sizes


def add_bytes(tar, name, data):
    entry = tarfile.TarInfo(name)
    entry.size = len(data)
    entry.mode = 0o600
    tar.addfile(entry, io.BytesIO(data))


def row_counts(db):
    tables = db.execute("SELECT name FROM sqlite_schema WHERE type = 'table'")
    counts = {}
    for (name,) in tables:
        identifier = '"' + name.replace('"', '""') + '"'
        counts[name] = db.execute(f"SELECT COUNT(*) FROM {identifier}").fetchone()[0]
    return counts


def object_references(db, tables):
    # Older schemas may lack some tables. Bundle and envelope digests are not object keys.
    references = set()
    for table in ("run_files", "job_files", "conversation_files", "lead_objects"):
        if table in tables:
            for (sha,) in db.execute(f"SELECT sha256 FROM {table}"):
                if not isinstance(sha, str) or not SHA256.fullmatch(sha):
                    raise BackupError(f"invalid object reference in {table}")
                references.add(sha)
    return references


def check_objects(references, available, allow_missing):
    missing = sorted(references.difference(available))
    if missing:
        message = f"{len(missing)} missing Director object(s) referenced by the database: " + ", ".join(missing[:5])
        if not allow_missing:
            raise BackupError(message + ". Use --allow-missing-objects to accept incomplete data.")
        print("Warning: " + message, file=sys.stderr)
    return missing


def run_backup(root, state, db, allow_missing=False):
    key = recovery_key(root)
    s3, prefix = destination(root)
    with tempfile.TemporaryDirectory(prefix=".backup-", dir=state) as temporary:
        work = Path(temporary)
        taken = datetime.now(timezone.utc)
        snapshot(db, work / DB)
        with closing(sqlite3.connect(work / DB)) as copy:
            schema = copy.execute("PRAGMA user_version").fetchone()[0]
            counts = row_counts(copy)
            references = object_references(copy, counts)
        local = read_local_credential(db.parent / CREDENTIAL)
        # Listed after the snapshot, and uploaded before the archive that refers to them.
        found = list(local_objects(db.parent / OBJECTS))
        missing = check_objects(references, (sha for sha, _ in found), allow_missing)
        sizes = upload_objects(root, s3, prefix, key, found, work)
        manifest = {"schema_version": schema, "row_counts": counts, "objects": sizes, "credential": local is not None}
        if missing:
            manifest["missing_objects"] = missing

        def archive(pipe):
            # Streamed straight into the cipher: the credential is never staged in a plain-text file.
            with tarfile.open(fileobj=pipe, mode="w|") as tar:
                tar.add(work / DB, arcname=DB)
                archive_evals(tar, root / "evals")
                if local is not None:
                    add_bytes(tar, CREDENTIAL, local)
                add_bytes(tar, MANIFEST, json.dumps(manifest).encode())

        cipher = work / "snapshot.csenc"
        crypto(root, "encrypt", key, archive, cipher)
        now = datetime.now(timezone.utc)
        object_key = prefix + now.strftime(STAMP) + SUFFIX
        with cipher.open("rb") as body, s3.request("PUT", object_key, body=body):
            pass
        contents = {"taken_at": taken.isoformat(), "database": True, "database_bytes": (work / DB).stat().st_size,
                    "objects": len(sizes), "objects_bytes": sum(sizes.values()), "credential": local is not None}
        if missing:
            contents["missing_objects"] = len(missing)
        return {"last_success": now.isoformat(), "last_error": None, "last_error_at": None,
                "size_bytes": cipher.stat().st_size, "object_count": prune(s3, prefix, object_key),
                "object": f"s3://{s3.bucket}/{object_key}", "contents": contents}


def extract(archive, target):
    with tarfile.open(archive, "r:") as tar:
        for entry in tar:
            parts = entry.name.split("/")
            if (any(part in ("", ".", "..") for part in parts)
                    or (parts[0] != "evals" and entry.name not in (DB, CREDENTIAL, MANIFEST))
                    or (entry.name in ("evals", DB, CREDENTIAL, MANIFEST)
                        and entry.isdir() != (entry.name == "evals"))
                    or not (entry.isdir() or entry.isreg())):
                raise BackupError("invalid member in backup archive")
            path = target.joinpath(*parts)
            if entry.isdir():
                path.mkdir(mode=0o700, parents=True, exist_ok=True)
            else:
                path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as output, tar.extractfile(entry) as source:
                    shutil.copyfileobj(source, output)


def read_manifest(target):
    """The contents of a complete backup; None for an older database-and-evals archive."""
    path = target / MANIFEST
    if not path.exists():
        return None
    manifest = read_json(path)
    path.unlink()
    counts = manifest.get("row_counts")
    if counts is None:
        raise BackupError("backup manifest is missing row counts; create a new backup before restoring")
    if not isinstance(counts, dict) or any(type(count) is not int or count < 0 for count in counts.values()):
        raise BackupError("backup manifest has invalid row counts")
    sizes = manifest.get("objects")
    if (not isinstance(sizes, dict) or not all(SHA256.fullmatch(sha) for sha in sizes)
            or not isinstance(manifest.get("missing_objects", []), list)
            or not isinstance(manifest.get("schema_version"), int)
            or manifest.get("credential") is not (target / CREDENTIAL).is_file()):
        raise BackupError("backup contents do not match its manifest")
    return manifest


def check_database(root, path, manifest, allow_missing=False):
    missing = []
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as restored:
        if restored.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise BackupError("restored database failed SQLite integrity_check")
        if restored.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise BackupError("restored database failed SQLite foreign_key_check")
        schema = restored.execute("PRAGMA user_version").fetchone()[0]
        snapshot_revision = revision(restored)
        address = advertised_url(restored)
        actual = row_counts(restored)
        if manifest:
            expected = manifest["row_counts"]
            different = sorted(name for name in actual.keys() | expected.keys()
                               if actual.get(name) != expected.get(name))
            if different:
                raise BackupError("restored database row counts differ from the backup manifest for: " + ", ".join(different))
            # Recompute omissions from the snapshot, even if the writer didn't record them.
            missing = check_objects(object_references(restored, actual), manifest["objects"], allow_missing)
            if not allow_missing and manifest.get("missing_objects"):
                raise BackupError("missing objects differ from the backup manifest")
    if manifest and schema != manifest["schema_version"]:
        raise BackupError("restored database schema differs from the backup manifest")
    result = subprocess.run([director_binary(root), "--schema-version"], capture_output=True, text=True)
    supported = result.stdout.strip()
    if result.returncode or not supported.isdigit():
        raise BackupError("cannot read the schema version cs-director supports")
    if schema > int(supported):
        raise BackupError(f"restored database schema {schema} is newer than cs-director supports ({supported})")
    return schema, missing, address, snapshot_revision


def renew_owner_credential(root, target):
    # Older archives may predate the credentials table.
    with closing(sqlite3.connect(target / DB)) as restored, restored:
        if not restored.execute(
                "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'credentials'").fetchone():
            return False
        restored.execute("UPDATE credentials SET revoked_at = ? WHERE kind = 'local' AND revoked_at IS NULL",
                         (datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),))
    (target / CREDENTIAL).unlink(missing_ok=True)
    # The offline Director command uses the same owner bootstrap as serve.
    result = subprocess.run([director_binary(root), "installation", "--data-dir", target], capture_output=True)
    if result.returncode or not (target / CREDENTIAL).is_file():
        raise BackupError("cannot create a fresh local owner credential for the restored Director")
    return True


def download_objects(root, s3, prefix, key, sizes, target, work):
    for sha in sorted(sizes):
        shard = target / OBJECTS / sha[:2]
        shard.mkdir(mode=0o700, parents=True, exist_ok=True)
        s3.download(object_key_for(prefix, key, sha), work / "object.csenc")
        crypto(root, "decrypt", key, work / "object.csenc", shard / sha)
        digest = hashlib.sha256()
        with (shard / sha).open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        if digest.hexdigest() != sha:
            raise BackupError(f"restored object {sha} does not match its name")


def restore(root, db, requested, target, allow_missing=False):
    if target.is_symlink():
        raise BackupError("restore destination must be a new or empty directory")
    target = target.resolve()
    live = db.parent.resolve()
    # The installed data folder stays protected when CS_STATE_ROOT points elsewhere.
    if any(target.is_relative_to(folder) or folder.is_relative_to(target)
           for folder in (live, (root / "state/director").resolve())):
        raise BackupError("restore destination would overlap the live Director database")
    if target.exists() and (not target.is_dir() or any(target.iterdir())):
        raise BackupError("restore destination must be a new or empty directory")
    key = recovery_key(root)
    s3, prefix = destination(root)
    if requested == "latest":
        keys = objects(s3, prefix)
        if not keys:
            raise BackupError("no backups found for this machine")
        object_key = keys[0]
    else:
        object_key = requested.removeprefix(f"s3://{s3.bucket}/")
        if "/" not in object_key:
            object_key = prefix + object_key
        if not stamped(object_key, prefix):
            raise BackupError("object must be a backup under this machine's configured prefix")
    with tempfile.TemporaryDirectory(prefix=".restore-", dir=target.parent) as temporary:
        work = Path(temporary)
        s3.download(object_key, work / "snapshot.csenc")
        crypto(root, "decrypt", key, work / "snapshot.csenc", work / "snapshot.tar")
        extracted = work / "extracted"
        extracted.mkdir(mode=0o700)
        # Parent directories created along the way must be private too.
        previous = os.umask(0o077)
        try:
            extract(work / "snapshot.tar", extracted)
            manifest = read_manifest(extracted)
            schema, missing, address, snapshot_revision = check_database(root, extracted / DB, manifest, allow_missing)
            if manifest:
                download_objects(root, s3, prefix, key, manifest["objects"], extracted, work)
            if missing:
                (extracted / "missing-objects.json").write_text(json.dumps(missing) + "\n")
            renewed = renew_owner_credential(root, extracted)
            info = {"installation": installation_id(extracted), "revision": snapshot_revision,
                    "legacy": manifest is None}
            (extracted / RESTORE_INFO).write_text(json.dumps(info) + "\n")
            if address:
                write_atomic(extracted / RESTORED_URL, address, mode=0o600)
        finally:
            os.umask(previous)
        extracted.rename(target)
    print(f"Restored to {target}")
    checks = "integrity, foreign-key and row-count" if manifest is not None else "integrity and foreign-key"
    print(f"Database schema {schema}; {checks} checks passed.")
    if renewed:
        print("Created a fresh local owner credential and revoked the previous local tokens in the restored database.")
    if manifest is None:
        print("This older backup has no object archive. Its object completeness could not be verified.")
    else:
        print(f"Objects: {len(manifest['objects'])}.")
    if missing:
        print(f"Missing object hashes are listed in {target / 'missing-objects.json'}.")
    print(f"Snapshot revision {snapshot_revision}. Before moving any files, run 'cs stop director' if installed.")
    print("With the Director stopped, run this on the destination machine for swap-in instructions:")
    print(f"cs backup check-restore {shlex.quote(str(target))}")
    print(ADVERTISED_URL_GUIDANCE)


def check_restore(db, target, accept_rollback):
    target = target.resolve()
    live = db.parent.resolve()
    if target.is_relative_to(live) or live.is_relative_to(target):
        raise BackupError("recovery folder overlaps the live Director database")
    info = read_json(target / RESTORE_INFO)
    snapshot = info.get("revision")
    if ("installation" not in info or type(snapshot) is not int or snapshot < 0
            or type(info.get("legacy")) is not bool):
        raise BackupError("missing or invalid restore.json; restore the backup again")
    if not (target / DB).is_file() or installation_id(target) != info["installation"]:
        raise BackupError("recovery database missing or installation differs from restore.json")
    with closing(open_readonly(target / DB)) as connection:
        if revision(connection) != snapshot:
            raise BackupError("recovery database revision differs from restore.json; restore the backup again")
    start = "cs start director"
    try:
        db.lstat()
    except FileNotFoundError:
        pass  # Fresh host. Any other error must block cutover.
    else:
        if installation_id(live) != info["installation"]:
            raise BackupError("live and recovery databases belong to different Director installations")
        with closing(open_readonly(db)) as connection:
            current = revision(connection)
        if current > snapshot:
            gap = current - snapshot
            unit = "revision" if gap == 1 else "revisions"
            warning = (f"live revision {current} is {gap} {unit} ahead of snapshot revision {snapshot}. "
                       "Later work would be lost and devices revoked since the snapshot would be valid again.")
            start += " --accept-rollback"
            if not accept_rollback:
                raise BackupError(f"Refusing rollback: {warning} Re-run check-restore with --accept-rollback "
                                  f"for swap instructions. Start checks again and requires '{start}'.")
            print(f"Warning: rollback accepted: {warning}", file=sys.stderr)
    print("cs start director checks for rollback against the revision recorded at stop.")
    if info["legacy"]:
        print("Move the existing database and any")
        print(f"{DB}-wal and {DB}-shm sidecars out of {live}, then copy")
        print(f"{shlex.quote(str(target / DB))} to {shlex.quote(str(db))} with mode 0600.")
        if (target / RESTORED_URL).is_file():
            print(f"Copy {RESTORED_URL} alongside the database for cs doctor.")
        if (target / CREDENTIAL).is_file():
            print(f"Replace {shlex.quote(str(live / CREDENTIAL))} with the restored local credential (mode 0600).")
        print(f"Run '{start}' and copy the restored evals into your evals directory as needed.")
        return
    print("Keep the Director stopped. Move any restored evals/ into your evals directory,")
    print(f"move the existing {shlex.quote(str(live))} aside if present, move {shlex.quote(str(target))}")
    print(f"to that path, then run '{start}'.")


def report_error(error):
    if isinstance(error, BackupError):
        return str(error)
    if isinstance(error, sqlite3.Error):
        return f"SQLite backup or restore failed ({getattr(error, 'sqlite_errorname', 'SQLite error')})"
    if isinstance(error, OSError):
        return f"local backup or restore operation failed (errno {error.errno})"
    return "invalid backup configuration or archive"


ERRORS = (BackupError, OSError, ValueError, TypeError, sqlite3.Error, tarfile.TarError)


def run_with_status(root, state, db, status_path, allow_missing=False):
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (state / "backup.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise BackupError("a backup is already running") from None
        previous = read_json(status_path)
        try:
            result = run_backup(root, state, db, allow_missing)
        except ERRORS as error:
            previous.update(last_error=report_error(error), last_error_at=datetime.now(timezone.utc).isoformat())
            write_atomic(status_path, json.dumps(previous) + "\n", mode=0o600)
            raise
        write_atomic(status_path, json.dumps(result) + "\n", mode=0o600)
        print(result["object"])


def main(args, root):
    state = Path(os.environ.get("CS_STATE_ROOT") or root / "state").resolve()
    db = state / "director" / DB
    status_path = state / STATUS
    try:
        if args.action == "init":
            initialize(root, args.no_load)
        elif args.action == "status":
            status = dict.fromkeys(("last_success", "last_error", "last_error_at", "size_bytes", "object_count", "object",
                                    "contents"))
            status.update(read_json(status_path))
            print(json.dumps(status, indent=2))
        elif args.action == "restore":
            restore(root, db, args.object, args.to, args.allow_missing_objects)
        elif args.action == "check-restore":
            check_restore(db, args.directory, args.accept_rollback)
        else:
            run_with_status(root, state, db, status_path, args.allow_missing_objects)
    except ERRORS as error:
        print("cs backup: " + report_error(error), file=sys.stderr)
        return 1
    except services.Refused as error:
        print("cs backup: " + str(error), file=sys.stderr)
        return 1
    return 0
