"""Recycle Bin management endpoints."""

from __future__ import annotations

import os
from typing import Any

from fastapi import APIRouter, HTTPException

from app.config import get_settings
from app.engine.recycle_bin import RecycleBinManager

router = APIRouter(prefix="/recycle-bin", tags=["recycle-bin"])


@router.get("")
async def get_recycle_bin() -> dict[str, Any]:
    """Retrieve all files currently held in the soft-deletion recycle bin."""
    settings = get_settings()
    bin_path = settings.RECYCLE_BIN_PATH
    enabled = settings.RECYCLE_BIN_ENABLED
    retention_days = settings.RECYCLE_BIN_RETENTION_DAYS

    items = RecycleBinManager.list_recycle_bin(bin_path)
    total_bytes = sum(i.get("file_size_bytes", 0) for i in items if i.get("exists_on_disk"))

    return {
        "enabled": enabled,
        "path": bin_path,
        "retention_days": retention_days,
        "count": len(items),
        "total_bytes": total_bytes,
        "items": items,
    }


@router.post("/{entry_id}/restore")
async def restore_recycle_bin_item(entry_id: str) -> dict[str, Any]:
    """Restore a specific file from the recycle bin back to its original location."""
    settings = get_settings()
    bin_path = settings.RECYCLE_BIN_PATH
    try:
        result = RecycleBinManager.restore_from_recycle_bin(entry_id, bin_path)
        return result
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except FileExistsError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to restore file: {e}")


@router.post("/empty")
async def empty_recycle_bin() -> dict[str, Any]:
    """Permanently delete all files currently residing in the recycle bin."""
    settings = get_settings()
    bin_path = settings.RECYCLE_BIN_PATH
    result = RecycleBinManager.empty_recycle_bin(bin_path)
    return {
        "status": "emptied",
        "deleted_count": result["deleted_count"],
        "reclaimed_bytes": result["reclaimed_bytes"],
    }


@router.post("/prune")
async def prune_recycle_bin() -> dict[str, Any]:
    """Manually trigger pruning of expired items based on retention policy."""
    settings = get_settings()
    bin_path = settings.RECYCLE_BIN_PATH
    retention_days = settings.RECYCLE_BIN_RETENTION_DAYS
    result = RecycleBinManager.prune_recycle_bin(bin_path, retention_days)
    return {
        "status": "pruned",
        "pruned_count": result["pruned_count"],
        "reclaimed_bytes": result["reclaimed_bytes"],
    }
