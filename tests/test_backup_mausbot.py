"""Pruebas del respaldo incremental H1 de OpenMausBot y su verificador de restauracion."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import backup_h1
import backup_incremental
import backup_mausbot
import restore_mausbot_check
from receiver.forced_entry import load_config as load_receiver_config
from receiver.ingress import serve as ingress_serve

ZSTD_BIN = shutil.which("zstd") or (
    r"C:\Users\ehven\AppData\Local\hermes\tools\zstd\zstd.exe"
    if Path(r"C:\Users\ehven\AppData\Local\hermes\tools\zstd\zstd.exe").is_file()
    else None
)


def _create_wal_db(path: Path, table: str, rows: list[tuple[str, str]], *, hold_open: bool = False):
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute(f"CREATE TABLE IF NOT EXISTS {table} (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
    conn.executemany(f"INSERT OR REPLACE INTO {table} (k, v) VALUES (?, ?)", rows)
    conn.commit()
    if hold_open:
        return conn
    conn.close()
    return None


def _write_receipt(root: Path, consumer: str, date: str, path: Path, snap_id: str, now_utc: dt.datetime):
    with path.open("rb") as fh:
        sha = hashlib.file_digest(fh, "sha256").hexdigest()
    cdir = root / consumer
    cdir.mkdir(mode=0o750, parents=True, exist_ok=True)
    (cdir / f"{date}.json").write_text(
        json.dumps({
            "kind": "receipt",
            "origin": "gon-pc",
            "family": "mausbot",
            "consumer": consumer,
            "date": date,
            "sha": sha,
            "size": path.stat().st_size,
            "snapshot_id": snap_id,
            "at": now_utc.isoformat(),
            "read_sha": sha,
            "restore_ok": True,
        }),
        encoding="utf-8",
    )


def _make_mausbot_install(base: Path, *, day_tag: str = "A", hold_wal: bool = False):
    home = base / ".openmausbot"
    companion = base / ".openmausbot-companion"
    workspace = base / "MausBot"
    roaming = base / "Roaming" / "openmausbot"
    out_dir = base / "mausbot-respaldo"
    for d in (home, companion, workspace, roaming, out_dir):
        d.mkdir(parents=True, exist_ok=True)

    (home / "bots.json").write_text(
        json.dumps({"bots": [{"id": "b1", "name": "Maus"}, {"id": "b2", "name": "Ops"}]}),
        encoding="utf-8",
    )
    (home / "config.json").write_text(json.dumps({"version": 1, "day": day_tag}), encoding="utf-8")
    (home / "native").mkdir(exist_ok=True)
    line = json.dumps({"day": day_tag, "payload": "transcript-line"}) + "\n"
    (home / "native" / "session-1.ndjson").write_bytes((line * 4000).encode("utf-8"))
    (home / "bots" / "b1").mkdir(parents=True, exist_ok=True)
    (home / "bots" / "b1" / "soul.md").write_text(f"maus-{day_tag}", encoding="utf-8")
    (home / "workspaces" / "w1").mkdir(parents=True, exist_ok=True)
    (home / "workspaces" / "w1" / "notes.txt").write_text(f"notes-{day_tag}", encoding="utf-8")

    # Regenerables y locks que deben excluirse
    (home / ".openmausbot-server-child").mkdir(exist_ok=True)
    (home / ".openmausbot-server-child" / "openmausbot-server.lease").write_text("lease", encoding="utf-8")
    (home / "openmausbot-server.lease").write_text("lease", encoding="utf-8")
    (home / "tmp" / "agy").mkdir(parents=True, exist_ok=True)
    (home / "tmp" / "agy" / "scratch.tmp").write_text("tmp", encoding="utf-8")
    (home / "doctor-backups" / "snap1").mkdir(parents=True, exist_ok=True)
    (home / "doctor-backups" / "snap1" / "old.json").write_text("{}", encoding="utf-8")
    (home / "browser").mkdir(exist_ok=True)
    (home / "browser" / "chrome-launcher.exe").write_bytes(b"MZ" + b"0" * 1024)
    (home / "agent-browser-profiles" / "p1" / "Default" / "Cache").mkdir(parents=True, exist_ok=True)
    (home / "agent-browser-profiles" / "p1" / "Default" / "Cache" / "data_0").write_bytes(b"cache")
    (home / "agent-browser-profiles" / "p1" / "SingletonLock").write_text("lock", encoding="utf-8")
    (home / "agent-browser-profiles" / "p1" / "Default" / "Preferences").write_text("{}", encoding="utf-8")

    (companion / "devices.json").write_text(json.dumps({"devices": ["pc"]}), encoding="utf-8")
    (workspace / "readme.txt").write_text(f"workspace-{day_tag}", encoding="utf-8")

    # Roaming Electron: estado real + caches/locks regenerables
    (roaming / "credentials.bin").write_bytes(b"enc-creds-" + day_tag.encode("ascii"))
    (roaming / "desktop-prefs.json").write_text(json.dumps({"theme": "dark"}), encoding="utf-8")
    (roaming / "server-compile-cache").mkdir(exist_ok=True)
    (roaming / "server-compile-cache" / "blob.bin").write_bytes(b"compile-cache")
    (roaming / "Code Cache").mkdir(exist_ok=True)
    (roaming / "Code Cache" / "c.bin").write_bytes(b"code-cache")
    (roaming / "GPUCache").mkdir(exist_ok=True)
    (roaming / "GPUCache" / "g.bin").write_bytes(b"gpu-cache")
    (roaming / "lockfile").write_text("pid", encoding="utf-8")

    open_conns = []
    for db_path, tbl in (
        (home / "messages.db", "messages"),
        (home / "runtime.db", "runtime"),
        (home / "registry.db", "registry"),
        (home / "bursts.db", "bursts"),
        (roaming / "cloud-sync" / "state.db", "sync_state"),
    ):
        c = _create_wal_db(db_path, tbl, [("day", day_tag), ("wal_marker", f"confirmed-{day_tag}")], hold_open=hold_wal)
        if c is not None:
            open_conns.append(c)

    return home, companion, workspace, roaming, out_dir, open_conns


def _make_subprocess_transport(rec_cfg_path: Path, clock_file: Path, log_file: Path):
    helper = rec_cfg_path.with_name("mausbot_peer.py")
    helper.write_text(
        f"""
