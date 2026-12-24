"""Local HTTP server for Pet Urn Customizer (Python standard library only).

Run:   python server.py      then open http://localhost:8000
"""
from __future__ import annotations

import faulthandler
import importlib
import json
import logging
import os
import re
import sys
import threading
import time
import traceback
import types
import urllib.parse
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import engraver
import licensing
import model_downloads
import studio

logger = logging.getLogger(__name__)

def _resolve_listen_port() -> int:
    raw = str(os.environ.get("PET_URN_PORT", "8000") or "8000").strip()
    try:
        port = int(raw)
        return port if 1 <= port <= 65535 else 8000
    except ValueError:
        return 8000


HOST, PORT = "127.0.0.1", _resolve_listen_port()
MAX_BODY_BYTES = 1024 * 1024
INDEX = Path(__file__).with_name("index.html")
ENGR_FILE = Path(__file__).with_name("engraver.py")
CAT_FILE = Path(__file__).with_name("catalog.py")
STL_FILE = Path(__file__).with_name("stl_io.py")
BAMBU_FILE = Path(__file__).with_name("bambu_export.py")
LIC_FILE = Path(__file__).with_name("licensing.py")
MODEL_DL_FILE = Path(__file__).with_name("model_downloads.py")
ERROR_LOG = Path(__file__).with_name("server_error.log")
_engr_mtime = ENGR_FILE.stat().st_mtime
_cat_mtime = CAT_FILE.stat().st_mtime if CAT_FILE.exists() else 0.0
_stl_mtime = STL_FILE.stat().st_mtime if STL_FILE.exists() else 0.0
_bambu_mtime = BAMBU_FILE.stat().st_mtime if BAMBU_FILE.exists() else 0.0
_lic_mtime = LIC_FILE.stat().st_mtime if LIC_FILE.exists() else 0.0
_model_dl_mtime = MODEL_DL_FILE.stat().st_mtime if MODEL_DL_FILE.exists() else 0.0
_RELOAD_LOCK = threading.Lock()
_ERROR_LOG_LOCK = threading.Lock()
_BASE_LOCK = engraver._LOCK
_license_mgr = licensing.LicenseManager()
_load_error: str | None = None


def _download_scan_dir() -> Path:
    base = engraver._base
    return getattr(base, "_scan_dir", Path(__file__).resolve().parent) if base is not None else Path(__file__).resolve().parent


def _on_download_installed() -> None:
    base = engraver._base
    if base is not None:
        base.refresh_catalog()


_download_mgr = model_downloads.ModelDownloadManager(
    get_scan_dir=_download_scan_dir,
    on_model_installed=_on_download_installed,
)


def _backfill_base(cached_base: Any, eng: types.ModuleType) -> Any:
    """Upgrade an already-loaded `Base` instance across `engraver.py` hot-reloads."""
    cached_base.__class__ = eng.Base
    if not hasattr(cached_base, "prof_z"):
        v = cached_base.manifold.to_mesh().vert_properties[:, :3].astype("float64")
        r = (v[:, 0] ** 2 + v[:, 1] ** 2) ** 0.5
        cached_base._outer_profile(v[:, 2], r)
    if not hasattr(cached_base, "orig_height"):
        cached_base.orig_height = cached_base.z_max - cached_base.z_min
    if not hasattr(cached_base, "cat_z_shift"):
        cached_base.cat_z_shift = float(-cached_base.z_min)
    if not hasattr(cached_base, "n_base_tris"):
        cached_base.n_base_tris = cached_base.manifold.num_tri()
    if not hasattr(cached_base, "_model_lock"):
        cached_base._model_lock = threading.Lock()
    if not hasattr(cached_base, "_mesh_lock"):
        cached_base._mesh_lock = threading.Lock()
    if not hasattr(cached_base, "_breed_lru"):
        cached_base._breed_lru = OrderedDict((k, None) for k in getattr(cached_base, "cat_models", {}))
    if not hasattr(cached_base, "max_cached_breeds"):
        cached_base.max_cached_breeds = 1
    cached_base.preview = cached_base._preview_shape()
    if not hasattr(cached_base, "lids"):
        cached_base._init_lids(eng.LID_STL)
    cached_base.refresh_catalog()
    with cached_base._model_lock:
        for cm in list(getattr(cached_base, "cat_models", {}).values()):
            _, f_deg, t_rad, f_ang = cached_base._detect_cat_symmetry(
                cm["body_records"], cm.get("face_azimuth_deg")
            )
            cm["face_azimuth_deg"] = f_deg
            cm["text_azimuth_rad"] = t_rad
            cm["front_angle"] = f_ang
    return cached_base


