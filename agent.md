# Agent Guidelines (`agent.md`)

> **Project:** Pet Urn Customizer (`pet-urn-customizer`)  
> **Stack:** Python 3.10+ (`numpy`, `trimesh`, `manifold3d`, `matplotlib`, `fonttools`), Vanilla JS + Three.js (`0.170.0`), Standard Library HTTP Server.

---

## 1. Purpose of This Document
Architecture rules, invariants, workflows, and security guardrails for agents working on `pet-urn-customizer`.

---

## 2. Codebase Map
| File | Role | Key Responsibilities |
|---|---|---|
| `catalog.py` | Dynamic Model Discovery | Auto-discovers `<Breed>_Complete_Blank.stl` + `<Breed>_Lid.stl` in `WORKSPACE_DIR`, provides verified 30-breed typical weights (`BREED_TYPICAL_WEIGHTS_KG`), and syncs `MODEL_SPECS`. |
| `stl_io.py` | STL I/O & Mesh Transforms | Reads/validates binary STL files, parses `BLANKv1` headers, flips lids 180° for printability (`flip_lid_for_printing()`), decimates previews, and transforms mesh arrays. |
| `engraver.py` | Core Geometry & CSG Engine | Loads/caches `Base with Screw2.stl`, lazy-loads breed blanks (`LRU=1`), computes conformal text cuts (`build_cutter`), and exposes `engrave()` + `engrave_bambu_3mf()`. Kept `< 800` lines. |
| `bambu_export.py` | Bambu `.3mf` Packager | Parallel-DEFLATE builds `.3mf` (`object_11.model` Lid + `object_12.model` Boolean-engraved Urn), collision-free plate layout (`compute_plate_layout`), external-only `tree(auto)` supports, and `enable_support="0"` on the Lid. |
| `licensing.py` | Paywall & Mode Gate | Enforces `master.key`-gated `master` vs `licensee` mode, EUR commission tiers, order fingerprinting (`compute_order_hash`), Stripe Checkout Session creation, and paid verification/caching (`.paid_sessions.json`). |
| `updater.py` | GitHub Auto-Updater | Startup code sync (`main.zip` or `git`) + `models_manifest.json` breed release downloader with HTTPS GitHub allowlist, atomic zip-slip rejection, SHA-256 verification, and protected-file preservation. |
| `server.py` | Local HTTP Server | Serves UI (`GET /`), `/api/status`, `/api/preview`, `/api/mode`, `/api/checkout/create`, `/api/checkout/session`, and `/api/engrave` (`.3mf`/`.stl`, with Licensee 402 paywall & localhost CSRF Origin checks). Hot-reloads Python modules while preserving `_base` and `_license_mgr`. |
| `index.html` | Single-Page Frontend | Mode toggle (only when `isMasterHost`), typical-weight & inline `#weightInput` (`1.0–75.0 kg`), dynamic `Commission (EUR)` vs `Urn & Lid Scale` card, single `Download Model and Lid` `.3mf` flow, and Stripe Checkout redirect/return handling. |
| `Launch Pet Urn Customizer.bat` + `scripts/bootstrap_and_run.ps1` | Desktop Launcher | Bootstraps `.venv` if needed, runs `updater.py`, starts `server.py`, and opens Edge/Chrome in standalone `--app` window mode. |
| `publish_breed_release.py` & `build_licensee_package.py` | Owner Distribution Tools | Uploads breed `.zip` packs to GitHub Releases (`models_manifest.json`) and builds `dist/Pet_Urn_Customizer_Licensee_Windows.zip` without leaking `master.key`. |

---

## 3. Critical Technical & Security Invariants (DO NOT BREAK)

### 3.1 Geometry, Orientation & Single-Plate Coordinates
- **Do Not Boolean CSG Breed Bodies:** Always perform boolean CSG on `Base with Screw2.stl` (`3,684,056` tris) or `base.preview`.
- **Canonical Lid vs Flipped Runtime Lid:** `<Breed>_Lid.stl` on disk stores raw orientation; `Base._load_lid()` calls `flip_lid_for_printing()` once on load (`Z = 0` flat back face, handle facing `+Z`). Therefore `bambu_export.py` MUST keep `lid_rec` upright (`1 0 0 0 1 0 0 0 1 ...` in `<build>`) and must NEVER double-flip it.
- **Keep Urn Facing Plate Front (`-Y`):** `bambu_export.py` rotates cat/dog urns by `-pi/2 - text_azimuth_rad` (and standalone base by `pi`) so engraved text faces `-Y` (Bambu Studio camera Front).

### 3.2 Licensing, Secrets & Network Boundaries
- **Public Repo (`nsiqua/pet-urn-customizer`):** NEVER commit `*.stl`, `*.3mf`, `*.zip`, `stripe_config.json`, `master.key`, `.paid_sessions.json`, `.app_version.json`, or `dist/`.
- **Host-Locked Mode Control:** Without non-empty `master.key` on disk, `LicenseManager` MUST stay locked in `licensee` mode and `/api/mode` MUST return `403`.
- **Stripe Payment Enforcement:** In `licensee` mode, `POST /api/engrave` MUST reject `exportMode != "model_and_lid"` (`400`) and verify `checkoutSessionId` against Stripe (`402` if missing/unpaid/underpaid/hash-mismatched) BEFORE running expensive CSG/3MF generation.
- **No Live Port Probing or Server Ownership:** Never run `server.py` on `:8000` from Antigravity. Unit tests MUST bind `("127.0.0.1", 0)`.

### 3.3 Updater Security
- `updater.py` MUST allowlist only `https://` URLs on GitHub hosts, validate ALL zip entries for `..` / path escape BEFORE writing to disk, never overwrite `PROTECTED_LOCAL_FILES` or `*.stl`, and verify `sha256` on model packs before replacing `.stl` files.
