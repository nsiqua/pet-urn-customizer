"""Core engraving logic: wraps text around the outer wall of the urn base and cuts it in.

Auto-discovers and hot-reloads any `<Breed>_Complete_Blank.stl` + `<Breed>_Lid.stl` files in
`WORKSPACE_DIR` alongside the built-in breeds and standalone `Base with Screw2.stl`, scaling
both urn and matching lid dynamically by pet live weight (kg) at 1.0 mm normal cut depth.

All units are millimetres.
"""
from __future__ import annotations

import gc
import importlib as _importlib
import logging
import math
import threading
import time
from collections import OrderedDict
from collections.abc import Mapping
from functools import cached_property
from pathlib import Path
from types import MappingProxyType
from typing import Any

import manifold3d as m3d
import numpy as np
from fontTools.ttLib import TTFont
from matplotlib.font_manager import FontProperties, findfont
from matplotlib.textpath import TextPath

_IS_RELOAD = "_ENGR_INITIALIZED" in globals()
import bambu_export as _bambu_export_mod
import catalog as _catalog_mod
import stl_io as _stl_io_mod

if _IS_RELOAD:
    _bambu_export_mod = _importlib.reload(_bambu_export_mod)
    _catalog_mod = _importlib.reload(_catalog_mod)
    _stl_io_mod = _importlib.reload(_stl_io_mod)
_ENGR_INITIALIZED = True

