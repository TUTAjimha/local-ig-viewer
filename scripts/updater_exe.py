"""Binary (exe) update skeleton for local-ig-viewer (pure standard library).

The hot layer (``scripts/updater.py``) cannot replace the running exe, so
when ``min_exe_version`` forces a binary update the main program downloads
the release zip, verifies its SHA256, launches this updater as a separate
small exe and exits.  This updater then:

    verify zip -> extract the new exe to a temp file in the install dir ->
    rename the old exe to ``<name>.old`` -> move the new exe into place ->
    optionally restart it; if the restart/health check fails, swap the
    ``.old`` exe back.

Windows allows renaming a running exe, which is what makes the swap
possible; that path still needs a real-machine test (not done here).
The logic itself is platform-independent and unit-tested with fake exes.

``runner`` is injectable: ``runner(exe_path)`` restarts / health-checks
the new exe and either returns truthy/None on success or raises /
returns ``False`` on failure, in which case the old exe is restored.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path, PurePosixPath

__all__ = [
    "ExeUpdateError",
    "plan_exe_update",
    "apply_exe_update",
    "main",
]


class ExeUpdateError(Exception):
    """Exe update failed; the previous exe has been left/restored in place."""


def _sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 256), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _validate_exe_name(exe_name):
    if (
        not isinstance(exe_name, str)
        or not exe_name
        or "/" in exe_name
        or "\\" in exe_name
        or exe_name in (".", "..")
    ):
        raise ExeUpdateError(f"exe_name must be a bare filename: {exe_name!r}")
    return exe_name


def _find_exe_member(zf, exe_name):
    """Locate ``exe_name`` inside the zip (top level preferred).

    Members with absolute or ``..`` paths are never selected, and an
    ambiguous zip (several members with the same basename) is rejected
    unless one of them is at the top level.
    """
    candidates = []
    for info in zf.infolist():
        if info.is_dir():
            continue
        parts = PurePosixPath(info.filename).parts
        if not parts or ".." in parts or PurePosixPath(info.filename).is_absolute():
            continue
        if parts[-1] == exe_name:
            candidates.append(info.filename)
    if not candidates:
        raise ExeUpdateError(f"zip does not contain {exe_name!r}")
    if exe_name in candidates:
        return exe_name
    if len(candidates) > 1:
        raise ExeUpdateError(
            f"zip contains multiple {exe_name!r} members: {candidates}"
        )
    return candidates[0]


def plan_exe_update(zip_path, install_dir, exe_name, expected_sha256=None):
    """Validate the update zip and describe the swap, changing nothing.

    Returns a plan dict with the zip member to extract, the target exe
    path and the ``.old`` backup path.  Raises :class:`ExeUpdateError`
    for a missing/corrupt zip, a SHA256 mismatch, or a zip that does
    not contain exactly the expected exe.
    """
    exe_name = _validate_exe_name(exe_name)
    zip_path = Path(zip_path)
    install_dir = Path(install_dir)
    if not zip_path.is_file():
        raise ExeUpdateError(f"update zip does not exist: {zip_path}")
    if expected_sha256 is not None:
        actual = _sha256_file(zip_path)
        if actual.lower() != str(expected_sha256).strip().lower():
            raise ExeUpdateError(
                f"zip sha256 mismatch: expected {expected_sha256}, got {actual}"
            )
    try:
        with zipfile.ZipFile(zip_path) as zf:
            member = _find_exe_member(zf, exe_name)
            member_size = zf.getinfo(member).file_size
    except zipfile.BadZipFile as exc:
        raise ExeUpdateError(f"not a valid zip file: {zip_path}") from exc
    if member_size <= 0:
        raise ExeUpdateError(f"exe member in zip is empty: {member}")
    exe_path = install_dir / exe_name
    return {
        "zip_path": str(zip_path),
        "install_dir": str(install_dir),
        "exe_name": exe_name,
        "member_name": member,
        "member_size": member_size,
        "exe_path": str(exe_path),
        "old_path": str(install_dir / (exe_name + ".old")),
        "has_existing_exe": exe_path.is_file(),
    }


def apply_exe_update(zip_path, install_dir, exe_name, runner=None,
                     expected_sha256=None):
    """Swap the installed exe for the one in ``zip_path``.

    The new exe is first extracted to a temp file inside ``install_dir``
    (same filesystem, so the final move is a rename).  The old exe is
    renamed to ``<exe_name>.old`` and kept as the rollback copy.  If
    ``runner`` is given it is called with the new exe path to restart /
    health-check it; a ``False`` return or an exception swaps the old
    exe back and raises :class:`ExeUpdateError`.

    Returns a result dict on success.
    """
    plan = plan_exe_update(zip_path, install_dir, exe_name,
                           expected_sha256=expected_sha256)
    install_dir = Path(plan["install_dir"])
    install_dir.mkdir(parents=True, exist_ok=True)
    exe_path = Path(plan["exe_path"])
    old_path = Path(plan["old_path"])

    fd, tmp_name = tempfile.mkstemp(dir=str(install_dir), prefix=".exe-new-")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as out, zipfile.ZipFile(plan["zip_path"]) as zf:
            with zf.open(plan["member_name"]) as source:
                while True:
                    chunk = source.read(1024 * 256)
                    if not chunk:
                        break
                    out.write(chunk)
        if tmp_path.stat().st_size != plan["member_size"]:
            raise ExeUpdateError("extracted exe size does not match zip member")

        had_old = exe_path.is_file()
        if exe_path.exists() and not had_old:
            raise ExeUpdateError(f"cannot replace non-file path: {exe_path}")
        if had_old:
            # A stale .old from a previous update is superseded.
            if old_path.exists():
                old_path.unlink()
            os.replace(exe_path, old_path)
        try:
            os.replace(tmp_path, exe_path)
        except Exception as exc:
            if had_old and old_path.is_file() and not exe_path.exists():
                os.replace(old_path, exe_path)
            raise ExeUpdateError(f"failed to install new exe, old restored: {exc}") from exc

        restarted = False
        if runner is not None:
            try:
                outcome = runner(str(exe_path))
                if outcome is False:
                    raise ExeUpdateError("restart/health check reported failure")
                restarted = True
            except Exception as exc:
                # Swap back: drop the new exe, restore .old.
                try:
                    if exe_path.is_file():
                        exe_path.unlink()
                    if had_old and old_path.is_file():
                        os.replace(old_path, exe_path)
                except Exception as rollback_exc:  # pragma: no cover
                    raise ExeUpdateError(
                        f"new exe failed its check ({exc}) and rollback also "
                        f"failed ({rollback_exc}); old exe kept at {old_path}"
                    ) from exc
                if isinstance(exc, ExeUpdateError):
                    raise
                raise ExeUpdateError(
                    f"new exe failed its restart/health check, old exe restored: {exc}"
                ) from exc
    finally:
        if tmp_path.exists():
            tmp_path.unlink()

    return {
        "success": True,
        "exe_path": str(exe_path),
        "old_path": str(old_path) if had_old else None,
        "member_name": plan["member_name"],
        "restarted": restarted,
    }


def _default_runner(exe_path):
    subprocess.Popen([exe_path], cwd=str(Path(exe_path).parent),
                     close_fds=True)
    return True


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Replace the installed exe with the one in an update zip."
    )
    parser.add_argument("--zip", required=True, help="path to the update zip")
    parser.add_argument("--install-dir", required=True, help="directory holding the exe")
    parser.add_argument("--exe-name", required=True, help="bare exe filename, e.g. LocalAlbum.exe")
    parser.add_argument("--expected-sha256", default=None,
                        help="expected SHA256 of the zip (from the manifest)")
    parser.add_argument("--restart", action="store_true",
                        help="launch the new exe after the swap")
    parser.add_argument("--plan-only", action="store_true",
                        help="validate and print the plan without changing anything")
    args = parser.parse_args(argv)

    try:
        if args.plan_only:
            result = plan_exe_update(args.zip, args.install_dir, args.exe_name,
                                     expected_sha256=args.expected_sha256)
        else:
            result = apply_exe_update(
                args.zip, args.install_dir, args.exe_name,
                runner=_default_runner if args.restart else None,
                expected_sha256=args.expected_sha256,
            )
    except ExeUpdateError as exc:
        print(json.dumps({"success": False, "error": str(exc)}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
