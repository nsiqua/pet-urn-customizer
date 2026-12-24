"""Ready-to-print Bambu Studio `.3mf` exporter for Pet Urn Customizer.

Packages the Boolean-engraved Urn (`object id="5"`) and flipped handle-up Lid (`object id="2"`)
into a fast, parallel-DEFLATE Bambu Studio `.3mf` archive with external-only tree supports
baked into `Metadata/project_settings.config` and supports disabled per-object on the Lid.
"""
from __future__ import annotations

import datetime
import hashlib
import io
import json
import math
import os
import threading
import zipfile
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from xml.sax.saxutils import quoteattr

import numpy as np

from stl_io import STL_DTYPE, ground_and_place_base, rotate_records_xy, transform_base_records_to_cat_space

WORKSPACE_DIR = Path(__file__).resolve().parent
ASSETS_DIR = WORKSPACE_DIR / "assets"

DEFLATE_LEVEL = 6
PARALLEL_WORKERS = min(8, max(2, os.cpu_count() or 4))
_COMPRESS_POOL = ThreadPoolExecutor(max_workers=PARALLEL_WORKERS)
_XML_CHUNK_ROWS = 150_000

PLATE_SIZE_MM = 256.0
SAFE_MIN_MM = 10.0
SAFE_MAX_MM = 246.0
MIN_OBJECT_GAP_MM = 10.0

_BODY_DEDUP_LOCK = threading.Lock()
_BODY_DEDUP_CACHE: dict[tuple[Any, ...], tuple[np.ndarray, np.ndarray]] = {}

_CONTENT_TYPES_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
 <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
 <Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>
 <Default Extension="png" ContentType="image/png"/>
 <Default Extension="gcode" ContentType="text/x.gcode"/>
</Types>"""

_ROOT_RELS_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
 <Relationship Target="/3D/3dmodel.model" Id="rel-1" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>
 <Relationship Target="/Metadata/plate_1.png" Id="rel-2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/thumbnail"/>
 <Relationship Target="/Metadata/plate_1.png" Id="rel-4" Type="http://schemas.bambulab.com/package/2021/cover-thumbnail-middle"/>
 <Relationship Target="/Metadata/plate_1_small.png" Id="rel-5" Type="http://schemas.bambulab.com/package/2021/cover-thumbnail-small"/>
</Relationships>"""

_MODEL_RELS_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
 <Relationship Target="/3D/Objects/object_11.model" Id="rel-1" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>
 <Relationship Target="/3D/Objects/object_12.model" Id="rel-2" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>
</Relationships>"""

_CUT_INFO_XML = b"""<?xml version="1.0" encoding="utf-8"?>
<objects>
 <object id="1"><cut_id id="0" check_sum="1" connectors_cnt="0"/></object>
 <object id="2"><cut_id id="0" check_sum="1" connectors_cnt="0"/></object>
</objects>"""

_SLICE_INFO_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<config>
  <header>
    <header_item key="X-BBL-Client-Type" value="slicer"/>
    <header_item key="X-BBL-Client-Version" value="02.09.01.70"/>
  </header>
</config>"""

_FILAMENT_SEQ_JSON = b'{"plate_1":{"nozzle_sequence":[],"optimal_assignment":[],"sequence":[]}}'

_MODEL_XML_HEAD = (
    b'<?xml version="1.0" encoding="UTF-8"?>\n'
    b'<model unit="millimeter" xml:lang="en-US" '
    b'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
    b'xmlns:BambuStudio="http://schemas.bambulab.com/package/2021" '
    b'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" '
    b'requiredextensions="p">\n'
    b' <metadata name="BambuStudio:3mfVersion">1</metadata>\n'
    b" <resources>\n"
)
_MODEL_XML_TAIL = b" </resources>\n <build/>\n</model>\n"

_SUPPORT_DIFF_KEYS = (
    "enable_support;support_critical_regions_only;support_on_build_plate_only;"
    "support_remove_small_overhang;support_style;support_threshold_angle;support_type"
)


# ---------------------------------------------------------------- Fast DEFLATE & CRC32 Combine
def _gf2_matrix_times(mat: list[int], vec: int) -> int:
    s, idx = 0, 0
    while vec:
        if vec & 1:
            s ^= mat[idx]
        vec >>= 1
        idx += 1
    return s


