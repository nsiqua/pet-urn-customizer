# Pet Urn Customizer

Local web app that engraves custom text into the curved base of 3D-printable Pet Urn Blanks
(auto-discovering and hot-loading any `<Breed>_Complete_Blank.stl` + `<Breed>_Lid.stl` deployed into
the workspace alongside standalone `Base with Screw2.stl`), scales each urn and its corresponding
screw-cover lid to fit the pet's live weight, previews both Model + Lid in 3D, and downloads
**Model and Lid**, **Model Only**, or **Lid Only** STLs.

## Setup
1. Install Python 3.10+ and dependencies:
   ```powershell
   pip install -r requirements.txt
   ```
2. Place the STL assets in the project folder:
   - `Base with Screw2.stl` (Standalone Base with Screw, ~184 MB)
   - `Domestic_Shorthair_Complete_Blank.stl` + `Domestic_Shorthair_Lid.stl`
   - `Scottish_Fold_Complete_Blank.stl` + `Scottish_Fold_Lid.stl`
   - `Siberian_Complete_Blank.stl` + `Siberian_Lid.stl`
   - `Sphynx_Complete_Blank.stl` + `Sphynx_Lid.stl`
   - `Bengal_Complete_Blank.stl` + `Bengal_Lid.stl`
   - `Siamese_Complete_Blank.stl` + `Siamese_Lid.stl`
   - `Norwegian_Complete_Blank.stl` + `Norwegian_Lid.stl`
   - `Maine_Coon_Complete_Blank.stl` + `Maine_Coon_Lid.stl`

   All `*.stl` files are git-ignored (proprietary assets / exceed GitHub's 100 MB limit).

## Run
```powershell
python server.py
```
Open `http://localhost:8000`. All models load into memory in the background (~20–30 s).

Command-line usage:
- `python engraver.py "Charlie" cat 4.5 model_and_lid`
- `python engraver.py "Olive" scottish_fold 5.5 model_only`
- `python engraver.py "Kodi" siberian 5.0 model_and_lid`
- `python engraver.py "" norwegian 5.5 lid_only`

The preview viewport loads `three.js` from a CDN, so the browser needs internet access.

## Supported Models & Settings
| Model ID | Label | Original Capacity (100%) | Corresponding Lid (`100%`) |
|---|---|---|---|
| `cat` | Domestic Shorthair Cat Urn (Complete) | `455.7 mL` (`Ø 100.00 × 145.11 mm`) | `Domestic_Shorthair_Lid.stl` (`Ø 64.61 × 8.78 mm`) |
| `scottish_fold` | Scottish Fold Cat Urn (Complete) | `507.7 mL` (`Ø 100.00 × 149.48 mm`) | `Scottish_Fold_Lid.stl` (`Ø 64.61 × 8.78 mm`) |
| `siberian` | Siberian Cat Urn (Complete) | `371.5 mL` (`Ø 100.00 × 137.63 mm`) | `Siberian_Lid.stl` (`Ø 64.61 × 8.78 mm`) |
| `sphynx` | Sphynx Cat Urn (Complete) | `275.2 mL` (`Ø 100.00 × 163.07 mm`) | `Sphynx_Lid.stl` (`Ø 64.61 × 8.78 mm`) |
| `bengal` | Bengal Cat Urn (Complete) | `268.7 mL` (`Ø 100.00 × 150.47 mm`) | `Bengal_Lid.stl` (`Ø 64.61 × 8.78 mm`) |
| `siamese` | Siamese Cat Urn (Complete) | `249.4 mL` (`Ø 100.00 × 158.65 mm`) | `Siamese_Lid.stl` (`Ø 64.61 × 8.78 mm`) |
| `norwegian` | Norwegian Cat Urn (Complete) | `353.4 mL` (`Ø 100.00 × 133.11 mm`) | `Norwegian_Lid.stl` (`Ø 64.61 × 8.78 mm`) |
| `maine_coon` | Maine Coon Cat Urn (Complete) | `346.6 mL` (`Ø 100.00 × 151.82 mm`) | `Maine_Coon_Lid.stl` (`Ø 64.61 × 8.78 mm`) |
| `base` | Blank Base Only (with Screw) | `467.2 mL` ref (`Ø 99.36 × 11.80 mm`) | `Ø 64.61 × 8.78 mm` |

| Setting | Value |
|---|---|
| Font | `C:\Windows\Fonts\arial.ttf` (with Arial fallback; mixed case, accents, punctuation) |
| Weight Slider | `1.5 – 12.0 kg` (`3.3 – 26.5 lbs`), default `4.5 kg` |
| Capacity Rule | `44.0 mL/kg` (`~1 in³/lb + ~20%` buffer) |
| Text Height / Depth | Up to `10 mm` physical letter height (auto-capped below `10.6 mm` base wall height), `1.0 mm` normal depth |
| Export Modes | `model_and_lid` (combined plate), `model_only`, `lid_only` |

## Files
- `stl_io.py`: binary STL reader/writer, `BLANKv1` header parser, filename sanitizer, and immutable vectorized transforms
- `engraver.py`: core engraving logic, multi-breed loader (`BLANKv1` + legacy format), facial symmetry detection, per-breed lid scaling, and STL assembly
- `server.py`: stdlib HTTP server (`/api/status`, `/api/preview`, `/api/engrave`) with hot-reload
- `index.html`: Three.js UI with model dropdown, live weight slider, side-by-side Model + Lid 3D preview, and 3 download buttons
- `tests/test_engraver.py`: automated unit & API integration tests
