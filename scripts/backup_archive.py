"""Validate the complete, uncompressed H1 tar before publication."""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import json
import re
import sqlite3
import tarfile
from dataclasses import dataclass

from backup_h1 import BLOCK, SHA, Fault

REQUIRED = frozenset({
    "home/.env", "home/config.yaml", "home/auth.json", "home/kanban.db",
    "home/backup-key/id_ed25519",
})
MAUSBOT_REQUIRED = frozenset({
    "mausbot/bots.json",
    "mausbot/messages.db",
    "mausbot/runtime.db",
    "mausbot/registry.db",
})
MAUSBOT_REQUIRED_DBS = frozenset({
    "mausbot/messages.db",
    "mausbot/runtime.db",
    "mausbot/registry.db",
})
SQLITE_HEADER = b"SQLite format 3\x00"
ZERO = bytes(512)
DOS_DEVICE = re.compile(r"(?i)(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³])")


@dataclass(frozen=True)
class ArchiveRules:
    required: frozenset[str] = REQUIRED
    required_databases: frozenset[str] = frozenset({"home/kanban.db"})
    profile_prefix: str = "home/profiles/"
    roots: tuple[str, ...] = ("home", "user")
    max_members: int = 100_000
    max_manifest: int = 24 << 20
    max_database: int = 512 << 20


def rules_for_family(family: str) -> ArchiveRules:
    if family == "hermes":
        return ArchiveRules()
    if family == "mausbot":
        return ArchiveRules(
            required=MAUSBOT_REQUIRED,
            required_databases=MAUSBOT_REQUIRED_DBS,
            profile_prefix="",
            roots=("mausbot", "companion", "workspace", "roaming"),
        )
    raise ValueError(f"familia H1 desconocida: {family}")


def unique_json(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("JSON duplicado")
        result[name] = value
    return result


def _read(handle, size, budget):
    budget.left()
    data = handle.read(size)
    if len(data) != size:
        raise Fault("ARCHIVE")
    return data


def _name(name, rules, *, allow_legacy=False):
    if name == "manifest.json":
        return
    parts = name.split("/")
    if len(parts) < 2 or parts[0] not in rules.roots or len(name) > 8192:
        raise Fault("ARCHIVE")
    for part in parts:
        if (
            not part or part in (".", "..") or part.endswith((".", " "))
            or re.search(r'[<>:"\\|?*\x00-\x1f\x7f]', part)
            or DOS_DEVICE.fullmatch(part.partition(".")[0].rstrip())
        ):
            raise Fault("ARCHIVE")
    if not allow_legacy and parts[-1].lower().endswith(("-wal", "-shm", "-journal")):
        raise Fault("ARCHIVE")


def _pax_path(data):
    # Python's format-1 producer emits a local, UTF-8 path override for
    # long or non-ASCII names. Header types that can change data are refused.
    match = re.fullmatch(rb"([1-9][0-9]*) path=([^\x00\r\n]+)\n", data)
    if not match or int(match[1]) != len(data):
        raise Fault("ARCHIVE")
    return match[2].decode("utf-8")


def _padding(handle, size, budget):
    pad = (-size) % 512
    if _read(handle, pad, budget) != ZERO[:pad]:
        raise Fault("ARCHIVE")


def _integrity(path, budget):
    uri = path.resolve().as_uri() + "?mode=ro&immutable=1"
    try:
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=0)) as db:
            db.set_progress_handler(lambda: int(budget.end <= budget.clock()), 1000)
            if db.execute("pragma integrity_check(1)").fetchall() != [("ok",)]:
                raise Fault("ARCHIVE")
    except sqlite3.DatabaseError:
        budget.left()
        raise Fault("ARCHIVE") from None
    budget.left()


def _member(handle, info, scratch, rules, budget):
    initial = _read(handle, min(len(SQLITE_HEADER), info.size), budget)
    is_db = initial == SQLITE_HEADER
    digest = hashlib.sha256(initial)
    path = scratch / "check.sqlite"
    if is_db and info.size > rules.max_database:
        raise Fault("LIMIT")
    try:
        with path.open("xb") if is_db else contextlib.nullcontext() as database:
            if database is not None:
                database.write(initial)
            remaining = info.size - len(initial)
            while remaining:
                data = _read(handle, min(BLOCK, remaining), budget)
                digest.update(data)
                if database is not None:
                    database.write(data)
                remaining -= len(data)
        if is_db:
            _integrity(path, budget)
    finally:
        if is_db:
            path.unlink(missing_ok=True)
    return (info.size, digest.hexdigest(), is_db)


