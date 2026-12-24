"""Package the Licensee Edition of Pet Urn Customizer and tiny launcher hotfix for Windows."""
from __future__ import annotations

import argparse
import json
import zipfile
from pathlib import Path

WORKSPACE_DIR = Path(__file__).resolve().parent
DIST_ZIP = WORKSPACE_DIR / "dist" / "Pet_Urn_Customizer_Licensee_Windows.zip"
HOTFIX_ZIP = WORKSPACE_DIR / "dist" / "Pet_Urn_Launcher_Hotfix.zip"

CODE_FILES = (
    "server.py",
    "studio.py",
    "engraver.py",
    "catalog.py",
    "stl_io.py",
    "bambu_export.py",
    "licensing.py",
    "updater.py",
    "model_downloads.py",
    "index.html",
    "requirements.txt",
    "models_manifest.json",
    "breed_catalog.json",
    "Launch Pet Urn Customizer.bat",
    "scripts/bootstrap_and_run.ps1",
)
MODEL_FILES = (
    "Base with Screw2.stl",
    "Dachshund_Complete_Blank.stl",
    "Dachshund_Lid.stl",
)
FORBIDDEN_NAMES_LOWER = frozenset({
    "master.key",
    ".paid_sessions.json",
    ".app_version.json",
    "server_error.log",
    "server_startup.log",
})

HOW_TO_RUN_TEXT = """Pet Urn Customizer - Licensee Edition (Windows)
=================================================

1. Extract this ZIP folder to a short path on your PC
   (for example: Desktop\\PetUrn or C:\\PetUrn — DO NOT run from inside WhatsApp/Downloads temp folders,
   though the launcher will automatically relocate to %LocalAppData%\\PetUrnCustomizer if needed).

2. Open stripe_config.json only if your licensor gave you a Stripe key to paste,
   or confirm it is already pre-filled before running.

3. Double-click:  Launch Pet Urn Customizer.bat
   - On the very first launch, it sets up Python dependencies (~2-3 minutes).
   - On every launch, it checks GitHub for any app or new breed updates automatically.
   - It opens the Customizer in its own desktop app window.

4. Customize & Download:
   - Choose your pet breed, set weight, type the pet's name, and Preview in 3D.
   - Click Pay & Download 3MF to complete the EUR commission checkout.
   - Your browser will automatically download the ready-to-print Bambu Studio .3mf
     (with external tree supports and handle-up Lid already configured).
"""


def build_hotfix_zip(out_zip: Path = HOTFIX_ZIP) -> Path:
    """Build a <10 KB ZIP containing updated launcher files to extract into an existing folder."""
    out_zip.parent.mkdir(parents=True, exist_ok=True)
    tmp_zip = out_zip.with_suffix(".zip.tmp")
    with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for rel in ("Launch Pet Urn Customizer.bat", "scripts/bootstrap_and_run.ps1"):
            src = WORKSPACE_DIR / rel
            if not src.is_file():
                raise FileNotFoundError(f"Missing required launcher file: {rel}")
            zf.write(src, arcname=rel)
    tmp_zip.replace(out_zip)
    return out_zip


def build_package(
    out_zip: Path = DIST_ZIP,
    include_live_stripe_config: bool = False,
    allow_test_stripe_key: bool = False,
) -> Path:
    """Create the Licensee Windows ZIP bundle and verify no master or secret keys leak."""
    out_zip.parent.mkdir(parents=True, exist_ok=True)
    tmp_zip = out_zip.with_suffix(".zip.tmp")

    with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        root_folder = "PetUrn"
        for rel in CODE_FILES:
            src = WORKSPACE_DIR / rel
            if not src.is_file():
                raise FileNotFoundError(f"Missing required code file: {rel}")
            zf.write(src, arcname=f"{root_folder}/{rel}")

        assets_dir = WORKSPACE_DIR / "assets"
        for asset in sorted(assets_dir.iterdir()):
            if asset.is_file():
                zf.write(asset, arcname=f"{root_folder}/assets/{asset.name}")

        for mname in MODEL_FILES:
            msrc = WORKSPACE_DIR / mname
            if not msrc.is_file():
                raise FileNotFoundError(f"Missing required model file: {mname}")
            zf.write(msrc, arcname=f"{root_folder}/{mname}")

        if include_live_stripe_config:
            stripe_src = WORKSPACE_DIR / "stripe_config.json"
            if not stripe_src.is_file():
                tmp_zip.unlink(missing_ok=True)
                raise FileNotFoundError("Aborted packaging: stripe_config.json not found for --include-live-stripe-config.")
        else:
            stripe_src = WORKSPACE_DIR / "stripe_config.example.json"
        stripe_cfg = json.loads(stripe_src.read_text("utf-8"))
        stripe_key = str(stripe_cfg.get("stripe_api_key", "")).strip()
        if stripe_key.startswith(("sk_live_", "sk_test_")):
            tmp_zip.unlink(missing_ok=True)
            raise RuntimeError("Aborted packaging: full Stripe secret key (sk_*) must NEVER be distributed; use rk_live_.")
        if include_live_stripe_config and stripe_key.startswith("rk_test_") and not allow_test_stripe_key:
            tmp_zip.unlink(missing_ok=True)
            raise RuntimeError("Aborted packaging: stripe_config.json contains rk_test_* (pass --allow-test-stripe-key to bundle test mode).")
        if not include_live_stripe_config and stripe_key.startswith(("rk_live_", "rk_test_")):
            tmp_zip.unlink(missing_ok=True)
            raise RuntimeError("Aborted packaging: stripe_config.example.json must not contain a real Stripe key.")

        zf.writestr(f"{root_folder}/stripe_config.json", json.dumps(stripe_cfg, indent=2) + "\n")
        zf.writestr(f"{root_folder}/HOW_TO_RUN.txt", HOW_TO_RUN_TEXT)

    with zipfile.ZipFile(tmp_zip, "r") as zf:
        for arc in zf.namelist():
            name_lower = Path(arc).name.lower()
            if name_lower in FORBIDDEN_NAMES_LOWER or name_lower.endswith(".tmp"):
                tmp_zip.unlink(missing_ok=True)
                raise RuntimeError(f"Aborted packaging: forbidden file found in archive: {arc}")

    tmp_zip.replace(out_zip)
    build_hotfix_zip()
    return out_zip


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Build Licensee Windows ZIP package + launcher hotfix ZIP.")
    parser.add_argument(
        "--include-live-stripe-config",
        action="store_true",
        help="Bundle your local stripe_config.json restricted key instead of the placeholder template.",
    )
    parser.add_argument(
        "--allow-test-stripe-key",
        action="store_true",
        help="Allow bundling an rk_test_* restricted key with --include-live-stripe-config.",
    )
    args = parser.parse_args()
    dest = build_package(
        include_live_stripe_config=args.include_live_stripe_config,
        allow_test_stripe_key=args.allow_test_stripe_key,
    )
    print(f"Built {dest} ({dest.stat().st_size / 1e6:.1f} MB)")
    if HOTFIX_ZIP.is_file():
        print(f"Built {HOTFIX_ZIP} ({HOTFIX_ZIP.stat().st_size / 1e3:.1f} KB)")
