"""One H1 ingress identity and one durable archive store."""

from __future__ import annotations

import contextlib
import datetime as dt
import errno
import os
import re
import shutil
import sqlite3
import stat
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from backup_archive import ArchiveRules, validate
from backup_h1 import (
    BLOCK, CEILING, DEFAULT_MAX_PATCH, DEFAULT_MAX_TAR, LABEL,
    Budget, Fault, Job, Request, Zstd, day, measure, open_private, parse, response,
)
from backup_storage import (
    CoverageDirectory, LockBusy, Snapshot, exclusive, require_coverage, sync_directory,
)


KEEP_DATES = 2


def _hold(*_):
    raise Fault("HOLD")


@dataclass(frozen=True)
class Config:
    origin: str
    family: str
    consume: Path
    private: Path
    zone: dt.tzinfo
    now: Callable[[], dt.datetime]
    codec: Zstd | None = None
    rules: ArchiveRules = field(default_factory=ArchiveRules)
    max_tar: int = DEFAULT_MAX_TAR
    max_patch: int = DEFAULT_MAX_PATCH
    min_free: int = 64 << 20
    seconds: float = 900
    # A trusted provider may lease protection of effective consumer sources.
    # Its lease spans admission, stream, validation and publication.
    protect: Callable = _hold
    consumers: tuple[str, ...] = ()
    checkpoint: Callable[[str], None] = lambda _: None
    process_only_lab: bool = False

    def __post_init__(self):
        if not LABEL.fullmatch(self.family) or not LABEL.fullmatch(self.origin):
            raise ValueError("identidad H1")
        if not 0 < self.max_tar <= CEILING or not 0 < self.max_patch <= CEILING or self.min_free < 0:
            raise ValueError("limites H1")
        if not self.consume.is_absolute() or not self.private.is_absolute():
            raise ValueError("almacenes H1")


def _real(status, kind):
    return kind(status.st_mode) and not (
        getattr(status, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _directory(path, private=False):
    status = path.lstat()
    if not _real(status, stat.S_ISDIR) or path.resolve() != path:
        raise Fault("DRIFT")
    if private and os.name != "nt" and (status.st_uid != os.geteuid() or status.st_mode & 0o077):
        raise Fault("DRIFT")
    return status


@contextlib.contextmanager
def _open_tar(path):
    before = path.lstat()
    if not _real(before, stat.S_ISREG):
        raise Fault("DRIFT")
    with os.fdopen(os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) |
                          getattr(os, "O_BINARY", 0)), "rb") as handle:
        if not os.path.samestat(before, os.fstat(handle.fileno())):
            raise Fault("DRIFT")
        yield handle


