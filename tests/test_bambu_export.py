"""TDD unit tests for ready-to-print Bambu Studio `.3mf` export (`bambu_export.py`)."""
from __future__ import annotations

import io
import json
import sys
import unittest
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import manifold3d as m3d
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import bambu_export
import stl_io


def _make_synthetic_parts():
    base_prof = np.array([
        [29.78, -5.80],
        [49.68, -5.80],
        [49.68, 4.70],
        [48.38, 6.00],
        [29.92, 6.00],
        [29.78, 5.86],
    ])
    base_man = m3d.Manifold.revolve(m3d.CrossSection([base_prof], m3d.FillRule.NonZero), 40)
    base_rec = stl_io.manifold_to_records(base_man)

    body_man = m3d.Manifold.cylinder(height=80.0, radius_low=40.0, radius_high=28.0, circular_segments=24).translate(
        [128.0, 128.0, 10.0]
    )
    body_rec = stl_io.manifold_to_records(body_man)
    disc_rec = np.zeros(0, dtype=stl_io.STL_DTYPE)

    # Flipped lid (handle protruding upwards at Z = 6.0..8.78)
    lid_disc = m3d.Manifold.cylinder(height=6.0, radius_low=32.3, radius_high=32.3, circular_segments=24)
    lid_handle = m3d.Manifold.cube([28.0, 6.0, 2.78]).translate([-14.0, -3.0, 6.0])
    lid_rec = stl_io.manifold_to_records((lid_disc + lid_handle).translate([128.0, 128.0, 0.0]))
    return base_rec, body_rec, disc_rec, lid_rec