from catalog import (  # noqa: E402
    CatalogItem, CatModelData, LidData, ModelSpec, SizingInfo,
    build_builtin_specs, classify_model_category, lookup_typical_weight_kg, sync_discovered_specs,
)
from stl_io import (  # noqa: E402
    assemble_full_export_stl, assemble_preview_stl, build_fallback_lid_records,
    decimate_for_preview, detect_pet_symmetry, flip_lid_for_printing,
    manifold_to_records as _manifold_to_records, parse_blank_header,
    read_cat_body_and_disc, read_stl_header, read_stl_records,
    records_to_stl_bytes, safe_filename_part, scale_records,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------- settings
WORKSPACE_DIR = Path(__file__).resolve().parent
BASE_STL = WORKSPACE_DIR / "Base with Screw2.stl"
SCOTTISH_FOLD_STL = WORKSPACE_DIR / "Scottish_Fold_Complete_Blank.stl"
LID_STL = WORKSPACE_DIR / "Scottish_Fold_Lid.stl"
FONT_FILE = Path(r"C:\Windows\Fonts\arial.ttf")

CAP_HEIGHT = 10.0          # mm, reference letter cap height at 1.0x scale (~84.7% of base wall)
DEPTH = 1.0                # mm, reference & minimum physical normal cut depth
MAX_DEPTH = 2.0            # mm, max physical normal cut depth on large urns (crisp print shadow)
MAX_CHARS = 30
MAX_FRONT_ARC_RAD = math.radians(150.0)  # keep curved inscriptions centered on front face
OVERSHOOT = 1.0            # mm the cutter sticks out beyond the wall (clean cut)
EDGE_MARGIN = 0.3          # mm, minimum margin from top/bottom faces of the scaled base
REFINE_LEN = 0.4           # mm, max edge length before wrapping (smooth curvature)
FRONT_ANGLE = 0.0          # radians; 0 = text centred on the +Y side of Base with Screw2.stl

# Weight -> Capacity -> Scale parameters
ORIG_CAPACITY_ML = 467.2   # reference capacity used to scale the standalone base (original DSH blank)
ML_PER_KG = 44.0           # 1 in^3/lb (36.12 mL/kg) + ~20% buffer for ash bag / comfortable fit
ML_PER_FL_OZ = 29.5735     # US fluid ounce
MIN_WEIGHT_KG = 1.0        # ~2.2 lbs
MAX_WEIGHT_KG = 75.0       # ~165.3 lbs (covers up to large/giant breeds)
DEFAULT_WEIGHT_KG = 4.5    # ~10 lbs (typical adult Domestic Shorthair cat)

LID_ORIG_DIAM_MM = 64.612
LID_ORIG_HEIGHT_MM = 8.78


_MODEL_SPECS_DICT: dict[str, ModelSpec] = build_builtin_specs(WORKSPACE_DIR, BASE_STL, LID_STL)
CAT_STL = _MODEL_SPECS_DICT["cat"]["stl_path"]
BREED_KEYS: tuple[str, ...] = sync_discovered_specs(_MODEL_SPECS_DICT, WORKSPACE_DIR, BASE_STL, LID_STL)
MODEL_SPECS: MappingProxyType[str, ModelSpec] = MappingProxyType(_MODEL_SPECS_DICT)
VALID_EXPORT_MODES = ("model_and_lid", "model_only", "lid_only")


def _load_font_resources(preferred: Path) -> tuple[FontProperties, dict[int, int]]:
    """Resolve the font path (with matplotlib fallback) and read its Unicode cmap cleanly."""
    font_path = preferred if preferred.exists() else Path(findfont(FontProperties(family="Arial")))
    props = FontProperties(fname=str(font_path))
    tt_kwargs = {"fontNumber": 0} if font_path.suffix.lower() == ".ttc" else {}
    with TTFont(str(font_path), **tt_kwargs) as tt:
        cmap = dict(tt["cmap"].getBestCmap() or {})
    return props, cmap


FONTS = {"Arial": _load_font_resources(FONT_FILE)}
for family, filename in (("Georgia", "georgia.ttf"), ("Verdana", "verdana.ttf"), ("Times New Roman", "times.ttf")):
    path = FONT_FILE.with_name(filename)
    if path.is_file():
        FONTS[family] = _load_font_resources(path)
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
        raise EngraveError("Invalid pet weight.")
    else:
        try:
            w = float(weight_kg)
        except (TypeError, ValueError):
            raise EngraveError("Invalid pet weight.")
    if not math.isfinite(w) or w < MIN_WEIGHT_KG or w > MAX_WEIGHT_KG:
        raise EngraveError(f"Pet weight must be between {MIN_WEIGHT_KG} kg and {MAX_WEIGHT_KG} kg.")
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


# ---------------------------------------------------------------- base, cat & lid models
def _stat_sig(path: Path) -> tuple[int, int] | None:
    """Return `(st_mtime_ns, st_size)` for a regular file, or `None` if absent."""
    try:
        st = path.stat()
        return (int(st.st_mtime_ns), int(st.st_size)) if path.is_file() else None
    except OSError:
        return None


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
        auto_discover: bool | None = None,
    ) -> None:
        t = time.time()
        self._base_path = base_path
        self._base_sig = _stat_sig(base_path)
        # Repeated vertices do not affect extrema or the maximum radius at each Z.
        self._binary_base = False
        try:
            _, self.n_base_tris = read_stl_header(base_path)
        except RuntimeError:  # Preserve Trimesh support for ASCII bases.
            vertices, faces = self._load_base_mesh()
            self.n_base_tris = len(faces)
        else:
            self._binary_base = True
            vertices = self._base_corners()
        r = np.hypot(vertices[:, 0], vertices[:, 1], dtype=np.float64)
        self.r_outer = float(r.max())
        z = vertices[:, 2]
        self.z_min, self.z_max = float(z.min()), float(z.max())
        self.orig_height = self.z_max - self.z_min
        self.cat_z_shift = float(-self.z_min)
        self._outer_profile(z, r)
        self.preview = self._preview_shape()
        del vertices, z, r
        logger.info(
            "[base] loaded %s tris in %.1fs; R=%.3f Z=%.3f..%.3f",
            f"{self.n_base_tris:,}", time.time() - t, self.r_outer, self.z_min, self.z_max,
        )

        self._model_lock = threading.Lock()
        self._mesh_lock = threading.Lock()
        is_prod = model_paths is None and base_path.resolve() == BASE_STL.resolve()
        self._auto_discover = is_prod if auto_discover is None else bool(auto_discover)
        self._scan_dir = WORKSPACE_DIR if is_prod else base_path.resolve().parent
        self._default_lid_path = lid_path
        self._configured_lid_paths: dict[str, Path] | None = dict(lid_paths) if lid_paths is not None else None
        self._specs: dict[str, ModelSpec] = (
            _MODEL_SPECS_DICT
            if is_prod
            else build_builtin_specs(self._scan_dir, base_path, lid_path)
        )
        if self._auto_discover:
            self._sync_specs()
        self.max_cached_breeds = (1 if max_cached_breeds is None else max_cached_breeds) if is_prod else max_cached_breeds
        self._configured_model_paths = self._resolve_model_paths(base_path, cat_path, scottish_fold_path, model_paths)
        self._blank_stats: dict[str, tuple[int, int]] = {}
        self._lid_stats: dict[str, tuple[int, int] | None] = {}
        self._default_lid_sig: tuple[int, int] | None = None
        self._init_lids(lid_path, lid_paths)
        self._init_cat_models(self._configured_model_paths)

    def _base_corners(self) -> np.ndarray:
        records = np.memmap(self._base_path, dtype=_stl_io_mod.STL_DTYPE, mode="r",
                            offset=84, shape=(self.n_base_tris,))
        return records["v"].reshape(-1, 3)

    def _load_base_mesh(self) -> tuple[np.ndarray, np.ndarray]:
        import trimesh

        if self._binary_base:
            # Same position weld as Trimesh.process for STL, without materializing
            # a second triangle soup, face normals and identity faces in Trimesh.
            corners = self._base_corners()
            digits = trimesh.util.decimal_to_digits(trimesh.constants.tol.merge)
            return self._weld_corners(corners, 10**digits)

        tm = trimesh.load(str(self._base_path), process=True)
        return np.asarray(tm.vertices, dtype=np.float32), np.asarray(tm.faces, dtype=np.uint32)

    @staticmethod
    def _weld_corners(corners, scale):
        """Group equal rounded positions together, preserving first occurrence order."""
        def keys(points):
            scaled = np.multiply(points, scale, dtype=np.float64)
            return np.rint(scaled, out=scaled).astype(np.int64)

        # Sorting all 11M corners at once can exhaust RAM alongside the viewer.
        # Buckets only partition the sort. Equality uses all three coordinates.
        buckets = np.empty(len(corners), dtype=np.uint8)
        for start in range(0, len(corners), 250_000):
            chunk = slice(start, start + 250_000)
            x, y, z = keys(corners[chunk]).T
            buckets[chunk] = (x ^ y ^ z) % 31
        first = np.zeros(len(corners), dtype=bool)
        source = np.empty(len(corners), dtype=np.uint32)
        for bucket in range(31):
            rows = np.flatnonzero(buckets == bucket)
            if not len(rows):
                continue
            packed = keys(corners[rows]).view("V24").ravel()
            _, indices, inverse = np.unique(packed, return_index=True, return_inverse=True)
            original = rows[indices]
            first[original] = True
            source[rows] = original[inverse.ravel()]
        vertex_id = np.cumsum(first, dtype=np.uint32) - 1
        return corners[first], vertex_id[source].reshape(-1, 3)

    @cached_property
    def indexed_base(self):
        """Share the original triangles until the full solid has been built."""
        if _stat_sig(self._base_path) != self._base_sig:
            raise RuntimeError("Base STL changed. Restart the customizer before exporting.")
        return self._load_base_mesh()

    @cached_property
    def manifold(self) -> m3d.Manifold:
        """Build once under the mesh lock."""
        verts, faces = self.indexed_base
        solid = m3d.Manifold(m3d.Mesh(vert_properties=verts, tri_verts=faces))
        if solid.status() != m3d.Error.NoError:
            raise RuntimeError(f"Base mesh is not manifold: {solid.status()}")
        del self.indexed_base
        return solid

    def full_mesh(self) -> m3d.Manifold:
        # cached_property alone can run twice on Python 3.12+. Keep get_base()
        # available for interactive edits while the worker builds the mesh.
        with self._mesh_lock:
            return self.manifold

    def _sync_specs(self) -> tuple[str, ...]:
        global BREED_KEYS
        keys = sync_discovered_specs(self._specs, self._scan_dir, self._base_path, self._default_lid_path)
        if self._specs is _MODEL_SPECS_DICT:
            BREED_KEYS = keys
        return keys

    def _ensure_hotload_attrs(self) -> None:
        """Backfill tracking state and rebind `_specs` across `importlib.reload(engraver)`."""
        if hasattr(self, "_blank_stats") and hasattr(self, "_specs"):
            if (
                getattr(self, "_auto_discover", False)
                and getattr(self, "_scan_dir", None) == WORKSPACE_DIR
                and self._specs is not _MODEL_SPECS_DICT
            ):
                self._specs = _MODEL_SPECS_DICT
            return
        is_prod = getattr(self, "max_cached_breeds", None) is not None
        self._auto_discover = is_prod
        self._base_path = BASE_STL
        self._scan_dir = WORKSPACE_DIR
        self._default_lid_path = LID_STL
        self._configured_lid_paths = None
        self._specs = _MODEL_SPECS_DICT if is_prod else dict(_MODEL_SPECS_DICT)
        self._configured_model_paths = dict(getattr(self, "_model_paths", {}))
        self._blank_stats = {
            k: sig for k, p in getattr(self, "_model_paths", {}).items() if (sig := _stat_sig(p)) is not None
        }
        self._default_lid_sig = _stat_sig(self._default_lid_path)
        self._lid_stats = {}

    def get_spec(self, key: str) -> ModelSpec | None:
        with self._model_lock:
            self._ensure_hotload_attrs()
            return self._specs.get(key)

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
        if self._auto_discover or base_path.resolve() == BASE_STL.resolve():
            paths = {k: sp["stl_path"] for k, sp in self._specs.items() if sp["is_breed"]}
            if base_path.resolve() == BASE_STL.resolve():
                paths["cat"] = cat_path
                paths["scottish_fold"] = scottish_fold_path
            return paths
        return {"cat": cat_path, "scottish_fold": scottish_fold_path}

    def _init_cat_models(self, model_paths: Mapping[str, Path]) -> None:
        """Index breed STL headers immediately; load heavy meshes eagerly in tests or lazily in prod."""
        self._ensure_hotload_attrs()
        self.cat_models: dict[str, CatModelData] = {}
        self._model_paths: dict[str, Path] = {}
        self._breed_lru: OrderedDict[str, None] = OrderedDict()
        self._breed_meta: dict[str, dict[str, float]] = {}
        self._blank_stats = {}
        for key, sp in self._specs.items():
            if not sp["is_breed"]:
                continue
            m_path = model_paths.get(key)
            sig = _stat_sig(m_path) if m_path is not None else None
            if m_path is None or sig is None:
                continue
            try:
                head, _ = read_stl_header(m_path)
            except (OSError, RuntimeError):
                continue
            hdr = parse_blank_header(head[:80])
            self._model_paths[key] = m_path
            self._blank_stats[key] = sig
            self._breed_meta[key] = {
                "orig_capacity_ml": float(hdr.get("cap_ml", sp["default_cap_ml"])),
                "orig_diam_mm": sp["default_diam_mm"],
                "orig_height_mm": sp["default_height_mm"],
            }
            if self.max_cached_breeds is None:
                loaded = self._load_cat_model(key, m_path, self.n_base_tris, sp["default_cap_ml"])
                self.cat_models[key] = loaded
                self._breed_lru[key] = None
                self._breed_meta[key] = {
                    "orig_capacity_ml": loaded["orig_capacity_ml"],
                    "orig_diam_mm": loaded["orig_diam_mm"],
                    "orig_height_mm": loaded["orig_height_mm"],
                }
        self._sync_legacy_cat_attrs()

    def _sync_legacy_cat_attrs(self) -> None:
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

    def _refresh_catalog_unlocked(self) -> None:
        """Rescan `*_Complete_Blank.stl` & `*_Lid.stl` files and invalidate modified entries."""
        self._ensure_hotload_attrs()
        if self._auto_discover:
            self._sync_specs()
            desired = {k: sp["stl_path"] for k, sp in self._specs.items() if sp["is_breed"]}
        else:
            desired = dict(self._configured_model_paths)

        if self._auto_discover:
            for old_k in list(self._breed_meta.keys()):
                p_old = desired.get(old_k)
                if p_old is None or _stat_sig(p_old) is None:
                    self._model_paths.pop(old_k, None)
                    self._breed_meta.pop(old_k, None)
                    self.cat_models.pop(old_k, None)
                    self._breed_lru.pop(old_k, None)
                    self._blank_stats.pop(old_k, None)
                    self.lids.pop(old_k, None)
                    self._lid_stats.pop(old_k, None)

        for key, m_path in desired.items():
            sig = _stat_sig(m_path)
            if sig is None:
                continue
            if self._model_paths.get(key) == m_path and self._blank_stats.get(key) == sig and key in self._breed_meta:
                continue
            try:
                head, _ = read_stl_header(m_path)
            except (OSError, RuntimeError):
                continue
            hdr = parse_blank_header(head[:80])
            sp = self._specs.get(key) or MODEL_SPECS.get(key)
            if sp is None:
                continue
            self.cat_models.pop(key, None)
            self._breed_lru.pop(key, None)
            self._model_paths[key] = m_path
            self._blank_stats[key] = sig
            self._breed_meta[key] = {
                "orig_capacity_ml": float(hdr.get("cap_ml", sp["default_cap_ml"])),
                "orig_diam_mm": sp["default_diam_mm"],
                "orig_height_mm": sp["default_height_mm"],
            }
            if self.max_cached_breeds is None:
                loaded = self._load_cat_model(key, m_path, self.n_base_tris, sp["default_cap_ml"])
                self.cat_models[key] = loaded
                self._breed_lru[key] = None
                self._breed_meta[key] = {
                    "orig_capacity_ml": loaded["orig_capacity_ml"],
                    "orig_diam_mm": loaded["orig_diam_mm"],
                    "orig_height_mm": loaded["orig_height_mm"],
                }

        def_sig = _stat_sig(self._default_lid_path)
        if def_sig != self._default_lid_sig and (self._auto_discover or def_sig is not None):
            self._init_lids(self._default_lid_path, self._configured_lid_paths)
        else:
            default_lid: LidData = {
                "records": self.lid_records,
                "center_xy": self.lid_center_xy,
                "orig_diam_mm": self.lid_orig_diam,
                "orig_height_mm": self.lid_orig_height,
                "has_real_lid": self.has_lid,
            }
            for key, sp in self._specs.items():
                l_path = (self._configured_lid_paths or {}).get(key, sp["lid_path"])
                l_sig = _stat_sig(l_path)
                if not self._auto_discover and l_sig is None and key in self.lids:
                    continue
                if key not in self.lids or self._lid_stats.get(key) != l_sig:
                    self.lids[key] = self._load_lid(l_path) if l_sig is not None else default_lid
                    self._lid_stats[key] = l_sig
        self._sync_legacy_cat_attrs()

    def refresh_catalog(self) -> None:
        """Thread-safe hot-scan of deployed/updated Blank & Lid STL files."""
        with self._model_lock:
            self._refresh_catalog_unlocked()

    def get_cat_model(self, key: str) -> CatModelData | None:
        """Return cached breed geometry or load it on demand, evicting older heavy meshes."""
        with self._model_lock:
            self._refresh_catalog_unlocked()
            if key in self.cat_models:
                self._breed_lru.move_to_end(key)
                return self.cat_models[key]
            m_path = self._model_paths.get(key)
            sp = self._specs.get(key)
            if m_path is None or sp is None:
                return None
            if self.max_cached_breeds is not None and len(self._breed_lru) >= max(1, self.max_cached_breeds):
                while len(self._breed_lru) >= max(1, self.max_cached_breeds):
                    old_key, _ = self._breed_lru.popitem(last=False)
                    self.cat_models.pop(old_key, None)
                    logger.info("[cat:%s] evicted from RAM cache", old_key)
                gc.collect()
            loaded = self._load_cat_model(key, m_path, self.n_base_tris, sp["default_cap_ml"])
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
        # Bin directly in thousandths of a millimetre instead of sorting STL corners.
        bins = np.rint(z[m].astype(np.float64, copy=False) * 1000).astype(np.intp)
        first = bins.min()
        bins -= first
        radii = np.full(bins.max() + 1, -np.inf)
        np.maximum.at(radii, bins, r[m])
        occupied = np.flatnonzero(np.isfinite(radii))
        levels, rmax = (occupied + first) / 1000, radii[occupied]
        self.prof_z = np.arange(self.z_min, self.z_max + 1e-9, 0.01)
        self.prof_r = np.interp(self.prof_z, levels, rmax)
        k = np.ones(5) / 5
        smooth = np.convolve(np.pad(self.prof_r, 2, mode="edge"), k, mode="valid")
        self.prof_dr = np.gradient(smooth, self.prof_z)

    def _preview_shape(self) -> m3d.Manifold:
        """Light-weight revolved base proxy for fast browser previews."""
        zc = self.prof_z[::5].copy()
        zc[-1] = self.z_max
        rmax = self.prof_r[::5].copy()
        rmin = np.full_like(zc, 29.85)
        inner = np.column_stack([rmin, zc])
        outer = np.column_stack([rmax, zc])[::-1]
        profile = m3d.CrossSection([np.vstack([inner, outer])], m3d.FillRule.NonZero)
        return m3d.Manifold.revolve(profile.simplify(0.005), 360)

    def _load_lid(self, lid_path: Path) -> LidData:
        """Load a screw-cover lid STL flipped 180 deg so its flat inner face sits on Z=0 and handle faces up."""
        if lid_path.exists() and lid_path.is_file():
            try:
                _, rec = read_stl_records(lid_path)
                has_real_lid = True
            except (OSError, RuntimeError):
                rec, has_real_lid = build_fallback_lid_records(), False
        else:
            rec, has_real_lid = build_fallback_lid_records(), False
        grounded = flip_lid_for_printing(rec)
        lv = grounded["v"].reshape(-1, 3).astype(np.float64)
        lmin, lmax = lv.min(axis=0), lv.max(axis=0)
        return {
            "records": grounded,
            "center_xy": (float((lmin[0] + lmax[0]) * 0.5), float((lmin[1] + lmax[1]) * 0.5)),
            "orig_diam_mm": float(max(lmax[0] - lmin[0], lmax[1] - lmin[1])),
            "orig_height_mm": float(lmax[2] - lmin[2]),
            "has_real_lid": has_real_lid,
        }

    def _init_lids(self, default_lid_path: Path, lid_paths: Mapping[str, Path] | None = None) -> None:
        """Load the default lid and each breed's corresponding lid STL atomically."""
        self._ensure_hotload_attrs()
        def_sig = _stat_sig(default_lid_path)
        default_lid = self._load_lid(default_lid_path)
        new_lids: dict[str, LidData] = {}
        new_stats: dict[str, tuple[int, int] | None] = {}
        by_resolved: dict[Path, LidData] = {}
        if default_lid["has_real_lid"]:
            by_resolved[default_lid_path.resolve()] = default_lid
        for key, spec in self._specs.items():
            l_path = (lid_paths or {}).get(key, spec["lid_path"])
            l_sig = _stat_sig(l_path)
            new_stats[key] = l_sig
            if l_sig is not None:
                resolved = l_path.resolve()
                if resolved not in by_resolved:
                    by_resolved[resolved] = self._load_lid(l_path)
                new_lids[key] = by_resolved[resolved]
            else:
                new_lids[key] = default_lid
        if not default_lid["has_real_lid"] and by_resolved:
            promoted_lid = next(iter(by_resolved.values()))
            for key, val in list(new_lids.items()):
                if val is default_lid:
                    new_lids[key] = promoted_lid
            default_lid = promoted_lid
        self._default_lid_path = default_lid_path
        self._default_lid_sig = def_sig
        self.lid_records = default_lid["records"]
        self.lid_center_xy = default_lid["center_xy"]
        self.lid_orig_diam = default_lid["orig_diam_mm"]
        self.lid_orig_height = default_lid["orig_height_mm"]
        self.has_lid = default_lid["has_real_lid"]
        self.lids = new_lids
        self._lid_stats = new_stats
        logger.info(
            "[lid] loaded %d model lid mappings (default=%s tris, real=%s, dia=%.2f x %.2f mm)",
            len(self.lids), f"{len(self.lid_records):,}", self.has_lid, self.lid_orig_diam, self.lid_orig_height,
        )

    def _get_lid_unlocked(self, model: str) -> LidData:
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

    def get_lid_for_model(self, model: str) -> LidData:
        """Return the matching `LidData` for `model` thread-safely."""
        with self._model_lock:
            return self._get_lid_unlocked(model)

    def _detect_cat_symmetry(
        self,
        body_records: np.ndarray,
        header_face_deg: float | None = None,
    ) -> tuple[float, float, float, float]:
        """Compute height and facial symmetry ray so text centers directly under the pet's face."""
        return detect_pet_symmetry(body_records, self.r_outer, header_face_deg)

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

    def _build_catalog_unlocked(self) -> list[CatalogItem]:
        catalog: list[CatalogItem] = []
        meta_map = getattr(self, "_breed_meta", {})
        for key, spec in self._specs.items():
            lid = self._get_lid_unlocked(key)
            typ_w = 4.5 if key == "base" else lookup_typical_weight_kg(key)
            if key == "base":
                orig_cap, orig_d, orig_h = round(ORIG_CAPACITY_ML, 1), round(2.0 * self.r_outer, 2), round(self.orig_height, 2)
            elif key in meta_map or key in self.cat_models:
                m = meta_map[key] if key in meta_map else self.cat_models[key]
                orig_cap, orig_d, orig_h = round(m["orig_capacity_ml"], 1), m["orig_diam_mm"], m["orig_height_mm"]
            else:
                continue
            catalog.append({
                "id": key, "label": spec["label"], "category": classify_model_category(key), "available": True,
                "revision": str((self._blank_stats.get(key), self._lid_stats.get(key), self._default_lid_sig)),
                "origCapacityMl": orig_cap, "origDiamMm": orig_d, "origHeightMm": orig_h,
                "lidOrigDiamMm": round(lid["orig_diam_mm"], 2),
                "lidOrigHeightMm": round(lid["orig_height_mm"], 2),
                "typicalWeightKg": typ_w,
            })
        return catalog

    def get_model_catalog(self) -> list[CatalogItem]:
        """Thread-safely hot-scan deployed blanks and return metadata for all models on disk."""
        with self._model_lock:
            self._refresh_catalog_unlocked()
            return self._build_catalog_unlocked()

    def get_status_snapshot(self) -> dict[str, Any]:
        """Return an atomic, thread-safe snapshot of loaded models, caches, and lids for `/api/status`."""
        with self._model_lock:
            self._refresh_catalog_unlocked()
            models = self._build_catalog_unlocked()
            avail = set(getattr(self, "_breed_meta", {}).keys()) | set(self.cat_models.keys())
            return {
                "models": models,
                "avail_breeds": avail,
                "cached_breeds": list(self.cat_models.keys()),
                "loaded_lids": list(getattr(self, "lids", {}).keys()),
                "has_lid": bool(getattr(self, "has_lid", False)),
            }


