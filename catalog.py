"""Dynamic `<Breed>_Complete_Blank.stl` & `<Breed>_Lid.stl` catalog discovery for Pet Urn Customizer."""
from __future__ import annotations

import json
import re
import sys
import urllib.parse
from pathlib import Path
from typing import Any, TypedDict

import numpy as np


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


class _CachedMesh(TypedDict, total=False):
    studio_mesh: tuple[np.ndarray, np.ndarray, np.ndarray]


class CatModelData(_CachedMesh):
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


class CatalogItem(TypedDict):
    id: str
    label: str
    category: str
    available: bool
    revision: str
    origCapacityMl: float
    origDiamMm: float
    origHeightMm: float
    lidOrigDiamMm: float
    lidOrigHeightMm: float
    typicalWeightKg: float


DEFAULT_TYPICAL_WEIGHT_KG = 4.5

BREED_TYPICAL_WEIGHTS_KG: dict[str, float] = {
    # 15 Catalog Cat Breeds + aliases
    "cat": 4.5, "domestic_shorthair": 4.5, "shorthair": 4.5,
    "longhair": 4.8, "domestic_longhair": 4.8,
    "ragdoll": 6.8, "maine_coon": 7.5, "persian": 4.5, "devon_rex": 3.5,
    "exotic_shorthair": 4.8, "british_shorthair": 5.5, "abyssinian": 3.8,
    "scottish_fold": 4.5, "siberian": 6.0, "sphynx": 4.1, "bengal": 5.2,
    "siamese": 3.8, "norwegian": 6.2, "norwegian_forest": 6.2,
    "birman": 4.8, "russian_blue": 4.5, "oriental_shorthair": 4.0, "oriental": 4.0,
    "cornish_rex": 3.5, "burmese": 4.5, "american_shorthair": 5.0, "himalayan": 4.5,
    "chartreux": 5.2, "savannah": 7.0, "manx": 4.5, "tonkinese": 4.2, "somali": 4.2,
    "turkish_angora": 4.0, "turkish_van": 6.0, "bombay": 4.2, "balinese": 4.0, "munchkin": 3.4,
    # 15 Catalog Dog Breeds + aliases
    "french_bulldog": 10.5, "frenchie": 10.5,
    "labrador": 32.0, "labrador_retriever": 32.0,
    "golden_retriever": 30.0,
    "german_shepherd": 34.0,
    "dachshund": 9.5,
    "poodle": 23.0, "standard_poodle": 23.0, "miniature_poodle": 6.8, "toy_poodle": 3.2,
    "beagle": 11.0,
    "rottweiler": 48.0,
    "german_shorthaired_pointer": 26.0,
    "bulldog": 21.5, "english_bulldog": 21.5,
    "cane_corso": 47.0,
    "cavalier_king_charles": 7.0, "cavalier": 7.0,
    "yorkshire_terrier": 2.8, "yorkie": 2.8,
    "australian_shepherd": 24.0,
    "doberman": 36.0, "doberman_pinscher": 36.0,
    "chihuahua": 2.5, "pomeranian": 2.8, "maltese": 3.5, "papillon": 4.0,
    "havanese": 5.0, "bichon_frise": 5.5, "pekingese": 5.5, "italian_greyhound": 4.5,
    "jack_russell": 6.5, "miniature_schnauzer": 7.0, "schnauzer": 7.0, "westie": 7.5,
    "pug": 7.5, "shih_tzu": 6.0, "boston_terrier": 8.0, "shiba_inu": 9.5,
    "cocker_spaniel": 11.5, "corgi": 12.0, "husky": 23.0, "siberian_husky": 23.0,
    "boxer": 29.0, "great_dane": 60.0,
}


def lookup_typical_weight_kg(slug: str) -> float:
    """Return verified veterinary typical adult weight (kg) for a breed slug."""
    norm = re.sub(r"[^a-z0-9]+", "_", str(slug or "").lower()).strip("_")
    if norm in BREED_TYPICAL_WEIGHTS_KG:
        return BREED_TYPICAL_WEIGHTS_KG[norm]
    if len(norm) >= 3:
        for key in sorted(BREED_TYPICAL_WEIGHTS_KG.keys(), key=len, reverse=True):
            if key != "cat" and (key in norm or norm in key):
                return BREED_TYPICAL_WEIGHTS_KG[key]
    return DEFAULT_TYPICAL_WEIGHT_KG


