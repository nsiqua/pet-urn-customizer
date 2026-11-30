# Product Requirements Document (`prd.md`)

> **Product Name:** Pet Urn Customizer (`pet-urn-customizer`)  
> **Document Version:** 1.1 (Multi-Breed & Adaptive Lid Release)  
> **Date:** 2026-11-17  
> **Status:** Living Document (captures the implemented multi-breed + adaptive lid workflow)

---

## 1. Overview & Vision
**Pet Urn Customizer** is a local, privacy-preserving 3D customization tool designed for producing personalized, 3D-printable pet cremation urns. Starting from high-resolution master STL sculptures (`Domestic ShortHair_Complete_Blank.stl`, `Scottish_Fold_Complete_Blank.stl`, `Base with Screw2.stl`) and the matching screw-cover lid (`Scottish_Fold_Lid.stl`), the application enables an operator or customer to:
1. Select the **Domestic Shorthair Cat Urn (Complete)**, **Scottish Fold Cat Urn (Complete)**, or **Blank Base Only (with Screw)**.
2. Specify the pet's live weight to automatically compute the required ash chamber volume and uniformly scale both the urn and its matching screw-cover lid.
3. Engrave a custom pet name along the curved outer wall of the urn's base at a consistent physical depth and height, automatically aligned beneath the pet's face.
4. Inspect both the scaled/engraved Urn and its matching Lid side-by-side in the 3D build-plate preview before exporting **Model and Lid**, **Model Only**, or **Lid Only** binary STLs.

---

## 2. Target Users & Use Cases
- **Primary User (Maker / 3D Print Shop Operator):** Needs a fast, reliable, zero-CAD-skill workflow to fulfill custom pet urn orders—taking a pet's name and weight and outputting a slicer-ready STL in seconds without manually running slow boolean operations in Blender/Fusion360/Meshmixer on 7.5M-triangle meshes.
- **Secondary User (End Customer / Pet Owner, Future Self-Service):** Wants to visualize their pet's name on the urn and verify physical dimensions and capacity in real time.

---

## 3. Current Feature Set (Baseline v1.0)

### 3.1 Model Selection & Adaptive Lid
- **Supported Models:**
  1. **Domestic Shorthair Cat Urn (Complete)** (`model = "cat"`): `Domestic ShortHair_Complete_Blank.stl` ($467.2\text{ mL}$ baseline chamber capacity, $\varnothing\,100.0\text{ mm} \times 145.11\text{ mm}$).
  2. **Scottish Fold Cat Urn (Complete)** (`model = "scottish_fold"`): `Scottish_Fold_Complete_Blank.stl` (`BLANKv1` header, $507.7\text{ mL}$ baseline chamber capacity, $\varnothing\,100.0\text{ mm} \times 149.48\text{ mm}$).
  3. **Blank Base Only (with Screw)** (`model = "base"`): Standalone 3.68M-triangle threaded base ring ($\varnothing\,99.36\text{ mm} \times 11.80\text{ mm}$).
- **Adaptive Matching Lid:** `Scottish_Fold_Lid.stl` ($\varnothing\,64.61\text{ mm} \times 8.78\text{ mm}$ at 100%) scales uniformly by $s = (V_{\text{req}} / V_0)^{1/3}$ alongside the selected model whenever the pet's weight changes.

### 3.2 Weight-Based Capacity Calculation & 3D Scaling
- **Input:** Live weight slider from **$1.5\text{ kg}$ to $12.0\text{ kg}$** ($3.3\text{ lbs}$ to $26.5\text{ lbs}$) in $0.1\text{ kg}$ increments.
- **Default:** $4.5\text{ kg}$ ($9.9\text{ lbs}$), typical for an adult Domestic Shorthair cat.
- **Capacity Model:**
  - Required volume: $V_{\text{req}} = 44.0\text{ mL/kg} \times W_{\text{kg}}$ (equivalent to the standard $1\text{ in}^3/\text{lb}$ cremation rule plus a ~20% buffer for an ash bag and comfortable fit).
  - Baseline unscaled chamber capacity: $V_0 = 467.2\text{ mL}$ (measured usable internal volume above the screw base at $Z \ge 11.8\text{ mm}$).
  - Uniform linear scale factor:
    $$s = \left(\frac{V_{\text{req}}}{467.2}\right)^{1/3}$$
