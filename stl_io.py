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
