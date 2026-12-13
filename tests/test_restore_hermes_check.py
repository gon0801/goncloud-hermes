import contextlib
import gzip
import hashlib
import io
import json
import os
import sqlite3
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

from backup_support import (
    ARCHIVE,
    ROOT,
    make_install,
    make_receiver,
    run_main,
    settings,
    write,
)
from goncloud_test_support import cleanup_temp_directory

sys.path.insert(0, str(ROOT / "scripts"))

import restore_hermes_check  # noqa: E402


def rewrite(archive, changes):
    """Replace or drop members; with fix_manifest the manifest follows."""
    with tarfile.open(archive) as tar:
        contents = {member.name: tar.extractfile(member).read() for member in tar}
    manifest = json.loads(contents.pop("manifest.json"))
    entries = {entry["path"]: entry for entry in manifest["files"]}
    for name, (data, fix_manifest) in changes.items():
        if data is None:
            contents.pop(name)
            if fix_manifest:
                manifest["files"].remove(entries[name])
            continue
        contents[name] = data
        if fix_manifest:
            entries[name].update(
                size=len(data), sha256=hashlib.sha256(data).hexdigest()
            )
    contents["manifest.json"] = json.dumps(manifest).encode()
    with tarfile.open(archive, "w") as tar:
        for name, data in contents.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))


class RestoreDrillTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(cleanup_temp_directory, self.directory)
        self.base = Path(self.directory.name)
        self.home, self.user = make_install(self.base)
        self.archive = self.base / "respaldo" / ARCHIVE
        self.workdir = self.base / "drill"
        self.workdir.mkdir()

    def backup(self):
        receiver = make_receiver(self.base)
        code, line = run_main(settings(self.home, self.user, self.base, receiver))
        self.assertEqual(code, 0, line)

    def drill(self, archive=None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = restore_hermes_check.main(
                [str(archive or self.archive), "--workdir", str(self.workdir)]
            )
        return code, out.getvalue()

    def test_a_fresh_backup_restores_and_is_counted(self):
        self.backup()

        code, line = self.drill()

        self.assertEqual(
            line,
            f"OK restauracion de prueba {ARCHIVE}: 2 perfiles, 3 crons, 2 bases, 18 archivos\n",
        )
        self.assertEqual(code, 0)
        self.assertEqual(list(self.workdir.iterdir()), [])

    def test_the_drill_still_reads_an_archive_of_the_old_gzip_format(self):
        """gonserver and restic keep .tar.gz copies, and the drill reads them."""
        self.backup()
        viejo = self.archive.with_name("hermes-backup-20261014.tar.gz")
        with gzip.open(viejo, "wb") as salida:
            salida.write(self.archive.read_bytes())

        code, line = self.drill(viejo)

        self.assertEqual(
            line,
            f"OK restauracion de prueba {viejo.name}: "
            "2 perfiles, 3 crons, 2 bases, 18 archivos\n",
        )
        self.assertEqual(code, 0)

    def test_a_file_that_differs_from_the_manifest_is_named(self):
        self.backup()
        rewrite(
            self.archive, {"home/profiles/claw/memories/MEMORY.md": (b"MEMORIA", False)}
        )

        code, line = self.drill()

        self.assertEqual(code, 1)
        self.assertEqual(
            line,
            f"ERROR restauracion de prueba {ARCHIVE}: 1 problemas: "
            "home/profiles/claw/memories/MEMORY.md: no coincide con el manifiesto\n",
        )

    def test_a_missing_file_is_named(self):
        self.backup()
        rewrite(self.archive, {"home/auth.json": (None, False)})

        code, line = self.drill()

        self.assertEqual(code, 1)
        self.assertEqual(
            line,
            f"ERROR restauracion de prueba {ARCHIVE}: 1 problemas: home/auth.json: falta\n",
        )

    def test_a_backup_without_a_required_file_fails_the_drill(self):
        self.backup()
        rewrite(
            self.archive,
            {
                "home/kanban.db": (None, True),
                "home/profiles/claw/config.yaml": (None, True),
            },
        )

        code, line = self.drill()

        self.assertEqual(
            (code, line),
            (
                1,
                f"ERROR restauracion de prueba {ARCHIVE}: 2 problemas: "
                "home/kanban.db: falta y es obligatorio; "
                "home/profiles/claw/config.yaml: falta y es obligatorio\n",
            ),
        )

    def test_the_bin_of_removed_profiles_is_not_a_profile(self):
        # Seen on the PC: profiles\.deleted holds removed profiles, no config.yaml.
        write(self.home / "profiles/.deleted/viejo/SOUL.md", "perfil borrado\n")
        self.backup()

        code, line = self.drill()

        self.assertEqual(code, 0, line)

    def test_a_corrupt_database_is_named(self):
        self.backup()
        broken = self.base / "broken.db"
        with contextlib.closing(sqlite3.connect(broken)) as db:
            db.execute("create table t (v text)")
            db.execute("create index i on t (v)")
            db.executemany(
                "insert into t values (?)", [(f"fila-{n:04d}",) for n in range(200)]
            )
            db.commit()
        data = bytearray(broken.read_bytes())
        at = data.rfind(b"fila-0100", 2 * 4096, 3 * 4096)
        data[at : at + 9] = b"fila-9999"
        rewrite(self.archive, {"home/kanban.db": (bytes(data), True)})

        code, line = self.drill()

        self.assertEqual(code, 1)
        self.assertEqual(
            line,
            f"ERROR restauracion de prueba {ARCHIVE}: 1 problemas: "
            "home/kanban.db: integrity_check row 101 missing from index i\n",
        )

    def test_unreadable_config_and_env_are_named_without_their_values(self):
        write(self.home / "profiles/scout/config.yaml", "model: [sin cerrar\n")
        write(self.home / "profiles/claw/.env", "A=1\nTOKEN secreto-sin-igual\n")
        self.backup()

        code, line = self.drill()

        self.assertEqual(code, 1)
        self.assertIn(
            f"ERROR restauracion de prueba {ARCHIVE}: 2 problemas: "
            "home/profiles/claw/.env: linea 2 no es CLAVE=valor; "
            "home/profiles/scout/config.yaml: no se puede leer: ",
            line,
        )
        self.assertNotIn("secreto", line)

    def test_a_powershell_env_with_bom_is_fine_and_utf16_is_named(self):
        (self.home / "profiles/claw/.env").write_bytes(b"\xef\xbb\xbfA=1\n")
        (self.home / "profiles/scout/.env").write_bytes("A=1\n".encode("utf-16"))
        self.backup()

        code, line = self.drill()

        self.assertEqual(
            (code, line),
            (
                1,
                f"ERROR restauracion de prueba {ARCHIVE}: 1 problemas: "
                "home/profiles/scout/.env: no es UTF-8\n",
            ),
        )

    @unittest.skipIf(os.name == "nt", "chmod 0 does not deny reads on Windows")
    def test_a_file_the_backup_could_not_read_fails_the_drill(self):
        memory = self.home / "profiles/claw/memories/MEMORY.md"
        memory.chmod(0)
        self.addCleanup(memory.chmod, 0o600)
        receiver = make_receiver(self.base)
        code, _ = run_main(settings(self.home, self.user, self.base, receiver))
        self.assertEqual(code, 1)

        code, line = self.drill()

        self.assertEqual(
            (code, line),
            (
                1,
                f"ERROR restauracion de prueba {ARCHIVE}: 1 problemas: "
                "home/profiles/claw/memories/MEMORY.md: no se pudo leer al "
                "respaldar\n",
            ),
        )

    def test_an_entry_that_escapes_the_temp_dir_stops_the_drill(self):
        self.archive.parent.mkdir(parents=True)
        with tarfile.open(self.archive, "w") as tar:
            info = tarfile.TarInfo("../fuera.txt")
            info.size = 1
            tar.addfile(info, io.BytesIO(b"x"))

        code, line = self.drill()

        self.assertEqual(code, 1)
        self.assertEqual(
            line,
            f"ERROR restauracion de prueba {ARCHIVE}: entrada insegura en el archivo: ../fuera.txt\n",
        )
        self.assertFalse((self.base / "fuera.txt").exists())
        self.assertEqual(list(self.workdir.iterdir()), [])

    def test_a_backslash_entry_that_would_climb_out_on_windows_stops_the_drill(self):
        self.archive.parent.mkdir(parents=True)
        with tarfile.open(self.archive, "w") as tar:
            info = tarfile.TarInfo("..\\fuera.txt")
            info.size = 1
            tar.addfile(info, io.BytesIO(b"x"))

        code, line = self.drill()

        self.assertEqual(
            (code, line),
            (
                1,
                f"ERROR restauracion de prueba {ARCHIVE}: entrada insegura en el "
                "archivo: ..\\fuera.txt\n",
            ),
        )

    @unittest.skipIf(os.name == "nt", "symlinks need developer mode on Windows")
    def test_an_entry_that_resolves_outside_the_target_is_refused(self):
        target = self.base / "destino"
        target.mkdir()
        (target / "atajo").symlink_to(self.base, target_is_directory=True)
        self.archive.parent.mkdir(parents=True)
        with tarfile.open(self.archive, "w") as tar:
            info = tarfile.TarInfo("atajo/fuera.txt")
            info.size = 1
            tar.addfile(info, io.BytesIO(b"x"))

        with self.assertRaisesRegex(
            restore_hermes_check.DrillError, "entrada insegura en el archivo: atajo/"
        ):
            restore_hermes_check.extract(self.archive, target)
        self.assertFalse((self.base / "fuera.txt").exists())


if __name__ == "__main__":
    unittest.main()
