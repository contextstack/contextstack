#!/usr/bin/env python3
"""Child-lane wake-ups for the hosted lead session host (Design.HostedLead §3).

Demanded-by: Design.HostedLead 2026-11-11 lane 6.

Holds a long-lived Client API events stream, refetches watched jobs on reconnect
(CLIENT-API §8), nudges the live CLI session, waits for the reply, and records it on the
Director as ``POST conversations/{id}/wake-turns``: a done turn with ``origin: wake``, an
empty message, the follow-up as ``reply`` and ``detail: {nudge, jobs}``. Nothing reaches the
person until that post succeeds. Once the nudge is sent it is never re-sent, even when the
reply cannot be recorded (that failure goes to the serve log), so a Director outage cannot
loop the lead.
"""
from __future__ import annotations

import hashlib
import uuid
import json
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from http.client import HTTPException
from pathlib import Path
from typing import Callable

from _director_client import INSTALLATION, INSTALLATION_HEADER
from _estate_io import write_atomic
from _job_reason import redact
from _lead_socket import report_lead_watch

ENDED = ("done", "error")
OTHER_LANES_FETCH_LIMIT = 20
OTHER_LANES_DISPLAY_CAP = 20
DEFAULT_STALL_S = 180.0
DEFAULT_BATCH_S = 0.2
DEFAULT_WAKE_REPLY_S = 600.0
STREAM_POLL_S = 1.0
STREAM_DEAD_S = 45.0
STREAM_RETRY_S = 0.5
STREAM_RETRY_MAX_S = 4.0
WATCHES_FILE = "watched-jobs.json"
INSTALLATION_FILE = "wake-installation"
UNAVAILABLE_NOTICE_CAP = 10
WAKE_SPOOL_DIR = "wake-reply-spool"
WAKE_SPOOL_MAX_AGE_S = 24 * 3600.0
WAKE_SPOOL_BACKOFF_S = 1.0
WAKE_SPOOL_BACKOFF_MAX_S = 60.0


class _WakeStreamSocket:
    """Poll below the socket file so idle reads preserve HTTP and SSE framing."""

    def __init__(self, sock, tick: Callable[[], None]):
        self._sock = sock
        self._tick = tick
        self._last_bytes = time.monotonic()
        sock.settimeout(STREAM_POLL_S)

    def __getattr__(self, name):
        return getattr(self._sock, name)

    def recv_into(self, buffer):
        while True:
            self._tick()
            try:
                count = self._sock.recv_into(buffer)
            except socket.timeout:
                # SocketIO permanently marks itself timed out if this escapes.
                if time.monotonic() - self._last_bytes >= STREAM_DEAD_S:
                    raise
                continue
            if count:
                self._last_bytes = time.monotonic()
            return count


def read_wake_installation(session: Path) -> str | None:
    try:
        value = (session / INSTALLATION_FILE).read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return None
    return value if INSTALLATION.fullmatch(value) else None


def resolve_director_url(meta: dict | None) -> str | None:
    """Read the origin already associated with the conversation's credential."""
    return str((meta or {}).get("director") or "").strip().rstrip("/") or None


def nudge_jobs(nudge: str) -> list[str]:
    """Job ids named by a (possibly batched) nudge, in order, once each."""
    seen: list[str] = []
    for found in re.findall(r"\bjob (\S+) ended:", nudge):
        if found not in seen:
            seen.append(found)
    return seen


def format_nudge(job: dict, *, lane: str | None = None) -> str:
    job_id = str(job.get("job_id") or job.get("id") or "?")
    state = str(job.get("state") or "?")
    check = job.get("check") if isinstance(job.get("check"), dict) else {}
    verdict = str(job.get("verdict") or check.get("verdict") or "—")
    lane_s = str(lane or (job.get("meta") or {}).get("lane") or "?")
    text = "Lane %s job %s ended: %s, verdict %s" % (lane_s, job_id, state, verdict)
    err = str(job.get("error") or "").strip()
    if err:
        text += ", error %s" % err
    return text


def _lane_name(job: dict, intent: dict | None) -> str:
    job_meta = job.get("meta") if isinstance(job.get("meta"), dict) else {}
    intent_meta = (intent or {}).get("meta") if isinstance((intent or {}).get("meta"), dict) else {}
    return str(job_meta.get("lane") or intent_meta.get("lane") or "?")


def _job_verdict(job: dict) -> str:
    check = job.get("check") if isinstance(job.get("check"), dict) else {}
    return str(job.get("verdict") or check.get("verdict") or "—")