class TestBambuExport(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.base_rec, cls.body_rec, cls.disc_rec, cls.lid_rec = _make_synthetic_parts()

    def test_plate_layout_collision_free_across_small_dachshund_and_giant(self) -> None:
        # 4.5 kg small urn: side-by-side on Plate 1
        l1 = bambu_export.compute_plate_layout(100.0, 110.0, 64.6, 64.6)
        self.assertEqual(l1["plate_count"], 1)
        dist1 = float(np.hypot(l1["urn_xy"][0] - l1["lid_xy"][0], l1["urn_xy"][1] - l1["lid_xy"][1]))
        self.assertGreaterEqual(dist1, 50.0 + 32.3 + 9.9)

        # 9.5 kg Dachshund (~1.44x): diagonal on Plate 1 without boundary overhang or collision
        l2 = bambu_export.compute_plate_layout(145.0, 165.0, 93.0, 93.0)
        self.assertEqual(l2["plate_count"], 1)
        for (x, y), hw, hd in [(l2["urn_xy"], 72.5, 82.5), (l2["lid_xy"], 46.5, 46.5)]:
            self.assertGreaterEqual(x - hw, 9.5)
            self.assertLessEqual(x + hw, 246.5)
            self.assertGreaterEqual(y - hd, 9.5)
            self.assertLessEqual(y + hd, 246.5)
        dist2 = float(np.hypot(l2["urn_xy"][0] - l2["lid_xy"][0], l2["urn_xy"][1] - l2["lid_xy"][1]))
        self.assertGreaterEqual(dist2, 72.5 + 46.5 + 4.0)

        # 60 kg Giant breed: split cleanly onto 2 plates
        l3 = bambu_export.compute_plate_layout(220.0, 220.0, 140.0, 140.0)
        self.assertEqual(l3["plate_count"], 2)
        self.assertEqual(l3["urn_xy"], (128.0, 128.0))
        self.assertGreater(l3["lid_xy"][0], 256.0)

    def test_assemble_bambu_3mf_structure_settings_and_upright_lid(self) -> None:
        data = bambu_export.assemble_bambu_3mf(
            model_id="dachshund",
            urn_prefix="Dachshund",
            clean_text="Buddy",
            scale_factor=1.44,
            base_rec=self.base_rec,
            base_z_shift=5.80,
            cat_body_rec=self.body_rec,
            cat_disc_rec=self.disc_rec,
            text_azimuth_rad=-1.015,
            lid_rec=self.lid_rec,
            lid_center_xy=(128.0, 128.0),
        )
        self.assertTrue(data.startswith(b"PK\x03\x04"))
        with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
            names = set(zf.namelist())
            for req in (
                "[Content_Types].xml",
                "_rels/.rels",
                "3D/3dmodel.model",
                "3D/_rels/3dmodel.model.rels",
                "3D/Objects/object_11.model",
                "3D/Objects/object_12.model",
                "Metadata/model_settings.config",
                "Metadata/project_settings.config",
                "Metadata/plate_1.json",
            ):
                self.assertIn(req, names)

            proj = json.loads(zf.read("Metadata/project_settings.config").decode("utf-8"))
            self.assertEqual(proj["enable_support"], "1")
            self.assertEqual(proj["support_type"], "tree(auto)")
            self.assertEqual(proj["support_threshold_angle"], "15")
            self.assertEqual(proj["support_on_build_plate_only"], "1")
            self.assertEqual(proj["support_critical_regions_only"], "1")
            self.assertEqual(proj["support_remove_small_overhang"], "1")
            diff_str = proj["different_settings_to_system"][0]
            for key in (
                "enable_support",
                "support_on_build_plate_only",
                "support_critical_regions_only",
                "support_type",
                "support_threshold_angle",
            ):
                self.assertIn(key, diff_str)

            # Verify upright Lid transform (diagonal rotation must remain +1, not -1)
            root_3d = ET.fromstring(zf.read("3D/3dmodel.model"))
            ns = {"m": "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"}
            items = {el.attrib["objectid"]: el.attrib["transform"] for el in root_3d.findall(".//m:build/m:item", ns)}
            lid_mat = [float(x) for x in items["2"].split()]
            self.assertAlmostEqual(lid_mat[0], 1.0, places=4)
            self.assertAlmostEqual(lid_mat[4], 1.0, places=4)
            self.assertAlmostEqual(lid_mat[8], 1.0, places=4)

            # Verify object_11 lid handle remains at top (+Z in model coordinates)
            obj11 = ET.fromstring(zf.read("3D/Objects/object_11.model"))
            zs = [float(v.attrib["z"]) for v in obj11.findall(".//{http://schemas.microsoft.com/3dmanufacturing/core/2015/02}vertex")]
            z_span = max(zs) - min(zs)
            self.assertAlmostEqual(z_span, 8.78 * 1.44, delta=0.25)

            # Verify Lid per-object support override is disabled
            mset = ET.fromstring(zf.read("Metadata/model_settings.config"))
            obj2 = next(o for o in mset.findall("object") if o.attrib["id"] == "2")
            metas = {m.attrib["key"]: m.attrib["value"] for m in obj2.findall("metadata") if "key" in m.attrib}
            self.assertEqual(metas.get("enable_support"), "0")

    def test_body_dedup_cache_distinguishes_breeds_across_same_len_or_eviction(self) -> None:
        tall_body = stl_io.manifold_to_records(
            m3d.Manifold.cylinder(height=120.0, radius_low=35.0, radius_high=20.0, circular_segments=24).translate(
                [128.0, 128.0, 10.0]
            )
        )
        v1, t1 = bambu_export._get_or_dedup_unscaled_body("dachshund", self.body_rec, self.disc_rec)
        v2, t2 = bambu_export._get_or_dedup_unscaled_body("bengal", tall_body, self.disc_rec)
        self.assertGreater(float(v2[:, 2].max()), float(v1[:, 2].max()) + 10.0)
        self.assertGreater(len(t1), 0)
        self.assertGreater(len(t2), 0)

    def test_chunked_compression_and_preflight_pipeline_verification(self) -> None:
        import tempfile
        from unittest import mock
        import engraver

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            base_stl = root / "Base with Screw2.stl"
            dach_stl = root / "Dachshund_Complete_Blank.stl"
            lid_stl = root / "Dachshund_Lid.stl"
            base_stl.write_bytes(stl_io.records_to_stl_bytes(self.base_rec, "Synthetic Base"))
            base_placed = stl_io.transform_base_records_to_cat_space(self.base_rec, z_shift=5.80, xy_shift=(128.0, 128.0), scale_factor=1.0)
            hdr = f"BLANKv1|cap_ml=139.5|face_deg=-58.2|body_tris={len(self.body_rec)}|base_tris={len(base_placed)}"
            dach_stl.write_bytes(stl_io.records_to_stl_bytes(np.concatenate([self.body_rec, base_placed]), hdr))
            lid_stl.write_bytes(stl_io.records_to_stl_bytes(self.lid_rec, "LIDv1|scale=1.0000|breed=Dachshund"))

            synth_base = engraver.Base(base_stl, dach_stl, dach_stl, lid_stl, auto_discover=True)
            with mock.patch.object(engraver, "_base", synth_base), mock.patch.object(engraver, "get_base", return_value=synth_base):
                bambu_export.preflight_verify_3mf_pipeline(engraver, "dachshund", "Norris 2022-2026", 6.0)
                with mock.patch.object(engraver, "build_cutter", side_effect=AssertionError("build_cutter must not run for empty text")):
                    bambu_export.preflight_verify_3mf_pipeline(engraver, "dachshund", "", 6.0)
                with mock.patch.object(bambu_export, "_write_precompressed_zip_entry", side_effect=AttributeError("_for_archive")):
                    with self.assertRaises(AttributeError):
                        bambu_export.preflight_verify_3mf_pipeline(engraver, "dachshund", "Norris 2022-2026", 6.0)
                    with self.assertRaises(AttributeError):
                        bambu_export.preflight_verify_3mf_pipeline(engraver, "dachshund", "", 6.0)

        with mock.patch.object(bambu_export, "_XML_CHUNK_ROWS", 50):
            data = bambu_export.assemble_bambu_3mf(
                model_id="dachshund",
                urn_prefix="Dachshund",
                clean_text="Norris 2022-2026",
                scale_factor=1.24,
                base_rec=self.base_rec,
                base_z_shift=5.80,
                cat_body_rec=self.body_rec,
                cat_disc_rec=self.disc_rec,
                text_azimuth_rad=-1.015,
                lid_rec=self.lid_rec,
                lid_center_xy=(128.0, 128.0),
            )
        with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
            self.assertIsNone(zf.testzip())
            obj11 = ET.fromstring(zf.read("3D/Objects/object_11.model"))
            obj12 = ET.fromstring(zf.read("3D/Objects/object_12.model"))
            ns = {"m": "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"}
            self.assertGreater(len(obj11.findall(".//m:triangle", ns)), 50)
            self.assertGreater(len(obj12.findall(".//m:triangle", ns)), 100)


if __name__ == "__main__":
    unittest.main()
