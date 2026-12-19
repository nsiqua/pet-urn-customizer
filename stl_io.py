"""Binary STL I/O, header parsing, filename sanitization, and vectorized mesh transforms."""
from __future__ import annotations

import math
import os
import re
import struct
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import manifold3d as m3d
import numpy as np

STL_DTYPE = np.dtype([("n", "<f4", 3), ("v", "<f4", (3, 3)), ("a", "<u2")])


def parse_blank_header(header_bytes: bytes) -> dict[str, Any]:
    """Parse a `BLANKv1|...` 80-byte STL header into validated metadata."""
    text = header_bytes[:80].decode("ascii", "replace").strip("\x00 ").strip()
    if not text.startswith("BLANKv1|"):
        return {}
    out: dict[str, Any] = {"format": "BLANKv1"}
    for part in text.split("|")[1:]:
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        try:
            if k in ("cap_ml", "face_deg"):
                fv = float(v)
                if math.isfinite(fv) and (k != "cap_ml" or fv > 0):
                    out[k] = fv
            elif k in ("body_tris", "base_tris"):
                iv = int(v)
                if iv > 0:
                    out[k] = iv
            else:
                out[k] = v
        except ValueError:
            continue
    return out


def safe_filename_part(text: str, fallback: str = "engraved") -> str:
    """Strip path separators and illegal characters from dynamic filename parts."""
    cleaned = re.sub(r"[^\w.-]+", "_", text, flags=re.UNICODE).strip("._")
    return cleaned or fallback


def read_stl_header(path: Path) -> tuple[bytes, int]:
    """Read only the 84-byte binary STL header and triangle count."""
    with open(path, "rb") as f:
        head = f.read(84)
    if len(head) != 84:
        raise RuntimeError(f"{path.name}: file too short to be a binary STL.")
    n_tris = struct.unpack("<I", head[80:84])[0]
    if n_tris == 0:
        raise RuntimeError(f"{path.name}: empty STL (0 triangles).")
    expected_bytes = 84 + n_tris * 50
    if path.stat().st_size < expected_bytes:
        raise RuntimeError(f"{path.name}: file shorter than declared {n_tris} triangles.")
    return head, n_tris


def read_stl_records(path: Path) -> tuple[bytes, np.ndarray]:
    """Read a binary STL file, validating its 84-byte header and triangle count."""
    with open(path, "rb") as f:
        head = f.read(84)
        if len(head) != 84:
            raise RuntimeError(f"{path.name}: file too short to be a binary STL.")
        n_tris = struct.unpack("<I", head[80:84])[0]
        rec = np.fromfile(f, dtype=STL_DTYPE, count=n_tris)
    if n_tris == 0 or len(rec) != n_tris:
        raise RuntimeError(
            f"{path.name}: expected {n_tris} triangles, read {len(rec)} (truncated or empty)."
        )
    return head, rec


def read_cat_body_and_disc(
    path: Path,
    n_base_tris: int,
    default_cap_ml: float,
) -> tuple[np.ndarray, np.ndarray, float, float | None]:
    """Read only body + disc shells from a complete blank STL, skipping the base triangles."""
    head, n_total = read_stl_header(path)
    hdr = parse_blank_header(head[:80])
    if "body_tris" in hdr:
        n_body = int(hdr["body_tris"])
        n_base = int(hdr.get("base_tris", n_base_tris))
        n_disc = max(0, n_total - n_body - n_base)
        orig_cap_ml = float(hdr.get("cap_ml", default_cap_ml))
    else:
        n_disc = 256 if n_total > n_base_tris + 256 else 0
        n_base = n_base_tris
        n_body = n_total - n_base - n_disc
        orig_cap_ml = float(default_cap_ml)
    if n_body <= 0 or n_body + n_base > n_total:
        raise RuntimeError(
            f"{path.name}: invalid mesh partition (total={n_total}, body={n_body}, base={n_base})."
        )
    with open(path, "rb") as f:
        f.seek(84)
        body = np.fromfile(f, dtype=STL_DTYPE, count=n_body)
        f.seek(n_base * 50, os.SEEK_CUR)
        disc = np.fromfile(f, dtype=STL_DTYPE, count=n_disc) if n_disc else np.zeros(0, dtype=STL_DTYPE)
    if len(body) != n_body or len(disc) != n_disc:
        raise RuntimeError(f"{path.name}: truncated while reading body/disc records.")
    return body, disc, orig_cap_ml, hdr.get("face_deg")