import dataclasses, datetime as dt, json, os, sys
from pathlib import Path
sys.path[:0] = [{str(ROOT)!r}, {str(ROOT / "scripts")!r}]
from receiver import forced_entry

cfg_path = Path(sys.argv[1])
clock_path = Path(sys.argv[2])
log_path = Path(sys.argv[3])
cmd = sys.argv[4]
now_val = dt.datetime.fromisoformat(clock_path.read_text(encoding="utf-8").strip())
cfg = forced_entry.load_config(cfg_path)
cfg = dataclasses.replace(cfg, now=lambda: now_val, process_only_lab=(os.name == "nt"))
if hasattr(cfg.protect, "__self__"):
    auth = dataclasses.replace(cfg.protect.__self__, now=lambda: now_val)
    cfg = dataclasses.replace(cfg, protect=auth.protect_ingress)
read, write = forced_entry._binary_streams()
bytes_in = [0]
replies = []
def counted_read(n):
    chunk = read(n)
    bytes_in[0] += len(chunk)
    return chunk
def logged_write(data):
    replies.append(data.decode("ascii", "replace").strip())
    write(data)
rc = forced_entry.serve(cfg, cmd, counted_read, logged_write)
with log_path.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"cmd": cmd, "body_bytes": bytes_in[0], "rc": rc, "replies": replies}}) + chr(10))
raise SystemExit(rc)
""",
        encoding="utf-8",
    )

    def transport(command: str) -> list[str]:
        return [sys.executable, str(helper), str(rec_cfg_path), str(clock_file), str(log_file), command]

    return transport


class MausbotBackupTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()

    def tearDown(self):
        self._tmp.cleanup()

    def test_capture_preserves_wal_rows_excludes_caches_and_passes_restore_check(self):
        home, companion, workspace, roaming, out_dir, conns = _make_mausbot_install(
            self.root / "src", day_tag="WAL-LIVE", hold_wal=True,
        )
        try:
            self.assertTrue((home / "messages.db-wal").is_file())
            cfg = backup_mausbot.Settings(
                home=home, companion=companion, workspace=workspace,
                roaming=roaming, out_dir=out_dir, key_dir=self.root / "keys",
            )
            archive = out_dir / "mausbot-backup-20261215.tar"
            work = self.root / "work"
            work.mkdir()
            deadline = backup_mausbot.backup_hermes.Deadline(1e12, 1e12, lambda: 0.0)
            manifest = backup_mausbot.capture(
                cfg, archive, work, deadline, avoid=(out_dir,),
                created=dt.datetime(2026, 12, 15, 11, 0, tzinfo=dt.timezone.utc),
                host="test-host",
            )
        finally:
            for c in conns:
                c.close()

        paths = {entry["path"] for entry in manifest["files"]}
        self.assertIn("mausbot/bots.json", paths)
        self.assertIn("mausbot/messages.db", paths)
        self.assertIn("mausbot/runtime.db", paths)
        self.assertIn("mausbot/registry.db", paths)
        self.assertIn("mausbot/native/session-1.ndjson", paths)
        self.assertIn("companion/devices.json", paths)
        self.assertIn("workspace/readme.txt", paths)
        self.assertIn("roaming/credentials.bin", paths)
        self.assertIn("roaming/cloud-sync/state.db", paths)
        self.assertFalse(any(p.endswith(("-wal", "-shm", "-journal")) for p in paths))
        self.assertFalse(any(".openmausbot-server-child" in p or "lease" in p for p in paths))
        self.assertFalse(any("server-compile-cache" in p or "Code Cache" in p or "GPUCache" in p for p in paths))
        self.assertFalse(any("chrome-launcher.exe" in p or "SingletonLock" in p or "lockfile" in p for p in paths))

        ok, msg = restore_mausbot_check.check_tar(archive)
        self.assertTrue(ok, msg)
        self.assertIn("2 bots", msg)

        ext = self.root / "extracted"
        with tarfile.open(archive, "r") as tar:
            tar.extractall(ext, filter="data")
        conn = sqlite3.connect(ext / "mausbot" / "messages.db")
        try:
            row = conn.execute("SELECT v FROM messages WHERE k='wal_marker'").fetchone()
        finally:
            conn.close()
        self.assertEqual(row, ("confirmed-WAL-LIVE",))

    def test_unreadable_real_file_aborts_without_creating_archive(self):
        home, companion, workspace, roaming, out_dir, _ = _make_mausbot_install(self.root / "unreadable")
        cfg = backup_mausbot.Settings(
            home=home, companion=companion, workspace=workspace,
            roaming=roaming, out_dir=out_dir, key_dir=self.root / "keys",
        )
        archive = out_dir / "mausbot-backup-20261215.tar"
        work = self.root / "work_u"
        work.mkdir()
        deadline = backup_mausbot.backup_hermes.Deadline(1e12, 1e12, lambda: 0.0)
        real_open = Path.open
        def fail_bots(self_path, *args, **kwargs):
            if self_path.name == "soul.md":
                raise PermissionError("acceso denegado simulado")
            return real_open(self_path, *args, **kwargs)
        with mock.patch.object(Path, "open", fail_bots):
            with self.assertRaises(backup_mausbot.backup_hermes.BackupError):
                backup_mausbot.capture(
                    cfg, archive, work, deadline, avoid=(out_dir,),
                    created=dt.datetime(2026, 12, 15, 11, 0, tzinfo=dt.timezone.utc),
                    host="test-host",
                )
        self.assertFalse(archive.exists())

    def test_parse_settings_loads_opt_in_cron_config_and_mode_override(self):
        home, companion, workspace, roaming, out_dir, _ = _make_mausbot_install(self.root / "cron")
        state = backup_incremental.state_dir(home)
        state.mkdir(mode=0o700)
        (state / "config.json").write_text(
            json.dumps({
                "mode": "DELTA",
                "ssh": "/opt/git/ssh",
                "origin": "gon-pc",
                "family": "mausbot",
                "identity": "gon-pc-mausbot",
                "zone": "America/Los_Angeles",
                "consumers": ["onedrive", "b2"],
            }),
            encoding="utf-8",
        )
        parsed = backup_mausbot.parse_settings([
            "--home", str(home), "--companion", str(companion),
            "--workspace", str(workspace), "--roaming", str(roaming), "--out", str(out_dir),
        ])
        self.assertIsNotNone(parsed.h1)
        self.assertEqual(parsed.h1.mode, "DELTA")
        self.assertEqual(parsed.h1.family, "mausbot")
        self.assertEqual(parsed.ssh, ("/opt/git/ssh",))

        parsed_full = backup_mausbot.parse_settings([
            "--home", str(home), "--companion", str(companion),
            "--workspace", str(workspace), "--roaming", str(roaming), "--out", str(out_dir),
            "--h1-mode", "FULL",
        ])
        self.assertEqual(parsed_full.h1.mode, "FULL")

    @unittest.skipUnless(ZSTD_BIN, "requiere zstd para probar DELTA real")
    def test_distributed_h1_three_days_delta_hold_and_restore(self):
        home, companion, workspace, roaming, out_dir, _ = _make_mausbot_install(self.root / "dist", day_tag="A")
        consume = self.root / "consume"
        private = self.root / "private"
        coverage = self.root / "coverage"
        for d in (consume, private, coverage):
            d.mkdir(mode=0o700)
        (coverage / "authority.lock").write_bytes(b"")

        rec_cfg_path = self.root / "receiver.json"
        rec_cfg_path.write_text(json.dumps({
            "origin": "gon-pc",
            "family": "mausbot",
            "consume": str(consume),
            "private": str(private),
            "zone": "UTC",
            "zstd": ZSTD_BIN,
            "max_tar": 256 << 20,
            "max_patch": 64 << 20,
            "min_free": 1 << 20,
            "seconds": 300,
            "consumers": ["onedrive", "b2"],
            "coverage_dir": str(coverage),
        }), encoding="utf-8")

        clock_file = self.root / "clock.txt"
        log_file = self.root / "wire.jsonl"
        clock = [dt.datetime(2026, 12, 14, 11, 0, tzinfo=dt.timezone.utc)]
        clock_file.write_text(clock[0].isoformat(), encoding="utf-8")
        transport = _make_subprocess_transport(rec_cfg_path, clock_file, log_file)
        codec = backup_h1.build_codec(ZSTD_BIN, max_tar=256 << 20)

        def make_cfg(mode):
            return backup_mausbot.Settings(
                home=home, companion=companion, workspace=workspace,
                roaming=roaming, out_dir=out_dir, key_dir=self.root / "keys",
                h1=backup_incremental.H1Settings(
                    mode=mode, origin="gon-pc", family="mausbot",
                    identity="gon-pc-mausbot", zone="UTC", codec=codec,
                    max_tar=256 << 20, max_patch=64 << 20,
                    now=lambda: clock[0], transport=transport,
                    consumers=("onedrive", "b2"),
                ),
            )

        # Dia A: FULL
        self.assertEqual(backup_mausbot.main(settings=make_cfg("FULL")), 0)
        tar_a = consume / "mausbot-backup-20261214.tar"
        self.assertTrue(tar_a.is_file())
        ok_a, msg_a = restore_mausbot_check.check_tar(tar_a)
        self.assertTrue(ok_a, msg_a)

        # Dia B: cambia solo 1 fila WAL + 1 archivo -> DELTA diminuto
        clock[0] = dt.datetime(2026, 12, 15, 11, 0, tzinfo=dt.timezone.utc)
        clock_file.write_text(clock[0].isoformat(), encoding="utf-8")
        _create_wal_db(home / "messages.db", "messages", [("day", "B"), ("wal_marker", "confirmed-B")])
        (home / "bots" / "b1" / "soul.md").write_text("maus-B", encoding="utf-8")
        self.assertEqual(backup_mausbot.main(settings=make_cfg("DELTA")), 0)
        tar_b = consume / "mausbot-backup-20261215.tar"
        self.assertTrue(tar_b.is_file())
        with tar_b.open("rb") as f1, (out_dir / "mausbot-backup-20261215.tar").open("rb") as f2:
            self.assertEqual(
                hashlib.file_digest(f1, "sha256").hexdigest(),
                hashlib.file_digest(f2, "sha256").hexdigest(),
            )
        ok_b, msg_b = restore_mausbot_check.check_tar(tar_b)
        self.assertTrue(ok_b, msg_b)

        # Verifica ahorro real del parche DELTA frente al tar FULL
        wire_entries = [json.loads(l) for l in log_file.read_text(encoding="utf-8").splitlines()]
        full_body = [e["body_bytes"] for e in wire_entries if " FULL " in e["cmd"]][0]
        delta_body = [e["body_bytes"] for e in wire_entries if " DELTA " in e["cmd"]][0]
        self.assertLess(delta_body, full_body // 4)

        # Dia C sin recibo de b2: debe rechazar con ERR HOLD y conservar A y B intactos
        clock[0] = dt.datetime(2026, 12, 16, 11, 0, tzinfo=dt.timezone.utc)
        clock_file.write_text(clock[0].isoformat(), encoding="utf-8")
        _create_wal_db(home / "messages.db", "messages", [("day", "C"), ("wal_marker", "confirmed-C")])
        for day_str, path in (("20261214", tar_a), ("20261215", tar_b)):
            _write_receipt(coverage, "onedrive", day_str, path, f"od-{day_str}", clock[0])
        with tar_a.open("rb") as fa, tar_b.open("rb") as fb:
            sha_a_before = hashlib.file_digest(fa, "sha256").hexdigest()
            sha_b_before = hashlib.file_digest(fb, "sha256").hexdigest()
        hold_before = len(log_file.read_text(encoding="utf-8").splitlines())
        self.assertEqual(backup_mausbot.main(settings=make_cfg("DELTA")), 1)
        hold_entries = [json.loads(l) for l in log_file.read_text(encoding="utf-8").splitlines()[hold_before:]]
        self.assertTrue(any("ERR HOLD" in r for e in hold_entries for r in e["replies"]), hold_entries)
        self.assertFalse((consume / "mausbot-backup-20261216.tar").exists())
        self.assertTrue(tar_a.is_file() and tar_b.is_file())
        with tar_a.open("rb") as fa, tar_b.open("rb") as fb:
            self.assertEqual(hashlib.file_digest(fa, "sha256").hexdigest(), sha_a_before)
            self.assertEqual(hashlib.file_digest(fb, "sha256").hexdigest(), sha_b_before)

        # Cuando b2 tambien emite recibo verificado, C entra y restaura limpio
        for day_str, path in (("20261214", tar_a), ("20261215", tar_b)):
            _write_receipt(coverage, "b2", day_str, path, f"b2-{day_str}", clock[0])
        self.assertEqual(backup_mausbot.main(settings=make_cfg("DELTA")), 0)
        tar_c = consume / "mausbot-backup-20261216.tar"
        self.assertTrue(tar_c.is_file())
        ok_c, msg_c = restore_mausbot_check.check_tar(tar_c)
        self.assertTrue(ok_c, msg_c)

        # Re-ejecutar el mismo dia C en DELTA es idempotente (0 bytes de cuerpo, RC=0)
        before_count = len(log_file.read_text(encoding="utf-8").splitlines())
        self.assertEqual(backup_mausbot.main(settings=make_cfg("DELTA")), 0)
        after_entries = [json.loads(l) for l in log_file.read_text(encoding="utf-8").splitlines()[before_count:]]
        self.assertTrue(after_entries)
        self.assertTrue(all(e["body_bytes"] == 0 and " QUERY " in e["cmd"] for e in after_entries))

        # Conflicto explicito: misma fecha 20261215 con SHA distinto -> ERR CONFLICT sin reemplazar B
        import subprocess as sp
        conflict_cmd = transport(f"H1 FULL 20261215 {'f' * 64} {tar_b.stat().st_size}")
        cp = sp.run(conflict_cmd, input=b"", capture_output=True)
        self.assertEqual(cp.returncode, 1)
        self.assertEqual(cp.stdout.decode("ascii", "replace").strip(), "ERR CONFLICT")
        with tar_b.open("rb") as fb:
            self.assertEqual(hashlib.file_digest(fb, "sha256").hexdigest(), sha_b_before)



    def test_hermes_archive_rejected_by_mausbot_receiver(self):
        from backup_archive import rules_for_family, validate
        from backup_h1 import Budget, Fault
        from backup_support import make_install, make_receiver, run_main, settings as hermes_settings

        hroot = self.root / "hermes_cross"
        home, user = make_install(hroot)
        rec = make_receiver(hroot)
        hcfg = hermes_settings(home, user, hroot, rec, today=dt.date(2026, 12, 15))
        self.assertEqual(run_main(hcfg), (0, ""))
        htar = hcfg.out_dir / "hermes-backup-20261215.tar"
        scratch = self.root / "cross_scratch"
        scratch.mkdir()
        with htar.open("rb") as fh:
            with self.assertRaises(Fault) as ctx:
                validate(
                    fh, htar.stat().st_size, scratch, rules_for_family("mausbot"),
                    "20261215", dt.timezone.utc, Budget.start(30),
                )
        self.assertEqual(ctx.exception.code, "ARCHIVE")



    def test_hermes_and_incremental_share_state_dir_for_dot_prefixed_home(self):
        dot_home = self.root / ".hermes"
        dot_home.mkdir()
        self.assertEqual(backup_incremental.state_dir(dot_home), self.root / ".hermes-h1")
        self.assertEqual(backup_incremental.lock_path(dot_home), self.root / ".hermes-backup.lock")
        plain_home = self.root / "hermes"
        plain_home.mkdir()
        self.assertEqual(backup_incremental.state_dir(plain_home), self.root / ".hermes-h1")
        self.assertEqual(backup_incremental.lock_path(plain_home), self.root / ".hermes-backup.lock")

    def test_workspace_cache_preserved_and_non_sqlite_journal_fails_visibly(self):
        home, companion, workspace, roaming, out_dir, _ = _make_mausbot_install(self.root / "narrow")
        (workspace / "Cache").mkdir(exist_ok=True)
        (workspace / "Cache" / "real.txt").write_text("keep-me", encoding="utf-8")
        cfg = backup_mausbot.Settings(
            home=home, companion=companion, workspace=workspace,
            roaming=roaming, out_dir=out_dir, key_dir=self.root / "keys",
        )
        archive = out_dir / "mausbot-backup-20261215.tar"
        work = self.root / "work_narrow"
        work.mkdir()
        deadline = backup_mausbot.backup_hermes.Deadline(1e12, 1e12, lambda: 0.0)
        manifest = backup_mausbot.capture(
            cfg, archive, work, deadline, avoid=(out_dir,),
            created=dt.datetime(2026, 12, 15, 11, 0, tzinfo=dt.timezone.utc),
            host="test-host",
        )
        paths = {entry["path"] for entry in manifest["files"]}
        self.assertIn("workspace/Cache/real.txt", paths)

        # Un documento terminado en -journal sin base SQLite hermana debe fallar visiblemente
        (workspace / "notas-2026-journal").write_text("no soy sqlite", encoding="utf-8")
        with self.assertRaises(backup_mausbot.backup_hermes.BackupError):
            backup_mausbot.capture(
                cfg, out_dir / "mausbot-backup-20261216.tar", work, deadline, avoid=(out_dir,),
                created=dt.datetime(2026, 12, 16, 11, 0, tzinfo=dt.timezone.utc),
                host="test-host",
            )
        (workspace / "notas-2026-journal").unlink()

        # Tampoco se omite un .db-wal huerfano dentro de mausbot/workspaces sin base SQLite real
        (home / "workspaces" / "w1" / "notas.db-wal").write_text("huerfano", encoding="utf-8")
        with self.assertRaises(backup_mausbot.backup_hermes.BackupError):
            backup_mausbot.capture(
                cfg, out_dir / "mausbot-backup-20261216.tar", work, deadline, avoid=(out_dir,),
                created=dt.datetime(2026, 12, 16, 11, 0, tzinfo=dt.timezone.utc),
                host="test-host",
            )
        (home / "workspaces" / "w1" / "notas.db-wal").unlink()

        # Una raiz que contiene o coincide con el directorio de estado H1 debe rechazarse
        state_dir = backup_incremental.state_dir(home.resolve())
        state_dir.mkdir(exist_ok=True)
        (state_dir / "id_ed25519").write_text("PRIVKEY", encoding="utf-8")
        bad_cfg = backup_mausbot.Settings(
            home=home, companion=companion, workspace=state_dir,
            roaming=roaming, out_dir=out_dir, key_dir=state_dir,
        )
        with self.assertRaises(backup_mausbot.backup_hermes.BackupError):
            backup_mausbot.capture(
                bad_cfg, out_dir / "mausbot-backup-20261216.tar", work, deadline, avoid=(out_dir,),
                created=dt.datetime(2026, 12, 16, 11, 0, tzinfo=dt.timezone.utc),
                host="test-host",
            )

    def test_restore_check_rejects_traversal_duplicates_extra_members_and_bad_bots_json(self):
        import io
        home, companion, workspace, roaming, out_dir, _ = _make_mausbot_install(self.root / "tamper")
        cfg = backup_mausbot.Settings(
            home=home, companion=companion, workspace=workspace,
            roaming=roaming, out_dir=out_dir, key_dir=self.root / "keys",
        )
        good = out_dir / "mausbot-backup-20261215.tar"
        work = self.root / "work_t"
        work.mkdir()
        deadline = backup_mausbot.backup_hermes.Deadline(1e12, 1e12, lambda: 0.0)
        backup_mausbot.capture(
            cfg, good, work, deadline, avoid=(out_dir,),
            created=dt.datetime(2026, 12, 15, 11, 0, tzinfo=dt.timezone.utc),
            host="test-host",
        )
        ok, msg = restore_mausbot_check.check_tar(good)
        self.assertTrue(ok, msg)

        def rebuild_tar(dest: Path, mutator):
            with tarfile.open(good, "r") as src, tarfile.open(dest, "w") as dst:
                items = [(m, src.extractfile(m).read()) for m in src.getmembers()]
                for name, data in mutator(items):
                    info = tarfile.TarInfo(name)
                    info.size = len(data)
                    dst.addfile(info, io.BytesIO(data))

        # 1. Miembro extra fuera de manifest.json
        extra_tar = self.root / "extra.tar"
        rebuild_tar(extra_tar, lambda items: [(m.name, d) for m, d in items] + [("mausbot/unlisted.txt", b"x")])
        ok, _ = restore_mausbot_check.check_tar(extra_tar)
        self.assertFalse(ok)

        # 2. Miembro duplicado
        dup_tar = self.root / "dup.tar"
        rebuild_tar(dup_tar, lambda items: [(m.name, d) for m, d in items] + [("mausbot/bots.json", b"{}")])
        ok, _ = restore_mausbot_check.check_tar(dup_tar)
        self.assertFalse(ok)

        # 3. Referencia exterior en manifest.json (../outside)
        secret_outside = self.root / "outside.txt"
        secret_outside.write_text("secret", encoding="utf-8")
        trav_tar = self.root / "trav.tar"
        def add_trav(items):
            out = []
            for m, d in items:
                if m.name == "manifest.json":
                    mf = json.loads(d)
                    mf["files"].append({
                        "path": "../outside.txt",
                        "size": 6,
                        "sha256": hashlib.sha256(b"secret").hexdigest(),
                        "sqlite": False,
                    })
                    d = json.dumps(mf).encode("utf-8")
                out.append((m.name, d))
            return out
        rebuild_tar(trav_tar, add_trav)
        ok, _ = restore_mausbot_check.check_tar(trav_tar)
        self.assertFalse(ok)

        # 4. bots.json con valor null (JSON valido pero tipo invalido)
        null_bots = self.root / "null_bots.tar"
        def set_null_bots(items):
            out = []
            for m, d in items:
                if m.name == "mausbot/bots.json":
                    d = b"null"
                elif m.name == "manifest.json":
                    mf = json.loads(d)
                    for e in mf["files"]:
                        if e["path"] == "mausbot/bots.json":
                            e["size"] = 4
                            e["sha256"] = hashlib.sha256(b"null").hexdigest()
                    d = json.dumps(mf).encode("utf-8")
                out.append((m.name, d))
            return out
        rebuild_tar(null_bots, set_null_bots)
        ok, _ = restore_mausbot_check.check_tar(null_bots)
        self.assertFalse(ok)

        # 5. bots.json con {"bots": null} tambien debe rechazarse
        null_field = self.root / "null_bots_field.tar"
        def set_null_field(items):
            out = []
            payload = b'{"bots": null}'
            for m, d in items:
                if m.name == "mausbot/bots.json":
                    d = payload
                elif m.name == "manifest.json":
                    mf = json.loads(d)
                    for e in mf["files"]:
                        if e["path"] == "mausbot/bots.json":
                            e["size"] = len(payload)
                            e["sha256"] = hashlib.sha256(payload).hexdigest()
                    d = json.dumps(mf).encode("utf-8")
                out.append((m.name, d))
            return out
        rebuild_tar(null_field, set_null_field)
        ok, _ = restore_mausbot_check.check_tar(null_field)
        self.assertFalse(ok)



    def test_inaccessible_root_permission_error_aborts_capture(self):
        home, companion, workspace, roaming, out_dir, _ = _make_mausbot_install(self.root / "perm_root")
        cfg = backup_mausbot.Settings(
            home=home, companion=companion, workspace=workspace,
            roaming=roaming, out_dir=out_dir, key_dir=self.root / "keys",
        )
        work = self.root / "work_perm"
        work.mkdir()
        deadline = backup_mausbot.backup_hermes.Deadline(1e12, 1e12, lambda: 0.0)
        real_lstat = Path.lstat
        def deny_workspace(self_path, *args, **kwargs):
            if self_path == workspace:
                raise PermissionError("acceso denegado a workspace")
            return real_lstat(self_path, *args, **kwargs)
        with mock.patch.object(Path, "lstat", deny_workspace):
            with self.assertRaises(backup_mausbot.backup_hermes.BackupError):
                backup_mausbot.capture(
                    cfg, out_dir / "mausbot-backup-20261215.tar", work, deadline, avoid=(out_dir,),
                    created=dt.datetime(2026, 12, 15, 11, 0, tzinfo=dt.timezone.utc),
                    host="test-host",
                )


if __name__ == "__main__":
    unittest.main()
