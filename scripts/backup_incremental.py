"""An opt-in H1 sender. The active operation owns its exact bytes until ACK."""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

from backup_archive import rules_for_family, unique_json, validate
from backup_h1 import (
    BLOCK, CEILING, DEFAULT_MAX_PATCH, DEFAULT_MAX_TAR, ERRORS, LABEL,
    Budget, Fault, Job, Request, Zstd, build_codec,
    measure, parse, process, response, write_all,
)
from backup_storage import (
    CoverageDirectory, Snapshot, exclusive, require_coverage, sync_directory, validate_consumers,
)


def state_dir(home: Path) -> Path:
    return home.parent / f".{home.name.lstrip('.')}-h1"


def lock_path(home: Path) -> Path:
    return home.parent / f".{home.name.lstrip('.')}-backup.lock"


def _archive_name(family: str, date: str) -> str:
    return f"{family}-backup-{date}.tar"


class Uncertain(Exception):
    """A connection ended with no conclusive protocol response."""


def _deny_full(*_):
    raise Fault("HOLD")


@dataclass(frozen=True)
class H1Settings:
    mode: str
    origin: str
    family: str
    identity: str
    zone: str
    codec: Zstd | None = None
    max_tar: int = DEFAULT_MAX_TAR
    max_patch: int = DEFAULT_MAX_PATCH
    now: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.timezone.utc)
    transport: Callable[[str], list[str]] | None = None
    authorize_full: Callable = _deny_full
    consumers: tuple[str, ...] = ()
    query_wait: float = 0.25
    queries: int = 4

    def __post_init__(self):
        if self.mode not in ("FULL", "DELTA", "QUERY", "RETURN_FULL"):
            raise ValueError("modo H1")
        if any(not LABEL.fullmatch(label) for label in (self.origin, self.family, self.identity)):
            raise ValueError("identidad H1")
        if not 0 < self.max_tar <= CEILING or not 0 < self.max_patch <= CEILING:
            raise ValueError("limites H1")
        if not 1 <= self.queries <= 20 or not 0 <= self.query_wait <= 10:
            raise ValueError("plazo QUERY H1")

    def timezone(self):
        if self.zone == "UTC":
            return dt.timezone.utc
        return ZoneInfo(self.zone)


