# Project Memory (`memory.md`)

> **Last Updated:** 2026-11-17  
> **Repository:** `pet-urn-customizer` (Pet Urn Customizer)  
> **Status:** Active MVP (Multi-Breed + Adaptive Lid Support)

---

## 1. Project Summary
**Pet Urn Customizer** is a local Python web application and CLI utility that engraves custom text onto the curved cylindrical base of 3D-printable pet urn STL models (`Domestic ShortHair_Complete_Blank.stl`, `Scottish_Fold_Complete_Blank.stl`, and standalone `Base with Screw2.stl`), dynamically scales both the urn and its matching screw-cover lid (`Scottish_Fold_Lid.stl`) to match the pet's live weight, provides a side-by-side Three.js 3D preview of Model + Lid, and exports **Model and Lid**, **Model Only**, or **Lid Only** binary STLs.

---

## 2. Key Architectural Decisions & Domain Facts

### 2.1 Mesh Topology & Decomposition
- **`Base with Screw2.stl` (~184 MB, 3,679,726 triangles):**
  - Watertight **manifold** mesh loaded via `trimesh` into `manifold3d.Manifold`.
  - Outer radius $R_{\text{outer}} \approx 49.68\text{ mm}$ ($\varnothing \approx 99.36\text{ mm}$), height $11.80\text{ mm}$ ($Z \in [-5.7975, +6.0025]\text{ mm}$).
- **`Domestic ShortHair_Complete_Blank.stl` (~377 MB, 7,538,564 triangles):**
  - Composite mesh containing **non-manifold** shells that cannot be fed directly into boolean CSG as a single solid without failing or losing detail.
  - **Triangle Index Partitioning:**
    1. `[0 : 3,858,582]` (3,858,582 tris) — Sculpted Cat Body & surface fragments (non-manifold, kept untouched as raw binary STL records).
    2. `[3,858,582 : 7,538,308]` (3,679,726 tris) — Exact rigid transformation of `Base with Screw2.stl`: rotated $-90^\circ$ in XY and translated by $+(128.0, 128.0, +5.797501)\text{ mm}$.
    3. `[7,538,308 : 7,538,564]` (256 tris) — Inner plug disc (kept untouched as raw binary STL records).
  - **Strategy:** Boolean subtraction is performed exclusively on the manifold `Base with Screw2.stl` mesh in its local coordinate frame. The resulting engraved base triangles are then rigidly transformed (and scaled) into Cat STL space and concatenated with the untouched cat body and inner disc records.

### 2.2 Surface-Normal Conformal Text Wrapping
- The base wall has a rounded top bevel, meaning a simple fixed-radius cylindrical cut leaves shallow letters ($0.5\text{–}0.8\text{ mm}$) near the top edge.
- `Base._outer_profile()` samples the outer wall profile $r(z)$ on a $0.01\text{ mm}$ grid, smooths it with a 5-point moving average, and computes the derivative $dr/dz$.
- `build_cutter()` extrudes 2D text polygons (`matplotlib.textpath.TextPath` + `fontTools` glyph validation using `C:\Windows\Fonts\arial.ttf`), refines edges to $\le 0.4\text{ mm}$, and warps vertices via `Manifold.warp_batch()` along the local surface normal $\mathbf{n} = (1, -dr/dz) / \sqrt{1 + (dr/dz)^2}$ so the engraving maintains a uniform **$1.0\text{ mm}$ physical normal depth** everywhere.

### 2.3 Facial Symmetry Detection & Alignment
- On the complete Cat Urn, the cat is not aligned with the cardinal X/Y axes.
- `Base._load_cat()` automatically locates the two ear tips ($Z > Z_{\max} - 12\text{ mm}$) via 2-means clustering, computes the perpendicular bisector in XY, disambiguates front vs. back using forehead/muzzle protrusion ($Z \in [100, 120]\text{ mm}$), and intersects the symmetry ray with the outer base cylinder ($R = R_{\text{outer}}$).
- Resulting front azimuth: **$+41.5^\circ$** (`cat_front_angle` $\approx 0.724\text{ rad}$), centering the engraved name directly beneath the cat's chin and between the front paws.

### 2.4 Weight-to-Capacity 3D Scaling & Cutter Pre-Compensation
- **Formula:**
  - Specific capacity: $44.0\text{ mL/kg}$ ($\approx 1\text{ in}^3/\text{lb} + 20\%$ buffer for ash bag & clearance).
  - Unscaled usable internal chamber volume ($Z \ge 11.8\text{ mm}$): $V_0 = 467.2\text{ mL}$.
  - Linear scale factor: $s = (V_{\text{req}} / 467.2)^{1/3}$, where $V_{\text{req}} = 44.0 \times W_{\text{kg}}$.
  - Supported weight range: $1.5\text{–}12.0\text{ kg}$ ($3.3\text{–}26.5\text{ lbs}$), default $4.5\text{ kg}$ ($9.9\text{ lbs}$, $198\text{ mL}$, $s \approx 0.751$).
