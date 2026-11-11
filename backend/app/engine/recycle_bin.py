"""Recycle Bin / Soft Deletion manager.

Instead of permanently deleting files with os.remove, soft-deletion moves files
to a designated recycle bin folder, tracks their original locations in a
manifest file, and allows safe restoration or auto-pruning after a retention window.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import uuid
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger("arrclean.engine.recycle_bin")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class RecycleBinManager:
    """Manages soft-deleted files with manifest tracking, restoration, and pruning."""

    MANIFEST_FILENAME = "manifest.json"

    @classmethod
    def _manifest_path(cls, bin_root: str) -> str:
        return os.path.join(bin_root, cls.MANIFEST_FILENAME)

    @classmethod
    def _load_manifest(cls, bin_root: str) -> list[dict[str, Any]]:
        manifest_file = cls._manifest_path(bin_root)
        if not os.path.exists(manifest_file):
            return []
        try:
            with open(manifest_file, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, list) else []
        except Exception as e:
            logger.warning("Failed to load recycle bin manifest from %s: %s", manifest_file, e)
            return []

    @classmethod
    def _save_manifest(cls, bin_root: str, entries: list[dict[str, Any]]) -> None:
        manifest_file = cls._manifest_path(bin_root)
        os.makedirs(bin_root, exist_ok=True)
        temp_file = f"{manifest_file}.tmp"
        try:
            with open(temp_file, "w", encoding="utf-8") as f:
                json.dump(entries, f, indent=2)
            os.replace(temp_file, manifest_file)
        except Exception as e:
            logger.error("Failed to save recycle bin manifest: %s", e)
            if os.path.exists(temp_file):
                os.remove(temp_file)

    @classmethod
    def move_to_recycle_bin(cls, file_path: str, bin_root: str) -> dict[str, Any]:
        """Move an active media file to the recycle bin and record its metadata."""
        if not os.path.exists(file_path):
            raise FileNotFoundError(f"Source file does not exist: {file_path}")

        os.makedirs(bin_root, exist_ok=True)
        entry_id = str(uuid.uuid4())[:12]
        base_name = os.path.basename(file_path)
        dest_filename = f"{entry_id}_{base_name}"
        recycled_path = os.path.join(bin_root, dest_filename)

        file_size = os.path.getsize(file_path)
        shutil.move(file_path, recycled_path)

        entry = {
            "id": entry_id,
            "file_name": base_name,
            "original_path": os.path.abspath(file_path),
            "recycled_path": os.path.abspath(recycled_path),
            "file_size_bytes": file_size,
            "recycled_at": _utcnow().isoformat(),
        }

        entries = cls._load_manifest(bin_root)
        entries.append(entry)
        cls._save_manifest(bin_root, entries)

        logger.info("Moved file to recycle bin: %s -> %s (ID: %s)", file_path, recycled_path, entry_id)
        return entry

    @classmethod
    def list_recycle_bin(cls, bin_root: str) -> list[dict[str, Any]]:
        """List all entries currently held in the recycle bin."""
        if not os.path.exists(bin_root):
            return []

        entries = cls._load_manifest(bin_root)
        valid_entries: list[dict[str, Any]] = []

        for entry in entries:
            r_path = entry.get("recycled_path", "")
            if os.path.exists(r_path):
                # Calculate days remaining before retention expiry if applicable
                entry["exists_on_disk"] = True
                valid_entries.append(entry)
            else:
                entry["exists_on_disk"] = False

        return valid_entries

    @classmethod
    def restore_from_recycle_bin(cls, entry_id: str, bin_root: str) -> dict[str, Any]:
        """Restore a recycled file back to its original path."""
        entries = cls._load_manifest(bin_root)
        target_entry = next((e for e in entries if e.get("id") == entry_id), None)

        if not target_entry:
            raise ValueError(f"Recycle bin entry '{entry_id}' not found.")

        recycled_path = target_entry["recycled_path"]
        original_path = target_entry["original_path"]

        if not os.path.exists(recycled_path):
            raise FileNotFoundError(f"Recycled file is missing on disk: {recycled_path}")

        if os.path.exists(original_path):
            raise FileExistsError(
                f"Cannot restore: target destination already exists at {original_path}"
            )

        os.makedirs(os.path.dirname(original_path), exist_ok=True)
        shutil.move(recycled_path, original_path)

        # Remove from manifest
        updated = [e for e in entries if e.get("id") != entry_id]
        cls._save_manifest(bin_root, updated)

        logger.info("Restored file from recycle bin: %s -> %s", recycled_path, original_path)
        return {
            "success": True,
            "id": entry_id,
            "restored_path": original_path,
            "file_size_bytes": target_entry.get("file_size_bytes", 0),
        }

    @classmethod
    def empty_recycle_bin(cls, bin_root: str) -> dict[str, Any]:
        """Purge all files currently stored in the recycle bin."""
        if not os.path.exists(bin_root):
            return {"deleted_count": 0, "reclaimed_bytes": 0}

        entries = cls._load_manifest(bin_root)
        deleted = 0
        reclaimed = 0

        for entry in entries:
            r_path = entry.get("recycled_path", "")
            if os.path.exists(r_path):
                try:
                    reclaimed += os.path.getsize(r_path)
                    os.remove(r_path)
                    deleted += 1
                except Exception as e:
                    logger.warning("Failed to delete recycled file %s: %s", r_path, e)

        cls._save_manifest(bin_root, [])
        logger.info("Emptied recycle bin: purged %d files (%d bytes)", deleted, reclaimed)
        return {"deleted_count": deleted, "reclaimed_bytes": reclaimed}

    @classmethod
    def prune_recycle_bin(cls, bin_root: str, retention_days: int) -> dict[str, Any]:
        """Prune items older than retention_days from the recycle bin."""
        if not os.path.exists(bin_root) or retention_days <= 0:
            return {"pruned_count": 0, "reclaimed_bytes": 0}

        entries = cls._load_manifest(bin_root)
        now = _utcnow()
        remaining: list[dict[str, Any]] = []
        pruned_count = 0
        reclaimed_bytes = 0

        for entry in entries:
            recycled_at_str = entry.get("recycled_at")
            should_prune = False
            if recycled_at_str:
                try:
                    recycled_at = datetime.fromisoformat(recycled_at_str)
                    age_days = (now - recycled_at).total_seconds() / 86400.0
                    if age_days >= retention_days:
                        should_prune = True
                except Exception:
                    pass

            r_path = entry.get("recycled_path", "")
            if should_prune:
                if os.path.exists(r_path):
                    try:
                        reclaimed_bytes += os.path.getsize(r_path)
                        os.remove(r_path)
                        pruned_count += 1
                    except Exception as e:
                        logger.warning("Error pruning recycled file %s: %s", r_path, e)
                else:
                    pruned_count += 1
            else:
                remaining.append(entry)

        if pruned_count > 0:
            cls._save_manifest(bin_root, remaining)
            logger.info(
                "Pruned %d expired items from recycle bin (retention: %d days, reclaimed %d bytes)",
                pruned_count,
                retention_days,
                reclaimed_bytes,
            )

        return {"pruned_count": pruned_count, "reclaimed_bytes": reclaimed_bytes}
