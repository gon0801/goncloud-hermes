import contextlib
import datetime as dt
import functools
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from backup_support import ROOT, backup_hermes, make_install, run_main, settings, write
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from backup_h1 import Budget, Fault, Request, response
from backup_incremental import H1Settings, exchange, prune_local
from backup_storage import BackendReceipt, Coverage, SourcePin
from test_restore_hermes_check import rewrite


A = dt.datetime(2026, 10, 15, 23, 58, tzinfo=dt.timezone.utc)
B = A + dt.timedelta(days=1)
DAY_A = "20261015"
DAY_B = "20261016"
SHA = "1" * 64
BRIDGE = ROOT / "tests/h1_lab_transport.py"


class Lab:
    def __init__(self, root, *, codec=None):
        self.root = root
        self.home, self.user = make_install(root)
        self.consume = root / "published"
        self.private = root / "private"
        self.consume.mkdir()
        self.private.mkdir(mode=0o700)
        self.config_file = root / "lab.json"
        self.codec = codec
        self.receiver(now=A, zstd=str(codec.executable) if codec else None)

    def receiver(self, **settings):
        values = json.loads(self.config_file.read_text()) if self.config_file.exists() else {
            "consume": str(self.consume), "private": str(self.private),
        }
        instant = settings.pop("now", None)
        if instant:
            values["now"] = instant.isoformat()
        values.update(settings)
        write(self.config_file, json.dumps(values))

    def transport(self, command):
        return [sys.executable, str(BRIDGE), "bridge", str(self.config_file), command]

    def config(self, mode="FULL", now=A, **options):
        h1 = H1Settings(
            mode, "lab-origin", "hermes", "lab-session", "UTC", codec=self.codec,
            now=lambda: now, transport=self.transport, query_wait=0.03, **options,
        )
        return settings(
            self.home, self.user, self.root, self.root / "unused", h1=h1,
            server="lab@isolated.invalid", budget=60,
        )

    def pending(self):
        path = self.home.parent / f".{self.home.name}-h1/sender.sqlite3"
        with contextlib.closing(sqlite3.connect(path)) as db:
            return json.loads(db.execute("SELECT body FROM state").fetchone()[0])["pending"]

    def calls(self):
        log = self.config_file.with_name("transport.jsonl")
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def final(self, date):
        return self.consume / f"hermes-backup-{date}.tar"