def _compute_normals(tri_v: np.ndarray) -> np.ndarray:
    """Compute unit triangle normals for an `(N, 3, 3)` vertex array."""
    n = np.cross(tri_v[:, 1] - tri_v[:, 0], tri_v[:, 2] - tri_v[:, 0])
    ln = np.linalg.norm(n, axis=1, keepdims=True)
    return np.divide(n, ln, out=np.zeros_like(n), where=ln > 0)


def manifold_to_records(man: m3d.Manifold) -> np.ndarray:
    """Convert a `manifold3d.Manifold` into binary STL structured records."""
    mesh = man.to_mesh()
    v = np.asarray(mesh.vert_properties, dtype=np.float32)[:, :3]
    f = np.asarray(mesh.tri_verts, dtype=np.int64)
    tri = v[f]
    rec = np.zeros(len(f), dtype=STL_DTYPE)
    rec["n"] = _compute_normals(tri)
    rec["v"] = tri
    return rec


def parts_to_stl_bytes(parts: Sequence[np.ndarray], header_text: str) -> tuple[bytearray, int]:
    """Serialize STL record arrays into a single pre-allocated binary STL buffer."""
    total_tris = sum(len(p) for p in parts)
    out = bytearray(84 + total_tris * 50)
    out[:80] = header_text.encode("ascii", "replace")[:80].ljust(80, b" ")
    out[80:84] = struct.pack("<I", total_tris)
    mv = memoryview(out)
    pos = 84
    for part in parts:
        raw_u8 = np.ascontiguousarray(part, dtype=STL_DTYPE).view(np.uint8).ravel()
        end = pos + len(raw_u8)
        mv[pos:end] = raw_u8
        pos = end
    return out, total_tris


def records_to_stl_bytes(rec: np.ndarray, header_text: str) -> bytearray:
    """Serialize a single STL record array into a binary STL buffer."""
    data, _ = parts_to_stl_bytes((rec,), header_text)
    return data


def resolve_xy(xy: float | tuple[float, float]) -> tuple[np.float32, np.float32]:
    """Normalize a scalar or 2-tuple XY coordinate into `(float32, float32)`."""
    if isinstance(xy, (tuple, list, np.ndarray)):
        return np.float32(xy[0]), np.float32(xy[1])
    val = np.float32(xy)
    return val, val


def scale_records(
    rec: np.ndarray,
    scale_factor: float,
    orig_center_xy: float | tuple[float, float] = 128.0,
    target_center_xy: float | tuple[float, float] = 128.0,
) -> np.ndarray:
    """Return a uniformly scaled copy of `rec` around `(orig_center_xy, 0)` placed at `target_center_xy`."""
    ox, oy = resolve_xy(orig_center_xy)
    tx, ty = resolve_xy(target_center_xy)
    out = rec.copy()
    if (
        abs(scale_factor - 1.0) < 1e-6
        and abs(float(ox) - float(tx)) < 1e-6
        and abs(float(oy) - float(ty)) < 1e-6
    ):
        return out
    s = np.float32(scale_factor)
    out["v"][:, :, 0] = s * (out["v"][:, :, 0] - ox) + tx
    out["v"][:, :, 1] = s * (out["v"][:, :, 1] - oy) + ty
    out["v"][:, :, 2] = s * out["v"][:, :, 2]
    return out


def transform_base_records_to_cat_space(
    rec: np.ndarray,
    z_shift: float,
    xy_shift: float | tuple[float, float] = 0.0,
    scale_factor: float = 1.0,
) -> np.ndarray:
    """Map Base into Cat space (-90 deg XY rotation, shifted & scaled to `xy_shift`, Z >= 0)."""
    tx, ty = resolve_xy(xy_shift)
    out = rec.copy()
    s = np.float32(scale_factor)
    vx = out["v"][:, :, 0].copy()
    vy = out["v"][:, :, 1].copy()
    vz = out["v"][:, :, 2].copy()
    out["v"][:, :, 0] = s * vy + tx
    out["v"][:, :, 1] = -s * vx + ty
    out["v"][:, :, 2] = s * (vz + np.float32(z_shift))
    nx, ny = out["n"][:, 0].copy(), out["n"][:, 1].copy()
    out["n"][:, 0] = ny
    out["n"][:, 1] = -nx
    return out