- **Live UI Readouts:**
  - Weight in `kg` and `lbs`.
  - Required Urn Capacity in `mL` and `US fl oz`.
  - Scale percentage ($s \times 100\%$).
  - Outer physical dimensions ($\varnothing\text{ mm} \times \text{height mm}$), dynamically reflecting either the full Cat Urn ($\varnothing\,99.36\text{ mm} \times 145.11\text{ mm}$ at 100%) or the standalone Base ($\varnothing\,99.36\text{ mm} \times 11.80\text{ mm}$ at 100%).

### 3.3 Conformal Curved Text Engraving
- **Typography:** Arial (`C:\Windows\Fonts\arial.ttf`), supporting uppercase, lowercase, digits, punctuation, and accented/regional characters (including Estonian characters such as `Õ`, `Ä`, `Ö`, `Ü`, `Š`, `Ž`).
- **Input Validation (`normalise_text`):**
  - Collapses redundant whitespace.
  - Enforces $1\text{–}15$ characters (`MAX_CHARS = 15`).
  - Verifies glyph coverage against the font's TrueType `cmap` table and returns a clear user-facing error if any character is unsupported.
  - Verifies angular width ($\le 1.5\pi\text{ rad}$) and vertical fit.
- **Physical Engraving Geometry:**
  - **Letter Height:** Standard capital `'H'` height targets **$10.0\text{ mm}$** on the scaled physical print.
    - If text includes descenders (`g`, `j`, `p`, `q`, `y`) or tall diacritics (`Õ`, `Ä`) whose combined vertical span exceeds the target cap height, the text is uniformly scaled so the total vertical span equals the target height.
    - If the scaled base wall height ($11.80 \times s\text{ mm}$) is less than $10.6\text{ mm}$ (e.g., at very low cat weights), the maximum physical height is automatically capped to $\text{scaled\_wall\_height} - 0.6\text{ mm}$ to preserve a $0.3\text{ mm}$ top/bottom margin.
  - **Cut Depth:** Uniform **$1.0\text{ mm}$ physical depth** measured along the local surface normal of the outer wall profile $r(z)$ (including the curved top bevel), pre-compensated for the scale factor $s$.
  - **Vertical & Angular Placement:**
    - Vertically centered on the base wall height ($Z_{\text{mid}}$).
    - On the standalone Base (`base`), centered at azimuth $0^\circ$ ($+Y$).
    - On the Cat Urn (`cat`), automatically centered at azimuth **$+41.5^\circ$**, aligned with the cat's facial symmetry plane (computed from the ear tips and forehead/muzzle protrusion) so the text sits directly beneath the cat's face and between the front paws.

### 3.4 Interactive 3D Preview & Build-Plate Visualization
- **Viewport:** Three.js WebGL canvas with Z-up slicer orientation, hemisphere + directional lighting, and `OrbitControls`.
- **Build Plate Grid:** $220 \times 220\text{ mm}$ grid with $10\text{ mm}$ squares (standard consumer FDM build plate reference, e.g., Ender-3 / Prusa / Bambu class).
- **Fast Preview Pipeline:**
  - Uses a revolved profile proxy for the base and a vertex-clustered decimated mesh (~250k triangles) for the cat body.
  - Generates and loads in **$< 1.0\text{ second}$**.
  - Dragging the weight slider scales the preview mesh in real time against the fixed $220 \times 220\text{ mm}$ grid; releasing the slider (`change` event) or switching models regenerates the preview with exact pre-compensated letter geometry.

### 3.5 Full-Resolution STL Export & CLI
- **Web Download (`POST /api/engrave`) Modes:**
  1. **Download Model and Lid** (`exportMode = "model_and_lid"`): Exports the full-resolution engraved Urn/Base alongside the matching scaled Screw-Cover Lid on the build plate (`<Prefix>_With_Lid_<Name>_<Weight>kg.stl`).
  2. **Model Only** (`exportMode = "model_only"`): Exports the full-resolution engraved Urn or Base alone (`<Prefix>_<Name>_<Weight>kg.stl`).
  3. **Lid Only** (`exportMode = "lid_only"`): Exports the scaled Screw-Cover Lid alone (`<Prefix>_Lid_[<Name>_]<Weight>kg.stl`).
- **Command-Line Interface (`engraver.py`):**
  - `python engraver.py "<Text>" [cat|scottish_fold|base] [weight_kg] [model_and_lid|model_only|lid_only]`

