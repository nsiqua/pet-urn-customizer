"""TDD unit tests for GitHub zero-cost code and breed-pack auto-updater (`updater.py`)."""
from __future__ import annotations

import hashlib
import io
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import updater


class _FakeBinaryResponse:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def read(self, amt: int | None = None) -> bytes:
        return self._payload if amt is None else self._payload[:amt]

    def __enter__(self) -> _FakeBinaryResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


def _build_github_code_zip(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel_path, content in files.items():
            zf.writestr(f"pet-urn-customizer-main/{rel_path}", content)
    return buf.getvalue()


class TestUpdater(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "stripe_config.json").write_text('{"stripe_api_key":"rk_live_keepme"}', encoding="utf-8")
        (self.root / "master.key").write_text("secret-master-key", encoding="utf-8")
        (self.root / ".paid_sessions.json").write_text('{"cs_1": {}}', encoding="utf-8")
        (self.root / "server.py").write_text("# old server\n", encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_code_zip_update_preserves_local_configs_and_blocks_zip_slip(self) -> None:
        zip_bytes = _build_github_code_zip({
            "server.py": b"# new updated server\n",
            "index.html": b"<html>new</html>",
            "stripe_config.json": b'{"stripe_api_key":"OVERWRITE_ATTEMPT"}',
            "master.key": b"OVERWRITE_ATTEMPT",
            ".paid_sessions.json": b"{}",
        })
        responses = [
            _FakeBinaryResponse(json.dumps({"sha": "a" * 40}).encode("utf-8")),
            _FakeBinaryResponse(zip_bytes),
        ]
        with mock.patch("urllib.request.OpenerDirector.open", side_effect=responses):
            res = updater.update_code_from_github(self.root)

        self.assertTrue(res["updated"])
        self.assertEqual((self.root / "server.py").read_text("utf-8"), "# new updated server\n")
        self.assertEqual((self.root / "index.html").read_text("utf-8"), "<html>new</html>")
        # Protected user/local files must NEVER be overwritten
        self.assertIn("rk_live_keepme", (self.root / "stripe_config.json").read_text("utf-8"))
        self.assertEqual((self.root / "master.key").read_text("utf-8"), "secret-master-key")

        # Case-variant NTFS bypass attempt (MASTER.KEY) must be skipped cleanly
        case_zip = _build_github_code_zip({
            "MASTER.KEY": b"OVERWRITE",
            "STRIPE_CONFIG.JSON": b"{}",
            "server.py": b"# case test\n",
        })
        with mock.patch(
            "urllib.request.OpenerDirector.open",
            side_effect=[
                _FakeBinaryResponse(json.dumps({"sha": "b" * 40}).encode("utf-8")),
                _FakeBinaryResponse(case_zip),
            ],
        ):
            updater.update_code_from_github(self.root)
        self.assertEqual((self.root / "master.key").read_text("utf-8"), "secret-master-key")
        self.assertIn("rk_live_keepme", (self.root / "stripe_config.json").read_text("utf-8"))

        # Malicious zip-slip entry must abort atomically without overwriting anything
        evil_zip = _build_github_code_zip({
            "server.py": b"# partial overwrite should not happen\n",
            "../../evil.py": b"print('pwn')",
        })
        with mock.patch(
            "urllib.request.OpenerDirector.open",
            side_effect=[
                _FakeBinaryResponse(json.dumps({"sha": "c" * 40}).encode("utf-8")),
                _FakeBinaryResponse(evil_zip),
            ],
        ):
            with self.assertRaises(updater.UpdateError):
                updater.update_code_from_github(self.root)
        self.assertFalse((self.root.parent / "evil.py").exists())
        self.assertFalse((self.root.parent.parent / "evil.py").exists())
        self.assertEqual((self.root / "server.py").read_text("utf-8"), "# case test\n")

    def test_sync_models_from_manifest_verifies_sha256_and_skips_up_to_date(self) -> None:
        pack_buf = io.BytesIO()
        blank_bytes = b"SOLID" * 20
        lid_bytes = b"LID" * 10
        with zipfile.ZipFile(pack_buf, "w") as zf:
            zf.writestr("French_Bulldog_Complete_Blank.stl", blank_bytes)
            zf.writestr("French_Bulldog_Lid.stl", lid_bytes)
        pack_raw = pack_buf.getvalue()
        pack_sha = hashlib.sha256(pack_raw).hexdigest()

        manifest = {
            "schema_version": 1,
            "models": [
                {
                    "id": "french_bulldog",
                    "asset_url": "https://github.com/nsiqua/pet-urn-customizer/releases/download/models-v1/french_bulldog.zip",
                    "sha256": pack_sha,
                    "files": ["French_Bulldog_Complete_Blank.stl", "French_Bulldog_Lid.stl"],
                }
            ],
        }
        (self.root / "models_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

        with mock.patch("urllib.request.OpenerDirector.open", return_value=_FakeBinaryResponse(pack_raw)) as m_open:
            r1 = updater.sync_models_from_manifest(self.root)
            self.assertEqual(r1["downloaded"], ["french_bulldog"])
            self.assertEqual((self.root / "French_Bulldog_Complete_Blank.stl").read_bytes(), blank_bytes)
            self.assertEqual((self.root / "French_Bulldog_Lid.stl").read_bytes(), lid_bytes)

            # Second sync skips already-installed files without calling OpenerDirector.open
            r2 = updater.sync_models_from_manifest(self.root)
            self.assertEqual(r2["downloaded"], [])
            self.assertEqual(m_open.call_count, 1)

        # Bumping sha256 for existing files triggers a fresh re-download
        v2_buf = io.BytesIO()
        v2_blank = b"SOLIDv2" * 20
        with zipfile.ZipFile(v2_buf, "w") as zf:
            zf.writestr("French_Bulldog_Complete_Blank.stl", v2_blank)
            zf.writestr("French_Bulldog_Lid.stl", lid_bytes)
        v2_raw = v2_buf.getvalue()
        v2_sha = hashlib.sha256(v2_raw).hexdigest()
        manifest["models"][0]["sha256"] = v2_sha
        (self.root / "models_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        with mock.patch("urllib.request.OpenerDirector.open", return_value=_FakeBinaryResponse(v2_raw)):
            r_v2 = updater.sync_models_from_manifest(self.root)
        self.assertEqual(r_v2["downloaded"], ["french_bulldog"])
        self.assertEqual((self.root / "French_Bulldog_Complete_Blank.stl").read_bytes(), v2_blank)

        # Bad SHA-256 must raise / record error cleanly and not overwrite files
        bad_manifest = dict(manifest)
        bad_manifest["models"] = [
            {
                "id": "beagle",
                "asset_url": "https://github.com/nsiqua/pet-urn-customizer/releases/download/models-v1/beagle.zip",
                "sha256": "0" * 64,
                "files": ["Beagle_Complete_Blank.stl"],
            }
        ]
        (self.root / "models_manifest.json").write_text(json.dumps(bad_manifest), encoding="utf-8")
        with mock.patch("urllib.request.OpenerDirector.open", return_value=_FakeBinaryResponse(pack_raw)):
            r3 = updater.sync_models_from_manifest(self.root)
        self.assertEqual(r3["downloaded"], [])
        self.assertTrue(len(r3["errors"]) == 1)
        self.assertFalse((self.root / "Beagle_Complete_Blank.stl").exists())

    def test_url_allowlist_and_offline_resilience(self) -> None:
        with self.assertRaises(updater.UpdateError):
            updater.validate_github_url("http://github.com/nsiqua/pet-urn-customizer/archive/main.zip")
        with self.assertRaises(updater.UpdateError):
            updater.validate_github_url("https://evil.example.com/payload.zip")
        with self.assertRaises(updater.UpdateError):
            updater.validate_github_url("https://github.com/otheruser/repo/archive/main.zip")
        handler = updater._SafeGitHubRedirectHandler()
        with self.assertRaises(updater.UpdateError):
            handler.redirect_request(None, None, 302, "Found", {}, "https://evil.example.com/payload.zip")

        # Empty/missing sha256 in manifest must be rejected rather than skipped
        (self.root / "models_manifest.json").write_text(
            json.dumps({"schema_version": 1, "models": [{"id": "pug", "asset_url": "https://github.com/nsiqua/pet-urn-customizer/releases/download/models-v1/pug.zip", "sha256": "", "files": ["Pug_Complete_Blank.stl"]}]}),
            encoding="utf-8",
        )
        no_sha_res = updater.sync_models_from_manifest(self.root)
        self.assertEqual(no_sha_res["downloaded"], [])
        self.assertTrue(any("sha256" in e for e in no_sha_res["errors"]))

        with mock.patch("urllib.request.OpenerDirector.open", side_effect=OSError("network unreachable")):
            summary = updater.run_startup_update(self.root)
        self.assertFalse(summary["code_updated"])
        self.assertTrue(len(summary["warnings"]) >= 1)


if __name__ == "__main__":
    unittest.main()
