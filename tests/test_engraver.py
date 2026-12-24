"""Unit and integration tests for Pet Urn Customizer (`pet-urn-customizer`)."""
from __future__ import annotations

import gzip
import http.client
import io
import json
import math
import re
import struct
import sys
import tempfile
import threading
import types
import unittest
import zipfile
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import manifold3d as m3d
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import catalog
import engraver
import licensing
import server
import stl_io
import studio


def _write_binary_stl(path: Path, records: np.ndarray, header_text: str) -> None:
    hdr = header_text.encode("ascii", "replace")[:80].ljust(80, b" ")
    path.write_bytes(hdr + struct.pack("<I", len(records)) + records.tobytes())


def _assert_valid_binary_stl(tc: unittest.TestCase, data: bytes) -> int:
    tc.assertGreater(len(data), 84)
    n_tris = struct.unpack("<I", data[80:84])[0]
    tc.assertGreater(n_tris, 0)
    tc.assertEqual(len(data), 84 + n_tris * 50)
    return n_tris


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


def _build_synthetic_lid_records(
    radius: float = 32.306,
    height: float = 8.78,
    segments: int = 32,
) -> np.ndarray:
    lid = m3d.Manifold.cylinder(height=height, radius_low=radius, radius_high=radius, circular_segments=segments)
    return stl_io.manifold_to_records(lid.translate([128.0, 128.0, 0.0]))


def _build_synthetic_cat_body_records(face_deg: float = -48.9) -> np.ndarray:
    """Create a sculpted cat body around (128, 128, 10.1..145) rotated to `face_deg`."""
    body = m3d.Manifold.cylinder(height=85.0, radius_low=40.0, radius_high=30.0, circular_segments=24)
    head = m3d.Manifold.sphere(24.0, circular_segments=20).translate([0.0, 0.0, 102.0])
    muzzle = m3d.Manifold.sphere(10.0, circular_segments=16).translate([22.0, 0.0, 104.0])
    ear_l = m3d.Manifold.cylinder(16.0, 7.0, 2.0, circular_segments=12).translate([0.0, -14.0, 122.0])
    ear_r = m3d.Manifold.cylinder(16.0, 7.0, 2.0, circular_segments=12).translate([0.0, +14.0, 122.0])
    cat = (body + head + muzzle + ear_l + ear_r).rotate([0.0, 0.0, face_deg]).translate([128.0, 128.0, 10.104])
    return stl_io.manifold_to_records(cat)


def _build_synthetic_poodle_body_records(face_deg: float = -47.5) -> np.ndarray:
    """Create a poodle-style sculpture with puffy topknot, hanging side ears, snout, paws & curled tail."""
    torso = m3d.Manifold.cylinder(height=80.0, radius_low=34.0, radius_high=24.0, circular_segments=32)
    head = m3d.Manifold.sphere(20.0, circular_segments=24).translate([8.0, 0.0, 98.0])
    snout = m3d.Manifold.sphere(10.0, circular_segments=20).translate([26.0, 0.0, 96.0])
    flop_l = m3d.Manifold.sphere(11.0, circular_segments=18).scale([0.8, 0.6, 1.8]).translate([4.0, -21.0, 86.0])
    flop_r = m3d.Manifold.sphere(11.0, circular_segments=18).scale([0.8, 0.6, 1.8]).translate([4.0, +21.0, 86.0])
    topknot = m3d.Manifold.sphere(17.0, circular_segments=24).scale([1.0, 1.0, 0.75]).translate([6.0, 0.0, 118.0])
    curl_a = m3d.Manifold.sphere(6.5, circular_segments=16).translate([11.0, +3.0, 127.0])
    curl_b = m3d.Manifold.sphere(6.5, circular_segments=16).translate([1.0, -4.0, 126.5])
    paw_l = m3d.Manifold.sphere(9.0, circular_segments=16).translate([30.0, -14.0, 6.0])
    paw_r = m3d.Manifold.sphere(9.0, circular_segments=16).translate([30.0, +14.0, 6.0])
    tail_asym = m3d.Manifold.sphere(11.0, circular_segments=16).translate([-28.0, +18.0, 18.0])
    poodle = (
        torso + head + snout + flop_l + flop_r + topknot + curl_a + curl_b + paw_l + paw_r + tail_asym
    ).rotate([0.0, 0.0, face_deg]).translate([128.0, 128.0, 10.1])
    return stl_io.manifold_to_records(poodle)


def _build_synthetic_dachshund_body_records(face_deg: float = -61.0, lateral_offset_mm: float = -4.0) -> np.ndarray:
    """Create a sloped-back, long-snout dog sculpture with asymmetric tail & optional lateral offset."""
    rump = m3d.Manifold.sphere(22.0, circular_segments=24).translate([-24.0, 0.0, 22.0])
    chest = m3d.Manifold.sphere(17.0, circular_segments=24).translate([14.0, 0.0, 42.0])
    neck = m3d.Manifold.cylinder(30.0, 12.0, 10.5, circular_segments=24).translate([16.0, 0.0, 52.0])
    head = m3d.Manifold.sphere(13.0, circular_segments=24).translate([18.0, 0.0, 92.0])
    snout = m3d.Manifold.cylinder(26.0, 8.5, 5.5, circular_segments=20).rotate([0.0, 90.0, 0.0]).translate([22.0, 0.0, 88.0])
    ear_l = m3d.Manifold.sphere(9.0, circular_segments=16).scale([0.9, 0.35, 1.9]).translate([14.0, -14.0, 82.0])
    ear_r = m3d.Manifold.sphere(9.0, circular_segments=16).scale([0.9, 0.35, 1.9]).translate([14.0, +14.0, 82.0])
    tail_asym = m3d.Manifold.sphere(10.0, circular_segments=16).translate([-32.0, +14.0, 16.0])
    dach = (
        (rump + chest + neck + head + snout + ear_l + ear_r + tail_asym)
        .translate([0.0, lateral_offset_mm, 0.0])
        .rotate([0.0, 0.0, face_deg])
        .translate([128.0, 128.0, 10.0])
    )
    return stl_io.manifold_to_records(dach)


class TestDomesticShorthairDiscovery(unittest.TestCase):
    def test_legacy_filename_and_canonical_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            legacy = root / "Domestic ShortHair_Complete_Blank.stl"
            canonical = root / "Domestic_Shorthair_Complete_Blank.stl"
            specs = {}
            legacy.touch()
            for expected in (legacy, canonical, legacy):
                if expected == canonical:
                    canonical.touch()
                else:
                    canonical.unlink(missing_ok=True)
                catalog.sync_discovered_specs(specs, root, root / "base.stl", root / "lid.stl")
                self.assertEqual(specs["cat"]["stl_path"], expected)
                self.assertEqual([k for k, s in specs.items() if s["stl_path"].is_file()], ["cat"])


