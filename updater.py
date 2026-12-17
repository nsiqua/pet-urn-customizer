"""Zero-cost GitHub auto-updater for code (pinned commit zip) and breed packs (GitHub Releases)."""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import threading
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Callable

REPO_OWNER = "nsiqua"
REPO_NAME = "pet-urn-customizer"
COMMIT_API_URL = f"https://api.github.com/repos/{REPO_OWNER}/{REPO_NAME}/commits/main"

ALLOWED_GITHUB_HOSTS = frozenset({
    "github.com",
    "api.github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "codeload.github.com",
})
PROTECTED_LOCAL_FILES_LOWER = frozenset({
    "stripe_config.json",
    "master.key",
    ".paid_sessions.json",
    ".app_version.json",
    "server_error.log",
    "server_startup.log",
})
_WIN_RESERVED_NAMES = frozenset({
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
})
_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
MAX_CODE_ZIP_BYTES = 50 * 1024 * 1024
MAX_MODEL_PACK_BYTES = 500 * 1024 * 1024
MAX_UNCOMPRESSED_PACK_BYTES = 1024 * 1024 * 1024
DOWNLOAD_CHUNK_BYTES = 256 * 1024


class UpdateError(ValueError):
    """Raised on unsafe update URLs, zip-slip attempts, or corrupted archives."""


class DownloadCancelled(UpdateError):
    """Raised when an active download is cancelled by the user."""


def validate_github_url(url: str) -> str:
    """Restrict update URLs & redirects strictly to HTTPS on our GitHub repository or GitHub release storage."""
    parsed = urllib.parse.urlsplit(str(url or "").strip())
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or parsed.username is not None or parsed.password is not None:
        raise UpdateError(f"Blocked unsafe update URL: {url}")
    try:
        port = parsed.port
    except ValueError as exc:
        raise UpdateError(f"Blocked invalid URL port: {url}") from exc
    if port not in (None, 443) or host not in ALLOWED_GITHUB_HOSTS:
        raise UpdateError(f"Blocked untrusted update URL: {url}")
    path = parsed.path or "/"
    decoded_path = urllib.parse.unquote(path)
    for raw_p in (path, decoded_path):
        if any(seg in (".", "..") for seg in raw_p.split("/")):
            raise UpdateError(f"Blocked dot-segment update URL: {url}")
    if host == "github.com" and not path.startswith(f"/{REPO_OWNER}/{REPO_NAME}/"):
        raise UpdateError(f"Blocked outside GitHub repo URL: {url}")
    if host == "api.github.com" and not path.startswith(f"/repos/{REPO_OWNER}/{REPO_NAME}/"):
        raise UpdateError(f"Blocked outside GitHub API URL: {url}")
    if host == "codeload.github.com" and not path.startswith(f"/{REPO_OWNER}/{REPO_NAME}/"):
        raise UpdateError(f"Blocked outside codeload repo URL: {url}")
    return url


class _SafeGitHubRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        validate_github_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _fetch_bytes(url: str, timeout: int = 8, max_bytes: int = MAX_CODE_ZIP_BYTES) -> bytes:
    validate_github_url(url)
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "PetUrnCustomizerUpdater/1.0", "Accept": "application/vnd.github+json"},
    )
    opener = urllib.request.build_opener(_SafeGitHubRedirectHandler())
    with opener.open(req, timeout=timeout) as resp:
        data = resp.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise UpdateError(f"Update download exceeded {max_bytes // (1024 * 1024)} MB safety limit.")
    return data


