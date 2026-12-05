"""Artifact store for screenshots and downloads (M4).

Files live under ``<root>/<task_id>/`` (``data/artifacts/<task_id>/``). The
Coordinator — never a runner — chooses every path; website-supplied filenames are
sanitized to a safe basename and can never escape the artifact root. Writes are
atomic (temp file + ``os.replace``); a global size cap prunes oldest-first;
startup clears stale temp files. Artifacts are opaque data and are never executed.
"""

from __future__ import annotations

import contextlib
import os
import re
from dataclasses import dataclass
from pathlib import Path

from .logging import log

# One conservative global default; not an operator knob (03/04 do not define a
# numeric cap). Oldest files are pruned first when the total would exceed it.
DEFAULT_ARTIFACTS_MAX_BYTES = 1024 * 1024 * 1024  # 1 GiB

# ULID path segments only (Crockford base32, 26 chars) — never anything from a page.
_SAFE_SEGMENT = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")
_TMP_SUFFIX = ".tmp"


class ArtifactStorageError(Exception):
    """The global artifact cap could not be established for a write (pruning
    failed, or the written artifact itself could not be retained under the cap).
    The write is not reported as retained; the caller degrades artifact health."""


def sanitize_filename(name: str, *, fallback: str = "download") -> str:
    """Reduce a website-supplied filename to a safe basename: strip any path,
    keep ``[A-Za-z0-9._-]``, drop leading dots, cap length."""
    base = os.path.basename(name.replace("\\", "/")).strip()
    base = re.sub(r"[^A-Za-z0-9._-]", "_", base).lstrip(".")
    base = base[:128]
    return base or fallback


@dataclass(frozen=True)
class PruneResult:
    removed: int
    freed_bytes: int
    error: str | None = None


class ArtifactStore:
    def __init__(self, root: str, max_total_bytes: int = DEFAULT_ARTIFACTS_MAX_BYTES) -> None:
        self._root = Path(root).resolve()
        self._max = max_total_bytes

    @property
    def root(self) -> Path:
        return self._root

    def ensure_root(self) -> None:
        self._root.mkdir(parents=True, exist_ok=True)
        os.chmod(self._root, 0o700)

    def _task_dir(self, task_id: str) -> Path:
        if not _SAFE_SEGMENT.match(task_id):
            raise ValueError(f"unsafe task_id for artifact path: {task_id!r}")
        return self._root / task_id

    def _atomic_write(self, path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + _TMP_SUFFIX)
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)

    def _finish_write(self, path: Path, rel: str) -> str:
        """Enforce the hard cap for a just-written artifact. If pruning failed, or
        the cap could only be met by removing the artifact we just wrote, the
        hard-cap invariant cannot be established for this write: remove the file
        (so it is never presented as retained) and raise ``ArtifactStorageError``.
        Never silently returns success when the cap is unmet."""
        result = self.prune()
        if result.error is not None or not path.exists():
            with contextlib.suppress(OSError):
                if path.exists():
                    path.unlink()
            raise ArtifactStorageError(
                f"artifact cap not enforceable for {rel}: "
                f"{result.error or 'written artifact exceeds global cap'}")
        return rel

    def write_screenshot(self, task_id: str, obs_id: str, data: bytes) -> str:
        if not _SAFE_SEGMENT.match(obs_id):
            raise ValueError(f"unsafe obs_id for artifact path: {obs_id!r}")
        rel = f"{task_id}/{obs_id}.png"
        self._atomic_write(self._task_dir(task_id) / f"{obs_id}.png", data)
        return self._finish_write(self._task_dir(task_id) / f"{obs_id}.png", rel)

    def write_download(self, task_id: str, obs_id: str, filename: str, data: bytes) -> str:
        if not _SAFE_SEGMENT.match(obs_id):
            raise ValueError(f"unsafe obs_id for artifact path: {obs_id!r}")
        safe = sanitize_filename(filename)
        name = f"{obs_id}-{safe}"
        rel = f"{task_id}/{name}"
        self._atomic_write(self._task_dir(task_id) / name, data)
        return self._finish_write(self._task_dir(task_id) / name, rel)

    def resolve(self, relpath: str) -> Path | None:
        """Resolve an artifact-root-relative path to an existing regular file,
        rejecting any path (traversal, absolute, or symlink) that escapes the
        root. Returns None if it does not resolve to a contained regular file."""
        if not relpath or relpath.startswith("/") or ".." in relpath.split("/"):
            return None
        candidate = (self._root / relpath).resolve()
        try:
            candidate.relative_to(self._root)
        except ValueError:
            return None
        if not candidate.is_file():
            return None
        return candidate

    def _all_files(self) -> list[Path]:
        if not self._root.exists():
            return []
        return [p for p in self._root.rglob("*") if p.is_file()
                and not p.name.endswith(_TMP_SUFFIX)]

    def prune(self) -> PruneResult:
        """Enforce the global size cap, removing oldest files first. Order is
        deterministic even when mtimes tie: the secondary key is the full path, so
        a tie never depends on directory-walk order. A pruning failure is reported
        (logged + returned with ``error``), never silently ignored."""
        try:
            # One stat per file, snapshotted up front, so the sort key and the
            # size accounting cannot disagree with each other mid-prune.
            entries = [(p.stat().st_mtime, str(p), p.stat().st_size, p)
                       for p in self._all_files()]
            total = sum(size for _mtime, _sp, size, _p in entries)
            if total <= self._max:
                return PruneResult(removed=0, freed_bytes=0)
            entries.sort(key=lambda e: (e[0], e[1]))  # (mtime, path) — deterministic ties
            removed = freed = 0
            for _mtime, _sp, size, p in entries:
                if total <= self._max:
                    break
                p.unlink()
                total -= size
                removed += 1
                freed += size
            log("artifacts_pruned", subsystem="runners", level="INFO",
                msg=f"pruned {removed} artifact(s), freed {freed} bytes")
            return PruneResult(removed=removed, freed_bytes=freed)
        except OSError as exc:
            log("artifacts_prune_error", subsystem="runners", level="ERROR",
                msg=f"artifact pruning failed: {exc}", err_type=type(exc).__name__)
            return PruneResult(removed=0, freed_bytes=0, error=str(exc))

    def remove(self, relpath: str) -> None:
        """Best-effort removal of a contained artifact (used to clean up a
        screenshot whose observation row did not commit). Never raises."""
        path = self.resolve(relpath)
        if path is not None:
            with contextlib.suppress(OSError):
                path.unlink()

    def cleanup_temp(self) -> int:
        """Remove stale ``*.tmp`` files left by an interrupted write. Returns the
        count removed. A genuine deletion failure (e.g. a read-only directory,
        EACCES) PROPAGATES as ``OSError``: startup artifact health is not a
        best-effort path, and the caller (``_prepare_artifacts``) must degrade on
        it rather than report healthy. A temp file that has already vanished is the
        desired end state, not a failure, so a bare ``FileNotFoundError`` is
        ignored."""
        if not self._root.exists():
            return 0
        n = 0
        for p in self._root.rglob(f"*{_TMP_SUFFIX}"):
            try:
                if p.is_file():
                    p.unlink()
                    n += 1
            except FileNotFoundError:
                continue
        return n

    def total_bytes(self) -> int:
        return sum(p.stat().st_size for p in self._all_files())