def _job_error_brief(job: dict) -> str:
    err = job.get("error")
    if isinstance(err, dict):
        text = str(err.get("detail") or err.get("code") or err.get("stop") or "").strip()
    else:
        text = str(err or "").strip()
    if not text:
        return "—"
    tokens = text.replace(",", " ").split()
    return tokens[0] if tokens else text[:40]


def format_lane_status(job: dict, intent: dict | None = None) -> str:
    lane = _lane_name(job, intent)
    state = str(job.get("state") or "?")
    if state == "done":
        return "%s done (%s)" % (lane, _job_verdict(job))
    if state == "error":
        return "%s error (%s)" % (lane, _job_error_brief(job))
    return "%s %s" % (lane, state)


def _newest_jobs(jobs: list) -> dict[str, dict]:
    by_intent: dict[str, dict] = {}
    for job in jobs:
        if not isinstance(job, dict):
            continue
        iid = str(job.get("intent_id") or "").strip()
        if not iid or iid in by_intent:
            continue
        by_intent[iid] = job
    return by_intent


def format_other_lanes_line(
    client,
    conversation_id: str,
    *,
    exclude_job_ids: set[str] | None = None,
) -> str | None:
    """One compact status line for this lead's other task lanes, or None when the fetch fails."""
    exclude = {str(j) for j in (exclude_job_ids or set()) if str(j).strip()}
    query = urllib.parse.urlencode(
        {"conversation": conversation_id, "lanes": "1", "limit": str(OTHER_LANES_FETCH_LIMIT)}
    )
    status, body = client.request("GET", "intents?" + query, timeout=15)
    if status != 200 or not isinstance(body, dict):
        return None
    intents = [i for i in (body.get("intents") or []) if isinstance(i, dict)]
    jobs = [j for j in (body.get("jobs") or []) if isinstance(j, dict)]
    if len(intents) >= OTHER_LANES_FETCH_LIMIT:
        wide = urllib.parse.urlencode(
            {"conversation": conversation_id, "lanes": "1", "limit": "500"}
        )
        status2, body2 = client.request("GET", "intents?" + wide, timeout=15)
        if status2 == 200 and isinstance(body2, dict):
            intents = [i for i in (body2.get("intents") or []) if isinstance(i, dict)]
            jobs = [j for j in (body2.get("jobs") or []) if isinstance(j, dict)]
    newest = _newest_jobs(jobs)
    entries: list[str] = []
    for intent in intents:
        iid = str(intent.get("intent_id") or "").strip()
        if not iid:
            continue
        job = newest.get(iid)
        if not job:
            continue
        job_id = str(job.get("job_id") or "").strip()
        if job_id in exclude:
            continue
        entries.append(format_lane_status(job, intent))
    if not entries:
        return None
    tail = ""
    if len(entries) > OTHER_LANES_DISPLAY_CAP:
        extra = len(entries) - OTHER_LANES_DISPLAY_CAP
        entries = entries[:OTHER_LANES_DISPLAY_CAP]
        tail = ", and %d more" % extra
    return redact("Your other lanes: %s%s." % (", ".join(entries), tail))


