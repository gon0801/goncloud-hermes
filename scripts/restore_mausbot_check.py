#!/usr/bin/env python3
"""Verifica que un respaldo tar de OpenMausBot se restaura limpio y sin corrupcion.

Aplica primero `backup_archive.validate()` con las reglas de la familia `mausbot`
(sin miembros duplicados, sin rutas fuera de las raices permitidas, inventario
exacto contra `manifest.json`, SHA-256 exacto e integridad SQLite) y luego realiza
una extraccion real en un directorio temporal `0700` verificando contencion de
rutas, bases SQLite y estructura de `mausbot/bots.json`.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import sqlite3
import sys
import tarfile
import tempfile
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
from backup_archive import rules_for_family, unique_json, validate
from backup_h1 import Budget, Fault

DATE_IN_NAME = re.compile(r"^mausbot-backup-([0-9]{8})\.tar$")


def _infer_date(archive: Path, zone: dt.tzinfo) -> str:
    match = DATE_IN_NAME.match(archive.name)
    if match:
        return match.group(1)
    # Si el archivo de prueba no lleva nombre canonico, deriva la fecha del manifiesto
    # pero sigue exigiendo que `validate()` compruebe su formato y consistencia exacta.
    with tarfile.open(archive, "r") as tar:
        member = tar.getmember("manifest.json")
        raw = tar.extractfile(member)
        if raw is None:
            raise Fault("ARCHIVE")
        manifest = json.loads(raw.read(24 << 20), object_pairs_hook=unique_json)
    created = dt.datetime.fromisoformat(manifest["created"])
    if created.utcoffset() != dt.timedelta(0):
        raise Fault("ARCHIVE")
    return created.astimezone(zone).strftime("%Y%m%d")


def check_tar(archive: Path, *, zone: dt.tzinfo = dt.timezone.utc) -> tuple[bool, str]:
    work = Path(tempfile.mkdtemp(prefix="mausbot-restore-check-"))
    if os.name != "nt":
        os.chmod(work, 0o700)
    try:
        scratch = work / "validate"
        extracted = work / "extracted"
        scratch.mkdir(mode=0o700)
        extracted.mkdir(mode=0o700)
        rules = rules_for_family("mausbot")
        try:
            date = _infer_date(archive, zone)
            with archive.open("rb") as handle:
                validate(
                    handle,
                    archive.stat().st_size,
                    scratch,
                    rules,
                    date,
                    zone,
                    Budget.start(600),
                )
        except Fault as fault:
            return False, f"archivo invalido ({fault.code})"
        except (OSError, ValueError, KeyError, tarfile.TarError) as exc:
            return False, f"no se pudo validar el archivo: {exc}"

        with tarfile.open(archive, "r") as tar:
            tar.extractall(extracted, filter="data")

        ext_root = extracted.resolve()
        manifest = json.loads((ext_root / "manifest.json").read_text(encoding="utf-8"), object_pairs_hook=unique_json)
        if manifest.get("family") not in (None, "mausbot"):
            return False, f"familia incorrecta en manifiesto: {manifest.get('family')}"

        files = manifest["files"]
        db_count = 0
        for entry in files:
            rel = entry["path"]
            target = (ext_root / rel).resolve()
            if not target.is_relative_to(ext_root) or not target.is_file():
                return False, f"ruta invalida tras extraer: {rel}"
            if entry["sqlite"]:
                db_count += 1
                uri = target.as_uri() + "?mode=ro&immutable=1"
                conn = sqlite3.connect(uri, uri=True, timeout=0)
                try:
                    if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                        return False, f"sqlite corrupta tras extraer: {rel}"
                finally:
                    conn.close()

        bots_path = (ext_root / "mausbot" / "bots.json").resolve()
        if not bots_path.is_relative_to(ext_root) or not bots_path.is_file():
            return False, "falta mausbot/bots.json"
        try:
            parsed = json.loads(bots_path.read_text(encoding="utf-8"))
        except ValueError as exc:
            return False, f"bots.json invalido: {exc}"
        if isinstance(parsed, list):
            bot_count = len(parsed)
        elif isinstance(parsed, dict):
            if "bots" in parsed:
                bots_val = parsed["bots"]
                if not isinstance(bots_val, (list, dict)):
                    return False, "bots.json tiene campo bots invalido"
                bot_count = len(bots_val)
            else:
                bot_count = len(parsed)
        else:
            return False, "bots.json debe ser lista u objeto JSON"

        return (
            True,
            f"OK restauracion de prueba {archive.name}: {bot_count} bots, {db_count} bases, {len(files)} archivos",
        )
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("archive", type=Path)
    parser.add_argument("--zone", default="America/Los_Angeles")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    zone = dt.timezone.utc if args.zone == "UTC" else ZoneInfo(args.zone)
    ok, msg = check_tar(args.archive, zone=zone)
    if ok:
        print(msg)
        return 0
    print(f"ERROR restauracion de prueba {args.archive.name}: {msg}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