def _manifest(data, inventory, rules, requested_date, zone, *, allow_legacy=False):
    manifest = json.loads(data, object_pairs_hook=unique_json)
    if type(manifest["format"]) is not int or manifest["format"] != 1:
        raise Fault("ARCHIVE")
    created = dt.datetime.fromisoformat(manifest["created"])
    if created.utcoffset() != dt.timedelta(0) or created.astimezone(zone).strftime("%Y%m%d") != requested_date:
        raise Fault("ARCHIVE")
    if not isinstance(manifest["unreadable"], list) or not isinstance(manifest["skipped"], list):
        raise Fault("ARCHIVE")
    if not allow_legacy and manifest["unreadable"] != []:
        raise Fault("ARCHIVE")
    if not isinstance(manifest["files"], list) or len(manifest["files"]) != len(inventory):
        raise Fault("ARCHIVE")
    records = {}
    for file in manifest["files"]:
        name, size, sha, sqlite = (file[key] for key in ("path", "size", "sha256", "sqlite"))
        if (
            name in records or type(size) is not int or type(sqlite) is not bool
            or not re.fullmatch(SHA, sha)
        ):
            raise Fault("ARCHIVE")
        records[name] = (size, sha, sqlite)
    if records != inventory or not rules.required <= records.keys():
        raise Fault("ARCHIVE")
    for db_name in rules.required_databases:
        if db_name in rules.required and not records[db_name][2]:
            raise Fault("ARCHIVE")
    for name in records:
        if rules.profile_prefix and name.startswith(rules.profile_prefix):
            profile, sep, _ = name[len(rules.profile_prefix):].partition("/")
            if sep and profile and not profile.startswith("."):
                if f"{rules.profile_prefix}{profile}/config.yaml" not in records:
                    raise Fault("ARCHIVE")


def validate(handle, size, scratch, rules, date, zone, budget, *, allow_legacy=False):
    """Handle is the pinned archive that was measured, positioned at byte zero."""
    inventory = {}
    files = set()
    directories = {}
    manifest = None
    override = None
    try:
        while True:
            block = _read(handle, 512, budget)
            if block == ZERO:
                tail = size - handle.tell()
                if override or tail < 512 or tail > 10_240 or tail % 512:
                    raise Fault("ARCHIVE")
                if _read(handle, tail, budget) != bytes(tail) or handle.read(1):
                    raise Fault("ARCHIVE")
                break
            info = tarfile.TarInfo.frombuf(block, "utf-8", "strict")
            if info.size < 0 or info.size > size - handle.tell():
                raise Fault("ARCHIVE")
            if info.type == tarfile.XHDTYPE and override is None and info.size <= 16_384:
                override = _pax_path(_read(handle, info.size, budget))
                _padding(handle, info.size, budget)
                continue
            if info.type not in (tarfile.REGTYPE, tarfile.AREGTYPE):
                raise Fault("ARCHIVE")
            name = override or info.name
            override = None
            _name(name, rules, allow_legacy=allow_legacy)
            key = name.casefold()
            parents = [name[:index] for index, char in enumerate(name) if char == "/"]
            if key in files or key in directories:
                raise Fault("ARCHIVE")
            for parent in parents:
                folded = parent.casefold()
                if folded in files or directories.setdefault(folded, parent) != parent:
                    raise Fault("ARCHIVE")
            files.add(key)
            if len(files) > rules.max_members:
                raise Fault("LIMIT")
            if name == "manifest.json":
                if info.size > rules.max_manifest:
                    raise Fault("LIMIT")
                manifest = _read(handle, info.size, budget)
            else:
                inventory[name] = _member(handle, info, scratch, rules, budget)
            _padding(handle, info.size, budget)
        _manifest(manifest, inventory, rules, date, zone, allow_legacy=allow_legacy)
        budget.left()
    except (ValueError, TypeError, KeyError, OverflowError, tarfile.TarError, RecursionError):
        raise Fault("ARCHIVE") from None
