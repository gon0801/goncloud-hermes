"""Limpieza semanal de la PC: borra lo que se acumula solo y ya nadie usa.

La primera limpieza, a mano el 2026-12-13, liberó 35 GB entre temporales,
la caché de npx, una carpeta apartada y versiones viejas de Hermes. Esto
mantiene a raya lo que vuelve a crecer:

- temporales del usuario con más de 7 días;
- paquetes de npx sin cambios en 30 días;
- instalaciones de Hermes que no son la más nueva, con más de 14 días;
- navegadores de Hermes (chromium-N) que no son el más nuevo, con más de 14 días;
- restos de herramientas de Hermes (.trash-*, .staging-*) con más de 7 días.

Nada que aparezca en la línea de comandos de un proceso vivo o que Hermes
nombre en los archivos de su carpeta (state.db guarda la instalación activa) o
en tools/facts.json (qué herramienta usa cada instalación) se toca. Si no se
puede leer la lista de procesos o alguno de esos archivos, no se borra nada de
Hermes; sin facts.json no se tocan sus herramientas. Las demás
versiones viejas de herramientas (git, python, npm) no se borran: Hermes las
sigue nombrando en su estado o en sus entornos.

Corre como trabajo `no_agent` del cron de Hermes. Si todo sale bien no imprime
nada; si algo falla imprime una sola línea "ERROR ..." y sale con 1, y el
cron la entrega por Telegram.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

DIA = 86400
TOPE_NOMBRADOS = 512 * 1024 * 1024


def _hijos(carpeta: Path) -> list[Path]:
    try:
        return list(carpeta.iterdir())
    except OSError:
        return []


def _viejo(p: Path, dias: int, ahora: float) -> bool:
    try:
        return ahora - p.lstat().st_mtime > dias * DIA
    except OSError:
        return False


def _dirs(carpeta: Path) -> list[Path]:
    return [p for p in _hijos(carpeta) if p.is_dir() and not p.is_symlink()]


class SinLeer(Exception):
    """No se pudo leer algo que protege lo que está en uso: mejor no borrar nada de Hermes."""


def _mtime(p: Path) -> float:
    try:
        return p.stat().st_mtime
    except OSError:
        return 0.0


def _nombrados(hermes: Path) -> bytes:
    """Lo que dicen los archivos sueltos de la carpeta de Hermes (state.db guarda la
    instalación activa) y tools/facts.json (qué herramienta usa cada instalación)."""
    partes = []
    for p in [*_hijos(hermes), hermes / "tools" / "facts.json"]:
        if not p.is_file():
            continue
        try:
            if p.stat().st_size > TOPE_NOMBRADOS:
                raise SinLeer(f"{p.name} pesa más de lo que reviso")
            partes.append(p.read_bytes())
        except OSError as e:
            raise SinLeer(f"no pude leer {p.name}: {e.strerror or e}") from e
    return b"\n".join(partes)


def de_hermes(local: Path, procesos: str, ahora: float) -> list[Path]:
    """Lo viejo de Hermes que ningún proceso vivo ni Hermes mismo nombra."""
    hermes = local / "hermes"
    installs = sorted(_dirs(hermes / "installs"), key=_mtime)
    tools = hermes / "tools"
    chromium = sorted(
        (p for p in _dirs(tools) if re.fullmatch(r"chromium-\d+", p.name)),
        key=lambda p: int(p.name.split("-")[1]),
    )
    restos = [p for p in _hijos(tools) if p.name.startswith((".trash-", ".staging-"))]
    candidatos = [p for p in installs[:-1] if _viejo(p, 14, ahora)]
    # Sin el registro de herramientas no se sabe qué navegador usa cada instalación.
    if (tools / "facts.json").is_file():
        candidatos += [p for p in chromium[:-1] if _viejo(p, 14, ahora)]
        candidatos += [p for p in restos if _viejo(p, 7, ahora)]
    nombrados = _nombrados(hermes)
    return [
        p
        for p in candidatos
        if not _en_uso(p, procesos) and p.name.encode() not in nombrados
    ]


def _en_uso(p: Path, procesos: str) -> bool:
    """Si la ruta aparece en algún proceso, escrita con / o con \\ doble."""
    vivos = procesos.lower().replace("/", "\\").replace("\\\\", "\\")
    return str(p).lower().replace("/", "\\") in vivos


def de_paso(local: Path, procesos: str, ahora: float) -> list[Path]:
    """Temporales y npx viejos que ningún proceso nombra; si algo los tiene abiertos,
    Windows no deja borrarlos y se quedan."""
    viejos = [p for p in _hijos(local / "Temp") if _viejo(p, 7, ahora)] + [
        p for p in _hijos(local / "npm-cache" / "_npx") if _viejo(p, 30, ahora)
    ]
    return [p for p in viejos if not _en_uso(p, procesos)]


def _solo_lectura(funcion, ruta, _error):
    """Windows no borra un archivo de solo lectura (los de git lo son): se le quita y se reintenta."""
    os.chmod(ruta, stat.S_IWRITE)
    funcion(ruta)


def _es_enlace(p: Path) -> bool:
    """Symlink o junction de Windows (is_symlink no ve las junctions antes de 3.12)."""
    try:
        info = os.lstat(p)
    except OSError:
        return False
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & reparse
    )


def borrar(p: Path) -> None:
    """Borra p. Si es un enlace, borra solo el enlace y nunca lo que apunta."""
    if _es_enlace(p):
        try:
            os.unlink(p)
        except (IsADirectoryError, PermissionError):
            os.rmdir(p)  # junction o symlink de carpeta en Windows
        return
    if os.name == "nt" and not str(p).startswith("\\\\?\\"):
        # rutas de más de 260 caracteres; abspath no sigue enlaces
        p = Path("\\\\?\\" + os.path.abspath(p))
    if p.is_dir():
        if sys.version_info >= (3, 12):
            shutil.rmtree(p, onexc=_solo_lectura)
        else:
            shutil.rmtree(p, onerror=_solo_lectura)
    else:
        p.unlink()


def procesos_vivos() -> str:
    """Ejecutable y línea de comandos de cada proceso, o "" si no se pudo leer."""
    try:
        salida = _powershell_procesos()
    except (OSError, subprocess.SubprocessError):
        return ""
    return (salida.stdout or "") if salida.returncode == 0 else ""


def _powershell_procesos() -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-Command",
            (
                "[Console]::OutputEncoding = [Text.Encoding]::UTF8; "
                "Get-CimInstance Win32_Process | ForEach-Object { $_.ExecutablePath; $_.CommandLine }"
            ),
        ],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )


def main(
    local: Path | None = None, procesos: str | None = None, ahora: float | None = None
) -> int:
    local = local or Path(os.environ["LOCALAPPDATA"])
    ahora = time.time() if ahora is None else ahora
    procesos = procesos_vivos() if procesos is None else procesos
    if not procesos.strip():
        print("ERROR limpieza PC: no se pudo leer la lista de procesos; no borré nada")
        return 1
    for p in de_paso(local, procesos, ahora):
        try:
            borrar(p)
        except OSError:
            pass
    try:
        viejas = de_hermes(local, procesos, ahora)
    except SinLeer as e:
        print(f"ERROR limpieza PC: {e}; no toqué las versiones viejas de Hermes")
        return 1
    fallas = []
    for p in viejas:
        try:
            borrar(p)
        except OSError as e:
            fallas.append(f"{p.name} ({e.strerror or e})")
    if fallas:
        print(f"ERROR limpieza PC: no se pudo borrar {', '.join(fallas)}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
