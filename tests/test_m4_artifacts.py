"""M4 artifact store: path safety, atomic write, size-cap retention, temp cleanup."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from app.artifacts import ArtifactStorageError, ArtifactStore, PruneResult, sanitize_filename
from app.ulid import new_ulid


def _store(tmp_path: Path, max_bytes: int = 1_000_000) -> ArtifactStore:
    s = ArtifactStore(str(tmp_path / "artifacts"), max_total_bytes=max_bytes)
    s.ensure_root()
    return s


def test_write_screenshot_and_resolve(tmp_path: Path) -> None:
    s = _store(tmp_path)
    task_id, obs_id = new_ulid(), new_ulid()
    rel = s.write_screenshot(task_id, obs_id, b"\x89PNG\r\n\x1a\n" + b"x" * 100)
    assert rel == f"{task_id}/{obs_id}.png"
    resolved = s.resolve(rel)
    assert resolved is not None and resolved.is_file()
    assert resolved.read_bytes().startswith(b"\x89PNG")


def test_write_download_sanitizes_name(tmp_path: Path) -> None:
    s = _store(tmp_path)
    task_id, obs_id = new_ulid(), new_ulid()
    rel = s.write_download(task_id, obs_id, "../../etc/passwd", b"data")
    # the path component of a hostile filename is stripped to a safe basename
    assert rel == f"{task_id}/{obs_id}-passwd"
    assert s.resolve(rel) is not None


@pytest.mark.parametrize("name,expected", [
    ("report.pdf", "report.pdf"),
    ("../../etc/shadow", "shadow"),
    ("a/b\\c.txt", "c.txt"),
    ("...hidden", "hidden"),
    ("we!rd@na#me$.bin", "we_rd_na_me_.bin"),
    ("", "download"),
])
def test_sanitize_filename(name: str, expected: str) -> None:
    assert sanitize_filename(name) == expected


@pytest.mark.parametrize("bad", [
    "../secret", "/etc/passwd", "a/../../b", "", "/absolute",
])
def test_resolve_rejects_escape(tmp_path: Path, bad: str) -> None:
    s = _store(tmp_path)
    assert s.resolve(bad) is None


def test_resolve_symlink_escape_blocked(tmp_path: Path) -> None:
    s = _store(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("secret")
    link_dir = s.root / "task"
    link_dir.mkdir(parents=True)
    link = link_dir / "evil"
    link.symlink_to(outside)
    # resolve() follows symlinks and re-checks containment: a symlink escaping the
    # root does not resolve.
    assert s.resolve("task/evil") is None


def test_resolve_missing_file(tmp_path: Path) -> None:
    s = _store(tmp_path)
    assert s.resolve(f"{new_ulid()}/{new_ulid()}.png") is None


def test_unsafe_segment_rejected(tmp_path: Path) -> None:
    s = _store(tmp_path)
    with pytest.raises(ValueError):
        s.write_screenshot("../task", new_ulid(), b"x")
    with pytest.raises(ValueError):
        s.write_screenshot(new_ulid(), "notaulid", b"x")


def test_prune_enforces_cap_oldest_first(tmp_path: Path) -> None:
    # Explicit increasing mtimes so "oldest-first" is deterministic regardless of
    # the filesystem's mtime granularity. (new_ulid() is not monotonic within a
    # millisecond and some filesystems report a coarse mtime, so pruning by path
    # on a tie must not be conflated with insertion order here.)
    s = _store(tmp_path, max_bytes=300)
    d = s.root / new_ulid()
    d.mkdir(parents=True)
    paths = []
    for i in range(5):
        p = d / f"{new_ulid()}.png"
        p.write_bytes(b"x" * 100)  # 5 * 100 = 500 > 300 cap
        os.utime(p, (1_000_000 + i * 10, 1_000_000 + i * 10))
        paths.append(p)
    s.prune()
    assert s.total_bytes() <= 300
    # the two oldest are removed first; the newest is kept
    assert not paths[0].exists() and not paths[1].exists()
    assert paths[-1].exists()


def test_remove_is_contained_and_safe(tmp_path: Path) -> None:
    s = _store(tmp_path)
    task_id, obs_id = new_ulid(), new_ulid()
    rel = s.write_screenshot(task_id, obs_id, b"x" * 10)
    assert s.resolve(rel) is not None
    s.remove(rel)
    assert s.resolve(rel) is None
    s.remove(rel)            # idempotent / no error on missing
    s.remove("../escape")    # escape attempt is a no-op, never raises


def test_cleanup_temp_removes_stale(tmp_path: Path) -> None:
    s = _store(tmp_path)
    d = s.root / new_ulid()
    d.mkdir(parents=True)
    (d / "x.png.tmp").write_bytes(b"partial")
    (d / "y.png").write_bytes(b"ok")
    assert s.cleanup_temp() == 1
    assert not (d / "x.png.tmp").exists()
    assert (d / "y.png").exists()


def test_prune_error_reported_not_raised(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    s = _store(tmp_path, max_bytes=1_000_000)
    task_id = new_ulid()
    s.write_screenshot(task_id, new_ulid(), b"x" * 50)  # under cap: succeeds

    def boom(self: object) -> list[Path]:
        raise OSError("disk gone")

    monkeypatch.setattr(ArtifactStore, "_all_files", boom)
    result = s.prune()
    assert result.error is not None and result.removed == 0


def test_write_over_cap_raises_and_is_not_retained(tmp_path: Path) -> None:
    """A single artifact larger than the whole global cap cannot be retained under
    the hard-cap invariant: the write surfaces ArtifactStorageError and the file is
    not left presented as retained."""
    s = _store(tmp_path, max_bytes=10)
    task_id, obs_id = new_ulid(), new_ulid()
    with pytest.raises(ArtifactStorageError):
        s.write_screenshot(task_id, obs_id, b"x" * 50)
    assert s.resolve(f"{task_id}/{obs_id}.png") is None
    assert s.total_bytes() == 0


def test_write_raises_when_prune_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """If pruning cannot run (e.g. storage failure), the cap is unestablished; the
    write must not silently succeed and must not leave the artifact behind."""
    s = _store(tmp_path, max_bytes=1_000_000)
    task_id, obs_id = new_ulid(), new_ulid()
    monkeypatch.setattr(
        ArtifactStore, "prune",
        lambda self: PruneResult(removed=0, freed_bytes=0, error="disk gone"))
    with pytest.raises(ArtifactStorageError):
        s.write_screenshot(task_id, obs_id, b"x" * 10)
    assert s.resolve(f"{task_id}/{obs_id}.png") is None


def test_prune_deterministic_on_mtime_tie(tmp_path: Path) -> None:
    """When mtimes tie, prune order is fixed by full path (never walk order), so
    the same file is removed on every run."""
    s = _store(tmp_path, max_bytes=250)
    d = s.root / new_ulid()
    d.mkdir(parents=True)
    names = ["b.png", "a.png", "c.png"]  # 3 * 100 = 300 > 250 cap
    paths = []
    for n in names:
        p = d / n
        p.write_bytes(b"x" * 100)
        os.utime(p, (1_000_000, 1_000_000))  # identical mtime -> tie
        paths.append(p)
    result = s.prune()
    assert result.removed == 1  # 300 - 100 = 200 <= 250
    # the lexicographically-smallest full path is the one removed (deterministic)
    smallest = Path(min(str(p) for p in paths))
    assert not smallest.exists()
    assert sum(p.exists() for p in paths) == 2