KNOWN_CAT_SLUGS: frozenset[str] = frozenset({
    "cat", "domestic_shorthair", "scottish_fold", "siberian", "sphynx", "bengal",
    "siamese", "norwegian", "norwegian_forest", "maine_coon", "persian", "ragdoll",
    "british_shorthair", "abyssinian", "birman", "russian_blue", "oriental_shorthair",
    "oriental", "devon_rex", "cornish_rex", "burmese", "exotic_shorthair",
    "american_shorthair", "himalayan", "chartreux", "savannah", "manx", "tonkinese",
    "somali", "turkish_angora", "turkish_van", "bombay", "balinese", "munchkin", "longhair",
})

KNOWN_DOG_SLUGS: frozenset[str] = frozenset({
    "dachshund", "french_bulldog", "frenchie", "bulldog", "english_bulldog", "cane_corso",
    "cavalier_king_charles", "cavalier", "yorkshire_terrier", "yorkie", "australian_shepherd",
    "doberman", "doberman_pinscher", "labrador", "labrador_retriever", "golden_retriever", "german_shepherd",
    "poodle", "standard_poodle", "toy_poodle", "miniature_poodle", "beagle", "rottweiler",
    "german_shorthaired_pointer", "chihuahua", "pomeranian", "maltese", "papillon",
    "havanese", "bichon_frise", "pekingese", "italian_greyhound", "jack_russell",
    "miniature_schnauzer", "schnauzer", "westie", "pug", "shih_tzu", "boston_terrier",
    "shiba_inu", "cocker_spaniel", "corgi", "husky", "siberian_husky", "boxer", "great_dane",
})


def breed_slug_from_stem(raw_stem: str) -> str:
    """Normalize a `<Breed>` filename stem into a stable lowercase model ID."""
    slug = re.sub(r"[^a-z0-9]+", "_", raw_stem.lower()).strip("_")
    if slug in ("domestic_shorthair", "domestic_shorthair_cat"):
        return "cat"
    return slug or "custom_urn"


def classify_model_category(slug: str) -> str:
    """Classify a model slug into `'base'`, `'cat'`, `'dog'`, or `'other'`."""
    norm = re.sub(r"[^a-z0-9]+", "_", str(slug or "").lower()).strip("_")
    if norm == "base":
        return "base"
    parts = set(norm.split("_"))
    if norm in KNOWN_CAT_SLUGS or "cat" in parts:
        return "cat"
    if norm in KNOWN_DOG_SLUGS or "dog" in parts:
        return "dog"
    if any(len(k) >= 4 and k != "cat" and norm.startswith(f"{k}_") for k in KNOWN_CAT_SLUGS):
        return "cat"
    if any(len(k) >= 4 and norm.startswith(f"{k}_") for k in KNOWN_DOG_SLUGS):
        return "dog"
    return "other"


def format_breed_label(raw_stem: str, slug: str) -> str:
    """Build a human-friendly dropdown label (`<Breed> Cat/Dog/Pet Urn (Complete)`)."""
    pretty = " ".join(part for part in raw_stem.replace("_", " ").replace("-", " ").split())
    if not pretty:
        pretty = slug.replace("_", " ").title()
    elif pretty.islower() or pretty.isupper():
        pretty = pretty.title()
    if slug in KNOWN_CAT_SLUGS or "cat" in slug.split("_"):
        kind = "Cat Urn" if "urn" not in pretty.lower() else ""
    elif slug in KNOWN_DOG_SLUGS or "dog" in slug.split("_"):
        kind = "Dog Urn" if "urn" not in pretty.lower() else ""
    else:
        kind = "Pet Urn" if "urn" not in pretty.lower() else ""
    full_title = f"{pretty} {kind}".strip() if kind else pretty
    return f"{full_title} (Complete)"


_CAT_BLANK_NAMES = ("Domestic_Shorthair_Complete_Blank.stl", "Domestic ShortHair_Complete_Blank.stl")