class DirectorClient:
    """Minimal Client API client for events and job refetch."""

    def __init__(self, base_url: str, credential_file: Path, *, refetch_credential: Callable[[], bool] | None = None):
        self.base = base_url.rstrip("/") + "/api/v1/client/"
        self.credential_file = Path(credential_file)
        self._refetch = refetch_credential


    def _once_more_on_unauthorized(self, attempt):
        result = attempt()
        if result[0] == 401 and self._refetch is not None and self._refetch():
            return attempt()
        return result

    def token(self) -> str:
        return self.credential_file.read_text(encoding="utf-8").strip()

    def request(self, method: str, path: str, *, stream: bool = False, timeout: float = 30,
                include_installation: bool = False, last_event_id: str | None = None):
        def attempt():
            headers = {}
            if stream:
                headers["Accept"] = "text/event-stream"
            if last_event_id:
                headers["Last-Event-ID"] = last_event_id
            req = urllib.request.Request(self.base + path, method=method, headers=headers)
            req.add_unredirected_header("Authorization", "Bearer " + self.token())
            try:
                answer = urllib.request.urlopen(req, timeout=timeout)
            except urllib.error.HTTPError as e:
                text = e.read().decode("utf-8", "replace")
                try:
                    body = json.loads(text)
                except ValueError:
                    body = {"error": text[:300]}
                return e.code, body, (e.headers or {}).get(INSTALLATION_HEADER)
            except OSError as e:
                raise RuntimeError("Director unreachable: %s" % e) from e
            installation = answer.headers.get(INSTALLATION_HEADER)
            if stream:
                return answer.status, answer, installation
            with answer:
                raw = answer.read()
            if "json" not in (answer.headers.get("Content-Type") or ""):
                return answer.status, raw, installation
            return answer.status, json.loads(raw or b"{}"), installation
        result = attempt() if stream else self._once_more_on_unauthorized(attempt)
        return result if include_installation else result[:2]

    def probe_installation(self) -> str | None:
        # Check the origin before using the conversation credential there.
        url = self.base.removesuffix("/client/") + "/nodes/me/status"
        try:
            parts = urllib.parse.urlsplit(url)
            if parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None:
                return None
            response = urllib.request.urlopen(url, timeout=3)
        except urllib.error.HTTPError as error:
            response = error
        except (OSError, ValueError, HTTPException):
            return None
        with response:
            installation = response.headers.get(INSTALLATION_HEADER)
            if (response.geturl() == url and response.code in (200, 401)
                    and installation and INSTALLATION.fullmatch(installation)):
                return installation
        return None

    def get_job(self, job_id: str) -> tuple[int, dict | None, str | None]:
        status, body, installation = self.request(
            "GET", "jobs/%s" % urllib.parse.quote(str(job_id), safe=""), timeout=15, include_installation=True,
        )
        if not isinstance(body, dict):
            return status, None, installation
        if status == 200 and isinstance(body.get("job"), dict):
            body = body["job"]
        return status, body, installation

    def post_json(
        self,
        method: str,
        path: str,
        payload: dict,
        *,
        idempotency_key: str,
        timeout: float = 30,
    ) -> tuple[int, dict | str]:
        def attempt():
            headers = {
                "Content-Type": "application/json",
                "Idempotency-Key": idempotency_key,
            }
            data = json.dumps(payload).encode("utf-8")
            req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
            req.add_unredirected_header("Authorization", "Bearer " + self.token())
            try:
                answer = urllib.request.urlopen(req, timeout=timeout)
            except urllib.error.HTTPError as e:
                text = e.read().decode("utf-8", "replace")
                try:
                    body = json.loads(text)
                except ValueError:
                    body = {"error": text[:300]}
                return e.code, body
            except OSError as e:
                raise RuntimeError("Director unreachable: %s" % e) from e
            with answer:
                raw = answer.read()
            if "json" not in (answer.headers.get("Content-Type") or ""):
                return answer.status, raw.decode("utf-8", "replace")
            return answer.status, json.loads(raw or b"{}")
        return self._once_more_on_unauthorized(attempt)
    def record_wake_reply(self, conversation_id: str, nudge: str, reply: str, *, idempotency_key: str | None = None) -> bool:
        jobs = nudge_jobs(nudge)
        key = idempotency_key or ("wake-%s" % hashlib.sha256(("%s\n%s" % (nudge, reply)).encode("utf-8")).hexdigest()[:48])
        path = "conversations/%s/wake-turns" % urllib.parse.quote(conversation_id, safe="")
        status, _body = self.post_json(
            "POST",
            path,
            {"nudge": nudge, "reply": reply, "jobs": jobs},
            idempotency_key=key,
            timeout=30,
        )
        return status in (200, 201)


def parse_sse_lines(raw: bytes) -> tuple[str | None, str | None]:
    line = raw.decode("utf-8", "replace").rstrip("\r\n")
    if line.startswith("event:"):
        return line.split(":", 1)[1].strip(), None
    if line.startswith("data:"):
        return None, line.split(":", 1)[1].strip()
    return None, None


@dataclass
class _JobRefetch:
    cancel: threading.Event = field(default_factory=threading.Event)
    dirty: bool = False


@dataclass
class _Resync:
    dropped: list[str] = field(default_factory=list)
    wrong_installation: bool = False


