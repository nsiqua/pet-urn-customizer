"""Core engraving logic: wraps text around the outer wall of the urn base and cuts it in.

Supports multiple complete urn blanks plus the standalone threaded base and adaptive screw lids:
- "cat":           Domestic_Shorthair_Complete_Blank.stl (Domestic Shorthair urn + Domestic_Shorthair_Lid.stl)
- "scottish_fold": Scottish_Fold_Complete_Blank.stl (Scottish Fold urn + Scottish_Fold_Lid.stl)
- "siberian":      Siberian_Complete_Blank.stl (Siberian urn + Siberian_Lid.stl)
- "sphynx":        Sphynx_Complete_Blank.stl (Sphynx urn + Sphynx_Lid.stl)
- "bengal":        Bengal_Complete_Blank.stl (Bengal urn + Bengal_Lid.stl)
- "siamese":       Siamese_Complete_Blank.stl (Siamese urn + Siamese_Lid.stl)
- "norwegian":     Norwegian_Complete_Blank.stl (Norwegian urn + Norwegian_Lid.stl)
- "maine_coon":    Maine_Coon_Complete_Blank.stl (Maine Coon urn + Maine_Coon_Lid.stl)
- "base":          Base with Screw2.stl (standalone threaded base ring)

Supports dynamic 3D scaling based on the pet's live weight (kg) with matching adaptive
per-breed lid scaling, keeping the engraved text up to 10 mm tall and
1 mm deep along the surface normal of the scaled urn.

All units are millimetres.
"""
from __future__ import annotations

import gc
import logging
import math
import threading
import time
from collections import OrderedDict
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Any, TypedDict

import manifold3d as m3d
import numpy as np
import trimesh
from fontTools.ttLib import TTFont
from matplotlib.font_manager import FontProperties, findfont
from matplotlib.textpath import TextPath