def build_builtin_specs(workspace_dir: Path, base_stl: Path, default_lid_stl: Path) -> dict[str, ModelSpec]:
    """Return the canonical built-in model specs (8 core cat breeds + standalone base)."""
    canonical, legacy = (workspace_dir / name for name in _CAT_BLANK_NAMES)
    cat_path = legacy if not canonical.is_file() and legacy.is_file() else canonical
    return {
        "cat": {
            "id": "cat",
            "label": "Domestic Shorthair Cat Urn (Complete)",
            "file_prefix": "Domestic_Shorthair_Urn",
            "stl_path": cat_path,
            "lid_path": workspace_dir / "Domestic_Shorthair_Lid.stl",
            "default_cap_ml": 455.7,
            "default_diam_mm": 100.0,
            "default_height_mm": 145.11,
            "is_breed": True,
        },
        "scottish_fold": {
            "id": "scottish_fold",
            "label": "Scottish Fold Cat Urn (Complete)",
            "file_prefix": "Scottish_Fold_Urn",
            "stl_path": workspace_dir / "Scottish_Fold_Complete_Blank.stl",
            "lid_path": default_lid_stl,
            "default_cap_ml": 507.7,
            "default_diam_mm": 100.0,
            "default_height_mm": 149.48,
            "is_breed": True,
        },
        "siberian": {
            "id": "siberian",
            "label": "Siberian Cat Urn (Complete)",
            "file_prefix": "Siberian_Urn",
            "stl_path": workspace_dir / "Siberian_Complete_Blank.stl",
            "lid_path": workspace_dir / "Siberian_Lid.stl",
            "default_cap_ml": 371.5,
            "default_diam_mm": 100.0,
            "default_height_mm": 137.63,
            "is_breed": True,
        },
        "sphynx": {
            "id": "sphynx",
            "label": "Sphynx Cat Urn (Complete)",
            "file_prefix": "Sphynx_Urn",
            "stl_path": workspace_dir / "Sphynx_Complete_Blank.stl",
            "lid_path": workspace_dir / "Sphynx_Lid.stl",
            "default_cap_ml": 275.2,
            "default_diam_mm": 100.0,
            "default_height_mm": 163.07,
            "is_breed": True,
        },
        "bengal": {
            "id": "bengal",
            "label": "Bengal Cat Urn (Complete)",
            "file_prefix": "Bengal_Urn",
            "stl_path": workspace_dir / "Bengal_Complete_Blank.stl",
            "lid_path": workspace_dir / "Bengal_Lid.stl",
            "default_cap_ml": 268.7,
            "default_diam_mm": 100.0,
            "default_height_mm": 150.47,
            "is_breed": True,
        },
        "siamese": {
            "id": "siamese",
            "label": "Siamese Cat Urn (Complete)",
            "file_prefix": "Siamese_Urn",
            "stl_path": workspace_dir / "Siamese_Complete_Blank.stl",
            "lid_path": workspace_dir / "Siamese_Lid.stl",
            "default_cap_ml": 249.4,
            "default_diam_mm": 100.0,
            "default_height_mm": 158.65,
            "is_breed": True,
        },
        "norwegian": {
            "id": "norwegian",
            "label": "Norwegian Cat Urn (Complete)",
            "file_prefix": "Norwegian_Urn",
            "stl_path": workspace_dir / "Norwegian_Complete_Blank.stl",
            "lid_path": workspace_dir / "Norwegian_Lid.stl",
            "default_cap_ml": 353.4,
            "default_diam_mm": 100.0,
            "default_height_mm": 133.11,
            "is_breed": True,
        },
        "maine_coon": {
            "id": "maine_coon",
            "label": "Maine Coon Cat Urn (Complete)",
            "file_prefix": "Maine_Coon_Urn",
            "stl_path": workspace_dir / "Maine_Coon_Complete_Blank.stl",
            "lid_path": workspace_dir / "Maine_Coon_Lid.stl",
            "default_cap_ml": 346.6,
            "default_diam_mm": 100.0,
            "default_height_mm": 151.82,
            "is_breed": True,
        },
        "base": {
            "id": "base",
            "label": "Blank Base Only (with Screw)",
            "file_prefix": "Base",
            "stl_path": base_stl,
            "lid_path": default_lid_stl,
            "default_cap_ml": 467.2,
            "default_diam_mm": 99.36,
            "default_height_mm": 11.80,
            "is_breed": False,
        },
    }