class TestEngraverMultiModelAndLid(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)

        cls.base_rec = _build_synthetic_base_records()
        cls.lid_rec = _build_synthetic_lid_records()
        cls.base_placed = stl_io.transform_base_records_to_cat_space(
            cls.base_rec, z_shift=5.80, xy_shift=(128.0, 128.0), scale_factor=1.0
        )

        cls.base_stl = root / "Base with Screw2.stl"
        _write_binary_stl(cls.base_stl, cls.base_rec, "Synthetic Base")

        cls.lid_stl = root / "Scottish_Fold_Lid.stl"
        _write_binary_stl(cls.lid_stl, cls.lid_rec, "LIDv1|scale=1.0000|clr=0.00|breed=Scottish_Fold")

        # Legacy DSH file (body + base + 256-tri disc)
        dsh_body = _build_synthetic_cat_body_records(face_deg=+41.5)
        disc = np.zeros(256, dtype=stl_io.STL_DTYPE)
        disc["v"] = np.array([[128.0, 128.0, 10.0], [129.0, 128.0, 10.0], [128.0, 129.0, 10.0]], dtype=np.float32)
        cls.dsh_body_len = len(dsh_body)
        cls.cat_stl = root / "Domestic ShortHair_Complete_Blank.stl"
        _write_binary_stl(cls.cat_stl, np.concatenate([dsh_body, cls.base_placed, disc]), "Legacy DSH Blank")

        # BLANKv1 Scottish Fold file (body + base)
        sf_body = _build_synthetic_cat_body_records(face_deg=-40.9)
        cls.sf_body_len = len(sf_body)
        cls.sf_stl = root / "Scottish_Fold_Complete_Blank.stl"
        sf_hdr = f"BLANKv1|cap_ml=507.7|face_deg=-40.9|body_tris={len(sf_body)}|base_tris={len(cls.base_placed)}"
        _write_binary_stl(cls.sf_stl, np.concatenate([sf_body, cls.base_placed]), sf_hdr)

        cls.extra_breeds = {
            "siberian": (371.5, -37.2, 34.0, 9.2, 24),
            "sphynx": (275.2, -44.2, 32.306, 8.78, 28),
            "bengal": (268.7, -33.8, 32.306, 8.78, 30),
            "siamese": (249.4, -38.2, 32.306, 8.78, 26),
            "norwegian": (353.4, -38.6, 32.306, 8.78, 22),
            "maine_coon": (346.6, -41.5, 32.306, 8.78, 20),
        }
        model_paths: dict[str, Path] = {"cat": cls.cat_stl, "scottish_fold": cls.sf_stl}
        lid_paths: dict[str, Path] = {"cat": cls.lid_stl, "scottish_fold": cls.lid_stl, "base": cls.lid_stl}
        cls.breed_lid_lens: dict[str, int] = {"scottish_fold": len(cls.lid_rec)}
        for bkey, (bcap, bdeg, lrad, lh, lseg) in cls.extra_breeds.items():
            b_body = _build_synthetic_cat_body_records(face_deg=bdeg)
            b_stl = root / f"{bkey}_Complete_Blank.stl"
            b_hdr = f"BLANKv1|cap_ml={bcap}|face_deg={bdeg}|body_tris={len(b_body)}|base_tris={len(cls.base_placed)}"
            _write_binary_stl(b_stl, np.concatenate([b_body, cls.base_placed]), b_hdr)
            l_rec = _build_synthetic_lid_records(radius=lrad, height=lh, segments=lseg)
            l_stl = root / f"{bkey}_Lid.stl"
            _write_binary_stl(l_stl, l_rec, f"LIDv1|scale=1.0000|clr=0.00|breed={bkey}")
            model_paths[bkey] = b_stl
            lid_paths[bkey] = l_stl
            cls.breed_lid_lens[bkey] = len(l_rec)

        cls.synth_base = engraver.Base(
            cls.base_stl, cls.cat_stl, cls.sf_stl, cls.lid_stl,
            model_paths=model_paths, lid_paths=lid_paths,
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def test_parse_blank_header_validation_and_sizing(self) -> None:
        parsed = engraver.parse_blank_header(
            b"BLANKv1|cap_ml=507.7|face_deg=-48.9|body_tris=2095392|base_tris=3679726   "
        )
        self.assertEqual(parsed["format"], "BLANKv1")
        self.assertAlmostEqual(parsed["cap_ml"], 507.7, places=1)
        self.assertEqual(parsed["body_tris"], 2095392)
        self.assertEqual(engraver.parse_blank_header(b"Plain STL Header"), {})

        bad_hdr = engraver.parse_blank_header(b"BLANKv1|cap_ml=nan|face_deg=inf|body_tris=-5|base_tris=abc")
        self.assertEqual(bad_hdr, {"format": "BLANKv1"})

        s_low = engraver.sizing_for_weight(3.0, orig_capacity_ml=507.7)
        s_high = engraver.sizing_for_weight(9.0, orig_capacity_ml=507.7)
        self.assertGreater(s_high["scale"], s_low["scale"])
        self.assertAlmostEqual(s_high["lidDiamMm"], 64.612 * s_high["scale"], delta=0.1)
        self.assertAlmostEqual(s_high["lidHeightMm"], 8.78 * s_high["scale"], delta=0.1)

        for bad_weight in (True, False, float("nan"), float("inf"), 0.5, 99.0, "abc"):
            with self.assertRaises(engraver.EngraveError):
                engraver.sizing_for_weight(bad_weight)  # type: ignore[arg-type]

    def test_safe_filename_and_truncated_stl_rejected(self) -> None:
        self.assertEqual(stl_io.safe_filename_part("../../evil:cat*name"), "evil_cat_name")
        self.assertEqual(stl_io.safe_filename_part("..."), "engraved")

        trunc = Path(self.tmp.name) / "truncated.stl"
        trunc.write_bytes(b"SHORT" + b"\x00" * 75 + struct.pack("<I", 10))
        with self.assertRaises(RuntimeError):
            stl_io.read_stl_records(trunc)

    def test_base_loads_all_breeds_and_corresponding_lids(self) -> None:
        self.assertTrue(self.synth_base.has_cat)
        self.assertTrue(self.synth_base.has_lid)
        expected_breeds = {
            "cat", "scottish_fold", "siberian", "sphynx", "bengal", "siamese", "norwegian", "maine_coon"
        }
        self.assertEqual(set(self.synth_base.cat_models.keys()), expected_breeds)
        sf = self.synth_base.cat_models["scottish_fold"]
        self.assertAlmostEqual(sf["orig_capacity_ml"], 507.7, places=1)
        self.assertAlmostEqual(sf["face_azimuth_deg"], -40.9, delta=5.0)
        self.assertEqual(len(sf["body_records"]), self.sf_body_len)
        catalog = {item["id"]: item for item in self.synth_base.get_model_catalog()}
        self.assertEqual(set(catalog.keys()), expected_breeds | {"base"})
        self.assertAlmostEqual(catalog["siberian"]["lidOrigDiamMm"], 68.0, places=1)

    def test_each_breed_uses_its_corresponding_lid(self) -> None:
        with mock.patch.object(engraver, "get_base", return_value=self.synth_base):
            for bkey in ("scottish_fold", "siberian", "sphynx", "bengal", "siamese", "norwegian", "maine_coon"):
                _, stl_lid, sizing = engraver.engrave(
                    "", preview=False, model=bkey, weight_kg=5.0, export_mode="lid_only"
                )
                n_lid = _assert_valid_binary_stl(self, stl_lid)
                self.assertEqual(n_lid, self.breed_lid_lens[bkey], msg=f"{bkey} used wrong lid mesh")
                expected_diam = self.synth_base.get_lid_for_model(bkey)["orig_diam_mm"] * sizing["scale"]
                lid_v = np.frombuffer(stl_lid[84:], dtype=stl_io.STL_DTYPE, count=n_lid)["v"].reshape(-1, 3)
                self.assertAlmostEqual(float(lid_v[:, 0].max() - lid_v[:, 0].min()), expected_diam, delta=0.1)

    def test_binary_base_matches_processed_stl(self) -> None:
        import trimesh

        original = trimesh.load(str(self.base_stl), process=True)
        vertices, faces = self.synth_base._load_base_mesh()
        np.testing.assert_array_equal(vertices, original.vertices.astype(np.float32))
        np.testing.assert_array_equal(faces, original.faces)
        z = original.vertices[:, 2]
        radius = np.hypot(*original.vertices[:, :2].T)
        wall = radius > radius.max() - 2
        levels = np.unique(np.round(z[wall], 3))
        peaks = [radius[wall & (np.round(z, 3) == level)].max() for level in levels]
        expected = np.interp(self.synth_base.prof_z, levels, peaks)
        np.testing.assert_array_equal(self.synth_base.prof_r, expected)

    def test_detail_and_export_share_one_full_mesh_while_edits_continue(self) -> None:
        base = engraver.Base(self.base_stl, model_paths={"cat": self.cat_stl},
                             lid_path=self.lid_stl, max_cached_breeds=1)
        started, release, finished = threading.Event(), threading.Event(), threading.Event()
        load_mesh = base._load_base_mesh
        prepare = studio._prepare_detail

        def paused_load():
            started.set()
            if not release.wait(10):
                raise TimeoutError("Mesh worker was not released")
            return load_mesh()

        def worker(target):
            try:
                prepare(target)
            finally:
                finished.set()

        with mock.patch.object(engraver, "_base", base), mock.patch.object(
            base, "_load_base_mesh", side_effect=paused_load
        ) as load, mock.patch.object(studio, "_prepare_detail", side_effect=worker) as task, \
                mock.patch.object(studio, "_CLUSTER_THRESHOLD", 1):
            studio.prepare_detail(base)
            try:
                self.assertTrue(started.wait(5))
                studio.prepare_detail(base)
                _, quick = studio.preview("cat", 6, "Luna", "Arial", True)
                self.assertFalse(json.loads(quick)["detailed"])
            finally:
                release.set()
            _, data, sizing = engraver.engrave_bambu_3mf("Luna", model="cat", weight_kg=6)
            self.assertTrue(data.startswith(b"PK"))
            self.assertTrue(finished.wait(5))
            self.assertEqual(base.detail_state, "ready")
            _, detail = studio.preview("cat", 6, "Luna", "Arial", False)
            self.assertTrue(json.loads(detail)["detailed"])
            self.assertEqual(json.loads(detail)["lengths"][1:3], [0, 0])
            self.assertEqual(json.loads(detail)["sizing"], sizing)
            self.assertEqual(json.loads(quick)["sizing"], sizing)
            self.assertIsNot(base.studio_base, base.manifold)
            task.assert_called_once()
            load.assert_called_once()

    def test_failed_detail_keeps_preview_and_full_export_independent(self) -> None:
        base = engraver.Base(self.base_stl, model_paths={}, lid_path=self.lid_stl)
        with mock.patch.object(studio, "_CLUSTER_THRESHOLD", 1), mock.patch.object(
            studio, "_cluster_base", side_effect=RuntimeError("Invalid preview")
        ), self.assertLogs("studio", level="ERROR"):
            studio._prepare_detail(base)
        self.assertEqual(base.detail_state, "failed")
        with mock.patch.object(engraver, "get_base", return_value=base):
            _, meta = studio.preview("base", 5, "Luna", "Arial", True)
            self.assertFalse(json.loads(meta)["detailed"])
            _, data, sizing = engraver.engrave("Luna", model="base", weight_kg=5)
            _assert_valid_binary_stl(self, data)
            self.assertEqual(sizing, json.loads(meta)["sizing"])

    def test_studio_defers_full_base_and_refreshes_custom_blank(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "Base with Screw2.stl"
            _write_binary_stl(path, self.base_rec, "Synthetic Base")
            base = engraver.Base(path, lid_path=root / "missing.stl", auto_discover=True,
                                 max_cached_breeds=1)
            blank = root / "Custom_Pet_Complete_Blank.stl"
            first = _build_synthetic_cat_body_records(face_deg=30)
            replacement = _build_synthetic_cat_body_records(face_deg=45)
            # Change file size too, even on filesystems with coarse timestamps.
            replacement = np.concatenate([replacement, replacement[:1]])
            with mock.patch.object(engraver, "get_base", return_value=base), mock.patch.object(
                base, "_load_base_mesh", wraps=base._load_base_mesh
            ) as load:
                for cap, body in ((250, first), (400, replacement)):
                    header = f"BLANKv1|cap_ml={cap}|body_tris={len(body)}|base_tris={len(self.base_rec)}"
                    _write_binary_stl(blank, np.concatenate([body, self.base_placed]), header)
                    _, meta = studio.preview("custom_pet", 5, "Luna", "Arial", True)
                    sizing = json.loads(meta)["sizing"]
                    self.assertEqual(sizing["origCapacityMl"], cap)
                    self.assertEqual(sizing["weightKg"], 5)
                load.assert_not_called()
                _, data, exported = engraver.engrave("Luna", model="custom_pet", weight_kg=5)
                self.assertEqual(exported, sizing)
                self.assertGreater(_assert_valid_binary_stl(self, data), len(body))
                self.assertEqual(base.manifold.num_tri(), len(self.base_rec))
                load.assert_called_once()
                blank.unlink()
                with self.assertRaises(engraver.EngraveError):
                    studio.preview("custom_pet", 5, "", "Arial", True)

    def test_lazy_breed_lru_cache_eviction(self) -> None:
        model_paths = {"cat": self.cat_stl, "scottish_fold": self.sf_stl}
        lid_paths = {"cat": self.lid_stl, "scottish_fold": self.lid_stl, "base": self.lid_stl}
        lazy_base = engraver.Base(
            self.base_stl, self.cat_stl, self.sf_stl, self.lid_stl,
            model_paths=model_paths, lid_paths=lid_paths, max_cached_breeds=1,
        )
        self.assertEqual(set(lazy_base._breed_meta.keys()), {"cat", "scottish_fold"})
        self.assertEqual(len(lazy_base.cat_models), 0)
        lazy_base.get_cat_model("scottish_fold")
        self.assertEqual(list(lazy_base.cat_models.keys()), ["scottish_fold"])
        lazy_base.get_cat_model("cat")
        self.assertEqual(list(lazy_base.cat_models.keys()), ["cat"])

    def test_engrave_preview_contains_model_and_adaptive_lid(self) -> None:
        with mock.patch.object(engraver, "get_base", return_value=self.synth_base):
            _, stl_small, info_small = engraver.engrave(
                "Milo", preview=True, model="scottish_fold", weight_kg=3.0
            )
            _, stl_large, info_large = engraver.engrave(
                "Milo", preview=True, model="scottish_fold", weight_kg=9.0
            )
            _, stl_base_prev, _ = engraver.engrave(
                "Milo", preview=True, model="base", weight_kg=5.0
            )

        n_small = _assert_valid_binary_stl(self, stl_small)
        rec_s = np.frombuffer(stl_small[84:], dtype=stl_io.STL_DTYPE, count=n_small)
        lid_part_s = rec_s[-len(self.lid_rec):]["v"].reshape(-1, 3)
        span_x_s = float(lid_part_s[:, 0].max() - lid_part_s[:, 0].min())

        n_large = _assert_valid_binary_stl(self, stl_large)
        rec_l = np.frombuffer(stl_large[84:], dtype=stl_io.STL_DTYPE, count=n_large)
        lid_part_l = rec_l[-len(self.lid_rec):]["v"].reshape(-1, 3)
        span_x_l = float(lid_part_l[:, 0].max() - lid_part_l[:, 0].min())

        self.assertAlmostEqual(span_x_s, self.synth_base.lid_orig_diam * info_small["scale"], delta=0.1)
        self.assertAlmostEqual(span_x_l, self.synth_base.lid_orig_diam * info_large["scale"], delta=0.1)
        self.assertGreater(span_x_l, span_x_s)
        self.assertGreater(_assert_valid_binary_stl(self, stl_base_prev), len(self.lid_rec))

    def test_engrave_all_three_export_modes(self) -> None:
        with mock.patch.object(engraver, "get_base", return_value=self.synth_base):
            _, stl_both, sizing = engraver.engrave(
                "Luna", preview=False, model="scottish_fold", weight_kg=6.5, export_mode="model_and_lid"
            )
            _, stl_model, _ = engraver.engrave(
                "Luna", preview=False, model="scottish_fold", weight_kg=6.5, export_mode="model_only"
            )
            name_lid, stl_lid, _ = engraver.engrave(
                "", preview=False, model="scottish_fold", weight_kg=6.5, export_mode="lid_only"
            )
            _, stl_base_both, _ = engraver.engrave(
                "Luna", preview=False, model="base", weight_kg=6.5, export_mode="model_and_lid"
            )

        self.assertEqual(name_lid, "")
        n_both = _assert_valid_binary_stl(self, stl_both)
        n_model = _assert_valid_binary_stl(self, stl_model)
        n_lid = _assert_valid_binary_stl(self, stl_lid)

        self.assertEqual(n_lid, len(self.lid_rec))
        self.assertEqual(n_both, n_model + n_lid)
        self.assertGreater(_assert_valid_binary_stl(self, stl_base_both), n_lid)

        lid_v = np.frombuffer(stl_lid[84:], dtype=stl_io.STL_DTYPE, count=n_lid)["v"].reshape(-1, 3)
        self.assertAlmostEqual(float(lid_v[:, 0].max() - lid_v[:, 0].min()), 64.612 * sizing["scale"], delta=0.1)
        self.assertAlmostEqual(float(lid_v[:, 2].max() - lid_v[:, 2].min()), 8.78 * sizing["scale"], delta=0.1)

    def test_thirty_char_limit_and_front_arc_autofit(self) -> None:
        self.assertEqual(engraver.MAX_CHARS, 30)
        long_text = "Forever In Our Hearts Charlie!"  # exactly 30 chars
        self.assertEqual(len(long_text), 30)
        self.assertEqual(engraver.normalise_text(long_text), long_text)
        with self.assertRaises(engraver.EngraveError):
            engraver.normalise_text("A" * 31)

        max_arc_rad = math.radians(150.0)
        max_arc_w = max_arc_rad * self.synth_base.r_outer
        short_pts = np.vstack(engraver._text_polygons("Milo", target_cap_height=10.0, max_width=max_arc_w))
        self.assertAlmostEqual(float(short_pts[:, 1].max() - short_pts[:, 1].min()), 10.0, delta=0.15)

        for candidate in (long_text, "W" * 30):
            pts = np.vstack(engraver._text_polygons(candidate, target_cap_height=10.0, max_width=max_arc_w))
            span_x = float(pts[:, 0].max() - pts[:, 0].min())
            self.assertLessEqual(span_x / self.synth_base.r_outer, max_arc_rad + 1e-3)

        with mock.patch.object(engraver, "get_base", return_value=self.synth_base):
            for w_kg in (1.0, 4.5, 25.0):
                clean, stl_out, _ = engraver.engrave(
                    long_text, preview=False, model="scottish_fold", weight_kg=w_kg, export_mode="model_and_lid"
                )
                self.assertEqual(clean, long_text)
                _assert_valid_binary_stl(self, stl_out)

            _, stl_wide, _ = engraver.engrave(
                "W" * 30, preview=False, model="scottish_fold", weight_kg=1.0, export_mode="model_and_lid"
            )
            _assert_valid_binary_stl(self, stl_wide)

            clean_3mf, data_3mf, _ = engraver.engrave_bambu_3mf(
                long_text, model="scottish_fold", weight_kg=4.5
            )
            self.assertEqual(clean_3mf, long_text)
            self.assertTrue(data_3mf.startswith(b"PK\x03\x04"))

    def test_proportional_text_height_and_capped_depth_on_large_urns(self) -> None:
        self.assertEqual(engraver.MAX_DEPTH, 2.0)
        b = self.synth_base
        depths: dict[float, float] = {}
        heights: dict[float, float] = {}
        for sc, exp_depth in ((0.75, 1.00), (1.44, 1.44), (2.14, 2.00), (2.80, 2.00)):
            max_phys_h = min(engraver.CAP_HEIGHT * sc, b.orig_height * sc - 2.0 * engraver.EDGE_MARGIN)
            polys = engraver._text_polygons("Stanley", max_phys_h / sc, max_width=engraver.MAX_FRONT_ARC_RAD * b.r_outer)
            poly_pts = np.vstack(polys) * sc
            heights[sc] = float(poly_pts[:, 1].max() - poly_pts[:, 1].min())

            cutter = engraver.build_cutter("Stanley", b, front_angle=0.0, scale_factor=sc)
            verts = cutter.to_mesh().vert_properties[:, :3] * sc
            mid_band = np.abs(verts[:, 2]) <= 1.0 * sc
            self.assertTrue(np.any(mid_band))
            radii = np.hypot(verts[mid_band, 0], verts[mid_band, 1])
            depths[sc] = float(b.r_outer * sc - radii.min())
            self.assertAlmostEqual(depths[sc], exp_depth, delta=0.08)

        self.assertAlmostEqual(heights[0.75], 7.50, delta=0.1)
        self.assertAlmostEqual(heights[1.44], 14.40, delta=0.1)
        self.assertAlmostEqual(heights[2.14], 21.40, delta=0.15)
        self.assertAlmostEqual(heights[2.14] / heights[0.75], 2.14 / 0.75, delta=0.02)
        self.assertAlmostEqual(heights[1.44] / heights[0.75], 1.44 / 0.75, delta=0.02)

        with mock.patch.object(engraver, "get_base", return_value=b):
            clean_big, data_big, sz_big = engraver.engrave_bambu_3mf("Stanley", model="siamese", weight_kg=65.0)
            self.assertEqual(clean_big, "Stanley")
            self.assertGreater(sz_big["scale"], 2.2)
            self.assertTrue(data_big.startswith(b"PK\x03\x04"))

    def test_topknot_floppy_ear_sculpture_aligns_text_under_snout_even_with_skewed_header(self) -> None:
        for target_deg in (-47.5, 28.0):
            poodle_rec = _build_synthetic_poodle_body_records(face_deg=target_deg)
            _, face_deg, text_rad, front_angle = stl_io.detect_pet_symmetry(
                poodle_rec, r_outer=49.68, header_face_deg=15.9
            )
            self.assertAlmostEqual(face_deg, target_deg, delta=3.0)
            self.assertAlmostEqual(math.degrees(text_rad), target_deg, delta=3.0)
            self.assertAlmostEqual(math.degrees(front_angle), target_deg, delta=3.0)

        synth = self.synth_base
        poodle_rec = _build_synthetic_poodle_body_records(face_deg=-47.5)
        synth.cat_models["__temp_poodle"] = {
            "id": "__temp_poodle",
            "body_records": poodle_rec,
            "disc_records": np.zeros(0, dtype=stl_io.STL_DTYPE),
            "preview_records": poodle_rec[:10],
            "orig_capacity_ml": 221.4,
            "orig_diam_mm": 100.0,
            "orig_height_mm": 145.77,
            "face_azimuth_deg": 15.9,
            "text_azimuth_rad": math.radians(15.9),
            "front_angle": math.radians(15.9),
        }
        try:
            server._backfill_base(synth, engraver)
            refreshed = synth.cat_models["__temp_poodle"]
            self.assertAlmostEqual(refreshed["face_azimuth_deg"], -47.5, delta=3.0)
            self.assertAlmostEqual(math.degrees(refreshed["text_azimuth_rad"]), -47.5, delta=3.0)
            self.assertAlmostEqual(math.degrees(refreshed["front_angle"]), -47.5, delta=3.0)
        finally:
            synth.cat_models.pop("__temp_poodle", None)

    def test_sloped_back_long_snout_dog_aligns_text_under_face_rotation_invariantly(self) -> None:
        lateral_offset = -4.0
        for target_deg in (-179.5, -61.0, 0.0, 37.5, 143.0, 179.5):
            dach_rec = _build_synthetic_dachshund_body_records(
                face_deg=target_deg, lateral_offset_mm=lateral_offset
            )
            _, face_deg, text_rad, front_angle = stl_io.detect_pet_symmetry(
                dach_rec, r_outer=49.68, header_face_deg=target_deg + 45.0
            )
            exp_text_deg = target_deg + math.degrees(math.atan2(lateral_offset, 48.0))
            face_err = (face_deg - target_deg + 180.0) % 360.0 - 180.0
            text_err = (math.degrees(text_rad) - exp_text_deg + 180.0) % 360.0 - 180.0
            self.assertAlmostEqual(face_err, 0.0, delta=2.0)
            self.assertAlmostEqual(text_err, 0.0, delta=2.0)
            self.assertAlmostEqual(math.degrees(front_angle), math.degrees(text_rad), delta=1e-6)

    def test_empty_and_whitespace_text_generates_plain_preview_stl_and_3mf(self) -> None:
        self.assertEqual(engraver.normalise_text(""), "")
        self.assertEqual(engraver.normalise_text("   \t "), "")

        with mock.patch.object(engraver, "get_base", return_value=self.synth_base):
            clean_prev, stl_prev, _ = engraver.engrave("", preview=True, model="scottish_fold", weight_kg=5.0)
            self.assertEqual(clean_prev, "")
            _assert_valid_binary_stl(self, stl_prev)
            self.assertIn(b"Plain", stl_prev[:80])

            clean_full, stl_full, _ = engraver.engrave(
                "   ", preview=False, model="scottish_fold", weight_kg=5.0, export_mode="model_and_lid"
            )
            self.assertEqual(clean_full, "")
            _assert_valid_binary_stl(self, stl_full)
            self.assertIn(b"Plain", stl_full[:80])

            clean_base, stl_base, _ = engraver.engrave(
                "", preview=False, model="base", weight_kg=5.0, export_mode="model_only"
            )
            self.assertEqual(clean_base, "")
            self.assertEqual(_assert_valid_binary_stl(self, stl_base), self.synth_base.n_base_tris)

            clean_3mf, data_3mf, _ = engraver.engrave_bambu_3mf("", model="scottish_fold", weight_kg=5.0)
            self.assertEqual(clean_3mf, "")
            self.assertTrue(data_3mf.startswith(b"PK\x03\x04"))
            with zipfile.ZipFile(io.BytesIO(data_3mf), "r") as zf:
                self.assertIsNone(zf.testzip())
                model_settings = zf.read("Metadata/model_settings.config").decode("utf-8")
            self.assertIn("Scottish_Fold_Urn.stl", model_settings)
            self.assertNotIn("Scottish_Fold_Urn_scottish_fold.stl", model_settings)


class TestEngraverServerAPI(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        TestEngraverMultiModelAndLid.setUpClass()
        cls.addClassCleanup(TestEngraverMultiModelAndLid.tearDownClass)
        # Full STL tests exercise the master edition in an isolated workspace.
        workspace = tempfile.TemporaryDirectory()
        cls.addClassCleanup(workspace.cleanup)
        root = Path(workspace.name)
        (root / "master.key").write_text("fixture", encoding="utf-8")
        manager = server.licensing.LicenseManager(workspace_dir=root)
        patcher = mock.patch.object(server, "_license_mgr", manager)
        patcher.start()
        cls.addClassCleanup(patcher.stop)
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def _req_raw(self, method: str, path: str, raw_body: bytes | None = None, ctype: str = "application/json"):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        try:
            hdrs = {"Content-Type": ctype} if raw_body is not None else {}
            conn.request(method, path, body=raw_body, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, dict(resp.getheaders()), data
        finally:
            conn.close()

    def _req(self, method: str, path: str, body: dict | None = None):
        raw = json.dumps(body).encode("utf-8") if body is not None else None
        return self._req_raw(method, path, raw)

    def test_studio_controls_and_local_assets(self) -> None:
        code, _, html = self._req("GET", "/")
        self.assertEqual(code, 200)
        ids = re.findall(r'id="([^"]+)"', html.decode())
        self.assertEqual(len(ids), len(set(ids)))
        for asset in ("studio.css", "studio.js", "viewer.js", "OrbitControls.js", "three.module.min.js"):
            code, headers, body = self._req("GET", "/" + asset)
            self.assertEqual(code, 200, asset)
            self.assertIn("css" if asset.endswith(".css") else "javascript", headers["Content-Type"])
            if asset == "studio.js":
                refs = re.findall(r'(?:[$]|press)\("([^"]+)"', body.decode())
                self.assertFalse(set(refs) - set(ids))

    def test_studio_mesh_and_layout(self) -> None:
        synth = TestEngraverMultiModelAndLid.synth_base
        with mock.patch.object(engraver, "get_base", return_value=synth):
            for model in ("base", "cat"):
                for include in (True, False):
                    code, headers, response = self._req("POST", "/api/studio", {
                        "model": model, "text": "" if include else "Charlie", "includeBody": include,
                    })
                    self.assertEqual(code, 200)
                    meta = json.loads(headers["X-Studio"])
                    self.assertEqual(4 * sum(meta["lengths"]), len(gzip.decompress(response)))
                    self.assertEqual(meta["plate"], 256)
                    self.assertEqual(meta["lengths"][1] > 0, model == "cat" and include)
                    self.assertGreater(meta["lengths"][0], 0)
                    self.assertGreater(meta["lengths"][3], 0)
            self.assertEqual(self._req("POST", "/api/studio", {"font": "../file"})[0], 400)

    def test_status_preview_and_three_download_modes(self) -> None:
        synth = TestEngraverMultiModelAndLid.synth_base
        with mock.patch.object(engraver, "_base", synth), mock.patch.object(
            engraver, "get_base", return_value=synth
        ), mock.patch.object(server, "_current_engraver", return_value=engraver):
            code, _, html_body = self._req("GET", "/")
            self.assertEqual(code, 200)
            self.assertIn(b"Pet Urn Studio", html_body)

            code, _, _ = self._req("GET", "/nonexistent")
            self.assertEqual(code, 404)

            code, _, body = self._req("GET", "/api/status?t=1")
            self.assertEqual(code, 200)
            st = json.loads(body)
            self.assertTrue(st["ready"])
            self.assertEqual(st["maxChars"], 30)
            self.assertTrue(st["hasCat"])
            self.assertTrue(st["hasScottishFold"])
            self.assertTrue(any("Scottish Fold Cat Urn" in m["label"] for m in st["models"]))
            self.assertTrue(st["hasLid"])
            self.assertEqual(
                [m["id"] for m in st["models"]],
                ["cat", "scottish_fold", "siberian", "sphynx", "bengal", "siamese", "norwegian", "maine_coon", "base"],
            )

            code, hdrs, stl_prev = self._req(
                "POST", "/api/preview", {"text": "Olive", "model": "scottish_fold", "weightKg": 5.5}
            )
            self.assertEqual(code, 200)
            self.assertEqual(hdrs.get("X-Model"), "scottish_fold")
            self.assertIn("X-Lid-Diam-Mm", hdrs)
            _assert_valid_binary_stl(self, stl_prev)

            code, _, stl_long = self._req(
                "POST",
                "/api/preview",
                {"text": "Forever In Our Hearts Charlie!", "model": "scottish_fold", "weightKg": 2.0},
            )
            self.assertEqual(code, 200)
            _assert_valid_binary_stl(self, stl_long)

            for mode in ("model_and_lid", "model_only", "lid_only"):
                code, hdrs, stl_dl = self._req(
                    "POST",
                    "/api/engrave",
                    {"text": "Olive" if mode != "lid_only" else "", "model": "scottish_fold", "weightKg": 5.5, "exportMode": mode},
                )
                self.assertEqual(code, 200)
                self.assertEqual(hdrs.get("X-Export-Mode"), mode)
                self.assertIn("Scottish_Fold_Urn", hdrs.get("X-Filename", ""))
                _assert_valid_binary_stl(self, stl_dl)

            code, hdrs, _ = self._req(
                "POST", "/api/engrave", {"text": "Lid", "model": "scottish_fold", "weightKg": 5.5, "exportMode": "lid_only"}
            )
            self.assertEqual(code, 200)
            self.assertEqual(hdrs.get("X-Filename"), "Scottish_Fold_Urn_Lid_Lid_5.5kg.stl")

            code, hdrs, _ = self._req(
                "POST", "/api/engrave", {"text": "a/b:c", "model": "scottish_fold", "weightKg": 5.5, "exportMode": "model_only"}
            )
            self.assertEqual(code, 200)
            self.assertEqual(hdrs.get("X-Filename"), "Scottish_Fold_Urn_a_b_c_5.5kg.stl")

    def test_invalid_payloads_return_400(self) -> None:
        synth = TestEngraverMultiModelAndLid.synth_base
        with mock.patch.object(engraver, "_base", synth), mock.patch.object(
            engraver, "get_base", return_value=synth
        ), mock.patch.object(server, "_current_engraver", return_value=engraver):
            bad_json_bodies = [
                b"{not-json",
                b"[1, 2, 3]",
                b'{"text": "Olive", "weightKg": NaN}',
                b'{"text": ["Olive"]}',
                b'{"text": "Olive", "weightKg": true}',
                b'{"text": "Olive", "model": "bad_model"}',
            ]
            for raw in bad_json_bodies:
                code, _, data = self._req_raw("POST", "/api/engrave", raw)
                self.assertEqual(code, 400, f"expected 400 for {raw!r}, got {code}: {data!r}")

    def test_hot_discovery_overwrite_and_removal_without_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            base_rec = _build_synthetic_base_records()
            lid_rec = _build_synthetic_lid_records()
            base_placed = stl_io.transform_base_records_to_cat_space(
                base_rec, z_shift=5.80, xy_shift=(128.0, 128.0), scale_factor=1.0
            )

            base_stl = root / "Base with Screw2.stl"
            _write_binary_stl(base_stl, base_rec, "Synthetic Base")
            lid_stl = root / "Scottish_Fold_Lid.stl"
            _write_binary_stl(lid_stl, lid_rec, "LIDv1|scale=1.0000|clr=0.00|breed=Scottish_Fold")
            sf_body = _build_synthetic_cat_body_records(face_deg=-40.9)
            sf_stl = root / "Scottish_Fold_Complete_Blank.stl"
            _write_binary_stl(
                sf_stl,
                np.concatenate([sf_body, base_placed]),
                f"BLANKv1|cap_ml=507.7|face_deg=-40.9|body_tris={len(sf_body)}|base_tris={len(base_placed)}",
            )

            live_base = engraver.Base(
                base_stl, root / "Domestic_Shorthair_Complete_Blank.stl", sf_stl, lid_stl,
                max_cached_breeds=1, auto_discover=True,
            )
            with mock.patch.object(engraver, "_base", live_base), mock.patch.object(
                engraver, "get_base", return_value=live_base
            ), mock.patch.object(server, "_current_engraver", return_value=engraver):
                code, hdrs, body0 = self._req("GET", "/api/status")
                self.assertEqual(code, 200)
                self.assertEqual(hdrs.get("Cache-Control"), "no-store")
                st0 = json.loads(body0)
                self.assertEqual([m["id"] for m in st0["models"]], ["scottish_fold", "base"])

                # Simulate clicking "Send to Customizer" for Dachshund while server is already running
                dach_body = _build_synthetic_cat_body_records(face_deg=-58.2)
                dach_stl = root / "Dachshund_Complete_Blank.stl"
                dach_lid = root / "Dachshund_Lid.stl"
                _write_binary_stl(
                    dach_stl,
                    np.concatenate([dach_body, base_placed]),
                    f"BLANKv1|cap_ml=152.4|face_deg=-58.2|body_tris={len(dach_body)}|base_tris={len(base_placed)}",
                )
                _write_binary_stl(dach_lid, _build_synthetic_lid_records(radius=33.0, height=8.78, segments=28), "LIDv1")

                code, _, body1 = self._req("GET", "/api/status")
                st1 = json.loads(body1)
                by_id = {m["id"]: m for m in st1["models"]}
                self.assertIn("dachshund", by_id)
                self.assertEqual(by_id["dachshund"]["label"], "Dachshund Dog Urn (Complete)")
                self.assertAlmostEqual(by_id["dachshund"]["origCapacityMl"], 152.4, places=1)
                self.assertAlmostEqual(by_id["dachshund"]["lidOrigDiamMm"], 66.0, delta=0.2)
                self.assertIn("dachshund", st1["loadedBreeds"])

                # Preview and full download on the hot-discovered Dachshund model
                code, p_hdrs, stl_prev = self._req(
                    "POST", "/api/preview", {"text": "Loki", "model": "dachshund", "weightKg": 4.5}
                )
                self.assertEqual(code, 200)
                self.assertEqual(p_hdrs.get("X-Model"), "dachshund")
                _assert_valid_binary_stl(self, stl_prev)

                code, dl_hdrs, stl_dl = self._req(
                    "POST", "/api/engrave",
                    {"text": "Loki", "model": "dachshund", "weightKg": 4.5, "exportMode": "model_and_lid"},
                )
                self.assertEqual(code, 200)
                self.assertEqual(dl_hdrs.get("X-Filename"), "Dachshund_Urn_With_Lid_Loki_4.5kg.stl")
                _assert_valid_binary_stl(self, stl_dl)

                # Overwrite Dachshund_Complete_Blank.stl with new capacity (188.0 mL) -> cache invalidates immediately
                _write_binary_stl(
                    dach_stl,
                    np.concatenate([dach_body, base_placed, dach_body[:2]]),
                    f"BLANKv1|cap_ml=188.0|face_deg=-58.2|body_tris={len(dach_body) + 2}|base_tris={len(base_placed)}",
                )
                code, _, body2 = self._req("GET", "/api/status")
                st2 = json.loads(body2)
                by_id2 = {m["id"]: m for m in st2["models"]}
                self.assertAlmostEqual(by_id2["dachshund"]["origCapacityMl"], 188.0, places=1)

                # Concurrent status + preview stress under simultaneous file writes
                errors: list[Exception] = []

                def _worker(tid: int) -> None:
                    try:
                        for i in range(10):
                            if tid % 2 == 0 or i % 3 != 0:
                                sc, _, sb = self._req("GET", "/api/status")
                                self.assertEqual(sc, 200)
                                self.assertIn("models", json.loads(sb))
                            else:
                                pc, _, pb = self._req(
                                    "POST", "/api/preview",
                                    {"text": "Loki", "model": "scottish_fold", "weightKg": 4.5},
                                )
                                self.assertEqual(pc, 200)
                                _assert_valid_binary_stl(self, pb)
                    except Exception as exc:  # pragma: no cover
                        errors.append(exc)

                threads = [threading.Thread(target=_worker, args=(i,)) for i in range(6)]
                for th in threads:
                    th.start()
                for cap_val in (165.0, 172.5, 188.0):
                    _write_binary_stl(
                        dach_stl,
                        np.concatenate([dach_body, base_placed, dach_body[:2]]),
                        f"BLANKv1|cap_ml={cap_val}|face_deg=-58.2|body_tris={len(dach_body) + 2}|base_tris={len(base_placed)}",
                    )
                for th in threads:
                    th.join()
                self.assertEqual(errors, [])

                # Verify hot-discovered Dachshund includes typicalWeightKg (9.5 kg) and catalog typical weights
                self.assertAlmostEqual(by_id["dachshund"]["typicalWeightKg"], 9.5)
                self.assertAlmostEqual(by_id["scottish_fold"]["typicalWeightKg"], 4.5)

                # Remove file -> disappears cleanly from catalog
                dach_stl.unlink()
                code, _, body3 = self._req("GET", "/api/status")
                st3 = json.loads(body3)
                self.assertNotIn("dachshund", {m["id"] for m in st3["models"]})

    def test_lid_flipped_for_printing_and_weight_range_and_ui_controls(self) -> None:
        # Build asymmetric lid like `Bolt Flat (fixed).stl`: handle pocket faces DOWN at Z=0..6, flat face at Z=8.78
        outer = m3d.Manifold.cylinder(8.78, 32.3, 32.3, circular_segments=32)
        pocket = m3d.Manifold.cylinder(6.0, 22.0, 22.0, circular_segments=24).translate([0.0, 0.0, -0.1])
        asym_lid = (outer - pocket).translate([128.0, 128.0, 0.0])
        with tempfile.TemporaryDirectory() as tmpdir:
            lid_p = Path(tmpdir) / "Asym_Lid.stl"
            _write_binary_stl(lid_p, stl_io.manifold_to_records(asym_lid), "Asym Lid")
            loaded = TestEngraverMultiModelAndLid.synth_base._load_lid(lid_p)
        rec = loaded["records"]
        z_centers = rec["v"][:, :, 2].mean(axis=1)
        nz = rec["n"][:, 2]
        # After 180-deg print flip: solid flat base sits at Z=0 (nz < -0.9), open pocket sits at Z=8.78!
        flat_bottom_tris = int(((z_centers < 0.05) & (nz < -0.9)).sum())
        pocket_floor_up = int(((np.abs(z_centers - 2.78) < 0.2) & (nz > 0.9)).sum())
        self.assertGreater(flat_bottom_tris, 20)
        self.assertGreater(pocket_floor_up, 10)
        self.assertAlmostEqual(float(rec["v"][:, :, 2].min()), 0.0, places=4)

        # Verify 1.0 - 75.0 kg weight bounds and typical weight lookups
        self.assertAlmostEqual(engraver.sizing_for_weight(1.0, 455.7)["capacityMl"], 44.0)
        self.assertAlmostEqual(engraver.sizing_for_weight(75.0, 455.7)["capacityMl"], 3300.0)
        self.assertAlmostEqual(engraver.lookup_typical_weight_kg("rottweiler"), 48.0)
        self.assertAlmostEqual(engraver.lookup_typical_weight_kg("poodle"), 23.0)
        html_text = (engraver.WORKSPACE_DIR / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="weightInput"', html_text)
        self.assertIn('id="modelDropdownBtn"', html_text)
        self.assertIn('id="modelContextMenu"', html_text)
        self.assertIn('id="confirmDeleteModal"', html_text)
        self.assertIn('id="categoryTabs"', html_text)
        self.assertIn('id="modelSearchInput"', html_text)

    def test_delete_model_api_master_only_and_security_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            base_rec = _build_synthetic_base_records()
            lid_rec = _build_synthetic_lid_records()
            base_placed = stl_io.transform_base_records_to_cat_space(
                base_rec, z_shift=5.80, xy_shift=(128.0, 128.0), scale_factor=1.0
            )

            base_stl = root / "Base with Screw2.stl"
            _write_binary_stl(base_stl, base_rec, "Synthetic Base")
            sf_lid = root / "Scottish_Fold_Lid.stl"
            _write_binary_stl(sf_lid, lid_rec, "LIDv1|scale=1.0000|clr=0.00|breed=Scottish_Fold")
            sf_body = _build_synthetic_cat_body_records(face_deg=-40.9)
            sf_stl = root / "Scottish_Fold_Complete_Blank.stl"
            _write_binary_stl(
                sf_stl,
                np.concatenate([sf_body, base_placed]),
                f"BLANKv1|cap_ml=507.7|face_deg=-40.9|body_tris={len(sf_body)}|base_tris={len(base_placed)}",
            )
            dach_body = _build_synthetic_cat_body_records(face_deg=-58.2)
            dach_stl = root / "Dachshund_Complete_Blank.stl"
            dach_lid = root / "Dachshund_Lid.stl"
            _write_binary_stl(
                dach_stl,
                np.concatenate([dach_body, base_placed]),
                f"BLANKv1|cap_ml=152.4|face_deg=-58.2|body_tris={len(dach_body)}|base_tris={len(base_placed)}",
            )
            _write_binary_stl(dach_lid, _build_synthetic_lid_records(radius=33.0, height=8.78, segments=28), "LIDv1")

            live_base = engraver.Base(
                base_stl, root / "Domestic_Shorthair_Complete_Blank.stl", sf_stl, sf_lid,
                max_cached_breeds=1, auto_discover=True,
            )
            master_key = root / "master.key"
            master_key.write_text("test-master-secret", encoding="utf-8")
            lic_master = licensing.LicenseManager(workspace_dir=root, master_key_path=master_key)
            lic_licensee_host = licensing.LicenseManager(workspace_dir=root, master_key_path=root / "missing.key")

            with mock.patch.object(engraver, "_base", live_base), mock.patch.object(
                engraver, "get_base", return_value=live_base
            ), mock.patch.object(server, "_current_engraver", return_value=engraver):
                # 1. Non-master host is blocked (403)
                with mock.patch.object(server, "_license_mgr", lic_licensee_host):
                    code, _, _ = self._req("POST", "/api/models/delete", {"model": "dachshund"})
                    self.assertEqual(code, 403)
                    self.assertTrue(dach_stl.exists())
                    self.assertTrue(dach_lid.exists())

                # 2. Master host in licensee mode is blocked (403)
                lic_master.set_mode("licensee")
                with mock.patch.object(server, "_license_mgr", lic_master):
                    code, _, _ = self._req("POST", "/api/models/delete", {"model": "dachshund"})
                    self.assertEqual(code, 403)
                    self.assertTrue(dach_stl.exists())

                    # Switch to master mode for remaining checks
                    lic_master.set_mode("master")

                    # 3. Cross-origin CSRF blocked (403)
                    conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
                    conn.request(
                        "POST",
                        "/api/models/delete",
                        body=json.dumps({"model": "dachshund"}).encode("utf-8"),
                        headers={"Content-Type": "application/json", "Origin": "https://evil.example"},
                    )
                    csrf_resp = conn.getresponse()
                    csrf_resp.read()
                    conn.close()
                    self.assertEqual(csrf_resp.status, 403)
                    self.assertTrue(dach_stl.exists())

                    # 4. Built-in "base" cannot be removed (400)
                    code, _, _ = self._req("POST", "/api/models/delete", {"model": "base"})
                    self.assertEqual(code, 400)
                    self.assertTrue(base_stl.exists())

                    # 5. Path traversal / unknown model ID rejected (404)
                    code, _, _ = self._req("POST", "/api/models/delete", {"model": "../../Base with Screw2"})
                    self.assertEqual(code, 404)
                    self.assertTrue(base_stl.exists())

                    # 6. Deleting Dachshund in Master mode removes both Blank and dedicated Lid permanently
                    code, hdrs, body = self._req("POST", "/api/models/delete", {"model": "dachshund"})
                    self.assertEqual(code, 200)
                    self.assertEqual(hdrs.get("Cache-Control"), "no-store")
                    res = json.loads(body)
                    self.assertEqual(res["removedModel"], "dachshund")
                    self.assertFalse(res["keptSharedDefaultLid"])
                    self.assertFalse(dach_stl.exists())
                    self.assertFalse(dach_lid.exists())
                    self.assertNotIn("dachshund", {m["id"] for m in res["models"]})

                    # 7. Deleting Scottish Fold removes Blank but preserves shared default lid (Scottish_Fold_Lid.stl)
                    code, _, body2 = self._req("POST", "/api/models/delete", {"model": "scottish_fold"})
                    self.assertEqual(code, 200)
                    res2 = json.loads(body2)
                    self.assertEqual(res2["removedModel"], "scottish_fold")
                    self.assertTrue(res2["keptSharedDefaultLid"])
                    self.assertFalse(sf_stl.exists())
                    self.assertTrue(sf_lid.exists())
                    self.assertEqual([m["id"] for m in res2["models"]], ["base"])

    def test_catalog_categories_and_variant_classification(self) -> None:
        self.assertEqual(catalog.classify_model_category("base"), "base")
        for cat_slug in ("cat", "scottish_fold", "maine_coon", "persian", "longhair", "longhair_no_base"):
            self.assertEqual(catalog.classify_model_category(cat_slug), "cat", cat_slug)
        for dog_slug in ("french_bulldog", "poodle", "labrador", "dachshund", "poodle_v2"):
            self.assertEqual(catalog.classify_model_category(dog_slug), "dog", dog_slug)
        for other_slug in ("rabbit", "guinea_pig"):
            self.assertEqual(catalog.classify_model_category(other_slug), "other", other_slug)

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            base_rec = _build_synthetic_base_records()
            lid_rec = _build_synthetic_lid_records()
            base_placed = stl_io.transform_base_records_to_cat_space(
                base_rec, z_shift=5.80, xy_shift=(128.0, 128.0), scale_factor=1.0
            )
            base_stl = root / "Base with Screw2.stl"
            _write_binary_stl(base_stl, base_rec, "Synthetic Base")
            sf_lid = root / "Scottish_Fold_Lid.stl"
            _write_binary_stl(sf_lid, lid_rec, "LIDv1")
            sf_body = _build_synthetic_cat_body_records(face_deg=-40.9)
            sf_stl = root / "Scottish_Fold_Complete_Blank.stl"
            _write_binary_stl(sf_stl, np.concatenate([sf_body, base_placed]), "BLANKv1|cap_ml=507.7")
            for name in ("Dachshund", "Rabbit"):
                _write_binary_stl(
                    root / f"{name}_Complete_Blank.stl",
                    np.concatenate([sf_body, base_placed]),
                    "BLANKv1|cap_ml=200.0",
                )
            live_base = engraver.Base(
                base_stl, root / "Domestic_Shorthair_Complete_Blank.stl", sf_stl, sf_lid,
                max_cached_breeds=1, auto_discover=True,
            )
            with mock.patch.object(engraver, "_base", live_base), mock.patch.object(
                engraver, "get_base", return_value=live_base
            ), mock.patch.object(server, "_current_engraver", return_value=engraver):
                code, _, body = self._req("GET", "/api/status")
                self.assertEqual(code, 200)
                st = json.loads(body)
                by_id = {m["id"]: m for m in st["models"]}
                self.assertEqual(by_id["scottish_fold"]["category"], "cat")
                self.assertEqual(by_id["dachshund"]["category"], "dog")
                self.assertEqual(by_id["rabbit"]["category"], "other")
                self.assertEqual(by_id["base"]["category"], "base")

    def test_hot_patch_enables_delete_on_legacy_server_handler(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            base_rec = _build_synthetic_base_records()
            lid_rec = _build_synthetic_lid_records()
            base_placed = stl_io.transform_base_records_to_cat_space(
                base_rec, z_shift=5.80, xy_shift=(128.0, 128.0), scale_factor=1.0
            )
            base_stl = root / "Base with Screw2.stl"
            _write_binary_stl(base_stl, base_rec, "Synthetic Base")
            sf_lid = root / "Scottish_Fold_Lid.stl"
            _write_binary_stl(sf_lid, lid_rec, "LIDv1")
            sf_body = _build_synthetic_cat_body_records(face_deg=-40.9)
            sf_stl = root / "Scottish_Fold_Complete_Blank.stl"
            _write_binary_stl(sf_stl, np.concatenate([sf_body, base_placed]), "BLANKv1|cap_ml=507.7")
            dach_stl = root / "Dachshund_Complete_Blank.stl"
            dach_lid = root / "Dachshund_Lid.stl"
            _write_binary_stl(dach_stl, np.concatenate([sf_body, base_placed]), "BLANKv1|cap_ml=152.4")
            _write_binary_stl(dach_lid, lid_rec, "LIDv1")

            live_base = engraver.Base(
                base_stl, root / "Domestic_Shorthair_Complete_Blank.stl", sf_stl, sf_lid,
                max_cached_breeds=1, auto_discover=True,
            )
            master_key = root / "master.key"
            master_key.write_text("secret", encoding="utf-8")
            lic = licensing.LicenseManager(workspace_dir=root, master_key_path=master_key)

            class LegacyHandler(server.Handler):
                _supports_model_delete_native = False

                def do_POST(self) -> None:
                    self._error(404, "Not found")

            fake_mod = types.SimpleNamespace(
                Handler=LegacyHandler,
                _is_valid_local_host=server._is_valid_local_host,
                _is_trusted_local_origin=server._is_trusted_local_origin,
                _read_json_object=server._read_json_object,
                _current_engraver=lambda: engraver,
                _license_mgr=lic,
                _record_server_error=server._record_server_error,
            )
            catalog._hot_patch_running_server([fake_mod])
            first_orig = LegacyHandler._orig_unpatched_do_post
            catalog._hot_patch_running_server([fake_mod])
            self.assertIs(LegacyHandler._orig_unpatched_do_post, first_orig)

            httpd = ThreadingHTTPServer(("127.0.0.1", 0), LegacyHandler)
            port = httpd.server_address[1]
            th = threading.Thread(target=httpd.serve_forever, daemon=True)
            th.start()
            try:
                with mock.patch.object(engraver, "_base", live_base), mock.patch.object(
                    engraver, "get_base", return_value=live_base
                ):
                    def _post(path: str, payload: dict, extra_hdrs: dict | None = None):
                        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
                        hdrs = {"Content-Type": "application/json", **(extra_hdrs or {})}
                        conn.request("POST", path, body=json.dumps(payload).encode("utf-8"), headers=hdrs)
                        resp = conn.getresponse()
                        data = resp.read()
                        conn.close()
                        return resp.status, data

                    lic.set_mode("licensee")
                    code, _ = _post("/api/models/delete", {"model": "dachshund"})
                    self.assertEqual(code, 403)
                    self.assertTrue(dach_stl.exists())

                    lic.set_mode("master")
                    code, _ = _post("/api/models/delete", {"model": "dachshund"}, {"Origin": "https://evil.example"})
                    self.assertEqual(code, 403)
                    self.assertTrue(dach_stl.exists())

                    code, raw = _post("/api/models/delete", {"model": "dachshund"})
                    self.assertEqual(code, 200)
                    res = json.loads(raw)
                    self.assertEqual(res["removedModel"], "dachshund")
                    self.assertFalse(dach_stl.exists())
                    self.assertFalse(dach_lid.exists())
                    self.assertNotIn("dachshund", {m["id"] for m in res["models"]})
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_empty_text_preview_and_download_api_filenames(self) -> None:
        synth = TestEngraverMultiModelAndLid.synth_base
        with mock.patch.object(engraver, "_base", synth), mock.patch.object(
            engraver, "get_base", return_value=synth
        ), mock.patch.object(server, "_current_engraver", return_value=engraver):
            code, hdrs, stl_prev = self._req(
                "POST", "/api/preview", {"text": "", "model": "scottish_fold", "weightKg": 5.5}
            )
            self.assertEqual(code, 200)
            self.assertEqual(hdrs.get("X-Text"), "")
            _assert_valid_binary_stl(self, stl_prev)

            code, hdrs, data_3mf = self._req(
                "POST",
                "/api/engrave",
                {"text": "", "model": "scottish_fold", "weightKg": 5.5, "exportMode": "model_and_lid", "exportFormat": "3mf"},
            )
            self.assertEqual(code, 200)
            self.assertEqual(hdrs.get("X-Text"), "")
            self.assertEqual(hdrs.get("X-Filename"), "Scottish_Fold_Urn_With_Lid_5.5kg.3mf")
            with zipfile.ZipFile(io.BytesIO(data_3mf), "r") as zf:
                self.assertIsNone(zf.testzip())

            code, hdrs, stl_only = self._req(
                "POST",
                "/api/engrave",
                {"text": "   ", "model": "scottish_fold", "weightKg": 5.5, "exportMode": "model_only", "exportFormat": "stl"},
            )
            self.assertEqual(code, 200)
            self.assertEqual(hdrs.get("X-Filename"), "Scottish_Fold_Urn_5.5kg.stl")
            _assert_valid_binary_stl(self, stl_only)

        html_text = (engraver.WORKSPACE_DIR / "index.html").read_text(encoding="utf-8")
        self.assertNotIn("Please enter some text.", html_text)
        self.assertIn('<label for="text">Engraving text</label>', html_text)


if __name__ == "__main__":
    unittest.main()
