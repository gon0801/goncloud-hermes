#!/usr/bin/env python3
"""Respaldo incremental H1 diario de OpenMausBot en Windows hacia gonserver.

Reutiliza el transporte H1 (`backup_incremental`, `backup_h1`, `backup_storage`)
y el escritor determinista con respaldo en linea de SQLite (`backup_hermes.write_archive`).
Omite unicamente caches regenerables en ubicaciones conocidas de Electron/Chromium,
leases/locks vivos y auxiliares SQLite verificados (`-wal`/`-shm`/`-journal` cuya
base hermana existe). Cualquier archivo real ilegible o incompatible falla sin
enviar ni podar.
"""

from __future__ import annotations

import argparse
import datetime
import os
import platform
import shutil
import stat
import sys
import time
from dataclasses import dataclass, replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import backup_hermes
import backup_incremental
from backup_archive import MAUSBOT_REQUIRED, MAUSBOT_REQUIRED_DBS
from backup_h1 import Fault
from backup_storage import LockBusy, exclusive

DEFAULT_SERVER = backup_hermes.DEFAULT_SERVER
DEFAULT_BUDGET = backup_hermes.DEFAULT_BUDGET
SQLITE_HEADER = backup_hermes.SQLITE_HEADER

_SKIP_MAUSBOT_TOP_DIRS = frozenset({
    ".openmausbot-server-child",
    "tmp",
    "doctor-backups",
})
_SKIP_BROWSER_CACHE_DIRS = frozenset({
    "Cache",
    "Code Cache",
    "GPUCache",
    "GPUPersistentCache",
    "DawnGraphiteCache",
    "DawnWebGPUCache",
    "Shared Dictionary",
    "blob_storage",
    "GrShaderCache",
    "GraphiteDawnCache",
    "CacheStorage",
    "ScriptCache",
    "Crashpad",
})
_SKIP_BROWSER_LOCK_FILES = frozenset({
    "SingletonLock",
    "SingletonCookie",
    "SingletonSocket",
    "lockfile",
    "LOCK",
})
_SKIP_ROAMING_TOP_DIRS = frozenset({
    "server-compile-cache",
    "main-compile-cache",
    "Code Cache",
    "Cache",
    "logs",
    "GPUCache",
    "DawnWebGPUCache",
    "DawnGraphiteCache",
    "Shared Dictionary",
    "blob_storage",
    "Crashpad",
    "Network",
    "Local Storage",
    "Session Storage",
    "SharedStorage",
    "shared_proto_db",
})
_SKIP_ROAMING_TOP_FILES = frozenset({
    "lockfile",
    "DIPS",
    "DIPS-wal",
    "DIPS-shm",
    "SharedStorage",
    "SharedStorage-wal",
})
_SQLITE_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")


def _default_home() -> Path:
    return Path.home() / ".openmausbot"


def _default_companion() -> Path:
    return Path.home() / ".openmausbot-companion"


def _default_workspace() -> Path:
    return Path.home() / "MausBot"


def _default_roaming() -> Path:
    base = Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming")))
    return base / "openmausbot"


def _default_out() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
    return base / "mausbot-respaldo"


@dataclass(frozen=True)
class Settings:
    home: Path
    companion: Path | None
    workspace: Path | None
    roaming: Path | None
    out_dir: Path
    key_dir: Path
    server: str = DEFAULT_SERVER
    ssh: tuple = ("ssh",)
    budget: float = DEFAULT_BUDGET
    retry_wait: float = 30
    clock: object = time.monotonic
    h1: backup_incremental.H1Settings | None = None


