"""Duplicate pairs management and review endpoints."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.engine.cleanup_worker import CleanupWorker
from app.models.duplicate import (
    DuplicatePair,
    DuplicatePairStatus,
    DuplicateRecord,
)

from io import StringIO
import csv
from pydantic import BaseModel
from fastapi.responses import StreamingResponse

logger = logging.getLogger("arrclean.api.duplicates")

router = APIRouter(prefix="/duplicates", tags=["duplicates"])


class BatchActionRequest(BaseModel):
    pair_ids: list[int]


def _serialize_record(rec: DuplicateRecord | None) -> dict[str, Any] | None:
    if not rec:
        return None
    return {
        "id": rec.id,
        "media_type": rec.media_type,
        "tmdb_id": rec.tmdb_id,
        "tvdb_id": rec.tvdb_id,
        "imdb_id": rec.imdb_id,
        "title": rec.title,
        "season": rec.season,
        "episode": rec.episode,
        "edition": rec.edition,
        "file_path": rec.file_path,
        "file_size_bytes": rec.file_size_bytes,
        "resolution": rec.resolution,
        "hdr_format": rec.hdr_format,
        "source_type": rec.source_type,
        "audio_codec": rec.audio_codec,
        "audio_languages": rec.audio_languages,
        "video_codec": rec.video_codec,
        "video_bitrate": rec.video_bitrate,
        "custom_format_score": rec.custom_format_score,
        "quality_profile_rank": rec.quality_profile_rank,
        "composite_quality_score": round(rec.composite_quality_score, 1),
        "is_hardlinked": rec.is_hardlinked,
        "inode_number": rec.inode_number,
        "torrent_hash": rec.torrent_hash,
    }


def _serialize_pair(pair: DuplicatePair) -> dict[str, Any]:
    return {
        "id": pair.id,
        "media_type": pair.media_type,
        "title": pair.title,
        "tmdb_id": pair.tmdb_id,
        "tvdb_id": pair.tvdb_id,
        "status": pair.status.value,
        "action_taken": pair.action_taken.value,
        "space_saved_bytes": pair.space_saved_bytes,
        "auto_approved": getattr(pair, "auto_approved", False),
        "edition_mismatch": getattr(pair, "edition_mismatch", False),
        "winner": _serialize_record(pair.winner),
        "loser": _serialize_record(pair.loser),
        "created_at": pair.created_at.isoformat() if pair.created_at else None,
        "resolved_at": pair.resolved_at.isoformat() if pair.resolved_at else None,
    }


@router.get("")
async def list_duplicates(
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    status: str | None = None,
    media_type: str | None = None,
    search: str | None = None,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """List duplicate pairs with pagination, search, and filtering."""
    stmt = select(DuplicatePair)

    if status:
        try:
            status_enum = DuplicatePairStatus(status.upper())
            stmt = stmt.where(DuplicatePair.status == status_enum)
        except ValueError:
            pass

    if media_type:
        stmt = stmt.where(DuplicatePair.media_type == media_type.lower())

    if search:
        stmt = stmt.where(DuplicatePair.title.ilike(f"%{search}%"))

    # Count total
    count_stmt = select(func.count()).select_from(stmt.subquery())
    total = (await db.execute(count_stmt)).scalar() or 0

    # Paginate
    stmt = stmt.order_by(DuplicatePair.id.desc()).offset((page - 1) * limit).limit(limit)
    pairs = list((await db.execute(stmt)).scalars().all())

    return {
        "items": [_serialize_pair(p) for p in pairs],
        "total": total,
        "page": page,
        "limit": limit,
        "pages": (total + limit - 1) // limit if total > 0 else 1,
    }


@router.get("/export-csv")
async def export_duplicates_csv(db: AsyncSession = Depends(get_db)) -> StreamingResponse:
    """Export complete duplicate pairs history as a downloadable CSV file."""
    stmt = (
        select(DuplicatePair)
        .order_by(DuplicatePair.id.desc())
    )
    pairs = list((await db.execute(stmt)).scalars().all())

    output = StringIO()
    writer = csv.writer(output)

    # Header
    writer.writerow([
        "Pair ID",
        "Title",
        "Media Type",
        "Status",
        "Action Taken",
        "Space Saved (Bytes)",
        "Space Saved (MB)",
        "Winner File",
        "Winner Resolution",
        "Winner Codec",
        "Winner Score",
        "Winner Edition",
        "Loser File",
        "Loser Resolution",
        "Loser Codec",
        "Loser Score",
        "Loser Edition",
        "Auto Approved",
        "Edition Mismatch",
        "Resolved At",
        "Created At",
    ])

    for p in pairs:
        w = p.winner
        l = p.loser
        space_mb = round(p.space_saved_bytes / (1024 * 1024), 2)
        writer.writerow([
            p.id,
            p.title,
            p.media_type,
            p.status.value,
            p.action_taken.value,
            p.space_saved_bytes,
            space_mb,
            w.file_path if w else "",
            w.resolution if w else "",
            w.video_codec if w else "",
            round(w.composite_quality_score, 1) if w else "",
            w.edition if w else "",
            l.file_path if l else "",
            l.resolution if l else "",
            l.video_codec if l else "",
            round(l.composite_quality_score, 1) if l else "",
            l.edition if l else "",
            getattr(p, "auto_approved", False),
            getattr(p, "edition_mismatch", False),
            p.resolved_at.isoformat() if p.resolved_at else "",
            p.created_at.isoformat() if p.created_at else "",
        ])

    csv_content = output.getvalue()
    output.close()

    return StreamingResponse(
        iter([csv_content]),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="arrclean_duplicate_history.csv"'},
    )


@router.post("/batch-approve")
async def batch_approve_duplicates(
    body: BatchActionRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Approve a selected list of duplicate pair IDs and trigger cleanup."""
    if not body.pair_ids:
        return {"status": "ok", "count": 0, "message": "No pair IDs provided."}

    stmt = select(DuplicatePair).where(DuplicatePair.id.in_(body.pair_ids))
    pairs = list((await db.execute(stmt)).scalars().all())

    for p in pairs:
        p.status = DuplicatePairStatus.APPROVED
    await db.commit()

    worker = CleanupWorker()
    background_tasks.add_task(worker.process_all_approved)
    return {
        "status": "batch_approved",
        "count": len(pairs),
        "message": f"Approved {len(pairs)} selected duplicate(s). Processing in background.",
    }