# ---------------------------------------------------------------- text cutter
def normalise_text(text: str, font: str = "Arial") -> str:
    """Validate and normalize optional engraving text (returns ``""`` when left blank)."""
    text = " ".join((text or "").split())
    if not text:
        return ""
    if len(text) > MAX_CHARS:
        raise EngraveError(f"Text is too long ({len(text)} characters, max {MAX_CHARS}).")
    if font not in FONTS:
        raise EngraveError("Unknown font.")
    missing = sorted({c for c in text if c != " " and ord(c) not in FONTS[font][1]})
    if missing:
        raise EngraveError(f"{font} has no glyph for: {' '.join(missing)}")
    return text


def _text_polygons(text: str, target_cap_height: float = CAP_HEIGHT, max_width: float | None = None, font: str = "Arial") -> list[np.ndarray]:
    """Build 2D glyph polygons scaled within `target_cap_height` and optional `max_width`, centered on x=0."""
    big = 1000.0
    cap = TextPath((0, 0), "H", size=big, prop=FONTS[font][0]).get_extents().height
    scale = target_cap_height / cap
    path = TextPath((0, 0), text, size=big, prop=FONTS[font][0])
    raw = [p[:-1] for p in path.to_polygons(closed_only=True) if len(p) > 3]
    if not raw:
        raise EngraveError("Text contains no printable characters.")
    all_raw = np.vstack(raw)
    span_y = (all_raw[:, 1].max() - all_raw[:, 1].min()) * scale
    if span_y > target_cap_height:
        scale *= target_cap_height / span_y
    span_x = (all_raw[:, 0].max() - all_raw[:, 0].min()) * scale
    if max_width is not None and max_width > 0 and span_x > max_width:
        scale *= max_width / span_x
    polys = [p * scale for p in raw]
    allp = np.vstack(polys)
    cx = (allp[:, 0].min() + allp[:, 0].max()) / 2
    return [p - [cx, 0.0] for p in polys]


