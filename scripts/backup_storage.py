"""Filesystem primitives and operator coverage authority shared by backup processes."""

from __future__ import annotations

import contextlib
import datetime as dt
import errno
import json
import os
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from backup_h1 import DAY, LABEL, SHA, Fault, measure


class LockBusy(Exception):
    pass


@dataclass(frozen=True)
class Snapshot:
    date: str
    sha: str
    size: int


@dataclass(frozen=True)
class BackendReceipt:
    consumer: str
    date: str
    sha: str
    snapshot_id: str
    at: dt.datetime
    read_sha: str
    restore_ok: bool


@dataclass(frozen=True)
class SourcePin:
    consumer: str
    date: str
    sha: str
    effective_source: str


@dataclass(frozen=True)
class Coverage:
    receipts: tuple[BackendReceipt, ...] = ()
    pins: tuple[SourcePin, ...] = ()


def validate_consumers(values):
    if not isinstance(values, (list, tuple)) or len(values) < 2:
        raise ValueError("consumidores H1")
    result = []
    for item in values:
        if not isinstance(item, str) or not LABEL.fullmatch(item):
            raise ValueError("consumidores H1")
        result.append(item)
    if len(set(result)) != len(result):
        raise ValueError("consumidores H1")
    return tuple(result)


def require_coverage(consumers, snapshots, coverage, now, *, allow_pins=False):
    """The caller holds an independent authority's lease during the whole operation."""
    if len(set(consumers)) != len(consumers) or len(consumers) < 2 or not isinstance(coverage, Coverage):
        raise Fault("HOLD")
    expected = {(consumer, snap.date, snap.sha) for consumer in consumers for snap in snapshots}
    observed = {
        (entry.consumer, entry.date, entry.sha)
        for entry in coverage.receipts
        if entry.snapshot_id and entry.at.utcoffset() == dt.timedelta(0)
        and entry.at <= now and entry.read_sha == entry.sha and entry.restore_ok is True
    }
    if allow_pins:
        observed.update(
            (pin.consumer, pin.date, pin.sha) for pin in coverage.pins if pin.effective_source
        )
    elif coverage.pins:
        raise Fault("HOLD")
    if not expected <= observed:
        raise Fault("HOLD")