@router.post("/batch-ignore")
async def batch_ignore_duplicates(
    body: BatchActionRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Ignore a selected list of duplicate pair IDs."""
    if not body.pair_ids:
        return {"status": "ok", "count": 0, "message": "No pair IDs provided."}

    stmt = select(DuplicatePair).where(DuplicatePair.id.in_(body.pair_ids))
    pairs = list((await db.execute(stmt)).scalars().all())

    for p in pairs:
        p.status = DuplicatePairStatus.IGNORED
    await db.commit()

    return {
        "status": "batch_ignored",
        "count": len(pairs),
        "message": f"Ignored {len(pairs)} selected duplicate(s).",
    }


@router.post("/approve-all")
async def approve_all_duplicates(
    background_tasks: BackgroundTasks, db: AsyncSession = Depends(get_db)
) -> dict[str, Any]:
    """Bulk approve all pending duplicate pairs and process cleanup in background."""
    stmt = select(DuplicatePair).where(DuplicatePair.status == DuplicatePairStatus.PENDING_REVIEW)
    pending_pairs = list((await db.execute(stmt)).scalars().all())

    for p in pending_pairs:
        p.status = DuplicatePairStatus.APPROVED
    await db.commit()

    worker = CleanupWorker()
    background_tasks.add_task(worker.process_all_approved)
    return {
        "status": "bulk_approved",
        "count": len(pending_pairs),
        "message": f"Approved {len(pending_pairs)} duplicates. Cleanup is running in the background.",
    }


@router.post("/execute-approved")
async def execute_approved_cleanups(background_tasks: BackgroundTasks) -> dict[str, Any]:
    """Process and execute cleanup on all currently approved duplicate pairs in background."""
    worker = CleanupWorker()
    background_tasks.add_task(worker.process_all_approved)
    return {
        "status": "executing",
        "message": "Cleanup execution initiated in the background.",
    }


@router.get("/{pair_id}")
async def get_duplicate(pair_id: int, db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    """Retrieve full details of a specific duplicate pair."""
    stmt = select(DuplicatePair).where(DuplicatePair.id == pair_id)
    pair = (await db.execute(stmt)).scalar_one_or_none()
    if not pair:
        raise HTTPException(status_code=404, detail=f"Duplicate pair {pair_id} not found")
    return _serialize_pair(pair)


@router.post("/{pair_id}/approve")
async def approve_duplicate(pair_id: int, db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    """Approve the designated winner and execute or queue cleanup."""
    stmt = select(DuplicatePair).where(DuplicatePair.id == pair_id)
    pair = (await db.execute(stmt)).scalar_one_or_none()
    if not pair:
        raise HTTPException(status_code=404, detail=f"Duplicate pair {pair_id} not found")

    pair.status = DuplicatePairStatus.APPROVED
    await db.commit()

    # Dispatch to cleanup worker
    worker = CleanupWorker()
    result = await worker.process_pair(pair_id)
    return {"status": "approved", "result": result}


@router.post("/{pair_id}/swap")
async def swap_winner_loser(pair_id: int, db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    """Invert the winner and loser in a duplicate pair."""
    stmt = select(DuplicatePair).where(DuplicatePair.id == pair_id)
    pair = (await db.execute(stmt)).scalar_one_or_none()
    if not pair:
        raise HTTPException(status_code=404, detail=f"Duplicate pair {pair_id} not found")

    # Swap IDs
    old_winner_id = pair.winner_record_id
    pair.winner_record_id = pair.loser_record_id
    pair.loser_record_id = old_winner_id

    # Update space_saved_bytes with new loser size
    await db.flush()
    loser_stmt = select(DuplicateRecord).where(DuplicateRecord.id == pair.loser_record_id)
    new_loser = (await db.execute(loser_stmt)).scalar_one_or_none()
    if new_loser:
        pair.space_saved_bytes = new_loser.file_size_bytes

    await db.commit()
    # Reload and serialize
    refreshed = (await db.execute(stmt)).scalar_one()
    return {"status": "swapped", "pair": _serialize_pair(refreshed)}


@router.post("/{pair_id}/ignore")
async def ignore_duplicate(pair_id: int, db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    """Ignore this duplicate pair, preventing further automatic cleanup."""
    stmt = select(DuplicatePair).where(DuplicatePair.id == pair_id)
    pair = (await db.execute(stmt)).scalar_one_or_none()
    if not pair:
        raise HTTPException(status_code=404, detail=f"Duplicate pair {pair_id} not found")

    pair.status = DuplicatePairStatus.IGNORED
    await db.commit()
    return {"status": "ignored", "id": pair_id}


@router.post("/{pair_id}/force-delete")
async def force_delete_duplicate(pair_id: int) -> dict[str, Any]:
    """Force delete the loser file immediately, bypassing seed retention and dry-run."""
    worker = CleanupWorker()
    result = await worker.process_pair(pair_id, force_delete=True)
    return {"status": "executed", "result": result}
