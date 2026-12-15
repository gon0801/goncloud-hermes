"""Respaldo completo de Hermes para reinstalar en otra PC.

Empaqueta Hermes y los logins del enrutador en un tar sin comprimir. H1 se
selecciona de forma explicita. La poda requiere evidencia de los consumidores.
El cron usa la linea "ERROR ..." y el codigo 1 para comunicar un fallo.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import fnmatch
import hashlib
import json
import os
import platform
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath

import backup_incremental
from backup_archive import REQUIRED, SQLITE_HEADER
from backup_h1 import Fault, open_private
from backup_storage import LockBusy, exclusive, sync_directory

MANIFEST = "manifest.json"
UPLOAD_ATTEMPTS = 3
DEFAULT_SERVER = "clawbackup@10.13.13.1"
# Hermes kills a no_agent cron script at 3600 s; stop first so the error line
# still reaches the owner.
DEFAULT_BUDGET = 3300


class BackupError(Exception):
    pass


def long_path(path):
    """A Windows path in extended-length form, which lifts the 260-char limit.

    That form turns off Windows' own normalization, so only an absolute path
    gets it; resolved paths, as every caller passes, have no "." or "..".
    """
    text = str(PureWindowsPath(path))
    if text.startswith("\\\\?\\") or not PureWindowsPath(text).is_absolute():
        return text
    if text.startswith("\\\\"):
        return "\\\\?\\UNC\\" + text[2:]
    return "\\\\?\\" + text


def native(path):
    """The form of path that every file operation under a root uses."""
    return Path(long_path(path)) if os.name == "nt" else Path(path)


@dataclass(frozen=True)
class Deadline:
    """When the run must stop so its error line beats the cron's kill."""

    at: float
    budget: float
    clock: object

    def left(self):
        return self.at - self.clock()

    def check(self, doing):
        if self.left() <= 0:
            raise BackupError(
                f"se acabo el tiempo (--budget {self.budget:.0f} s) {doing}"
            )


@dataclass(frozen=True)
class Rule:
    """Decides a path under one root ("home" or "user").

    The pattern is a posix path relative to the root matched segment by
    segment ("*" stays inside one segment; a leading "**/" matches at any
    depth) and covers everything below what it names. A small_file rule names
    only files of at most SMALL_FILE bytes at exactly its depth. The last
    matching rule wins. A path no rule names is not visited, unless a keep
    rule names something below it.
    """

    root: str
    pattern: str
    keep: bool
    reason: str
    small_file: bool = False


SMALL_FILE = 1_000_000
USER_FILE_LIMIT = 20_000_000
USER_TOTAL_LIMIT = 200_000_000

_REINSTALL = "el instalador oficial lo recrea en el commit fijado"
_CACHE = "cache que Hermes vuelve a llenar"
_OLD = "copias viejas; este archivo las reemplaza"
_LIVE = "candado de un proceso vivo"
_LOGS = "bitacoras; no hacen falta para reinstalar"

# Each profiles/<name>/ is a full HERMES_HOME, so these apply at both levels.
HERMES_HOME_DROPS = (
    ("hermes-agent", _REINSTALL),
    ("tools", _REINSTALL),
    ("installs", _REINSTALL),
    ("node", _REINSTALL),
    ("bin", _REINSTALL),
    ("cache", _CACHE),
    ("image_cache", _CACHE),
    ("audio_cache", _CACHE),
    ("lsp", "cache de los servidores de lenguaje; se recrea"),
    ("logs", _LOGS),
    ("backups", _OLD),
    ("recovery-backups", _OLD),
    ("state-snapshots", _OLD),
    ("locks", "candados de procesos vivos"),
    ("auth.lock", _LIVE),
    ("*.env.lock", _LIVE),
    ("*.live-probe.lock", _LIVE),
    ("*.dispatch-*.lock", _LIVE),
)

