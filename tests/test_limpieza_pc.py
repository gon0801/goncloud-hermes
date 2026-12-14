import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import limpieza_pc

AHORA = time.time()
VIEJO = AHORA - 60 * limpieza_pc.DIA


class LimpiezaPc(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.local = Path(self._tmp.name)
        self.h = self.local / "hermes"

    def tearDown(self):
        self._tmp.cleanup()

    def hacer(self, rel, viejo=True, archivo=False):
        p = self.local / rel
        if archivo:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("x")
        else:
            (p / "adentro").mkdir(parents=True, exist_ok=True)
            (p / "adentro" / "f.txt").write_text("x")
        if viejo:
            os.utime(p, (VIEJO, VIEJO))
        return p

    def armar(self):
        p = {
            "temp_viejo": self.hacer("Temp/viejo"),
            "temp_nuevo": self.hacer("Temp/nuevo", viejo=False),
            "npx_viejo": self.hacer("npm-cache/_npx/abc"),
            "inst_vieja": self.hacer("hermes/installs/aaaa"),
            "inst_activa": self.hacer("hermes/installs/bbbb"),
            "inst_nueva": self.hacer("hermes/installs/cccc"),
            "chromium_viejo": self.hacer("hermes/tools/chromium-1208"),
            "chromium_vivo": self.hacer("hermes/tools/chromium-1248"),
            "chromium_nuevo": self.hacer("hermes/tools/chromium-1254"),
            "trash": self.hacer("hermes/tools/.trash-previous-python-3.14.7"),
            "git_viejo": self.hacer("hermes/tools/git-2.53.0+3-win32-x64"),
        }
        os.utime(p["inst_activa"], (VIEJO + 10, VIEJO + 10))
        os.utime(p["inst_nueva"], (VIEJO + 20, VIEJO + 20))
        (self.h / "state.db").write_bytes(b"\x00install bbbb\x00")
        return p

    def test_borra_lo_viejo_y_respeta_lo_activo(self):
        p = self.armar()
        vivos = str(p["chromium_vivo"] / "chrome.exe")
        self.assertEqual(limpieza_pc.main(self.local, vivos, AHORA), 0)
        for nombre in (
            "temp_viejo",
            "npx_viejo",
            "inst_vieja",
            "chromium_viejo",
            "trash",
        ):
            self.assertFalse(p[nombre].exists(), nombre)
        for nombre in (
            "temp_nuevo",
            "inst_activa",
            "inst_nueva",
            "chromium_vivo",
            "chromium_nuevo",
            "git_viejo",
        ):
            self.assertTrue(p[nombre].exists(), nombre)

    def test_sin_procesos_no_toca_hermes(self):
        p = self.armar()
        self.assertEqual(limpieza_pc.main(self.local, "", AHORA), 1)
        self.assertFalse(p["temp_viejo"].exists())
        self.assertTrue(p["inst_vieja"].exists())
        self.assertTrue(p["chromium_viejo"].exists())

    def test_borrar_un_enlace_no_toca_su_destino(self):
        destino = Path(self._tmp.name + "-afuera")
        destino.mkdir()
        (destino / "importante.txt").write_text("no borrar")
        self.addCleanup(lambda: destino.exists() and shutil.rmtree(destino))
        enlace = self.local / "enlace"
        enlace.symlink_to(destino, target_is_directory=True)
        limpieza_pc.borrar(enlace)
        self.assertFalse(os.path.lexists(enlace))
        self.assertEqual((destino / "importante.txt").read_text(), "no borrar")

    def test_un_archivo_enorme_en_hermes_no_deja_tocar_nada(self):
        p = self.armar()
        with mock.patch.object(limpieza_pc, "TOPE_NOMBRADOS", 3):
            self.assertEqual(limpieza_pc.main(self.local, "otro.exe", AHORA), 1)
        self.assertTrue(p["inst_vieja"].exists())

    def test_state_db_ilegible_no_toca_hermes(self):
        p = self.armar()
        with mock.patch.object(
            Path, "read_bytes", side_effect=PermissionError(13, "bloqueado")
        ):
            self.assertEqual(limpieza_pc.main(self.local, "otro.exe", AHORA), 1)
        self.assertTrue(p["inst_vieja"].exists())
        self.assertTrue(p["chromium_viejo"].exists())

    def test_reintenta_lo_de_solo_lectura(self):
        llamadas = []
        funcion = llamadas.append
        with mock.patch.object(limpieza_pc.os, "chmod") as chmod:
            limpieza_pc._solo_lectura(funcion, "x/f.txt", PermissionError())
        chmod.assert_called_once_with("x/f.txt", limpieza_pc.stat.S_IWRITE)
        self.assertEqual(llamadas, ["x/f.txt"])

    def test_procesos_sin_powershell_es_lista_vacia(self):
        with mock.patch.object(
            limpieza_pc, "_powershell_procesos", side_effect=FileNotFoundError()
        ):
            self.assertEqual(limpieza_pc.procesos_vivos(), "")


if __name__ == "__main__":
    unittest.main()