from stl_io import (
    STL_DTYPE as _STL_DTYPE,
    decimate_for_preview,
    ground_and_place_base,
    manifold_to_records as _manifold_to_records,
    parse_blank_header,
    parts_to_stl_bytes,
    read_cat_body_and_disc,
    read_stl_header,
    read_stl_records,
    records_to_stl_bytes,
    rotate_records_xy,
    safe_filename_part,
    scale_records,
    transform_base_records_to_cat_space,
    translate_xy,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------- settings
WORKSPACE_DIR = Path(__file__).resolve().parent
BASE_STL = WORKSPACE_DIR / "Base with Screw2.stl"
CAT_STL = WORKSPACE_DIR / "Domestic_Shorthair_Complete_Blank.stl"
SCOTTISH_FOLD_STL = WORKSPACE_DIR / "Scottish_Fold_Complete_Blank.stl"
SIBERIAN_STL = WORKSPACE_DIR / "Siberian_Complete_Blank.stl"
SPHYNX_STL = WORKSPACE_DIR / "Sphynx_Complete_Blank.stl"
BENGAL_STL = WORKSPACE_DIR / "Bengal_Complete_Blank.stl"
SIAMESE_STL = WORKSPACE_DIR / "Siamese_Complete_Blank.stl"
NORWEGIAN_STL = WORKSPACE_DIR / "Norwegian_Complete_Blank.stl"
MAINE_COON_STL = WORKSPACE_DIR / "Maine_Coon_Complete_Blank.stl"

LID_STL = WORKSPACE_DIR / "Scottish_Fold_Lid.stl"
CAT_LID_STL = WORKSPACE_DIR / "Domestic_Shorthair_Lid.stl"
SIBERIAN_LID_STL = WORKSPACE_DIR / "Siberian_Lid.stl"
SPHYNX_LID_STL = WORKSPACE_DIR / "Sphynx_Lid.stl"
BENGAL_LID_STL = WORKSPACE_DIR / "Bengal_Lid.stl"
SIAMESE_LID_STL = WORKSPACE_DIR / "Siamese_Lid.stl"
NORWEGIAN_LID_STL = WORKSPACE_DIR / "Norwegian_Lid.stl"
MAINE_COON_LID_STL = WORKSPACE_DIR / "Maine_Coon_Lid.stl"
FONT_FILE = Path(r"C:\Windows\Fonts\arial.ttf")

CAP_HEIGHT = 10.0          # mm, max height of letters (standard capital 'H' height = 10 mm)
DEPTH = 1.0                # mm, cut depth measured along the surface normal
MAX_CHARS = 15
OVERSHOOT = 1.0            # mm the cutter sticks out beyond the wall (clean cut)
EDGE_MARGIN = 0.3          # mm, minimum margin from top/bottom faces of the scaled base
REFINE_LEN = 0.4           # mm, max edge length before wrapping (smooth curvature)
FRONT_ANGLE = 0.0          # radians; 0 = text centred on the +Y side of Base with Screw2.stl

# Weight -> Capacity -> Scale parameters
ORIG_CAPACITY_ML = 467.2   # reference capacity used to scale the standalone base (original DSH blank)
ML_PER_KG = 44.0           # 1 in^3/lb (36.12 mL/kg) + ~20% buffer for ash bag / comfortable fit
ML_PER_FL_OZ = 29.5735     # US fluid ounce
MIN_WEIGHT_KG = 1.5        # ~3.3 lbs
MAX_WEIGHT_KG = 12.0       # ~26.5 lbs
DEFAULT_WEIGHT_KG = 4.5    # ~10 lbs (typical adult Domestic Shorthair cat)

LID_ORIG_DIAM_MM = 64.612
LID_ORIG_HEIGHT_MM = 8.78


class ModelSpec(TypedDict):
    id: str
    label: str
    file_prefix: str
    stl_path: Path
    lid_path: Path
    default_cap_ml: float
    default_diam_mm: float
    default_height_mm: float
    is_breed: bool


class LidData(TypedDict):
    records: np.ndarray
    center_xy: tuple[float, float]
    orig_diam_mm: float
    orig_height_mm: float
    has_real_lid: bool


class SizingInfo(TypedDict):
    weightKg: float
    weightLbs: float
    capacityMl: float
    capacityOz: float
    origCapacityMl: float
    scale: float
    lidDiamMm: float
    lidHeightMm: float


class CatModelData(TypedDict):
    id: str
    body_records: np.ndarray
    disc_records: np.ndarray
    preview_records: np.ndarray
    orig_capacity_ml: float
    orig_diam_mm: float
    orig_height_mm: float
    face_azimuth_deg: float
    text_azimuth_rad: float
    front_angle: float


class CatalogItem(TypedDict):
    id: str
    label: str
    available: bool
    origCapacityMl: float
    origDiamMm: float
    origHeightMm: float
    lidOrigDiamMm: float
    lidOrigHeightMm: float


MODEL_SPECS: MappingProxyType[str, ModelSpec] = MappingProxyType({
    "cat": {
        "id": "cat",
        "label": "Domestic Shorthair Cat Urn (Complete)",
        "file_prefix": "Domestic_Shorthair_Urn",
        "stl_path": CAT_STL,
        "lid_path": CAT_LID_STL,
        "default_cap_ml": 455.7,
        "default_diam_mm": 100.0,
        "default_height_mm": 145.11,
        "is_breed": True,
    },
    "scottish_fold": {
        "id": "scottish_fold",
        "label": "Scottish Fold Cat Urn (Complete)",
        "file_prefix": "Scottish_Fold_Urn",
        "stl_path": SCOTTISH_FOLD_STL,
        "lid_path": LID_STL,
        "default_cap_ml": 507.7,
        "default_diam_mm": 100.0,
        "default_height_mm": 149.48,
        "is_breed": True,
    },
    "siberian": {
        "id": "siberian",
        "label": "Siberian Cat Urn (Complete)",
        "file_prefix": "Siberian_Urn",
        "stl_path": SIBERIAN_STL,
        "lid_path": SIBERIAN_LID_STL,
        "default_cap_ml": 371.5,
        "default_diam_mm": 100.0,
        "default_height_mm": 137.63,
        "is_breed": True,
    },
    "sphynx": {
        "id": "sphynx",
        "label": "Sphynx Cat Urn (Complete)",
        "file_prefix": "Sphynx_Urn",
        "stl_path": SPHYNX_STL,
        "lid_path": SPHYNX_LID_STL,
        "default_cap_ml": 275.2,
        "default_diam_mm": 100.0,
        "default_height_mm": 163.07,
        "is_breed": True,
    },
    "bengal": {
        "id": "bengal",
        "label": "Bengal Cat Urn (Complete)",
        "file_prefix": "Bengal_Urn",
        "stl_path": BENGAL_STL,
        "lid_path": BENGAL_LID_STL,
        "default_cap_ml": 268.7,
        "default_diam_mm": 100.0,
        "default_height_mm": 150.47,
        "is_breed": True,
    },
    "siamese": {
        "id": "siamese",
        "label": "Siamese Cat Urn (Complete)",
        "file_prefix": "Siamese_Urn",
        "stl_path": SIAMESE_STL,
        "lid_path": SIAMESE_LID_STL,
        "default_cap_ml": 249.4,
        "default_diam_mm": 100.0,
        "default_height_mm": 158.65,
        "is_breed": True,
    },
    "norwegian": {
        "id": "norwegian",
        "label": "Norwegian Cat Urn (Complete)",
        "file_prefix": "Norwegian_Urn",
        "stl_path": NORWEGIAN_STL,
        "lid_path": NORWEGIAN_LID_STL,
        "default_cap_ml": 353.4,
        "default_diam_mm": 100.0,
        "default_height_mm": 133.11,
        "is_breed": True,
    },
    "maine_coon": {
        "id": "maine_coon",
        "label": "Maine Coon Cat Urn (Complete)",
        "file_prefix": "Maine_Coon_Urn",
        "stl_path": MAINE_COON_STL,
        "lid_path": MAINE_COON_LID_STL,
        "default_cap_ml": 346.6,
        "default_diam_mm": 100.0,
        "default_height_mm": 151.82,
        "is_breed": True,
    },
    "base": {
        "id": "base",
        "label": "Blank Base Only (with Screw)",
        "file_prefix": "Base",
        "stl_path": BASE_STL,
        "lid_path": LID_STL,
        "default_cap_ml": 467.2,
        "default_diam_mm": 99.36,
        "default_height_mm": 11.80,
        "is_breed": False,
    },
})
BREED_KEYS: tuple[str, ...] = tuple(k for k, spec in MODEL_SPECS.items() if spec["is_breed"])
VALID_EXPORT_MODES = ("model_and_lid", "model_only", "lid_only")


def _load_font_resources(preferred: Path) -> tuple[FontProperties, dict[int, int]]:
    """Resolve the font path (with matplotlib fallback) and read its Unicode cmap cleanly."""
    font_path = preferred if preferred.exists() else Path(findfont(FontProperties(family="Arial")))
    props = FontProperties(fname=str(font_path))
    with TTFont(str(font_path)) as tt:
        cmap = dict(tt["cmap"].getBestCmap() or {})
    return props, cmap


_FONT_PROPS, _CMAP = _load_font_resources(FONT_FILE)
_LOCK = threading.Lock()


class EngraveError(ValueError):
    """Raised for user-input problems (shown to the user)."""


def sizing_for_weight(
    weight_kg: float | None,
    orig_capacity_ml: float = ORIG_CAPACITY_ML,
    lid_orig_diam_mm: float = LID_ORIG_DIAM_MM,
    lid_orig_height_mm: float = LID_ORIG_HEIGHT_MM,
) -> SizingInfo:
    """Compute required capacity, uniform scale factor, and adapted lid size for a pet weight."""
    if weight_kg is None:
        w = DEFAULT_WEIGHT_KG
    elif isinstance(weight_kg, bool):
        raise EngraveError("Invalid cat weight.")
    else:
        try:
            w = float(weight_kg)
        except (TypeError, ValueError):
            raise EngraveError("Invalid cat weight.")
    if not math.isfinite(w) or w < MIN_WEIGHT_KG or w > MAX_WEIGHT_KG:
        raise EngraveError(f"Cat weight must be between {MIN_WEIGHT_KG} kg and {MAX_WEIGHT_KG} kg.")
    if not math.isfinite(float(orig_capacity_ml)):
        raise EngraveError("Invalid model capacity.")
    base_cap = max(float(orig_capacity_ml), 1.0)
    cap_ml = w * ML_PER_KG
    cap_oz = cap_ml / ML_PER_FL_OZ
    scale = float((cap_ml / base_cap) ** (1.0 / 3.0))
    return {
        "weightKg": round(w, 2),
        "weightLbs": round(w * 2.20462, 1),
        "capacityMl": round(cap_ml, 1),
        "capacityOz": round(cap_oz, 1),
        "origCapacityMl": round(base_cap, 1),
        "scale": scale,
        "lidDiamMm": round(float(lid_orig_diam_mm) * scale, 1),
        "lidHeightMm": round(float(lid_orig_height_mm) * scale, 1),
    }


def build_fallback_lid_records() -> np.ndarray:
    """Build a watertight plug proxy matching `Scottish_Fold_Lid.stl` centered at (128, 128)."""
    disc = m3d.Manifold.cylinder(
        height=LID_ORIG_HEIGHT_MM,
        radius_low=LID_ORIG_DIAM_MM * 0.5,
        radius_high=LID_ORIG_DIAM_MM * 0.5,
        circular_segments=64,
    ).translate([128.0, 128.0, 0.0])
    return _manifold_to_records(disc)


# ---------------------------------------------------------------- base, cat & lid models
def _cluster_ear_tips(top: np.ndarray) -> np.ndarray | None:
    """Locate the two highest XY cluster extrema (ear tips) from top vertices."""
    span_xy = top[:, :2].max(axis=0) - top[:, :2].min(axis=0)
    axis = 0 if span_xy[0] >= span_xy[1] else 1
    c = np.array([top[top[:, axis].argmin(), :2], top[top[:, axis].argmax(), :2]])
    lab = np.zeros(len(top), dtype=np.int64)
    for _ in range(30):
        lab = np.argmin(((top[:, None, :2] - c[None]) ** 2).sum(-1), axis=1)
        if np.any(lab == 0) and np.any(lab == 1):
            c = np.array([top[lab == k, :2].mean(0) for k in range(2)])
    if not (np.any(lab == 0) and np.any(lab == 1)):
        return None
    return np.array([top[lab == k][top[lab == k][:, 2].argmax()] for k in range(2)])


class Base:
    """Loads and caches the base ring, screw-cover lids, and breed blank meshes in memory."""

    def __init__(
        self,
        base_path: Path = BASE_STL,
        cat_path: Path = CAT_STL,
        scottish_fold_path: Path = SCOTTISH_FOLD_STL,
        lid_path: Path = LID_STL,
        model_paths: Mapping[str, Path] | None = None,
        lid_paths: Mapping[str, Path] | None = None,
        max_cached_breeds: int | None = None,
    ) -> None:
        t = time.time()
        tm = trimesh.load(str(base_path), process=True)
        verts = np.asarray(tm.vertices, dtype=np.float32)
        faces = np.asarray(tm.faces, dtype=np.uint32)
        self.manifold = m3d.Manifold(m3d.Mesh(vert_properties=verts, tri_verts=faces))
        if self.manifold.status() != m3d.Error.NoError:
            raise RuntimeError(f"Base mesh is not manifold: {self.manifold.status()}")

        self.n_base_tris = len(faces)
        v = verts.astype(np.float64)
        r = np.hypot(v[:, 0], v[:, 1])
        self.r_outer = float(r.max())
        self.z_min, self.z_max = float(v[:, 2].min()), float(v[:, 2].max())
        self.orig_height = self.z_max - self.z_min
        self.cat_z_shift = float(-self.z_min)
        self._outer_profile(v[:, 2], r)
        self.preview = self._preview_shape()
        del tm, verts, faces, v, r
        gc.collect()
        logger.info(
            "[base] loaded %s tris in %.1fs; R=%.3f Z=%.3f..%.3f",
            f"{self.manifold.num_tri():,}", time.time() - t, self.r_outer, self.z_min, self.z_max,
        )

        self._model_lock = threading.Lock()
        self._init_lids(lid_path, lid_paths)
        is_prod = model_paths is None and base_path.resolve() == BASE_STL.resolve()
        self.max_cached_breeds = (1 if max_cached_breeds is None else max_cached_breeds) if is_prod else max_cached_breeds
        eff_models = self._resolve_model_paths(base_path, cat_path, scottish_fold_path, model_paths)
        self._init_cat_models(eff_models)

    def _resolve_model_paths(
        self,
        base_path: Path,
        cat_path: Path,
        scottish_fold_path: Path,
        model_paths: Mapping[str, Path] | None,
    ) -> dict[str, Path]:
        """Resolve which breed blank STL files to load for production vs synthetic fixtures."""
        if model_paths is not None:
            return dict(model_paths)
        if base_path.resolve() == BASE_STL.resolve():
            paths = {k: MODEL_SPECS[k]["stl_path"] for k in BREED_KEYS}
            paths["cat"] = cat_path
            paths["scottish_fold"] = scottish_fold_path
            return paths
        return {"cat": cat_path, "scottish_fold": scottish_fold_path}

    def _init_cat_models(self, model_paths: Mapping[str, Path]) -> None:
        """Index breed STL headers immediately; load heavy meshes eagerly in tests or lazily in prod."""
        self.cat_models: dict[str, CatModelData] = {}
        self._model_paths: dict[str, Path] = {}
        self._breed_lru: OrderedDict[str, None] = OrderedDict()
        self._breed_meta: dict[str, dict[str, float]] = {}
        for key in BREED_KEYS:
            m_path = model_paths.get(key)
            if m_path is None or not m_path.exists() or not m_path.is_file():
                continue
            head, _ = read_stl_header(m_path)
            hdr = parse_blank_header(head[:80])
            spec = MODEL_SPECS[key]
            self._model_paths[key] = m_path
            self._breed_meta[key] = {
                "orig_capacity_ml": float(hdr.get("cap_ml", spec["default_cap_ml"])),
                "orig_diam_mm": spec["default_diam_mm"],
                "orig_height_mm": spec["default_height_mm"],
            }
            if self.max_cached_breeds is None:
                loaded = self._load_cat_model(key, m_path, self.n_base_tris, spec["default_cap_ml"])
                self.cat_models[key] = loaded
                self._breed_lru[key] = None
                self._breed_meta[key] = {
                    "orig_capacity_ml": loaded["orig_capacity_ml"],
                    "orig_diam_mm": loaded["orig_diam_mm"],
                    "orig_height_mm": loaded["orig_height_mm"],
                }
        self.has_cat = "cat" in self._breed_meta
        if "cat" in self.cat_models:
            dsh = self.cat_models["cat"]
            self.cat_body_records = dsh["body_records"]
            self.cat_disc_records = dsh["disc_records"]
            self.cat_preview_records = dsh["preview_records"]
            self.cat_orig_height = dsh["orig_height_mm"]
            self.cat_face_azimuth_deg = dsh["face_azimuth_deg"]
            self.cat_text_azimuth_rad = dsh["text_azimuth_rad"]
            self.cat_front_angle = dsh["front_angle"]

    def get_cat_model(self, key: str) -> CatModelData | None:
        """Return cached breed geometry or load it on demand, evicting older heavy meshes."""
        with self._model_lock:
            if key in self.cat_models:
                self._breed_lru.move_to_end(key)
                return self.cat_models[key]
            m_path = self._model_paths.get(key)
            if m_path is None:
                return None
            if self.max_cached_breeds is not None and len(self._breed_lru) >= max(1, self.max_cached_breeds):
                while len(self._breed_lru) >= max(1, self.max_cached_breeds):
                    old_key, _ = self._breed_lru.popitem(last=False)
                    self.cat_models.pop(old_key, None)
                    logger.info("[cat:%s] evicted from RAM cache", old_key)
                gc.collect()
            loaded = self._load_cat_model(key, m_path, self.n_base_tris, MODEL_SPECS[key]["default_cap_ml"])
            self.cat_models[key] = loaded
            self._breed_lru[key] = None
            self._breed_meta[key] = {
                "orig_capacity_ml": loaded["orig_capacity_ml"],
                "orig_diam_mm": loaded["orig_diam_mm"],
                "orig_height_mm": loaded["orig_height_mm"],
            }
            return loaded

    def _outer_profile(self, z: np.ndarray, r: np.ndarray) -> None:
        """Measure outer wall profile r(z) on a 0.01 mm grid plus slope dr/dz."""
        m = r > self.r_outer - 2.0
        zl = np.round(z[m], 3)
        order = np.argsort(zl, kind="stable")
        zl, rl = zl[order], r[m][order]
        levels, start = np.unique(zl, return_index=True)
        rmax = np.maximum.reduceat(rl, start)
        self.prof_z = np.arange(self.z_min, self.z_max + 1e-9, 0.01)
        self.prof_r = np.interp(self.prof_z, levels, rmax)
        k = np.ones(5) / 5
        smooth = np.convolve(np.pad(self.prof_r, 2, mode="edge"), k, mode="valid")
        self.prof_dr = np.gradient(smooth, self.prof_z)

    def _preview_shape(self) -> m3d.Manifold:
        """Light-weight revolved base proxy for fast browser previews."""
        if getattr(self, "max_cached_breeds", None) is not None and hasattr(self, "_model_paths"):
            prod_paths = {k: MODEL_SPECS[k]["stl_path"] for k in BREED_KEYS}
            if self._model_paths != prod_paths:
                self._init_lids(LID_STL)
                self._init_cat_models(prod_paths)
        zc = self.prof_z[::5].copy()
        zc[-1] = self.z_max
        rmax = self.prof_r[::5].copy()
        rmin = np.full_like(zc, 29.85)
        inner = np.column_stack([rmin, zc])
        outer = np.column_stack([rmax, zc])[::-1]
        profile = m3d.CrossSection([np.vstack([inner, outer])], m3d.FillRule.NonZero)
        return m3d.Manifold.revolve(profile, 360)

    def _load_lid(self, lid_path: Path) -> LidData:
        """Load a screw-cover lid STL or synthesize a geometric proxy when absent."""
        if lid_path.exists() and lid_path.is_file():
            _, rec = read_stl_records(lid_path)
            has_real_lid = True
        else:
            rec = build_fallback_lid_records()
            has_real_lid = False

        lv = rec["v"].reshape(-1, 3).astype(np.float64)
        lmin, lmax = lv.min(axis=0), lv.max(axis=0)
        grounded = rec.copy()
        if abs(lmin[2]) > 1e-6:
            grounded["v"][:, :, 2] -= np.float32(lmin[2])
        return {
            "records": grounded,
            "center_xy": (float((lmin[0] + lmax[0]) * 0.5), float((lmin[1] + lmax[1]) * 0.5)),
            "orig_diam_mm": float(max(lmax[0] - lmin[0], lmax[1] - lmin[1])),
            "orig_height_mm": float(lmax[2] - lmin[2]),
            "has_real_lid": has_real_lid,
        }

    def _init_lids(self, default_lid_path: Path, lid_paths: Mapping[str, Path] | None = None) -> None:
        """Load the default lid and each breed's corresponding lid STL."""
        default_lid = self._load_lid(default_lid_path)
        self.lid_records = default_lid["records"]
        self.lid_center_xy = default_lid["center_xy"]
        self.lid_orig_diam = default_lid["orig_diam_mm"]
        self.lid_orig_height = default_lid["orig_height_mm"]
        self.has_lid = default_lid["has_real_lid"]
        self.lids: dict[str, LidData] = {}
        by_resolved: dict[Path, LidData] = {}
        if default_lid["has_real_lid"]:
            by_resolved[default_lid_path.resolve()] = default_lid
        for key, spec in MODEL_SPECS.items():
            l_path = (lid_paths or {}).get(key, spec["lid_path"])
            resolved = l_path.resolve()
            if l_path.exists() and l_path.is_file():
                if resolved not in by_resolved:
                    by_resolved[resolved] = self._load_lid(l_path)
                self.lids[key] = by_resolved[resolved]
            else:
                self.lids[key] = default_lid
        logger.info(
            "[lid] loaded %d model lid mappings (default=%s tris, real=%s, dia=%.2f x %.2f mm)",
            len(self.lids), f"{len(self.lid_records):,}", self.has_lid, self.lid_orig_diam, self.lid_orig_height,
        )

    def get_lid_for_model(self, model: str) -> LidData:
        """Return the matching `LidData` for `model`, falling back to default lid attributes."""
        lids = getattr(self, "lids", None)
        if isinstance(lids, dict) and model in lids:
            return lids[model]
        return {
            "records": self.lid_records,
            "center_xy": self.lid_center_xy,
            "orig_diam_mm": self.lid_orig_diam,
            "orig_height_mm": self.lid_orig_height,
            "has_real_lid": self.has_lid,
        }

    def _detect_cat_symmetry(
        self,
        body_records: np.ndarray,
        header_face_deg: float | None = None,
    ) -> tuple[float, float, float, float]:
        """Compute height and facial symmetry ray so text centers directly under the pet's face."""
        v0 = body_records["v"][:, 0, :].astype(np.float64)
        v0[:, 0] -= 128.0
        v0[:, 1] -= 128.0
        z = v0[:, 2]
        orig_height = float(z.max())
        top = v0[z > orig_height - 12.0]
        tips = _cluster_ear_tips(top) if len(top) >= 4 else None
        if tips is None:
            deg = float(header_face_deg or 0.0)
            rad = float(np.radians(deg))
            return orig_height, deg, rad, rad

        mid = tips.mean(0)
        ear_vec = tips[1, :2] - tips[0, :2]
        ear_norm = float(np.linalg.norm(ear_vec))
        if ear_norm < 1e-4:
            deg = float(header_face_deg or 0.0)
            rad = float(np.radians(deg))
            return orig_height, deg, rad, rad

        n = np.array([-ear_vec[1] / ear_norm, ear_vec[0] / ear_norm])
        forehead = v0[(z > orig_height * 0.68) & (z < orig_height * 0.88), :2]
        if len(forehead) > 0 and (forehead @ n).max() < (forehead @ (-n)).max():
            n = -n

        b_coef = float(mid[:2] @ n)
        c_coef = float(mid[:2] @ mid[:2] - self.r_outer ** 2)
        hit = mid[:2] + (-b_coef + np.sqrt(max(0.0, b_coef * b_coef - c_coef))) * n
        face_deg = float(np.degrees(np.arctan2(n[1], n[0])))
        text_rad = float(np.arctan2(hit[1], hit[0]))
        return orig_height, face_deg, text_rad, text_rad

    def _load_cat_model(
        self,
        key: str,
        cat_path: Path,
        n_base_tris: int,
        default_cap_ml: float,
    ) -> CatModelData:
        """Load a complete Blank STL, reading only body/disc shells, and build preview."""
        t0 = time.time()
        cat_body, cat_disc, orig_cap_ml, hdr_face_deg = read_cat_body_and_disc(
            cat_path, n_base_tris, default_cap_ml
        )
        orig_height, face_deg, text_rad, front_angle = self._detect_cat_symmetry(
            cat_body, hdr_face_deg
        )
        preview_src = np.concatenate([cat_body, cat_disc]) if len(cat_disc) else cat_body
        cat_prev = decimate_for_preview(preview_src, grid=0.85)
        del preview_src
        bv = cat_body["v"].reshape(-1, 3)
        b_diam = float(max(bv[:, 0].max() - bv[:, 0].min(), bv[:, 1].max() - bv[:, 1].min(), 2.0 * self.r_outer))
        gc.collect()

        logger.info(
            "[cat:%s] loaded %s body + %s disc tris, cap=%.1f mL, face=%+.2f deg, prev=%s tris in %.1fs",
            key, f"{len(cat_body):,}", len(cat_disc), orig_cap_ml, face_deg, f"{len(cat_prev):,}", time.time() - t0,
        )
        return {
            "id": key,
            "body_records": cat_body,
            "disc_records": cat_disc,
            "preview_records": cat_prev,
            "orig_capacity_ml": orig_cap_ml,
            "orig_diam_mm": round(b_diam, 2),
            "orig_height_mm": round(orig_height, 2),
            "face_azimuth_deg": face_deg,
            "text_azimuth_rad": text_rad,
            "front_angle": front_angle,
        }

    def get_model_catalog(self) -> list[CatalogItem]:
        """Return metadata list for all models currently available on disk."""
        catalog: list[CatalogItem] = []
        meta_map = getattr(self, "_breed_meta", {})
        for key, spec in MODEL_SPECS.items():
            lid = self.get_lid_for_model(key)
            if key == "base":
                catalog.append({
                    "id": "base",
                    "label": spec["label"],
                    "available": True,
                    "origCapacityMl": round(ORIG_CAPACITY_ML, 1),
                    "origDiamMm": round(2.0 * self.r_outer, 2),
                    "origHeightMm": round(self.orig_height, 2),
                    "lidOrigDiamMm": round(lid["orig_diam_mm"], 2),
                    "lidOrigHeightMm": round(lid["orig_height_mm"], 2),
                })
            elif key in meta_map or key in self.cat_models:
                m = meta_map[key] if key in meta_map else self.cat_models[key]
                catalog.append({
                    "id": key,
                    "label": spec["label"],
                    "available": True,
                    "origCapacityMl": round(m["orig_capacity_ml"], 1),
                    "origDiamMm": m["orig_diam_mm"],
                    "origHeightMm": m["orig_height_mm"],
                    "lidOrigDiamMm": round(lid["orig_diam_mm"], 2),
                    "lidOrigHeightMm": round(lid["orig_height_mm"], 2),
                })
        return catalog


# ---------------------------------------------------------------- text cutter
def normalise_text(text: str) -> str:
    """Validate and normalize engraving text."""
    text = " ".join((text or "").split())
    if not text:
        raise EngraveError("Please enter some text.")
    if len(text) > MAX_CHARS:
        raise EngraveError(f"Text is too long ({len(text)} characters, max {MAX_CHARS}).")
    missing = sorted({c for c in text if c != " " and ord(c) not in _CMAP})
    if missing:
        raise EngraveError(f"Arial has no glyph for: {' '.join(missing)}")
    return text


def _text_polygons(text: str, target_cap_height: float = CAP_HEIGHT) -> list[np.ndarray]:
    """Build 2D glyph polygons scaled within `target_cap_height` and centered on x=0."""
    big = 1000.0
    cap = TextPath((0, 0), "H", size=big, prop=_FONT_PROPS).get_extents().height
    scale = target_cap_height / cap
    path = TextPath((0, 0), text, size=big, prop=_FONT_PROPS)
    raw = [p[:-1] for p in path.to_polygons(closed_only=True) if len(p) > 3]
    if not raw:
        raise EngraveError("Text contains no printable characters.")
    all_raw = np.vstack(raw)
    span_y = (all_raw[:, 1].max() - all_raw[:, 1].min()) * scale
    if span_y > target_cap_height:
        scale *= target_cap_height / span_y
    polys = [p * scale for p in raw]
    allp = np.vstack(polys)
    cx = (allp[:, 0].min() + allp[:, 0].max()) / 2
    return [p - [cx, 0.0] for p in polys]


def build_cutter(
    text: str,
    base: Base,
    front_angle: float = FRONT_ANGLE,
    scale_factor: float = 1.0,
) -> m3d.Manifold:
    """Build surface-normal-warped 3D text cutter in unscaled Base coordinate frame."""
    max_phys_h = min(CAP_HEIGHT, base.orig_height * scale_factor - 2.0 * EDGE_MARGIN)
    if max_phys_h <= 1.0:
        raise EngraveError("Scaled base is too small for engraving.")

    eff_depth, eff_margin = DEPTH / scale_factor, EDGE_MARGIN / scale_factor
    polys = _text_polygons(text, target_cap_height=max_phys_h / scale_factor)
    allp = np.vstack(polys)
    y_shift = (base.z_min + base.z_max) / 2 - (allp[:, 1].min() + allp[:, 1].max()) / 2
    lo, hi = allp[:, 1].min() + y_shift, allp[:, 1].max() + y_shift
    if lo < base.z_min + eff_margin - 1e-4 or hi > base.z_max - eff_margin + 1e-4:
        raise EngraveError("Text is too tall to fit on the side of the base.")
    if (allp[:, 0].max() - allp[:, 0].min()) / base.r_outer > np.pi * 1.5:
        raise EngraveError("Text is too wide to fit around the base.")

    solid = (
        m3d.CrossSection(polys, m3d.FillRule.NonZero)
        .extrude(eff_depth + OVERSHOOT / scale_factor)
        .refine_to_length(REFINE_LEN / scale_factor)
    )
    radius_outer = base.r_outer

    def wrap(v: np.ndarray) -> np.ndarray:
        x, y, t = v[:, 0], v[:, 1], v[:, 2]
        theta, z = front_angle + x / radius_outer, y + y_shift
        r_s = np.interp(z, base.prof_z, base.prof_r)
        dr = np.interp(z, base.prof_z, base.prof_dr)
        n_len = np.sqrt(1.0 + dr * dr)
        s = t - eff_depth
        rad = r_s + s / n_len
        out = np.empty_like(v)
        out[:, 0], out[:, 1] = -rad * np.sin(theta), rad * np.cos(theta)
        out[:, 2] = z + s * (-dr / n_len)
        return out

    return solid.warp_batch(wrap)


# ---------------------------------------------------------------- assembly helpers
def _build_preview_stl(
    base: Base,
    model: str,
    cat_spec: CatModelData | None,
    base_rec: np.ndarray,
    text: str,
    sizing: SizingInfo,
) -> tuple[bytes, int]:
    """Assemble fast combined Model + Lid preview STL centered near build-plate origin."""
    s = float(sizing["scale"])
    urn_x, lid_x = -22.0 * s, 70.0 * s
    if cat_spec is not None:
        base_cat = transform_base_records_to_cat_space(
            base_rec, z_shift=base.cat_z_shift, xy_shift=(0.0, 0.0), scale_factor=s
        )
        cat_prev = scale_records(
            cat_spec["preview_records"], scale_factor=s, orig_center_xy=0.0, target_center_xy=(0.0, 0.0)
        )
        urn_part = rotate_records_xy(
            np.concatenate([cat_prev, base_cat]),
            angle_rad=(np.pi / 2) - cat_spec["text_azimuth_rad"],
        )
        urn_part = translate_xy(urn_part, urn_x, 0.0)
    else:
        urn_part = ground_and_place_base(base_rec, base.cat_z_shift, (urn_x, 0.0), s)

    lid = base.get_lid_for_model(model)
    lid_part = scale_records(
        lid["records"], scale_factor=s, orig_center_xy=lid["center_xy"], target_center_xy=(lid_x, 0.0)
    )
    return parts_to_stl_bytes(
        (urn_part, lid_part), f"Preview {model} + Lid: {text} ({sizing['weightKg']}kg)"
    )


def _build_full_export_stl(
    base: Base,
    model: str,
    export_mode: str,
    cat_spec: CatModelData | None,
    base_rec: np.ndarray,
    text: str,
    sizing: SizingInfo,
) -> tuple[bytes, int]:
    """Assemble full-resolution Model Only or Model + Lid binary STL on build plate."""
    s = float(sizing["scale"])
    both = export_mode == "model_and_lid"
    urn_xy = (128.0 + 20.0 * s, 128.0) if both else (128.0, 128.0)
    lid_xy = (128.0 - 72.0 * s, 128.0)

    parts: list[np.ndarray] = []
    if cat_spec is not None:
        parts.append(
            scale_records(cat_spec["body_records"], scale_factor=s, orig_center_xy=128.0, target_center_xy=urn_xy)
        )
        parts.append(
            transform_base_records_to_cat_space(base_rec, z_shift=base.cat_z_shift, xy_shift=urn_xy, scale_factor=s)
        )
        if len(cat_spec["disc_records"]) > 0:
            parts.append(
                scale_records(cat_spec["disc_records"], scale_factor=s, orig_center_xy=128.0, target_center_xy=urn_xy)
            )
    elif both:
        parts.append(ground_and_place_base(base_rec, base.cat_z_shift, urn_xy, s))
    else:
        parts.append(scale_records(base_rec, scale_factor=s, orig_center_xy=0.0, target_center_xy=(0.0, 0.0)))

    if both:
        lid = base.get_lid_for_model(model)
        parts.append(
            scale_records(lid["records"], scale_factor=s, orig_center_xy=lid["center_xy"], target_center_xy=lid_xy)
        )
    return parts_to_stl_bytes(parts, f"Engraved {model} ({export_mode}): {text} ({sizing['weightKg']}kg)")


# ---------------------------------------------------------------- public API
_base: Base | None = None


def get_base() -> Base:
    """Return the lazily initialized, thread-safe `Base` singleton."""
    global _base
    with _LOCK:
        if _base is None:
            _base = Base(BASE_STL, CAT_STL, SCOTTISH_FOLD_STL, LID_STL)
        return _base


def _resolve_model_sizing(
    model: str,
    export_mode: str,
    weight_kg: float | None,
) -> tuple[Base, CatModelData | None, SizingInfo]:
    """Validate model/export options and compute adapted Urn + Lid sizing."""
    if model not in MODEL_SPECS:
        raise EngraveError(f"Unsupported model: {model}")
    if export_mode not in VALID_EXPORT_MODES:
        raise EngraveError(f"Unsupported export mode: {export_mode}")
    base = get_base()
    cat_spec = base.get_cat_model(model) if model != "base" else None
    if model != "base" and cat_spec is None:
        raise EngraveError(f"Model file not found: {MODEL_SPECS[model]['stl_path'].name}")
    orig_cap = cat_spec["orig_capacity_ml"] if cat_spec is not None else ORIG_CAPACITY_ML
    lid = base.get_lid_for_model(model)
    sizing = sizing_for_weight(
        weight_kg,
        orig_capacity_ml=orig_cap,
        lid_orig_diam_mm=lid["orig_diam_mm"],
        lid_orig_height_mm=lid["orig_height_mm"],
    )
    return base, cat_spec, sizing


def engrave(
    text: str = "",
    preview: bool = False,
    model: str = "cat",
    weight_kg: float | None = None,
    export_mode: str = "model_and_lid",
) -> tuple[str, bytes | bytearray, SizingInfo]:
    """Engrave custom text onto the selected urn/base and adaptively scale the matching lid."""
    base, cat_spec, sizing = _resolve_model_sizing(model, export_mode, weight_kg)
    scale_factor = float(sizing["scale"])

    if not preview and export_mode == "lid_only":
        clean_text = normalise_text(text) if (text or "").strip() else ""
        lid = base.get_lid_for_model(model)
        lid_rec = scale_records(
            lid["records"], scale_factor=scale_factor,
            orig_center_xy=lid["center_xy"], target_center_xy=(128.0, 128.0),
        )
        data = records_to_stl_bytes(lid_rec, f"Scaled Lid ({model}): {sizing['weightKg']}kg")
        return clean_text, data, sizing

    clean_text = normalise_text(text)
    t = time.time()
    front_angle = cat_spec["front_angle"] if cat_spec is not None else FRONT_ANGLE
    cutter = build_cutter(clean_text, base, front_angle=front_angle, scale_factor=scale_factor)
    with _LOCK:
        base_rec = _manifold_to_records((base.preview if preview else base.manifold) - cutter)

    if preview:
        data, n_tris = _build_preview_stl(base, model, cat_spec, base_rec, clean_text, sizing)
    else:
        data, n_tris = _build_full_export_stl(base, model, export_mode, cat_spec, base_rec, clean_text, sizing)

    logger.info(
        "[engrave] %s/%s %s '%s' (%skg -> %smL, scale=%.3f, lid=dia %smm): %s tris, %.1f MB, %.1fs",
        model, export_mode, "preview" if preview else "full", clean_text,
        sizing["weightKg"], sizing["capacityMl"], scale_factor, sizing["lidDiamMm"],
        f"{n_tris:,}", len(data) / 1e6, time.time() - t,
    )
    return clean_text, data, sizing


if __name__ == "__main__":  # quick CLI test: python engraver.py "Charlie" [cat|scottish_fold|base] [weight_kg] [mode]
    import sys

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    arg_text = sys.argv[1] if len(sys.argv) > 1 else "Charlie"
    arg_model = sys.argv[2] if len(sys.argv) > 2 else "cat"
    arg_weight = float(sys.argv[3]) if len(sys.argv) > 3 else DEFAULT_WEIGHT_KG
    arg_mode = sys.argv[4] if len(sys.argv) > 4 else "model_and_lid"
    name, stl, info = engrave(arg_text, model=arg_model, weight_kg=arg_weight, export_mode=arg_mode)
    prefix = MODEL_SPECS[arg_model]["file_prefix"]
    safe_part = safe_filename_part(name, fallback="Lid" if arg_mode == "lid_only" else "engraved")
    out = Path(__file__).with_name(f"{prefix}_{arg_mode}_{safe_part}_{info['weightKg']}kg.stl")
    out.write_bytes(stl)
    print("wrote", out, info)
