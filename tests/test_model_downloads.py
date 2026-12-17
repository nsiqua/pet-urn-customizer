"""TDD tests for streaming verified downloads, on-demand breed manager, HTTP API, UI controls, and publisher."""
from __future__ import annotations

import hashlib
import http.client
import io
import json
import struct
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import manifold3d as m3d
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import engraver
import licensing
import server
import stl_io
import updater


def _write_binary_stl(path: Path, records: np.ndarray, header_text: str) -> None:
    hdr = header_text.encode("ascii", "replace")[:80].ljust(80, b" ")
    path.write_bytes(hdr + struct.pack("<I", len(records)) + records.tobytes())


def _build_synthetic_base_records() -> np.ndarray:
    profile = np.array([
        [29.78, -5.80],
        [49.68, -5.80],
        [49.68, 4.70],
        [48.38, 6.00],
        [29.92, 6.00],
        [29.78, 5.86],
    ])
    man = m3d.Manifold.revolve(m3d.CrossSection([profile], m3d.FillRule.NonZero), 48)
    return stl_io.manifold_to_records(man)


def _build_synthetic_lid_records() -> np.ndarray:
    lid = m3d.Manifold.cylinder(height=8.78, radius_low=32.306, radius_high=32.306, circular_segments=28)
    return stl_io.manifold_to_records(lid.translate([128.0, 128.0, 0.0]))


def _build_synthetic_cat_body_records(face_deg: float = -48.9) -> np.ndarray:
    body = m3d.Manifold.cylinder(height=85.0, radius_low=40.0, radius_high=30.0, circular_segments=24)
    head = m3d.Manifold.sphere(24.0, circular_segments=18).translate([0.0, 0.0, 102.0])
    cat = (body + head).rotate([0.0, 0.0, face_deg]).translate([128.0, 128.0, 10.104])
    return stl_io.manifold_to_records(cat)


def _build_stl_pack_zip(files: dict[str, bytes]) -> tuple[bytes, str]:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for fname, content in files.items():
            zf.writestr(fname, content)
    raw = buf.getvalue()
    return raw, hashlib.sha256(raw).hexdigest()


class _FakeChunkedResponse:
    """Simulated HTTP stream returning fixed chunks with optional Content-Length and throttle hook."""

    def __init__(
        self,
        payload: bytes,
        chunk_size: int = 16,
        content_length: int | None = None,
        on_chunk: callable | None = None,
    ) -> None:
        self._payload = payload
        self._chunk_size = chunk_size
        self._pos = 0
        self._on_chunk = on_chunk
        self.headers = {"Content-Length": str(len(payload) if content_length is None else content_length)}

    def read(self, amt: int = 65536) -> bytes:
        if self._pos >= len(self._payload):
            return b""
        step = min(amt, self._chunk_size, len(self._payload) - self._pos)
        chunk = self._payload[self._pos : self._pos + step]
        self._pos += step
        if self._on_chunk is not None:
            self._on_chunk(self._pos)
        return chunk

    def __enter__(self) -> _FakeChunkedResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


