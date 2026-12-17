"""On-demand breed STL catalog loader, status merger, and background download manager."""
from __future__ import annotations

import json
import math
import re
import threading
from pathlib import Path
from typing import Any, Callable

import catalog
import updater

BREED_CATALOG_FILENAME = "breed_catalog.json"
_BREED_ID_RE = re.compile(r"^[a-z0-9_]+$")

_CATALOG_CACHE_LOCK = threading.Lock()
_CATALOG_CACHE: dict[Path, tuple[tuple[int, int] | None, list[dict[str, Any]]]] = {}
_APP_STATE_LOCK = threading.Lock()


def _finite_float(val: Any, default: float) -> float:
    num = float(default if val in (None, "") else val)
    if not math.isfinite(num):
        raise ValueError("Non-finite float value")
    return num


def _load_installed_models_map(scan_dir: Path) -> dict[str, Any]:
    with _APP_STATE_LOCK:
        state = updater._load_app_state(scan_dir / ".app_version.json")
        raw = state.get("installed_models")
        return dict(raw) if isinstance(raw, dict) else {}


def _record_installed_model(scan_dir: Path, breed_id: str, sha256: str) -> None:
    ver_path = scan_dir / ".app_version.json"
    with _APP_STATE_LOCK:
        state = updater._load_app_state(ver_path)
        installed_models = state.setdefault("installed_models", {})
        if not isinstance(installed_models, dict):
            installed_models = {}
            state["installed_models"] = installed_models
        installed_models[breed_id] = sha256
        updater._save_app_state(ver_path, state)


