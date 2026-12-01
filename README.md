# Pet Urn Customizer

Local Python + Three.js application that engraves custom names into the curved base of 3D-printable Pet Urn Blanks (auto-discovering any `<Breed>_Complete_Blank.stl` + `<Breed>_Lid.stl` alongside `Base with Screw2.stl`), scales each urn and flipped print-ready lid to match the pet's live weight (`1.0–75.0 kg`), previews Model + Lid in 3D, and exports a single ready-to-print **Bambu Studio `.3mf`** file with external-only tree supports pre-configured.

Supports **Master Mode** (unlocked automatically when git-ignored `master.key` is present locally, with an in-app Master ↔ Licensee switcher and zero paywall) and **Licensee Mode** (default on distributed machines, charging a tiered EUR commission via Stripe Hosted Checkout before downloading).

## Setup (Developer / Master Workstation)
1. Install Python 3.10+ and dependencies:
   ```powershell
   pip install -r requirements.txt
   ```
2. Place STL assets in the project folder (`*.stl` files are git-ignored):
   - `Base with Screw2.stl`
   - Any `<Breed>_Complete_Blank.stl` + `<Breed>_Lid.stl` pairs (e.g., `Dachshund_Complete_Blank.stl` + `Dachshund_Lid.stl`)
3. Configure Stripe Checkout for Licensee testing & shipping:
   - Copy `stripe_config.example.json` to `stripe_config.json` (git-ignored) and paste a **Stripe Restricted Key** (`rk_live_...` or `rk_test_...`) with **Checkout Sessions: Write/Read** permissions only.
   - `master.key` (git-ignored, any non-empty secret string) unlocks the in-app **Mode: Master | Licensee** toggle on your workstation. **Never** ship `master.key` to licensees.

## Run
- **Developer mode:** `python server.py`, then open `http://127.0.0.1:8000`.
- **Desktop launcher (Windows, recommended for Licensee):** Double-click `Launch Pet Urn Customizer.bat`. On first launch it creates `.venv` and installs `requirements.txt`; on every launch it runs `updater.py` to pull code/manifest updates from GitHub and opens the UI in a standalone Edge/Chrome app window.

## Commission Tiers (EUR — Licensee Mode)
| Pet Weight | Commission | Stripe Checkout |
|---|---|---|
| `<= 6.0 kg` (`<= 13.2 lbs`) | `€3.20` | Hosted EUR checkout (`320` cents) |
| `6.1 – 10.0 kg` (`13.4 – 22.0 lbs`) | `€4.30` | Hosted EUR checkout (`430` cents) |
| `> 10.0 kg` (`> 22.0 lbs`) | `€6.00` | Hosted EUR checkout (`600` cents) |

## Packaging & Zero-Cost Updates
- **Build Licensee Windows ZIP (`dist/Pet_Urn_Customizer_Licensee_Windows.zip`):**
  ```powershell
  python build_licensee_package.py --include-live-stripe-config
  ```
  Bundles `Dachshund_Complete_Blank.stl`, `Dachshund_Lid.stl`, `Base with Screw2.stl`, app code, launcher scripts, and `stripe_config.json` while asserting `master.key` and `.paid_sessions.json` are excluded.
- **Publish New Breeds Over Time (`$0` cloud cost via GitHub Releases):**
  ```powershell
  python publish_breed_release.py <breed_slug> --tag models-v1
  git add models_manifest.json && git commit -m "chore: add <breed_slug> pack" && git push origin main
  ```
  `updater.py` automatically downloads new breeds listed in `models_manifest.json` on your friend's next launch with SHA-256 verification.

## Files
- `bambu_export.py`: parallel-DEFLATE Bambu `.3mf` assembler with collision-free plate layout, upright flipped lid, and external-only `tree(auto)` supports
- `licensing.py`: EUR commission calculation, `master.key` mode gate, and Stripe Checkout Session creation/verification
- `updater.py`: GitHub `main` code updater + `models_manifest.json` release pack downloader (HTTPS GitHub allowlist, zip-slip protection, SHA-256 checks)
- `publish_breed_release.py` & `build_licensee_package.py`: owner release & Windows distribution tools
- `Launch Pet Urn Customizer.bat` & `scripts/bootstrap_and_run.ps1`: single-click Windows bootstrapper and app-mode launcher
- `catalog.py`, `stl_io.py`, `engraver.py`, `server.py`, `index.html`: core catalog, STL/symmetry engine, HTTP API, and Three.js UI
- `tests/`: automated tests (`test_engraver.py`, `test_licensing.py`, `test_bambu_export.py`, `test_updater.py`)