# The router's CLIs: their installers recreate everything but the login, the
# settings and what the owner wrote, which is all that is kept.
CLI_HOMES = (
    (".claude", "Claude Code"),
    (".codex", "Codex"),
    (".grok", "Grok"),
    (".kimi", "Kimi"),
    (".kimi-code", "Kimi Code"),
    (".config/opencode", "OpenCode"),
    (".local/share/opencode", "OpenCode"),
)
CLI_OWNER_DIRS = (
    "agent",
    "agents",
    "command",
    "commands",
    "credentials",
    "hooks",
    "memories",
    "memory",
    "memory-archive",
    "prompts",
    "rules",
    "skills",
    "skills-inactive",
)
_SESSIONS = "historial de sesiones; puede pesar GB"
CLI_DROPS = (
    ("packages", "binarios de la CLI; su instalador los recrea"),
    ("plugins", "plugins; se reinstalan desde la configuracion"),
    ("sessions", _SESSIONS),
    ("projects", _SESSIONS),
    ("file-history", _SESSIONS),
    ("storage", _SESSIONS),
    ("cache", "cache que la CLI vuelve a llenar"),
    ("marketplace-cache", "cache que la CLI vuelve a llenar"),
    ("downloads", "descargas que la CLI vuelve a bajar"),
    ("bin", "binarios de la CLI; su instalador los recrea"),
    (".sandbox-bin", "binarios de la CLI; su instalador los recrea"),
    (".tmp", "temporales"),
    ("tmp", "temporales"),
    ("log", _LOGS),
    ("logs", _LOGS),
)


def _hermes_home_rules():
    yield Rule("home", "", True, "estado de Hermes")
    for name, reason in HERMES_HOME_DROPS:
        yield Rule("home", name, False, reason)
        yield Rule("home", f"profiles/*/{name}", False, reason)
    yield Rule("home", "**/*.pid", False, "pid de un proceso vivo")
    # Ronda 19-oct-2026 (OK DG): repo git del plugin jev; su index lo bloquea
    # un proceso vivo y el plugin se vuelve a clonar desde su remoto.
    yield Rule(
        "home",
        "profiles/claw/plugins/jev/.git",
        False,
        "repo git del plugin jev; se reclona desde su remoto",
    )


def _user_rules():
    for path, name in CLI_HOMES:
        yield Rule(
            "user",
            path,
            False,
            f"{name} lo recrea al reinstalarse; solo entran su login, sus ajustes "
            "(archivos sueltos de hasta 1 MB) y lo que escribio el dueno",
        )
        for child, reason in CLI_DROPS:
            yield Rule("user", f"{path}/{child}", False, reason)
        yield Rule(
            "user", f"{path}/*", True, f"login y ajustes de {name}", small_file=True
        )
        for child in CLI_OWNER_DIRS:
            yield Rule(
                "user", f"{path}/{child}", True, f"lo escribio el dueno de {name}"
            )
    yield Rule("user", ".claude.json", True, "login y ajustes de Claude Code")
    yield Rule(
        "user", "AppData/Roaming/himalaya", True, "cuentas de correo de himalaya"
    )
    yield Rule(
        "user",
        ".config/himalaya/secrets",
        True,
        "contraseñas de aplicación de las cuentas de himalaya",
    )
    yield Rule("user", ".gitconfig", True, "identidad de git del autoactualizador")
    yield Rule("user", ".ssh", True, "llave con que el autoactualizador hace push")
    yield Rule("user", "**/node_modules", False, "dependencias que la CLI reinstala")
    yield Rule("user", "**/*.log", False, _LOGS)
    yield Rule("user", "**/*.bak*", False, _OLD)
    yield Rule("user", "**/history.jsonl", False, _SESSIONS)
    yield Rule("user", "**/session_index.jsonl", False, _SESSIONS)
    yield Rule("user", ".codex/*.sqlite*", False, _SESSIONS)
    yield Rule("user", ".local/share/opencode/*.db*", False, _SESSIONS)
    yield Rule(
        "user",
        ".claude/plugins/known_marketplaces.json",
        True,
        "de donde Claude Code reinstala los plugins de settings.json",
    )


RULES = (*_hermes_home_rules(), *_user_rules())