def _is_valid_catalog_entry(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    breed_id = str(raw.get("id") or "").strip()
    if not breed_id or breed_id == "base" or not _BREED_ID_RE.match(breed_id):
        return None
    sha = str(raw.get("sha256") or "").lower().strip()
    if not updater._SHA256_RE.match(sha):
        return None
    asset_url = str(raw.get("asset_url") or "").strip()
    try:
        updater.validate_github_url(asset_url)
    except updater.UpdateError:
        return None
    raw_files = raw.get("files")
    if not isinstance(raw_files, list) or not raw_files:
        return None
    clean_files: list[str] = []
    for item in raw_files:
        if not isinstance(item, str):
            return None
        try:
            clean_files.append(updater.validate_stl_pack_filename(item))
        except updater.UpdateError:
            return None

    try:
        orig_cap = _finite_float(raw.get("origCapacityMl"), 250.0)
        orig_diam = _finite_float(raw.get("origDiamMm"), 100.0)
        orig_height = _finite_float(raw.get("origHeightMm"), 140.0)
        lid_diam = _finite_float(raw.get("lidOrigDiamMm"), 64.61)
        lid_height = _finite_float(raw.get("lidOrigHeightMm"), 8.78)
        typ_weight = _finite_float(raw.get("typicalWeightKg"), catalog.lookup_typical_weight_kg(breed_id))
        size_bytes = max(0, int(raw.get("size_bytes") or 0))
    except (TypeError, ValueError):
        return None

    return {
        "id": breed_id,
        "label": str(raw.get("label") or catalog.format_breed_label(breed_id, breed_id)),
        "category": str(raw.get("category") or catalog.classify_model_category(breed_id)),
        "origCapacityMl": orig_cap,
        "origDiamMm": orig_diam,
        "origHeightMm": orig_height,
        "lidOrigDiamMm": lid_diam,
        "lidOrigHeightMm": lid_height,
        "typicalWeightKg": typ_weight,
        "asset_url": asset_url,
        "sha256": sha,
        "size_bytes": size_bytes,
        "files": clean_files,
    }


def load_breed_catalog(scan_dir: Path) -> list[dict[str, Any]]:
    """Load and validate downloadable breed entries from `<scan_dir>/breed_catalog.json` with stat caching."""
    cat_path = scan_dir / BREED_CATALOG_FILENAME
    try:
        st = cat_path.stat()
        sig: tuple[int, int] | None = (int(st.st_mtime_ns), int(st.st_size)) if cat_path.is_file() else None
    except OSError:
        sig = None

    cache_key = scan_dir.resolve()
    with _CATALOG_CACHE_LOCK:
        cached = _CATALOG_CACHE.get(cache_key)
        if cached is not None and cached[0] == sig:
            return [dict(item) for item in cached[1]]

    entries: list[dict[str, Any]] = []
    if sig is not None:
        try:
            doc = json.loads(cat_path.read_text("utf-8"))
            raw_models = doc.get("models") if isinstance(doc, dict) else []
            if isinstance(raw_models, list):
                seen: set[str] = set()
                for raw in raw_models:
                    parsed = _is_valid_catalog_entry(raw)
                    if parsed is not None and parsed["id"] not in seen:
                        seen.add(parsed["id"])
                        entries.append(parsed)
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            entries = []

    with _CATALOG_CACHE_LOCK:
        _CATALOG_CACHE[cache_key] = (sig, entries)
    return [dict(item) for item in entries]


def inspect_entry_status(scan_dir: Path, entry: dict[str, Any], installed_map: dict[str, Any]) -> dict[str, bool]:
    """Check whether a catalog breed's STL files are present on disk and match the recorded SHA-256."""
    files_present = bool(entry["files"]) and all(
        (scan_dir / fname).is_file() and (scan_dir / fname).stat().st_size > 0 for fname in entry["files"]
    )
    recorded_sha = str(installed_map.get(entry["id"]) or "").lower().strip()
    update_available = bool(files_present and recorded_sha and recorded_sha != entry["sha256"])
    return {
        "installed": files_present,
        "updateAvailable": update_available,
        "needsDownload": (not files_present) or update_available,
    }


def _idle_state() -> dict[str, Any]:
    return {
        "status": "idle",
        "mode": "",
        "currentModel": "",
        "currentLabel": "",
        "bytesDownloaded": 0,
        "bytesTotal": 0,
        "completedCount": 0,
        "totalCount": 0,
        "completedModels": [],
        "errors": [],
        "lastError": "",
    }


class ModelDownloadManager:
    """Thread-safe background downloader for individual or batch breed STL packs."""

    def __init__(
        self,
        get_scan_dir: Callable[[], Path],
        on_model_installed: Callable[[], None] | None = None,
    ) -> None:
        self._get_scan_dir = get_scan_dir
        self._on_model_installed = on_model_installed
        self._lock = threading.Lock()
        self._cancel_event = threading.Event()
        self._worker: threading.Thread | None = None
        self._state: dict[str, Any] = _idle_state()

    def _snapshot_unlocked(self) -> dict[str, Any]:
        snap = dict(self._state)
        snap["completedModels"] = list(self._state["completedModels"])
        snap["errors"] = list(self._state["errors"])
        return snap

    def snapshot(self) -> dict[str, Any]:
        """Return an atomic copy of the current background download state."""
        with self._lock:
            return self._snapshot_unlocked()

    def merge_catalog_items(
        self,
        scan_dir: Path,
        installed_models: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], dict[str, int]]:
        """Combine installed disk models with downloadable catalog entries while keeping `base` last."""
        catalog_entries = load_breed_catalog(scan_dir)
        by_id = {entry["id"]: entry for entry in catalog_entries}
        installed_map = _load_installed_models_map(scan_dir)

        non_base: list[dict[str, Any]] = []
        base_items: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        update_count = 0
        update_size = 0

        for item in installed_models:
            mid = str(item.get("id") or "")
            seen_ids.add(mid)
            cat_entry = by_id.get(mid)
            upd = False
            if cat_entry is not None:
                upd = inspect_entry_status(scan_dir, cat_entry, installed_map)["needsDownload"]
                if upd:
                    update_count += 1
                    update_size += int(cat_entry["size_bytes"])
            enriched = {
                **item,
                "installed": True,
                "downloadable": cat_entry is not None,
                "downloadSizeBytes": int(cat_entry["size_bytes"]) if cat_entry is not None else 0,
                "updateAvailable": upd,
            }
            if mid == "base":
                base_items.append(enriched)
            else:
                non_base.append(enriched)

        missing_count = 0
        missing_size = 0
        for entry in catalog_entries:
            mid = entry["id"]
            if mid in seen_ids:
                continue
            seen_ids.add(mid)
            missing_count += 1
            missing_size += int(entry["size_bytes"])
            non_base.append({
                "id": mid,
                "label": entry["label"],
                "category": entry["category"],
                "available": True,
                "installed": False,
                "downloadable": True,
                "downloadSizeBytes": int(entry["size_bytes"]),
                "updateAvailable": False,
                "origCapacityMl": entry["origCapacityMl"],
                "origDiamMm": entry["origDiamMm"],
                "origHeightMm": entry["origHeightMm"],
                "lidOrigDiamMm": entry["lidOrigDiamMm"],
                "lidOrigHeightMm": entry["lidOrigHeightMm"],
                "typicalWeightKg": entry["typicalWeightKg"],
            })

        return (
            non_base + base_items,
            {
                "missingCount": missing_count,
                "missingSizeBytes": missing_size,
                "updateCount": update_count,
                "updateSizeBytes": update_size,
                "availableSizeBytes": missing_size + update_size,
                "catalogCount": len(catalog_entries),
            },
        )

    def start_download(
        self,
        scan_dir: Path,
        model_id: str | None = None,
        download_all: bool = False,
    ) -> tuple[int, dict[str, Any]]:
        """Queue and begin a background download for one breed or all missing/outdated breeds."""
        entries = load_breed_catalog(scan_dir)
        by_id = {entry["id"]: entry for entry in entries}
        clean_id = str(model_id or "").strip()
        if not download_all and (not clean_id or clean_id not in by_id):
            return 404, {"error": f"Model '{clean_id}' is not available in the downloadable catalog."}

        with self._lock:
            if self._state["status"] == "downloading":
                if not download_all and self._state["mode"] == "single" and self._state["currentModel"] == clean_id:
                    return 200, {"alreadyInProgress": True, "state": self._snapshot_unlocked()}
                return 409, {"error": "A breed download is already in progress."}

            installed_map = _load_installed_models_map(scan_dir)
            if not download_all:
                entry = by_id[clean_id]
                if not inspect_entry_status(scan_dir, entry, installed_map)["needsDownload"]:
                    return 200, {"alreadyInstalled": True, "state": self._snapshot_unlocked()}
                queue = [entry]
                mode = "single"
            else:
                queue = [e for e in entries if inspect_entry_status(scan_dir, e, installed_map)["needsDownload"]]
                if not queue:
                    return 200, {"alreadyInstalled": True, "state": self._snapshot_unlocked()}
                mode = "all"

            total_bytes = sum(int(e.get("size_bytes") or 0) for e in queue)
            self._cancel_event.clear()
            self._state = {
                "status": "downloading",
                "mode": mode,
                "currentModel": queue[0]["id"],
                "currentLabel": queue[0]["label"],
                "bytesDownloaded": 0,
                "bytesTotal": total_bytes,
                "completedCount": 0,
                "totalCount": len(queue),
                "completedModels": [],
                "errors": [],
                "lastError": "",
            }
            snap = self._snapshot_unlocked()
            self._worker = threading.Thread(
                target=self._run_queue,
                args=(scan_dir, queue),
                daemon=True,
            )
            self._worker.start()
        return 200, {"started": True, "state": snap}

    def _run_queue(self, scan_dir: Path, queue: list[dict[str, Any]]) -> None:
        completed_bytes_before = 0
        for entry in queue:
            if self._cancel_event.is_set():
                with self._lock:
                    self._state["status"] = "cancelled"
                return

            bid = entry["id"]
            part_path = scan_dir / f".dl_{bid}.zip.part"
            entry_size = int(entry.get("size_bytes") or 0)
            with self._lock:
                self._state["currentModel"] = bid
                self._state["currentLabel"] = entry["label"]

            def _on_progress(dl: int, tot: int, _base: int = completed_bytes_before, _known: int = entry_size) -> None:
                with self._lock:
                    self._state["bytesDownloaded"] = _base + dl
                    if _known == 0 and tot > 0:
                        self._state["bytesTotal"] = max(self._state["bytesTotal"], _base + tot)

            try:
                actual_sha = updater.download_file_verified(
                    entry["asset_url"],
                    part_path,
                    entry["sha256"],
                    timeout=60,
                    on_progress=_on_progress,
                    cancel_event=self._cancel_event,
                )
                downloaded_size = part_path.stat().st_size if part_path.is_file() else entry_size
                updater.extract_stl_pack_verified(part_path, scan_dir, entry["files"])
                _record_installed_model(scan_dir, bid, actual_sha)

                if self._on_model_installed is not None:
                    self._on_model_installed()

                completed_bytes_before += entry_size or downloaded_size
                with self._lock:
                    self._state["completedCount"] += 1
                    self._state["completedModels"].append(bid)
                    self._state["bytesDownloaded"] = completed_bytes_before
            except updater.DownloadCancelled:
                with self._lock:
                    self._state["status"] = "cancelled"
                return
            except Exception as exc:
                safe_err = re.sub(r"[A-Za-z]:\\[^\s'\"]+", "<path>", str(exc))
                msg = f"{entry['label']}: {safe_err}"
                with self._lock:
                    self._state["errors"].append(msg)
                    self._state["lastError"] = msg
                if len(queue) == 1:
                    with self._lock:
                        self._state["status"] = "error"
                    return
            finally:
                part_path.unlink(missing_ok=True)

        with self._lock:
            self._state["status"] = "error" if self._state["errors"] else "completed"

    def request_cancel(self) -> dict[str, Any]:
        """Signal any active download to stop cleanly after the current chunk."""
        self._cancel_event.set()
        return self.snapshot()