def _is_link(status) -> bool:
    return stat.S_ISLNK(status.st_mode) or bool(
        getattr(status, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    )


def _skip_dir_reason(root_name: str, rel_parts: tuple[str, ...]) -> str | None:
    if not rel_parts:
        return None
    name = rel_parts[-1]
    if root_name == "mausbot":
        if len(rel_parts) == 1 and name in _SKIP_MAUSBOT_TOP_DIRS:
            return "runtime regenerable"
        if rel_parts[0] == "agent-browser-profiles" and name in _SKIP_BROWSER_CACHE_DIRS:
            return "cache navegador"
    if root_name == "roaming" and len(rel_parts) == 1 and name in _SKIP_ROAMING_TOP_DIRS:
        return "cache Electron"
    return None


def _is_sqlite_sidecar(root_name: str, path: Path) -> bool:
    lower = path.name.lower()
    matched = next((s for s in _SQLITE_SIDECAR_SUFFIXES if lower.endswith(s)), None)
    if matched is None:
        return False
    base_name = path.name[: -len(matched)]
    if not base_name:
        return False
    base_path = path.with_name(base_name)
    try:
        st = base_path.lstat()
        if stat.S_ISREG(st.st_mode) and not _is_link(st):
            with base_path.open("rb") as handle:
                if handle.read(len(SQLITE_HEADER)) == SQLITE_HEADER:
                    return True
    except OSError:
        pass
    return False


def _skip_file_reason(root_name: str, rel_parts: tuple[str, ...], path: Path) -> str | None:
    name = rel_parts[-1]
    if root_name == "mausbot":
        if len(rel_parts) == 1 and name.startswith("openmausbot-server.lease"):
            return "lease de servidor"
        if len(rel_parts) == 2 and rel_parts[0] == "browser" and name.lower().endswith(".exe"):
            return "binario regenerable de navegador"
        if rel_parts[0] == "agent-browser-profiles" and name in _SKIP_BROWSER_LOCK_FILES:
            return "lock de navegador"
    if root_name == "roaming" and len(rel_parts) == 1 and name in _SKIP_ROAMING_TOP_FILES:
        return "lock o cache Electron"
    if name.lower().endswith(_SQLITE_SIDECAR_SUFFIXES):
        if _is_sqlite_sidecar(root_name, path):
            return "auxiliar SQLite"
        raise backup_hermes.BackupError(
            f"archivo con sufijo reservado sin base SQLite hermana: {root_name}/{'/'.join(rel_parts)}"
        )
    return None


def collect(roots: dict[str, Path | None], deadline, avoid=()) -> backup_hermes.Selection:
    selection = backup_hermes.Selection()
    avoid_resolved = [Path(p).resolve() for p in avoid if p is not None]
    for root_name in ("mausbot", "companion", "workspace", "roaming"):
        root_path = roots.get(root_name)
        if root_path is None:
            continue
        try:
            root_st = root_path.lstat()
        except FileNotFoundError:
            if root_name == "mausbot":
                raise backup_hermes.BackupError(f"no existe raiz obligatoria {root_name}: {root_path}") from None
            continue
        except OSError as error:
            selection.cannot_read(root_name, root_path, error)
            continue
        if _is_link(root_st):
            raise backup_hermes.BackupError(f"raiz {root_name} es un enlace simbolico: {root_path}")
        if not stat.S_ISDIR(root_st.st_mode):
            raise backup_hermes.BackupError(f"raiz {root_name} no es una carpeta: {root_path}")
        root_real = root_path.resolve()
        if any(root_real == a or root_real.is_relative_to(a) or a.is_relative_to(root_real) for a in avoid_resolved):
            raise backup_hermes.BackupError(f"raiz {root_name} se solapa con directorio de salida o estado")
        stack = [root_real]
        while stack:
            current = stack.pop()
            deadline.check(f"recorriendo {current}")
            rel_dir = () if current == root_real else current.relative_to(root_real).parts
            try:
                entries = sorted(os.scandir(backup_hermes.native(current)), key=lambda e: e.name)
            except OSError as error:
                arc = "/".join((root_name, *rel_dir)) if rel_dir else root_name
                selection.cannot_read(arc, current, error)
                continue
            subdirs = []
            for entry in entries:
                path = current / entry.name
                parts = (*rel_dir, entry.name)
                arcname = "/".join((root_name, *parts))
                try:
                    st = path.lstat()
                except OSError as error:
                    selection.cannot_read(arcname, path, error)
                    continue
                if _is_link(st):
                    selection.skipped.append({"path": arcname, "reason": "enlace simbolico"})
                    continue
                if stat.S_ISDIR(st.st_mode):
                    if any(path.resolve() == a for a in avoid_resolved):
                        selection.skipped.append({"path": arcname, "reason": "carpeta de salida"})
                        continue
                    reason = _skip_dir_reason(root_name, parts)
                    if reason is not None:
                        selection.skipped.append({"path": arcname, "reason": reason})
                        continue
                    subdirs.append(path)
                    continue
                if not stat.S_ISREG(st.st_mode):
                    selection.skipped.append({"path": arcname, "reason": "no es archivo regular"})
                    continue
                reason = _skip_file_reason(root_name, parts, path)
                if reason is not None:
                    selection.skipped.append({"path": arcname, "reason": reason})
                    continue
                try:
                    with path.open("rb") as handle:
                        header = handle.read(len(SQLITE_HEADER))
                except OSError as error:
                    selection.cannot_read(arcname, path, error)
                    continue
                is_sqlite = header == SQLITE_HEADER
                selection.items.append(backup_hermes.Item(arcname, path, st.st_size, is_sqlite))
            stack.extend(reversed(subdirs))
    selection.items.sort(key=lambda item: item.arcname)
    return selection


def require_capture(files: list[dict]) -> None:
    by_name = {entry["path"]: entry for entry in files}
    missing = sorted(MAUSBOT_REQUIRED - by_name.keys())
    if missing:
        raise backup_hermes.BackupError(f"falta el archivo obligatorio {missing[0]}")
    for db_name in sorted(MAUSBOT_REQUIRED_DBS):
        if not by_name[db_name]["sqlite"]:
            raise backup_hermes.BackupError(f"{db_name} no es una base SQLite")


def capture(settings: Settings, archive: Path, work: Path, deadline, avoid, *, created=None, host=None):
    roots = {
        "mausbot": settings.home,
        "companion": settings.companion,
        "workspace": settings.workspace,
        "roaming": settings.roaming,
    }
    home_real = settings.home.resolve() if settings.home.exists() else settings.home
    protected = (*avoid, settings.out_dir, backup_incremental.state_dir(home_real), settings.key_dir)
    selection = collect(roots, deadline, avoid=protected)
    backup_hermes.require_readable(selection)
    meta = {
        "format": 1,
        "created": (created or datetime.datetime.now(datetime.timezone.utc)).isoformat(),
        "host": host if host is not None else platform.node(),
        "family": "mausbot",
        "roots": {
            name: (name if host is not None else str(path))
            for name, path in roots.items()
            if path is not None and path.exists()
        },
    }
    return backup_hermes.write_archive(
        selection, archive, meta, work, deadline, check_capture=require_capture,
    )


def run(settings: Settings):
    if settings.h1 is None:
        raise backup_hermes.BackupError("falta configuracion H1 para mausbot")
    deadline = backup_hermes.Deadline(
        settings.clock() + settings.budget,
        settings.budget,
        settings.clock,
    )
    home = settings.home.resolve()
    if not home.is_dir():
        raise backup_hermes.BackupError(f"no existe {home}")
    settings.out_dir.mkdir(parents=True, exist_ok=True)
    state = backup_incremental.state_dir(home)
    lock = backup_incremental.lock_path(home)
    try:
        with exclusive(lock, deadline.left):
            return backup_incremental.run(settings, state, capture, deadline)
    except LockBusy as error:
        raise backup_hermes.BackupError("hay otro respaldo de mausbot en curso") from error


def parse_settings(argv: list[str]) -> Settings:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--home", type=Path, default=_default_home())
    parser.add_argument("--companion", type=Path, default=_default_companion())
    parser.add_argument("--workspace", type=Path, default=_default_workspace())
    parser.add_argument("--roaming", type=Path, default=_default_roaming())
    parser.add_argument("--out", type=Path, default=_default_out())
    parser.add_argument("--key-dir", type=Path)
    parser.add_argument("--server", default=DEFAULT_SERVER)
    parser.add_argument("--ssh", default=shutil.which("ssh") or "ssh")
    parser.add_argument("--h1-mode", choices=("FULL", "DELTA", "QUERY", "RETURN_FULL"))
    parser.add_argument("--h1-config", type=Path)
    parser.add_argument("--budget", type=float, default=DEFAULT_BUDGET)
    args = parser.parse_args(argv)

    home = args.home.expanduser()
    state = backup_incremental.state_dir(home.resolve() if home.exists() else home)
    key_dir = args.key_dir.expanduser() if args.key_dir else state
    ssh_cmd = (args.ssh,)
    h1 = None

    if args.h1_config is not None:
        if args.h1_mode is None:
            parser.error("--h1-config requiere --h1-mode")
        h1 = backup_incremental.load(args.h1_config.expanduser(), args.h1_mode)
    else:
        cron_cfg = state / "config.json"
        if cron_cfg.is_file():
            h1, ssh_override = backup_incremental.load_cron_config(cron_cfg)
            if args.h1_mode is not None:
                h1 = replace(h1, mode=args.h1_mode)
            if ssh_override is not None:
                ssh_cmd = (ssh_override,)
        elif args.h1_mode is not None:
            parser.error("--h1-mode requiere --h1-config o config.json en .openmausbot-h1")

    return Settings(
        home=home,
        companion=args.companion.expanduser() if args.companion else None,
        workspace=args.workspace.expanduser() if args.workspace else None,
        roaming=args.roaming.expanduser() if args.roaming else None,
        out_dir=args.out.expanduser(),
        key_dir=key_dir,
        server=args.server,
        ssh=ssh_cmd,
        budget=args.budget,
        h1=h1,
    )


def main(argv: list[str] | None = None, settings: Settings | None = None) -> int:
    try:
        cfg = settings if settings is not None else parse_settings(sys.argv[1:] if argv is None else argv)
        run(cfg)
    except (backup_hermes.BackupError, Fault, ValueError, OSError) as error:
        print(f"ERROR respaldo mausbot: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