# A live process holds or rewrites these, so failing to read one is expected
# and only recorded as skipped. Any other unreadable path fails the run.
_LIVE_FILE = "archivo de un proceso vivo"
TRANSIENT = (
    ("**/*.sock", _LIVE_FILE),
    ("**/*.guard", _LIVE_FILE),
    ("**/*.tmp", "temporal"),
    ("**/*.tmp-*", "temporal"),
    ("**/.sqlite-maintenance.lock", _LIVE_FILE),
    # Held by the running Hermes gateway and its kanban dispatcher (seen on the PC).
    ("**/gateway.lock", _LIVE_FILE),
    ("**/.dispatcher.lock", _LIVE_FILE),
    # Punto 12 (2026-10-16): lock de la boveda, lo sostiene un proceso vivo.
    ("**/vault/.vault.lock", _LIVE_FILE),
    # 2026-12-13, con el visto de David: candados de 0 bytes que sostienen los
    # provider-plugins vivos desde que arranca el gateway (owned-*/owner.lock).
    ("**/provider-plugins/owned-*/owner.lock", _LIVE_FILE),
    # Carpeta vacia (0 archivos) con ACL solo SYSTEM/Administrators: el usuario
    # no puede listarla y no hay nada que copiar; no cuenta como "sin leer".
    ("pending_messages", "carpeta vacia sin permiso de listado (0 archivos)"),
)
RECENT_OUTPUT = "**/cron/output"
RECENT_SECONDS = 60


def _segments_match(pattern, parts):
    return len(parts) >= len(pattern) and all(
        fnmatch.fnmatchcase(part.lower(), want.lower())
        for part, want in zip(parts, pattern)
    )


def _pattern_matches(pattern, parts):
    if pattern.startswith("**/"):
        tail = pattern[3:].split("/")
        return any(_segments_match(tail, parts[i:]) for i in range(len(parts)))
    return _segments_match(pattern.split("/") if pattern else [], parts)


def _matches(rule, parts, size):
    if rule.small_file and (
        size is None or size > SMALL_FILE or len(parts) != len(rule.pattern.split("/"))
    ):
        return False
    return _pattern_matches(rule.pattern, parts)


def _transient_reason(path, parts):
    for pattern, reason in TRANSIENT:
        if _pattern_matches(pattern, parts):
            return reason
    if _pattern_matches(RECENT_OUTPUT, parts):
        try:
            age = time.time() - os.stat(path).st_mtime
        except OSError:
            return None
        if age < RECENT_SECONDS:
            return "salida de un cron que se estaba escribiendo"
    return None


def decide(root, parts, size=None):
    """The rule that owns this path, or None when no rule names it.

    size is the file's size in bytes, or None for a directory.
    """
    owner = None
    for rule in RULES:
        if rule.root == root and _matches(rule, parts, size):
            owner = rule
    return owner


def _leads_to_keep(root, parts):
    """Whether a keep rule names something strictly below this directory."""
    for rule in RULES:
        if rule.root != root or not rule.keep or rule.pattern.startswith("**/"):
            continue
        pattern = rule.pattern.split("/") if rule.pattern else []
        if len(pattern) > len(parts) and _segments_match(pattern[: len(parts)], parts):
            return True
    return False


@dataclass(frozen=True)
class Item:
    arcname: str
    path: Path
    size: int
    sqlite: bool


@dataclass
class Selection:
    items: list = field(default_factory=list)
    skipped: list = field(default_factory=list)
    unreadable: list = field(default_factory=list)
    problems: list = field(default_factory=list)

    def cannot_read(self, arcname, path, error, *, allow_disappeared=True):
        reason = _transient_reason(path, tuple(arcname.split("/")[1:]))
        if not reason and allow_disappeared and isinstance(error, FileNotFoundError):
            # Punto 12: el archivo desaparecio entre listar y leer (p. ej. salida
            # de cron podada); un archivo que ya no existe no es dato perdido.
            reason = "desaparecio durante la copia"
        if reason:
            self.skipped.append({"path": arcname, "reason": reason})
        else:
            self.unreadable.append(
                {"path": arcname, "error": error.strerror or str(error)}
            )