def _load_values(path, *, allow_cron_fields=False):
    resolved = path.resolve(strict=True)
    status = resolved.lstat()
    if (
        not stat.S_ISREG(status.st_mode)
        or getattr(status, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        or status.st_size > 16_384
    ):
        raise ValueError("config cliente H1")
    values = json.loads(resolved.read_bytes(), object_pairs_hook=unique_json)
    if not isinstance(values, dict):
        raise ValueError("config cliente H1")
    mode = values.pop("mode", "DELTA") if allow_cron_fields else None
    ssh_override = values.pop("ssh", None) if allow_cron_fields else None
    if ssh_override is not None and (not isinstance(ssh_override, str) or not ssh_override):
        raise ValueError("config cliente H1")
    allowed = {
        "origin", "family", "identity", "zone", "max_tar", "max_patch",
        "zstd", "codec_memory_mib", "codec_input_limit",
        "consumers", "coverage_dir",
    }
    if values.keys() - allowed:
        raise ValueError("config cliente H1")
    max_tar = values.get("max_tar", DEFAULT_MAX_TAR)
    if type(max_tar) is not int or max_tar <= 0:
        raise ValueError("config cliente H1")
    program = values.pop("zstd", None)
    codec_memory_mib = values.pop("codec_memory_mib", None)
    codec_input_limit = values.pop("codec_input_limit", None)
    codec = build_codec(
        program, max_tar=max_tar, memory_mib=codec_memory_mib, input_limit=codec_input_limit,
    )
    consumers_raw = values.pop("consumers", None)
    coverage_raw = values.pop("coverage_dir", None)
    if consumers_raw is not None:
        values["consumers"] = validate_consumers(consumers_raw)
    if coverage_raw is not None:
        if consumers_raw is None or not isinstance(coverage_raw, str) or not coverage_raw:
            raise ValueError("config cliente H1")
        coverage_dir = Path(coverage_raw)
        if not coverage_dir.is_absolute():
            raise ValueError("config cliente H1")
        authority = CoverageDirectory(
            coverage_dir, values["origin"], values["family"], values["consumers"],
            max_tar=max_tar, now=lambda: dt.datetime.now(dt.timezone.utc),
        )
        values["authorize_full"] = authority.authorize_full
    return values, codec, mode, ssh_override


def load(path, mode):
    values, codec, _, _ = _load_values(path, allow_cron_fields=False)
    return H1Settings(mode=mode, codec=codec, **values)


def _ssh(settings, command):
    if not re.fullmatch(r"[A-Za-z0-9_.-]+@[A-Za-z0-9][A-Za-z0-9.:-]*", settings.server):
        raise Fault("FORMAT")
    known = settings.key_dir.resolve() / "known_hosts"
    key = settings.key_dir.resolve() / "id_ed25519"
    if not known.is_file() or not key.is_file():
        raise Fault("IO")
    known_arg = known.as_posix() if os.name == "nt" else str(known)
    if any(ch in known_arg for ch in ('"', "\n", "\r")):
        raise Fault("FORMAT")
    known_opt = f'UserKnownHostsFile="{known_arg}"' if any(ch.isspace() for ch in known_arg) else f"UserKnownHostsFile={known_arg}"
    return [
        *settings.ssh, "-F", "none", "-T", "-i", str(key),
        "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none",
        "-o", known_opt, "-o", "GlobalKnownHostsFile=none",
        "-o", "StrictHostKeyChecking=yes", "-o", "UpdateHostKeys=no",
        "-o", "ClearAllForwardings=yes", "-o", "ForwardAgent=no",
        "-o", "ForwardX11=no", "-o", "RequestTTY=no",
        "-o", "ControlMaster=no", "-o", "ConnectionAttempts=1",
        "--", settings.server, command,
    ]


def _send(stream, payload, size, budget):
    with stream:
        if payload is None:
            return
        with payload.open("rb") as source:
            left = size
            while left:
                budget.left()
                block = source.read(min(BLOCK, left))
                if not block:
                    raise Fault("DRIFT")
                write_all(stream, block)
                left -= len(block)
            if source.read(1):
                raise Fault("DRIFT")


def _limited(stream, limit):
    data = bytearray()
    while len(data) <= limit:
        part = stream.read(limit + 1 - len(data))
        if not part:
            return bytes(data)
        data.extend(part)
    return bytes(data)


def exchange(settings, request, payload, budget):
    """Validate READY and the complete transcript, keeping stderr out of logs."""
    command = request.command()
    if parse(command) != request:
        raise Fault("FORMAT")
    argv = settings.h1.transport(command) if settings.h1.transport else _ssh(settings, command)
    try:
        with process(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ) as peer:
            diagnostic = Job(_limited, peer.stderr, 8192)
            if request.verb == "QUERY":
                peer.stdin.close()
            first = Job(peer.stdout.readline, 97).get(budget)
            if first == b"READY\n":
                if request.verb == "QUERY" or payload is None:
                    raise Fault("FORMAT")
                writer = Job(_send, peer.stdin, payload, request.body_size, budget)
                terminal = Job(peer.stdout.readline, 97).get(budget)
            else:
                if not peer.stdin.closed:
                    peer.stdin.close()
                writer = None
                terminal = first
            if Job(_limited, peer.stdout, 0).get(budget):
                raise Fault("FORMAT")
            exitcode = peer.wait(timeout=budget.left())
            stderr = diagnostic.get(budget)
            if stderr:
                lower = stderr.lower()
                if exitcode == 255 and len(stderr) <= 8192 and any(
                    part in lower for part in (
                        b"connection timed out", b"connection reset", b"broken pipe",
                        b"connection closed", b"connection refused", b"operation timed out",
                    )
                ) and not terminal:
                    raise Uncertain
                raise Fault("IO")
            if terminal.startswith(b"ERR ") and exitcode == 1:
                for code in ERRORS:
                    if terminal == f"ERR {code}\n".encode():
                        raise Fault(code)
            if not terminal:
                raise Uncertain
            allowed = ("ACK", "ABSENT", "RETIRED") if request.verb == "QUERY" else ("ACK", "RETIRED")
            if exitcode == 0:
                for status in allowed:
                    if terminal == response(status, request):
                        if writer is not None:
                            writer.get(budget)
                        return status
            raise Fault("FORMAT")
    except (BrokenPipeError, subprocess.TimeoutExpired):
        raise Uncertain from None
    except Fault as error:
        if error.code == "TIME":
            raise Uncertain from None
        raise


def _query(settings, operation, budget):
    for attempt in range(settings.h1.queries):
        try:
            return exchange(settings, Request("QUERY", operation["date"], operation["sha"]),
                            None, budget)
        except Fault as error:
            if error.code not in {"BUSY", "TIME"}:
                raise
        except Uncertain:
            pass
        if attempt + 1 < settings.h1.queries:
            time.sleep(min(settings.h1.query_wait, budget.left()))
    raise Uncertain


def _identity(settings, budget):
    config = settings.h1
    pin = "isolated"
    if config.transport is None:
        with (settings.key_dir / "known_hosts").open("rb") as handle:
            _, pin = measure(handle, budget, 1 << 20)
    return ["H1", config.origin, config.family, config.identity, settings.server, pin, config.zone]


class Ledger:
    def __init__(self, db, identity):
        self.db = db
        db.execute("PRAGMA synchronous=FULL")
        db.execute("CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY CHECK(id=1), body TEXT)")
        db.execute("""CREATE TABLE IF NOT EXISTS confirmed (
            date TEXT PRIMARY KEY, sha TEXT NOT NULL, size INTEGER NOT NULL,
            token TEXT NOT NULL UNIQUE,
            status TEXT NOT NULL CHECK(status IN ('KEPT','RETIRING','RETIRED'))
        )""")
        existing = db.execute("SELECT body FROM state WHERE id=1").fetchone()
        self.data = json.loads(existing[0]) if existing else {
            "identity": identity, "base": None, "pending": None,
        }
        if self.data["identity"] != identity:
            raise Fault("DRIFT")

    def save(self, confirmed=None):
        with self.db:
            if confirmed:
                self.db.execute(
                    "INSERT INTO confirmed VALUES (?, ?, ?, ?, 'KEPT')",
                    tuple(confirmed[field] for field in ("date", "sha", "size", "token")),
                )
            self.db.execute(
                "INSERT OR REPLACE INTO state VALUES (1, ?)", (json.dumps(self.data),),
            )


def _same(path, recorded, budget, limit):
    if not _regular(path):
        raise Fault("DRIFT")
    with path.open("rb") as handle:
        if measure(handle, budget, limit) != (recorded["size"], recorded["sha"]):
            raise Fault("DRIFT")


def _regular(path):
    try:
        status = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISREG(status.st_mode) and not (
        getattr(status, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _confirm(operation, frozen, settings, ledger, budget):
    _same(frozen, operation, budget, settings.h1.max_tar)
    dest = settings.out_dir.resolve() / _archive_name(settings.h1.family, operation['date'])
    dest.parent.mkdir(parents=True, exist_ok=True)
    if os.path.lexists(dest.with_suffix(".tar.gz")):
        raise Fault("DRIFT")
    if not os.path.lexists(dest):
        os.link(frozen, dest)
    else:
        _same(dest, operation, budget, settings.h1.max_tar)
    sync_directory(dest.parent)
    ledger.data["base"] = operation
    ledger.data["pending"] = None
    ledger.save(confirmed=operation)


def _freeze(settings, capture, operation, frozen, ledger, budget, deadline):
    config = settings.h1
    try:
        with tempfile.TemporaryDirectory(prefix="capture-", dir=frozen.parent) as scratch:
            scratch_dir = Path(scratch)
            candidate = frozen if frozen.exists() else scratch_dir / "archive.tar"
            if not frozen.exists():
                capture(settings, candidate, scratch_dir, deadline,
                        [settings.out_dir, frozen.parent.parent.parent],
                        created=dt.datetime.fromisoformat(operation["started"]), host=config.origin)
            with candidate.open("rb") as source:
                size, digest = measure(source, budget, config.max_tar)
                source.seek(0)
                validate(source, size, scratch_dir, rules_for_family(settings.h1.family), operation["date"],
                         config.timezone(), budget)
            if candidate != frozen:
                os.link(candidate, frozen)
                sync_directory(frozen.parent)
    except Exception:
        if operation.get("status") == "CAPTURE":
            frozen.unlink(missing_ok=True)
            if ledger.data.get("pending") is operation:
                ledger.data["pending"] = None
                ledger.save()
        raise
    operation.update(size=size, sha=digest, status="FROZEN")
    ledger.save()


def _operate(settings, state, capture, ledger, budget, deadline):
    config = settings.h1
    root = state / "frozen"
    root.mkdir(mode=0o700, exist_ok=True)
    pending = ledger.data["pending"]
    base = ledger.data["base"]
    if ledger.db.execute("SELECT 1 FROM confirmed WHERE status='RETIRING'").fetchone():
        raise Fault("HOLD")
    if pending is None and config.mode == "QUERY":
        if base is None or _query(settings, base, budget) != "ACK":
            raise Fault("DRIFT")
        return
    if pending is None:
        if config.mode == "RETURN_FULL" and config.authorize_full is _deny_full:
            raise Fault("HOLD")
        started = config.now()
        if started.utcoffset() != dt.timedelta(0):
            raise Fault("DATE")
        date = started.astimezone(config.timezone()).strftime("%Y%m%d")
        if base and base["date"] == date:
            _same(root / base["token"] / "archive.tar", base, budget, config.max_tar)
            _same(settings.out_dir / _archive_name(config.family, date), base, budget, config.max_tar)
            if _query(settings, base, budget) != "ACK":
                raise Fault("DRIFT")
            return
        if config.mode == "FULL" and base is not None:
            raise Fault("HOLD")
        if config.mode in ("DELTA", "RETURN_FULL") and (base is None or date <= base["date"]):
            raise Fault("BASE")
        if (settings.out_dir / _archive_name(config.family, date)).exists():
            raise Fault("CONFLICT")
        pending = {
            "date": date, "started": started.isoformat(), "mode": config.mode,
            "token": uuid.uuid4().hex, "status": "CAPTURE", "base": base and {
                name: base[name] for name in ("date", "sha", "size", "token")
            },
        }
        ledger.data["pending"] = pending
        ledger.save()
    if config.mode not in (pending["mode"], "QUERY"):
        raise Fault("HOLD")
    folder = root / pending["token"]
    folder.mkdir(mode=0o700, exist_ok=True)
    frozen = folder / "archive.tar"
    if os.path.lexists(settings.out_dir / f"{config.family}-backup-{pending['date']}.tar.gz"):
        raise Fault("HOLD")
    if pending["status"] == "CAPTURE":
        if config.mode == "QUERY":
            raise Fault("HOLD")
        _freeze(settings, capture, pending, frozen, ledger, budget, deadline)
    _same(frozen, pending, budget, config.max_tar)
    previous = pending["status"]
    if previous in ("ISSUED", "BLOCKED") or config.mode == "QUERY":
        result = _query(settings, pending, budget)
        if result == "ACK":
            _confirm(pending, frozen, settings, ledger, budget)
            return
        if result != "ABSENT" or config.mode == "QUERY":
            raise Fault("HOLD")
    if pending["mode"] == "DELTA":
        base = pending["base"]
        base_path = root / base["token"] / "archive.tar"
        _same(base_path, base, budget, config.max_tar)
        if _query(settings, base, budget) != "ACK":
            raise Fault("BASE")
        if config.codec is None:
            raise Fault("CODEC")
        patch = folder / "patch"
        if "patch" not in pending:
            if shutil.disk_usage(folder).free < config.max_patch:
                raise Fault("SPACE")
            temp = folder / "patch.tmp"
            temp.unlink(missing_ok=True)
            try:
                size = config.codec.apply(frozen, base_path, temp, config.max_patch, budget)
            except Fault as error:
                temp.unlink(missing_ok=True)
                if error.code == "LIMIT" and previous == "FROZEN":
                    base_token = ledger.data["base"]["token"] if ledger.data["base"] else None
                    ledger.data["pending"] = None
                    ledger.save()
                    if pending["token"] != base_token:
                        shutil.rmtree(folder, ignore_errors=True)
                raise
            with temp.open("rb") as source:
                _, digest = measure(source, budget, config.max_patch)
            temp.replace(patch)
            sync_directory(folder)
            pending["patch"] = {"size": size, "sha": digest}
            ledger.save()
        _same(patch, pending["patch"], budget, config.max_patch)
        request = Request("DELTA", pending["date"], pending["sha"], pending["size"],
                          base["date"], base["sha"], pending["patch"]["size"])
        payload = patch
    else:
        request = Request("FULL", pending["date"], pending["sha"], pending["size"])
        payload = frozen
    with contextlib.ExitStack() as leases:
        if pending["mode"] == "RETURN_FULL":
            authority = getattr(config.authorize_full, "__self__", None)
            auth_lease = (
                config.authorize_full(pending, budget, now=config.now())
                if isinstance(authority, CoverageDirectory)
                else config.authorize_full(pending, budget)
            )
            coverage = leases.enter_context(auth_lease)
            base = pending["base"]
            require_coverage(config.consumers, [Snapshot(base["date"], base["sha"], base["size"])],
                             coverage, config.now(), allow_pins=True)
        pending["status"] = "ISSUED"
        ledger.save()
        try:
            left = budget.left()
            transfer = Budget(budget.end - min(15, left / 4), budget.clock)
            result = exchange(settings, request, payload, transfer)
        except Uncertain:
            result = _query(settings, pending, budget)
        except Fault as error:
            if error.code == "BUSY":
                result = _query(settings, pending, budget)
            elif error.code == "DATE":
                # Receiver rejects ERR DATE only when no row exists for this date
                # and the date is outside its admission window. Confirm ABSENT,
                # drop the expired unpublished pending so future dates can advance,
                # and still report DATE visibly.
                if _query(settings, pending, budget) == "ABSENT":
                    base_token = ledger.data["base"]["token"] if ledger.data["base"] else None
                    ledger.data["pending"] = None
                    ledger.save()
                    if pending["token"] != base_token:
                        shutil.rmtree(folder, ignore_errors=True)
                else:
                    pending["status"] = "BLOCKED"
                    ledger.save()
                raise
            else:
                pending["status"] = "BLOCKED"
                ledger.save()
                raise
        if result != "ACK":
            raise Fault("HOLD")
        _confirm(pending, frozen, settings, ledger, budget)


def run(settings, state, capture, deadline):
    budget = Budget(deadline.at, deadline.clock)
    identity = _identity(settings, budget)
    out = settings.out_dir.resolve()
    if out.is_relative_to(state) or state.is_relative_to(out):
        raise Fault("DRIFT")
    state.mkdir(mode=0o700, exist_ok=True)
    if state.resolve(strict=True) != state:
        raise Fault("DRIFT")
    sync_directory(state.parent)
    journal = state / "sender.sqlite3"
    if os.path.lexists(journal) and not _regular(journal):
        raise Fault("DRIFT")
    with contextlib.closing(sqlite3.connect(journal, timeout=0)) as db:
        ledger = Ledger(db, identity)
        _operate(settings, state, capture, ledger, budget, deadline)


def prune_local(settings, retire_authority):
    """Separate local maintenance API. Every removal requires an external lease."""
    budget = Budget.start(settings.budget, settings.clock)
    home = settings.home.resolve(strict=True)
    state = state_dir(home)
    journal = state / "sender.sqlite3"
    if not journal.is_file():
        raise Fault("HOLD")
    with exclusive(lock_path(home), budget.left):
        with contextlib.closing(sqlite3.connect(journal, timeout=0)) as db:
            ledger = Ledger(db, _identity(settings, budget))
            if ledger.data["pending"] is not None or ledger.data["base"] is None:
                raise Fault("HOLD")
            db.row_factory = sqlite3.Row
            rows = list(db.execute("SELECT * FROM confirmed ORDER BY date"))
            paths = {_archive_name(settings.h1.family, row['date']): row for row in rows}
            for path in settings.out_dir.iterdir():
                budget.left()
                if path.name.lower().startswith(f"{settings.h1.family}-backup-") and path.name not in paths:
                    raise Fault("DRIFT")
            kept = [row for row in rows if row["status"] == "KEPT"]
            retiring = [row for row in rows if row["status"] == "RETIRING"]
            if len(kept) < 2:
                return
            for name, row in paths.items():
                path = settings.out_dir / name
                if row["status"] == "KEPT" or (row["status"] == "RETIRING" and os.path.lexists(path)):
                    _same(path, row, budget, settings.h1.max_tar)
                elif os.path.lexists(path):
                    raise Fault("DRIFT")
            for row in [*retiring, *kept[:-2]]:
                if row["date"] >= kept[-2]["date"] or row["date"] == ledger.data["base"]["date"]:
                    raise Fault("HOLD")
                snapshot = Snapshot(row["date"], row["sha"], row["size"])
                with retire_authority(snapshot, budget) as coverage:
                    require_coverage(settings.h1.consumers, [snapshot], coverage, settings.h1.now())
                    source = state / "frozen" / row["token"] / "archive.tar"
                    path = settings.out_dir / _archive_name(settings.h1.family, row['date'])
                    if row["status"] == "KEPT" or os.path.lexists(source):
                        _same(source, row, budget, settings.h1.max_tar)
                    budget.left()
                    with db:
                        db.execute("UPDATE confirmed SET status='RETIRING' WHERE date=?", (row["date"],))
                    path.unlink(missing_ok=row["status"] == "RETIRING")
                    source.unlink(missing_ok=row["status"] == "RETIRING")
                    (source.parent / "patch").unlink(missing_ok=True)
                    sync_directory(path.parent)
                    sync_directory(source.parent)
                    with db:
                        db.execute("UPDATE confirmed SET status='RETIRED' WHERE date=?", (row["date"],))


def load_cron_config(path):
    """Load an opt-in operator H1 cron config from .<home>-h1/config.json."""
    values, codec, mode, ssh_override = _load_values(path, allow_cron_fields=True)
    return H1Settings(mode=mode, codec=codec, **values), ssh_override


def adopt_local_base(settings, date):
    """Operator-only migration adopting an existing local tar confirmed ACK on receiver."""
    budget = Budget.start(settings.budget, settings.clock)
    home = settings.home.resolve(strict=True)
    state = state_dir(home)
    out = settings.out_dir.resolve()
    if out.is_relative_to(state) or state.is_relative_to(out):
        raise Fault("DRIFT")
    source = out / _archive_name(settings.h1.family, date)
    if not _regular(source):
        raise Fault("BASE")
    with exclusive(lock_path(home), budget.left):
        state.mkdir(mode=0o700, exist_ok=True)
        if state.resolve(strict=True) != state:
            raise Fault("DRIFT")
        sync_directory(state.parent)
        journal = state / "sender.sqlite3"
        if os.path.lexists(journal) and not _regular(journal):
            raise Fault("DRIFT")
        with source.open("rb") as handle:
            size, sha = measure(handle, budget, settings.h1.max_tar)
        with contextlib.closing(sqlite3.connect(journal, timeout=0)) as db:
            ledger = Ledger(db, _identity(settings, budget))
            if ledger.data["pending"] is not None:
                raise Fault("HOLD")
            if ledger.data["base"] is not None:
                base = ledger.data["base"]
                if base["date"] == date and base["sha"] == sha and base["size"] == size:
                    if _query(settings, base, budget) != "ACK":
                        raise Fault("BASE")
                    return Snapshot(date, sha, size)
                raise Fault("HOLD")
            if _query(settings, {"date": date, "sha": sha}, budget) != "ACK":
                raise Fault("BASE")
            token = uuid.uuid4().hex
            folder = state / "frozen" / token
            folder.mkdir(parents=True, mode=0o700, exist_ok=False)
            frozen = folder / "archive.tar"
            os.link(source, frozen)
            sync_directory(folder)
            record = {
                "date": date, "started": settings.h1.now().isoformat(),
                "mode": "FULL", "token": token, "status": "FROZEN",
                "size": size, "sha": sha, "base": None,
            }
            ledger.data["base"] = record
            ledger.save(confirmed=record)
            return Snapshot(date, sha, size)