def _current_engraver() -> types.ModuleType:
    """Reload core Python modules if modified, preserving `_base`, `_LOCK`, and `_license_mgr`."""
    global _engr_mtime, _cat_mtime, _stl_mtime, _bambu_mtime, _lic_mtime, _model_dl_mtime, _license_mgr, _download_mgr
    with _RELOAD_LOCK:
        mtime = ENGR_FILE.stat().st_mtime
        c_mtime = CAT_FILE.stat().st_mtime if CAT_FILE.exists() else 0.0
        s_mtime = STL_FILE.stat().st_mtime if STL_FILE.exists() else 0.0
        b_mtime = BAMBU_FILE.stat().st_mtime if BAMBU_FILE.exists() else 0.0
        l_mtime = LIC_FILE.stat().st_mtime if LIC_FILE.exists() else 0.0
        mdl_mtime = MODEL_DL_FILE.stat().st_mtime if MODEL_DL_FILE.exists() else 0.0
        if l_mtime != _lic_mtime:
            prev_mode = _license_mgr.app_mode
            prev_pending = dict(_license_mgr._pending_orders)
            importlib.reload(licensing)
            _license_mgr = licensing.LicenseManager(
                workspace_dir=_license_mgr.workspace_dir,
                stripe_config_path=_license_mgr.stripe_config_path,
                master_key_path=_license_mgr.master_key_path,
                paid_sessions_path=_license_mgr.paid_sessions_path,
            )
            if _license_mgr.is_master_host and prev_mode in ("master", "licensee"):
                _license_mgr._app_mode = prev_mode
            _license_mgr._pending_orders = prev_pending
            _lic_mtime = l_mtime
        if mdl_mtime != _model_dl_mtime and _download_mgr.snapshot().get("status") != "downloading":
            importlib.reload(model_downloads)
            _download_mgr = model_downloads.ModelDownloadManager(
                get_scan_dir=_download_scan_dir,
                on_model_installed=_on_download_installed,
            )
            _model_dl_mtime = mdl_mtime
        if mtime != _engr_mtime or c_mtime != _cat_mtime or s_mtime != _stl_mtime or b_mtime != _bambu_mtime:
            with _BASE_LOCK:
                cached_base = engraver._base
                importlib.reload(engraver)
                engraver._LOCK = _BASE_LOCK
                if cached_base is not None:
                    cached_base = _backfill_base(cached_base, engraver)
                engraver._base = cached_base
                _engr_mtime, _cat_mtime, _stl_mtime, _bambu_mtime = mtime, c_mtime, s_mtime, b_mtime
                logger.info("[server] reloaded customizer modules")
        return engraver


