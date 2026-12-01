"""Local HTTP server for Pet Urn Customizer (Python standard library only).

Run:   python server.py      then open http://localhost:8000
"""
from __future__ import annotations

import faulthandler
import importlib
import json
import logging
import sys
import threading
import traceback
import types
import urllib.parse
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import engraver

logger = logging.getLogger(__name__)

HOST, PORT = "127.0.0.1", 8000
MAX_BODY_BYTES = 1024 * 1024
INDEX = Path(__file__).with_name("index.html")
ENGR_FILE = Path(__file__).with_name("engraver.py")
CAT_FILE = Path(__file__).with_name("catalog.py")
STL_FILE = Path(__file__).with_name("stl_io.py")
ERROR_LOG = Path(__file__).with_name("server_error.log")
_engr_mtime = ENGR_FILE.stat().st_mtime
_cat_mtime = CAT_FILE.stat().st_mtime if CAT_FILE.exists() else 0.0
_stl_mtime = STL_FILE.stat().st_mtime if STL_FILE.exists() else 0.0
_RELOAD_LOCK = threading.Lock()
_BASE_LOCK = engraver._LOCK
_load_error: str | None = None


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
    if not hasattr(cached_base, "_breed_lru"):
        cached_base._breed_lru = OrderedDict((k, None) for k in getattr(cached_base, "cat_models", {}))
    if not hasattr(cached_base, "max_cached_breeds"):
        cached_base.max_cached_breeds = 1
    cached_base.preview = cached_base._preview_shape()
    if not hasattr(cached_base, "lids"):
        cached_base._init_lids(eng.LID_STL)
    cached_base.refresh_catalog()
    return cached_base


def _current_engraver() -> types.ModuleType:
    """Reload `engraver.py` / `catalog.py` / `stl_io.py` if modified, preserving `_base` and `_LOCK`."""
    global _engr_mtime, _cat_mtime, _stl_mtime
    with _RELOAD_LOCK:
        mtime = ENGR_FILE.stat().st_mtime
        c_mtime = CAT_FILE.stat().st_mtime if CAT_FILE.exists() else 0.0
        s_mtime = STL_FILE.stat().st_mtime if STL_FILE.exists() else 0.0
        if mtime != _engr_mtime or c_mtime != _cat_mtime or s_mtime != _stl_mtime:
            with _BASE_LOCK:
                cached_base = engraver._base
                importlib.reload(engraver)
                engraver._LOCK = _BASE_LOCK
                if cached_base is not None:
                    cached_base = _backfill_base(cached_base, engraver)
                engraver._base = cached_base
                _engr_mtime = mtime
                _cat_mtime = c_mtime
                _stl_mtime = s_mtime
                logger.info("[server] reloaded engraver.py + catalog.py + stl_io.py")
        return engraver


def _format_download_filename(
    eng: types.ModuleType,
    model: str,
    export_mode: str,
    clean_name: str,
    sizing: dict[str, Any],
) -> str:
    """Build a sanitized ASCII-safe STL filename matching the requested export mode."""
    base = eng._base
    spec = (base.get_spec(model) if base is not None and hasattr(base, "get_spec") else None) or eng.MODEL_SPECS[model]
    prefix = spec["file_prefix"]
    w_tag = f"{sizing['weightKg']:g}kg"
    if export_mode == "lid_only":
        if not clean_name.strip():
            return f"{prefix}_Lid_{w_tag}.stl"
        safe_name = eng.safe_filename_part(clean_name, "Lid")
        return f"{prefix}_Lid_{safe_name}_{w_tag}.stl"
    safe_name = eng.safe_filename_part(clean_name, "engraved")
    if export_mode == "model_and_lid":
        return f"{prefix}_With_Lid_{safe_name}_{w_tag}.stl"
    return f"{prefix}_{safe_name}_{w_tag}.stl"


def _reject_json_constant(token: str) -> Any:
    """Disallow non-standard JSON tokens such as `NaN` or `Infinity`."""
    raise ValueError(f"Invalid JSON numeric constant: {token}")


