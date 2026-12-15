import contextlib
import os
import sqlite3
import stat
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from backup_support import (
    ARCHIVE, backup_hermes, calls, make_install, make_receiver, manifest, members,
    run_main, settings, write,
)


class CaptureTest(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home, user = make_install(base)
        self.receiver = make_receiver(base)
        self.config = settings(self.home, user, base, self.receiver)
        self.archive = self.config.out_dir / ARCHIVE
        self.plugins = self.home / "runtime/provider-plugins"
        self.owned = self.plugins / "owned-synthetic"
        write(self.owned / "owner.lock")
        self.attempts = 0
        scan = os.scandir
        self.denied = self.owned

        def scandir(path):
            if path == backup_hermes.native(self.denied):
                self.attempts += 1
                raise PermissionError(13, "synthetic denied", None, 5)
            return scan(path)

        self.scan = scandir

    def test_global_owned_directory_is_never_opened(self):
        neighbors = [
            "runtime/provider-plugins/owned-file",
            "runtime/provider-plugins/unswept/data",
            "runtime/provider-plugins/canonical/data",
            "runtime/provider-plugins/neighbor/data",
            "skills/owned-synthetic/data",
            "profiles/claw/runtime/provider-plugins/owned-synthetic/data",
        ]
        for path in neighbors:
            write(self.home / path, "synthetic")
        with mock.patch.object(os, "scandir", side_effect=self.scan):
            result = run_main(self.config)

        self.assertEqual(self.attempts, 0, result)
        self.assertEqual(result, (0, ""))
        self.assertTrue(set("home/" + path for path in neighbors) <= members(self.archive).keys())
        skipped = manifest(self.archive)["skipped"]
        omission, = [entry for entry in skipped if entry["path"].endswith("/owned-synthetic")]
        self.assertTrue(omission["reason"])
        self.assertNotIn("home/runtime/provider-plugins/owned-synthetic/owner.lock", members(self.archive))
        self.assertEqual((self.owned / "owner.lock").read_bytes(), b"")

    def assert_stops_before_publication(self, result, path):
        self.assertEqual(result[0], 1, result)
        self.assertIn(path, result[1])
        self.assertEqual(len(calls(self.receiver)), 0)
        self.assertFalse(self.archive.exists())
        self.assertEqual(len(list(self.archive.parent.glob("*.tar"))), 2)

    def seed_archives(self):
        for day in ("20261012", "20261013"):
            write(self.archive.parent / f"hermes-backup-{day}.tar", day)

    def test_required_parent_listing_failure_blocks_all_publication(self):
        self.seed_archives()
        self.denied = self.plugins
        with mock.patch.object(os, "scandir", side_effect=self.scan):
            result = run_main(self.config)
        self.assertEqual(self.attempts, 1)
        self.assert_stops_before_publication(result, "home/runtime/provider-plugins")

    def test_required_file_denied_only_after_classification_blocks_publication(self):
        self.seed_archives()
        opened = 0
        original = Path.open

        def open_path(path, *args, **kwargs):
            nonlocal opened
            if path == backup_hermes.native(self.home / "auth.json"):
                opened += 1
                if opened == 2:
                    raise PermissionError(13, "synthetic denied", None, 5)
            return original(path, *args, **kwargs)

        with mock.patch.object(Path, "open", open_path):
            result = run_main(self.config)
        self.assertEqual(opened, 2)
        self.assert_stops_before_publication(result, "home/auth.json")

    def test_owned_metadata_failure_is_required_and_never_opens_child(self):
        self.seed_archives()
        real = os.scandir

        def metadata(*, follow_symlinks):
            self.assertFalse(follow_symlinks)
            raise PermissionError(13, "synthetic metadata denied", None, 5)

        @contextlib.contextmanager
        def scan(path):
            if path == backup_hermes.native(self.owned):
                self.attempts += 1
                raise AssertionError("owned child was opened")
            with real(path) as entries:
                yield (
                    types.SimpleNamespace(name=entry.name, path=entry.path, stat=metadata)
                    if entry.name == self.owned.name else entry for entry in entries
                )

        with mock.patch.object(os, "scandir", side_effect=scan):
            result = run_main(self.config)
        self.assertEqual(self.attempts, 0)
        self.assert_stops_before_publication(result, "home/runtime/provider-plugins/owned-synthetic")

    def test_owned_reparse_metadata_is_classified_as_link(self):
        real = os.scandir

        def metadata(*, follow_symlinks):
            self.assertFalse(follow_symlinks)
            return types.SimpleNamespace(
                st_mode=stat.S_IFDIR, st_size=0,
                st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT,
            )

        @contextlib.contextmanager
        def scan(path):
            if path == backup_hermes.native(self.owned):
                self.attempts += 1
                raise AssertionError("reparse child was opened")
            with real(path) as entries:
                yield (
                    types.SimpleNamespace(name=entry.name, path=entry.path, stat=metadata)
                    if entry.name == self.owned.name else entry for entry in entries
                )

        with mock.patch.object(os, "scandir", side_effect=scan):
            self.assertEqual(run_main(self.config), (0, ""))
        omission, = [record for record in manifest(self.archive)["skipped"]
                     if record["path"].endswith("/owned-synthetic")]
        self.assertEqual(omission["reason"], "enlace; no se sigue")
        self.assertEqual(self.attempts, 0)

    def test_sqlite_exclusive_writer_cannot_outlive_run_budget(self):
        from dataclasses import replace

        db = self.enterContext(contextlib.closing(sqlite3.connect(self.home / "kanban.db")))
        db.execute("BEGIN EXCLUSIVE")
        started = time.monotonic()
        code, line = run_main(replace(self.config, budget=0.5))
        self.assertEqual(code, 1)
        self.assertIn("SQLite home/kanban.db", line)
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual(calls(self.receiver), [])
        self.assertFalse(self.archive.exists())

    def test_read_only_sqlite_open_does_not_create_a_missing_source(self):
        source = self.home / "absent.sqlite"
        deadline = backup_hermes.Deadline(time.monotonic() + 2, 2, time.monotonic)
        with self.assertRaisesRegex(backup_hermes.BackupError, "home/absent.sqlite"):
            backup_hermes.copy_sqlite(source, self.home / "copy.sqlite", "home/absent.sqlite", deadline)
        self.assertFalse(source.exists())