def download_file_verified(
    url: str,
    dest_part: Path,
    expected_sha256: str,
    *,
    timeout: int = 30,
    max_bytes: int = MAX_MODEL_PACK_BYTES,
    on_progress: Callable[[int, int], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> str:
    """Stream an HTTPS GitHub URL to `dest_part`, enforce byte/cancel checks, and verify SHA-256."""
    expected = str(expected_sha256 or "").lower().strip()
    if not _SHA256_RE.match(expected):
        raise UpdateError("Missing or invalid expected sha256 checksum.")
    validate_github_url(url)
    dest_part.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "PetUrnCustomizerUpdater/1.0", "Accept": "application/octet-stream"},
    )
    opener = urllib.request.build_opener(_SafeGitHubRedirectHandler())
    hasher = hashlib.sha256()
    total_read = 0
    total_expected = 0
    try:
        with opener.open(req, timeout=timeout) as resp:
            hdrs = getattr(resp, "headers", None)
            if hdrs is not None:
                raw_len = hdrs.get("Content-Length")
                if raw_len is not None:
                    try:
                        total_expected = max(0, int(str(raw_len).strip()))
                    except ValueError:
                        total_expected = 0
            if total_expected > max_bytes:
                raise UpdateError(f"Download exceeded {max_bytes // (1024 * 1024)} MB safety limit.")
            with dest_part.open("wb") as fh:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise DownloadCancelled("Download cancelled by user.")
                    chunk = resp.read(DOWNLOAD_CHUNK_BYTES)
                    if not chunk:
                        break
                    total_read += len(chunk)
                    if total_read > max_bytes:
                        raise UpdateError(f"Download exceeded {max_bytes // (1024 * 1024)} MB safety limit.")
                    fh.write(chunk)
                    hasher.update(chunk)
                    if on_progress is not None:
                        on_progress(total_read, total_expected or total_read)
        if cancel_event is not None and cancel_event.is_set():
            raise DownloadCancelled("Download cancelled by user.")
        actual = hasher.hexdigest().lower()
        if actual != expected:
            raise UpdateError(f"SHA-256 mismatch: expected {expected[:12]}, got {actual[:12]}")
        return actual
    except BaseException:
        dest_part.unlink(missing_ok=True)
        raise


def validate_stl_pack_filename(raw_name: str) -> str:
    """Validate and return a safe single-segment `.stl` filename for a breed pack."""
    parts = _validate_rel_segments(str(raw_name))
    if len(parts) != 1:
        raise UpdateError(f"Expected single STL filename, got: {raw_name}")
    fname = parts[0]
    low = fname.rstrip(". ").lower()
    if not low.endswith(".stl") or low in PROTECTED_LOCAL_FILES_LOWER or low == "base with screw2.stl":
        raise UpdateError(f"Refusing invalid target STL filename: {fname}")
    return fname


def extract_stl_pack_verified(
    zip_path: Path,
    workspace_dir: Path,
    expected_files: list[str] | tuple[str, ...],
) -> list[str]:
    """Stream-extract strictly allowlisted `.stl` members from `zip_path` into `workspace_dir` atomically."""
    if not expected_files:
        raise UpdateError("Expected STL file list is empty.")
    expected_map: dict[str, str] = {}
    for raw_name in expected_files:
        fname = validate_stl_pack_filename(str(raw_name))
        expected_map[fname.lower()] = fname

    if not zipfile.is_zipfile(zip_path):
        raise UpdateError("Downloaded breed pack is not a valid ZIP archive.")

    root_res = workspace_dir.resolve()
    staged: list[tuple[Path, Path, str]] = []
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            members: dict[str, tuple[zipfile.ZipInfo, str]] = {}
            declared_total = 0
            for info in zf.infolist():
                if info.is_dir():
                    continue
                parts = _validate_rel_segments(info.filename)
                if len(parts) != 1:
                    raise UpdateError(f"Blocked unexpected nested zip member: {info.filename}")
                low = parts[0].lower()
                if low not in expected_map:
                    raise UpdateError(f"Blocked unexpected file in breed pack: {parts[0]}")
                declared_total += max(0, int(info.file_size))
                if declared_total > MAX_UNCOMPRESSED_PACK_BYTES:
                    raise UpdateError("Uncompressed breed pack exceeded safety limit.")
                members[low] = (info, expected_map[low])

            if set(members.keys()) != set(expected_map.keys()):
                missing = sorted(set(expected_map.keys()) - set(members.keys()))
                raise UpdateError(f"Breed pack missing expected STL files: {', '.join(missing)}")

            total_written = 0
            for low, (info, target_name) in members.items():
                dest = (workspace_dir / target_name).resolve()
                if root_res not in dest.parents:
                    raise UpdateError(f"Zip entry escapes workspace: {target_name}")
                tmp = dest.with_name(f".{dest.name}.tmp")
                with zf.open(info, "r") as src, tmp.open("wb") as out:
                    while True:
                        buf = src.read(1024 * 1024)
                        if not buf:
                            break
                        total_written += len(buf)
                        if total_written > MAX_UNCOMPRESSED_PACK_BYTES:
                            raise UpdateError("Decompressed breed pack exceeded safety limit.")
                        out.write(buf)
                staged.append((tmp, dest, target_name))

        for tmp, dest, _ in staged:
            os.replace(tmp, dest)
        return [item[2] for item in staged]
    except BaseException:
        for tmp, _, _ in staged:
            tmp.unlink(missing_ok=True)
        # Also sweep any unrecorded temp files matching expected_map in case error occurred mid-open
        for target_name in expected_map.values():
            (workspace_dir / f".{target_name}.tmp").unlink(missing_ok=True)
        raise