class TestStreamingUpdaterAndDownloads(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_download_file_verified_streams_progress_sha_cap_and_cancel(self) -> None:
        payload = b"ABCD1234" * 1024
        sha = hashlib.sha256(payload).hexdigest()
        part = self.root / "pack.zip.part"
        url = "https://github.com/nsiqua/pet-urn-customizer/releases/download/models-v1/poodle.zip"
        events: list[tuple[int, int]] = []

        with mock.patch(
            "urllib.request.OpenerDirector.open",
            return_value=_FakeChunkedResponse(payload, chunk_size=1024),
        ):
            actual = updater.download_file_verified(
                url,
                part,
                sha,
                on_progress=lambda dl, tot: events.append((dl, tot)),
            )
        self.assertEqual(actual, sha)
        self.assertEqual(part.read_bytes(), payload)
        self.assertGreaterEqual(len(events), 2)
        self.assertEqual(events[-1], (len(payload), len(payload)))

        # Bad SHA-256 must fail and remove partial file
        part.unlink(missing_ok=True)
        with mock.patch(
            "urllib.request.OpenerDirector.open",
            return_value=_FakeChunkedResponse(payload, chunk_size=2048),
        ):
            with self.assertRaises(updater.UpdateError):
                updater.download_file_verified(url, part, "f" * 64)
        self.assertFalse(part.exists())

        # Over-limit download must fail and clean up partial file
        with mock.patch(
            "urllib.request.OpenerDirector.open",
            return_value=_FakeChunkedResponse(payload, chunk_size=1024),
        ):
            with self.assertRaises(updater.UpdateError):
                updater.download_file_verified(url, part, sha, max_bytes=1024)
        self.assertFalse(part.exists())

        # Cancel mid-stream must raise DownloadCancelled and clean up partial file
        cancel_ev = threading.Event()

        def _trigger_cancel(pos: int) -> None:
            if pos >= 2048:
                cancel_ev.set()

        with mock.patch(
            "urllib.request.OpenerDirector.open",
            return_value=_FakeChunkedResponse(payload, chunk_size=1024, on_chunk=_trigger_cancel),
        ):
            with self.assertRaises(updater.DownloadCancelled):
                updater.download_file_verified(url, part, sha, cancel_event=cancel_ev)
        self.assertFalse(part.exists())

        # Untrusted URL, dot segments, and invalid port must fail before network
        for bad_url in (
            "https://evil.example.com/poodle.zip",
            "https://github.com/nsiqua/pet-urn-customizer/../../other/repo/poodle.zip",
            "https://github.com/nsiqua/pet-urn-customizer/%2e%2e/other/poodle.zip",
            "https://github.com:99999/nsiqua/pet-urn-customizer/releases/download/models-v1/poodle.zip",
        ):
            with self.assertRaises(updater.UpdateError):
                updater.download_file_verified(bad_url, part, sha)

        # Code zip with repo//sub.py must normalize safely inside root and skip master.key.
        slash_buf = io.BytesIO()
        with zipfile.ZipFile(slash_buf, "w") as zf:
            zf.writestr("pet-urn-customizer-main//sub_mod.py", b"# ok\n")
            zf.writestr("pet-urn-customizer-main/master.key.", b"OVERWRITE")
        (self.root / "master.key").write_text("keep-master", encoding="utf-8")
        slash_raw = slash_buf.getvalue()
        with mock.patch(
            "urllib.request.OpenerDirector.open",
            side_effect=[
                _FakeChunkedResponse(json.dumps({"sha": "d" * 40}).encode("utf-8"), chunk_size=1024),
                _FakeChunkedResponse(slash_raw, chunk_size=max(65536, len(slash_raw))),
            ],
        ):
            upd_res = updater.update_code_from_github(self.root)
        self.assertTrue(upd_res["updated"])
        self.assertEqual((self.root / "sub_mod.py").read_text("utf-8"), "# ok\n")
        self.assertEqual((self.root / "master.key").read_text("utf-8"), "keep-master")

    def test_extract_stl_pack_verified_rejects_unexpected_and_traversal(self) -> None:
        raw, _ = _build_stl_pack_zip({
            "Poodle_Complete_Blank.stl": b"BLANKDATA",
            "Poodle_Lid.stl": b"LIDDATA",
        })
        zp = self.root / "good.zip"
        zp.write_bytes(raw)
        extracted = updater.extract_stl_pack_verified(
            zp, self.root, ["Poodle_Complete_Blank.stl", "Poodle_Lid.stl"]
        )
        self.assertEqual(set(extracted), {"Poodle_Complete_Blank.stl", "Poodle_Lid.stl"})
        self.assertEqual((self.root / "Poodle_Complete_Blank.stl").read_bytes(), b"BLANKDATA")
        self.assertEqual((self.root / "Poodle_Lid.stl").read_bytes(), b"LIDDATA")

        # Unexpected filename inside zip (e.g. Base with Screw2.stl or script.py) must fail atomically
        bad_raw, _ = _build_stl_pack_zip({
            "Poodle_Complete_Blank.stl": b"NEWBLANK",
            "Base with Screw2.stl": b"PWN",
        })
        bad_zp = self.root / "bad.zip"
        bad_zp.write_bytes(bad_raw)
        with self.assertRaises(updater.UpdateError):
            updater.extract_stl_pack_verified(bad_zp, self.root, ["Poodle_Complete_Blank.stl", "Poodle_Lid.stl"])
        self.assertEqual((self.root / "Poodle_Complete_Blank.stl").read_bytes(), b"BLANKDATA")

    def test_sync_models_from_manifest_saves_state_after_each_breed(self) -> None:
        p1, s1 = _build_stl_pack_zip({"Beagle_Complete_Blank.stl": b"B1", "Beagle_Lid.stl": b"L1"})
        manifest = {
            "schema_version": 1,
            "models": [
                {
                    "id": "beagle",
                    "asset_url": "https://github.com/nsiqua/pet-urn-customizer/releases/download/models-v1/beagle.zip",
                    "sha256": s1,
                    "files": ["Beagle_Complete_Blank.stl", "Beagle_Lid.stl"],
                },
                {
                    "id": "pug",
                    "asset_url": "https://github.com/nsiqua/pet-urn-customizer/releases/download/models-v1/pug.zip",
                    "sha256": "1" * 64,
                    "files": ["Pug_Complete_Blank.stl", "Pug_Lid.stl"],
                },
            ],
        }
        (self.root / "models_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

        with mock.patch(
            "urllib.request.OpenerDirector.open",
            side_effect=[_FakeChunkedResponse(p1, chunk_size=len(p1)), OSError("network dropped")],
        ):
            res = updater.sync_models_from_manifest(self.root)
        self.assertEqual(res["downloaded"], ["beagle"])
        self.assertEqual(len(res["errors"]), 1)
        state = json.loads((self.root / ".app_version.json").read_text("utf-8"))
        self.assertEqual(state["installed_models"].get("beagle"), s1)


class TestModelDownloadManagerAndAPI(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

        base_rec = _build_synthetic_base_records()
        lid_rec = _build_synthetic_lid_records()
        base_placed = stl_io.transform_base_records_to_cat_space(
            base_rec, z_shift=5.80, xy_shift=(128.0, 128.0), scale_factor=1.0
        )
        self.base_stl = self.root / "Base with Screw2.stl"
        _write_binary_stl(self.base_stl, base_rec, "Synthetic Base")
        self.sf_lid = self.root / "Scottish_Fold_Lid.stl"
        _write_binary_stl(self.sf_lid, lid_rec, "LIDv1|scale=1.0000|clr=0.00|breed=Scottish_Fold")
        sf_body = _build_synthetic_cat_body_records(face_deg=-40.9)
        self.sf_stl = self.root / "Scottish_Fold_Complete_Blank.stl"
        _write_binary_stl(self.sf_stl, np.concatenate([sf_body, base_placed]), "BLANKv1|cap_ml=507.7|face_deg=-40.9")

        # Write Dachshund already installed on disk (like Licensee initial ZIP)
        dach_blank_path = self.root / "Dachshund_Complete_Blank.stl"
        dach_lid_path = self.root / "Dachshund_Lid.stl"
        _write_binary_stl(dach_blank_path, np.concatenate([sf_body, base_placed]), "BLANKv1|cap_ml=152.4|face_deg=-58.2")
        _write_binary_stl(dach_lid_path, lid_rec, "LIDv1|scale=1.0000|clr=0.00|breed=Dachshund")

        # Build valid STL zip packs for Poodle and Beagle + Domestic_Shorthair ("cat")
        poodle_blank = self.root / "_tmp_Poodle_Blank.stl"
        poodle_lid = self.root / "_tmp_Poodle_Lid.stl"
        _write_binary_stl(poodle_blank, np.concatenate([sf_body, base_placed]), "BLANKv1|cap_ml=210.0|face_deg=-47.5")
        _write_binary_stl(poodle_lid, lid_rec, "LIDv1|scale=1.0000|clr=0.00|breed=Poodle")
        self.poodle_zip, self.poodle_sha = _build_stl_pack_zip({
            "Poodle_Complete_Blank.stl": poodle_blank.read_bytes(),
            "Poodle_Lid.stl": poodle_lid.read_bytes(),
        })
        poodle_blank.unlink()
        poodle_lid.unlink()

        self.beagle_zip, self.beagle_sha = _build_stl_pack_zip({
            "Beagle_Complete_Blank.stl": self.sf_stl.read_bytes(),
            "Beagle_Lid.stl": self.sf_lid.read_bytes(),
        })
        self.cat_zip, self.cat_sha = _build_stl_pack_zip({
            "Domestic_Shorthair_Complete_Blank.stl": self.sf_stl.read_bytes(),
            "Domestic_Shorthair_Lid.stl": self.sf_lid.read_bytes(),
        })
        self.dach_zip, self.dach_sha = _build_stl_pack_zip({
            "Dachshund_Complete_Blank.stl": dach_blank_path.read_bytes(),
            "Dachshund_Lid.stl": dach_lid_path.read_bytes(),
        })

        self.catalog_data = {
            "schema_version": 1,
            "release_tag": "models-v1",
            "models": [
                {
                    "id": "beagle",
                    "label": "Beagle Dog Urn (Complete)",
                    "category": "dog",
                    "origCapacityMl": 220.0,
                    "origDiamMm": 100.0,
                    "origHeightMm": 148.0,
                    "lidOrigDiamMm": 64.61,
                    "lidOrigHeightMm": 8.78,
                    "typicalWeightKg": 11.0,
                    "asset_url": "https://github.com/nsiqua/pet-urn-customizer/releases/download/models-v1/beagle.zip",
                    "sha256": self.beagle_sha,
                    "size_bytes": len(self.beagle_zip),
                    "files": ["Beagle_Complete_Blank.stl", "Beagle_Lid.stl"],
                },
                {
                    "id": "cat",
                    "label": "Domestic Shorthair Cat Urn (Complete)",
                    "category": "cat",
                    "origCapacityMl": 455.7,
                    "origDiamMm": 100.0,
                    "origHeightMm": 145.11,
                    "lidOrigDiamMm": 64.61,
                    "lidOrigHeightMm": 8.78,
                    "typicalWeightKg": 4.5,
                    "asset_url": "https://github.com/nsiqua/pet-urn-customizer/releases/download/models-v1/domestic_shorthair.zip",
                    "sha256": self.cat_sha,
                    "size_bytes": len(self.cat_zip),
                    "files": ["Domestic_Shorthair_Complete_Blank.stl", "Domestic_Shorthair_Lid.stl"],
                },
                {
                    "id": "dachshund",
                    "label": "Dachshund Dog Urn (Complete)",
                    "category": "dog",
                    "origCapacityMl": 152.4,
                    "origDiamMm": 100.0,
                    "origHeightMm": 140.0,
                    "lidOrigDiamMm": 64.61,
                    "lidOrigHeightMm": 8.78,
                    "typicalWeightKg": 9.5,
                    "asset_url": "https://github.com/nsiqua/pet-urn-customizer/releases/download/models-v1/dachshund.zip",
                    "sha256": self.dach_sha,
                    "size_bytes": len(self.dach_zip),
                    "files": ["Dachshund_Complete_Blank.stl", "Dachshund_Lid.stl"],
                },
                {
                    "id": "poodle",
                    "label": "Poodle Dog Urn (Complete)",
                    "category": "dog",
                    "origCapacityMl": 210.0,
                    "origDiamMm": 100.0,
                    "origHeightMm": 155.0,
                    "lidOrigDiamMm": 64.61,
                    "lidOrigHeightMm": 8.78,
                    "typicalWeightKg": 23.0,
                    "asset_url": "https://github.com/nsiqua/pet-urn-customizer/releases/download/models-v1/poodle.zip",
                    "sha256": self.poodle_sha,
                    "size_bytes": len(self.poodle_zip),
                    "files": ["Poodle_Complete_Blank.stl", "Poodle_Lid.stl"],
                },
            ],
        }
        (self.root / "breed_catalog.json").write_text(json.dumps(self.catalog_data), encoding="utf-8")
        (self.root / ".app_version.json").write_text(json.dumps({"sha": "abc1234", "installed_models": {}}), encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_merge_catalog_items_and_download_all_and_cancel(self) -> None:
        import model_downloads

        live_base = engraver.Base(
            self.base_stl, self.root / "Domestic_Shorthair_Complete_Blank.stl", self.sf_stl, self.sf_lid,
            max_cached_breeds=1, auto_discover=True,
        )
        mgr = model_downloads.ModelDownloadManager(
            get_scan_dir=lambda: self.root,
            on_model_installed=live_base.refresh_catalog,
        )
        merged, summary = mgr.merge_catalog_items(self.root, live_base.get_model_catalog())
        by_id = {m["id"]: m for m in merged}
        self.assertEqual(by_id["dachshund"]["installed"], True)
        self.assertEqual(by_id["dachshund"]["updateAvailable"], False)
        self.assertEqual(by_id["poodle"]["installed"], False)
        self.assertEqual(by_id["poodle"]["downloadable"], True)
        self.assertEqual(by_id["cat"]["installed"], False)
        self.assertEqual(merged[-1]["id"], "base")
        self.assertEqual(summary["missingCount"], 3)

        # Record outdated sha for dachshund -> updateAvailable True
        (self.root / ".app_version.json").write_text(
            json.dumps({"sha": "abc1234", "installed_models": {"dachshund": "0" * 64}}),
            encoding="utf-8",
        )
        _, upd_summary = mgr.merge_catalog_items(self.root, live_base.get_model_catalog())
        self.assertEqual(upd_summary["updateCount"], 1)

        # Restore empty installed_models and verify download_all completes cleanly
        (self.root / ".app_version.json").write_text(
            json.dumps({"sha": "abc1234", "installed_models": {}}),
            encoding="utf-8",
        )
        url_map = {
            "beagle.zip": self.beagle_zip,
            "domestic_shorthair.zip": self.cat_zip,
            "poodle.zip": self.poodle_zip,
        }

        def _open(req, timeout=30):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            for suffix, data in url_map.items():
                if url.endswith(suffix):
                    return _FakeChunkedResponse(data, chunk_size=max(1, len(data) // 3))
            raise AssertionError(f"Unexpected URL {url}")

        with mock.patch("urllib.request.OpenerDirector.open", side_effect=_open):
            code, start_res = mgr.start_download(self.root, download_all=True)
            self.assertEqual(code, 200)
            self.assertTrue(start_res.get("started"))
            deadline = time.time() + 10.0
            while time.time() < deadline:
                snap = mgr.snapshot()
                if snap["status"] in ("completed", "error", "cancelled"):
                    break
                time.sleep(0.05)

        final_snap = mgr.snapshot()
        self.assertEqual(final_snap["status"], "completed")
        self.assertEqual(set(final_snap["completedModels"]), {"beagle", "cat", "poodle"})
        # Existing .app_version.json sha must be preserved alongside new installed_models!
        app_state = json.loads((self.root / ".app_version.json").read_text("utf-8"))
        self.assertEqual(app_state["sha"], "abc1234")
        self.assertEqual(app_state["installed_models"]["poodle"], self.poodle_sha)
        merged2, summary2 = mgr.merge_catalog_items(self.root, live_base.get_model_catalog())
        self.assertEqual(summary2["missingCount"], 0)
        self.assertEqual({m["id"] for m in merged2}, {"cat", "scottish_fold", "beagle", "dachshund", "poodle", "base"})

        # Single malformed entry in breed_catalog.json must be skipped without dropping valid entries
        bad_doc = json.loads(json.dumps(self.catalog_data))
        bad_doc["models"].append({"id": "broken_float", "asset_url": self.catalog_data["models"][0]["asset_url"], "sha256": self.beagle_sha, "files": ["X_Complete_Blank.stl"], "origCapacityMl": "not-a-float"})
        (self.root / "breed_catalog.json").write_text(json.dumps(bad_doc), encoding="utf-8")
        loaded_cat = model_downloads.load_breed_catalog(self.root)
        self.assertEqual(len(loaded_cat), 4)

        # Mid-batch active cancel & concurrent 409 guard: delete beagle + poodle, start download_all, trigger cancel on poodle
        (self.root / "Beagle_Complete_Blank.stl").unlink()
        (self.root / "Beagle_Lid.stl").unlink()
        (self.root / "Poodle_Complete_Blank.stl").unlink()
        (self.root / "Poodle_Lid.stl").unlink()
        live_base.refresh_catalog()

        mid_gate = threading.Event()

        def _slow_open(req, timeout=30):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if url.endswith("beagle.zip"):
                return _FakeChunkedResponse(self.beagle_zip, chunk_size=max(1, len(self.beagle_zip) // 2))
            if url.endswith("poodle.zip"):
                def _on_chunk(_pos: int) -> None:
                    mid_gate.set()
                    time.sleep(0.05)
                return _FakeChunkedResponse(self.poodle_zip, chunk_size=max(1, len(self.poodle_zip) // 4), on_chunk=_on_chunk)
            raise AssertionError(f"Unexpected URL {url}")

        with mock.patch("urllib.request.OpenerDirector.open", side_effect=_slow_open):
            c_ok, _ = mgr.start_download(self.root, download_all=True)
            self.assertEqual(c_ok, 200)
            self.assertTrue(mid_gate.wait(timeout=5.0))
            c_conflict, _ = mgr.start_download(self.root, model_id="poodle")
            self.assertEqual(c_conflict, 409)
            mgr.request_cancel()
            deadline = time.time() + 10.0
            while time.time() < deadline:
                snap = mgr.snapshot()
                if snap["status"] in ("cancelled", "completed", "error"):
                    break
                time.sleep(0.05)
        cancel_snap = mgr.snapshot()
        self.assertEqual(cancel_snap["status"], "cancelled")
        self.assertIn("beagle", cancel_snap["completedModels"])
        self.assertFalse((self.root / "Poodle_Complete_Blank.stl").exists())

    def test_http_endpoints_on_demand_download_and_preview_and_publisher_metadata(self) -> None:
        import model_downloads
        import publish_breed_release

        live_base = engraver.Base(
            self.base_stl, self.root / "Domestic_Shorthair_Complete_Blank.stl", self.sf_stl, self.sf_lid,
            max_cached_breeds=1, auto_discover=True,
        )
        dl_mgr = model_downloads.ModelDownloadManager(
            get_scan_dir=lambda: self.root,
            on_model_installed=live_base.refresh_catalog,
        )
        lic = licensing.LicenseManager(workspace_dir=self.root, master_key_path=self.root / "missing.key")

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        port = httpd.server_address[1]
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()

        def _req(method: str, path: str, body_obj: dict | None = None, headers: dict | None = None):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
            hdrs = dict(headers or {})
            raw = None
            if body_obj is not None:
                raw = json.dumps(body_obj).encode("utf-8")
                hdrs.setdefault("Content-Type", "application/json")
            conn.request(method, path, body=raw, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read()
            conn.close()
            return resp.status, data

        try:
            with (
                mock.patch.object(engraver, "_base", live_base),
                mock.patch.object(engraver, "get_base", return_value=live_base),
                mock.patch.object(server, "_current_engraver", return_value=engraver),
                mock.patch.object(server, "_license_mgr", lic),
                mock.patch.object(server, "_download_mgr", dl_mgr),
            ):
                # 1. GET /api/status merges uninstalled Poodle with installed Dachshund
                code, raw_st = _req("GET", "/api/status")
                self.assertEqual(code, 200)
                st = json.loads(raw_st)
                by_id = {m["id"]: m for m in st["models"]}
                self.assertFalse(by_id["poodle"]["installed"])
                self.assertTrue(by_id["dachshund"]["installed"])
                self.assertIn("downloadSummary", st)
                self.assertIn("downloadState", st)

                # 2. Cross-origin CSRF blocked on download and cancel
                code_csrf1, _ = _req("POST", "/api/models/download", {"model": "poodle"}, {"Origin": "https://evil.example"})
                self.assertEqual(code_csrf1, 403)
                code_csrf2, _ = _req("POST", "/api/models/download/cancel", {}, {"Origin": "https://evil.example"})
                self.assertEqual(code_csrf2, 403)

                # 3. Unknown model rejected cleanly (404)
                code_404, _ = _req("POST", "/api/models/download", {"model": "../../secret"})
                self.assertEqual(code_404, 404)

                # 4. Trigger download for Poodle and poll until complete, then preview works!
                with mock.patch(
                    "urllib.request.OpenerDirector.open",
                    return_value=_FakeChunkedResponse(self.poodle_zip, chunk_size=max(1, len(self.poodle_zip) // 4)),
                ):
                    code_dl, dl_data = _req("POST", "/api/models/download", {"model": "poodle"})
                    self.assertEqual(code_dl, 200)
                    deadline = time.time() + 10.0
                    while time.time() < deadline:
                        _, s_raw = _req("GET", "/api/models/download/status")
                        s_obj = json.loads(s_raw)
                        if s_obj["status"] == "completed":
                            break
                        time.sleep(0.05)
                self.assertEqual(s_obj["status"], "completed")

                _, st2_raw = _req("GET", "/api/status")
                st2 = json.loads(st2_raw)
                by_id2 = {m["id"]: m for m in st2["models"]}
                self.assertTrue(by_id2["poodle"]["installed"])

                # Preview for newly downloaded Poodle works immediately
                code_prev, prev_stl = _req(
                    "POST", "/api/preview", {"text": "Stanley", "model": "poodle", "weightKg": 23.0}
                )
                self.assertEqual(code_prev, 200)
                self.assertGreater(len(prev_stl), 84)

                # Valid local cancel endpoint returns 200
                code_cancel, _ = _req("POST", "/api/models/download/cancel", {})
                self.assertEqual(code_cancel, 200)
        finally:
            httpd.shutdown()
            httpd.server_close()

        # Verify UI download elements exist in index.html
        html_text = (engraver.WORKSPACE_DIR / "index.html").read_text("utf-8")
        for needle in ('id="breedDownloadBar"', 'id="downloadAllBtn"', 'id="cancelDownloadBtn"', 'id="dlProgressFill"'):
            self.assertIn(needle, html_text)

        # Verify publisher maps Domestic_Shorthair -> "cat" and computes valid catalog metadata
        dsh_blank = self.root / "Domestic_Shorthair_Complete_Blank.stl"
        dsh_lid = self.root / "Domestic_Shorthair_Lid.stl"
        dsh_blank.write_bytes(self.sf_stl.read_bytes())
        dsh_lid.write_bytes(self.sf_lid.read_bytes())
        (self.root / "French_Bulldog_Complete_Blank.stl").write_bytes(self.sf_stl.read_bytes())  # missing lid -> skip
        pairs, skipped = publish_breed_release.discover_breed_pairs(self.root)
        ids = {p[0] for p in pairs}
        self.assertIn("cat", ids)
        self.assertIn("french_bulldog", skipped)
        meta = publish_breed_release.measure_breed_metadata("cat", "Domestic_Shorthair", dsh_blank, dsh_lid, self.root)
        self.assertEqual(meta["id"], "cat")
        self.assertEqual(meta["category"], "cat")
        self.assertGreater(meta["origHeightMm"], 100.0)
        self.assertAlmostEqual(meta["lidOrigDiamMm"], 64.61, places=1)


if __name__ == "__main__":
    unittest.main()