def build_cutter(text: str, base: Base, front_angle: float = FRONT_ANGLE, scale_factor: float = 1.0, font: str = "Arial") -> m3d.Manifold:
    """Build surface-normal-warped 3D text cutter in unscaled Base coordinate frame."""
    max_phys_h = min(CAP_HEIGHT * scale_factor, base.orig_height * scale_factor - 2.0 * EDGE_MARGIN)
    if max_phys_h <= 1.0:
        raise EngraveError("Scaled base is too small for engraving.")

    phys_depth = min(MAX_DEPTH, max(DEPTH, DEPTH * scale_factor))
    eff_depth, eff_margin = phys_depth / scale_factor, EDGE_MARGIN / scale_factor
    polys = _text_polygons(text, max_phys_h / scale_factor, max_width=MAX_FRONT_ARC_RAD * base.r_outer, font=font)
    allp = np.vstack(polys)
    eff_span_y = float(allp[:, 1].max() - allp[:, 1].min())
    y_shift = (base.z_min + base.z_max) / 2 - (allp[:, 1].min() + allp[:, 1].max()) / 2
    lo, hi = allp[:, 1].min() + y_shift, allp[:, 1].max() + y_shift
    if lo < base.z_min + eff_margin - 1e-4 or hi > base.z_max - eff_margin + 1e-4:
        raise EngraveError("Text is too tall to fit on the side of the base.")
    if (allp[:, 0].max() - allp[:, 0].min()) / base.r_outer > MAX_FRONT_ARC_RAD + 1e-3:
        raise EngraveError("Text is too wide to fit around the base.")

    refine_len = max(0.12, min(REFINE_LEN / scale_factor, max(0.15, eff_span_y * 0.12)))
    solid = m3d.CrossSection(polys, m3d.FillRule.NonZero).extrude(eff_depth + OVERSHOOT / scale_factor).refine_to_length(refine_len)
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
    model: str, export_mode: str, weight_kg: float | None,
) -> tuple[Base, CatModelData | None, SizingInfo]:
    """Validate model/export options and compute adapted Urn + Lid sizing."""
    if export_mode not in VALID_EXPORT_MODES:
        raise EngraveError(f"Unsupported export mode: {export_mode}")
    base = get_base()
    base.refresh_catalog()
    spec = base.get_spec(model)
    if spec is None:
        raise EngraveError(f"Unsupported model: {model}")
    cat_spec = base.get_cat_model(model) if model != "base" else None
    if model != "base" and cat_spec is None:
        raise EngraveError(f"Model file not found: {spec['stl_path'].name}")
    orig_cap = cat_spec["orig_capacity_ml"] if cat_spec is not None else ORIG_CAPACITY_ML
    lid = base.get_lid_for_model(model)
    sizing = sizing_for_weight(weight_kg, orig_capacity_ml=orig_cap, lid_orig_diam_mm=lid["orig_diam_mm"], lid_orig_height_mm=lid["orig_height_mm"])
    return base, cat_spec, sizing


