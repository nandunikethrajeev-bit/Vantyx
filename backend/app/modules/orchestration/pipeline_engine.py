"""VANTYX Autonomous Batch-to-Publish Pipeline Engine.

Orchestrates the autonomous multi-stage workflow:
URL_SUBMITTED
→ URL_VALIDATED
→ METADATA_RESOLVED
→ RIGHTS_VERIFIED (or RIGHTS_PENDING)
→ MEDIA_RESOLVING (or AWAITING_MEDIA)
→ MEDIA_READY
→ ANALYZING
→ CANDIDATES_READY
→ RENDERING
→ OUTPUT_VALIDATION
→ COMPLETED

Safety & Compliance Guarantees:
1. Strict legal gate: A source without verified commercial rights never enters production.
2. Strict media gate: A source without authorized media on disk never enters video analysis.
3. Fault-isolation: Failures on individual URLs do not block adjacent batch items.
4. Idempotency: Processing a previously completed item returns the completed record without duplication.
"""

import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.logging import logger
from app.db.models.intake import IntakeBatch, IntakeBatchItem
from app.db.models.intelligence import AnalysisJob
from app.db.models.production import RenderJob
from app.db.models.selection import CandidateClip
from app.db.models.source import VideoSource
from app.modules.discovery.service import DiscoveryService
from app.modules.intelligence.service import IntelligenceService
from app.modules.media_resolution.creator_provider import get_creator_provider
from app.modules.media_resolution.media_resolver import get_media_resolver
from app.modules.media_resolution.metadata_provider import get_metadata_provider
from app.modules.media_resolution.rights_evaluator import RightsEvaluator, SourceEligibilityCategory
from app.modules.production.service import ProductionService
from app.modules.selection.service import SelectionService