def _gf2_matrix_square(mat: list[int]) -> list[int]:
    return [_gf2_matrix_times(mat, mat[n]) for n in range(32)]


def crc32_combine(crc1: int, crc2: int, len2: int) -> int:
    """Combine `crc32(A)` and `crc32(B)` into `crc32(A + B)` in O(log(len2)) time."""
    if len2 <= 0:
        return crc1 & 0xFFFFFFFF
    odd = [0xEDB88320] + [1 << i for i in range(31)]
    even = _gf2_matrix_square(odd)
    odd = _gf2_matrix_square(even)
    crc1 &= 0xFFFFFFFF
    crc2 &= 0xFFFFFFFF
    while len2 > 0:
        even = _gf2_matrix_square(odd)
        if len2 & 1:
            crc1 = _gf2_matrix_times(even, crc1)
        len2 >>= 1
        if len2 == 0:
            break
        odd = _gf2_matrix_square(even)
        if len2 & 1:
            crc1 = _gf2_matrix_times(odd, crc1)
        len2 >>= 1
    return (crc1 ^ crc2) & 0xFFFFFFFF


def _compress_raw_deflate_task(args: tuple[bytes, int, bool]) -> tuple[bytes, int, int]:
    data, level, finish = args
    co = zlib.compressobj(level=level, method=zlib.DEFLATED, wbits=-15)
    comp = co.compress(data) + co.flush(zlib.Z_FINISH if finish else zlib.Z_SYNC_FLUSH)
    return comp, (zlib.crc32(data, 0) & 0xFFFFFFFF), len(data)


def _compress_chunk_stream(chunk_iter: Any, level: int = DEFLATE_LEVEL) -> tuple[bytes, int, int]:
    """Compress yielded XML byte blocks across threads in bounded waves (`O(chunk)` peak RAM)."""
    parts: list[bytes] = []
    total_crc, total_len = 0, 0
    wave: list[bytes] = []
    wave_cap = max(1, PARALLEL_WORKERS)

    def _flush(final_wave: bool) -> None:
        nonlocal total_crc, total_len
        n = len(wave)
        tasks = [(blk, level, final_wave and (idx == n - 1)) for idx, blk in enumerate(wave)]
        for comp, crc, length in _COMPRESS_POOL.map(_compress_raw_deflate_task, tasks):
            parts.append(comp)
            total_crc = crc32_combine(total_crc, crc, length)
            total_len += length
        wave.clear()

    for blk in chunk_iter:
        if not blk:
            continue
        if len(wave) >= wave_cap:
            _flush(final_wave=False)
        wave.append(blk)
    if not wave:
        return _compress_raw_deflate_task((b"", level, True))
    _flush(final_wave=True)
    return b"".join(parts), total_crc, total_len