def _cut_base_for_text(
    text: str, model: str, weight_kg: float | None, export_mode: str, preview: bool = False, font: str = "Arial",
) -> tuple[Base, CatModelData | None, SizingInfo, str, np.ndarray]:
    """Resolve sizing, validate text, and Boolean-subtract the curved text cutter from Base."""
    base, cat_spec, sizing = _resolve_model_sizing(model, export_mode, weight_kg)
    clean_text = normalise_text(text, font)
    front_angle = cat_spec["front_angle"] if cat_spec is not None else FRONT_ANGLE
    cutter = build_cutter(clean_text, base, front_angle=front_angle, scale_factor=float(sizing["scale"]), font=font) if clean_text else None
    solid = base.preview if preview else base.full_mesh()
    with _LOCK:
        base_rec = _manifold_to_records(solid - cutter if cutter is not None else solid)
    return base, cat_spec, sizing, clean_text, base_rec


def engrave(
    text: str = "", preview: bool = False, model: str = "cat",
    weight_kg: float | None = None, export_mode: str = "model_and_lid", font: str = "Arial",
) -> tuple[str, bytes | bytearray, SizingInfo]:
    """Engrave custom text onto the selected urn/base and adaptively scale the matching lid."""
    if not preview and export_mode == "lid_only":
        base, _, sizing = _resolve_model_sizing(model, export_mode, weight_kg)
        clean_text = normalise_text(text, font)
        lid = base.get_lid_for_model(model)
        lid_rec = scale_records(lid["records"], scale_factor=float(sizing["scale"]), orig_center_xy=lid["center_xy"], target_center_xy=(128.0, 128.0))
        return clean_text, records_to_stl_bytes(lid_rec, f"Scaled Lid ({model}): {sizing['weightKg']}kg"), sizing

    t = time.time()
    base, cat_spec, sizing, clean_text, base_rec = _cut_base_for_text(text, model, weight_kg, export_mode, preview=preview, font=font)
    if preview:
        data, n_tris = assemble_preview_stl(base, model, cat_spec, base_rec, clean_text, sizing)
    else:
        data, n_tris = assemble_full_export_stl(base, model, export_mode, cat_spec, base_rec, clean_text, sizing)
    logger.info(
        "[engrave] %s/%s %s '%s' (%skg -> %smL, scale=%.3f, lid=dia %smm): %s tris, %.1f MB, %.1fs",
        model, export_mode, "preview" if preview else "full", clean_text,
        sizing["weightKg"], sizing["capacityMl"], sizing["scale"], sizing["lidDiamMm"],
        f"{n_tris:,}", len(data) / 1e6, time.time() - t,
    )
    return clean_text, data, sizing


