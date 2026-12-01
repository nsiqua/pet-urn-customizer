# Agent Guidelines (`agent.md`)

> **Project:** Pet Urn Customizer (`pet-urn-customizer`)  
> **Stack:** Python 3.10+ (`numpy`, `trimesh`, `manifold3d`, `matplotlib`, `fonttools`), Vanilla JS + Three.js (`0.170.0`), Standard Library HTTP Server.

---

## 1. Purpose of This Document
This file defines the architecture rules, invariants, workflows, and guardrails for AI agents working on the `pet-urn-customizer` repository. Read `memory.md` and `prd.md` before planning or making structural changes.

---

## 2. Codebase Map
| File | Role | Key Responsibilities |
|---|---|---|
| `catalog.py` | Dynamic Model Discovery | Auto-discovers any `<Breed>_Complete_Blank.stl` + `<Breed>_Lid.stl` files in `WORKSPACE_DIR`, classifies Cat/Dog/Pet labels (`KNOWN_CAT_SLUGS` / `KNOWN_DOG_SLUGS`), and syncs `MODEL_SPECS` in-place while keeping `"base"` last. |
| `stl_io.py` | STL I/O & Mesh Transforms | Reads/validates binary STL files, parses `BLANKv1` headers, sanitizes filename components, serializes STL byte payloads, decimates preview meshes, and assembles preview/full STLs. |
| `engraver.py` | Core Geometry & CSG Engine | Loads & caches base, screw-cover lid, and breed blanks, live-scans new/overwritten STL files via `Base.refresh_catalog()` (`st_mtime_ns`, `st_size`), measures outer wall profile $r(z)$, detects facial symmetry, scales urn & lid by weight, and cuts surface-normal text (`build_cutter`). |
| `server.py` | Local HTTP Server | Serves `index.html` (`GET /`), hot-scanned model catalog & readiness (`GET /api/status` with `Cache-Control: no-store`), fast combined Model + Lid preview (`POST /api/preview`), and full-resolution downloads (`POST /api/engrave`). Hot-reloads `engraver.py`, `catalog.py`, and `stl_io.py`. |
| `index.html` | Single-Page Frontend | Dark-mode UI with auto-refreshed Breed/Model Selector (syncs on page load and browser tab `focus`/`visibilitychange`), Pet Weight Slider (`1.5–12.0 kg`), live Urn + Lid dimension cards, 3D side-by-side Model + Lid preview, and 3 download options. |
| `tests/test_engraver.py` | Automated Tests | Unit and HTTP API integration tests covering `BLANKv1` parsing, multi-breed loading, symmetry alignment, adaptive lid scaling, and all 3 export modes. |
| `requirements.txt` | Python Dependencies | `numpy>=2.0`, `trimesh>=4.0`, `manifold3d>=3.0`, `matplotlib>=3.8`, `fonttools>=4.40`. |
| `README.md` | User Documentation | Setup, CLI usage, model table, and high-level explanation. |

---

## 3. Critical Technical Invariants (DO NOT BREAK)

### 3.1 Do Not Run Boolean CSG on the Cat Body Mesh
- Breed blanks (e.g. `Domestic_Shorthair_Complete_Blank.stl`, ~290 MB, 5.80M triangles, `BLANKv1` header) contain non-manifold sculpted geometry in the cat body (first `body_tris` triangles).
- **Always** perform boolean CSG exclusively on the manifold base mesh (`Base with Screw2.stl`, 3,679,726 triangles) or its revolved preview proxy (`base.preview`).
- Reassemble the full Cat Urn by transforming the engraved base records via `stl_io.transform_base_records_to_cat_space()` and concatenating with the scaled `cat_body_records` and `cat_disc_records`.

### 3.2 Preserve In-Memory Mesh Caching & Hot-Reload
- Loading `Base with Screw2.stl` takes **~12 seconds**; breed blanks are loaded lazily on first use (~2–4 s each, 1-breed LRU cache).
- `server.py` uses `_current_engraver()` to reload `engraver.py` without re-reading the STL files from disk by migrating `engraver._base` across reloads.
- If you add new attributes to `Base.__init__()`, ensure `_current_engraver()` backfills or initializes them when hot-reloading an existing `cached_base` instance (or document when a server restart is required).

### 3.3 Pre-Compensate Cutter Dimensions for Scaling
- Boolean subtraction occurs in the **unscaled** `Base` coordinate frame; uniform scaling by `scale_factor` ($s$) happens during STL record export.
- Any physical dimension target on the final printed model (e.g., `CAP_HEIGHT = 10.0 mm`, `DEPTH = 1.0 mm`, `EDGE_MARGIN = 0.3 mm`, `OVERSHOOT = 1.0 mm`, `REFINE_LEN = 0.4 mm`) **must** be divided by `scale_factor` when constructing the cutter in unscaled space.

### 3.4 Coordinate Frame Conventions
- **Units:** Millimetres (`mm`) everywhere.
- **Slicer / Three.js Convention:** **Z-up**.
- **Base Local Frame (`Base with Screw2.stl`):** Centered at $XY = (0, 0)$, $Z \in [-5.7975, +6.0025]\text{ mm}$. Front engraving angle `FRONT_ANGLE = 0.0` places text on the $+Y$ side reading left-to-right when viewed from $+Y$.
- **Cat Urn Full Export Frame:** Centered on a standard build plate at $XY = (128.0, 128.0)\text{ mm}$, with bottom at $Z = 0.0\text{ mm}$ (`cat_z_shift = -z_min = +5.797501 mm`).
- **Cat Urn Preview Frame:** Centered at $XY = (0.0, 0.0)\text{ mm}$, $Z \ge 0.0\text{ mm}$, and rotated in XY so the cat's face and engraving face $+Y$ toward the Three.js camera.

### 3.5 Git & Large File Hygiene
- **Never commit `.stl` files.** All `*.stl` and `*.STL` files are git-ignored because source models are proprietary and exceed GitHub's 100 MB limit (~184 MB and ~377 MB), and generated STLs are build artifacts.
- Keep `memory.md`, `agent.md`, `prd.md`, and `README.md` synchronized when parameters, API contracts, or features change.

---

## 4. Development & Verification Workflows

### Running the Web Server
```powershell
python server.py
# Opens on http://localhost:8000 (127.0.0.1:8000)
```

### Running CLI Engraving Tests
```powershell
# Full Cat Urn with default weight (4.5 kg)
python engraver.py "Charlie" cat 4.5

# Standalone Base with custom weight (6.0 kg)
python engraver.py "Charlie" base 6.0
```

### Performance Targets
- **Startup Model Load:** $\le 20\text{ s}$ (background thread; `/api/status` returns `{"ready": false}` until loaded).
- **Browser Preview (`POST /api/preview`):** $\le 1.0\text{ s}$ response time (~12–15 MB binary STL payload).
- **Full Export (`POST /api/engrave`):** $\le 6.0\text{ s}$ response time (~183 MB for base, ~376 MB for cat urn).
- **Vectorized Operations:** Always use vectorized `numpy` operations for vertex/normal manipulation and binary STL packing (`_STL_DTYPE`). Never iterate over millions of triangles in Python loops.
