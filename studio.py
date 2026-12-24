"""Mesh data for the studio viewer. All coordinates are millimetres, Z up."""
from __future__ import annotations

import gzip
import io
import json
import logging
import math
import threading
from functools import lru_cache

import manifold3d as m3d
import numpy as np
from PIL import Image, ImageDraw

import bambu_export
import engraver
import stl_io

_preview_lock = threading.Lock()
_CLUSTER_THRESHOLD = 1_000_000


def _cluster_base(vertices, triangles):
    """Reduce peak memory before simplifying multi-million-triangle screw meshes."""
    # A 0.02 mm cell has a diagonal below 0.035 mm. Reserve another
    # 0.025 mm for simplification. No clustered data goes back to export.
    cells = np.rint(vertices / 0.02).astype(np.int32)
    _, index = np.unique(np.ascontiguousarray(cells).view("V12").ravel(), return_inverse=True)
    index = index.ravel()
    counts = np.bincount(index)
    centers = np.column_stack([np.bincount(index, axis) / counts for axis in vertices.T])
    faces = index.astype(np.uint32)[triangles]
    a, b, c = faces.T
    keep = (a != b) & (b != c) & (a != c)
    reduced = m3d.Manifold(m3d.Mesh(vert_properties=centers.astype("f"), tri_verts=faces[keep]))
    if reduced.status() != m3d.Error.NoError:
        raise RuntimeError(f"Invalid detailed base: {reduced.status()}")
    return reduced


def _prepare_detail(base):
    try:
        # Keep the full solid for production. Only the interactive copy is simplified.
        with base._mesh_lock:
            if base.n_base_tris < _CLUSTER_THRESHOLD:
                detail = base.manifold.simplify(0.06)
            else:
                # Finish simplification before allocating the full production solid.
                if "manifold" in vars(base):
                    mesh = base.manifold.to_mesh()
                    reduced = _cluster_base(mesh.vert_properties[:, :3], mesh.tri_verts)
                    del mesh
                else:
                    reduced = _cluster_base(*base.indexed_base)
                detail = reduced.simplify(0.025)
                del reduced
        if detail.num_tri() == 0:
            raise RuntimeError("Empty detailed preview")
        base.studio_base = detail
        base.detail_state = "ready"
    except Exception:
        base.detail_state = "failed"
        logging.getLogger(__name__).exception("Could not prepare detailed base")
        return
    try:
        base.full_mesh()
    except Exception:
        # Export will retry under the mesh lock and report any persistent error.
        logging.getLogger(__name__).exception("Could not warm the full export mesh")


def prepare_detail(base):
    """Start once after sending the first preview, independent of the selected breed."""
    with _preview_lock:
        if hasattr(base, "detail_state"):
            return
        base.detail_state = "loading"
        try:
            threading.Thread(target=_prepare_detail, args=(base,), daemon=True).start()
        except RuntimeError:
            base.detail_state = "failed"
            logging.getLogger(__name__).exception("Could not start base preparation")


def _bounds(points):
    # Scalar reductions avoid a slow three-component reduction on large meshes.
    return np.array([(axis.min(), axis.max()) for axis in points.T]).T


def _body(cat):
    """Orient like the exporter. Measure the original, display a lighter indexed mesh."""
    angle = -math.pi / 2 - cat["text_azimuth_rad"]
    c, s = math.cos(angle), math.sin(angle)
    rot = np.array([[c, s, 0], [-s, c, 0], [0, 0, 1]], dtype="f")
    boxes = []
    for part in (cat["body_records"], cat["disc_records"]):
        for start in range(0, len(part), 100000):
            xyz = part["v"][start:start + 100000].reshape(-1, 3)
            boxes.extend(_bounds((xyz - np.array([128, 128, 0], dtype="f")) @ rot))
    vertices = cat["preview_records"]["v"].reshape(-1, 3) @ rot
    unique, index = np.unique(vertices.view("V12").ravel(), return_inverse=True)
    return unique.view("<f4"), index.astype("<u4").ravel(), _bounds(np.array(boxes))


