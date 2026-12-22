"""Duplicate detection scanner that orchestrates Plex, Radarr, and Sonarr inspection."""

from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings, get_settings
from app.engine.hardlink_utils import HardlinkUtils
from app.engine.media_inspector import MediaInspector
from app.engine.quality_scorer import (
    MediaQualityInfo,
    QualityScorer,
    QualityWeights,
    Resolution,
)
from app.engine.tv_parser import TVParser
from app.models.duplicate import (
    ActionTaken,
    DuplicatePair,
    DuplicatePairStatus,
    DuplicateRecord,
)
from app.models.job_history import JobStatus, JobType, ScanJob
from app.services import ServiceManager, get_service_manager

logger = logging.getLogger("arrclean.engine.dedup_scanner")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


async def prune_ghost_and_duplicate_pairs(session: AsyncSession) -> dict[str, int]:
    """Prune invalid, ghost, and redundant duplicate pairs from the database.

    1. Removes redundant COMPLETED pairs (keeping only the earliest record for each unique loser file path).
    2. Removes PENDING_REVIEW pairs that target a loser file that was already COMPLETED (ghost duplicates).
    3. Removes redundant PENDING_REVIEW pairs that duplicate another pending pair.
    4. Removes invalid mismatched TV pairs (e.g. cross-season/cross-episode pairs).
    """
    stats = {
        "pruned_mismatched": 0,
        "pruned_redundant_completed": 0,
        "pruned_ghost_pending": 0,
    }

    # 1. Redundant COMPLETED pairs: Keep only the earliest pair (min id) for each loser file path
    completed_stmt = (
        select(DuplicatePair)
        .where(DuplicatePair.status == DuplicatePairStatus.COMPLETED)
        .order_by(DuplicatePair.id.asc())
    )
    completed_pairs = list((await session.execute(completed_stmt)).scalars().all())
    seen_completed_losers: set[str] = set()

    for cp in completed_pairs:
        l_rec = (await session.execute(select(DuplicateRecord).where(DuplicateRecord.id == cp.loser_record_id))).scalar_one_or_none()
        if l_rec and l_rec.file_path:
            if l_rec.file_path in seen_completed_losers:
                await session.delete(cp)
                stats["pruned_redundant_completed"] += 1
            else:
                seen_completed_losers.add(l_rec.file_path)

    # 2. PENDING_REVIEW pairs: remove mismatched or already completed/duplicated
    pending_stmt = (
        select(DuplicatePair)
        .where(DuplicatePair.status == DuplicatePairStatus.PENDING_REVIEW)
        .order_by(DuplicatePair.id.asc())
    )
    pending_pairs = list((await session.execute(pending_stmt)).scalars().all())
    seen_pending_losers: set[str] = set()

    for pp in pending_pairs:
        w_rec = (await session.execute(select(DuplicateRecord).where(DuplicateRecord.id == pp.winner_record_id))).scalar_one_or_none()
        l_rec = (await session.execute(select(DuplicateRecord).where(DuplicateRecord.id == pp.loser_record_id))).scalar_one_or_none()
        if not w_rec or not l_rec or not l_rec.file_path:
            await session.delete(pp)
            stats["pruned_ghost_pending"] += 1
            continue

        cand_w = {"media_type": w_rec.media_type, "season": w_rec.season, "episode": w_rec.episode, "file_path": w_rec.file_path}
        cand_l = {"media_type": l_rec.media_type, "season": l_rec.season, "episode": l_rec.episode, "file_path": l_rec.file_path}
        if not TVParser.are_candidates_compatible(cand_w, cand_l):
            await session.delete(pp)
            stats["pruned_mismatched"] += 1
            continue

        # Prune pairs where winner and loser are the exact same physical file (hardlink or symlink)
        same_inode = (
            w_rec.inode_number is not None
            and l_rec.inode_number is not None
            and w_rec.inode_number == l_rec.inode_number
        )
        same_file = bool(
            w_rec.file_path
            and l_rec.file_path
            and os.path.exists(w_rec.file_path)
            and os.path.exists(l_rec.file_path)
            and HardlinkUtils.are_same_file(w_rec.file_path, l_rec.file_path)
        )
        if same_inode or same_file:
            await session.delete(pp)
            stats["pruned_mismatched"] += 1
            continue

        if l_rec.file_path in seen_completed_losers or l_rec.file_path in seen_pending_losers:
            await session.delete(pp)
            stats["pruned_ghost_pending"] += 1
        else:
            seen_pending_losers.add(l_rec.file_path)

    # 3. SEED_LOCKED pairs: prune invalid ghost pairs or resolve completed losers
    seed_stmt = select(DuplicatePair).where(DuplicatePair.status == DuplicatePairStatus.SEED_LOCKED)
    seed_pairs = list((await session.execute(seed_stmt)).scalars().all())
    for sp in seed_pairs:
        w_rec = (await session.execute(select(DuplicateRecord).where(DuplicateRecord.id == sp.winner_record_id))).scalar_one_or_none()
        l_rec = (await session.execute(select(DuplicateRecord).where(DuplicateRecord.id == sp.loser_record_id))).scalar_one_or_none()
        if not w_rec or not l_rec or not l_rec.file_path:
            await session.delete(sp)
            stats["pruned_ghost_pending"] += 1
            continue
        if l_rec.file_path in seen_completed_losers:
            sp.status = DuplicatePairStatus.COMPLETED
            sp.action_taken = ActionTaken.DELETED
            sp.resolved_at = datetime.now(timezone.utc)
            stats["pruned_redundant_completed"] += 1

    total_pruned = sum(stats.values())
    if total_pruned > 0:
        await session.commit()

    return stats