def _parse_engrave_request(
    headers: Any,
    rfile: Any,
    eng: types.ModuleType,
) -> tuple[str, str, str, Any]:
    """Read and strictly validate `/api/preview` and `/api/engrave` JSON payloads."""
    try:
        length = int(headers.get("Content-Length", 0))
    except ValueError as exc:
        raise eng.EngraveError("Invalid Content-Length header.") from exc
    if length < 0 or length > MAX_BODY_BYTES:
        raise eng.EngraveError("Invalid request body size.")
    raw = rfile.read(length) if length > 0 else b"{}"
    try:
        text_body = (raw or b"{}").decode("utf-8")
        payload = json.loads(text_body, parse_constant=_reject_json_constant)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise eng.EngraveError("Request body must be valid JSON.") from exc
    if not isinstance(payload, dict):
        raise eng.EngraveError("JSON request body must be an object.")

    def _str_field(key: str, default: str) -> str:
        val = payload.get(key, default)
        if val is None:
            return default
        if not isinstance(val, str):
            raise eng.EngraveError(f"Field '{key}' must be a string.")
        return val

    text = _str_field("text", "")
    model = _str_field("model", "cat")
    export_mode = _str_field("exportMode", "model_and_lid")
    weight_kg = payload.get("weightKg", eng.DEFAULT_WEIGHT_KG)
    return text, model, export_mode, weight_kg


class Handler(BaseHTTPRequestHandler):
    def _send(self, code: int, body: bytes, ctype: str, extra: dict[str, str] | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _error(self, code: int, msg: str) -> None:
        self._send(code, json.dumps({"error": msg}).encode("utf-8"), "application/json")

    def do_GET(self) -> None:
        path = urllib.parse.urlsplit(self.path).path
        if path in ("/", "/index.html"):
            try:
                return self._send(200, INDEX.read_bytes(), "text/html; charset=utf-8", {"Cache-Control": "no-store"})
            except OSError:
                logger.exception("[server] failed to read index.html")
                return self._error(500, "Failed to load UI asset.")
        if path == "/api/status":
            eng = _current_engraver()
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
            models = snap["models"]
            avail_breeds = snap["avail_breeds"]
            return self._send(
                200,
                json.dumps({
                    "ready": ready,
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
                    "loadedBreeds": [m["id"] for m in models if m["id"] != "base"],
                    "cachedBreeds": snap["cached_breeds"],
                    "loadedLids": snap["loaded_lids"],
                    "models": models,
                    "maxChars": eng.MAX_CHARS,
                    "defaultWeightKg": eng.DEFAULT_WEIGHT_KG,
                    "minWeightKg": eng.MIN_WEIGHT_KG,
                    "maxWeightKg": eng.MAX_WEIGHT_KG,
                    "mlPerKg": eng.ML_PER_KG,
                    "origCapacityMl": eng.ORIG_CAPACITY_ML,
                }).encode("utf-8"),
                "application/json",
                {"Cache-Control": "no-store"},
            )
        self._error(404, "Not found")

    def do_POST(self) -> None:
        path = urllib.parse.urlsplit(self.path).path
        if path not in ("/api/preview", "/api/engrave"):
            return self._error(404, "Not found")
        eng = _current_engraver()
        try:
            text, model, export_mode, weight_kg = _parse_engrave_request(self.headers, self.rfile, eng)
            name, data, sizing = eng.engrave(
                text,
                preview=(path == "/api/preview"),
                model=model,
                weight_kg=weight_kg,
                export_mode=export_mode,
            )
        except eng.EngraveError as exc:
            return self._error(400, str(exc))
        except Exception:
            logger.exception("[server] engraving failed")
            return self._error(500, "Internal server error while generating STL.")

        filename = _format_download_filename(eng, model, export_mode, name, sizing)
        self._send(
            200,
            data,
            "model/stl",
            {
                "Content-Disposition": "attachment; filename*=UTF-8''" + urllib.parse.quote(filename),
                "X-Filename": urllib.parse.quote(filename),
                "X-Text": urllib.parse.quote(name),
                "X-Model": model,
                "X-Export-Mode": export_mode,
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