def preview(model, weight, text, font, include_body):
    """Return JSON metadata and packed float/uint arrays for independent viewer parts."""
    with _preview_lock:
        base, cat, sizing = engraver._resolve_model_sizing(model, "model_and_lid", weight)
        scale = sizing["scale"]
        solid = getattr(base, "studio_base", base.preview)
        detailed = solid is not base.preview
        if text.strip():
            cutter = engraver.build_cutter(
                engraver.normalise_text(text, font), base,
                front_angle=cat["front_angle"] if cat else engraver.FRONT_ANGLE,
                scale_factor=scale, font=font,
            )
            solid = solid - cutter
        foot = stl_io.manifold_to_records(solid)
        body = indices = np.empty(0, dtype="f")
        if cat:
            if "studio_mesh" not in cat:
                cat["studio_mesh"] = _body(cat)
            body, indices, body_box = cat["studio_mesh"]
            if not include_body:
                body = indices = np.empty(0, dtype="f")
            foot = stl_io.transform_base_records_to_cat_space(foot, base.cat_z_shift)
            angle = -math.pi / 2 - cat["text_azimuth_rad"]
        else:
            foot = stl_io.ground_and_place_base(foot, base.cat_z_shift, (0, 0), 1.0)
            angle = math.pi
        foot_v = stl_io.rotate_records_xy(foot, angle)["v"].reshape(-1, 3)
        box = _bounds(foot_v)
        if cat:
            box = _bounds(np.vstack([box, body_box]))
        lid = base.get_lid_for_model(model)
        lid_v = lid["records"]["v"].reshape(-1, 3)
        lid_box = _bounds(lid_v)
        lid_v = lid_v - lid_box.mean(axis=0)
        size = (box[1] - box[0]) * scale
        lid_size = (lid_box[1] - lid_box[0]) * scale
        layout = bambu_export.compute_plate_layout(*map(float, size[:2]), *map(float, lid_size[:2]))
        arrays = [foot_v.ravel(), body, indices, lid_v.ravel()]
        meta = dict(detailed=detailed, layout=layout, size=size.tolist(), center=box.mean(axis=0).tolist(),
                    lidHeight=float(lid_size[2]), hasLid=lid["has_real_lid"],
                    plate=bambu_export.PLATE_SIZE_MM, sizing=sizing,
                    baseHeight=base.orig_height * scale, lengths=[a.size for a in arrays])
        payload = b"".join(a.tobytes() for a in arrays)
    return gzip.compress(payload, compresslevel=1), json.dumps(meta)


@lru_cache(maxsize=96)
def thumbnail(path, version, is_base):
    """Rasterize a small sample of STL faces without evicting the active 3D model."""
    header, count = stl_io.read_stl_header(path)
    records = np.memmap(path, dtype=stl_io.STL_DTYPE, mode="r", offset=84, shape=(count,))
    sample = records[::max(1, count // 100000)]
    angle = math.radians(stl_io.parse_blank_header(header).get("face_deg", 42) + 18)
    c, s = math.cos(angle), math.sin(angle)
    tilt = 0.42 if is_base else 0.18
    basis = np.array([[-s, c, 0], [tilt*c, tilt*s, -1], [c, s, tilt]], dtype="f")
    points = sample["v"] @ basis.T
    lo, hi = _bounds(points.reshape(-1, 3))
    xy = (points[:, :, :2] - (lo[:2]+hi[:2])/2) * (110/max(1, *(hi-lo)[:2])) + 64
    light = np.clip(150 + (sample["n"] @ basis.T) @ [-55, -75, 42], 85, 249)
    image = Image.new("RGBA", (128, 128))
    draw = ImageDraw.Draw(image)
    for i in np.argsort(points[:, :, 2].mean(axis=1)):
        color = (int(light[i]),) * 3
        draw.polygon(xy[i].ravel().tolist(), fill=color)
        x, y = xy[i, 0]
        draw.ellipse((x-1, y-1, x+1, y+1), fill=color)
    result = io.BytesIO()
    image.save(result, "PNG")
    return result.getvalue()