def sync_discovered_specs(
    specs_dict: dict[str, ModelSpec],
    scan_dir: Path,
    base_stl: Path,
    default_lid_stl: Path,
) -> tuple[str, ...]:
    """Refresh `specs_dict` in-place with all `<Breed>_Complete_Blank.stl` files in `scan_dir`.

    Preserves canonical built-in ordering first, appends dynamically discovered breeds sorted by
    label, and keeps `"base"` last so `MappingProxyType(specs_dict)` stays live across callers.
    """
    builtins = build_builtin_specs(scan_dir, base_stl, default_lid_stl)
    base_spec = builtins.pop("base")
    known_paths = {spec["stl_path"].name.lower() for spec in builtins.values()}
    known_paths.update(name.lower() for name in _CAT_BLANK_NAMES)

    dynamic: list[ModelSpec] = []
    if scan_dir.exists() and scan_dir.is_dir():
        for stl_file in sorted(scan_dir.iterdir(), key=lambda p: p.name.lower()):
            name_low = stl_file.name.lower()
            if not stl_file.is_file() or not name_low.endswith("_complete_blank.stl"):
                continue
            if name_low in known_paths:
                continue
            raw_stem = stl_file.name[: -len("_Complete_Blank.stl")]
            slug = breed_slug_from_stem(raw_stem)
            if slug in builtins or slug == "base":
                continue
            safe_prefix = re.sub(r"[^A-Za-z0-9_]+", "_", raw_stem).strip("_") or "Custom"
            dynamic.append({
                "id": slug,
                "label": format_breed_label(raw_stem, slug),
                "file_prefix": f"{safe_prefix}_Urn",
                "stl_path": stl_file,
                "lid_path": scan_dir / f"{raw_stem}_Lid.stl",
                "default_cap_ml": 250.0,
                "default_diam_mm": 100.0,
                "default_height_mm": 140.0,
                "is_breed": True,
            })

    dynamic.sort(key=lambda item: item["label"].lower())
    ordered: dict[str, ModelSpec] = dict(builtins)
    for spec in dynamic:
        ordered[spec["id"]] = spec
    ordered["base"] = base_spec

    if list(specs_dict.keys()) != list(ordered.keys()) or specs_dict != ordered:
        specs_dict.clear()
        specs_dict.update(ordered)
    return tuple(k for k, sp in specs_dict.items() if sp["is_breed"])


def delete_model_files(base_obj: Any, model_id: str) -> dict[str, Any]:
    """Permanently delete a breed's `<Breed>_Complete_Blank.stl` (and dedicated `<Breed>_Lid.stl`) from disk."""
    if not isinstance(model_id, str) or not model_id.strip():
        raise ValueError("Model ID is required.")
    clean_id = model_id.strip()
    if clean_id == "base":
        raise ValueError("Cannot remove the built-in base model.")

    with base_obj._model_lock:
        base_obj._ensure_hotload_attrs()
        base_obj._refresh_catalog_unlocked()

        blank_path = base_obj._model_paths.get(clean_id)
        spec = base_obj._specs.get(clean_id)
        if blank_path is None or spec is None or not spec.get("is_breed"):
            raise FileNotFoundError(f"Model '{clean_id}' not found.")

        scan_dir = base_obj._scan_dir.resolve()
        base_stl = base_obj._base_path.resolve()
        default_lid = base_obj._default_lid_path.resolve()
        resolved_blank = blank_path.resolve()
        if (
            resolved_blank.parent != scan_dir
            or resolved_blank == base_stl
            or not resolved_blank.name.lower().endswith("_complete_blank.stl")
            or not resolved_blank.is_file()
        ):
            raise ValueError("Refusing to delete file outside model directory.")

        lid_path = (base_obj._configured_lid_paths or {}).get(clean_id, spec["lid_path"])
        resolved_lid = lid_path.resolve()
        kept_shared_default_lid = resolved_lid == default_lid
        delete_lid = (
            not kept_shared_default_lid
            and resolved_lid.parent == scan_dir
            and resolved_lid != base_stl
            and resolved_lid.name.lower().endswith("_lid.stl")
            and resolved_lid.is_file()
        )

        deleted_files: list[str] = []
        resolved_blank.unlink()
        deleted_files.append(resolved_blank.name)
        if delete_lid:
            resolved_lid.unlink()
            deleted_files.append(resolved_lid.name)

        for cache in (
            base_obj._model_paths,
            base_obj._breed_meta,
            base_obj.cat_models,
            base_obj._breed_lru,
            base_obj._blank_stats,
            base_obj.lids,
            base_obj._lid_stats,
        ):
            cache.pop(clean_id, None)
        if not getattr(base_obj, "_auto_discover", True):
            base_obj._configured_model_paths.pop(clean_id, None)

        base_obj._refresh_catalog_unlocked()
        return {
            "removedModel": clean_id,
            "removedLabel": spec["label"],
            "deletedFiles": deleted_files,
            "keptSharedDefaultLid": kept_shared_default_lid,
        }