def ground_and_place_base(
    rec: np.ndarray,
    z_shift: float,
    target_xy: tuple[float, float],
    scale_factor: float,
) -> np.ndarray:
    """Return a copy of standalone Base records scaled, placed at `target_xy`, with Z >= 0."""
    out = rec.copy()
    s = np.float32(scale_factor)
    out["v"][:, :, 0] = s * out["v"][:, :, 0] + np.float32(target_xy[0])
    out["v"][:, :, 1] = s * out["v"][:, :, 1] + np.float32(target_xy[1])
    out["v"][:, :, 2] = s * (out["v"][:, :, 2] + np.float32(z_shift))
    return out


def rotate_records_xy(rec: np.ndarray, angle_rad: float, center_xy: float = 0.0) -> np.ndarray:
    """Rotate records in XY around `(center_xy, center_xy)` by `angle_rad`."""
    out = rec.copy()
    c, s = np.float32(np.cos(angle_rad)), np.float32(np.sin(angle_rad))
    vx = out["v"][:, :, 0] - center_xy
    vy = out["v"][:, :, 1] - center_xy
    out["v"][:, :, 0] = c * vx - s * vy + center_xy
    out["v"][:, :, 1] = s * vx + c * vy + center_xy
    nx, ny = out["n"][:, 0].copy(), out["n"][:, 1].copy()
    out["n"][:, 0] = c * nx - s * ny
    out["n"][:, 1] = s * nx + c * ny
    return out


def translate_xy(rec: np.ndarray, dx: float, dy: float) -> np.ndarray:
    """Return a copy of `rec` translated by `(dx, dy)`."""
    out = rec.copy()
    out["v"][:, :, 0] += np.float32(dx)
    out["v"][:, :, 1] += np.float32(dy)
    return out


def decimate_for_preview(records: np.ndarray, grid: float = 0.85) -> np.ndarray:
    """Fast vectorized vertex-clustering decimation centered at `XY=(0, 0)`."""
    v = records["v"].copy()
    v[:, :, 0] -= 128.0
    v[:, :, 1] -= 128.0
    q = np.round(v / np.float32(grid)).astype(np.int32)
    flat_q = q.reshape(-1, 3)
    flat_v = v.reshape(-1, 3)
    keys = (flat_q[:, 0].astype(np.int64) + 1000) * 1_000_000 + (flat_q[:, 1] + 1000) * 1_000 + (flat_q[:, 2] + 1000)
    del q, flat_q
    _, inv = np.unique(keys, return_inverse=True)
    del keys
    counts = np.bincount(inv)
    avg_v = np.column_stack([np.bincount(inv, flat_v[:, i]) / counts for i in range(3)]).astype(np.float32)
    del flat_v, v, counts

    tri_idx = inv.reshape(-1, 3)
    keep = (
        (tri_idx[:, 0] != tri_idx[:, 1])
        & (tri_idx[:, 1] != tri_idx[:, 2])
        & (tri_idx[:, 2] != tri_idx[:, 0])
    )
    tri_idx = tri_idx[keep]
    _, u_idx = np.unique(np.sort(tri_idx, axis=1), axis=0, return_index=True)
    tri_idx = tri_idx[np.sort(u_idx)]

    tri_v = avg_v[tri_idx]
    rec = np.zeros(len(tri_v), dtype=STL_DTYPE)
    rec["n"] = _compute_normals(tri_v)
    rec["v"] = tri_v
    return rec


def flip_lid_for_printing(rec: np.ndarray) -> np.ndarray:
    """Flip a screw-cover lid 180 deg around X so its flat inner face rests on Z=0 and the finger handle faces +Z."""
    if len(rec) == 0:
        return rec.copy()
    out = rec.copy()
    v = out["v"].reshape(-1, 3)
    ymin, ymax = float(v[:, 1].min()), float(v[:, 1].max())
    zmax = float(v[:, 2].max())
    out["v"][:, :, 1] = np.float32(ymin + ymax) - out["v"][:, :, 1]
    out["v"][:, :, 2] = np.float32(zmax) - out["v"][:, :, 2]
    out["n"] = _compute_normals(out["v"]).astype(np.float32)
    return out