def _validate_rel_segments(rel_path: str) -> list[str]:
    rel = rel_path.replace("\\", "/").lstrip("/")
    if not rel or rel.endswith("/"):
        return []
    if ":" in rel or any(ord(ch) < 32 for ch in rel):
        raise UpdateError(f"Blocked invalid Windows path characters: {rel_path}")
    parts = [p for p in rel.split("/") if p]
    for seg in parts:
        cleaned = seg.rstrip(". ")
        stem = cleaned.split(".", 1)[0].lower()
        if seg in (".", "..") or cleaned in (".", "..", "") or stem in _WIN_RESERVED_NAMES:
            raise UpdateError(f"Blocked unsafe zip path: {rel_path}")
    return parts


def _safe_extract_member(dest_root: Path, rel_path: str, data: bytes) -> Path | None:
    parts = _validate_rel_segments(rel_path)
    if not parts:
        return None
    if parts[-1].rstrip(". ").lower() in PROTECTED_LOCAL_FILES_LOWER:
        raise UpdateError(f"Refusing to overwrite protected local file: {parts[-1]}")
    target = (dest_root / Path(*parts)).resolve()
    root_res = dest_root.resolve()
    if root_res != target and root_res not in target.parents:
        raise UpdateError(f"Zip entry escapes target root: {rel_path}")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, target)
    return target