def _record_server_error(context: str, exc: BaseException, error_log: Path | None = None) -> str:
    """Append full diagnostic traceback to `server_error.log` and return a safe actionable message."""
    target = ERROR_LOG if error_log is None else error_log
    logger.exception("[server] %s failed", context)
    try:
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        entry = f"\n=== {stamp} [{context}] ===\n{traceback.format_exc()}"
        with _ERROR_LOG_LOCK:
            if target.exists() and target.stat().st_size > 2 * 1024 * 1024:
                target.write_text(entry, encoding="utf-8")
            else:
                with target.open("a", encoding="utf-8") as fh:
                    fh.write(entry)
    except OSError:
        pass
    if isinstance(exc, MemoryError):
        return (
            "Not enough free memory to build the 3MF right now. Close unused apps/tabs and click "
            "Download Paid 3MF Again (your payment is saved for 24 hours — no second charge)."
        )
    detail = str(exc).strip().replace("\r", " ").replace("\n", " ")
    detail = re.sub(r"[A-Za-z]:\\[^\s'\"]+", "<path>", detail)[:140] or "unexpected failure"
    return (
        f"Internal error ({type(exc).__name__}: {detail}). Logged to server_error.log "
        "(if you already paid, your receipt is saved for 24 hours — no second charge)."
    )


def _current_license_mgr() -> licensing.LicenseManager:
    _current_engraver()
    return _license_mgr


def _format_download_filename(
    eng: types.ModuleType,
    model: str,
    export_mode: str,
    clean_name: str,
    sizing: dict[str, Any],
    export_format: str = "stl",
) -> str:
    """Build a sanitized ASCII-safe STL or 3MF filename matching the requested export mode."""
    ext = "3mf" if export_format == "3mf" else "stl"
    base = eng._base
    spec = (base.get_spec(model) if base is not None and hasattr(base, "get_spec") else None) or eng.MODEL_SPECS[model]
    prefix = spec["file_prefix"]
    w_tag = f"{sizing['weightKg']:g}kg"
    if export_mode == "lid_only":
        if not clean_name.strip():
            return f"{prefix}_Lid_{w_tag}.{ext}"
        safe_name = eng.safe_filename_part(clean_name, "Lid")
        return f"{prefix}_Lid_{safe_name}_{w_tag}.{ext}"
    if not clean_name.strip():
        if export_mode == "model_and_lid":
            return f"{prefix}_With_Lid_{w_tag}.{ext}"
        return f"{prefix}_{w_tag}.{ext}"
    safe_name = eng.safe_filename_part(clean_name, "engraved")
    if export_mode == "model_and_lid":
        return f"{prefix}_With_Lid_{safe_name}_{w_tag}.{ext}"
    return f"{prefix}_{safe_name}_{w_tag}.{ext}"


def _is_valid_local_host(headers: Any, expected_port: int) -> bool:
    """Reject DNS-rebinding or non-local Host headers."""
    raw_host = str(headers.get("Host") or "").strip()
    if not raw_host:
        return True
    parsed = urllib.parse.urlsplit(f"http://{raw_host}")
    if parsed.username is not None or parsed.password is not None:
        return False
    if (parsed.hostname or "").lower() not in ("127.0.0.1", "localhost"):
        return False
    try:
        port = parsed.port
    except ValueError:
        return False
    return port in (None, expected_port)


def _is_trusted_local_origin(headers: Any, expected_port: int) -> bool:
    """Reject cross-origin / cross-port browser POSTs (localhost CSRF protection)."""
    for h_name in ("Origin", "Referer"):
        raw = headers.get(h_name)
        if not raw:
            continue
        parsed = urllib.parse.urlsplit(raw)
        try:
            port = parsed.port
        except ValueError:
            return False
        if (
            parsed.scheme != "http"
            or (parsed.hostname or "").lower() not in ("127.0.0.1", "localhost")
            or port != expected_port
        ):
            return False
    return True


def _resolve_local_origin_url(headers: Any, expected_port: int) -> str:
    """Derive a strictly validated `http://127.0.0.1:<port>` or `http://localhost:<port>` return URL."""
    raw_host = str(headers.get("Host") or "").strip()
    parsed = urllib.parse.urlsplit(f"http://{raw_host}")
    host_name = (parsed.hostname or "").lower()
    if host_name in ("127.0.0.1", "localhost") and parsed.username is None and parsed.password is None:
        return f"http://{host_name}:{parsed.port or expected_port}"
    return f"http://{HOST}:{expected_port}"