class WakeCoordinator:
    """Background events loop + nudge batching for one conversation host."""

    def __init__(
        self,
        host,
        *,
        director_url: str,
        credential_file: Path,
        installation: str | None = None,
        stall_s: float | None = None,
        batch_s: float | None = None,
        client_factory: Callable[[str, Path], DirectorClient] | None = None,
    ):
        self._host = host
        self._director_url = director_url
        self._installation = installation or read_wake_installation(self._session_dir())
        self._installation_notified = False
        self._client_factory = client_factory or DirectorClient
        self._credential_file = credential_file
        self._client = self._client_factory(director_url, credential_file)
        self._stream_changed = threading.Event()
        self._cursor: str | None = None
        self._rejected_url: str | None = None
        self._probe_url: str | None = None
        self._next_move_probe = 0.0
        self._stall_s = stall_s if stall_s is not None else _stall_seconds()
        self._batch_s = batch_s if batch_s is not None else _batch_seconds()
        self._watch: dict[str, str | None] = {}
        self._refetches: dict[str, _JobRefetch] = {}
        self._known_state: dict[str, str] = {}
        self._notified: set[str] = set()
        self._unavailable_notified: set[str] = set()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._flusher: threading.Thread | None = None
        self._flush_wake = threading.Event()
        self._flush_now = False
        self._spool_backoff = WAKE_SPOOL_BACKOFF_S
        self._last_event_at = time.monotonic()
        self._pending: list[str] = []
        self._batch_deadline = 0.0

    def move_to(self, url: str) -> bool:
        """Verify and switch origins while the host holds its turn lock."""
        if url == self._director_url:
            self._rejected_url = None
            self._probe_url = None
            return False
        if url == self._probe_url and time.monotonic() < self._next_move_probe:
            return False
        self._probe_url = url
        self._next_move_probe = time.monotonic() + STREAM_RETRY_MAX_S
        candidate = self._client_factory(url, self._credential_file)
        if self._installation is None:
            old_installation = self._client.probe_installation()
            if old_installation is None:
                return False
            if not self._matches_installation(old_installation, learn=True):
                return False
        installation = candidate.probe_installation()
        if installation is None:
            return False
        if installation != self._installation:
            if url != self._rejected_url:
                self._matches_installation(installation)
            self._rejected_url = url
            return False
        self._matches_installation(installation)
        with self._lock:
            for refetch in self._refetches.values():
                refetch.cancel.set()
            self._refetches.clear()
            self._stream_changed.set()
            self._stream_changed = threading.Event()
            self._client = candidate
            self._director_url = url
        self._rejected_url = None
        self._next_move_probe = 0.0
        return True

    def _session_dir(self) -> Path:
        from _lead_host import sessions_root

        return sessions_root(self._host.state) / self._host.conversation_id

    def _matches_installation(
        self, installation: str | None, resync: _Resync | None = None, *, learn: bool = False,
    ) -> bool:
        with self._lock:
            if learn and self._installation is None:
                if installation and INSTALLATION.fullmatch(installation):
                    write_atomic(self._session_dir() / INSTALLATION_FILE, installation + "\n", mode=0o600)
                    self._installation = installation
                return True
            if installation and installation == self._installation:
                self._installation_notified = False
                return True
            message = "The Director is a different installation. Existing watches are retained."
            should_log = not self._installation_notified
            if resync is not None:
                should_log = not resync.wrong_installation
                resync.wrong_installation = True
            if not self._installation_notified:
                self._queue_nudge(message)
                self._installation_notified = True
        if should_log:
            self._host._wake_log(f"WAKE-WRONG-INSTALLATION: WARNING: {message}")
        return False

    def _spool_dir(self) -> Path:
        return self._session_dir() / WAKE_SPOOL_DIR

    def _spool_path(self, key: str) -> Path:
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", str(key))
        return self._spool_dir() / ("%s.json" % safe)

    def _watches_path(self) -> Path:
        return self._session_dir() / WATCHES_FILE

    def _persist_watches(self) -> None:
        # Callers hold _lock so an older snapshot cannot overwrite a newer one.
        data = self._watch
        path = self._watches_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name("%s.tmp-%s" % (path.name, uuid.uuid4().hex))
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

    def _load_persisted_watches(self) -> None:
        path = self._watches_path()
        if not path.is_file():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        with self._lock:
            for job_id, lane in data.items():
                job_id = str(job_id or "").strip()
                if job_id:
                    self._watch[job_id] = str(lane) if lane is not None else None

    def blocks_idle_exit(self) -> bool:
        with self._lock:
            for job_id in self._watch:
                if self._known_state.get(job_id, "") not in ENDED:
                    return True
        return False

    def start(self) -> None:
        self._load_persisted_watches()
        self._resync_after_hello()
        self._retry_spool(force=True)
        if not (self._flusher and self._flusher.is_alive()):
            self._flusher = threading.Thread(target=self._run_flusher, name="lead-wake-flusher", daemon=True)
            self._flusher.start()
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, name="lead-wake", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        with self._lock:
            self._stop.set()
            for refetch in self._refetches.values():
                refetch.cancel.set()
            self._refetches.clear()
        self._flush_wake.set()

    def watch_job(self, job_id: str, *, lane: str | None = None) -> None:
        job_id = str(job_id or "").strip()
        if not job_id:
            return
        with self._lock:
            self._watch[job_id] = lane
            self._persist_watches()
        self._refetch_job(job_id)

    def drop_watches_for_nudge(self, nudge: str) -> None:
        changed = False
        with self._lock:
            for job_id in nudge_jobs(nudge):
                if job_id in self._watch:
                    self._watch.pop(job_id, None)
                    refetch = self._refetches.pop(job_id, None)
                    if refetch is not None:
                        refetch.cancel.set()
                    changed = True
            if changed:
                self._persist_watches()

    def post_wake_reply(self, conversation_id: str, nudge: str, reply: str) -> bool:
        jobs = nudge_jobs(nudge)
        key = "wake-%s" % hashlib.sha256(("%s\n%s" % (nudge, reply)).encode("utf-8")).hexdigest()[:48]
        payload = {
            "conversation": conversation_id,
            "nudge": nudge,
            "reply": reply,
            "jobs": jobs,
            "key": key,
            "created_at": time.time(),
        }
        path = self._spool_path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".part")
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        if self._deliver_spool(path, payload):
            self._spool_backoff = WAKE_SPOOL_BACKOFF_S
            return True
        return False

    def _deliver_spool(self, path: Path, payload: dict) -> bool:
        conversation_id = str(payload.get("conversation") or "")
        nudge = str(payload.get("nudge") or "")
        reply = str(payload.get("reply") or "")
        key = str(payload.get("key") or "")
        created = float(payload.get("created_at") or 0)
        if created and time.time() - created >= WAKE_SPOOL_MAX_AGE_S:
            self._host._wake_log("WAKE-SPOOL-ABANDONED: %s" % path.name)
            path.unlink(missing_ok=True)
            return False
        if self._client.record_wake_reply(conversation_id, nudge, reply, idempotency_key=key):
            path.unlink(missing_ok=True)
            return True
        return False

    def _retry_spool(self, *, force: bool = False) -> None:
        spool = self._spool_dir()
        if not spool.is_dir():
            self._spool_backoff = WAKE_SPOOL_BACKOFF_S
            return
        paths = sorted(spool.glob("*.json"))
        if not paths:
            self._spool_backoff = WAKE_SPOOL_BACKOFF_S
            return
        for path in paths:
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(payload, dict):
                self._deliver_spool(path, payload)
        if force:
            return
        if any(self._spool_dir().glob("*.json")):
            self._spool_backoff = min(WAKE_SPOOL_BACKOFF_MAX_S, max(WAKE_SPOOL_BACKOFF_S, self._spool_backoff * 2))

    def _run(self) -> None:
        delay = STREAM_RETRY_S
        while not self._stop.is_set():
            started = time.monotonic()
            with self._lock:
                client, changed = self._client, self._stream_changed
            try:
                stream = self._open_stream(client)
                if stream is not None:
                    started = time.monotonic()
                    try:
                        if not changed.is_set():
                            self._resync_after_hello()
                            self._follow(stream, client, changed)
                    finally:
                        stream.close()
            except Exception:
                pass
            if changed.is_set():
                delay = STREAM_RETRY_S
                continue
            if time.monotonic() - started >= STREAM_DEAD_S:
                delay = STREAM_RETRY_S
            self._stop.wait(delay)
            delay = min(delay * 2, STREAM_RETRY_MAX_S)

    def _run_flusher(self) -> None:
        next_spool_at = 0.0
        while not self._stop.is_set():
            respect = not self._flush_now
            self._flush_wake.wait(timeout=0.25)
            self._flush_wake.clear()
            self._flush_now = False
            now = time.monotonic()
            if now >= next_spool_at:
                self._retry_spool()
                next_spool_at = now + self._spool_backoff
            self._flush(respect_deadline=respect)

    def _open_stream(self, client=None):
        client = client or self._client
        try:
            resume = {"last_event_id": self._cursor} if self._cursor else {}
            status, stream, installation = client.request(
                "GET", "events", stream=True, timeout=20, include_installation=True,
                **resume,
            )
        except Exception:
            return None
        if status != 200:
            return None
        try:
            while True:
                raw = stream.readline()
                if not raw:
                    stream.close()
                    return None
                event, _ = parse_sse_lines(raw)
                if event == "hello" or raw.startswith(b"event: hello") or raw.startswith(b"event:hello"):
                    if not self._matches_installation(installation, learn=True):
                        stream.close()
                        return None
                    return stream
        except OSError:
            try:
                stream.close()
            except OSError:
                pass
            return None

    def _resync_after_hello(self) -> None:
        with self._lock:
            ids = list(self._watch)
        # Collect drops observed in this pass into one notice.
        # Reads deferred to an existing owner or to backoff report individually.
        resync = _Resync()
        for job_id in ids:
            self._refetch_job(job_id, resync=resync)
        if resync.dropped:
            self._notify_unavailable(resync.dropped, all_watches=len(resync.dropped) == len(ids))

    def _refetch_job(
        self, job_id: str, *, resync: _Resync | None = None, backoff: bool = False,
    ) -> None:
        with self._lock:
            if self._stop.is_set() or job_id not in self._watch:
                return
            refetch = self._refetches.get(job_id)
            if refetch is not None:
                refetch.dirty = True
                return
            refetch = self._refetches[job_id] = _JobRefetch()
        while refetch is not None:
            try:
                needs_retry = backoff or not self._drain_refetch(job_id, refetch, resync=resync)
                if needs_retry and not refetch.cancel.is_set():
                    threading.Thread(
                        target=self._retry_refetch_job, args=(job_id, refetch),
                        name="lead-wake-refetch", daemon=True,
                    ).start()
                return
            except Exception as exc:
                self._log_refetch_error(job_id, exc)
                refetch = self._replace_failed_refetch(job_id, refetch)
                backoff = True

    def _replace_failed_refetch(self, job_id: str, refetch: _JobRefetch) -> _JobRefetch | None:
        with self._lock:
            if self._refetches.get(job_id) is not refetch:
                return None
            if refetch.dirty:
                replacement = self._refetches[job_id] = _JobRefetch()
                return replacement
            del self._refetches[job_id]
            return None

    def _log_refetch_error(self, job_id: str, exc: Exception) -> None:
        self._host._wake_log(redact("WAKE-REFETCH-ERROR: job %s: %s: %s" % (
            job_id, type(exc).__name__, exc,
        )))

    def _drain_refetch(
        self, job_id: str, refetch: _JobRefetch, *, resync: _Resync | None = None,
    ) -> bool:
        """Read through pending requests. Return False when retry backoff is needed."""
        while True:
            with self._lock:
                if refetch.cancel.is_set():
                    return True
                refetch.dirty = False
            success = self._try_refetch_job(job_id, refetch.cancel, resync=resync)
            with self._lock:
                if refetch.cancel.is_set():
                    return True
                # Check for requests and release ownership under the same lock.
                if refetch.dirty:
                    continue
                if success:
                    del self._refetches[job_id]
                return success

    def _retry_refetch_job(self, job_id: str, refetch: _JobRefetch) -> None:
        delay = 1
        while refetch is not None:
            try:
                if refetch.cancel.wait(delay):
                    return
                if self._drain_refetch(job_id, refetch):
                    return
            except Exception as exc:
                self._log_refetch_error(job_id, exc)
                refetch = self._replace_failed_refetch(job_id, refetch)
            delay = min(delay * 2, 15)

    def _drop_unavailable_watch(
        self, job_id: str, cancel: threading.Event | None = None, *, dropped: list[str] | None = None,
    ) -> None:
        with self._lock:
            if job_id not in self._watch or (cancel is not None and cancel.is_set()):
                return
            # CLIENT-API §9 calls this a "missing or hidden record". Either way,
            # this conversation's lead no longer has a job it can observe.
            lane = self._watch.pop(job_id)
            try:
                self._persist_watches()
            except Exception:
                self._watch[job_id] = lane
                raise
            self._known_state.pop(job_id, None)
            refetch = self._refetches.pop(job_id, None)
            if refetch is not None:
                refetch.cancel.set()
        if dropped is None:
            self._notify_unavailable([job_id])
        else:
            dropped.append(job_id)

    def _notify_unavailable(self, job_ids: list[str], *, all_watches: bool = False) -> None:
        with self._lock:
            new_ids = [job_id for job_id in job_ids if job_id not in self._unavailable_notified]
            self._unavailable_notified.update(new_ids)
            if len(new_ids) == 1:
                job_id = redact(new_ids[0])
                self._queue_nudge(
                    f"Job {job_id} is no longer visible to this conversation. Stopped watching it."
                )
            elif new_ids:
                ids = ", ".join(redact(job_id) for job_id in new_ids[:UNAVAILABLE_NOTICE_CAP])
                remaining = len(new_ids) - UNAVAILABLE_NOTICE_CAP
                if remaining > 0:
                    ids += f" and {remaining} more"
                self._queue_nudge(
                    f"Jobs {ids} are no longer visible to this conversation. Stopped watching them."
                )
        if all_watches:
            self._host._wake_log(
                f"WAKE-WATCH-DROPPED: WARNING: resync returned 404 not_found for all "
                f"{len(job_ids)} watched jobs. Stopped watching all jobs."
            )
        else:
            for job_id in job_ids:
                self._host._wake_log(redact(f"WAKE-WATCH-DROPPED: job {job_id} returned 404 not_found"))

    def _try_refetch_job(
        self, job_id: str, cancel: threading.Event, *, resync: _Resync | None = None,
    ) -> bool:
        if cancel.is_set():
            return True
        try:
            status, job, installation = self._client.get_job(job_id)
        except Exception:
            return False
        if cancel.is_set():
            return True
        if status == 404 and not self._matches_installation(installation, resync):
            return False
        if status == 404 and job and job.get("code") == "not_found":
            self._drop_unavailable_watch(job_id, cancel, dropped=resync.dropped if resync else None)
            return True
        if status != 200:
            return False
        if not self._matches_installation(installation, resync, learn=True) or not job:
            return False
        state = str(job.get("state") or "")
        with self._lock:
            if cancel.is_set():
                return True
            lane = self._watch[job_id]
            self._known_state[job_id] = state
        if state in ENDED:
            self._maybe_notify(job_id, job, lane=lane, cancel=cancel)
        return True

    def _follow(self, stream, client=None, changed=None) -> None:
        client = client or self._client
        changed = changed if changed is not None else self._stream_changed
        event: str | None = "hello"  # _open_stream consumed the hello event field.
        event_id: str | None = None
        next_stall = time.monotonic() + self._stall_s if self._stall_s > 0 else None

        def tick():
            nonlocal next_stall
            if self._stop.is_set() or changed.is_set():
                raise OSError("wake stopped")
            if next_stall is not None and time.monotonic() >= next_stall:
                self._stall_refetch()
                next_stall = time.monotonic() + self._stall_s

        raw_socket = getattr(getattr(stream, "fp", None), "raw", None)
        if raw_socket is not None:
            # Keep the HTTPResponse reader and any bytes it buffered during hello.
            raw_socket._sock = _WakeStreamSocket(raw_socket._sock, tick)
        while not self._stop.is_set():
            try:
                tick()
                raw = stream.readline()
            except OSError:
                return
            if not raw:
                return
            if raw.strip() == b"":
                with self._lock:
                    if changed.is_set():
                        return
                    if event_id is not None:
                        self._cursor = event_id or None
                event = None
                event_id = None
                continue
            if raw.startswith(b"id:"):
                event_id = raw[3:].strip().decode("utf-8", "replace")
                continue
            if raw.startswith(b":"):
                continue
            ev, data = parse_sse_lines(raw)
            if ev is not None:
                event = ev
                if event in ("revoked", "resync"):
                    return
                if event == "reset":
                    self._resync_after_hello()
                continue
            if data is None:
                continue
            self._last_event_at = time.monotonic()
            if event == "hello":
                try:
                    hello = json.loads(data)
                except ValueError:
                    continue
                if isinstance(hello, dict) and not hello.get("replay") and isinstance(hello.get("cursor"), str):
                    event_id = hello["cursor"]
            if event == "change":
                try:
                    payload = json.loads(data)
                except ValueError:
                    continue
                if payload.get("kind") != "job":
                    continue
                job_id = str(payload.get("id") or "")
                with self._lock:
                    if job_id not in self._watch:
                        continue
                    lane = self._watch[job_id]
                record = payload.get("record") if isinstance(payload.get("record"), dict) else {}
                state = str(record.get("state") or "")
                if state not in ENDED:
                    with self._lock:
                        if job_id in self._watch and not changed.is_set():
                            self._known_state[job_id] = state
                    continue
                status, job, installation = client.get_job(job_id)
                if changed.is_set():
                    return
                if status == 404:
                    if not self._matches_installation(installation):
                        self._refetch_job(job_id, backoff=True)
                        continue
                    if job and job.get("code") == "not_found":
                        self._drop_unavailable_watch(job_id, changed)
                        continue
                if status == 200 and not self._matches_installation(installation, learn=True):
                    return
                with self._lock:
                    if job_id in self._watch and not changed.is_set():
                        self._known_state[job_id] = state
                self._maybe_notify(job_id, (job if status == 200 else None) or record, lane=lane, cancel=changed)

    def _stall_refetch(self) -> None:
        with self._lock:
            if not self._watch:
                return
            ids = list(self._watch)
        for job_id in ids:
            self._refetch_job(job_id)

    def _maybe_notify(
        self, job_id: str, job: dict, *, lane: str | None, cancel: threading.Event | None = None,
    ) -> None:
        with self._lock:
            if (self._stop.is_set() or job_id not in self._watch or job_id in self._notified
                    or (cancel is not None and cancel.is_set())):
                return
            self._queue_nudge(format_nudge(job, lane=lane))
            self._notified.add(job_id)

    def _queue_nudge(self, text: str) -> None:
        # Callers hold _lock.
        self._batch_deadline = time.monotonic() + self._batch_s
        self._pending.append(text)

    def tick_batch(self) -> None:
        if self._flusher and self._flusher.is_alive():
            self._signal_flush(respect_deadline=True)
        else:
            self._flush(respect_deadline=True)

    def force_flush(self) -> None:
        if self._flusher and self._flusher.is_alive():
            self._signal_flush(respect_deadline=False)
        else:
            self._flush(respect_deadline=False)

    def _signal_flush(self, *, respect_deadline: bool) -> None:
        self._flush_now = not respect_deadline
        self._flush_wake.set()

    def _flush(self, *, respect_deadline: bool) -> None:
        with self._lock:
            if not self._pending:
                return
            if respect_deadline and time.monotonic() < self._batch_deadline:
                return
            batch = list(self._pending)
            self._pending.clear()
            self._batch_deadline = 0.0
        ended = set()
        for part in batch:
            ended.update(nudge_jobs(part))
        nudge = "\n".join(batch)
        try:
            extra = format_other_lanes_line(
                self._client,
                self._host.conversation_id,
                exclude_job_ids=ended,
            )
        except Exception:
            extra = None
        if extra:
            nudge = nudge + "\n" + extra
        if not self._host.deliver_nudge(nudge):
            with self._lock:
                self._pending[:0] = batch
            self._signal_flush(respect_deadline=False)