- **Cutter Pre-Compensation:**
  - Because the boolean operation happens in the unscaled base coordinate space before uniform scaling by $s$, cutter dimensions are divided by $s$ (`eff_cap_height = max_physical_height / s`, `eff_depth = DEPTH / s`, `eff_overshoot = OVERSHOOT / s`, `eff_refine = REFINE_LEN / s`, `eff_margin = EDGE_MARGIN / s`).
  - When the scaled base wall height ($11.80 \times s\text{ mm}$) is smaller than $10.6\text{ mm}$ ($10\text{ mm} + 2 \times 0.3\text{ mm}$ margin), physical letter height automatically caps at $\text{scaled\_wall\_height} - 0.6\text{ mm}$ so letters never breach the top or bottom edges.

### 2.5 Fast Browser Preview vs. Full-Resolution Export
- **Base Preview:** Uses `Base._preview_shape()`, a 360-segment revolved manifold built from downsampled $r(z)$ ($0.05\text{ mm}$ step) with an inner radius of $29.85\text{ mm}$, avoiding boolean cuts on the 3.68M-triangle screw threads during preview.
- **Cat Preview:** Uses `Base._decimate_cat_for_preview()`, a vectorized numpy vertex-clustering decimation ($0.85\text{ mm}$ voxel grid) reducing 3.86M triangles to ~250k triangles. Rotated in preview so the engraved face points toward $+Y$ for immediate camera framing.
- **Real-Time Slider Scaling:** `index.html` scales the loaded Three.js mesh (`mesh.scale.set(rel, rel, rel)`) live against the fixed $220 \times 220\text{ mm}$ build-plate grid while dragging the slider, and triggers a fresh geometry preview on `change`.
- **Hot-Reloading:** `server.py` checks `engraver.py` modification time (`_engr_mtime`) on each request and reloads `engraver` via `importlib.reload()` while preserving the heavy `_base` singleton in memory (~15–20 s startup load).

---

## 3. Commit History Progression
1. `f7d2ad2` — **Initial commit: urn base text engraver MVP**: Basic text outline, cylindrical wrap, boolean subtraction on `Base with Screw2.stl`, stdlib HTTP server, Three.js UI.
2. `7723366` — **Engrave at uniform 1 mm depth along the curved surface**: Measured outer profile $r(z)$ and surface normal offset to fix shallow cuts on the rounded top edge.
3. `9630128` — **Support mixed case, accents, and descenders within 10 mm height**: Preserved case, added glyph validation via `fontTools`, uniform vertical scaling when descenders/accents exceed cap height, profile-accurate preview, and `server.py` hot-reload.
4. `af01519` — **Add complete Cat Urn engraving with facial symmetry alignment**: Decomposed `Domestic ShortHair_Complete_Blank.stl`, added ear-tip/muzzle symmetry detection ($+41.5^\circ$), vectorized preview decimation, and model selector UI.
5. `21e5c45` — **Add Cat Weight slider with live capacity readout and 3D scaling**: Weight-to-volume scaling ($44\text{ mL/kg}$), cutter pre-compensation for constant $1\text{ mm}$ physical depth / up to $10\text{ mm}$ physical height, live UI readouts and build-plate grid scaling.

---

## 4. Known Constraints & Technical Debt
- **OS-Specific Font Path:** `FONT_FILE` is hardcoded to `C:\Windows\Fonts\arial.ttf` in `engraver.py`.
- **Hardcoded STL Indices & Magic Numbers:** `Base._load_cat()` assumes exact triangle counts (`n_disc = 256`, `cat_center_xy = [128.0, 128.0]`, `ORIG_CAPACITY_ML = 467.2`) specific to `Domestic ShortHair_Complete_Blank.stl` and `Base with Screw2.stl`.
- **Thread Clearance Under Uniform Scaling:** Uniform scaling scales both the urn body and the threaded base simultaneously (preserving relative fit), but physical thread pitch and radial clearance scale proportionally by $s$ (e.g., at $1.5\text{ kg}$, $s \approx 0.52$; at $12\text{ kg}$, $s \approx 1.04$). Also, scaling a standalone base (`model="base"`) must match the exact weight/scale used for the corresponding cat urn body.
- **CDN Dependency:** `index.html` imports `three@0.170.0` from `cdn.jsdelivr.net`, requiring internet access in the browser.
- **Single-Line / 15-Char Limit:** Currently supports a single line of up to 15 characters without multi-line layout (e.g., Name + Dates) or font selection.
- **No Automated Tests:** Currently tested via CLI (`python engraver.py ...`) and manual inspection; several test output `.stl` files exist in the root workspace (`Base_CHARLIE.stl`, `Base_Charlie_mixed.stl`, `Base_HELLO.stl`, `Base_MAX_2024.stl`, `Cat_Urn_Charlie.stl`, `Cat_Urn_test.stl`).