---

## 4. Technical Architecture & API Contract

### 4.1 System Architecture
```
+-------------------------------------------------------------------+
|                     Browser UI (index.html)                       |
|  - Model Select / Weight Slider / Text Input                      |
|  - Live Urn & Lid Capacity / Dimension Calculator                 |
|  - Three.js Z-Up Viewport (220x220 mm Grid, Urn + Lid Preview)    |
|  - Download Options: Model and Lid | Model Only | Lid Only        |
+-----------------+-------------------------------+-----------------+
                  | GET /api/status               | POST /api/preview
                  |                               | POST /api/engrave
                  v                               v
+-------------------------------------------------------------------+
|                Local Web Server (server.py :8000)                 |
|  - ThreadingHTTPServer (stdlib)                                   |
|  - Background startup loader thread                               |
|  - Hot-reload of engraver.py (preserves in-memory Base singleton) |
+---------------------------------+---------------------------------+
                                  |
                                  v
+-------------------------------------------------------------------+
|                   Engraving Engine (engraver.py)                  |
|  - Base singleton: loads Base, Lid & Cat Blank STLs (`BLANKv1`)   |
|  - Outer wall profile r(z) & ear/muzzle symmetry detector         |
|  - TextPath -> 2D Polygons -> Extrude -> Surface-Normal Warp      |
|  - CSG Subtraction (manifold3d) -> Adaptive Scale -> STL Bytes    |
+-------------------------------------------------------------------+
```

### 4.2 HTTP API Endpoints
| Method & Path | Request Body | Response | Description |
|---|---|---|---|
| `GET /` | — | `text/html` | Serves `index.html`. |
| `GET /api/status` | — | `application/json` | Returns `{ ready, hasCat, hasScottishFold, hasLid, models, maxChars, defaultWeightKg, minWeightKg, maxWeightKg, mlPerKg, origCapacityMl }`. |
| `POST /api/preview` | `{ text, model, weightKg, exportMode }` | `model/stl` (binary) | Returns fast combined Model + Lid preview STL + metadata headers (`X-Text`, `X-Model`, `X-Weight-Kg`, `X-Capacity-Ml`, `X-Scale`, `X-Lid-Diam-Mm`, `X-Lid-Height-Mm`). |
| `POST /api/engrave` | `{ text, model, weightKg, exportMode }` | `model/stl` (binary) | Returns full-resolution STL for `model_and_lid`, `model_only`, or `lid_only` with `Content-Disposition: attachment`, `X-Filename`, and sizing headers. |

---

## 5. Non-Functional Requirements (Current State)
- **Latency:**
  - Cold startup model load: ~15–20 s (non-blocking; UI polls `/api/status` every 1 s).
  - Preview generation: ~0.5–0.9 s.
  - Full STL generation: ~4–5 s.
- **Mesh Integrity:** Boolean operations on the base must produce a valid 2-manifold mesh (`m3d.Error.NoError`) with outward-pointing unit normals.
- **Privacy & Local Execution:** All 3D models and customer engravings are processed locally on `127.0.0.1:8000`; proprietary STL files are excluded from version control.

---

## 6. Future Roadmap & Potential Iterations
*(Placeholders for upcoming product evolution as the project grows)*
1. **Multi-Line Engraving & Dates:** Support a second line of smaller text (e.g., birth/passing years `2010 – 2026` or short epitaphs) beneath the pet's name.
2. **Font Selection & Decorative Symbols:** Allow choosing between serif, sans-serif, and script fonts, plus optional paw print or heart glyphs.
3. **Additional Pet Breeds / Urn Models:** Generalize model configuration beyond `Domestic ShortHair_Complete_Blank.stl` so multiple cat/dog sculptures can be selected from a catalog.
4. **Thread Tolerance Compensation:** Optional radial clearance offset on the screw threads when scaling far away from 100% so lids never bind at small scales or wobble at large scales.
5. **3MF Export / Multi-Color Painting:** Export `.3mf` files with the engraved letter cavities pre-assigned to a secondary extruder/filament color for flush multi-material printing (e.g., Bambu Studio / PrusaSlicer).
6. **Offline Bundling:** Vendor `three.module.js`, `OrbitControls.js`, and `STLLoader.js` locally so the web UI works completely offline without CDN access.