def _should_skip_code_relpath(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/").strip("/")
    if not norm:
        return True
    name_lower = norm.split("/")[-1].rstrip(". ").lower()
    lower = norm.lower()
    if name_lower in PROTECTED_LOCAL_FILES_LOWER or lower.endswith((".stl", ".3mf", ".tmp")):
        return True
    if lower.startswith((".git/", ".venv/", "venv/", "dist/", "__pycache__/")):
        return True
    return False


def _load_app_state(ver_path: Path) -> dict[str, Any]:
    if not ver_path.is_file():
        return {}
    try:
        data = json.loads(ver_path.read_text("utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_app_state(ver_path: Path, state: dict[str, Any]) -> None:
    ver_tmp = ver_path.with_suffix(".json.tmp")
    ver_tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    os.replace(ver_tmp, ver_path)


def update_code_via_git(workspace_dir: Path, timeout: int = 6) -> dict[str, Any] | None:
    """Fast-forward local git checkout if `.git` and `git` are present; return `None` otherwise."""
    if not (workspace_dir / ".git").exists() or shutil.which("git") is None:
        return None
    dirty = subprocess.run(
        ["git", "-C", str(workspace_dir), "status", "--porcelain"],
        capture_output=True, text=True, timeout=timeout, check=False,
    )
    if dirty.returncode != 0 or dirty.stdout.strip():
        return {"updated": False, "method": "git", "reason": "local modifications present"}
    fetch = subprocess.run(
        ["git", "-C", str(workspace_dir), "fetch", "origin", "main"],
        capture_output=True, text=True, timeout=timeout, check=False,
    )
    if fetch.returncode != 0:
        return {"updated": False, "method": "git", "reason": fetch.stderr.strip() or "git fetch failed"}
    before = subprocess.run(
        ["git", "-C", str(workspace_dir), "rev-parse", "HEAD"],
        capture_output=True, text=True, timeout=timeout, check=False,
    ).stdout.strip()
    merge = subprocess.run(
        ["git", "-C", str(workspace_dir), "merge", "--ff-only", "origin/main"],
        capture_output=True, text=True, timeout=timeout, check=False,
    )
    after = subprocess.run(
        ["git", "-C", str(workspace_dir), "rev-parse", "HEAD"],
        capture_output=True, text=True, timeout=timeout, check=False,
    ).stdout.strip()
    return {"updated": (merge.returncode == 0 and before != after), "method": "git", "sha": after}


def update_code_from_github(workspace_dir: Path, timeout: int = 6) -> dict[str, Any]:
    """Check GitHub `main` SHA and atomically update code/UI/assets without touching local keys or STLs."""
    ver_path = workspace_dir / ".app_version.json"
    state = _load_app_state(ver_path)
    local_sha = str(state.get("sha") or "")

    commit_info = json.loads(
        _fetch_bytes(COMMIT_API_URL, timeout=timeout, max_bytes=1024 * 1024).decode("utf-8")
    )
    remote_sha = str(commit_info.get("sha") or "").lower().strip()
    if not _COMMIT_SHA_RE.match(remote_sha):
        return {"updated": False, "method": "zip", "reason": "invalid or missing commit sha"}
    if local_sha and remote_sha == local_sha:
        return {"updated": False, "method": "zip", "sha": remote_sha}

    pinned_zip_url = f"https://github.com/{REPO_OWNER}/{REPO_NAME}/archive/{remote_sha}.zip"
    zip_raw = _fetch_bytes(pinned_zip_url, timeout=max(timeout, 15), max_bytes=MAX_CODE_ZIP_BYTES)
    staged_entries: list[tuple[str, bytes]] = []
    with zipfile.ZipFile(io.BytesIO(zip_raw), "r") as zf:
        total_uncompressed = 0
        for info in zf.infolist():
            if info.is_dir():
                continue
            parts = info.filename.replace("\\", "/").split("/", 1)
            raw_rel = parts[1] if len(parts) == 2 else parts[0]
            clean_parts = _validate_rel_segments(raw_rel)
            if not clean_parts:
                continue
            rel = "/".join(clean_parts)
            if _should_skip_code_relpath(rel):
                continue
            total_uncompressed += info.file_size
            if total_uncompressed > MAX_CODE_ZIP_BYTES * 2:
                raise UpdateError("Uncompressed update archive exceeded safety limit.")
            staged_entries.append((rel, zf.read(info.filename)))

    backups: list[tuple[Path, bytes | None]] = []
    updated_files: list[str] = []
    try:
        for rel, raw_bytes in staged_entries:
            dest = (workspace_dir / rel).resolve()
            backups.append((dest, dest.read_bytes() if dest.is_file() else None))
            _safe_extract_member(workspace_dir, rel, raw_bytes)
            updated_files.append(rel)
    except Exception:
        for dest, old_bytes in reversed(backups):
            if old_bytes is None:
                dest.unlink(missing_ok=True)
            else:
                dest.write_bytes(old_bytes)
        raise

    state["sha"] = remote_sha
    _save_app_state(ver_path, state)
    return {"updated": True, "method": "zip", "sha": remote_sha, "files": updated_files}


def sync_models_from_manifest(workspace_dir: Path, timeout: int = 30) -> dict[str, Any]:
    """Download any missing/updated breed STL packs in `models_manifest.json` with mandatory SHA-256 verification."""
    manifest_path = workspace_dir / "models_manifest.json"
    downloaded: list[str] = []
    errors: list[str] = []
    if not manifest_path.is_file():
        return {"downloaded": downloaded, "errors": errors}

    manifest = json.loads(manifest_path.read_text("utf-8"))
    entries = manifest.get("models") if isinstance(manifest, dict) else []
    if not isinstance(entries, list):
        return {"downloaded": downloaded, "errors": ["Invalid models_manifest.json format"]}

    ver_path = workspace_dir / ".app_version.json"
    state = _load_app_state(ver_path)
    installed_models = state.setdefault("installed_models", {})
    if not isinstance(installed_models, dict):
        installed_models = {}
        state["installed_models"] = installed_models

    for entry in entries:
        if not isinstance(entry, dict):
            continue
        breed_id = str(entry.get("id") or "unknown")
        files = entry.get("files") or []
        expected_sha = str(entry.get("sha256") or "").lower().strip()
        if not _SHA256_RE.match(expected_sha):
            errors.append(f"{breed_id}: missing or invalid sha256 checksum in models_manifest.json")
            continue
        files_present = bool(files) and all(
            (workspace_dir / str(f)).is_file() and (workspace_dir / str(f)).stat().st_size > 0 for f in files
        )
        if files_present and installed_models.get(breed_id) == expected_sha:
            continue
        asset_url = str(entry.get("asset_url") or "")
        try:
            raw = _fetch_bytes(asset_url, timeout=timeout, max_bytes=MAX_MODEL_PACK_BYTES)
            actual_sha = hashlib.sha256(raw).hexdigest().lower()
            if actual_sha != expected_sha:
                raise UpdateError(f"SHA-256 mismatch for {breed_id}: expected {expected_sha[:12]}, got {actual_sha[:12]}")

            staged_stls: list[tuple[str, bytes]] = []
            buf = io.BytesIO(raw)
            if zipfile.is_zipfile(buf):
                buf.seek(0)
                with zipfile.ZipFile(buf, "r") as zf:
                    for info in zf.infolist():
                        if info.is_dir():
                            continue
                        fname = Path(info.filename).name
                        _validate_rel_segments(fname)
                        if fname.lower().endswith(".stl"):
                            staged_stls.append((fname, zf.read(info.filename)))
            else:
                target_name = Path(str(files[0]) if files else Path(urllib.parse.urlsplit(asset_url).path).name).name
                _validate_rel_segments(target_name)
                if not target_name.lower().endswith(".stl"):
                    raise UpdateError(f"Refusing non-STL model asset '{target_name}' for {breed_id}")
                staged_stls.append((target_name, raw))

            if not staged_stls:
                raise UpdateError(f"No .stl files found in pack for {breed_id}")
            for fname, stl_bytes in staged_stls:
                _safe_extract_member(workspace_dir, fname, stl_bytes)
            installed_models[breed_id] = actual_sha
            _save_app_state(ver_path, state)
            downloaded.append(breed_id)
        except Exception as exc:
            errors.append(f"{breed_id}: {exc}")
    return {"downloaded": downloaded, "errors": errors}


def run_startup_update(workspace_dir: Path | None = None) -> dict[str, Any]:
    """Run non-fatal startup code + model sync (5s metadata timeout, offline-safe)."""
    root = Path(workspace_dir or Path(__file__).resolve().parent)
    summary: dict[str, Any] = {"code_updated": False, "models_downloaded": [], "warnings": []}
    try:
        git_res = update_code_via_git(root, timeout=5)
        if git_res is not None:
            summary["code_updated"] = bool(git_res.get("updated"))
        else:
            zip_res = update_code_from_github(root, timeout=5)
            summary["code_updated"] = bool(zip_res.get("updated"))
    except Exception as exc:
        summary["warnings"].append(f"Code update skipped (offline or unavailable): {exc}")

    try:
        m_res = sync_models_from_manifest(root, timeout=30)
        summary["models_downloaded"] = m_res["downloaded"]
        summary["warnings"].extend(m_res["errors"])
    except Exception as exc:
        summary["warnings"].append(f"Model manifest sync skipped: {exc}")
    return summary


if __name__ == "__main__":
    print(json.dumps(run_startup_update(), indent=2))