def _is_link(status):
    return stat.S_ISLNK(status.st_mode) or bool(
        getattr(status, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _megabytes(size):
    if size < 1_000_000:
        return f"{size / 1000:.0f} KB"
    return f"{size / 1_000_000:.0f} MB"


def _bound_user_side(selection):
    """Leave out oversized user files and report what breaks the limits."""
    kept, user_total = [], 0
    for item in selection.items:
        if item.arcname.startswith("user/") and item.size > USER_FILE_LIMIT:
            selection.skipped.append(
                {"path": item.arcname, "reason": "pasa del tope por archivo"}
            )
            selection.problems.append(
                f"{item.arcname} pesa {_megabytes(item.size)} (tope "
                f"{_megabytes(USER_FILE_LIMIT)} por archivo del perfil de usuario) y "
                "quedo fuera; si es una cache nueva agrega una regla"
            )
            continue
        if item.arcname.startswith("user/"):
            user_total += item.size
        kept.append(item)
    selection.items = kept
    if user_total > USER_TOTAL_LIMIT:
        biggest = max(
            (item for item in kept if item.arcname.startswith("user/")),
            key=lambda item: item.size,
        )
        selection.problems.append(
            f"el perfil de usuario suma {_megabytes(user_total)} (tope "
            f"{_megabytes(USER_TOTAL_LIMIT)}); el archivo mas grande es "
            f"{biggest.arcname} ({_megabytes(biggest.size)})"
        )


def collect(roots, deadline, avoid=()):
    """Every file the rules keep under each root, and what they skip."""
    selection = Selection()
    avoid = {native(path).resolve() for path in avoid}

    def skip(arcname, reason):
        selection.skipped.append({"path": arcname, "reason": reason})

    def visit(root, path, parts, metadata):
        arcname = "/".join((root, *parts))
        deadline.check(f"juntando {arcname}")
        try:
            status = metadata()
        except OSError as error:
            selection.cannot_read(arcname, path, error, allow_disappeared=False)
            return
        is_dir = stat.S_ISDIR(status.st_mode)
        size = None if is_dir else status.st_size
        rule = decide(root, parts, size)
        leads = is_dir and _leads_to_keep(root, parts)
        if rule is None and not leads:
            return
        if _is_link(status):
            skip(arcname, "enlace; no se sigue")
            return
        if rule is not None and not rule.keep and not leads:
            skip(arcname, rule.reason)
            return
        if (
            is_dir and root == "home" and len(parts) == 3
            and tuple(part.lower() for part in parts[:2]) == ("runtime", "provider-plugins")
            and parts[2].lower().startswith("owned-")
        ):
            skip(arcname, "directorio temporal de un provider plugin vivo")
            return
        if path in avoid:
            skip(arcname, "carpeta de los respaldos")
            return
        if not is_dir:
            if not stat.S_ISREG(status.st_mode):
                selection.cannot_read(arcname, path, OSError("tipo de archivo no regular"))
                return
            selection.items.append(Item(arcname, path, size, False))
            return
        try:
            with os.scandir(path) as directory:
                entries = []
                for entry in directory:
                    deadline.check(f"listando {arcname}")
                    entries.append(entry)
        except OSError as error:
            selection.cannot_read(arcname, path, error, allow_disappeared=False)
            return
        for entry in sorted(entries, key=lambda child: child.name):
            child = (*parts, entry.name)
            tentative = decide(root, child, 0)
            if not _leads_to_keep(root, child) and (tentative is None or not tentative.keep):
                if tentative is not None:
                    skip("/".join((root, *child)), tentative.reason)
                continue
            visit(
                root, Path(entry.path), child, lambda: entry.stat(follow_symlinks=False),
            )

    for root, base in roots.items():
        base = native(Path(os.path.abspath(base)))

        def directory_status():
            status = base.lstat()
            if _is_link(status) or not stat.S_ISDIR(status.st_mode):
                raise OSError("se requiere un directorio real")
            return status

        visit(root, base, (), directory_status)

    # The owning path sorts before its sidecars. A live SQLite sidecar can
    # be locked even though the read-only online backup works.
    databases = set()
    kept = {}
    for item in sorted(selection.items, key=lambda item: item.arcname):
        deadline.check(f"clasificando {item.arcname}")
        owner = re.sub(r"-(wal|shm|journal)$", "", item.arcname, flags=re.IGNORECASE)
        if owner != item.arcname:
            reason = "va dentro de la copia de su base" if owner in databases else "auxiliar SQLite sin su base"
            skip(item.arcname, reason)
            continue
        try:
            with item.path.open("rb") as handle:
                sqlite = handle.read(len(SQLITE_HEADER)) == SQLITE_HEADER
        except OSError as error:
            selection.cannot_read(item.arcname, item.path, error)
            continue
        if sqlite:
            databases.add(item.arcname)
        kept[item.arcname] = Item(item.arcname, item.path, item.size, sqlite)
    selection.items = [kept[item.arcname] for item in selection.items if item.arcname in kept]
    _bound_user_side(selection)
    return selection


def copy_sqlite(source, target, arcname, deadline):
    """Online backup (includes WAL content), then integrity_check the copy."""
    operation = f"copiando SQLite {arcname}"
    deadline.check(operation)
    # pathlib's UNC URI for extended Windows paths does not name a local SQLite file.
    local_source = str(source)
    if os.name == "nt" and local_source.startswith("\\\\?\\"):
        local_source = local_source[4:]
        if local_source.startswith("UNC\\"):
            local_source = "\\\\" + local_source[4:]
    uri = Path(local_source).absolute().as_uri() + "?mode=ro"
    try:
        with (
            contextlib.closing(sqlite3.connect(uri, uri=True, timeout=0)) as live,
            contextlib.closing(sqlite3.connect(str(target), timeout=0)) as copy,
        ):
            live.backup(
                copy, pages=64, sleep=min(0.02, max(0, deadline.left())),
                progress=lambda *_: deadline.check(operation),
            )
            copy.set_progress_handler(lambda: deadline.left() <= 0, 1000)
            if copy.execute("pragma journal_mode=delete").fetchone() != ("delete",):
                raise BackupError(f"no se pudo cerrar el WAL de {arcname}")
            result = copy.execute("pragma integrity_check(1)").fetchall()
    except sqlite3.DatabaseError as error:
        deadline.check(operation)
        detail = getattr(error, "sqlite_errorname", "SQLite")
        raise BackupError(f"la base {arcname} no se pudo copiar ({detail})") from error
    deadline.check(operation)
    if result != [("ok",)]:
        raise BackupError(f"la base {arcname} no pasa integrity_check")


def _sha256(path, deadline):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            deadline.check("calculando sha256")
            digest.update(block)
    deadline.check("calculando sha256")
    return digest.hexdigest()


def _add(tar, arcname, spool, size, mtime):
    info = tarfile.TarInfo(arcname)
    info.size = size
    info.mtime = mtime
    info.mode = 0o600
    spool.seek(0)
    tar.addfile(info, spool)


class BoundedReader:
    def __init__(self, handle, deadline, operation):
        self.handle = handle
        self.deadline = deadline
        self.operation = operation

    def read(self, size):
        self.deadline.check(self.operation)
        return self.handle.read(size)

    def seek(self, offset):
        return self.handle.seek(offset)


def require_readable(selection):
    problems = list(selection.problems)
    if selection.unreadable:
        problems.append(
            f"{len(selection.unreadable)} sin leer, p. ej. {selection.unreadable[0]['path']}"
        )
    if problems:
        raise BackupError("; ".join(problems))


def require_capture(files):
    by_name = {entry["path"]: entry for entry in files}
    required = set(REQUIRED)
    for name in by_name:
        parts = name.split("/")
        if len(parts) > 3 and parts[:2] == ["home", "profiles"] and not parts[2].startswith("."):
            required.add(f"home/profiles/{parts[2]}/config.yaml")
    missing = sorted(required - by_name.keys())
    if missing:
        raise BackupError(f"falta el archivo obligatorio {missing[0]}")
    if not by_name["home/kanban.db"]["sqlite"]:
        raise BackupError("home/kanban.db no es una base SQLite")


def write_archive(selection, destination, meta, work, deadline, *, check_capture=require_capture):
    """Write the archive atomically and return its manifest.

    Uncompressed ("w", not "w:gz"): restic copies this folder to the cloud and
    only stores the chunks it has not seen, so an unchanged file costs nothing
    a second time. Gzip rewrites every byte after the first change.
    """
    files = []
    require_readable(selection)
    partial = work / (destination.name + ".tmp")
    try:
        with open_private(partial) as contents, tarfile.open(fileobj=contents, mode="w") as tar:
            for number, item in enumerate(selection.items):
                deadline.check(f"escribiendo {item.arcname}")
                if item.sqlite:
                    copy = work / f"db-{number}.sqlite"
                    copy_sqlite(item.path, copy, item.arcname, deadline)
                    source = copy
                else:
                    source = item.path
                # A live file can change while it is read; spooling it first
                # gives the tar entry a size that matches its bytes.
                digest = hashlib.sha256()
                with tempfile.SpooledTemporaryFile(32 << 20, dir=work) as spool:
                    try:
                        mtime = int(item.path.stat().st_mtime)
                        with source.open("rb") as handle:
                            for block in iter(lambda: handle.read(1 << 20), b""):
                                deadline.check(f"leyendo {item.arcname}")
                                digest.update(block)
                                spool.write(block)
                        size = spool.tell()
                    except OSError as error:
                        selection.cannot_read(item.arcname, item.path, error)
                        continue
                    finally:
                        if item.sqlite:
                            source.unlink(missing_ok=True)
                    spool.seek(0)
                    if (spool.read(len(SQLITE_HEADER)) == SQLITE_HEADER) != item.sqlite:
                        raise BackupError(f"cambio el encabezado durante la copia de {item.arcname}")
                    # Outside the read's try: a write error (disk full) must abort
                    # the run, not pass as an unreadable source and ship a broken tar.
                    _add(tar, item.arcname, BoundedReader(spool, deadline, item.arcname), size, mtime)
                files.append(
                    {
                        "path": item.arcname,
                        "size": size,
                        "sha256": digest.hexdigest(),
                        "sqlite": item.sqlite,
                    }
                )
            require_readable(selection)
            check_capture(files)
            manifest = {
                **meta,
                "files": files,
                "skipped": selection.skipped,
                "unreadable": selection.unreadable,
            }
            with tempfile.SpooledTemporaryFile(32 << 20, dir=work) as spool:
                for part in json.JSONEncoder(indent=2, ensure_ascii=False).iterencode(manifest):
                    deadline.check("codificando el manifiesto")
                    spool.write(part.encode("utf-8"))
                created = datetime.datetime.fromisoformat(meta["created"])
                _add(tar, MANIFEST, BoundedReader(spool, deadline, MANIFEST),
                     spool.tell(), int(created.timestamp()))
        with partial.open("r+b") as handle:
            os.fsync(handle.fileno())
        deadline.check("publicando el archivo local")
        try:
            os.link(partial, destination)
        except FileExistsError as error:
            raise BackupError(f"ya existe {destination.name}") from error
        sync_directory(destination.parent)
    finally:
        partial.unlink(missing_ok=True)
    return manifest


def upload(archive, digest, settings, deadline):
    """Send through the receiver's forced command and compare its sha256."""
    key = settings.key_dir
    command = [
        *settings.ssh,
        "-i",
        str(key / "id_ed25519"),
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "BatchMode=yes",
        "-o",
        f"UserKnownHostsFile={key / 'known_hosts'}",
        "-o",
        "StrictHostKeyChecking=yes",
        settings.server,
        archive.name,
    ]
    failures = []
    for attempt in range(1, UPLOAD_ATTEMPTS + 1):
        remaining = deadline.left()
        if remaining <= 0:
            failures.append(f"intento {attempt}: sin tiempo antes del corte del cron")
            break
        try:
            with archive.open("rb") as data:
                done = subprocess.run(
                    command,
                    stdin=data,
                    capture_output=True,
                    text=True,
                    errors="replace",
                    timeout=remaining,
                )
        except subprocess.TimeoutExpired:
            failures.append(f"intento {attempt}: se acabo el tiempo")
            break
        except OSError as error:
            failures.append(f"intento {attempt}: {error.strerror or error}")
            break
        lines = done.stdout.strip().splitlines()
        remote = lines[-1].strip().lower() if lines else ""
        if done.returncode == 0 and remote == digest:
            return attempt
        if done.returncode != 0:
            failures.append(f"intento {attempt}: salida SSH {done.returncode}")
            if any(marker in done.stderr.lower() for marker in (
                "permission denied", "host key verification failed",
                "remote host identification has changed",
            )):
                break
        else:
            failures.append(f"intento {attempt}: sha256 remoto distinto")
            break
        if attempt < UPLOAD_ATTEMPTS:
            time.sleep(max(0, min(settings.retry_wait, deadline.left())))
    raise BackupError(f"no se pudo subir por SSH: {'; '.join(failures)}")


def _git_head(git, path, deadline):
    if path is None or not path.exists():
        return None
    try:
        done = subprocess.run(
            [git, "-C", str(path), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=max(0, min(30, deadline.left())),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def _hermes_version(agent):
    try:
        text = (agent / "pyproject.toml").read_text(encoding="utf-8")
    except OSError:
        return None
    found = re.search(r'^version\s*=\s*"([^"]+)"', text, re.MULTILINE)
    return found.group(1) if found else None


@dataclass(frozen=True)
class Settings:
    home: Path
    user_home: Path
    out_dir: Path
    key_dir: Path
    server: str = DEFAULT_SERVER
    ssh: tuple = ("ssh",)
    repo: Path | None = None
    git: str = "git"
    today: datetime.date | None = None
    budget: float = DEFAULT_BUDGET
    retry_wait: float = 30
    clock: object = time.monotonic
    h1: backup_incremental.H1Settings | None = None


def remove_leftovers(out_dir):
    """What a run killed mid-write left behind; a new run never resumes it."""
    for path in out_dir.glob("hermes-backup-*.tmp"):
        path.unlink(missing_ok=True)
    for path in out_dir.glob(".trabajo-*"):
        status = path.lstat()
        if stat.S_ISDIR(status.st_mode) and not _is_link(status):
            shutil.rmtree(path, ignore_errors=True)


def run(settings):
    """Build, keep and upload one archive."""
    deadline = Deadline(
        settings.clock() + settings.budget, settings.budget, settings.clock
    )
    home = settings.home.resolve(strict=True)
    lock = backup_incremental.lock_path(home)
    try:
        with exclusive(lock, deadline.left):
            state = backup_incremental.state_dir(home)
            if settings.h1 is not None:
                backup_incremental.run(settings, state, capture, deadline)
                return
            if os.path.lexists(state):
                raise BackupError("retorno al emisor anterior bloqueado por estado H1")
            run_legacy(settings, deadline)
    except LockBusy as error:
        raise BackupError("ya hay un respaldo en curso") from error


def capture(settings, archive, work, deadline, avoid, *, created=None, host=None):
    roots = {"home": settings.home, "user": settings.user_home}
    selection = collect(roots, deadline, avoid=avoid)
    require_readable(selection)
    meta = {
        "format": 1,
        "created": (created or datetime.datetime.now(datetime.timezone.utc)).isoformat(),
        "host": host if host is not None else platform.node(),
        "roots": {name: name if host is not None else str(path) for name, path in roots.items()},
        "hermes": {
            "version": _hermes_version(settings.home / "hermes-agent"),
            "commit": _git_head(settings.git, settings.home / "hermes-agent", deadline),
        },
        "repo": {
            "path": str(settings.repo) if settings.repo and host is None else None,
            "head": _git_head(settings.git, settings.repo, deadline),
        },
    }
    return write_archive(selection, archive, meta, work, deadline)


def run_legacy(settings, deadline):
    today = settings.today or datetime.date.today()
    out_dir = settings.out_dir.resolve()
    if out_dir.parent == out_dir:
        raise BackupError("la carpeta de consumo requiere un directorio hermano para staging")
    out_dir.mkdir(parents=True, exist_ok=True)
    remove_leftovers(out_dir)
    archive = out_dir / f"hermes-backup-{today:%Y%m%d}.tar"
    with tempfile.TemporaryDirectory(prefix=".trabajo-", dir=out_dir.parent) as work:
        capture(settings, archive, Path(work), deadline, [out_dir, Path(work)])
    digest = _sha256(archive, deadline)
    try:
        upload(archive, digest, settings, deadline)
    except BackupError as error:
        raise BackupError(f"{error}; copia local en {archive.name}") from error


def default_home(script):
    """The Hermes home that holds this script, when installed in a profile."""
    script = Path(script).resolve()
    if script.parent.name == "scripts" and script.parents[2].name == "profiles":
        return script.parents[3]
    return (
        Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local")) / "hermes"
    )


def _installed_setup(script):
    try:
        return json.loads(
            (Path(script).resolve().parent / "autoupdate.json").read_text(
                encoding="utf-8"
            )
        )
    except (OSError, ValueError):
        return {}


def parse_settings(argv):
    setup = _installed_setup(__file__)
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--home", type=Path)
    parser.add_argument("--user-home", type=Path)
    parser.add_argument("--out", type=Path, help="default: <home>/../hermes-respaldo")
    parser.add_argument("--key-dir", type=Path, help="default: <home>/backup-key")
    parser.add_argument("--server")
    parser.add_argument("--ssh", default=shutil.which("ssh") or "ssh")
    parser.add_argument("--repo", type=Path, default=setup.get("checkout"))
    parser.add_argument("--h1-mode", choices=("FULL", "DELTA", "QUERY", "RETURN_FULL"))
    parser.add_argument("--h1-config", type=Path)
    parser.add_argument(
        "--budget",
        type=float,
        default=DEFAULT_BUDGET,
        help="segundos; menor que cron.script_timeout_seconds de Hermes",
    )
    args = parser.parse_args(argv)
    if bool(args.h1_mode) != bool(args.h1_config):
        parser.error("--h1-mode requiere --h1-config y viceversa")
    if args.h1_mode and not all((args.home, args.user_home, args.out, args.key_dir, args.server)):
        parser.error("H1 requiere raices, clave y destino explicitos")
    home = (args.home or default_home(__file__)).resolve()
    h1_settings = None
    ssh_cmd = (args.ssh,)
    if args.h1_mode:
        h1_settings = backup_incremental.load(args.h1_config, args.h1_mode)
    else:
        cron_cfg = backup_incremental.state_dir(home) / "config.json"
        if cron_cfg.is_file():
            h1_settings, ssh_override = backup_incremental.load_cron_config(cron_cfg)
            if ssh_override:
                ssh_cmd = (ssh_override,)
    return Settings(
        home=home,
        user_home=(args.user_home or Path.home()).resolve(),
        out_dir=args.out or home.parent / "hermes-respaldo",
        key_dir=args.key_dir or home / "backup-key",
        server=args.server or DEFAULT_SERVER,
        ssh=ssh_cmd,
        repo=Path(args.repo) if args.repo else None,
        git=setup.get("git") or shutil.which("git") or "git",
        budget=args.budget,
        h1=h1_settings,
    )


def main(argv=None, settings=None):
    try:
        run(settings or parse_settings(argv))
    except (BackupError, Fault) as error:
        print(f"ERROR respaldo Hermes: {error}")
        return 1
    except backup_incremental.Uncertain:
        print("ERROR respaldo Hermes: H1 sin acuse confirmado; operacion retenida")
        return 1
    except OSError as error:
        print(f"ERROR respaldo Hermes: {error.strerror or type(error).__name__}")
        return 1
    except Exception as error:  # noqa: BLE001 - the cron must deliver every failure
        print(f"ERROR respaldo Hermes: {type(error).__name__}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