def parallel_compress_deflate(raw_blocks: list[bytes], level: int = DEFLATE_LEVEL) -> tuple[bytes, int, int]:
    """Compress XML byte blocks across threads into one valid raw DEFLATE stream."""
    def _iter_split() -> Any:
        for blk in raw_blocks:
            if not blk:
                continue
            if len(blk) < 512_000:
                yield blk
                continue
            step = max(256_000, len(blk) // PARALLEL_WORKERS)
            pos = 0
            while pos < len(blk):
                if pos + step >= len(blk):
                    end = len(blk)
                else:
                    nl = blk.find(b"\n", pos + step)
                    end = len(blk) if nl == -1 else nl + 1
                yield blk[pos:end]
                pos = end

    return _compress_chunk_stream(_iter_split(), level=level)


def _write_precompressed_zip_entry(
    zf: zipfile.ZipFile,
    arcname: str,
    comp_data: bytes,
    crc: int,
    uncomp_size: int,
) -> None:
    now = datetime.datetime.now()
    zi = zipfile.ZipInfo(
        filename=arcname,
        date_time=(max(1980, now.year), now.month, now.day, now.hour, now.minute, now.second),
    )
    zi.compress_type = zipfile.ZIP_DEFLATED
    zi.external_attr = 0o600 << 16
    zi.CRC = crc & 0xFFFFFFFF
    zi.file_size = int(uncomp_size)
    zi.compress_size = len(comp_data)
    zi.flag_bits = 0x00
    assert zf.fp is not None
    zi.header_offset = zf.fp.tell()
    zf._didModify = True
    use_zip64 = zi.file_size > zipfile.ZIP64_LIMIT or zi.compress_size > zipfile.ZIP64_LIMIT
    zf.fp.write(zi.FileHeader(zip64=use_zip64))
    zf.fp.write(comp_data)
    zf.start_dir = zf.fp.tell()
    zf.filelist.append(zi)
    zf.NameToInfo[zi.filename] = zi


# ---------------------------------------------------------------- Mesh Deduplication & Layout
def _dedup_vertices_spatial(verts_3d: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Deduplicate `(N, 3)` float32 vertices preserving spatial STL order."""
    u32 = np.ascontiguousarray(verts_3d, dtype=np.float32).view(np.uint32)
    h64 = (
        (u32[:, 0].astype(np.uint64) * np.uint64(0x9E3779B185EBCA87))
        ^ (u32[:, 1].astype(np.uint64) * np.uint64(0xC2B2AE3D27D4EB4F))
        ^ u32[:, 2].astype(np.uint64)
    )
    _, first_idx, inv = np.unique(h64, return_index=True, return_inverse=True)
    order = np.argsort(first_idx)
    rank = np.empty_like(order, dtype=np.int32)
    rank[order] = np.arange(len(order), dtype=np.int32)
    return verts_3d[first_idx[order]], rank[inv].reshape(-1, 3)


def _center_and_dedup_records(records: np.ndarray) -> tuple[np.ndarray, np.ndarray, tuple[float, float, float], np.ndarray, np.ndarray]:
    verts_all = np.ascontiguousarray(records["v"].reshape(-1, 3), dtype=np.float32).copy()
    vmin = verts_all.min(axis=0)
    vmax = verts_all.max(axis=0)
    center = 0.5 * (vmin + vmax)
    verts_all -= center
    uniq_v, tris = _dedup_vertices_spatial(verts_all)
    return uniq_v, tris, (float(center[0]), float(center[1]), float(center[2])), vmin, vmax


def _iter_object_xml_chunks(
    object_id: int,
    uuid_str: str,
    verts: np.ndarray,
    tris: np.ndarray,
    chunk_rows: int = _XML_CHUNK_ROWS,
) -> Any:
    """Yield bounded ASCII XML byte chunks for a mesh without allocating a giant whole-mesh string."""
    step = max(1, int(chunk_rows))
    head = (
        f'  <object id="{object_id}" p:UUID="{uuid_str}" type="model">\n'
        f"   <mesh>\n    <vertices>\n"
    ).encode("utf-8")
    yield _MODEL_XML_HEAD + head
    for i in range(0, len(verts), step):
        rows = verts[i : i + step].tolist()
        yield "".join(f'     <vertex x="{x:.7g}" y="{y:.7g}" z="{z:.7g}"/>\n' for x, y, z in rows).encode("ascii")
    yield b"    </vertices>\n    <triangles>\n"
    for i in range(0, len(tris), step):
        rows = tris[i : i + step].tolist()
        yield "".join(f'     <triangle v1="{a}" v2="{b}" v3="{c}"/>\n' for a, b, c in rows).encode("ascii")
    yield b"    </triangles>\n   </mesh>\n  </object>\n" + _MODEL_XML_TAIL


def _compress_object_xml(
    object_id: int,
    uuid_str: str,
    verts: np.ndarray,
    tris: np.ndarray,
    chunk_rows: int | None = None,
) -> tuple[bytes, int, int]:
    """Stream-format and parallel-compress one 3MF `<object>` XML file."""
    rows = _XML_CHUNK_ROWS if chunk_rows is None else max(1, int(chunk_rows))
    return _compress_chunk_stream(_iter_object_xml_chunks(object_id, uuid_str, verts, tris, chunk_rows=rows))


def compute_plate_layout(
    urn_w: float,
    urn_d: float,
    lid_w: float,
    lid_d: float,
) -> dict[str, Any]:
    """Place Urn and flipped Lid collision-free on a 256x256 Plate 1, or split to Plate 2 for giant breeds."""
    usable = SAFE_MAX_MM - SAFE_MIN_MM  # 236 mm
    if lid_w + MIN_OBJECT_GAP_MM + urn_w <= usable and max(lid_d, urn_d) <= usable:
        total_w = lid_w + MIN_OBJECT_GAP_MM + urn_w
        x0 = 128.0 - 0.5 * total_w
        return {
            "plate_count": 1,
            "lid_xy": (round(x0 + 0.5 * lid_w, 3), 128.0),
            "urn_xy": (round(x0 + lid_w + MIN_OBJECT_GAP_MM + 0.5 * urn_w, 3), 128.0),
        }

    if max(urn_w, urn_d, lid_w, lid_d) <= usable:
        lid_xy = (round(SAFE_MIN_MM + 0.5 * lid_w, 3), round(SAFE_MIN_MM + 0.5 * lid_d, 3))
        urn_xy = (round(SAFE_MAX_MM - 0.5 * urn_w, 3), round(SAFE_MAX_MM - 0.5 * urn_d, 3))
        dist = math.hypot(urn_xy[0] - lid_xy[0], urn_xy[1] - lid_xy[1])
        min_radial = 0.5 * max(lid_w, lid_d) + 0.5 * min(urn_w, urn_d) + 4.0
        if dist >= min_radial:
            return {"plate_count": 1, "lid_xy": lid_xy, "urn_xy": urn_xy}

    return {"plate_count": 2, "lid_xy": (400.0, 128.0), "urn_xy": (128.0, 128.0)}


# ---------------------------------------------------------------- 3MF Config Builders
def _patched_project_settings() -> bytes:
    cfg_path = ASSETS_DIR / "project_settings.config"
    data = json.loads(cfg_path.read_text("utf-8")) if cfg_path.is_file() else {}
    data["enable_support"] = "1"
    data["support_type"] = "tree(auto)"
    data["support_style"] = "default"
    data["support_threshold_angle"] = "15"
    data["support_on_build_plate_only"] = "1"
    data["support_critical_regions_only"] = "1"
    data["support_remove_small_overhang"] = "1"
    diff = data.get("different_settings_to_system")
    if isinstance(diff, list) and len(diff) > 0:
        diff[0] = _SUPPORT_DIFF_KEYS
    else:
        data["different_settings_to_system"] = [_SUPPORT_DIFF_KEYS, "", "", "", "", ""]
    return json.dumps(data, indent=4).encode("utf-8")


def _build_3dmodel_xml(urn_xyz: tuple[float, float, float], lid_xyz: tuple[float, float, float]) -> bytes:
    today = datetime.date.today().isoformat()
    ux, uy, uz = urn_xyz
    lx, ly, lz = lid_xyz
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<model unit="millimeter" xml:lang="en-US" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" xmlns:BambuStudio="http://schemas.bambulab.com/package/2021" xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" requiredextensions="p">
 <metadata name="Application">BambuStudio-02.09.01.70</metadata>
 <metadata name="BambuStudio:3mfVersion">1</metadata>
 <metadata name="CreationDate">{today}</metadata>
 <metadata name="ModificationDate">{today}</metadata>
 <resources>
  <object id="2" p:UUID="0000000b-61cb-4c03-9d28-80fed5dfa1dc" type="model">
   <components>
    <component p:path="/3D/Objects/object_11.model" objectid="1" p:UUID="000b0000-b206-40ff-9872-83e8017abed1" transform="1 0 0 0 1 0 0 0 1 0 0 0"/>
   </components>
  </object>
  <object id="5" p:UUID="0000000c-61cb-4c03-9d28-80fed5dfa1dc" type="model">
   <components>
    <component p:path="/3D/Objects/object_12.model" objectid="3" p:UUID="000c0000-b206-40ff-9872-83e8017abed1" transform="1 0 0 0 1 0 0 0 1 0 0 0"/>
   </components>
  </object>
 </resources>
 <build p:UUID="2c7c17d8-22b5-4d84-8835-1976022ea369">
  <item objectid="2" p:UUID="00000002-b1ec-4553-aec9-835e5b724bb4" transform="1 0 0 0 1 0 0 0 1 {lx:.9g} {ly:.9g} {lz:.9g}" printable="1"/>
  <item objectid="5" p:UUID="00000005-b1ec-4553-aec9-835e5b724bb4" transform="1 0 0 0 1 0 0 0 1 {ux:.9g} {uy:.9g} {uz:.9g}" printable="1"/>
 </build>
</model>
"""
    return xml.encode("utf-8")


def _build_model_settings_xml(
    urn_name: str,
    lid_name: str,
    urn_faces: int,
    lid_faces: int,
    urn_center: tuple[float, float, float],
    lid_center: tuple[float, float, float],
    urn_xyz: tuple[float, float, float],
    lid_xyz: tuple[float, float, float],
    plate_count: int,
) -> bytes:
    q_urn, q_lid = quoteattr(urn_name), quoteattr(lid_name)
    if plate_count == 1:
        plates_xml = """  <plate>
    <metadata key="plater_id" value="1"/>
    <metadata key="plater_name" value=""/>
    <metadata key="locked" value="false"/>
    <metadata key="filament_map_mode" value="Auto For Flush"/>
    <metadata key="filament_maps" value="1 1 1 1"/>
    <metadata key="filament_volume_maps" value="0 0 0 0"/>
    <metadata key="thumbnail_file" value="Metadata/plate_1.png"/>
    <metadata key="thumbnail_no_light_file" value="Metadata/plate_no_light_1.png"/>
    <metadata key="top_file" value="Metadata/top_1.png"/>
    <metadata key="pick_file" value="Metadata/pick_1.png"/>
    <model_instance><metadata key="object_id" value="2"/><metadata key="instance_id" value="0"/><metadata key="identify_id" value="3693"/></model_instance>
    <model_instance><metadata key="object_id" value="5"/><metadata key="instance_id" value="0"/><metadata key="identify_id" value="3715"/></model_instance>
  </plate>"""
    else:
        plates_xml = """  <plate>
    <metadata key="plater_id" value="1"/>
    <metadata key="plater_name" value=""/>
    <metadata key="locked" value="false"/>
    <metadata key="filament_map_mode" value="Auto For Flush"/>
    <metadata key="filament_maps" value="1 1 1 1"/>
    <metadata key="filament_volume_maps" value="0 0 0 0"/>
    <metadata key="thumbnail_file" value="Metadata/plate_1.png"/>
    <metadata key="thumbnail_no_light_file" value="Metadata/plate_no_light_1.png"/>
    <metadata key="top_file" value="Metadata/top_1.png"/>
    <metadata key="pick_file" value="Metadata/pick_1.png"/>
    <model_instance><metadata key="object_id" value="5"/><metadata key="instance_id" value="0"/><metadata key="identify_id" value="3715"/></model_instance>
  </plate>
  <plate>
    <metadata key="plater_id" value="2"/>
    <metadata key="plater_name" value=""/>
    <metadata key="locked" value="false"/>
    <metadata key="filament_map_mode" value="Auto For Flush"/>
    <metadata key="filament_maps" value="1 1 1 1"/>
    <metadata key="filament_volume_maps" value="0 0 0 0"/>
    <metadata key="thumbnail_file" value="Metadata/plate_1.png"/>
    <model_instance><metadata key="object_id" value="2"/><metadata key="instance_id" value="0"/><metadata key="identify_id" value="3693"/></model_instance>
  </plate>"""

    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<config>
  <object id="2">
    <metadata key="name" value={q_lid}/>
    <metadata key="extruder" value="1"/>
    <metadata key="enable_support" value="0"/>
    <metadata face_count="{lid_faces}"/>
    <part id="1" subtype="normal_part" uuid="b19eb4fc-e366-478a-85be-4e81ba3bd29c">
      <metadata key="name" value={q_lid}/>
      <metadata key="matrix" value="1 0 0 0 0 1 0 0 0 0 1 0 0 0 0 1"/>
      <metadata key="source_file" value={q_lid}/>
      <metadata key="source_object_id" value="0"/>
      <metadata key="source_volume_id" value="0"/>
      <metadata key="source_offset_x" value="{lid_center[0]:.16g}"/>
      <metadata key="source_offset_y" value="{lid_center[1]:.16g}"/>
      <metadata key="source_offset_z" value="{lid_center[2]:.16g}"/>
      <mesh_stat face_count="{lid_faces}" edges_fixed="0" degenerate_facets="0" facets_removed="0" facets_reversed="0" backwards_edges="0"/>
    </part>
  </object>
  <object id="5">
    <metadata key="name" value={q_urn}/>
    <metadata key="extruder" value="1"/>
    <metadata face_count="{urn_faces}"/>
    <part id="3" subtype="normal_part" uuid="83515deb-3ce9-4cad-bb1c-15984636aebf">
      <metadata key="name" value={q_urn}/>
      <metadata key="matrix" value="1 0 0 0 0 1 0 0 0 0 1 0 0 0 0 1"/>
      <metadata key="source_file" value={q_urn}/>
      <metadata key="source_object_id" value="0"/>
      <metadata key="source_volume_id" value="0"/>
      <metadata key="source_offset_x" value="{urn_center[0]:.16g}"/>
      <metadata key="source_offset_y" value="{urn_center[1]:.16g}"/>
      <metadata key="source_offset_z" value="{urn_center[2]:.16g}"/>
      <mesh_stat face_count="{urn_faces}" edges_fixed="0" degenerate_facets="0" facets_removed="0" facets_reversed="0" backwards_edges="0"/>
    </part>
  </object>
{plates_xml}
  <assemble>
   <assemble_item object_id="2" instance_id="0" transform="1 0 0 0 1 0 0 0 1 {lid_xyz[0]:.9g} {lid_xyz[1]:.9g} {lid_xyz[2]:.9g}" offset="0 0 0" />
   <assemble_item object_id="2" volume_id="0" transform="1 0 0 0 1 0 0 0 1 0 0 0" />
   <assemble_item object_id="5" instance_id="0" transform="1 0 0 0 1 0 0 0 1 {urn_xyz[0]:.9g} {urn_xyz[1]:.9g} {urn_xyz[2]:.9g}" offset="0 0 0" />
   <assemble_item object_id="5" volume_id="0" transform="1 0 0 0 1 0 0 0 1 0 0 0" />
  </assemble>
</config>
"""
    return xml.encode("utf-8")


# ---------------------------------------------------------------- Main 3MF Assembler
def _array_sig(arr: np.ndarray) -> str:
    if len(arr) == 0:
        return "empty"
    step = max(1, len(arr) // 64)
    h = hashlib.blake2b(digest_size=16)
    h.update(np.ascontiguousarray(arr[::step]).tobytes())
    h.update(np.ascontiguousarray(arr[-1:]).tobytes())
    return h.hexdigest()


def _get_or_dedup_unscaled_body(
    model_id: str, cat_body_rec: np.ndarray, cat_disc_rec: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    key = (model_id, len(cat_body_rec), len(cat_disc_rec), _array_sig(cat_body_rec), _array_sig(cat_disc_rec))
    with _BODY_DEDUP_LOCK:
        cached = _BODY_DEDUP_CACHE.get(key)
        if cached is not None:
            return cached
    parts = [cat_body_rec]
    if len(cat_disc_rec) > 0:
        parts.append(cat_disc_rec)
    body_all = np.concatenate(parts) if len(parts) > 1 else parts[0]
    v_raw = np.ascontiguousarray(body_all["v"].reshape(-1, 3), dtype=np.float32).copy()
    v_raw[:, 0] -= np.float32(128.0)
    v_raw[:, 1] -= np.float32(128.0)
    uniq_v, tris = _dedup_vertices_spatial(v_raw)
    with _BODY_DEDUP_LOCK:
        if len(_BODY_DEDUP_CACHE) > 2:
            _BODY_DEDUP_CACHE.clear()
        _BODY_DEDUP_CACHE[key] = (uniq_v, tris)
    return uniq_v, tris


def assemble_bambu_3mf(
    *,
    model_id: str,
    urn_prefix: str,
    clean_text: str,
    scale_factor: float,
    base_rec: np.ndarray,
    base_z_shift: float,
    cat_body_rec: np.ndarray | None,
    cat_disc_rec: np.ndarray | None,
    text_azimuth_rad: float,
    lid_rec: np.ndarray,
    lid_center_xy: tuple[float, float],
) -> bytes:
    """Assemble Boolean-engraved Urn + flipped Lid into a ready-to-print Bambu Studio `.3mf`."""
    s = float(scale_factor)

    # 1. Build Urn vertices & triangles oriented toward -Y (Bambu Studio plate front)
    if cat_body_rec is not None:
        base_cat = transform_base_records_to_cat_space(base_rec, z_shift=base_z_shift, xy_shift=(0.0, 0.0), scale_factor=1.0)
        base_v0, base_tris = _dedup_vertices_spatial(np.ascontiguousarray(base_cat["v"].reshape(-1, 3), dtype=np.float32))
        body_v0, body_tris = _get_or_dedup_unscaled_body(
            model_id, cat_body_rec, cat_disc_rec if cat_disc_rec is not None else np.zeros(0, dtype=STL_DTYPE)
        )
        all_v = np.vstack([base_v0, body_v0]) * np.float32(s)
        all_tris = np.vstack([base_tris, body_tris + np.int32(len(base_v0))])
        psi = -0.5 * math.pi - float(text_azimuth_rad)
    else:
        base_g = ground_and_place_base(base_rec, base_z_shift, (0.0, 0.0), 1.0)
        base_g = rotate_records_xy(base_g, math.pi, center_xy=0.0)
        all_v, all_tris = _dedup_vertices_spatial(np.ascontiguousarray(base_g["v"].reshape(-1, 3), dtype=np.float32))
        all_v = all_v * np.float32(s)
        psi = 0.0

    if abs(psi) > 1e-6:
        c, sn = math.cos(psi), math.sin(psi)
        rot = np.array([[c, sn, 0.0], [-sn, c, 0.0], [0.0, 0.0, 1.0]], dtype=np.float32)
        all_v = all_v @ rot

    u_min = all_v.min(axis=0)
    u_max = all_v.max(axis=0)
    u_center = 0.5 * (u_min + u_max)
    urn_verts = all_v - u_center
    urn_w, urn_d, urn_h = float(u_max[0] - u_min[0]), float(u_max[1] - u_min[1]), float(u_max[2] - u_min[2])

    # 2. Build already-flipped Upright Lid vertices & triangles
    lid_v, lid_tris, _, l_min, l_max = _center_and_dedup_records(lid_rec)
    lid_v = lid_v * np.float32(s)
    lid_w = float(l_max[0] - l_min[0]) * s
    lid_d = float(l_max[1] - l_min[1]) * s
    lid_h = float(l_max[2] - l_min[2]) * s

    layout = compute_plate_layout(urn_w, urn_d, lid_w, lid_d)
    urn_xyz = (layout["urn_xy"][0], layout["urn_xy"][1], 0.5 * urn_h)
    lid_xyz = (layout["lid_xy"][0], layout["lid_xy"][1], 0.5 * lid_h)

    lid_comp, lid_crc, lid_ulen = _compress_object_xml(1, "000b0000-81cb-4c03-9d28-80fed5dfa1dc", lid_v, lid_tris)
    urn_comp, urn_crc, urn_ulen = _compress_object_xml(3, "000c0000-81cb-4c03-9d28-80fed5dfa1dc", urn_verts, all_tris)

    urn_label = f"{urn_prefix}_{clean_text}.stl" if clean_text else f"{urn_prefix}.stl"
    lid_label = f"{urn_prefix}_Lid.stl"
    model_settings_xml = _build_model_settings_xml(
        urn_name=urn_label,
        lid_name=lid_label,
        urn_faces=len(all_tris),
        lid_faces=len(lid_tris),
        urn_center=(128.0 + float(u_center[0]), 128.0 + float(u_center[1]), float(u_center[2])),
        lid_center=(lid_center_xy[0], lid_center_xy[1], 0.5 * lid_h),
        urn_xyz=urn_xyz,
        lid_xyz=lid_xyz,
        plate_count=layout["plate_count"],
    )

    if layout["plate_count"] == 1:
        p1_bbox = [
            round(min(urn_xyz[0] - 0.5 * urn_w, lid_xyz[0] - 0.5 * lid_w), 2),
            round(min(urn_xyz[1] - 0.5 * urn_d, lid_xyz[1] - 0.5 * lid_d), 2),
            round(max(urn_xyz[0] + 0.5 * urn_w, lid_xyz[0] + 0.5 * lid_w), 2),
            round(max(urn_xyz[1] + 0.5 * urn_d, lid_xyz[1] + 0.5 * lid_d), 2),
        ]
    else:
        p1_bbox = [
            round(urn_xyz[0] - 0.5 * urn_w, 2),
            round(urn_xyz[1] - 0.5 * urn_d, 2),
            round(urn_xyz[0] + 0.5 * urn_w, 2),
            round(urn_xyz[1] + 0.5 * urn_d, 2),
        ]
    plate1_json = json.dumps({
        "bbox_all": p1_bbox,
        "bed_type": "textured_plate",
        "nozzle_diameter": 0.4,
        "version": 2,
    }).encode("utf-8")

    out_buf = io.BytesIO()
    with zipfile.ZipFile(out_buf, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=DEFLATE_LEVEL) as zf:
        zf.writestr("[Content_Types].xml", _CONTENT_TYPES_XML)
        zf.writestr("_rels/.rels", _ROOT_RELS_XML)
        zf.writestr("3D/3dmodel.model", _build_3dmodel_xml(urn_xyz, lid_xyz))
        zf.writestr("3D/_rels/3dmodel.model.rels", _MODEL_RELS_XML)
        _write_precompressed_zip_entry(zf, "3D/Objects/object_11.model", lid_comp, lid_crc, lid_ulen)
        _write_precompressed_zip_entry(zf, "3D/Objects/object_12.model", urn_comp, urn_crc, urn_ulen)
        zf.writestr("Metadata/model_settings.config", model_settings_xml)
        zf.writestr("Metadata/project_settings.config", _patched_project_settings())
        zf.writestr("Metadata/cut_information.xml", _CUT_INFO_XML)
        zf.writestr("Metadata/slice_info.config", _SLICE_INFO_XML)
        zf.writestr("Metadata/filament_sequence.json", _FILAMENT_SEQ_JSON)
        zf.writestr("Metadata/plate_1.json", plate1_json)
        if layout["plate_count"] > 1:
            p2_bbox = [
                round(128.0 - 0.5 * lid_w, 2), round(128.0 - 0.5 * lid_d, 2),
                round(128.0 + 0.5 * lid_w, 2), round(128.0 + 0.5 * lid_d, 2),
            ]
            zf.writestr("Metadata/plate_2.json", json.dumps({"bbox_all": p2_bbox, "bed_type": "textured_plate", "nozzle_diameter": 0.4, "version": 2}).encode("utf-8"))
        for png_name in ("plate_1.png", "plate_1_small.png", "plate_no_light_1.png", "top_1.png", "pick_1.png"):
            p = ASSETS_DIR / png_name
            if p.is_file():
                zf.writestr(f"Metadata/{png_name}", p.read_bytes(), compress_type=zipfile.ZIP_STORED)
    return out_buf.getvalue()


def preflight_verify_3mf_pipeline(eng: Any, model: str, clean_text: str, weight_kg: float, font: str = "Arial") -> None:
    """Run a fast (<25 ms) end-to-end text-cutter + `.3mf` packaging self-test before Stripe checkout."""
    base, cat_spec, sizing = eng._resolve_model_sizing(model, "model_and_lid", weight_kg)
    base.get_lid_for_model(model)
    if clean_text:
        front_angle = cat_spec["front_angle"] if cat_spec is not None else eng.FRONT_ANGLE
        cutter = eng.build_cutter(clean_text, base, front_angle=front_angle, scale_factor=float(sizing["scale"]), font=font)
        if cutter.num_tri() <= 0:
            raise eng.EngraveError("Text outline produced no 3D geometry to engrave.")

    probe_rec = np.zeros(2, dtype=STL_DTYPE)
    probe_rec["v"][0] = [[0.0, 0.0, 0.0], [1.0, 0.0, 0.0], [0.0, 1.0, 0.0]]
    probe_rec["v"][1] = [[0.0, 0.0, 0.0], [0.0, 0.0, 1.0], [1.0, 0.0, 0.0]]
    probe_bytes = assemble_bambu_3mf(
        model_id=model,
        urn_prefix="Preflight",
        clean_text=clean_text,
        scale_factor=float(sizing["scale"]),
        base_rec=probe_rec,
        base_z_shift=0.0,
        cat_body_rec=None,
        cat_disc_rec=None,
        text_azimuth_rad=0.0,
        lid_rec=probe_rec,
        lid_center_xy=(128.0, 128.0),
    )
    with zipfile.ZipFile(io.BytesIO(probe_bytes), "r") as zf:
        if zf.testzip() is not None or "3D/Objects/object_12.model" not in zf.namelist():
            raise RuntimeError("Preflight .3mf archive verification failed.")