def handle_download_post(handler: Any, server_mod: Any, eng: Any, dl_mgr: ModelDownloadManager) -> None:
    """Handle `POST /api/models/download` JSON request for single breed or `all`."""
    try:
        payload = server_mod._read_json_object(handler.headers, handler.rfile)
        download_all = bool(payload.get("all", False))
        model_id = payload.get("model", "")
        if not download_all and not isinstance(model_id, str):
            raise eng.EngraveError("Field 'model' must be a string.")
        base_obj = eng._base
        if base_obj is None:
            return handler._error(503, "Models are still loading.")
        scan_dir = getattr(base_obj, "_scan_dir", Path(server_mod.__file__).resolve().parent)
        code, body = dl_mgr.start_download(scan_dir, model_id=model_id, download_all=download_all)
        if code >= 400:
            return handler._error(code, str(body.get("error") or "Download request failed."))
        return handler._send(200, json.dumps(body).encode("utf-8"), "application/json", {"Cache-Control": "no-store"})
    except eng.EngraveError as exc:
        return handler._error(400, str(exc))
    except Exception as exc:
        rec_fn = getattr(server_mod, "_record_server_error", None)
        msg = rec_fn("model_download", exc) if callable(rec_fn) else f"Internal error starting download: {exc}"
        return handler._error(500, msg)


def handle_download_cancel_post(handler: Any, dl_mgr: ModelDownloadManager) -> None:
    """Handle `POST /api/models/download/cancel` to abort an active download cleanly."""
    snap = dl_mgr.request_cancel()
    return handler._send(200, json.dumps(snap).encode("utf-8"), "application/json", {"Cache-Control": "no-store"})