def handle_delete_model_post(handler: Any, server_mod: Any, eng: Any, lic: Any) -> None:
    """Handle `POST /api/models/delete` with strict Master-only authorization."""
    if not (lic.is_master_host and lic.app_mode == "master"):
        return handler._error(403, "Removing models is only allowed in Master mode.")
    try:
        payload = server_mod._read_json_object(handler.headers, handler.rfile)
        model_id = payload.get("model", "")
        if not isinstance(model_id, str):
            raise eng.EngraveError("Field 'model' must be a string.")
        base_obj = eng._base
        if base_obj is None:
            return handler._error(503, "Models are still loading.")
        result = delete_model_files(base_obj, model_id)
        snap = base_obj.get_status_snapshot()
        return handler._send(
            200,
            json.dumps({**result, "models": snap["models"]}).encode("utf-8"),
            "application/json",
            {"Cache-Control": "no-store"},
        )
    except FileNotFoundError as exc:
        return handler._error(404, str(exc))
    except (ValueError, eng.EngraveError) as exc:
        return handler._error(400, str(exc))
    except OSError as exc:
        rec_fn = getattr(server_mod, "_record_server_error", None)
        msg = rec_fn("delete_model", exc) if callable(rec_fn) else f"Internal error removing model: {exc}"
        return handler._error(500, msg)


def _hot_patch_running_server(modules: list[Any] | None = None) -> None:
    """Hot-patch pre-existing `server.py` handlers on reload so `POST /api/models/delete` works without a restart."""
    targets = (
        modules
        if modules is not None
        else [m for name in ("__main__", "server") if (m := sys.modules.get(name)) is not None]
    )
    for mod in targets:
        handler_cls = getattr(mod, "Handler", None)
        if handler_cls is None or getattr(handler_cls, "_supports_model_delete_native", False):
            continue
        required = ("_is_valid_local_host", "_is_trusted_local_origin", "_read_json_object", "_current_engraver", "_license_mgr")
        if not all(hasattr(mod, attr) for attr in required):
            continue
        orig_do_post = getattr(handler_cls, "_orig_unpatched_do_post", handler_cls.do_POST)
        handler_cls._orig_unpatched_do_post = orig_do_post

        def _patched_do_post(self: Any, _orig: Any = orig_do_post, _mod: Any = mod) -> None:
            path = urllib.parse.urlsplit(getattr(self, "path", "")).path
            if path == "/api/models/delete":
                srv_port = self.server.server_address[1]
                if not _mod._is_valid_local_host(self.headers, srv_port) or not _mod._is_trusted_local_origin(
                    self.headers, srv_port
                ):
                    return self._error(403, "Forbidden cross-origin request.")
                eng = _mod._current_engraver()
                lic = _mod._license_mgr
                cat_mod = getattr(eng, "_catalog_mod", None)
                del_fn = getattr(cat_mod, "handle_delete_model_post", handle_delete_model_post)
                return del_fn(self, _mod, eng, lic)
            return _orig(self)

        handler_cls.do_POST = _patched_do_post


try:
    _hot_patch_running_server()
except Exception:
    pass


__all__ = [
    "BREED_TYPICAL_WEIGHTS_KG",
    "CatalogItem",
    "CatModelData",
    "DEFAULT_TYPICAL_WEIGHT_KG",
    "KNOWN_CAT_SLUGS",
    "KNOWN_DOG_SLUGS",
    "LidData",
    "ModelSpec",
    "SizingInfo",
    "breed_slug_from_stem",
    "build_builtin_specs",
    "classify_model_category",
    "delete_model_files",
    "format_breed_label",
    "handle_delete_model_post",
    "lookup_typical_weight_kg",
    "sync_discovered_specs",
]
