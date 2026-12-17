"""Owner helper: package breed Blank+Lid STL pairs, upload to GitHub Releases, and update breed_catalog.json."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from typing import Any

import catalog
import stl_io

WORKSPACE_DIR = Path(__file__).resolve().parent
CATALOG_FILENAME = "breed_catalog.json"
REPO = "nsiqua/pet-urn-customizer"
_TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def discover_breed_pairs(workspace_dir: Path = WORKSPACE_DIR) -> tuple[list[tuple[str, str, Path, Path]], list[str]]:
    """Return `(model_id, file_prefix, blank_stl, lid_stl)` for complete pairs and `skipped` IDs missing a lid."""
    pairs: list[tuple[str, str, Path, Path]] = []
    skipped: list[str] = []
    for blank_path in sorted(workspace_dir.glob("*_Complete_Blank.stl"), key=lambda p: p.name.lower()):
        prefix = blank_path.stem[: -len("_Complete_Blank")]
        model_id = catalog.breed_slug_from_stem(prefix)
        lid_path = workspace_dir / f"{prefix}_Lid.stl"
        if not lid_path.is_file():
            skipped.append(model_id)
            continue
        pairs.append((model_id, prefix, blank_path, lid_path))
    return pairs, skipped


def _find_breed_pair(slug: str, workspace_dir: Path = WORKSPACE_DIR) -> tuple[str, str, Path, Path]:
    target = slug.strip().lower().replace(" ", "_")
    pairs, skipped = discover_breed_pairs(workspace_dir)
    for item in pairs:
        if item[0] == target or item[1].lower() == target:
            return item
    for item in pairs:
        if target in item[0] or target in item[1].lower():
            return item
    if target in skipped:
        raise FileNotFoundError(f"Matching lid not found for '{slug}'.")
    raise FileNotFoundError(f"No <Breed>_Complete_Blank.stl matched '{slug}'.")


def measure_breed_metadata(
    model_id: str,
    prefix: str,
    blank_path: Path,
    lid_path: Path,
    workspace_dir: Path,
) -> dict[str, Any]:
    """Measure exact Blank & Lid STL bounds and header capacity for `breed_catalog.json`."""
    head, blank_recs = stl_io.read_stl_records(blank_path)
    hdr = stl_io.parse_blank_header(head[:80])
    bv = blank_recs["v"].reshape(-1, 3)
    b_min, b_max = bv.min(axis=0), bv.max(axis=0)
    orig_diam_mm = round(max(float(b_max[0] - b_min[0]), float(b_max[1] - b_min[1]), 100.0), 2)
    orig_height_mm = round(float(b_max[2] - b_min[2]), 2)

    _, lid_recs = stl_io.read_stl_records(lid_path)
    lv = lid_recs["v"].reshape(-1, 3)
    l_min, l_max = lv.min(axis=0), lv.max(axis=0)
    lid_diam_mm = round(max(float(l_max[0] - l_min[0]), float(l_max[1] - l_min[1])), 2)
    lid_height_mm = round(float(l_max[2] - l_min[2]), 2)

    builtins = catalog.build_builtin_specs(
        workspace_dir, workspace_dir / "Base with Screw2.stl", workspace_dir / "Scottish_Fold_Lid.stl"
    )
    default_cap = builtins[model_id]["default_cap_ml"] if model_id in builtins else 250.0
    label = builtins[model_id]["label"] if model_id in builtins else catalog.format_breed_label(prefix, model_id)
    return {
        "id": model_id,
        "label": label,
        "category": catalog.classify_model_category(model_id),
        "origCapacityMl": round(float(hdr.get("cap_ml", default_cap)), 1),
        "origDiamMm": orig_diam_mm,
        "origHeightMm": orig_height_mm,
        "lidOrigDiamMm": lid_diam_mm,
        "lidOrigHeightMm": lid_height_mm,
        "typicalWeightKg": catalog.lookup_typical_weight_kg(model_id),
        "files": [blank_path.name, lid_path.name],
    }


def _get_existing_release_assets(tag: str) -> set[str] | None:
    res = subprocess.run(
        ["gh", "release", "view", tag, "-R", REPO, "--json", "assets"],
        capture_output=True, text=True, check=False,
    )
    if res.returncode != 0:
        return None
    try:
        data = json.loads(res.stdout or "{}")
        return {str(a.get("name") or "") for a in data.get("assets", []) if isinstance(a, dict)}
    except json.JSONDecodeError:
        return set()


def _upload_asset_with_retry(tag: str, zip_path: Path, release_exists: bool, retries: int = 2) -> None:
    cmd = (
        ["gh", "release", "upload", tag, str(zip_path), "--clobber", "-R", REPO]
        if release_exists
        else [
            "gh", "release", "create", tag, str(zip_path), "-R", REPO,
            "--title", "Pet Urn Breed Packs",
            "--notes", "On-demand downloadable breed STL packs for Pet Urn Customizer.",
        ]
    )
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        try:
            subprocess.run(cmd, check=True)
            return
        except subprocess.CalledProcessError as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(5)
    assert last_err is not None
    raise last_err


def _save_catalog_atomic(catalog_path: Path, tag: str, models_by_id: dict[str, dict[str, Any]]) -> None:
    payload = {
        "schema_version": 1,
        "release_tag": tag,
        "models": [models_by_id[k] for k in sorted(models_by_id.keys())],
    }
    tmp = catalog_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, catalog_path)


def main() -> int:
    parser = argparse.ArgumentParser(description="Package & publish breed packs to GitHub Releases.")
    parser.add_argument("breed", nargs="?", help="Breed name/slug (omit when using --all)")
    parser.add_argument("--all", action="store_true", help="Publish all complete <Breed>_Complete_Blank + _Lid pairs.")
    parser.add_argument("--tag", default="models-v1", help="GitHub Release tag for model packs")
    parser.add_argument("--resume", action="store_true", help="Skip breeds already in breed_catalog.json and release.")
    parser.add_argument("--keep-zips", action="store_true", help="Keep temporary dist/<breed>.zip files after upload.")
    parser.add_argument("--compress-level", type=int, default=4, choices=range(1, 10), help="ZIP deflate level (1-9).")
    args = parser.parse_args()
    if not _TAG_RE.match(args.tag):
        raise ValueError(f"Invalid release tag '{args.tag}': use alphanumeric characters, '.', '_', or '-' only.")
    if not args.all and not args.breed:
        parser.error("Provide a breed slug or pass --all.")

    if args.all:
        targets, skipped = discover_breed_pairs(WORKSPACE_DIR)
        for sk in skipped:
            print(f"SKIPPED {sk}: missing matching _Lid.stl")
    else:
        targets = [_find_breed_pair(args.breed, WORKSPACE_DIR)]

    catalog_path = WORKSPACE_DIR / CATALOG_FILENAME
    existing_doc = json.loads(catalog_path.read_text("utf-8")) if catalog_path.is_file() else {}
    models_by_id: dict[str, dict[str, Any]] = {
        str(m["id"]): m for m in existing_doc.get("models", []) if isinstance(m, dict) and m.get("id")
    }
    remote_assets = _get_existing_release_assets(args.tag)
    release_exists = remote_assets is not None
    dist_dir = WORKSPACE_DIR / "dist"
    dist_dir.mkdir(parents=True, exist_ok=True)

    for idx, (model_id, prefix, blank_path, lid_path) in enumerate(targets, start=1):
        clean_asset = re.sub(r"[^a-z0-9_]+", "_", prefix.lower()).strip("_") or model_id
        asset_name = f"{clean_asset}.zip"
        if args.resume and model_id in models_by_id and remote_assets is not None and asset_name in remote_assets:
            print(f"[{idx}/{len(targets)}] {model_id}: already published, skipping (--resume)")
            continue

        t0 = time.time()
        meta = measure_breed_metadata(model_id, prefix, blank_path, lid_path, WORKSPACE_DIR)
        zip_path = dist_dir / asset_name
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=args.compress_level) as zf:
            zf.write(blank_path, arcname=blank_path.name)
            zf.write(lid_path, arcname=lid_path.name)

        size_bytes = zip_path.stat().st_size
        hasher = hashlib.sha256()
        with zip_path.open("rb") as fh:
            while chunk := fh.read(4 * 1024 * 1024):
                hasher.update(chunk)
        sha = hasher.hexdigest()

        _upload_asset_with_retry(args.tag, zip_path, release_exists=release_exists)
        release_exists = True
        asset_url = f"https://github.com/{REPO}/releases/download/{args.tag}/{asset_name}"
        models_by_id[model_id] = {**meta, "asset_url": asset_url, "sha256": sha, "size_bytes": size_bytes}
        _save_catalog_atomic(catalog_path, args.tag, models_by_id)
        if not args.keep_zips:
            zip_path.unlink(missing_ok=True)
        print(f"[{idx}/{len(targets)}] Uploaded {asset_name} ({size_bytes / 1e6:.1f} MB) in {time.time() - t0:.1f}s")

    print(f"Updated {CATALOG_FILENAME} ({len(models_by_id)} breeds). Commit and push {CATALOG_FILENAME} cleanly.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