class AutonomousPipelineService:
    """Autonomous coordinator driving YouTube URLs through discovery, analysis, selection, and rendering."""

    @classmethod
    async def process_item(
        cls,
        db: AsyncSession,
        item_id: int,
        auto_render_top: bool = True,
    ) -> Dict[str, Any]:
        """Execute the autonomous pipeline on a single batch item."""
        stmt = (
            select(IntakeBatchItem)
            .where(IntakeBatchItem.id == item_id)
            .options(
                selectinload(IntakeBatchItem.source).selectinload(VideoSource.rights),
                selectinload(IntakeBatchItem.source).selectinload(VideoSource.creator),
            )
        )
        item = (await db.execute(stmt)).scalars().first()
        if not item:
            raise ValueError(f"Batch item ID {item_id} not found")

        source = item.source
        if not source:
            item.status = "failed"
            item.error_message = "No associated VideoSource record found"
            await db.commit()
            return {"status": "failed", "item_id": item_id, "stage": "SOURCE_MISSING"}

        # Idempotency check: if already completed and rendered, don't re-render
        if item.status == "completed":
            return {"status": "completed", "item_id": item_id, "stage": "COMPLETED", "cached": True}

        try:
            # ---------------- Stage 1: METADATA_RESOLVED ----------------
            metadata_provider = get_metadata_provider()
            meta = await metadata_provider.resolve_metadata(source.video_id, source.source_url)
            if meta.get("resolved"):
                if meta.get("title") and (not source.title or source.title.startswith("YouTube Source")):
                    source.title = meta["title"]
                if meta.get("thumbnail_url"):
                    source.thumbnail_url = meta["thumbnail_url"]
                if meta.get("raw_data"):
                    source.raw_metadata = meta["raw_data"]
                if meta.get("channel_id"):
                    if not source.raw_metadata:
                        source.raw_metadata = {}
                    source.raw_metadata["channel_id"] = meta["channel_id"]

                # Attempt automatic creator corroboration if not linked
                if not source.creator_id and meta.get("author_name"):
                    creator_prov = get_creator_provider()
                    creator = await creator_prov.resolve_creator(
                        db,
                        author_name=meta.get("author_name"),
                        author_url=meta.get("author_url"),
                        channel_id=meta.get("channel_id"),
                    )
                    if creator:
                        source.creator_id = creator.id
                        source.creator = creator

            item.status = "metadata_ready"
            await db.commit()

            # ---------------- Stage 2: RIGHTS_VERIFICATION ----------------
            auth_eval = RightsEvaluator.evaluate(source)
            if not auth_eval.is_eligible and not source.is_synthetic:
                if auth_eval.permission_status == "rejected" or "expired" in auth_eval.reason.lower():
                    item.status = "rights_rejected"
                else:
                    item.status = "rights_pending"
                item.error_message = f"Commercial rights verification blocked: {auth_eval.blocker_detail or auth_eval.reason}"
                await db.commit()
                return {
                    "status": item.status,
                    "item_id": item_id,
                    "stage": item.status.upper(),
                    "category": auth_eval.category.value,
                    "reason": auth_eval.reason,
                    "blocker_detail": auth_eval.blocker_detail,
                }

            item.status = "rights_verified"
            await db.commit()

            # ---------------- Stage 3: MEDIA_RESOLVING ----------------
            item.status = "media_resolving"
            await db.commit()

            media_resolver = get_media_resolver()
            media_res = await media_resolver.resolve_media(db, source)

            if not media_res.resolved:
                if media_res.status in ("invalid_mapping", "corrupted"):
                    item.status = "failed"
                else:
                    item.status = "awaiting_authorized_media"
                item.error_message = media_res.message
                await db.commit()
                return {
                    "status": item.status,
                    "item_id": item_id,
                    "stage": item.status.upper(),
                    "provider": media_res.provider,
                    "message": media_res.message,
                    "blocker_detail": media_res.blocker_detail,
                }

            # Valid media asset confirmed on disk
            source.local_video_path = media_res.local_path
            if media_res.duration_seconds > 0 and source.duration_seconds == 0:
                source.duration_seconds = int(media_res.duration_seconds)

            item.status = "media_ready"
            item.error_message = None
            await db.commit()

            # ---------------- Stage 4: ANALYZING ----------------
            item.status = "analyzing"
            await db.commit()

            analysis_job = await IntelligenceService.start_video_analysis(
                db, source_id=source.id, force=False
            )

            # ---------------- Stage 5: CANDIDATES_READY ----------------
            candidates = await SelectionService.generate_candidates_for_source(
                db, source_id=source.id, min_score_threshold=50.0, max_candidates=6
            )

            if not candidates:
                item.status = "completed"
                item.error_message = "Analysis finished but no moments met Shorts engagement threshold"
                await db.commit()
                return {
                    "status": "completed",
                    "item_id": item_id,
                    "stage": "CANDIDATES_EMPTY",
                    "candidates_count": 0,
                }

            item.status = "candidates_ready"
            await db.commit()

            # ---------------- Stage 6: RENDERING & MULTI-CANDIDATE FALLBACK ----------------
            rendered_job: Optional[RenderJob] = None
            if auto_render_top and candidates:
                from app.modules.production.quality_gate import QualityControlService
                # Sort candidates by overall score descending
                sorted_candidates = sorted(candidates, key=lambda c: c.overall_score, reverse=True)

                chosen_candidate = None
                for idx, cand in enumerate(sorted_candidates[:4]):
                    logger.info(f"Attempting production render for candidate #{cand.id} (Rank {idx+1}/{len(candidates)})")
                    cand.status = "approved"
                    await db.commit()

                    item.status = "rendering"
                    await db.commit()

                    try:
                        job = await ProductionService.execute_render(db, candidate_id=cand.id)
                        if job.status == "completed" and job.output_file_path:
                            # ---------------- Stage 7: STRICT FFPROBE QUALITY GATE ----------------
                            report = QualityControlService.inspect_media_file(job.output_file_path)
                            if report.is_valid:
                                chosen_candidate = cand
                                rendered_job = job
                                logger.info(f"Candidate #{cand.id} passed FFprobe quality gate: 1080x1920, duration={report.duration_seconds}s")
                                break
                            else:
                                logger.warning(
                                    f"Candidate #{cand.id} rejected by quality gate: {report.rejection_reasons}. Falling back to next candidate..."
                                )
                                cand.status = "rejected"
                                cand.rejection_reason = "; ".join(report.rejection_reasons)
                                await db.commit()
                        else:
                            cand.status = "rejected"
                            cand.rejection_reason = job.error_message or "Render failed"
                            await db.commit()
                    except Exception as r_err:
                        logger.warning(f"Render error on candidate #{cand.id}: {r_err}. Trying fallback candidate...")
                        cand.status = "rejected"
                        cand.rejection_reason = str(r_err)
                        await db.commit()

                if not rendered_job:
                    item.status = "failed"
                    item.error_message = "All candidate clips failed rendering or quality validation gate"
                    await db.commit()
                    return {
                        "status": "failed",
                        "item_id": item_id,
                        "stage": "QUALITY_GATE_FAILED",
                        "error": item.error_message,
                    }

            # ---------------- Stage 8: COMPLETED & AUTO-SLOT ALLOCATION ----------------
            if rendered_job and rendered_job.status == "completed":
                try:
                    from app.modules.distribution.service import DistributionService
                    await DistributionService.allocate_daily_slots_for_renders(db, [rendered_job])
                except Exception as alloc_err:
                    logger.warning(f"Failed to auto-allocate slot for job #{rendered_job.id}: {alloc_err}")

            item.status = "completed"
            item.error_message = None
            await db.commit()

            return {
                "status": "completed",
                "item_id": item_id,
                "stage": "COMPLETED",
                "source_id": source.id,
                "source_title": source.title,
                "candidates_count": len(candidates),
                "rendered_job_id": rendered_job.id if rendered_job else None,
                "output_file": rendered_job.output_file_path if rendered_job else None,
            }

        except Exception as exc:
            logger.error(f"Autonomous pipeline error on item #{item_id}: {exc}", exc_info=True)
            item.status = "failed"
            item.error_message = str(exc)
            await db.commit()
            return {"status": "failed", "item_id": item_id, "stage": "FAILED", "error": str(exc)}

    @classmethod
    async def process_batch(
        cls,
        db: AsyncSession,
        batch_id: str,
        auto_render_top: bool = True,
    ) -> Dict[str, Any]:
        """Execute autonomous pipeline across all items in a batch with cross-source global ranking."""
        batch = await DiscoveryService.get_batch(db, batch_id)
        if not batch:
            raise ValueError(f"Batch '{batch_id}' not found")

        batch.status = "processing"
        await db.commit()

        results: List[Dict[str, Any]] = []
        completed_count = 0
        awaiting_media_count = 0
        failed_count = 0

        # For multi-item batches, perform 2-phase execution:
        # Phase 1: Ingest, resolve, verify rights, and analyze all sources without premature per-source renders.
        # Phase 2: Pool all candidates across sources, rank globally, select top up to 4, render, and allocate daily slots.
        is_multi_source = len(batch.items) > 1

        for item in batch.items:
            # Skip items already rejected during URL syntax validation or duplicate checking
            if item.status in ("rejected", "duplicate") and not item.source_id:
                results.append({"item_id": item.id, "status": item.status, "skipped": True})
                continue

            # In multi-source mode, analyze first without per-source auto-render
            item_auto_render = auto_render_top if not is_multi_source else False
            res = await cls.process_item(db, item.id, auto_render_top=item_auto_render)
            results.append(res)

            if res.get("status") in ("completed", "candidates_ready"):
                completed_count += 1
            elif res.get("status") in ("awaiting_media", "awaiting_authorized_media", "rights_pending"):
                awaiting_media_count += 1
            elif res.get("status") in ("failed", "rights_rejected"):
                failed_count += 1

        # Phase 2: Cross-Source Global Ranking & Allocation (for multi-item batches)
        if is_multi_source and auto_render_top:
            from app.core.config import settings
            from app.modules.distribution.service import DistributionService
            from app.modules.production.quality_gate import QualityControlService
            from app.modules.production.service import ProductionService
            from app.modules.selection.service import SelectionService

            # Collect sources that successfully analyzed and have candidates
            valid_source_ids = [
                it.source_id
                for it in batch.items
                if it.source_id and it.status in ("candidates_ready", "completed", "media_ready")
            ]

            if valid_source_ids:
                logger.info(
                    f"[Batch {batch_id}] Executing cross-source global candidate ranking across {len(valid_source_ids)} sources..."
                )
                approved_candidates = await SelectionService.rank_candidates_across_sources(
                    db,
                    source_ids=valid_source_ids,
                    max_total_candidates=settings.TARGET_SHORTS_PER_DAY,  # up to 4
                    min_score_threshold=40.0,
                )

                successful_renders: List[RenderJob] = []
                for cand in approved_candidates:
                    logger.info(
                        f"[Batch {batch_id}] Rendering top globally-ranked Candidate #{cand.id} (Source #{cand.source_id}, Score: {cand.overall_score})"
                    )
                    try:
                        job = await ProductionService.execute_render(db, candidate_id=cand.id)
                        if job.status == "completed" and job.output_file_path:
                            q_report = QualityControlService.inspect_media_file(job.output_file_path)
                            if q_report.is_valid:
                                successful_renders.append(job)
                                cand.status = "produced"
                            else:
                                cand.status = "rejected"
                                cand.rejection_reason = "; ".join(q_report.rejection_reasons)
                        else:
                            cand.status = "rejected"
                            cand.rejection_reason = job.error_message or "Render failed"
                        await db.commit()
                    except Exception as ren_err:
                        logger.error(f"Render failed for candidate #{cand.id}: {ren_err}")

                # Phase 3: Allocate to daily slots (09:00, 13:00, 17:00, 21:00 Asia/Kolkata)
                if successful_renders:
                    try:
                        schedules = await DistributionService.allocate_daily_slots_for_renders(
                            db, successful_renders
                        )
                        logger.info(
                            f"[Batch {batch_id}] Successfully scheduled {len(schedules)} Shorts across daily slots."
                        )
                    except Exception as alloc_err:
                        logger.error(f"[Batch {batch_id}] Slot allocation error: {alloc_err}")

                # Update batch items to completed if their source was part of the successful pipeline
                for it in batch.items:
                    if it.source_id in valid_source_ids and it.status == "candidates_ready":
                        it.status = "completed"
                await db.commit()

        # Re-evaluate batch overall status
        if completed_count == len(batch.items):
            batch.status = "completed"
        elif completed_count > 0 or awaiting_media_count > 0:
            batch.status = "partially_completed"
        elif failed_count > 0:
            batch.status = "failed"
        else:
            batch.status = "completed"

        await db.commit()
        await db.refresh(batch)

        logger.info(
            f"Autonomous batch {batch_id} execution finished: "
            f"{completed_count} completed, {awaiting_media_count} awaiting media, {failed_count} failed."
        )

        return {
            "batch_id": batch_id,
            "status": batch.status,
            "total_items": len(batch.items),
            "completed": completed_count,
            "awaiting_media": awaiting_media_count,
            "failed": failed_count,
            "results": results,
        }

    @classmethod
    async def list_outputs(
        cls,
        db: AsyncSession,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        """Retrieve unified list of completed render outputs with rich context for the Outputs Studio."""
        # Clean up any phantom files first
        await ProductionService.quarantine_orphaned_jobs(db)

        stmt = (
            select(RenderJob)
            .options(
                selectinload(RenderJob.candidate_id),  # handled via candidate
            )
            .order_by(RenderJob.created_at.desc())
            .limit(limit)
        )
        jobs = await ProductionService.list_jobs(db, limit=limit)

        outputs: List[Dict[str, Any]] = []
        for job in jobs:
            candidate = await db.get(CandidateClip, job.candidate_id)
            source = await db.get(VideoSource, job.source_id)

            file_exists = False
            file_size_mb = 0.0
            if job.output_file_path:
                p = Path(job.output_file_path)
                if not p.is_absolute():
                    p = Path(os.getcwd()) / p
                if p.exists() and p.is_file():
                    file_exists = True
                    file_size_mb = round(p.stat().st_size / (1024 * 1024), 2)

            outputs.append(
                {
                    "job_id": job.id,
                    "candidate_id": job.candidate_id,
                    "source_id": job.source_id,
                    "status": job.status,
                    "progress_pct": job.progress_pct,
                    "resolution": job.resolution,
                    "layout_style": job.layout_style,
                    "format_aspect": job.format_aspect,
                    "has_burned_subtitles": job.has_burned_subtitles,
                    "is_synthetic": job.is_synthetic,
                    "created_at": job.created_at,
                    "output_file_path": job.output_file_path,
                    "file_exists": file_exists,
                    "file_size_mb": file_size_mb,
                    "source_title": source.title if source else f"Source #{job.source_id}",
                    "source_url": source.source_url if source else "",
                    "video_id": source.video_id if source else "",
                    "clip_title": candidate.title_suggestion if candidate else f"Short #{job.id}",
                    "duration_seconds": candidate.duration_seconds if candidate else 0.0,
                    "overall_score": candidate.overall_score if candidate else 0.0,
                    "hook_score": candidate.hook_score if candidate else 0.0,
                    "retention_score": candidate.retention_score if candidate else 0.0,
                    "context_score": candidate.context_score if candidate else 0.0,
                    "audio_score": candidate.audio_score if candidate else 0.0,
                    "approval_status": candidate.status if candidate else "unknown",
                    "error_message": job.error_message,
                }
            )

        return outputs
