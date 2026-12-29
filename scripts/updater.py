"""Hot-update layer for local-ig-viewer (pure standard library).

The packaged exe loads external files next to it first (``local-ig.html``
and the download/convert scripts), so most updates only need those files
replaced.  This module implements that layer:

    fetch manifest -> check version -> download to a temp dir ->
    verify SHA256 per file -> back up current files -> atomic replace ->
    write ``update-record.json``; any failure rolls back.

Safety rules (see ``剩余清单.md`` 自动更新骨架设计):

* Manifest and file URLs must be HTTPS on a GitHub release host
  (``github.com`` / ``objects.githubusercontent.com`` /
  ``release-assets.githubusercontent.com``).
* Hot files may only be one of :data:`ALLOWED_HOT_FILES`, addressed by
  bare filename -- no directories, no ``..``, no absolute paths.
* Nothing is replaced until every downloaded file passes its SHA256
  (and size, when given) check.

Network access is injectable for tests: ``fetch_manifest(url, opener=...)``
where ``opener(url)`` returns bytes/str or a file-like object, and
``apply_hot_update(..., downloader=...)`` where ``downloader`` is either
``downloader(url, dest_path)`` (writes the file) or ``downloader(url)``
returning bytes.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import re
import shutil
import tempfile
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

__all__ = [
    "ALLOWED_HOSTS",
    "ALLOWED_HOT_FILES",
    "UpdateError",
    "ManifestError",
    "ChecksumError",
    "parse_version",
    "compare_version",
    "is_newer_version",
    "validate_url",
    "validate_hot_path",
    "validate_manifest",
    "fetch_manifest",
    "check_update",
    "apply_hot_update",
    "rollback",
    "read_current_version",
    "sha256_bytes",
    "sha256_file",
]

ALLOWED_HOSTS = frozenset(
    {
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
    }
)

# Bare filenames only: these are the external files the exe prefers over
# its bundled copies.  Anything else (config, cookies, the exe itself)
# must never be hot-replaced.
ALLOWED_HOT_FILES = frozenset(
    {
        "local-ig.html",
        "ig_download.py",
        "xhs_download.py",
        "flat_convert.py",
        "hhcat_convert.py",
        "APP - deep-translator.py",
        "_common.py",
        "VERSION",
        "locations_tw.json",
    }
)

_VERSION_RE = re.compile(r"^v?\d+(?:\.\d+)*$", re.IGNORECASE)
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_BACKUP_META_NAME = ".backup-meta.json"
_RECORD_NAME = "update-record.json"
_USER_AGENT = "local-ig-viewer-updater"


class UpdateError(Exception):
    """Any update failure; the install is left in its previous state."""


class ManifestError(UpdateError):
    """The manifest (or a URL/path inside it) failed validation."""


class ChecksumError(UpdateError):
    """A downloaded file did not match its manifest SHA256/size."""


# --------------------------------------------------------------------------
# Versions
# --------------------------------------------------------------------------

def parse_version(version):
    """Parse ``"v3.1.0"`` / ``"3.1"`` into a tuple of ints.

    Raises :class:`ValueError` for anything that is not dot-separated
    non-negative integers with an optional leading ``v``.
    """
    if not isinstance(version, str):
        raise ValueError(f"version must be a string, got {type(version).__name__}")
    text = version.strip()
    if not _VERSION_RE.match(text):
        raise ValueError(f"invalid version: {version!r}")
    return tuple(int(part) for part in text.lstrip("vV").split("."))


def compare_version(a, b):
    """Return -1/0/1 comparing two version strings (zero-padded)."""
    left, right = parse_version(a), parse_version(b)
    width = max(len(left), len(right))
    left += (0,) * (width - len(left))
    right += (0,) * (width - len(right))
    return (left > right) - (left < right)


def is_newer_version(candidate, current):
    """True when ``candidate`` is strictly newer than ``current``."""
    return compare_version(candidate, current) > 0


def read_current_version(target_dir):
    """Read ``VERSION`` next to the exe; return ``None`` if unreadable."""
    try:
        text = (Path(target_dir) / "VERSION").read_text(encoding="utf-8").strip()
        parse_version(text)
    except (OSError, ValueError):
        return None
    return text.lstrip("vV")


# --------------------------------------------------------------------------
# Validation
# --------------------------------------------------------------------------

def validate_url(url):
    """Require HTTPS on an allowed GitHub release host. Returns ``url``."""
    if not isinstance(url, str) or not url.strip():
        raise ManifestError(f"invalid URL: {url!r}")
    parsed = urlparse(url.strip())
    if parsed.scheme != "https":
        raise ManifestError(f"URL must use https: {url!r}")
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_HOSTS:
        raise ManifestError(f"URL host not allowed: {host!r} in {url!r}")
    if parsed.username or parsed.password:
        raise ManifestError(f"URL must not embed credentials: {url!r}")
    if parsed.port not in (None, 443):
        raise ManifestError(f"URL port not allowed: {url!r}")
    return url.strip()


def validate_hot_path(path):
    """Require a bare whitelisted filename. Returns ``path``."""
    if not isinstance(path, str) or not path:
        raise ManifestError(f"invalid hot file path: {path!r}")
    if (
        path != path.strip()
        or "/" in path
        or "\\" in path
        or path in (".", "..")
        or os.path.isabs(path)
    ):
        raise ManifestError(f"hot file path must be a bare filename: {path!r}")
    if path not in ALLOWED_HOT_FILES:
        raise ManifestError(f"hot file not in whitelist: {path!r}")
    return path


def _validate_sha256(value, where):
    if not isinstance(value, str) or not _SHA256_RE.match(value.strip()):
        raise ManifestError(f"{where}: sha256 must be 64 hex chars, got {value!r}")
    return value.strip().lower()


def _validate_version_field(value, where):
    try:
        parse_version(value)
    except ValueError as exc:
        raise ManifestError(f"{where}: {exc}") from exc
    return value.strip().lstrip("vV")


def validate_manifest(manifest):
    """Validate a manifest dict and return a normalized copy.

    Required: ``version``, ``hot_files`` (list, may be empty only when an
    ``exe`` update is present).  Optional: ``min_exe_version``,
    ``released_at``, ``notes``, ``exe`` (``file``/``sha256``/``url``).
    Each hot file needs ``path``/``sha256``/``url`` and may carry ``size``.
    """
    if not isinstance(manifest, dict):
        raise ManifestError(f"manifest must be an object, got {type(manifest).__name__}")

    normalized = {"version": _validate_version_field(manifest.get("version"), "version")}

    min_exe = manifest.get("min_exe_version")
    normalized["min_exe_version"] = (
        _validate_version_field(min_exe, "min_exe_version") if min_exe is not None else None
    )

    for key in ("released_at", "notes"):
        value = manifest.get(key)
        if value is not None and not isinstance(value, str):
            raise ManifestError(f"{key} must be a string")
        normalized[key] = value

    hot_files = manifest.get("hot_files")
    if not isinstance(hot_files, list):
        raise ManifestError("hot_files must be a list")
    seen = set()
    normalized_files = []
    for index, entry in enumerate(hot_files):
        where = f"hot_files[{index}]"
        if not isinstance(entry, dict):
            raise ManifestError(f"{where} must be an object")
        path = validate_hot_path(entry.get("path"))
        if path in seen:
            raise ManifestError(f"duplicate hot file path: {path!r}")
        seen.add(path)
        size = entry.get("size")
        if size is not None and (
            not isinstance(size, int) or isinstance(size, bool) or size < 0
        ):
            raise ManifestError(f"{where}.size must be a non-negative integer")
        normalized_files.append(
            {
                "path": path,
                "sha256": _validate_sha256(entry.get("sha256"), f"{where}.sha256"),
                "size": size,
                "url": validate_url(entry.get("url")),
            }
        )
    normalized["hot_files"] = normalized_files

    exe = manifest.get("exe")
    if exe is not None:
        if not isinstance(exe, dict):
            raise ManifestError("exe must be an object")
        exe_file = exe.get("file")
        if (
            not isinstance(exe_file, str)
            or not exe_file
            or "/" in exe_file
            or "\\" in exe_file
            or exe_file in (".", "..")
        ):
            raise ManifestError(f"exe.file must be a bare filename: {exe_file!r}")
        normalized["exe"] = {
            "file": exe_file,
            "sha256": _validate_sha256(exe.get("sha256"), "exe.sha256"),
            "url": validate_url(exe.get("url")),
        }
    else:
        normalized["exe"] = None

    if not normalized_files and normalized["exe"] is None:
        raise ManifestError("manifest has neither hot_files nor an exe update")
    return normalized


# --------------------------------------------------------------------------
# Fetch / check
# --------------------------------------------------------------------------

def _read_opener_result(result):
    """Normalize an opener result (bytes/str/file-like/context manager)."""
    if isinstance(result, (bytes, bytearray)):
        return bytes(result)
    if isinstance(result, str):
        return result.encode("utf-8")
    if hasattr(result, "__enter__") and hasattr(result, "__exit__"):
        with result as handle:
            return _read_opener_result(handle)
    # Real HTTP responses: refuse redirects off the whitelist.
    geturl = getattr(result, "geturl", None)
    if callable(geturl):
        final_url = geturl()
        if final_url:
            validate_url(final_url)
    read = getattr(result, "read", None)
    if callable(read):
        data = read()
        return data.encode("utf-8") if isinstance(data, str) else bytes(data)
    raise UpdateError(f"opener returned unsupported object: {type(result).__name__}")


def fetch_manifest(url, opener=None, timeout=15):
    """Download and validate the update manifest at ``url``.

    ``opener`` is injectable for tests: ``opener(url)`` returning
    bytes/str/file-like.  By default ``urllib.request.urlopen`` is used;
    redirects landing off the host whitelist are rejected.
    """
    validate_url(url)
    if opener is None:
        request = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})

        def opener(_url, _request=request):  # noqa: F811 - intentional shadow
            return urllib.request.urlopen(_request, timeout=timeout)

    try:
        raw = _read_opener_result(opener(url))
    except UpdateError:
        raise
    except Exception as exc:
        raise UpdateError(f"failed to fetch manifest from {url}: {exc}") from exc
    try:
        manifest = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ManifestError(f"manifest is not valid JSON: {exc}") from exc
    return validate_manifest(manifest)


def check_update(current_version, manifest):
    """Compare ``current_version`` against a manifest.

    Returns a dict with ``needs_update`` (a newer version exists),
    ``needs_exe_update`` (current exe is below ``min_exe_version``, so the
    hot layer alone is not enough) and ``can_hot_update``.
    """
    normalized = validate_manifest(manifest)
    current = _validate_version_field(current_version, "current_version")
    latest = normalized["version"]
    needs_update = is_newer_version(latest, current)
    min_exe = normalized["min_exe_version"]
    needs_exe_update = bool(min_exe) and compare_version(current, min_exe) < 0
    return {
        "current_version": current,
        "latest_version": latest,
        "needs_update": needs_update,
        "update_available": needs_update,
        "needs_exe_update": needs_exe_update,
        "exe_update_required": needs_exe_update,
        "can_hot_update": bool(needs_update and not needs_exe_update and normalized["hot_files"]),
        "min_exe_version": min_exe,
        "notes": normalized["notes"],
        "released_at": normalized["released_at"],
        "manifest": normalized,
    }


# --------------------------------------------------------------------------
# Apply / rollback
# --------------------------------------------------------------------------

def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 256), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _default_downloader(url, dest_path):
    validate_url(url)
    request = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    with urllib.request.urlopen(request, timeout=60) as response:
        final_url = response.geturl()
        if final_url:
            validate_url(final_url)
        with open(dest_path, "wb") as out:
            shutil.copyfileobj(response, out, length=1024 * 256)


def _run_downloader(downloader, url, dest_path):
    """Support both ``downloader(url, dest)`` and ``downloader(url)->bytes``."""
    try:
        params = [
            p
            for p in inspect.signature(downloader).parameters.values()
            if p.kind
            in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        takes_dest = len(params) >= 2 or any(
            p.kind == inspect.Parameter.VAR_POSITIONAL
            for p in inspect.signature(downloader).parameters.values()
        )
    except (TypeError, ValueError):
        takes_dest = True
    if takes_dest:
        downloader(url, dest_path)
    else:
        data = downloader(url)
        if isinstance(data, str):
            data = data.encode("utf-8")
        Path(dest_path).write_bytes(bytes(data))


def _unique_backup_dir(target_dir, label):
    base = Path(target_dir) / "backup" / label
    candidate, suffix = base, 1
    while candidate.exists():
        suffix += 1
        candidate = base.with_name(f"{label}-{suffix}")
    return candidate


def _restore_from_backup(target_dir, backup_dir, meta):
    """Restore backed-up files and remove files the update had added."""
    target_dir, backup_dir = Path(target_dir), Path(backup_dir)
    backed_up = meta.get("backed_up") if isinstance(meta, dict) else None
    if not isinstance(backed_up, list):
        backed_up = [
            p.name for p in sorted(backup_dir.iterdir()) if p.is_file() and p.name != _BACKUP_META_NAME
        ]
    restored = []
    for name in backed_up:
        validate_hot_path(name)
        source = backup_dir / name
        if not source.is_file():
            continue
        fd, tmp_name = tempfile.mkstemp(dir=str(target_dir), prefix=".rollback-")
        os.close(fd)
        try:
            shutil.copyfile(source, tmp_name)
            os.replace(tmp_name, target_dir / name)
        finally:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
        restored.append(name)
    removed = []
    added = meta.get("added") if isinstance(meta, dict) else None
    if isinstance(added, list):
        for name in added:
            validate_hot_path(name)
            victim = target_dir / name
            if victim.is_file():
                victim.unlink()
                removed.append(name)
    return {"restored": restored, "removed": removed}


def rollback(target_dir, backup_dir):
    """Restore hot files from ``backup_dir`` (inside ``target_dir``).

    Files that the update added (recorded in the backup metadata) are
    removed again.  Returns ``{"restored": [...], "removed": [...]}``.
    """
    target_dir = Path(target_dir).resolve()
    backup_path = Path(backup_dir)
    if not backup_path.is_absolute():
        backup_path = target_dir / backup_path
    backup_path = backup_path.resolve()
    if target_dir not in backup_path.parents:
        raise UpdateError(f"backup dir must be inside target dir: {backup_dir!r}")
    if not backup_path.is_dir():
        raise UpdateError(f"backup dir does not exist: {backup_path}")
    meta = {}
    meta_path = backup_path / _BACKUP_META_NAME
    if meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            meta = {}
    return _restore_from_backup(target_dir, backup_path, meta)


def apply_hot_update(manifest, target_dir, downloader=None, current_version=None, progress_callback=None):
    """Download, verify, back up and atomically replace the hot files.

    All files are downloaded and hash-verified *before* anything in
    ``target_dir`` is touched.  Existing files are copied to
    ``target_dir/backup/<old version or timestamp>/``; on any failure
    during replacement the already-replaced files are rolled back and
    :class:`UpdateError` is raised.  On success ``update-record.json``
    is written and a result dict returned.
    """
    normalized = validate_manifest(manifest)
    if not normalized["hot_files"]:
        raise UpdateError("manifest contains no hot files to apply")
    target_dir = Path(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    downloader = downloader or _default_downloader

    previous_version = current_version or read_current_version(target_dir)
    if previous_version:
        previous_version = _validate_version_field(previous_version, "current_version")
    backup_label = previous_version or datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")

    # Phase 1: download + verify into a temp dir on the same filesystem,
    # so the later os.replace() calls are atomic.  Nothing touched yet.
    tmp_dir = Path(tempfile.mkdtemp(dir=str(target_dir), prefix=".update-tmp-"))
    try:
        for _dl_index, entry in enumerate(normalized["hot_files"], 1):
            dest = tmp_dir / entry["path"]
            try:
                _run_downloader(downloader, entry["url"], dest)
            except UpdateError:
                raise
            except Exception as exc:
                raise UpdateError(f"download failed for {entry['path']}: {exc}") from exc
            if not dest.is_file():
                raise UpdateError(f"download produced no file for {entry['path']}")
            if entry["size"] is not None and dest.stat().st_size != entry["size"]:
                raise ChecksumError(
                    f"size mismatch for {entry['path']}: "
                    f"expected {entry['size']}, got {dest.stat().st_size}"
                )
            actual = sha256_file(dest)
            if actual != entry["sha256"]:
                raise ChecksumError(
                    f"sha256 mismatch for {entry['path']}: "
                    f"expected {entry['sha256']}, got {actual}"
                )
            if progress_callback is not None:
                progress_callback("downloading", _dl_index, len(normalized["hot_files"]), entry["path"])

        # Phase 2: back up the files about to be replaced.
        backup_dir = _unique_backup_dir(target_dir, backup_label)
        backup_dir.mkdir(parents=True)
        backed_up, added = [], []
        for entry in normalized["hot_files"]:
            existing = target_dir / entry["path"]
            if existing.is_file():
                shutil.copy2(existing, backup_dir / entry["path"])
                backed_up.append(entry["path"])
            elif existing.exists():
                raise UpdateError(f"cannot replace non-file path: {existing}")
            else:
                added.append(entry["path"])
        meta = {
            "previous_version": previous_version,
            "new_version": normalized["version"],
            "backed_up": backed_up,
            "added": added,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        (backup_dir / _BACKUP_META_NAME).write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        # Phase 3: atomic replace; roll back on any failure.
        replaced = []
        try:
            for entry in normalized["hot_files"]:
                os.replace(tmp_dir / entry["path"], target_dir / entry["path"])
                replaced.append(entry["path"])
                if progress_callback is not None:
                    progress_callback("applying", len(replaced), len(normalized["hot_files"]), entry["path"])
            record = {
                "version": normalized["version"],
                "previous_version": previous_version,
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "files": replaced,
                "sha256": {e["path"]: e["sha256"] for e in normalized["hot_files"]},
                "backup_dir": str(backup_dir.relative_to(target_dir)),
            }
            fd, record_tmp = tempfile.mkstemp(dir=str(target_dir), prefix=".record-")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(record, handle, ensure_ascii=False, indent=2)
                os.replace(record_tmp, target_dir / _RECORD_NAME)
            finally:
                if os.path.exists(record_tmp):
                    os.unlink(record_tmp)
        except Exception as exc:
            try:
                _restore_from_backup(
                    target_dir,
                    backup_dir,
                    {"backed_up": [n for n in backed_up if n in replaced],
                     "added": [n for n in added if n in replaced]},
                )
            except Exception as rollback_exc:  # pragma: no cover - double failure
                raise UpdateError(
                    f"hot update failed ({exc}) and rollback also failed "
                    f"({rollback_exc}); backup kept at {backup_dir}"
                ) from exc
            if isinstance(exc, UpdateError):
                raise
            raise UpdateError(f"hot update failed, rolled back: {exc}") from exc
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    return {
        "success": True,
        "version": normalized["version"],
        "previous_version": previous_version,
        "updated_files": replaced,
        "backup_dir": str(backup_dir),
        "record_path": str(target_dir / _RECORD_NAME),
    }
