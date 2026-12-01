"""Owner helper: package a breed's Blank+Lid STL pair, upload to GitHub Releases, and update models_manifest.json."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import zipfile
from pathlib import Path

WORKSPACE_DIR = Path(__file__).resolve().parent
MANIFEST_PATH = WORKSPACE_DIR / "models_manifest.json"
REPO = "nsiqua/pet-urn-customizer"
_TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def _find_breed_files(slug: str) -> tuple[str, Path, Path]:
    target = slug.strip().lower().replace(" ", "_")
    blanks = sorted(WORKSPACE_DIR.glob("*_Complete_Blank.stl"))
    matched = next((b for b in blanks if b.stem[: -len("_Complete_Blank")].lower() == target), None)
    if matched is None:
        matched = next((b for b in blanks if target in b.stem[: -len("_Complete_Blank")].lower()), None)
    if matched is None:
        raise FileNotFoundError(f"No <Breed>_Complete_Blank.stl matched '{slug}'")
    prefix = matched.stem[: -len("_Complete_Blank")]
    lid = WORKSPACE_DIR / f"{prefix}_Lid.stl"
    if not lid.is_file():
        raise FileNotFoundError(f"Matching lid not found: {lid.name}")
    return prefix.lower(), matched, lid


def main() -> int:
    parser = argparse.ArgumentParser(description="Package & publish a breed pack to GitHub Releases.")
    parser.add_argument("breed", help="Breed name/slug (e.g. dachshund, beagle, golden_retriever)")
    parser.add_argument("--tag", default="models-v1", help="GitHub Release tag for model packs")
    args = parser.parse_args()
    if not _TAG_RE.match(args.tag):
        raise ValueError(f"Invalid release tag '{args.tag}': use alphanumeric characters, '.', '_', or '-' only.")

    breed_id, blank_path, lid_path = _find_breed_files(args.breed)
    dist_dir = WORKSPACE_DIR / "dist"
    dist_dir.mkdir(parents=True, exist_ok=True)
    zip_path = dist_dir / f"{breed_id}.zip"

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        zf.write(blank_path, arcname=blank_path.name)
        zf.write(lid_path, arcname=lid_path.name)

    sha = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    view = subprocess.run(["gh", "release", "view", args.tag, "-R", REPO], capture_output=True, text=True, check=False)
    if view.returncode != 0:
        subprocess.run(
            ["gh", "release", "create", args.tag, str(zip_path), "-R", REPO, "--title", "Pet Urn Breed Packs", "--notes", "Auto-updated breed STL packs"],
            check=True,
        )
    else:
        subprocess.run(["gh", "release", "upload", args.tag, str(zip_path), "--clobber", "-R", REPO], check=True)

    asset_url = f"https://github.com/{REPO}/releases/download/{args.tag}/{zip_path.name}"
    manifest = json.loads(MANIFEST_PATH.read_text("utf-8")) if MANIFEST_PATH.is_file() else {"schema_version": 1, "models": []}
    models = [m for m in manifest.get("models", []) if m.get("id") != breed_id]
    models.append({
        "id": breed_id,
        "asset_url": asset_url,
        "sha256": sha,
        "files": [blank_path.name, lid_path.name],
    })
    manifest["models"] = sorted(models, key=lambda m: str(m["id"]))
    MANIFEST_PATH.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    print(f"Uploaded {zip_path.name} ({zip_path.stat().st_size / 1e6:.1f} MB) -> {asset_url}")
    print("Updated models_manifest.json. Commit and push models_manifest.json to deliver it on your friend's next launch!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