def _read_json_object(headers: Any, rfile: Any) -> dict[str, Any]:
    """Read and strictly validate an `application/json` object body without non-standard constants."""
    ctype = str(headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
    if ctype != "application/json":
        raise engraver.EngraveError("Content-Type must be application/json.")
    try:
        length = int(headers.get("Content-Length", 0))
    except ValueError as exc:
        raise engraver.EngraveError("Invalid Content-Length header.") from exc
    if length < 0 or length > MAX_BODY_BYTES:
        raise engraver.EngraveError("Invalid request body size.")
    raw = rfile.read(length) if length > 0 else b"{}"
    try:
        text_body = (raw or b"{}").decode("utf-8")
        payload = json.loads(text_body, parse_constant=_reject_json_constant)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise engraver.EngraveError("Request body must be valid JSON.") from exc
    if not isinstance(payload, dict):
        raise engraver.EngraveError("JSON request body must be an object.")
    return payload


def _reject_json_constant(token: str) -> Any:
    """Disallow non-standard JSON tokens such as `NaN` or `Infinity`."""
    raise ValueError(f"Invalid JSON numeric constant: {token}")


def _parse_engrave_request(
    headers: Any,
    rfile: Any,
    eng: types.ModuleType,
) -> tuple[str, str, str, Any, str, str, str, bool]:
    """Read and strictly validate `/api/preview`, `/api/checkout/create`, and `/api/engrave` payloads."""
    payload = _read_json_object(headers, rfile)

    def _str_field(key: str, default: str) -> str:
        val = payload.get(key, default)
        if val is None:
            return default
        if not isinstance(val, str):
            raise engraver.EngraveError(f"Field '{key}' must be a string.")
        return val

    text = _str_field("text", "")
    model = _str_field("model", "cat")
    export_mode = _str_field("exportMode", "model_and_lid")
    export_format = _str_field("exportFormat", "stl").lower()
    if export_format not in ("stl", "3mf"):
        raise eng.EngraveError("Unsupported exportFormat.")
    checkout_session_id = _str_field("checkoutSessionId", "")
    weight_kg = payload.get("weightKg", eng.DEFAULT_WEIGHT_KG)
    font = _str_field("font", "Arial")
    if font not in eng.FONTS:
        raise eng.EngraveError("Unknown font.")
    return text, model, export_mode, weight_kg, export_format, checkout_session_id, font, payload.get("includeBody") is not False


class Handler(BaseHTTPRequestHandler):
    _supports_model_delete_native = True
    protocol_version = "HTTP/1.1"
    timeout = 90

    def handle(self) -> None:
        try:
            super().handle()
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
            # Closing the preview window also closes idle HTTP/1.1 connections.
            self.close_connection = True

    def _send(self, code: int, body: bytes, ctype: str, extra: dict[str, str] | None = None) -> None:
        self.send_response(code)
        if code >= 400:
            self.send_header("Connection", "close")
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        view = memoryview(body)
        for start in range(0, len(view), 65536):
            self.wfile.write(view[start:start + 65536])

    def _error(self, code: int, msg: str) -> None:
        self._send(code, json.dumps({"error": msg}).encode("utf-8"), "application/json")

    def do_GET(self) -> None:
        if not _is_valid_local_host(self.headers, self.server.server_address[1]):
            return self._error(403, "Invalid Host header.")
        parsed_url = urllib.parse.urlsplit(self.path)
        path = parsed_url.path
        if path in ("/", "/index.html"):
            try:
                return self._send(200, INDEX.read_bytes(), "text/html; charset=utf-8", {"Cache-Control": "no-store"})
            except OSError:
                logger.exception("[server] failed to read index.html")
                return self._error(500, "Failed to load UI asset.")
        assets = {
            "/studio.css": "text/css", "/studio.js": "text/javascript",
            "/viewer.js": "text/javascript", "/three.module.min.js": "text/javascript",
            "/OrbitControls.js": "text/javascript",
        }
        if path in assets:
            return self._send(200, (INDEX.parent / "assets" / path[1:]).read_bytes(),
                              assets[path], {"Cache-Control": "no-cache"})
        if path == "/api/thumbnail":
            model = urllib.parse.parse_qs(parsed_url.query).get("model", [""])[0]
            base = engraver._base
            spec = base.get_spec(model) if base else None
            if spec:
                try:
                    file = spec["stl_path"]
                    png = studio.thumbnail(file, file.stat().st_mtime_ns, model == "base")
                    return self._send(200, png, "image/png", {"Cache-Control": "private, max-age=60"})
                except (OSError, RuntimeError, ValueError):
                    logger.exception("Thumbnail generation failed")
            return self._error(404, "Model unavailable")
        if path == "/api/checkout/session":
            qs = urllib.parse.parse_qs(parsed_url.query)
            sid = (qs.get("session_id") or [""])[0]
            try:
                info = _current_license_mgr().fetch_checkout_session_status(sid)
            except licensing.LicenseError as exc:
                return self._error(400, str(exc))
            except Exception:
                logger.exception("[server] checkout session lookup failed")
                return self._error(500, "Internal server error while checking payment status.")
            return self._send(200, json.dumps(info).encode("utf-8"), "application/json", {"Cache-Control": "no-store"})
        if path == "/api/models/download/status":
            _current_engraver()
            return self._send(200, json.dumps(_download_mgr.snapshot()).encode("utf-8"), "application/json", {"Cache-Control": "no-store"})
        if path == "/api/status":
            eng = _current_engraver()
            lic_summary = _license_mgr.status_summary()
            base = eng._base
            ready = base is not None
            snap = (
                base.get_status_snapshot()
                if ready and hasattr(base, "get_status_snapshot")
                else {
                    "models": base.get_model_catalog() if ready else [],
                    "avail_breeds": set(),
                    "cached_breeds": [],
                    "loaded_lids": [],
                    "has_lid": False,
                }
            )
            if ready:
                scan_dir = getattr(base, "_scan_dir", Path(__file__).resolve().parent)
                models, dl_summary = _download_mgr.merge_catalog_items(scan_dir, snap["models"])
            else:
                models = snap["models"]
                dl_summary = {"missingCount": 0, "missingSizeBytes": 0, "updateCount": 0, "catalogCount": 0}
            avail_breeds = snap["avail_breeds"]
            return self._send(
                200,
                json.dumps({
                    "ready": ready,
                    "baseDetail": getattr(base, "detail_state", "idle"),
                    "error": _load_error,
                    "hasCat": "cat" in avail_breeds,
                    "hasScottishFold": "scottish_fold" in avail_breeds,
                    "hasSiberian": "siberian" in avail_breeds,
                    "hasSphynx": "sphynx" in avail_breeds,
                    "hasBengal": "bengal" in avail_breeds,
                    "hasSiamese": "siamese" in avail_breeds,
                    "hasNorwegian": "norwegian" in avail_breeds,
                    "hasMaineCoon": "maine_coon" in avail_breeds,
                    "hasLid": snap["has_lid"],
                    "loadedBreeds": [m["id"] for m in models if m["id"] != "base" and m.get("installed", True)],
                    "cachedBreeds": snap["cached_breeds"],
                    "loadedLids": snap["loaded_lids"],
                    "models": models,
                    "downloadSummary": dl_summary,
                    "downloadState": _download_mgr.snapshot(),
                    "fonts": list(eng.FONTS),
                    "maxChars": eng.MAX_CHARS,
                    "defaultWeightKg": eng.DEFAULT_WEIGHT_KG,
                    "minWeightKg": eng.MIN_WEIGHT_KG,
                    "maxWeightKg": eng.MAX_WEIGHT_KG,
                    "mlPerKg": eng.ML_PER_KG,
                    "origCapacityMl": eng.ORIG_CAPACITY_ML,
                    **lic_summary,
                }).encode("utf-8"),
                "application/json",
                {"Cache-Control": "no-store"},
            )
        self._error(404, "Not found")

    def _drain_rejected_body(self) -> None:
        # Windows can reset the socket before a 403 arrives if POST data remains unread.
        length = self.headers.get("Content-Length", "")
        if length.isascii() and length.isdecimal() and len(length) <= 7 and int(length) <= MAX_BODY_BYTES:
            self.rfile.read(int(length))

    def do_POST(self) -> None:
        srv_port = self.server.server_address[1]
        if not _is_valid_local_host(self.headers, srv_port) or not _is_trusted_local_origin(self.headers, srv_port):
            self._drain_rejected_body()
            return self._error(403, "Forbidden cross-origin request.")
        path = urllib.parse.urlsplit(self.path).path
        eng = _current_engraver()
        lic = _license_mgr
        if path == "/api/mode":
            try:
                payload = _read_json_object(self.headers, self.rfile)
                lic.set_mode(payload.get("mode", ""))
                return self._send(200, json.dumps(lic.status_summary()).encode("utf-8"), "application/json", {"Cache-Control": "no-store"})
            except PermissionError as exc:
                return self._error(403, str(exc))
            except (eng.EngraveError, licensing.LicenseError) as exc:
                return self._error(400, str(exc))
            except Exception:
                logger.exception("[server] mode change failed")
                return self._error(500, "Internal server error while switching mode.")

        if path == "/api/models/delete":
            if not (lic.is_master_host and lic.app_mode == "master"):
                self._drain_rejected_body()
            return eng._catalog_mod.handle_delete_model_post(self, sys.modules[__name__], eng, lic)

        if path == "/api/models/download":
            return model_downloads.handle_download_post(self, sys.modules[__name__], eng, _download_mgr)

        if path == "/api/models/download/cancel":
            self._drain_rejected_body()
            return model_downloads.handle_download_cancel_post(self, _download_mgr)

        if path == "/api/checkout/create":
            try:
                text, model, _, weight_kg, _, _, font, _ = _parse_engrave_request(self.headers, self.rfile, eng)
                _, _, sizing = eng._resolve_model_sizing(model, "model_and_lid", weight_kg)
                clean_name = eng.normalise_text(text, font)
                reusable = lic.find_reusable_paid_session(model, sizing["weightKg"], clean_name, font)
                if reusable is not None:
                    return self._send(200, json.dumps(reusable).encode("utf-8"), "application/json", {"Cache-Control": "no-store"})
                eng._bambu_export_mod.preflight_verify_3mf_pipeline(eng, model, clean_name, sizing["weightKg"], font)
                base_obj = eng.get_base()
                spec = base_obj.get_spec(model) or eng.MODEL_SPECS[model]
                session = lic.create_checkout_session(
                    model=model,
                    model_label=spec["label"],
                    weight_kg=sizing["weightKg"],
                    clean_text=clean_name, font=font,
                    origin_url=_resolve_local_origin_url(self.headers, srv_port),
                )
                return self._send(200, json.dumps(session).encode("utf-8"), "application/json", {"Cache-Control": "no-store"})
            except (eng.EngraveError, licensing.LicenseError) as exc:
                return self._error(400, str(exc))
            except Exception as exc:
                return self._error(500, _record_server_error("checkout_create", exc))

        if path not in ("/api/preview", "/api/engrave", "/api/studio"):
            return self._error(404, "Not found")
        try:
            text, model, export_mode, weight_kg, export_format, checkout_sid, font, include_body = _parse_engrave_request(self.headers, self.rfile, eng)
            if path == "/api/studio":
                data, meta = studio.preview(model, weight_kg, text, font, include_body)
                self._send(200, data, "application/octet-stream",
                           {"Content-Encoding": "gzip", "X-Studio": meta, "Cache-Control": "no-store"})
                studio.prepare_detail(eng.get_base())
                return
            if path == "/api/engrave" and lic.app_mode == "licensee":
                if export_mode != "model_and_lid":
                    return self._error(400, "Licensee edition only supports Model and Lid export.")
                _, _, check_sizing = eng._resolve_model_sizing(model, "model_and_lid", weight_kg)
                clean_check = eng.normalise_text(text, font)
                if not checkout_sid.strip():
                    reusable = lic.find_reusable_paid_session(model, check_sizing["weightKg"], clean_check, font)
                    if reusable is not None:
                        checkout_sid = str(reusable["sessionId"])
                lic.verify_paid_session_for_order(checkout_sid, model, check_sizing["weightKg"], clean_check, font)

            if path == "/api/engrave" and export_format == "3mf":
                name, data, sizing = eng.engrave_bambu_3mf(text, model=model, weight_kg=weight_kg, font=font)
                ctype = "application/vnd.ms-package.3dmanufacturing-3dmodel"
            else:
                name, data, sizing = eng.engrave(
                    text, preview=(path == "/api/preview"), model=model, weight_kg=weight_kg, export_mode=export_mode, font=font,
                )
                ctype = "model/stl"
        except licensing.LicenseError as exc:
            return self._error(402, str(exc))
        except eng.EngraveError as exc:
            return self._error(400, str(exc))
        except Exception as exc:
            return self._error(500, _record_server_error("export", exc))

        eff_fmt = "3mf" if (path == "/api/engrave" and export_format == "3mf") else "stl"
        filename = _format_download_filename(eng, model, export_mode, name, sizing, export_format=eff_fmt)
        self._send(
            200,
            data,
            ctype,
            {
                "Content-Disposition": "attachment; filename*=UTF-8''" + urllib.parse.quote(filename),
                "X-Filename": urllib.parse.quote(filename),
                "X-Text": urllib.parse.quote(name),
                "X-Model": model,
                "X-Export-Mode": export_mode,
                "X-Export-Format": eff_fmt,
                "X-Weight-Kg": str(sizing["weightKg"]),
                "X-Capacity-Ml": str(sizing["capacityMl"]),
                "X-Scale": f"{sizing['scale']:.4f}",
                "X-Lid-Diam-Mm": str(sizing["lidDiamMm"]),
                "X-Lid-Height-Mm": str(sizing["lidHeightMm"]),
            },
        )

    def log_message(self, fmt: str, *args: Any) -> None:
        pass


def _load_models_bg() -> None:
    """Load the base model and lightweight catalog in a background thread, recording errors."""
    global _load_error
    try:
        engraver.get_base()
    except Exception as exc:
        _load_error = f"Model loading failed: {exc}"
        logger.exception("[server] background model load failed")
        try:
            ERROR_LOG.write_text(traceback.format_exc(), encoding="utf-8")
        except OSError:
            pass


def _pause_on_fatal_error() -> None:
    """Keep an interactive Windows console open long enough to read a startup crash."""
    if sys.stdin is not None and sys.stdin.isatty():
        try:
            input("\nPress Enter to close...")
        except EOFError:
            pass


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    faulthandler.enable()
    threading.Thread(target=_load_models_bg, daemon=True).start()
    print(f"Pet Urn Customizer running at http://localhost:{PORT}  (Ctrl+C to stop)")
    httpd: ThreadingHTTPServer | None = None
    try:
        httpd = ThreadingHTTPServer((HOST, PORT), Handler)
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[server] shutting down...")
    except Exception as exc:
        logger.exception("[server] fatal server error: %s", exc)
        try:
            ERROR_LOG.write_text(traceback.format_exc(), encoding="utf-8")
        except OSError:
            pass
        _pause_on_fatal_error()
        sys.exit(1)
    finally:
        if httpd is not None:
            httpd.server_close()