def _is_reparse(status):
    return bool(getattr(status, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _owned_safe(status):
    return os.name == "nt" or (status.st_uid in (0, os.geteuid()) and not (status.st_mode & 0o022))


def _check_operator_dir(path):
    try:
        status = path.lstat()
        resolved = path.resolve(strict=True)
    except OSError:
        raise Fault("HOLD") from None
    if not stat.S_ISDIR(status.st_mode) or _is_reparse(status) or resolved != path or not _owned_safe(status):
        raise Fault("HOLD")
    return status


def _open_operator_file(path, *, max_bytes=16_384, owner_only=True):
    try:
        before = path.lstat()
        resolved = path.resolve(strict=True)
    except FileNotFoundError:
        return None
    except OSError:
        raise Fault("HOLD") from None
    if (
        not stat.S_ISREG(before.st_mode) or _is_reparse(before) or resolved != path
        or (owner_only and not _owned_safe(before))
    ):
        raise Fault("HOLD")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError:
        raise Fault("HOLD") from None
    handle = os.fdopen(fd, "rb")
    try:
        after = os.fstat(handle.fileno())
        if (
            not os.path.samestat(before, after)
            or (max_bytes is not None and after.st_size > max_bytes)
            or (owner_only and not _owned_safe(after))
        ):
            handle.close()
            raise Fault("HOLD")
    except Exception:
        handle.close()
        raise
    return handle


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("JSON duplicado")
        result[key] = value
    return result


def _parse_utc(value):
    if not isinstance(value, str):
        raise Fault("HOLD")
    try:
        instant = dt.datetime.fromisoformat(value)
    except ValueError:
        raise Fault("HOLD") from None
    if instant.utcoffset() != dt.timedelta(0):
        raise Fault("HOLD")
    return instant


@contextlib.contextmanager
def shared_lease(path, remaining):
    """Hold a shared operator lease without requiring write access on POSIX."""
    try:
        before = path.lstat()
        resolved = path.resolve(strict=True)
    except OSError:
        raise Fault("HOLD") from None
    if not stat.S_ISREG(before.st_mode) or _is_reparse(before) or resolved != path or not _owned_safe(before):
        raise Fault("HOLD")
    if os.name == "nt":
        with exclusive(path, remaining):
            yield
        return
    import fcntl

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        raise Fault("HOLD") from None
    try:
        if not os.path.samestat(before, os.fstat(fd)):
            raise Fault("HOLD")
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError as error:
            if error.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise LockBusy from error
            raise Fault("HOLD") from error
        yield
    finally:
        os.close(fd)


RECEIPT_KEYS = frozenset({
    "kind", "origin", "family", "consumer", "date", "sha", "size",
    "snapshot_id", "at", "read_sha", "restore_ok",
})
PIN_KEYS = frozenset({
    "kind", "origin", "family", "consumer", "date", "sha", "size",
    "effective_source", "at",
})


@dataclass(frozen=True)
class CoverageDirectory:
    """Operator-owned evidence directory linking consumer receipts and verified source pins."""

    root: Path
    origin: str
    family: str
    consumers: tuple[str, ...]
    max_tar: int
    now: Callable[[], dt.datetime]

    def __post_init__(self):
        if not self.root.is_absolute():
            raise ValueError("directorio de cobertura H1")
        if not LABEL.fullmatch(self.origin) or not LABEL.fullmatch(self.family):
            raise ValueError("identidad H1")
        validate_consumers(self.consumers)
        if type(self.max_tar) is not int or self.max_tar <= 0:
            raise ValueError("limites H1")

    def _load_record(self, consumer, snapshot, current_now, budget, stack, *, allow_pins, verified_files):
        consumer_dir = self.root / consumer
        if not os.path.lexists(consumer_dir):
            return None
        _check_operator_dir(consumer_dir)
        handle = _open_operator_file(consumer_dir / f"{snapshot.date}.json", max_bytes=16_384, owner_only=True)
        if handle is None:
            return None
        with handle:
            raw = handle.read(16_385)
        if len(raw) > 16_384:
            raise Fault("HOLD")
        try:
            record = json.loads(raw, object_pairs_hook=_unique_pairs)
        except (ValueError, UnicodeDecodeError):
            raise Fault("HOLD") from None
        if not isinstance(record, dict):
            raise Fault("HOLD")
        kind = record.get("kind")
        if (
            record.get("origin") != self.origin
            or record.get("family") != self.family
            or record.get("consumer") != consumer
            or record.get("date") != snapshot.date
            or record.get("sha") != snapshot.sha
            or type(record.get("size")) is not int
            or record.get("size") != snapshot.size
        ):
            raise Fault("HOLD")
        if kind == "receipt":
            if set(record) != RECEIPT_KEYS:
                raise Fault("HOLD")
            at = _parse_utc(record["at"])
            snapshot_id = record["snapshot_id"]
            read_sha = record["read_sha"]
            restore_ok = record["restore_ok"]
            if (
                not isinstance(snapshot_id, str) or not snapshot_id
                or not isinstance(read_sha, str) or read_sha != snapshot.sha
                or restore_ok is not True or at > current_now
            ):
                raise Fault("HOLD")
            return BackendReceipt(consumer, snapshot.date, snapshot.sha, snapshot_id, at, read_sha, True)
        if kind == "pin":
            if not allow_pins:
                raise Fault("HOLD")
            extra = set(record) - PIN_KEYS
            if extra - {"expires_at"} or not PIN_KEYS <= set(record):
                raise Fault("HOLD")
            at = _parse_utc(record["at"])
            if at > current_now:
                raise Fault("HOLD")
            if "expires_at" in record:
                if current_now > _parse_utc(record["expires_at"]):
                    raise Fault("HOLD")
            source_value = record["effective_source"]
            if not isinstance(source_value, str) or not source_value:
                raise Fault("HOLD")
            source_path = Path(source_value)
            if not source_path.is_absolute():
                raise Fault("HOLD")
            pinned = _open_operator_file(source_path, max_bytes=None, owner_only=False)
            if pinned is None:
                raise Fault("HOLD")
            stack.enter_context(pinned)
            st = os.fstat(pinned.fileno())
            verified = verified_files.get(snapshot.date) if verified_files else None
            if verified != (st.st_dev, st.st_ino, snapshot.size, snapshot.sha):
                if st.st_size != snapshot.size or measure(pinned, budget, self.max_tar) != (snapshot.size, snapshot.sha):
                    raise Fault("HOLD")
            return SourcePin(consumer, snapshot.date, snapshot.sha, str(source_path))
        raise Fault("HOLD")

    @contextlib.contextmanager
    def lease(self, snapshots, budget, *, allow_pins, now=None, verified_files=None):
        current_now = self.now() if now is None else now
        if current_now.utcoffset() != dt.timedelta(0):
            raise Fault("IO")
        _check_operator_dir(self.root)
        with contextlib.ExitStack() as stack:
            stack.enter_context(shared_lease(self.root / "authority.lock", budget.left))
            receipts = []
            pins = []
            for consumer in self.consumers:
                for snapshot in snapshots:
                    budget.left()
                    entry = self._load_record(
                        consumer, snapshot, current_now, budget, stack,
                        allow_pins=allow_pins, verified_files=verified_files,
                    )
                    if isinstance(entry, BackendReceipt):
                        receipts.append(entry)
                    elif isinstance(entry, SourcePin):
                        pins.append(entry)
            coverage = Coverage(receipts=tuple(receipts), pins=tuple(pins))
            require_coverage(self.consumers, snapshots, coverage, current_now, allow_pins=allow_pins)
            yield coverage

    def protect_ingress(self, request, snapshots, budget, *, verified_files=None):
        return self.lease(snapshots, budget, allow_pins=True, verified_files=verified_files)

    def authorize_full(self, pending, budget, *, now=None):
        base = pending["base"]
        return self.lease([Snapshot(base["date"], base["sha"], base["size"])], budget, allow_pins=True, now=now)

    def retire(self, snapshot, budget, *, now=None):
        return self.lease([snapshot], budget, allow_pins=False, now=now)


@contextlib.contextmanager
def exclusive(path, remaining, wait=False):
    """A persistent lock file. Never unlink it, even after an interrupted run."""
    with path.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt

            def lock():
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            def lock():
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        while True:
            try:
                lock()
                break
            except OSError as error:
                if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                left = remaining()
                if not wait or left <= 0:
                    raise LockBusy from error
                time.sleep(min(left, 0.05))
        yield


def sync_directory(path):
    if os.name == "nt":
        # Windows local sender recovery checks the journal against physical files.
        # The POSIX receiver additionally requires directory fsync for publication.
        return
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
