"""Unit tests for the Recycle Bin / Soft Deletion Manager."""

from __future__ import annotations

import os
import shutil
import tempfile
from datetime import datetime, timedelta, timezone

import pytest

from app.engine.recycle_bin import RecycleBinManager


@pytest.fixture
def temp_dirs():
    temp_dir = tempfile.mkdtemp()
    source_dir = os.path.join(temp_dir, "media")
    bin_dir = os.path.join(temp_dir, "recycle_bin")
    os.makedirs(source_dir, exist_ok=True)
    os.makedirs(bin_dir, exist_ok=True)
    yield source_dir, bin_dir
    shutil.rmtree(temp_dir, ignore_errors=True)


def test_move_to_recycle_bin_and_list(temp_dirs):
    source_dir, bin_dir = temp_dirs
    test_file = os.path.join(source_dir, "Movie.1080p.mkv")
    with open(test_file, "w") as f:
        f.write("dummy movie content 12345")

    entry = RecycleBinManager.move_to_recycle_bin(test_file, bin_dir)
    assert entry["file_name"] == "Movie.1080p.mkv"
    assert entry["original_path"] == os.path.abspath(test_file)
    assert not os.path.exists(test_file)
    assert os.path.exists(entry["recycled_path"])

    items = RecycleBinManager.list_recycle_bin(bin_dir)
    assert len(items) == 1
    assert items[0]["id"] == entry["id"]


def test_restore_from_recycle_bin(temp_dirs):
    source_dir, bin_dir = temp_dirs
    test_file = os.path.join(source_dir, "Movie.1080p.mkv")
    with open(test_file, "w") as f:
        f.write("restore content")

    entry = RecycleBinManager.move_to_recycle_bin(test_file, bin_dir)
    assert not os.path.exists(test_file)

    restore_res = RecycleBinManager.restore_from_recycle_bin(entry["id"], bin_dir)
    assert restore_res["success"] is True
    assert os.path.exists(test_file)
    with open(test_file, "r") as f:
        assert f.read() == "restore content"

    # Manifest should be empty after restore
    items = RecycleBinManager.list_recycle_bin(bin_dir)
    assert len(items) == 0


def test_empty_recycle_bin(temp_dirs):
    source_dir, bin_dir = temp_dirs
    for i in range(3):
        fpath = os.path.join(source_dir, f"file_{i}.mkv")
        with open(fpath, "w") as f:
            f.write(f"file content {i}")
        RecycleBinManager.move_to_recycle_bin(fpath, bin_dir)

    assert len(RecycleBinManager.list_recycle_bin(bin_dir)) == 3
    empty_res = RecycleBinManager.empty_recycle_bin(bin_dir)
    assert empty_res["deleted_count"] == 3
    assert len(RecycleBinManager.list_recycle_bin(bin_dir)) == 0


def test_prune_recycle_bin(temp_dirs):
    source_dir, bin_dir = temp_dirs
    fpath = os.path.join(source_dir, "old_file.mkv")
    with open(fpath, "w") as f:
        f.write("old data")

    entry = RecycleBinManager.move_to_recycle_bin(fpath, bin_dir)

    # Artificially set recycled_at to 20 days ago
    manifest = RecycleBinManager._load_manifest(bin_dir)
    manifest[0]["recycled_at"] = (datetime.now(timezone.utc) - timedelta(days=20)).isoformat()
    RecycleBinManager._save_manifest(bin_dir, manifest)

    prune_res = RecycleBinManager.prune_recycle_bin(bin_dir, retention_days=14)
    assert prune_res["pruned_count"] == 1
    assert len(RecycleBinManager.list_recycle_bin(bin_dir)) == 0