class Store:
    def __init__(self, config, db, budget):
        self.config = config
        self.db = db
        self.budget = budget
        self._verified = {}
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS identity (
              id INTEGER PRIMARY KEY CHECK (id=1), origin TEXT NOT NULL, family TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS archives (
              date TEXT PRIMARY KEY, sha TEXT NOT NULL, size INTEGER NOT NULL,
              verb TEXT NOT NULL, base_day TEXT NOT NULL, base_sha TEXT NOT NULL,
              patch_size INTEGER NOT NULL, token TEXT NOT NULL UNIQUE,
              state TEXT NOT NULL CHECK (state IN ('INTENT','PREPARED','COMMITTED','RETIRING','RETIRED'))
            );
        """)
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO identity VALUES (1, ?, ?)",
                (config.origin, config.family),
            )
        bound = self.db.execute("SELECT origin, family FROM identity").fetchone()
        if tuple(bound) != (config.origin, config.family):
            raise Fault("DRIFT")
        sync_directory(config.private)

    def final(self, date):
        return self.config.consume / f"{self.config.family}-backup-{date}.tar"

    def work(self, row):
        token = row["token"]
        if not re.fullmatch(r"[0-9a-f]{32}", token):
            raise Fault("DRIFT")
        return self.config.private / f"op-{token}"

    def get(self, date):
        return self.db.execute("SELECT * FROM archives WHERE date=?", (date,)).fetchone()

    def stored_request(self, row):
        request = Request(
            row["verb"], row["date"], row["sha"], row["size"], row["base_day"],
            row["base_sha"], row["patch_size"],
        )
        if parse(request.command()) != request or request.verb == "QUERY":
            raise Fault("DRIFT")
        return request

    def transition(self, row, state):
        with self.db:
            self.db.execute("UPDATE archives SET state=? WHERE date=?", (state, row["date"]))

    def reserve(self, request):
        with self.db:
            self.db.execute(
                "INSERT INTO archives VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'INTENT')",
                (request.date, request.sha, request.size, request.verb, request.base_day,
                 request.base_sha, request.patch_size, uuid.uuid4().hex),
            )
        return self.get(request.date)

    def clean(self, row):
        work = self.work(row)
        if not os.path.lexists(work):
            return
        _directory(work, private=True)
        for item in work.iterdir():
            if item.name not in {"complete", "patch", "check.sqlite", "base"} or not _real(item.lstat(), stat.S_ISREG):
                raise Fault("DRIFT")
            item.unlink()
        work.rmdir()
        sync_directory(self.config.private)

    def verified(self, handle, row):
        if measure(handle, self.budget, self.config.max_tar) != (row["size"], row["sha"]):
            raise Fault("DRIFT")
        handle.seek(0)

    def publish(self, row, *, checked=False):
        work = self.work(row)
        final = self.final(row["date"])
        existing = os.path.lexists(final)
        source = final if existing else work / "complete"
        if not checked or existing:
            if not os.path.lexists(source):
                raise Fault("DRIFT")
            with _open_tar(source) as archive:
                self.verified(archive, row)
                prior_check = work / "check.sqlite"
                if os.path.lexists(prior_check):
                    if not _real(prior_check.lstat(), stat.S_ISREG):
                        raise Fault("DRIFT")
                    prior_check.unlink()
                validate(archive, row["size"], work, self.config.rules,
                         row["date"], self.config.zone, self.budget)
        if not existing:
            self.budget.left()
            self.config.checkpoint("before_link")
            os.link(source, final)
            self.config.checkpoint("after_link")
        sync_directory(self.config.consume)
        self.config.checkpoint("after_sync")
        self.transition(row, "COMMITTED")
        self.config.checkpoint("after_commit")
        self.clean(row)

    def reconcile(self, *, retiring=False):
        self._verified.clear()
        rows = {row["date"]: row for row in self.db.execute("SELECT * FROM archives")}
        archives = {}
        names = re.compile(re.escape(self.config.family) + r"-backup-([0-9]{8})", re.I)
        for path in self.config.consume.iterdir():
            self.budget.left()
            found = names.match(path.name)
            if not found:
                continue
            date = found[1]
            if path != self.final(date) or path.name != self.final(date).name or date not in rows:
                raise Fault("DRIFT")
            archives[date] = path
        workspaces = {self.work(row).name for row in rows.values()}
        for path in self.config.private.glob("op-*"):
            if path.name not in workspaces:
                raise Fault("DRIFT")
        for date, row in rows.items():
            self.budget.left()
            self.stored_request(row)
            state = row["state"]
            exists = date in archives
            if state == "PREPARED":
                _directory(self.work(row), private=True)
            elif state == "COMMITTED":
                if not exists:
                    raise Fault("DRIFT")
                with _open_tar(archives[date]) as handle:
                    self.verified(handle, row)
                    st = os.fstat(handle.fileno())
                    self._verified[date] = (st.st_dev, st.st_ino, row["size"], row["sha"])
            elif state == "RETIRING":
                if not retiring:
                    raise Fault("HOLD")
                if exists:
                    with _open_tar(archives[date]) as handle:
                        self.verified(handle, row)
            elif exists:
                raise Fault("DRIFT")
        for row in rows.values():
            if row["state"] == "PREPARED":
                with self.protection(self.stored_request(row)):
                    self.publish(row)
            elif row["state"] in ("COMMITTED", "INTENT"):
                self.clean(row)

    def committed(self):
        return tuple(
            Snapshot(*entry) for entry in self.db.execute(
                "SELECT date,sha,size FROM archives WHERE state='COMMITTED' ORDER BY date"
            )
        )

    @contextlib.contextmanager
    def protection(self, request):
        committed = self.committed()
        if (
            len(committed) >= KEEP_DATES or (committed and request.verb == "FULL")
            or any(entry.date >= request.date for entry in committed)
        ):
            authority = getattr(self.config.protect, "__self__", None)
            lease = (
                self.config.protect(request, committed, self.budget, verified_files=self._verified)
                if isinstance(authority, CoverageDirectory)
                else self.config.protect(request, committed, self.budget)
            )
            with lease as coverage:
                require_coverage(self.config.consumers, committed, coverage,
                                 self.config.now(), allow_pins=True)
                yield
        else:
            yield

    def receive(self, request, read, write):
        self.reconcile()
        row = self.get(request.date)
        if row is not None and row["sha"] != request.sha:
            raise Fault("CONFLICT")
        if row is not None and row["state"] == "RETIRED":
            return "RETIRED"
        if row is not None and row["state"] == "COMMITTED":
            if request.verb != "QUERY" and row["size"] != request.size:
                raise Fault("CONFLICT")
            return "ACK"
        if request.verb == "QUERY":
            return "ABSENT"
        if self.db.execute(
            "SELECT 1 FROM archives WHERE state='INTENT' AND date<>?", (request.date,)
        ).fetchone():
            raise Fault("HOLD")
        if row is not None and tuple(row[key] for key in ("size", "verb", "base_day", "base_sha", "patch_size")) != (
            request.size, request.verb, request.base_day, request.base_sha, request.patch_size,
        ):
            raise Fault("CONFLICT")
        if row is None:
            now = self.config.now()
            if now.utcoffset() != dt.timedelta(0):
                raise Fault("IO")
            age = (now.astimezone(self.config.zone).date() - day(request.date)).days
            if not 0 <= age <= 1:
                raise Fault("DATE")
        if request.size > self.config.max_tar or request.patch_size > self.config.max_patch:
            raise Fault("LIMIT")
        if request.verb == "DELTA" and (
            self.config.codec is None or max(request.size, request.patch_size) > self.config.codec.input_limit
        ):
            raise Fault("LIMIT")
        with contextlib.ExitStack() as leases:
            base_handle = None
            if request.verb == "DELTA":
                base = self.get(request.base_day)
                if base is None or base["state"] != "COMMITTED" or base["sha"] != request.base_sha:
                    raise Fault("BASE")
                if base["size"] > self.config.codec.input_limit:
                    raise Fault("LIMIT")
                base_handle = leases.enter_context(_open_tar(self.final(request.base_day)))
                self.verified(base_handle, base)
            leases.enter_context(self.protection(request))
            needed = request.size + request.patch_size + min(request.size, self.config.rules.max_database)
            if os.name == "nt" and base_handle is not None:
                needed += base["size"]
            if shutil.disk_usage(self.config.private).free < needed + self.config.min_free:
                raise Fault("SPACE")
            if row is None:
                row = self.reserve(request)
            self.config.checkpoint("after_intent")
            self.stream(row, request, base_handle, read, write)
        return "ACK"

    def stream(self, row, request, base_handle, read, write):
        work = self.work(row)
        work.mkdir(mode=0o700)
        sync_directory(self.config.private)
        complete = work / "complete"
        payload = work / "patch" if base_handle is not None else complete
        base_fd = None
        base = None
        if base_handle is not None:
            if os.name != "nt" and (Path("/proc/self/fd").is_dir() or Path("/dev/fd").is_dir()):
                base_fd = base_handle.fileno()
                base = self.final(request.base_day)
            else:
                base = work / "base"
                with open_private(base) as snapshot:
                    while block := base_handle.read(BLOCK):
                        self.budget.left()
                        snapshot.write(block)
        def receive_body():
            with open_private(payload) as output:
                write(b"READY\n")
                remaining = request.body_size
                while remaining:
                    self.budget.left()
                    block = read(min(BLOCK, remaining))
                    if not block:
                        raise Fault("BODY")
                    output.write(block)
                    remaining -= len(block)
                    self.config.checkpoint("during_body")
                if read(1):
                    raise Fault("BODY")
                output.flush()
                os.fsync(output.fileno())

        Job(receive_body).get(self.budget)
        if base_handle is not None:
            count = self.config.codec.apply(
                payload, base, complete, request.size, self.budget, decode=True, base_fd=base_fd,
            )
            if count != request.size:
                raise Fault("HASH")
        with _open_tar(complete) as archive:
            if measure(archive, self.budget, self.config.max_tar) != (request.size, request.sha):
                raise Fault("HASH")
            archive.seek(0)
            validate(archive, request.size, work, self.config.rules,
                     request.date, self.config.zone, self.budget)
        sync_directory(work)
        self.transition(row, "PREPARED")
        self.config.checkpoint("after_prepared")
        self.publish(row, checked=True)


@contextlib.contextmanager
def locked_store(config, budget):
    if os.name == "nt" and not config.process_only_lab:
        raise Fault("IO")
    consume = _directory(config.consume)
    private = _directory(config.private, private=True)
    if (
        consume.st_dev != private.st_dev
        or config.consume.is_relative_to(config.private)
        or config.private.is_relative_to(config.consume)
    ):
        raise Fault("DRIFT")
    journal = config.private / "journal.sqlite3"
    lock = config.private / "ingress.lock"
    for path in (journal, lock):
        if os.path.lexists(path) and not _real(path.lstat(), stat.S_ISREG):
            raise Fault("DRIFT")
    with exclusive(lock, lambda: 0):
        with contextlib.closing(sqlite3.connect(journal, timeout=0)) as db:
            yield Store(config, db, budget)


def prune(config, retire_authority):
    """Separate operator API. Ingress has no reference to retire_authority."""
    budget = Budget.start(config.seconds)
    with locked_store(config, budget) as store:
        if store.db.execute(
            "SELECT 1 FROM archives WHERE state IN ('INTENT','PREPARED')"
        ).fetchone():
            raise Fault("HOLD")
        store.reconcile(retiring=True)
        committed = store.committed()
        if len(committed) < KEEP_DATES:
            raise Fault("DRIFT")
        retiring = [Snapshot(*row) for row in store.db.execute(
            "SELECT date,sha,size FROM archives WHERE state='RETIRING' ORDER BY date"
        )]
        for snapshot in [*retiring, *committed[:-KEEP_DATES]]:
            if snapshot.date >= committed[-KEEP_DATES].date:
                raise Fault("DRIFT")
            with retire_authority(snapshot, budget) as coverage:
                require_coverage(config.consumers, [snapshot], coverage, config.now())
                row = store.get(snapshot.date)
                path = store.final(snapshot.date)
                budget.left()
                store.transition(row, "RETIRING")
                path.unlink(missing_ok=row["state"] == "RETIRING")
                sync_directory(config.consume)
                store.transition(row, "RETIRED")


def serve(config, command, read, write):
    """Read from and write to one connection. The command is only protocol data."""
    budget = Budget.start(config.seconds)
    try:
        request = parse(command)
        if request.verb == "QUERY" and Job(read, 1).get(budget):
            raise Fault("BODY")
        with locked_store(config, budget) as store:
            answer = store.receive(request, read, write)
            budget.left()
            Job(write, response(answer, request)).get(budget)
        return 0
    except LockBusy:
        code = "BUSY"
    except Fault as error:
        code = error.code
    except TimeoutError:
        code = "TIME"
    except OSError as error:
        code = "SPACE" if error.errno == errno.ENOSPC else "IO"
    except (sqlite3.DatabaseError, ValueError):
        code = "IO"
    try:
        write(f"ERR {code}\n".encode("ascii"))
    except OSError:
        pass
    return 1


def adopt_existing(config, *, allow_legacy=False):
    """Operator-only one-time migration adopting pre-H1 archives already in consume."""
    budget = Budget.start(config.seconds)
    names = re.compile(re.escape(config.family) + r"-backup-([0-9]{8})\.tar$", re.I)
    adopted = []
    with locked_store(config, budget) as store:
        if store.db.execute(
            "SELECT 1 FROM archives WHERE state IN ('INTENT','PREPARED','RETIRING')"
        ).fetchone():
            raise Fault("HOLD")
        existing_rows = {row["date"] for row in store.db.execute("SELECT date FROM archives")}
        candidates = []
        for path in sorted(config.consume.iterdir(), key=lambda p: p.name):
            budget.left()
            found = names.fullmatch(path.name)
            if not found:
                continue
            date = found[1]
            if path != store.final(date) or path.name != store.final(date).name:
                raise Fault("DRIFT")
            if date not in existing_rows:
                candidates.append((date, path))
        for date, path in candidates:
            token = uuid.uuid4().hex
            work = config.private / f"adopt-{token}"
            work.mkdir(mode=0o700)
            try:
                with _open_tar(path) as handle:
                    size, sha = measure(handle, budget, config.max_tar)
                    handle.seek(0)
                    validate(
                        handle, size, work, config.rules, date, config.zone, budget,
                        allow_legacy=allow_legacy,
                    )
                with store.db:
                    store.db.execute(
                        "INSERT INTO archives VALUES (?, ?, ?, 'FULL', '', '', 0, ?, 'COMMITTED')",
                        (date, sha, size, token),
                    )
                sync_directory(config.private)
                adopted.append(Snapshot(date, sha, size))
            finally:
                shutil.rmtree(work, ignore_errors=True)
        store.reconcile()
    return tuple(adopted)