def _wake_reply_seconds() -> float:
    raw = os.environ.get("LEAD_WAKE_REPLY_TIMEOUT_S", "").strip()
    if not raw:
        return DEFAULT_WAKE_REPLY_S
    try:
        return max(30.0, float(raw))
    except ValueError:
        return DEFAULT_WAKE_REPLY_S


def _batch_seconds() -> float:
    raw = os.environ.get("LEAD_WAKE_BATCH_S", "").strip()
    if not raw:
        return DEFAULT_BATCH_S
    try:
        return max(0.0, float(raw))
    except ValueError:
        return DEFAULT_BATCH_S


def _stall_seconds() -> float:
    raw = os.environ.get("LEAD_WAKE_STALL_S", "").strip()
    if not raw:
        return DEFAULT_STALL_S
    try:
        return max(0.0, float(raw))
    except ValueError:
        return DEFAULT_STALL_S


def wake_enabled() -> bool:
    return os.environ.get("LEAD_HOST_WAKE", "1").strip().lower() not in ("0", "false", "no")


def _log_no_wake(host, why: str) -> None:
    """A serve without wake-ups must say so: watch requests still succeed, so silence would hide it."""
    log = getattr(host, "_wake_log", None)
    if callable(log):
        log("WAKE-DISABLED: %s" % why)


def start_wake(host, config_root: Path) -> WakeCoordinator | None:
    if not wake_enabled():
        return None
    try:
        meta = host.active_conversation_meta() if hasattr(host, "active_conversation_meta") else host.conversation_meta()
    except Exception:
        meta = None
    url = resolve_director_url(meta)
    if not url:
        _log_no_wake(host, "no Director address for wake-ups")
        return None
    try:
        cred = host.wake_credential_path()
    except Exception:
        return None
    from _lead_host import _director_receiver, refetch_lead_credential_from_director

    installation = meta.get("installation")
    if not installation:
        installation = _director_receiver(config_root, {**meta, "director": url}).get("installation")

    def client_factory(base_url: str, credential_file: Path):
        return DirectorClient(
            base_url,
            credential_file,
            refetch_credential=lambda: refetch_lead_credential_from_director(
                host.conversation_id, config_root, host.state, director_url=base_url),
        )

    coord = WakeCoordinator(
        host, director_url=url, credential_file=cred, installation=installation, client_factory=client_factory,
    )
    coord.start()
    return coord
