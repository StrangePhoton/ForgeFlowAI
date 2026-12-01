"""Filesystem jail for operator-configured LakeForge snapshot directories."""

from __future__ import annotations

import os
import re
from pathlib import Path

from forgeflow.errors import SnapshotInvalidError

RUN_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")
_UNC_PREFIXES = ("\\\\", "//")


def require_run_id(run_id: str) -> str:
    if RUN_ID_PATTERN.fullmatch(run_id) is None:
        raise SnapshotInvalidError("Snapshot run id is not a valid identifier")
    return run_id


def resolve_trusted_dir(path: Path, *, label: str) -> Path:
    """Resolve an operator-configured directory. Contents remain untrusted."""
    if _escapes_configured_path(path):
        raise SnapshotInvalidError(f"{label} directory is not allowed")
    resolved = path.expanduser().resolve(strict=False)
    if _unc_path(resolved) or _escapes_configured_path(resolved):
        raise SnapshotInvalidError(f"{label} directory is not allowed")
    if not resolved.is_dir():
        raise SnapshotInvalidError(f"{label} directory does not exist")
    return resolved


def snapshot_file(root: Path, run_id: str, product: str) -> Path:
    """Return the snapshot file for an allowlisted product under a pinned run."""
    safe_run = require_run_id(run_id)
    if "/" in product or "\\" in product or ".." in product:
        raise SnapshotInvalidError("Product name is not allowed as a filesystem path")
    run_dir = root / f"run_id={safe_run}"
    candidate = run_dir / f"{product}.json"
    return _contained_file(root, candidate)


def manifest_file(root: Path, run_id: str) -> Path | None:
    safe_run = require_run_id(run_id)
    candidate = root / f"run_id={safe_run}" / "manifest.json"
    try:
        return _contained_file(root, candidate)
    except SnapshotInvalidError:
        return None


def _contained_file(root: Path, candidate: Path) -> Path:
    if _escapes_configured_path(candidate):
        raise SnapshotInvalidError("Snapshot path is outside the configured directory")
    resolved_root = root.resolve(strict=False)
    resolved = candidate.resolve(strict=False)
    if _unc_path(resolved):
        raise SnapshotInvalidError("Snapshot path is outside the configured directory")
    if (
        resolved.drive
        and resolved_root.drive
        and resolved.drive.lower() != resolved_root.drive.lower()
    ):
        raise SnapshotInvalidError("Snapshot path is outside the configured directory")
    try:
        resolved.relative_to(resolved_root)
    except ValueError as exc:
        raise SnapshotInvalidError("Snapshot path is outside the configured directory") from exc
    if resolved.parent.parent != resolved_root:
        raise SnapshotInvalidError("Snapshot path is outside the configured directory")
    if resolved.is_symlink() or resolved.parent.is_symlink():
        # resolve() already followed the link; re-check containment after follow.
        followed = Path(os.path.realpath(resolved))
        try:
            followed.relative_to(Path(os.path.realpath(resolved_root)))
        except ValueError as exc:
            raise SnapshotInvalidError("Snapshot path is outside the configured directory") from exc
    if resolved.exists() and resolved.is_dir():
        raise SnapshotInvalidError("Snapshot path is not a file")
    return resolved


def _escapes_configured_path(path: Path) -> bool:
    parts = path.parts
    if ".." in parts:
        return True
    rendered = str(path)
    if _unc_path(path) or rendered.startswith(_UNC_PREFIXES):
        return True
    return False


def _unc_path(path: Path) -> bool:
    rendered = str(path)
    if rendered.startswith(_UNC_PREFIXES):
        return True
    return bool(getattr(path, "anchor", "").startswith(_UNC_PREFIXES))