def build_fallback_lid_records(diam_mm: float = 64.612, height_mm: float = 8.78) -> np.ndarray:
    """Build a watertight plug proxy matching `Scottish_Fold_Lid.stl` centered at (128, 128)."""
    disc = m3d.Manifold.cylinder(
        height=height_mm,
        radius_low=diam_mm * 0.5,
        radius_high=diam_mm * 0.5,
        circular_segments=64,
    ).translate([128.0, 128.0, 0.0])
    return manifold_to_records(disc)


_SYMMETRY_TRI_KERNEL = np.array([1.0, 2.0, 3.0, 4.0, 3.0, 2.0, 1.0], dtype=np.float64) / 16.0


def _sample_symmetry_points(body_records: np.ndarray) -> np.ndarray:
    n_tris = len(body_records)
    if n_tris <= 50_000:
        pts = body_records["v"].reshape(-1, 3).astype(np.float64).copy()
    else:
        step = max(1, n_tris // 150_000)
        pts = body_records["v"][::step, 0, :].astype(np.float64).copy()
    finite_mask = np.isfinite(pts).all(axis=1)
    return pts if bool(finite_mask.all()) else pts[finite_mask]


def _polar_slice_envelopes(
    pts: np.ndarray,
    z_min_slice: float,
    z_max_slice: float,
    height: float,
    px: float,
    py: float,
) -> tuple[np.ndarray, np.ndarray] | None:
    z_edges = np.linspace(z_min_slice, z_max_slice + 1e-6, 17)
    s_idx = np.clip(np.searchsorted(z_edges, pts[:, 2], side="right") - 1, 0, 15)
    rows: list[np.ndarray] = []
    weights: list[float] = []
    for s in range(16):
        mask = s_idx == s
        if int(mask.sum()) < 8:
            continue
        sp = pts[mask, :2]
        dx, dy = sp[:, 0] - px, sp[:, 1] - py
        rr = np.hypot(dx, dy)
        ab = np.floor(np.degrees(np.arctan2(dy, dx))).astype(np.int64) % 360
        row_raw = np.zeros(360, dtype=np.float64)
        np.maximum.at(row_raw, ab, rr)
        if int((row_raw > 0.0).sum()) < 6:
            continue
        pad = np.r_[row_raw[-6:], row_raw, row_raw[:6]]
        dil = np.maximum.reduce([pad[6 + d : 366 + d] for d in range(-2, 3)])
        pad2 = np.r_[dil[-3:], dil, dil[:3]]
        sm = np.convolve(pad2, _SYMMETRY_TRI_KERNEL, mode="valid")
        aniso = float(np.percentile(sm, 95) - np.percentile(sm, 15))
        if aniso > 1e-3 * height:
            rows.append(sm)
            weights.append(aniso)
    if not rows:
        return None
    g = np.asarray(rows, dtype=np.float64)
    w = np.asarray(weights, dtype=np.float64)[:, None]
    w /= w.sum()
    return g, w


def _best_reflection_azimuth_deg(g: np.ndarray, w: np.ndarray, height: float) -> float:
    idx_arange = np.arange(360, dtype=np.int64)
    clip_val = 0.15 * height
    losses = np.empty(360, dtype=np.float64)
    for k in range(360):
        refl_idx = (k - 1 - idx_arange) % 360
        diff = np.minimum(np.abs(g - g[:, refl_idx]), clip_val)
        losses[k] = float((diff * w).mean(axis=1).sum())
    losses_sm = 0.25 * np.roll(losses, 1) + 0.50 * losses + 0.25 * np.roll(losses, -1)
    return 0.5 * int(np.argmin(losses_sm))


def _front_ray_text_deg(
    pts_all: np.ndarray,
    z_min: float,
    height: float,
    nv: np.ndarray,
    uv: np.ndarray,
    px: float,
    py: float,
    r_outer: float,
    face_deg: float,
) -> float:
    torso_mid_f = float(np.median(pts_all[:, :2] @ nv))
    z_all = pts_all[:, 2]
    front_pts = pts_all[(z_all >= z_min + 0.04 * height) & (z_all <= z_min + 0.90 * height)]
    front_pts = front_pts[(front_pts[:, :2] @ nv) >= torso_mid_f]
    if len(front_pts) >= 24:
        fz_edges = np.linspace(float(front_pts[:, 2].min()), float(front_pts[:, 2].max()) + 1e-6, 13)
        f_idx = np.clip(np.searchsorted(fz_edges, front_pts[:, 2], side="right") - 1, 0, 11)
        fl = front_pts[:, :2] @ uv
        d_slices = [
            0.5 * float(fl[f_idx == s].min() + fl[f_idx == s].max())
            for s in range(12)
            if int((f_idx == s).sum()) >= 6
        ]
        d_mm = float(np.median(d_slices)) if d_slices else float(px * uv[0] + py * uv[1])
    else:
        d_mm = float(px * uv[0] + py * uv[1])

    if abs(d_mm) < r_outer * 0.95:
        t_hit = math.sqrt(max(0.0, r_outer * r_outer - d_mm * d_mm))
        hit = d_mm * uv + t_hit * nv
        return math.degrees(math.atan2(hit[1], hit[0]))
    return face_deg


def solve_pet_bilateral_symmetry(
    body_records: np.ndarray,
    r_outer: float | None = None,
    center_xy: tuple[float, float] | None = (128.0, 128.0),
    fallback_face_deg: float = 0.0,
) -> tuple[float, float, float]:
    """Return `(z_max, face_deg, text_deg)` from 3D bilateral reflection symmetry + snout disambiguation."""
    if len(body_records) < 10:
        return 0.0, float(fallback_face_deg), float(fallback_face_deg)
    pts_all = _sample_symmetry_points(body_records)
    if len(pts_all) < 10:
        return 0.0, float(fallback_face_deg), float(fallback_face_deg)
    z_all = pts_all[:, 2]
    z_min, z_max = float(z_all.min()), float(z_all.max())
    height = z_max - z_min
    if height <= 1e-4:
        return z_max, float(fallback_face_deg), float(fallback_face_deg)

    if center_xy is None:
        low = pts_all[z_all <= z_min + 0.45 * height, :2]
        ref_xy = low if len(low) >= 12 else pts_all[:, :2]
        cx = 0.5 * float(ref_xy[:, 0].min() + ref_xy[:, 0].max())
        cy = 0.5 * float(ref_xy[:, 1].min() + ref_xy[:, 1].max())
    else:
        cx, cy = float(center_xy[0]), float(center_xy[1])
    pts_all[:, 0] -= cx
    pts_all[:, 1] -= cy

    up = pts_all[(z_all >= z_min + 0.48 * height) & (z_all <= z_min + 0.99 * height)]
    if len(up) < 36:
        up = pts_all

    z_up_min, z_up_max = float(up[:, 2].min()), float(up[:, 2].max())
    z_edges = np.linspace(z_up_min, z_up_max + 1e-6, 17)
    s_idx = np.clip(np.searchsorted(z_edges, up[:, 2], side="right") - 1, 0, 15)
    piv_xs, piv_ys = [], []
    for s in range(16):
        mask = s_idx == s
        if int(mask.sum()) >= 8:
            piv_xs.append(0.5 * float(up[mask, 0].min() + up[mask, 0].max()))
            piv_ys.append(0.5 * float(up[mask, 1].min() + up[mask, 1].max()))
    px = float(np.median(piv_xs)) if piv_xs else 0.0
    py = float(np.median(piv_ys)) if piv_ys else 0.0

    env = _polar_slice_envelopes(up, z_up_min, z_up_max, height, px, py)
    if env is None:
        return z_max, float(fallback_face_deg), float(fallback_face_deg)
    best_phi_deg = _best_reflection_azimuth_deg(env[0], env[1], height)

    rad = math.radians(best_phi_deg)
    nv = np.array([math.cos(rad), math.sin(rad)])
    uv = np.array([-math.sin(rad), math.cos(rad)])

    head_band = pts_all[(z_all >= z_min + 0.52 * height) & (z_all <= z_min + 0.90 * height), :2]
    if len(head_band) < 8:
        head_band = up[:, :2]
    proj = head_band @ nv
    if float(np.percentile(proj, 99.5)) < float(np.percentile(-proj, 99.5)):
        nv, uv = -nv, -uv

    face_deg = math.degrees(math.atan2(nv[1], nv[0]))
    if r_outer is None or r_outer <= 0.0:
        return z_max, face_deg, face_deg
    text_deg = _front_ray_text_deg(pts_all, z_min, height, nv, uv, px, py, r_outer, face_deg)
    return z_max, face_deg, text_deg


def detect_pet_symmetry(
    body_records: np.ndarray,
    r_outer: float,
    header_face_deg: float | None = None,
) -> tuple[float, float, float, float]:
    """Compute height and facial symmetry ray so text centers directly under the pet's face."""
    fallback = float(header_face_deg or 0.0)
    orig_height, face_deg, text_deg = solve_pet_bilateral_symmetry(
        body_records,
        r_outer=r_outer,
        center_xy=(128.0, 128.0),
        fallback_face_deg=fallback,
    )
    text_rad = float(np.radians(text_deg))
    return orig_height, face_deg, text_rad, text_rad


def assemble_preview_stl(
    base: Any,
    model: str,
    cat_spec: dict[str, Any] | None,
    base_rec: np.ndarray,
    text: str,
    sizing: dict[str, Any],
) -> tuple[bytearray, int]:
    """Assemble fast combined Model + Lid preview STL centered near build-plate origin."""
    s = float(sizing["scale"])
    urn_x, lid_x = -22.0 * s, 70.0 * s
    if cat_spec is not None:
        base_cat = transform_base_records_to_cat_space(
            base_rec, z_shift=base.cat_z_shift, xy_shift=(0.0, 0.0), scale_factor=s
        )
        cat_prev = scale_records(
            cat_spec["preview_records"], scale_factor=s, orig_center_xy=0.0, target_center_xy=(0.0, 0.0)
        )
        urn_part = rotate_records_xy(
            np.concatenate([cat_prev, base_cat]),
            angle_rad=(np.pi / 2) - cat_spec["text_azimuth_rad"],
        )
        urn_part = translate_xy(urn_part, urn_x, 0.0)
    else:
        urn_part = ground_and_place_base(base_rec, base.cat_z_shift, (urn_x, 0.0), s)

    lid = base.get_lid_for_model(model)
    lid_part = scale_records(
        lid["records"], scale_factor=s, orig_center_xy=lid["center_xy"], target_center_xy=(lid_x, 0.0)
    )
    return parts_to_stl_bytes(
        (urn_part, lid_part), f"Preview {model} + Lid: {text or 'Plain'} ({sizing['weightKg']}kg)"
    )


def assemble_full_export_stl(
    base: Any,
    model: str,
    export_mode: str,
    cat_spec: dict[str, Any] | None,
    base_rec: np.ndarray,
    text: str,
    sizing: dict[str, Any],
) -> tuple[bytearray, int]:
    """Assemble full-resolution Model Only or Model + Lid binary STL on build plate."""
    s = float(sizing["scale"])
    both = export_mode == "model_and_lid"
    urn_xy = (128.0 + 20.0 * s, 128.0) if both else (128.0, 128.0)
    lid_xy = (128.0 - 72.0 * s, 128.0)

    parts: list[np.ndarray] = []
    if cat_spec is not None:
        parts.append(
            scale_records(cat_spec["body_records"], scale_factor=s, orig_center_xy=128.0, target_center_xy=urn_xy)
        )
        parts.append(
            transform_base_records_to_cat_space(base_rec, z_shift=base.cat_z_shift, xy_shift=urn_xy, scale_factor=s)
        )
        if len(cat_spec["disc_records"]) > 0:
            parts.append(
                scale_records(cat_spec["disc_records"], scale_factor=s, orig_center_xy=128.0, target_center_xy=urn_xy)
            )
    elif both:
        parts.append(ground_and_place_base(base_rec, base.cat_z_shift, urn_xy, s))
    else:
        parts.append(scale_records(base_rec, scale_factor=s, orig_center_xy=0.0, target_center_xy=(0.0, 0.0)))

    if both:
        lid = base.get_lid_for_model(model)
        parts.append(
            scale_records(lid["records"], scale_factor=s, orig_center_xy=lid["center_xy"], target_center_xy=lid_xy)
        )
    header = (
        f"Engraved {model} ({export_mode}): {text} ({sizing['weightKg']}kg)"
        if text
        else f"Plain {model} ({export_mode}) ({sizing['weightKg']}kg)"
    )
    return parts_to_stl_bytes(parts, header)