class ProtocolTest(unittest.TestCase):
    def setUp(self):
        self.lab = Lab(Path(self.enterContext(tempfile.TemporaryDirectory())))

    def exchange(self, request, source=None):
        return exchange(self.lab.config(), request, source, Budget.start(8))

    def entry(self, command, data=b""):
        encoded = command.encode("utf-8")
        return subprocess.run(
            [sys.executable, str(BRIDGE), "entry", str(self.lab.config_file)],
            input=len(encoded).to_bytes(2, "big") + encoded + data,
            capture_output=True, timeout=12,
        )

    def test_wire_rejects_noncanonical_formats_before_ready(self):
        commands = [
            f"H1  QUERY {DAY_A} {SHA}", f"H1 QUERY {DAY_A} {SHA}\n",
            f"H1 QUERY 20260229 {SHA}", f"H1 QUERY {DAY_A} {SHA.upper().replace('1', 'A')}",
            f"H1 FULL {DAY_A} {SHA} 01", f"H1 FULL {DAY_A} {SHA} 0",
            f"H1 DELTA {DAY_A} {SHA} 1 {DAY_A} {SHA} 2",
            f"H1 FULL {DAY_A} {SHA} 21474836481", f"H1 QUERY {DAY_A} {SHA} extra",
        ]
        for index, command in enumerate(commands):
            with self.subTest(index=index):
                result = self.entry(command)
                self.assertEqual(result.returncode, 1)
                expected = b"ERR LIMIT\n" if "21474836481" in command else b"ERR FORMAT\n"
                self.assertEqual(result.stdout, expected)
                self.assertEqual(result.stderr, b"")
        self.assertEqual(self.entry(f"H1 QUERY {DAY_A} {SHA}", b"x").stdout, b"ERR BODY\n")
        self.assertEqual(list(self.lab.consume.iterdir()), [])

    def test_body_eof_hash_and_date_fail_closed(self):
        digest = hashlib.sha256(b"synthetic").hexdigest()
        invalid = self.entry(f"H1 FULL 20261014 {digest} 2", b"x")
        self.assertEqual(invalid.stdout, b"READY\nERR BODY\n")
        self.assertEqual(self.entry(f"H1 QUERY 20261014 {digest}").stdout,
                         f"ABSENT 20261014 {digest}\n".encode())
        self.assertEqual(self.entry(f"H1 FULL 20261018 {digest} 2").stdout, b"ERR HOLD\n")
        self.assertEqual(self.entry(f"H1 FULL 20261014 {digest} 2", b"xxx").stdout,
                         b"READY\nERR BODY\n")
        self.assertEqual(self.entry(f"H1 FULL 20261014 {digest} 2", b"xx").stdout,
                         b"READY\nERR HASH\n")
        self.assertEqual(list(self.lab.consume.iterdir()), [])

    def test_lost_ack_probes_same_key_and_duplicate_is_ack_without_body(self):
        self.lab.receiver(drop_ack=True)
        self.assertEqual(run_main(self.lab.config()), (0, ""))
        self.lab.receiver(drop_ack=False)
        final = self.lab.final(DAY_A)
        with final.open("rb") as source:
            digest = hashlib.file_digest(source, "sha256").hexdigest()
        duplicate = Request("FULL", DAY_A, digest, final.stat().st_size)
        self.assertEqual(self.exchange(duplicate, final), "ACK")
        with self.assertRaisesRegex(Fault, "CONFLICT"):
            self.exchange(replace(duplicate, sha=SHA), final)
        calls = self.lab.calls()
        self.assertEqual([(call["verb"], call["body"]) for call in calls],
                         [("FULL", final.stat().st_size), ("QUERY", 0), ("FULL", 0), ("FULL", 0)])
        self.assertEqual(list(self.lab.consume.iterdir()), [final])

    def test_process_death_after_prepare_or_link_recovers_without_second_upload(self):
        for phase in ("after_prepared", "after_link", "after_sync", "after_commit"):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as temp:
                lab = Lab(Path(temp))
                lab.receiver(crash=phase)
                # QUERY in the first invocation reconciles the prepare, or
                # observes the committed row. There is one body either way.
                self.assertEqual(run_main(lab.config()), (0, ""))
                records = lab.calls()
                self.assertEqual([(item["verb"], item["body"] > 0) for item in records],
                                 [("FULL", True), ("QUERY", False)])
                self.assertEqual(len(list(lab.consume.iterdir())), 1)

    def test_process_death_mid_body_preserves_pending_across_midnight(self):
        self.lab.receiver(crash="during_body")
        code, _ = run_main(self.lab.config())
        self.assertEqual(code, 1)
        pending = self.lab.pending()
        self.assertEqual(pending["date"], DAY_A)
        self.lab.receiver(crash=None, now=B)
        # QUERY alone never resends an absent operation.
        code, _ = run_main(self.lab.config("QUERY", now=B))
        self.assertEqual(code, 1)
        self.assertEqual(self.lab.pending(), pending)
        self.assertEqual([record["verb"] for record in self.lab.calls()], ["FULL", "QUERY", "QUERY"])
        self.assertEqual(list(self.lab.consume.iterdir()), [])
        # The normal send mode recovers automatically after confirming ABSENT,
        # preserving the original frozen date and SHA across midnight.
        self.assertEqual(run_main(self.lab.config("FULL", now=B)), (0, ""))
        self.assertTrue(self.lab.final(DAY_A).is_file())
        self.assertFalse(self.lab.final(DAY_B).exists())

    def test_variants_and_orphans_block_queries_without_disclosing_hashes(self):
        self.assertEqual(run_main(self.lab.config()), (0, ""))
        write(self.lab.consume / f"hermes-backup-{DAY_A}.tar.gz", "synthetic")
        answer = self.entry(f"H1 QUERY {DAY_A} {SHA}")
        self.assertEqual(answer.stdout, b"ERR DRIFT\n")
        self.assertEqual(answer.stderr, b"")

    def test_wrong_date_and_space_are_rejected_before_body(self):
        answer = self.entry(f"H1 FULL 20261019 {SHA} 1234")
        self.assertEqual(answer.stdout, b"ERR DATE\n")
        self.lab.receiver(min_free=1 << 60)
        code, line = run_main(self.lab.config())
        self.assertEqual(code, 1)
        self.assertIn("SPACE", line)
        calls = self.lab.calls()
        self.assertEqual([(call["verb"], call["body"]) for call in calls], [("FULL", 0)])
        self.assertEqual(list(self.lab.consume.iterdir()), [])

    def test_receiver_budget_bounds_a_peer_that_never_closes_the_body(self):
        self.lab.receiver(seconds=1.5)
        command = f"H1 FULL {DAY_A} {SHA} 3".encode("ascii")
        with subprocess.Popen(
            [sys.executable, str(BRIDGE), "entry", str(self.lab.config_file)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ) as peer:
            peer.stdin.write(len(command).to_bytes(2, "big") + command)
            peer.stdin.flush()
            self.assertEqual(peer.wait(timeout=6), 1)
            self.assertEqual(peer.stdout.read(), b"READY\nERR TIME\n")
            self.assertEqual(peer.stderr.read(), b"")
        self.assertEqual(list(self.lab.consume.iterdir()), [])

    def test_authentication_failure_does_not_retry_or_emit_diagnostics(self):
        source = write(self.lab.root / "auth_failure.py", r'''
import sys
sys.stderr.write("Permission denied (publickey): synthetic-private-diagnostic\n")
sys.exit(255)
''')
        calls = []

        def peer(command):
            calls.append(command.split(" ")[1])
            return [sys.executable, str(source)]

        config = self.lab.config()
        code, line = run_main(replace(config, h1=replace(config.h1, transport=peer)))
        self.assertEqual(code, 1)
        self.assertNotIn("synthetic-private-diagnostic", line)
        self.assertEqual(calls, ["FULL"])
        self.assertEqual(self.lab.pending()["status"], "BLOCKED")

    def test_extra_stdout_cannot_be_accepted_as_a_previous_ack(self):
        source = write(self.lab.root / "unexpected_stdout.py", r'''
import sys
_, _, date, sha, *_ = sys.argv[1].split(" ")
sys.stdout.buffer.write(f"ACK {date} {sha}\nextra\n".encode("ascii"))
''')
        config = self.lab.config()
        config = replace(config, h1=replace(config.h1, transport=lambda command: [
            sys.executable, str(source), command,
        ]))
        self.assertEqual(run_main(config), (1, "ERROR respaldo Hermes: FORMAT\n"))
        self.assertFalse(config.out_dir.exists())

    def test_missing_committed_file_does_not_report_absent(self):
        self.assertEqual(run_main(self.lab.config()), (0, ""))
        self.lab.final(DAY_A).unlink()
        self.assertEqual(self.entry(f"H1 QUERY {DAY_A} {SHA}").stdout, b"ERR DRIFT\n")

    def test_full_return_requires_local_and_receiver_authorizations(self):
        self.assertEqual(run_main(self.lab.config()), (0, ""))
        code, line = run_main(self.lab.config("RETURN_FULL", B))
        self.assertEqual(code, 1)
        self.assertIn("HOLD", line)
        self.assertIsNone(self.lab.pending())
        code, _ = run_main(replace(self.lab.config(now=B), h1=None))
        self.assertEqual(code, 1)
        self.assertEqual(len(self.lab.calls()), 1)
        self.assertEqual(list(self.lab.consume.iterdir()), [self.lab.final(DAY_A)])

    def test_installation_lock_precedes_cleanup_or_transport(self):
        from backup_storage import exclusive
        lock = self.lab.home.parent / f".{self.lab.home.name}-backup.lock"
        with exclusive(lock, lambda: 0):
            code, line = run_main(self.lab.config())
        self.assertEqual(code, 1)
        self.assertIn("curso", line)
        self.assertEqual(self.lab.calls(), [])

    def test_bad_base_and_truncated_tar(self):
        # Configure a codec path the test must never invoke.
        self.lab.receiver(zstd=str(Path(sys.executable).resolve()))
        answer = self.entry(f"H1 DELTA {DAY_A} {SHA} 1024 20261014 {SHA} 3")
        self.assertEqual(answer.stdout, b"ERR BASE\n")
        body = bytes(512)
        digest = hashlib.sha256(body).hexdigest()
        answer = self.entry(f"H1 FULL {DAY_A} {digest} {len(body)}", body)
        self.assertEqual(answer.stdout, b"READY\nERR ARCHIVE\n")

    def test_archive_drift_and_incorrect_capture_date_are_rejected(self):
        with tempfile.TemporaryDirectory() as other:
            source = Lab(Path(other))
            self.assertEqual(run_main(source.config()), (0, ""))
            final = source.final(DAY_A)
            self.lab.receiver(now=B)
            data = final.read_bytes()
            digest = hashlib.sha256(data).hexdigest()
            wrong_day = self.entry(f"H1 FULL {DAY_B} {digest} {len(data)}", data)
            self.assertEqual(wrong_day.stdout, b"READY\nERR ARCHIVE\n")
        for change in ((b"altered", False), (None, True), (b"invalid sqlite", True)):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as temp:
                source = Lab(Path(temp) / "source")
                receiver = Lab(Path(temp) / "receiver")
                self.assertEqual(run_main(source.config()), (0, ""))
                final = source.final(DAY_A)
                rewrite(final, {"home/kanban.db": change})
                data = final.read_bytes()
                request = Request("FULL", DAY_A, hashlib.sha256(data).hexdigest(), len(data))
                with self.assertRaisesRegex(Fault, "ARCHIVE"):
                    exchange(receiver.config(), request, final, Budget.start(8))
                self.assertEqual(list(receiver.consume.iterdir()), [])

    def test_simultaneous_conflicting_and_identical_requests_get_no_ready(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Lab(Path(temp))
            self.assertEqual(run_main(source.config()), (0, ""))
            data = source.final(DAY_A).read_bytes()
        request = Request("FULL", DAY_A, hashlib.sha256(data).hexdigest(), len(data))
        command = request.command().encode("ascii")
        with subprocess.Popen(
            [sys.executable, str(BRIDGE), "entry", str(self.lab.config_file)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ) as first:
            first.stdin.write(len(command).to_bytes(2, "big") + command)
            first.stdin.flush()
            self.assertEqual(first.stdout.readline(), b"READY\n")
            for competing in (request, replace(request, sha=SHA)):
                self.assertEqual(self.entry(competing.command()).stdout, b"ERR BUSY\n")
            final, stderr = first.communicate(data, timeout=10)
        self.assertEqual((final, stderr, first.returncode), (response("ACK", request), b"", 0))
        self.assertEqual(self.lab.final(DAY_A).read_bytes(), data)
        self.assertEqual(list(self.lab.consume.iterdir()), [self.lab.final(DAY_A)])

    def test_two_consumer_guards_and_explicit_retirement(self):
        from receiver.ingress import Config, prune

        names = ("lab-one", "lab-two")
        c = B + dt.timedelta(days=1)
        day_c = c.strftime("%Y%m%d")

        @contextlib.contextmanager
        def local_authority(operation, budget):
            base = operation["base"]
            yield Coverage(pins=tuple(
                SourcePin(name, base["date"], base["sha"], f"lab-pinned-{name}") for name in names
            ))

        self.assertEqual(run_main(self.lab.config()), (0, ""))
        self.lab.receiver(now=B, protected=True)
        config_b = self.lab.config("RETURN_FULL", B, authorize_full=local_authority, consumers=names)
        self.assertEqual(run_main(config_b), (0, ""))
        original = {day: self.lab.final(day).read_bytes() for day in (DAY_A, DAY_B)}
        self.lab.receiver(now=c)
        config_c = self.lab.config("RETURN_FULL", c, authorize_full=local_authority, consumers=names)
        original_open = Path.open

        def deny(path, *args, **kwargs):
            if path == backup_hermes.native(self.lab.home / "auth.json"):
                raise PermissionError(13, "synthetic denied", None, 5)
            return original_open(path, *args, **kwargs)

        count = len(self.lab.calls())
        with mock.patch.object(Path, "open", deny):
            code, line = run_main(config_c)
        self.assertEqual(code, 1)
        self.assertIn("home/auth.json", line)
        self.assertEqual(len(self.lab.calls()), count)
        self.lab.receiver(unprotected=[names[0]])
        self.assertEqual(run_main(config_c), (1, "ERROR respaldo Hermes: HOLD\n"))
        pending = self.lab.pending()
        frozen = self.lab.home.parent / ".hermes-h1" / "frozen" / pending["token"] / "archive.tar"
        req = Request("FULL", day_c, pending["sha"], pending["size"])
        self.lab.receiver(unprotected=[names[1]])
        with self.assertRaisesRegex(Fault, "HOLD"):
            self.exchange(req, frozen)
        self.assertEqual([call["body"] for call in self.lab.calls()[count:]], [0, 0])
        self.assertEqual({day: self.lab.final(day).read_bytes() for day in original}, original)
        self.assertFalse(self.lab.final(day_c).exists())
        self.lab.receiver(unprotected=[])
        self.assertEqual(self.exchange(req, frozen), "ACK")
        self.assertEqual(run_main(self.lab.config("QUERY", c)), (0, ""))
        config = Config(
            "lab-origin", "hermes", self.lab.consume, self.lab.private,
            dt.timezone.utc, lambda: c, consumers=names, process_only_lab=True,
        )

        @contextlib.contextmanager
        def receipt(snapshot, budget, covered=names):
            yield Coverage(receipts=tuple(
                BackendReceipt(name, snapshot.date, snapshot.sha, f"lab-{name}",
                               c, snapshot.sha, True) for name in covered
            ))

        with self.assertRaisesRegex(Fault, "HOLD"):
            prune(config, lambda snap, budget: receipt(snap, budget, names[:1]))
        with self.assertRaisesRegex(Fault, "HOLD"):
            prune_local(config_c, lambda snap, budget: receipt(snap, budget, names[1:]))
        self.assertEqual(len(list(self.lab.consume.glob("*.tar"))), 3)
        if os.environ.get("H1_COVERAGE_TEST"):
            import runpy
            from types import SimpleNamespace

            main = runpy.run_path(os.environ["H1_COVERAGE_TEST"])["main"]
            spec = SimpleNamespace(family="hermes", config_path=Path("/test config's/path"),
                                   journal_path=self.lab.private / "journal.sqlite3")
            authority = SimpleNamespace(retire=receipt)
            cfg = replace(config, protect=authority.__repr__)
            def invoke(args, **kwargs):
                self.assertEqual(args[:4], ["/usr/sbin/runuser", "-u", "clawbackup", "--"])
                self.assertEqual(args[-1], str(spec.config_path))
                with mock.patch.object(sys, "argv", ["-c", args[-1]]), \
                     mock.patch.object(sys, "path", sys.path.copy()), \
                     mock.patch("receiver.forced_entry.load_config", return_value=cfg):
                    exec(args[-2], {})
                return subprocess.CompletedProcess(args, 0, "PRUNE_OK", "")

            with mock.patch.dict(main.__globals__, _load_specs=lambda: [spec],
                                 _verify_backend=lambda *args: 0), \
                 mock.patch.object(subprocess, "run", side_effect=invoke):
                with mock.patch.object(Path, "unlink", side_effect=InterruptedError):
                    self.assertEqual(main([]), 1)
                self.assertEqual(main([]), 0)
                self.assertEqual(main([]), 0)
        else:
            prune(config, receipt)
        prune_local(config_c, receipt)
        self.assertEqual({item.name for item in self.lab.consume.glob("*.tar")},
                         {self.lab.final(day).name for day in (DAY_B, day_c)})
        self.assertEqual({item.name for item in config_c.out_dir.glob("*.tar")},
                         {self.lab.final(day).name for day in (DAY_B, day_c)})
        sha_a = hashlib.sha256(original[DAY_A]).hexdigest()
        self.assertEqual(self.entry(f"H1 QUERY {DAY_A} {sha_a}").stdout,
                         f"RETIRED {DAY_A} {sha_a}\n".encode("ascii"))

        if os.environ.get("H1_COVERAGE_TEST"):
            tomorrow = c + dt.timedelta(days=1)
            self.lab.receiver(now=tomorrow)
            self.assertEqual(run_main(self.lab.config(
                "RETURN_FULL", tomorrow, authorize_full=local_authority, consumers=names
            )), (0, ""))

    def test_installed_sender_can_load_h1_without_checkout_imports(self):
        sys.path.insert(0, str(ROOT / "scripts"))
        import configure_team

        installed = self.lab.home / "profiles/claw/scripts"
        for name in configure_team.DIRECTOR_SCRIPTS:
            write(installed / name, (ROOT / "scripts" / name).read_text(encoding="utf-8"))
        clean_env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
        result = subprocess.run(
            [sys.executable, str(installed / "backup_hermes.py"), "--help"],
            cwd=self.lab.root, env=clean_env, capture_output=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(b"--h1-mode", result.stdout)


class DistributedAcceptanceTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def _write_evidence(self, coverage_dir, consumer, date, record):
        target = coverage_dir / consumer / f"{date}.json"
        write(target, json.dumps(record))
        return target

    def test_distributed_configs_align_codec_limits_above_256_mib(self):
        from receiver import forced_entry
        import backup_incremental

        one_gib = 1 << 30
        gig_half = 1536 << 20
        fake_zstd = Path(sys.executable).resolve()
        consume = self.root / "consume"
        private = self.root / "private"
        consume.mkdir()
        private.mkdir(mode=0o700)

        for max_tar in (one_gib, gig_half):
            receiver_cfg = self.root / f"receiver-{max_tar}.json"
            write(receiver_cfg, json.dumps({
                "origin": "lab-origin",
                "family": "hermes",
                "consume": str(consume),
                "private": str(private),
                "zone": "UTC",
                "zstd": str(fake_zstd),
                "max_tar": max_tar,
                "max_patch": 128 << 20,
                "min_free": 0,
                "seconds": 60,
            }))
            loaded_receiver = forced_entry.load_config(receiver_cfg)
            self.assertIsNotNone(loaded_receiver.codec)
            self.assertEqual(loaded_receiver.codec.input_limit, max_tar)
            self.assertGreater(loaded_receiver.codec.memory_mib << 20, loaded_receiver.codec.input_limit)

            sender_cfg = self.root / f"sender-{max_tar}.json"
            write(sender_cfg, json.dumps({
                "origin": "lab-origin",
                "family": "hermes",
                "identity": "lab-session",
                "zone": "UTC",
                "zstd": str(fake_zstd),
                "max_tar": max_tar,
                "max_patch": 128 << 20,
            }))
            loaded_sender = backup_incremental.load(sender_cfg, "DELTA")
            self.assertIsNotNone(loaded_sender.codec)
            self.assertEqual(loaded_sender.codec.input_limit, max_tar)
            self.assertGreater(loaded_sender.codec.memory_mib << 20, loaded_sender.codec.input_limit)

        # Explicit inconsistent memory/input bounds must fail closed at load time.
        bad_cfg = self.root / "bad-codec.json"
        write(bad_cfg, json.dumps({
            "origin": "lab-origin",
            "family": "hermes",
            "identity": "lab-session",
            "zone": "UTC",
            "zstd": str(fake_zstd),
            "max_tar": one_gib,
            "codec_memory_mib": 512,
        }))
        with self.assertRaises(ValueError):
            backup_incremental.load(bad_cfg, "DELTA")

        # Consumers without coverage_dir on forced_entry must fail closed.
        half_cfg = self.root / "half-auth.json"
        write(half_cfg, json.dumps({
            "origin": "lab-origin",
            "family": "hermes",
            "consume": str(consume),
            "private": str(private),
            "zone": "UTC",
            "zstd": None,
            "consumers": ["lab-one", "lab-two"],
        }))
        with self.assertRaises(ValueError):
            forced_entry.load_config(half_cfg)

    def test_distributed_sender_recovers_after_confirmed_absent_without_lab_flag(self):
        import backup_incremental

        lab = Lab(self.root / "recover")
        sender_cfg = self.root / "sender.json"
        write(sender_cfg, json.dumps({
            "origin": "lab-origin",
            "family": "hermes",
            "identity": "lab-session",
            "zone": "UTC",
        }))

        def distributed_config(mode, now):
            loaded = backup_incremental.load(sender_cfg, mode)
            h1 = replace(loaded, now=lambda: now, transport=lab.transport, query_wait=0.03)
            return settings(
                lab.home, lab.user, lab.root, lab.root / "unused",
                h1=h1, server="lab@isolated.invalid", budget=60,
            )

        # 1. Mid-body cut -> ISSUED, then QUERY confirms ABSENT -> next normal run recovers
        lab.receiver(crash="during_body")
        code, _ = run_main(distributed_config("FULL", A))
        self.assertEqual(code, 1)
        pending = lab.pending()
        self.assertEqual(pending["date"], DAY_A)
        self.assertEqual(pending["status"], "ISSUED")

        lab.receiver(crash=None, now=B)
        code, line = run_main(distributed_config("FULL", B))
        self.assertEqual((code, line), (0, ""))
        self.assertIsNone(lab.pending())
        self.assertTrue(lab.final(DAY_A).is_file())
        self.assertFalse(lab.final(DAY_B).exists())

        # 2. Lost ACK after commit reconciles without resending body bytes.
        lab2 = Lab(self.root / "lost_ack")
        def dist_cfg_2(mode, now):
            loaded = backup_incremental.load(sender_cfg, mode)
            h1 = replace(loaded, now=lambda: now, transport=lab2.transport, query_wait=0.03)
            return settings(
                lab2.home, lab2.user, lab2.root, lab2.root / "unused",
                h1=h1, server="lab@isolated.invalid", budget=60,
            )

        lab2.receiver(drop_ack=True)
        self.assertEqual(run_main(dist_cfg_2("FULL", A)), (0, ""))
        self.assertEqual([(c["verb"], c["body"] > 0) for c in lab2.calls()], [("FULL", True), ("QUERY", False)])

        # 3. BLOCKED after ERR SPACE/HOLD recovers on next distributed run once fixed,
        # without losing the original frozen archive or date.
        lab3 = Lab(self.root / "blocked_recover")
        def dist_cfg_3(mode, now):
            loaded = backup_incremental.load(sender_cfg, mode)
            h1 = replace(loaded, now=lambda: now, transport=lab3.transport, query_wait=0.03)
            return settings(
                lab3.home, lab3.user, lab3.root, lab3.root / "unused",
                h1=h1, server="lab@isolated.invalid", budget=60,
            )

        lab3.receiver(min_free=1 << 60)
        code, line = run_main(dist_cfg_3("FULL", A))
        self.assertEqual(code, 1)
        self.assertIn("SPACE", line)
        blocked_pending = lab3.pending()
        self.assertEqual(blocked_pending["status"], "BLOCKED")
        self.assertEqual(blocked_pending["date"], DAY_A)

        lab3.receiver(min_free=0, now=B)
        self.assertEqual(run_main(dist_cfg_3("FULL", B)), (0, ""))
        self.assertIsNone(lab3.pending())
        self.assertTrue(lab3.final(DAY_A).is_file())
        self.assertEqual(
            hashlib.sha256(lab3.final(DAY_A).read_bytes()).hexdigest(),
            blocked_pending["sha"],
        )

    def test_distributed_forced_entry_enforces_and_accepts_coverage_authority(self):
        from receiver import forced_entry
        from receiver.ingress import prune, serve
        from backup_storage import CoverageDirectory

        today_utc = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        day_a_dt = today_utc - dt.timedelta(days=2)
        day_b_dt = today_utc - dt.timedelta(days=1)
        day_c_dt = today_utc
        day_a = day_a_dt.strftime("%Y%m%d")
        day_b = day_b_dt.strftime("%Y%m%d")
        day_c = day_c_dt.strftime("%Y%m%d")

        lab = Lab(self.root / "three")
        lab.receiver(now=day_a_dt)
        self.assertEqual(run_main(lab.config("FULL", day_a_dt)), (0, ""))

        names = ("lab-one", "lab-two")
        @contextlib.contextmanager
        def local_authority(operation, budget):
            base = operation["base"]
            yield Coverage(pins=tuple(
                SourcePin(name, base["date"], base["sha"], f"lab-pinned-{name}") for name in names
            ))

        lab.receiver(now=day_b_dt, protected=True)
        self.assertEqual(run_main(lab.config("RETURN_FULL", day_b_dt, authorize_full=local_authority, consumers=names)), (0, ""))

        src_c = Lab(self.root / "src_c")
        src_c.receiver(now=day_c_dt)
        self.assertEqual(run_main(src_c.config("FULL", day_c_dt)), (0, ""))
        tar_c_path = src_c.final(day_c)
        tar_c_bytes = tar_c_path.read_bytes()
        sha_c = hashlib.sha256(tar_c_bytes).hexdigest()
        req_c = Request("FULL", day_c, sha_c, len(tar_c_bytes))

        final_a = lab.final(day_a)
        final_b = lab.final(day_b)
        bytes_a = final_a.read_bytes()
        bytes_b = final_b.read_bytes()
        sha_a = hashlib.sha256(bytes_a).hexdigest()
        sha_b = hashlib.sha256(bytes_b).hexdigest()

        coverage_dir = self.root / "coverage"
        coverage_dir.mkdir(mode=0o700)
        write(coverage_dir / "authority.lock", "")

        # Config without coverage_dir stays fail-closed (ERR HOLD) on 3rd date.
        cfg_no_auth = self.root / "forced-no-auth.json"
        write(cfg_no_auth, json.dumps({
            "origin": "lab-origin", "family": "hermes",
            "consume": str(lab.consume), "private": str(lab.private),
            "zone": "UTC", "zstd": None, "max_tar": 1 << 30,
            "max_patch": 128 << 20, "min_free": 0, "seconds": 60,
        }))

        cfg_path = self.root / "forced.json"
        write(cfg_path, json.dumps({
            "origin": "lab-origin", "family": "hermes",
            "consume": str(lab.consume), "private": str(lab.private),
            "zone": "UTC", "zstd": None, "max_tar": 1 << 30,
            "max_patch": 128 << 20, "min_free": 0, "seconds": 60,
            "consumers": list(names), "coverage_dir": str(coverage_dir),
        }))

        def invoke_distributed(config_file, command, body=b""):
            if os.name != "nt":
                res = subprocess.run(
                    [sys.executable, str(ROOT / "receiver/forced_entry.py"), "--config", str(config_file)],
                    input=body, capture_output=True, timeout=30,
                    env={**os.environ, "SSH_ORIGINAL_COMMAND": command},
                )
                return res.returncode, res.stdout
            cfg = replace(forced_entry.load_config(config_file), process_only_lab=True)
            out = bytearray()
            pos = 0
            def read_fn(n):
                nonlocal pos
                chunk = body[pos:pos + n]
                pos += len(chunk)
                return chunk
            rc = serve(cfg, command, read_fn, out.extend)
            return rc, bytes(out)

        # 0. Without authority configured -> ERR HOLD, A & B intact
        self.assertEqual(invoke_distributed(cfg_no_auth, req_c.command(), tar_c_bytes), (1, b"ERR HOLD\n"))
        self.assertFalse(lab.final(day_c).exists())

        # 1. With authority configured but empty -> ERR HOLD, A & B intact
        self.assertEqual(invoke_distributed(cfg_path, req_c.command(), tar_c_bytes), (1, b"ERR HOLD\n"))
        self.assertEqual(final_a.read_bytes(), bytes_a)
        self.assertEqual(final_b.read_bytes(), bytes_b)

        # 2. Only lab-one covered (lab-two lagging on A) -> ERR HOLD
        at_iso = today_utc.isoformat()
        for day_s, sha_s, sz_s in ((day_a, sha_a, len(bytes_a)), (day_b, sha_b, len(bytes_b))):
            self._write_evidence(coverage_dir, "lab-one", day_s, {
                "kind": "receipt", "origin": "lab-origin", "family": "hermes",
                "consumer": "lab-one", "date": day_s, "sha": sha_s, "size": sz_s,
                "snapshot_id": f"snap-one-{day_s}", "at": at_iso,
                "read_sha": sha_s, "restore_ok": True,
            })
        self._write_evidence(coverage_dir, "lab-two", day_b, {
            "kind": "receipt", "origin": "lab-origin", "family": "hermes",
            "consumer": "lab-two", "date": day_b, "sha": sha_b, "size": len(bytes_b),
            "snapshot_id": f"snap-two-{day_b}", "at": at_iso,
            "read_sha": sha_b, "restore_ok": True,
        })
        self.assertEqual(invoke_distributed(cfg_path, req_c.command(), tar_c_bytes), (1, b"ERR HOLD\n"))

        # 3. Swap: lab-two covered on A & B, lab-one lagging on A -> ERR HOLD
        (coverage_dir / "lab-one" / f"{day_a}.json").unlink()
        self._write_evidence(coverage_dir, "lab-two", day_a, {
            "kind": "receipt", "origin": "lab-origin", "family": "hermes",
            "consumer": "lab-two", "date": day_a, "sha": sha_a, "size": len(bytes_a),
            "snapshot_id": f"snap-two-{day_a}", "at": at_iso,
            "read_sha": sha_a, "restore_ok": True,
        })
        self.assertEqual(invoke_distributed(cfg_path, req_c.command(), tar_c_bytes), (1, b"ERR HOLD\n"))

        # 4. Pin pointing to nonexistent or tampered source -> ERR HOLD
        fake_src = self.root / "fake_a.tar"
        write(fake_src, "tampered")
        self._write_evidence(coverage_dir, "lab-one", day_a, {
            "kind": "pin", "origin": "lab-origin", "family": "hermes",
            "consumer": "lab-one", "date": day_a, "sha": sha_a, "size": len(bytes_a),
            "effective_source": str(fake_src), "at": at_iso,
        })
        self.assertEqual(invoke_distributed(cfg_path, req_c.command(), tar_c_bytes), (1, b"ERR HOLD\n"))
        self.assertEqual(final_a.read_bytes(), bytes_a)
        self.assertEqual(final_b.read_bytes(), bytes_b)
        self.assertFalse(lab.final(day_c).exists())

        # 5. Verified pin for lagging lab-one pointing to real A tar -> C admitted & published!
        self._write_evidence(coverage_dir, "lab-one", day_a, {
            "kind": "pin", "origin": "lab-origin", "family": "hermes",
            "consumer": "lab-one", "date": day_a, "sha": sha_a, "size": len(bytes_a),
            "effective_source": str(final_a), "at": at_iso,
        })
        self.assertEqual(
            invoke_distributed(cfg_path, req_c.command(), tar_c_bytes),
            (0, f"READY\nACK {day_c} {sha_c}\n".encode("ascii")),
        )
        self.assertEqual(lab.final(day_c).read_bytes(), tar_c_bytes)
        self.assertEqual(final_a.read_bytes(), bytes_a)
        self.assertEqual(final_b.read_bytes(), bytes_b)

        # 6. Same date + same SHA returns ACK without READY; same date + different SHA rejects CONFLICT
        self.assertEqual(
            invoke_distributed(cfg_path, req_c.command(), b""),
            (0, f"ACK {day_c} {sha_c}\n".encode("ascii")),
        )
        conflict_req = Request("FULL", day_c, SHA, len(tar_c_bytes))
        self.assertEqual(
            invoke_distributed(cfg_path, conflict_req.command(), b""),
            (1, b"ERR CONFLICT\n"),
        )
        self.assertEqual(lab.final(day_c).read_bytes(), tar_c_bytes)

        # 7. Prune STILL refuses while lab-one only has a pin for A (pins never authorize retirement).
        prune_cfg = replace(forced_entry.load_config(cfg_path), process_only_lab=True)
        authority = CoverageDirectory(
            coverage_dir, "lab-origin", "hermes", names,
            max_tar=1 << 30, now=lambda: today_utc,
        )
        with self.assertRaisesRegex(Fault, "HOLD"):
            prune(prune_cfg, authority.retire)
        self.assertTrue(final_a.is_file())

        # 8. Once lab-one also has a verified receipt for A, prune retires A and keeps B & C.
        self._write_evidence(coverage_dir, "lab-one", day_a, {
            "kind": "receipt", "origin": "lab-origin", "family": "hermes",
            "consumer": "lab-one", "date": day_a, "sha": sha_a, "size": len(bytes_a),
            "snapshot_id": f"snap-one-{day_a}", "at": at_iso,
            "read_sha": sha_a, "restore_ok": True,
        })
        prune(prune_cfg, authority.retire)
        self.assertFalse(final_a.exists())
        self.assertEqual(final_b.read_bytes(), bytes_b)
        self.assertEqual(lab.final(day_c).read_bytes(), tar_c_bytes)

    def test_expired_unpublished_pending_clears_after_err_date_so_calendar_advances(self):
        import backup_incremental

        lab = Lab(self.root / "expired_date")
        sender_cfg = self.root / "sender-exp.json"
        write(sender_cfg, json.dumps({
            "origin": "lab-origin", "family": "hermes",
            "identity": "lab-session", "zone": "UTC",
        }))

        def dist(mode, now):
            loaded = backup_incremental.load(sender_cfg, mode)
            h1 = replace(loaded, now=lambda: now, transport=lab.transport, query_wait=0.03)
            return settings(
                lab.home, lab.user, lab.root, lab.root / "unused",
                h1=h1, server="lab@isolated.invalid", budget=60,
            )

        # Day A fails BEFORE receiver reserves INTENT (ERR SPACE)
        lab.receiver(min_free=1 << 60, now=A)
        code, line = run_main(dist("FULL", A))
        self.assertEqual(code, 1)
        self.assertIn("SPACE", line)
        self.assertEqual(lab.pending()["date"], DAY_A)

        # Two days later (Day C, age=2): receiver rejects Day A with ERR DATE,
        # client confirms ABSENT, clears expired unpublished pending, and reports DATE.
        day_c_dt = A + dt.timedelta(days=2)
        day_c = day_c_dt.strftime("%Y%m%d")
        lab.receiver(min_free=0, now=day_c_dt)
        code, line = run_main(dist("FULL", day_c_dt))
        self.assertEqual(code, 1)
        self.assertIn("DATE", line)
        self.assertIsNone(lab.pending())

        # Next run on Day C captures and publishes cleanly!
        self.assertEqual(run_main(dist("FULL", day_c_dt)), (0, ""))
        self.assertTrue(lab.final(day_c).is_file())
        self.assertFalse(lab.final(DAY_A).exists())

    def test_oversized_capture_failure_does_not_wedge_subsequent_runs(self):
        import backup_incremental

        lab = Lab(self.root / "oversized")
        big = lab.home / "oversized.bin"
        big.write_bytes(b"x" * 200_000)

        sender_cfg = self.root / "sender-small.json"
        write(sender_cfg, json.dumps({
            "origin": "lab-origin", "family": "hermes",
            "identity": "lab-session", "zone": "UTC",
            "max_tar": 150_000, "max_patch": 64_000,
        }))

        def dist(mode, now):
            loaded = backup_incremental.load(sender_cfg, mode)
            h1 = replace(loaded, now=lambda: now, transport=lab.transport, query_wait=0.03)
            return settings(
                lab.home, lab.user, lab.root, lab.root / "unused",
                h1=h1, server="lab@isolated.invalid", budget=60,
            )

        code, line = run_main(dist("FULL", A))
        self.assertEqual(code, 1)
        self.assertIn("LIMIT", line)
        self.assertIsNone(lab.pending())

        # Shrink source below max_tar; next run must recapture and succeed!
        big.unlink()
        self.assertEqual(run_main(dist("FULL", A)), (0, ""))
        self.assertTrue(lab.final(DAY_A).is_file())

    def test_oversized_delta_patch_does_not_wedge_subsequent_runs(self):
        import backup_incremental

        lab = Lab(self.root / "oversized_patch")
        self.assertEqual(run_main(lab.config("FULL", A)), (0, ""))

        fake_codec = mock.Mock()
        fake_codec.apply.side_effect = Fault("LIMIT")
        cfg = lab.config("DELTA", B, max_patch=1024)
        cfg = replace(cfg, h1=replace(cfg.h1, codec=fake_codec))

        code, line = run_main(cfg)
        self.assertEqual(code, 1)
        self.assertIn("LIMIT", line)
        # Never-issued FROZEN pending must be cleared so future runs / RETURN_FULL are not wedged.
        self.assertIsNone(lab.pending())
        self.assertTrue(lab.final(DAY_A).is_file())

    def test_ssh_command_formats_known_hosts_without_backslash_quotes(self):
        import backup_incremental

        lab = Lab(self.root / "ssh_fmt")
        write(lab.home / "backup-key/known_hosts", "[127.0.0.1]:22 ssh-ed25519 AAAA\n")
        cfg = lab.config("QUERY", A)
        argv = backup_incremental._ssh(cfg, f"H1 QUERY {DAY_A} {SHA}")
        kh_opts = [arg for arg in argv if arg.startswith("UserKnownHostsFile=")]
        self.assertEqual(len(kh_opts), 1)
        if os.name == "nt":
            self.assertNotIn("\\", kh_opts[0])

    def test_loose_file_under_profiles_and_orphaned_sqlite_sidecars_pass_validation(self):
        lab = Lab(self.root / "real_shapes")
        write(lab.home / "profiles/old-backup-20260930.tar.gz", "historical")
        write(lab.user / ".local/share/opencode/opencode.db-shm", "shm-bytes")
        write(lab.home / "orphan.db-wal", "wal-bytes")
        write(lab.home / "orphan.db-shm", "shm-bytes")
        write(lab.home / "orphan.db-journal", "journal-bytes")
        self.assertEqual(run_main(lab.config("FULL", A)), (0, ""))
        self.assertTrue(lab.final(DAY_A).is_file())

    def test_adopt_existing_and_adopt_local_base_enable_h1_over_populated_store(self):
        import backup_incremental
        from backup_support import make_receiver
        from receiver.ingress import Config, adopt_existing

        now_utc = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        day_now = now_utc.strftime("%Y%m%d")
        day_next = now_utc + dt.timedelta(days=1)

        # Produce a clean legacy tar for today's UTC date without H1 state
        legacy_root = self.root / "legacy_src"
        legacy_home, legacy_user = make_install(legacy_root)
        rec = make_receiver(legacy_root)
        legacy_cfg = settings(legacy_home, legacy_user, legacy_root, rec, today=now_utc.date())
        self.assertEqual(run_main(legacy_cfg), (0, ""))
        legacy_tar = legacy_cfg.out_dir / f"hermes-backup-{day_now}.tar"
        legacy_bytes = legacy_tar.read_bytes()
        legacy_sha = hashlib.sha256(legacy_bytes).hexdigest()

        # Pre-populate H1 consume store with that legacy tar and adopt it
        lab = Lab(self.root / "adopt")
        lab.receiver(now=now_utc)
        (lab.consume / legacy_tar.name).write_bytes(legacy_bytes)
        (lab.root / "respaldo").mkdir(parents=True, exist_ok=True)
        (lab.root / "respaldo" / legacy_tar.name).write_bytes(legacy_bytes)
        rcfg = Config(
            "lab-origin", "hermes", lab.consume, lab.private,
            dt.timezone.utc, lambda: now_utc, process_only_lab=True,
        )
        adopted = adopt_existing(rcfg)
        self.assertEqual(len(adopted), 1)
        self.assertEqual((adopted[0].date, adopted[0].sha), (day_now, legacy_sha))
        # Idempotent second call
        self.assertEqual(adopt_existing(rcfg), ())

        # Adopt local base (requires QUERY -> ACK against receiver)
        sender_cfg = lab.config("DELTA", day_next)
        local_adopted = backup_incremental.adopt_local_base(sender_cfg, day_now)
        self.assertEqual((local_adopted.date, local_adopted.sha), (day_now, legacy_sha))
        self.assertEqual(backup_incremental.adopt_local_base(sender_cfg, day_now), local_adopted)

    def test_parse_settings_loads_opt_in_cron_h1_config_with_ssh_override(self):
        home, user = make_install(self.root / "cron_optin")
        h1_dir = home.parent / f".{home.name}-h1"
        h1_dir.mkdir(mode=0o700)
        write(h1_dir / "config.json", json.dumps({
            "mode": "DELTA",
            "ssh": "/opt/git/ssh",
            "origin": "lab-origin",
            "family": "hermes",
            "identity": "lab-session",
            "zone": "UTC",
        }))
        parsed = backup_hermes.parse_settings(["--home", str(home), "--user-home", str(user)])
        self.assertIsNotNone(parsed.h1)
        self.assertEqual(parsed.h1.mode, "DELTA")
        self.assertEqual(parsed.ssh, ("/opt/git/ssh",))

    def test_receiver_date_window_uses_configured_timezone(self):
        # 2026-12-16 17:00 PST == 2026-12-17 01:00 UTC: 20261215 tiene 1 dia en PST y 2 en UTC.
        pst = dt.timezone(dt.timedelta(hours=-8))
        now_utc = dt.datetime(2026, 12, 17, 1, 0, tzinfo=dt.timezone.utc)
        src_root = self.root / "tz_src"
        home, user = make_install(src_root)
        from backup_support import make_receiver
        from receiver.ingress import Config, serve
        rec = make_receiver(src_root)
        cfg = settings(home, user, src_root, rec, today=dt.date(2026, 12, 15))
        sealed = functools.partial(
            backup_hermes.capture,
            created=dt.datetime(2026, 12, 15, 20, 0, tzinfo=dt.timezone.utc),
        )
        with mock.patch.object(backup_hermes, "capture", sealed):
            self.assertEqual(run_main(cfg), (0, ""))
        tar_path = cfg.out_dir / "hermes-backup-20261215.tar"
        body = tar_path.read_bytes()
        sha = hashlib.sha256(body).hexdigest()

        consume = (self.root / "tz_consume").resolve()
        private = (self.root / "tz_private").resolve()
        consume.mkdir()
        private.mkdir(mode=0o700)
        rcfg = Config(
            "lab-origin", "hermes", consume, private, pst, lambda: now_utc,
            process_only_lab=True,
        )
        out = bytearray()
        pos = [0]
        def read(n):
            chunk = body[pos[0]:pos[0] + n]
            pos[0] += len(chunk)
            return chunk
        rc = serve(rcfg, f"H1 FULL 20261215 {sha} {len(body)}", read, out.extend)
        self.assertEqual(rc, 0, out.decode("ascii", "replace"))
        self.assertIn(f"ACK 20261215 {sha}".encode("ascii"), bytes(out))