class DedupScanner:
    """Scans media libraries and queues to detect duplicate files and evaluate quality."""

    def __init__(
        self,
        service_manager: ServiceManager | None = None,
        session_factory: async_sessionmaker[AsyncSession] | None = None,
        quality_scorer: QualityScorer | None = None,
        media_inspector: MediaInspector | None = None,
        settings: Settings | None = None,
    ) -> None:
        self.services = service_manager or get_service_manager()
        self.session_factory = session_factory
        self.settings = settings or get_settings()

        pref_langs = [l.strip() for l in self.settings.PREFERRED_AUDIO_LANGS.split(",") if l.strip()]
        weights = QualityWeights(
            resolution=self.settings.WEIGHT_RESOLUTION,
            hdr=self.settings.WEIGHT_HDR,
            source=self.settings.WEIGHT_SOURCE,
            audio=self.settings.WEIGHT_AUDIO,
            codec=self.settings.WEIGHT_CODEC,
            dual_audio=self.settings.WEIGHT_DUAL_AUDIO,
            prefer_arr_cf_score=self.settings.PREFER_ARR_CF_SCORE,
            preferred_languages=pref_langs,
        )
        self.scorer = quality_scorer or QualityScorer(weights=weights)
        self.inspector = media_inspector or MediaInspector()

    def _is_path_excluded(self, file_path: str) -> bool:
        """Check if file_path matches any configured path exclusion pattern."""
        if not self.settings.EXCLUDED_PATHS or not file_path:
            return False
        excluded_parts = [p.strip().lower() for p in self.settings.EXCLUDED_PATHS.split(",") if p.strip()]
        f_lower = file_path.lower()
        return any(ex in f_lower for ex in excluded_parts)

    def _matches_excluded_tags(self, item_tags: list[str]) -> bool:
        """Check if any tag attached to an item matches EXCLUDED_TAGS."""
        if not self.settings.EXCLUDED_TAGS or not item_tags:
            return False
        excluded = {t.strip().lower() for t in self.settings.EXCLUDED_TAGS.split(",") if t.strip()}
        return any(t.lower() in excluded for t in item_tags if t)

    async def run_full_scan(self, job_type: JobType = JobType.FULL_SCAN) -> dict[str, Any]:
        """Execute a full deduplication scan across configured services.

        Steps:
        1. Initialize ScanJob in DB.
        2. Scan Plex movie & show libraries for duplicates.
        3. Cross-reference with Radarr and Sonarr for CF scores and profile ranks.
        4. Inspect file streams / metadata and score candidate files.
        5. Group candidates, evaluate winners/losers, and persist DuplicatePair records.
        6. Record job metrics and dispatch notifications.
        """
        if self.session_factory is None:
            from app.database import get_session_factory
            self.session_factory = get_session_factory()

        scan_job_id: int | None = None
        async with self.session_factory() as session:
            job = ScanJob(
                job_type=job_type,
                status=JobStatus.RUNNING,
                started_at=_utcnow(),
            )
            session.add(job)
            await session.commit()
            scan_job_id = job.id

        duplicates_found = 0
        duplicates_resolved = 0
        total_potential_savings = 0
        error_msg: str | None = None
        log_lines: list[str] = []

        try:
            log_lines.append(f"Starting scan (Job #{scan_job_id}) at {_utcnow().isoformat()}")

            # Pre-scan: empty Plex trash to purge previously deleted files from Plex cache
            if self.services.plex.is_configured:
                try:
                    await self.services.plex.empty_all_trash()
                    log_lines.append("Emptied Plex library trash prior to scanning.")
                except Exception as trash_err:
                    logger.debug("Pre-scan Plex empty trash warning: %s", trash_err)

            # 0. Prune any previously saved invalid pairs, ghosts, or redundant completed records
            async with self.session_factory() as session:
                prune_stats = await prune_ghost_and_duplicate_pairs(session)
                if sum(prune_stats.values()) > 0:
                    log_lines.append(
                        f"Database hygiene: pruned {prune_stats['pruned_redundant_completed']} redundant completed, "
                        f"{prune_stats['pruned_ghost_pending']} ghost pending, and "
                        f"{prune_stats['pruned_mismatched']} mismatched duplicate pairs."
                    )

            # 1. Scan Plex Movies & Radarr
            movie_pairs = await self._scan_movies(log_lines)

            # 2. Scan Plex Episodes & Sonarr
            episode_pairs = await self._scan_episodes(log_lines)

            all_pairs = movie_pairs + episode_pairs
            duplicates_found = len(all_pairs)

            # 3. Persist pairs in DB
            async with self.session_factory() as session:
                for pair_data in all_pairs:
                    winner_data = pair_data["winner"]
                    loser_data = pair_data["loser"]

                    # Check if an existing pair for this loser file already exists
                    # Never resurrect pairs that are already COMPLETED, IGNORED, or active
                    existing_stmt = (
                        select(DuplicatePair)
                        .join(DuplicateRecord, DuplicatePair.loser_record_id == DuplicateRecord.id)
                        .where(DuplicateRecord.file_path == loser_data["file_path"])
                        .where(
                            DuplicatePair.status.in_([
                                DuplicatePairStatus.PENDING_REVIEW,
                                DuplicatePairStatus.APPROVED,
                                DuplicatePairStatus.SEED_LOCKED,
                                DuplicatePairStatus.COMPLETED,
                                DuplicatePairStatus.IGNORED,
                            ])
                        )
                    )
                    existing_pair = (await session.execute(existing_stmt)).scalar_one_or_none()
                    if existing_pair:
                        continue

                    total_potential_savings += pair_data.get("space_saved", 0)

                    # Create DuplicateRecord for winner
                    winner_rec = DuplicateRecord(**winner_data)
                    session.add(winner_rec)

                    # Create DuplicateRecord for loser
                    loser_rec = DuplicateRecord(**loser_data)
                    session.add(loser_rec)

                    await session.flush()

                    initial_status = (
                        DuplicatePairStatus.APPROVED
                        if pair_data.get("auto_approved")
                        else DuplicatePairStatus.PENDING_REVIEW
                    )
                    dup_pair = DuplicatePair(
                        media_type=pair_data["media_type"],
                        title=pair_data["title"],
                        tmdb_id=pair_data.get("tmdb_id"),
                        tvdb_id=pair_data.get("tvdb_id"),
                        winner_record_id=winner_rec.id,
                        loser_record_id=loser_rec.id,
                        status=initial_status,
                        action_taken=ActionTaken.NONE,
                        space_saved_bytes=loser_rec.file_size_bytes,
                        auto_approved=pair_data.get("auto_approved", False),
                        edition_mismatch=pair_data.get("edition_mismatch", False),
                        created_at=_utcnow(),
                    )
                    session.add(dup_pair)

                await session.commit()

            log_lines.append(f"Scan complete. Found {duplicates_found} duplicate pairs.")

        except Exception as e:
            logger.exception("Error occurred during deduplication scan")
            error_msg = str(e)
            log_lines.append(f"ERROR: {error_msg}")

        # Update job record
        async with self.session_factory() as session:
            job_stmt = select(ScanJob).where(ScanJob.id == scan_job_id)
            res = await session.execute(job_stmt)
            job_rec = res.scalar_one_or_none()
            if job_rec:
                job_rec.status = JobStatus.FAILED if error_msg else JobStatus.COMPLETED
                job_rec.completed_at = _utcnow()
                job_rec.duplicates_found = duplicates_found
                job_rec.duplicates_resolved = duplicates_resolved
                job_rec.space_reclaimed_bytes = total_potential_savings
                job_rec.error_message = error_msg
                job_rec.log_output = "\n".join(log_lines)
                await session.commit()

        # Send notification
        if self.services.notifications.has_any_configured:
            try:
                await self.services.notifications.notify_scan_complete(
                    duplicates_found=duplicates_found,
                    duplicates_resolved=duplicates_resolved,
                    space_reclaimed_bytes=total_potential_savings,
                    error=error_msg,
                )
            except Exception as notify_err:
                logger.warning("Failed to dispatch scan notification: %s", notify_err)

        return {
            "job_id": scan_job_id,
            "status": "failed" if error_msg else "completed",
            "duplicates_found": duplicates_found,
            "space_reclaimed_bytes": total_potential_savings,
            "error": error_msg,
        }

    async def _scan_movies(self, log_lines: list[str]) -> list[dict[str, Any]]:
        """Find movie duplicates across Plex and Radarr."""
        pairs: list[dict[str, Any]] = []

        # Map movies by TMDB ID / Title from Plex
        plex_movie_groups: dict[str, list[dict[str, Any]]] = {}

        if self.services.plex.is_configured:
            try:
                libraries = await self.services.plex.get_libraries()
                movie_sections = [lib for lib in libraries if lib.get("type") == "movie"]

                for section in movie_sections:
                    sec_key = section.get("key", "")
                    items = await self.services.plex.get_library_items(sec_key)
                    for item in items:
                        # Items with multiple Media tags
                        media_list = item.get("Media", [])
                        if len(media_list) > 1:
                            key = f"plex_movie_{item.get('ratingKey')}"
                            parsed = self.services.plex.parse_media_item(item)
                            valid_parsed = [p for p in parsed if p.file_path]
                            if len(valid_parsed) > 1:
                                plex_movie_groups[key] = [
                                    {
                                        "source": "plex",
                                        "title": p.title,
                                        "year": p.year,
                                        "tmdb_id": p.tmdb_id,
                                        "imdb_id": p.imdb_id,
                                        "file_path": p.file_path,
                                        "file_size": p.file_size,
                                        "resolution": p.resolution,
                                        "video_codec": p.video_codec,
                                        "audio_codec": p.audio_codec,
                                        "bitrate": p.bitrate,
                                        "plex_rating_key": p.rating_key,
                                    }
                                    for p in valid_parsed
                                ]
            except Exception as e:
                log_lines.append(f"Plex movie scan warning: {e}")

        # Also cross-check Radarr for movies with multiple files or orphaned files
        radarr_movie_map: dict[int, dict[str, Any]] = {}
        radarr_tag_map: dict[int, str] = {}
        if self.services.radarr.is_configured:
            try:
                try:
                    r_tags = await self.services.radarr.get_tags()
                    radarr_tag_map = {t["id"]: t.get("label", "") for t in r_tags if "id" in t}
                except Exception as tag_err:
                    logger.debug("Could not fetch Radarr tags: %s", tag_err)

                radarr_movies = await self.services.radarr.get_movies()
                for m in radarr_movies:
                    m_tags = [radarr_tag_map.get(tid, "") for tid in m.get("tags", [])]
                    if self._matches_excluded_tags(m_tags):
                        continue

                    tmdb = m.get("tmdbId")
                    if tmdb:
                        radarr_movie_map[tmdb] = m

                    # Check if Radarr itself has multiple movie files
                    m_id = m.get("id")
                    if m_id and m.get("hasFile"):
                        files = await self.services.radarr.get_movie_files(m_id)
                        if len(files) > 1:
                            key = f"radarr_movie_{tmdb or m_id}"
                            if key not in plex_movie_groups:
                                plex_movie_groups[key] = [
                                    {
                                        "source": "radarr",
                                        "title": m.get("title", "Unknown"),
                                        "year": m.get("year"),
                                        "tmdb_id": tmdb,
                                        "radarr_id": m_id,
                                        "file_path": f.get("path", ""),
                                        "file_size": f.get("size", 0),
                                        "resolution": f.get("quality", {}).get("quality", {}).get("name"),
                                        "custom_format_score": f.get("customFormatScore", 0),
                                        "edition": f.get("edition"),
                                    }
                                    for f in files
                                    if f.get("path")
                                ]
            except Exception as e:
                log_lines.append(f"Radarr movie scan warning: {e}")

        # Process detected groups into DuplicatePairs
        for group_key, file_items in plex_movie_groups.items():
            if len(file_items) < 2:
                continue

            # If some candidate files exist on disk in ArrClean's mount, filter out any files that do NOT exist
            existing_on_disk = [item for item in file_items if os.path.exists(item["file_path"])]
            if existing_on_disk and len(existing_on_disk) < len(file_items):
                file_items = existing_on_disk
                if len(file_items) < 2:
                    continue

            evaluated_candidates: list[dict[str, Any]] = []
            for item in file_items:
                f_path = item["file_path"]
                if self._is_path_excluded(f_path):
                    continue

                # MediaInspector fallback when stream attributes are unknown or basic SDR
                detected_audio_tracks: list[dict[str, Any]] = []
                if os.path.exists(f_path):
                    try:
                        inspected = await self.inspector.inspect_file(f_path)
                        v_info = inspected.get("video", {})
                        if not item.get("resolution") or item.get("resolution") == "SD":
                            item["resolution"] = v_info.get("resolution")
                        if v_info.get("hdr_format") and v_info.get("hdr_format") != "SDR":
                            item["hdr_format"] = v_info.get("hdr_format")
                        if not item.get("video_codec") or item.get("video_codec") == "unknown":
                            item["video_codec"] = v_info.get("codec")
                        if not item.get("bitrate") and v_info.get("bitrate_kbps"):
                            item["bitrate"] = v_info.get("bitrate_kbps") * 1000
                        detected_audio_tracks = inspected.get("audio_tracks", [])
                        if detected_audio_tracks and not item.get("audio_codec"):
                            item["audio_codec"] = detected_audio_tracks[0].get("codec")
                    except Exception as inspect_err:
                        logger.debug("Media inspection fallback on %s: %s", f_path, inspect_err)

                # Extract or inspect technical details
                file_size = item.get("file_size") or (os.path.getsize(f_path) if os.path.exists(f_path) else 0)
                edition = item.get("edition") or self.scorer.parse_edition(os.path.basename(f_path))

                # Audio languages & dual audio
                audio_langs, has_dual = self.scorer.parse_audio_languages(detected_audio_tracks)

                # Hardlink & Torrent info
                is_hl = HardlinkUtils.is_hardlinked(f_path) if os.path.exists(f_path) else False
                inode = HardlinkUtils.get_inode(f_path) if os.path.exists(f_path) else None

                t_hash: str | None = None
                if self.services.qbittorrent.is_configured:
                    try:
                        torrent = await self.services.qbittorrent.find_torrent_by_file_path(f_path)
                        if torrent:
                            t_hash = torrent.get("hash")
                    except Exception:
                        pass

                # CF score lookup from Radarr
                cf_score = item.get("custom_format_score")
                tmdb_id = item.get("tmdb_id")
                radarr_id = item.get("radarr_id")
                if tmdb_id and tmdb_id in radarr_movie_map:
                    rm = radarr_movie_map[tmdb_id]
                    cf_score = cf_score or rm.get("customFormatScore", 0)
                    radarr_id = radarr_id or rm.get("id")

                quality_info = MediaQualityInfo(
                    resolution=self.scorer.parse_resolution(item.get("resolution") or ""),
                    hdr_format=self.scorer.parse_hdr_format(item.get("hdr_format") or ""),
                    source_type=self.scorer.parse_source_type(os.path.basename(f_path)),
                    audio_codec=self.scorer.parse_audio_codec(item.get("audio_codec") or ""),
                    video_codec=self.scorer.parse_video_codec(item.get("video_codec") or ""),
                    video_bitrate_kbps=(item.get("bitrate") or 0) // 1000 if (item.get("bitrate") or 0) > 10000 else (item.get("bitrate") or 0),
                    custom_format_score=cf_score,
                    edition=edition,
                    file_size_bytes=file_size,
                    audio_languages=audio_langs,
                    has_dual_audio=has_dual,
                )

                score = self.scorer.calculate_composite_score(quality_info)

                evaluated_candidates.append({
                    "record": {
                        "media_type": "movie",
                        "tmdb_id": tmdb_id,
                        "imdb_id": item.get("imdb_id"),
                        "title": item.get("title", "Unknown"),
                        "edition": edition or None,
                        "file_path": f_path,
                        "file_size_bytes": file_size,
                        "resolution": item.get("resolution") or quality_info.resolution.name,
                        "hdr_format": quality_info.hdr_format.name,
                        "source_type": quality_info.source_type.name,
                        "audio_codec": quality_info.audio_codec.name,
                        "audio_languages": ",".join(audio_langs) if audio_langs else None,
                        "video_codec": quality_info.video_codec.name,
                        "video_bitrate": quality_info.video_bitrate_kbps * 1000,
                        "custom_format_score": cf_score,
                        "composite_quality_score": score,
                        "plex_rating_key": item.get("plex_rating_key"),
                        "radarr_id": radarr_id,
                        "is_hardlinked": is_hl,
                        "inode_number": inode,
                        "torrent_hash": t_hash,
                    },
                    "quality_info": quality_info,
                    "score": score,
                })

            # Check Edition consolidation setting
            if not self.settings.EDITION_CONSOLIDATE:
                # Group by edition, only compare if same edition
                editions: dict[str, list[dict[str, Any]]] = {}
                for cand in evaluated_candidates:
                    ed = cand["record"]["edition"] or "default"
                    editions.setdefault(ed, []).append(cand)

                for ed_name, ed_candidates in editions.items():
                    if len(ed_candidates) >= 2:
                        pairs.extend(self._create_pairs_from_candidates(ed_candidates))
            else:
                pairs.extend(self._create_pairs_from_candidates(evaluated_candidates))

        return pairs

    async def _scan_episodes(self, log_lines: list[str]) -> list[dict[str, Any]]:
        """Find TV episode duplicates across Plex and Sonarr."""
        pairs: list[dict[str, Any]] = []

        # Find series in Sonarr and build lookup map
        sonarr_title_map: dict[str, dict[str, Any]] = {}
        sonarr_tag_map: dict[int, str] = {}
        if self.services.sonarr.is_configured:
            try:
                try:
                    s_tags = await self.services.sonarr.get_tags()
                    sonarr_tag_map = {t["id"]: t.get("label", "") for t in s_tags if "id" in t}
                except Exception as tag_err:
                    logger.debug("Could not fetch Sonarr tags: %s", tag_err)

                series_list = await self.services.sonarr.get_series()
                for s in series_list:
                    series_tags = [sonarr_tag_map.get(tid, "") for tid in s.get("tags", [])]
                    if self._matches_excluded_tags(series_tags):
                        continue
                    title_clean = s.get("title", "").strip().lower()
                    if title_clean:
                        sonarr_title_map[title_clean] = s
            except Exception as e:
                log_lines.append(f"Sonarr scan warning: {e}")

        # Scan Plex TV shows
        if self.services.plex.is_configured:
            try:
                libraries = await self.services.plex.get_libraries()
                show_sections = [lib for lib in libraries if lib.get("type") == "show"]

                for section in show_sections:
                    sec_key = section.get("key", "")
                    items = await self.services.plex.get_library_items(sec_key, item_type=4)

                    # Group episodes by title / detected season / detected episode
                    episode_groups: dict[str, list[dict[str, Any]]] = {}
                    for item in items:
                        if item.get("type") == "episode" and len(item.get("Media", [])) > 1:
                            show_title = item.get("grandparentTitle", item.get("title", "Unknown"))
                            fallback_season = item.get("parentIndex")
                            fallback_episode = item.get("index")

                            parsed = self.services.plex.parse_media_item(item)
                            for p in parsed:
                                if not p.file_path:
                                    continue

                                # Extract true season and episode from filename and directory
                                file_season, file_ep, _ = TVParser.parse_season_episode(
                                    p.file_path,
                                    fallback_season=fallback_season,
                                    fallback_episode=fallback_episode,
                                )

                                # Group strictly by show title + detected season + detected episode
                                key = f"{show_title.strip().lower()}_S{file_season}E{file_ep}"
                                episode_groups.setdefault(key, []).append({
                                    "title": f"{show_title} S{file_season:02d}E{file_ep:02d}" if file_season and file_ep else show_title,
                                    "show_title": show_title,
                                    "season": file_season,
                                    "episode": file_ep,
                                    "file_path": p.file_path,
                                    "file_size": p.file_size,
                                    "resolution": p.resolution,
                                    "video_codec": p.video_codec,
                                    "audio_codec": p.audio_codec,
                                    "duration_ms": p.duration_ms,
                                    "plex_rating_key": p.rating_key,
                                })

                    for ep_key, ep_files in episode_groups.items():
                        if len(ep_files) >= 2:
                            # If some candidate files exist on disk in ArrClean's mount, filter out missing files
                            existing_on_disk = [item for item in ep_files if os.path.exists(item["file_path"])]
                            if existing_on_disk and len(existing_on_disk) < len(ep_files):
                                ep_files = existing_on_disk
                                if len(ep_files) < 2:
                                    continue

                            # Map Sonarr series if available
                            first_item = ep_files[0]
                            parsed_show = first_item.get("show_title", "").strip().lower()
                            sonarr_match = sonarr_title_map.get(parsed_show)
                            sonarr_id = sonarr_match.get("id") if sonarr_match else None
                            tvdb_id = sonarr_match.get("tvdbId") if sonarr_match else None

                            for ep in ep_files:
                                ep["sonarr_id"] = sonarr_id
                                ep["tvdb_id"] = tvdb_id

                            cands = await self._evaluate_episode_candidates(ep_files)
                            pairs.extend(self._create_pairs_from_candidates(cands))

            except Exception as e:
                log_lines.append(f"Plex episode scan warning: {e}")

        return pairs

    async def _evaluate_episode_candidates(self, ep_files: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Score a list of duplicate episode files."""
        cands: list[dict[str, Any]] = []
        for item in ep_files:
            f_path = item["file_path"]
            if self._is_path_excluded(f_path):
                continue

            # MediaInspector fallback
            detected_audio_tracks: list[dict[str, Any]] = []
            if os.path.exists(f_path):
                try:
                    inspected = await self.inspector.inspect_file(f_path)
                    v_info = inspected.get("video", {})
                    if not item.get("resolution") or item.get("resolution") == "SD":
                        item["resolution"] = v_info.get("resolution")
                    if v_info.get("hdr_format") and v_info.get("hdr_format") != "SDR":
                        item["hdr_format"] = v_info.get("hdr_format")
                    if not item.get("video_codec") or item.get("video_codec") == "unknown":
                        item["video_codec"] = v_info.get("codec")
                    detected_audio_tracks = inspected.get("audio_tracks", [])
                    if detected_audio_tracks and not item.get("audio_codec"):
                        item["audio_codec"] = detected_audio_tracks[0].get("codec")
                except Exception as inspect_err:
                    logger.debug("Media inspection fallback on %s: %s", f_path, inspect_err)

            file_size = item.get("file_size") or (os.path.getsize(f_path) if os.path.exists(f_path) else 0)
            edition = item.get("edition") or self.scorer.parse_edition(os.path.basename(f_path))
            audio_langs, has_dual = self.scorer.parse_audio_languages(detected_audio_tracks)

            is_hl = HardlinkUtils.is_hardlinked(f_path) if os.path.exists(f_path) else False
            inode = HardlinkUtils.get_inode(f_path) if os.path.exists(f_path) else None

            t_hash: str | None = None
            if self.services.qbittorrent.is_configured:
                try:
                    torrent = await self.services.qbittorrent.find_torrent_by_file_path(f_path)
                    if torrent:
                        t_hash = torrent.get("hash")
                except Exception:
                    pass

            quality_info = MediaQualityInfo(
                resolution=self.scorer.parse_resolution(item.get("resolution") or ""),
                hdr_format=self.scorer.parse_hdr_format(item.get("hdr_format") or ""),
                source_type=self.scorer.parse_source_type(os.path.basename(f_path)),
                audio_codec=self.scorer.parse_audio_codec(item.get("audio_codec") or ""),
                video_codec=self.scorer.parse_video_codec(item.get("video_codec") or ""),
                custom_format_score=item.get("custom_format_score", 0),
                file_size_bytes=file_size,
                edition=edition,
                audio_languages=audio_langs,
                has_dual_audio=has_dual,
            )
            score = self.scorer.calculate_composite_score(quality_info)

            cands.append({
                "record": {
                    "media_type": "episode",
                    "title": item.get("title", "Unknown"),
                    "tvdb_id": item.get("tvdb_id"),
                    "sonarr_id": item.get("sonarr_id"),
                    "season": item.get("season"),
                    "episode": item.get("episode"),
                    "edition": edition or None,
                    "file_path": f_path,
                    "file_size_bytes": file_size,
                    "resolution": item.get("resolution") or quality_info.resolution.name,
                    "hdr_format": quality_info.hdr_format.name,
                    "source_type": quality_info.source_type.name,
                    "audio_codec": quality_info.audio_codec.name,
                    "audio_languages": ",".join(audio_langs) if audio_langs else None,
                    "video_codec": quality_info.video_codec.name,
                    "composite_quality_score": score,
                    "plex_rating_key": item.get("plex_rating_key"),
                    "is_hardlinked": is_hl,
                    "inode_number": inode,
                    "torrent_hash": t_hash,
                },
                "quality_info": quality_info,
                "score": score,
            })
        return cands

    def _create_pairs_from_candidates(self, candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Sort candidates by score descending and return (winner, loser) pairs."""
        if len(candidates) < 2:
            return []

        # Highest score is winner
        sorted_cands = sorted(candidates, key=lambda c: c["score"], reverse=True)
        winner = sorted_cands[0]
        losers = sorted_cands[1:]

        pairs: list[dict[str, Any]] = []
        for loser in losers:
            # Enforce strict compatibility: never pair mismatched seasons, episodes, or divergent durations
            if not TVParser.are_candidates_compatible(winner["record"], loser["record"]):
                logger.warning(
                    "Rejected incompatible duplicate pair: '%s' vs '%s'",
                    winner["record"].get("file_path"),
                    loser["record"].get("file_path"),
                )
                continue

            # Hardlink / symlink safeguard: never pair two paths referencing the same underlying file
            w_path = winner["record"].get("file_path") or ""
            l_path = loser["record"].get("file_path") or ""
            w_inode = winner["record"].get("inode_number")
            l_inode = loser["record"].get("inode_number")
            same_inode = w_inode is not None and l_inode is not None and w_inode == l_inode
            same_file = bool(
                w_path
                and l_path
                and os.path.exists(w_path)
                and os.path.exists(l_path)
                and HardlinkUtils.are_same_file(w_path, l_path)
            )
            if same_inode or same_file:
                logger.info(
                    "Skipping duplicate pair referencing same physical file (hardlink/symlink, 0 bytes savable): '%s' vs '%s'",
                    w_path,
                    l_path,
                )
                continue

            # Edition awareness & check
            w_ed = (winner["record"].get("edition") or "").strip().lower()
            l_ed = (loser["record"].get("edition") or "").strip().lower()
            edition_mismatch = bool(w_ed and l_ed and w_ed != l_ed)

            if edition_mismatch and self.settings.EXCLUDE_EDITION_MISMATCH:
                logger.info(
                    "Skipping duplicate pair due to edition mismatch (%s vs %s): '%s' vs '%s'",
                    winner["record"].get("edition"),
                    loser["record"].get("edition"),
                    winner["record"].get("file_path"),
                    loser["record"].get("file_path"),
                )
                continue

            # Auto-approval check
            auto_approved = False
            score_delta = winner["score"] - loser["score"]
            if self.settings.AUTO_APPROVE_ENABLED and score_delta >= self.settings.AUTO_APPROVE_THRESHOLD:
                auto_approved = True

            pairs.append({
                "media_type": winner["record"]["media_type"],
                "title": winner["record"]["title"],
                "tmdb_id": winner["record"].get("tmdb_id"),
                "tvdb_id": winner["record"].get("tvdb_id"),
                "winner": winner["record"],
                "loser": loser["record"],
                "space_saved": loser["record"]["file_size_bytes"],
                "auto_approved": auto_approved,
                "edition_mismatch": edition_mismatch,
            })
        return pairs
