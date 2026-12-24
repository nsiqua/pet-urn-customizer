"""Automated regression tests for Windows MAX_PATH relocation, self-healing venv, and port override."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

WORKSPACE_DIR = Path(__file__).resolve().parent.parent
if str(WORKSPACE_DIR) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_DIR))
BOOTSTRAP_PS1 = WORKSPACE_DIR / "scripts" / "bootstrap_and_run.ps1"


class TestWindowsLauncher(unittest.TestCase):
    def test_relocates_deep_whatsapp_path_and_heals_broken_venv(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            # Construct a ~210-char directory mimicking WhatsApp Desktop cache (<260 for folder, >260 for venv pip!)
            deep = (
                tmp
                / "AppData"
                / "Local"
                / "Packages"
                / "5319275A.WhatsAppDesktop_cv1g1"
                / "sessions"
                / "3734573FD1E291EC2382BC24CB8A145D"
                / "transfers"
                / "2026-49"
                / "Pet_Urn_Customizer_Licensee_Windows"
                / "Pet_Urn_Customizer"
            )
            self.assertGreater(len(str(deep)), 185)
            (deep / "scripts").mkdir(parents=True)
            (deep / "assets").mkdir(parents=True)
            shutil.copy2(BOOTSTRAP_PS1, deep / "scripts" / "bootstrap_and_run.ps1")
            (deep / "Launch Pet Urn Customizer.bat").write_text("@echo off\r\n", encoding="utf-8")
            (deep / "requirements.txt").write_text("", encoding="utf-8")
            (deep / "server.py").write_text("# stub\n", encoding="utf-8")
            (deep / "assets" / "plate_1.png").write_bytes(b"PNG")
            (deep / "stripe_config.json").write_text(
                json.dumps({"stripe_api_key": "rk_" + "test_" + "relocate1234567890"}),
                encoding="utf-8",
            )
            # Simulate leftover corrupted local .venv inside deep path
            broken_pip = deep / ".venv" / "Lib" / "site-packages" / "pip"
            broken_pip.mkdir(parents=True)
            (broken_pip / "__main__.py").write_text("# broken pip\n", encoding="utf-8")

            safe_root = tmp / "SafeLocal"
            cmd = [
                "powershell.exe",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(deep / "scripts" / "bootstrap_and_run.ps1"),
                "-BootstrapOnly",
                "-SafeInstallRoot",
                str(safe_root),
            ]
            res1 = subprocess.run(cmd, capture_output=True, text=True, timeout=120, check=False)
            self.assertEqual(res1.returncode, 0, msg=res1.stdout + "\n" + res1.stderr)

            app_dir = safe_root / "app"
            venv_py = safe_root / "venv" / "Scripts" / "python.exe"
            self.assertTrue((app_dir / "server.py").is_file())
            self.assertTrue((app_dir / "stripe_config.json").is_file())
            self.assertTrue((app_dir / "assets" / "plate_1.png").is_file())
            self.assertFalse((deep / ".venv").exists())
            self.assertTrue(venv_py.is_file())
            self.assertFalse((safe_root / "venv" / ".req_stamp").exists())

            pip_chk = subprocess.run([str(venv_py), "-m", "pip", "--version"], capture_output=True, text=True, check=False)
            self.assertEqual(pip_chk.returncode, 0, msg=pip_chk.stdout + "\n" + pip_chk.stderr)

            # Simulate broken pip inside safe_root/venv -> next run must detect and heal it
            shutil.rmtree(safe_root / "venv" / "Lib" / "site-packages" / "pip" / "_internal" / "utils")
            cmd_relocated = [
                "powershell.exe",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(app_dir / "scripts" / "bootstrap_and_run.ps1"),
                "-BootstrapOnly",
                "-SafeInstallRoot",
                str(safe_root),
            ]
            res2 = subprocess.run(cmd_relocated, capture_output=True, text=True, timeout=120, check=False)
            self.assertEqual(res2.returncode, 0, msg=res2.stdout + "\n" + res2.stderr)
            pip_chk2 = subprocess.run([str(venv_py), "-m", "pip", "--version"], capture_output=True, text=True, check=False)
            self.assertEqual(pip_chk2.returncode, 0, msg=pip_chk2.stdout + "\n" + pip_chk2.stderr)

            # Re-relocate from deep folder carrying placeholder stripe_config.json + 0-byte .req_stamp
            import licensing
            (deep / "stripe_config.json").write_text(
                json.dumps({"stripe_api_key": "PASTE_YOUR_STRIPE_RESTRICTED_KEY_HERE"}),
                encoding="utf-8",
            )
            (safe_root / "venv" / ".req_stamp").write_text("", encoding="utf-8")
            (deep / "server.py").write_text("# v2 newer stub\n", encoding="utf-8")
            res3 = subprocess.run(cmd, capture_output=True, text=True, timeout=120, check=False)
            self.assertEqual(res3.returncode, 0, msg=res3.stdout + "\n" + res3.stderr)
            restored_bytes = (app_dir / "stripe_config.json").read_bytes()
            self.assertFalse(restored_bytes.startswith(b"\xef\xbb\xbf"), "UTF-8 BOM must not be written")
            mgr = licensing.LicenseManager(workspace_dir=app_dir)
            self.assertTrue(mgr.status_summary()["stripeConfigured"])

    def test_server_port_env_override(self) -> None:
        import os
        import server

        with mock.patch.dict(os.environ, {"PET_URN_PORT": "8020"}):
            self.assertEqual(server._resolve_listen_port(), 8020)
        with mock.patch.dict(os.environ, {"PET_URN_PORT": "bad"}):
            self.assertEqual(server._resolve_listen_port(), 8000)


if __name__ == "__main__":
    unittest.main()