def engrave_bambu_3mf(text: str = "", model: str = "cat", weight_kg: float | None = None, font: str = "Arial") -> tuple[str, bytes, SizingInfo]:
    """Boolean-engrave `text` and package Urn + flipped Lid into a ready-to-print Bambu `.3mf`."""
    t = time.time()
    base, cat_spec, sizing, clean_text, base_rec = _cut_base_for_text(text, model, weight_kg, "model_and_lid", preview=False, font=font)
    lid = base.get_lid_for_model(model)
    spec = base.get_spec(model) or MODEL_SPECS[model]
    data = _bambu_export_mod.assemble_bambu_3mf(
        model_id=model, urn_prefix=spec["file_prefix"], clean_text=clean_text, scale_factor=float(sizing["scale"]),
        base_rec=base_rec, base_z_shift=base.cat_z_shift,
        cat_body_rec=cat_spec["body_records"] if cat_spec is not None else None,
        cat_disc_rec=cat_spec["disc_records"] if cat_spec is not None else None,
        text_azimuth_rad=cat_spec["text_azimuth_rad"] if cat_spec is not None else 0.0,
        lid_rec=lid["records"], lid_center_xy=lid["center_xy"],
    )
    logger.info("[engrave-3mf] %s '%s' (%skg): %.1f MB in %.1fs", model, clean_text, sizing["weightKg"], len(data) / 1e6, time.time() - t)
    return clean_text, data, sizing


if __name__ == "__main__":  # quick CLI: python engraver.py "Charlie" [cat|scottish_fold|base] [weight_kg] [mode]
    import sys

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    a = sys.argv
    name, stl, info = engrave(a[1] if len(a) > 1 else "Charlie", model=a[2] if len(a) > 2 else "cat", weight_kg=float(a[3]) if len(a) > 3 else DEFAULT_WEIGHT_KG, export_mode=a[4] if len(a) > 4 else "model_and_lid")
    Path(__file__).with_name(f"{info['weightKg']}kg_{safe_filename_part(name)}.stl").write_bytes(stl)
    print("wrote", info)
