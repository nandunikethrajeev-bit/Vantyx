"""VANTYX Video Production & Rendering Engine.

Generates 9:16 vertical YouTube Shorts from selected candidate clips using FFmpeg.
Applies blurred background side-fill or center crop, EBU R128 audio normalization,
and thumbnail extraction.
"""

import os
import subprocess
import time
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Dict, List, Optional
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import logger
from app.db.models.intelligence import VideoScene
from app.db.models.production import RenderJob
from app.db.models.selection import CandidateClip
from app.db.models.source import VideoSource
from app.modules.production.hd_rendering_engine import (
    DEFAULT_LANCZOS_FLAGS,
    DEFAULT_SHARPEN_FILTER,
    HDRenderConfig,
    HDRenderResult,
    HDRenderingEngine,
)
from app.modules.production.quality_gate import QualityControlService, QualityValidationError
from app.schemas.production import RenderSettingsInput


class ProductionServiceInterface(ABC):
    """Abstract interface defining the video production domain boundary."""

    @abstractmethod
    async def render_short(self, segment_id: str, options: Dict[str, Any]) -> Dict[str, Any]:
        """Trigger render task for a vertical short video."""
        pass


class ProductionService(ProductionServiceInterface):
    """Production service implementing vertical video synthesis and audio processing."""

    def __init__(self) -> None:
        self.is_active = False

    async def render_short(self, segment_id: str, options: Dict[str, Any]) -> Dict[str, Any]:
        """Legacy interface helper."""
        return {
            "segment_id": segment_id,
            "status": "idle",
            "output_path": None,
        }

    # ---------------- Vertical Synthesis Filtergraphs ----------------

    @staticmethod
    def build_video_filtergraph(
        layout_style: str = "blurred_backdrop",
        src_width: Optional[int] = None,
        src_height: Optional[int] = None,
        target_width: Optional[int] = None,
        target_height: Optional[int] = None,
        crop_x_offset_pct: float = 0.5,
    ) -> str:
        """Construct universal aspect-ratio agnostic video filtergraph for 9:16 vertical framing.
        
        Seamlessly delegates to HDRenderingEngine with Lanczos scaling, sharpening, and square pixels.
        """
        tw = target_width or 1080 if (target_width is None and target_height is None) else (target_width or 1440)
        th = target_height or 1920 if (target_width is None and target_height is None) else (target_height or 2560)
        return HDRenderingEngine.build_video_filtergraph(
            layout_style=layout_style,
            target_width=tw,
            target_height=th,
            src_width=src_width,
            src_height=src_height,
            crop_x_offset_pct=crop_x_offset_pct,
            lanczos_flags=settings.RENDER_LANCZOS_FLAGS,
            sharpen_filter=settings.RENDER_SHARPEN_FILTER,
        )

    # ---------------- Core Render Execution ----------------

    @classmethod
    async def execute_render(
        cls,
        db: AsyncSession,
        candidate_id: int,
        render_settings: Optional[RenderSettingsInput] = None,
    ) -> RenderJob:
        """Execute single-pass HD render workflow for a candidate clip."""
        config = render_settings or RenderSettingsInput()

        # 1. Fetch Candidate and Source
        candidate = await db.get(CandidateClip, candidate_id)
        if not candidate:
            raise ValueError(f"Candidate clip ID {candidate_id} not found")

        source = await db.get(VideoSource, candidate.source_id)
        if not source:
            raise ValueError(f"Source video ID {candidate.source_id} not found")

        # Parse target resolution dimensions
        target_w, target_h = HDRenderingEngine.parse_resolution(config.resolution)

        # 2. Prepare Storage Directories
        export_dir = Path(settings.EXPORT_DIR).resolve()
        export_dir.mkdir(parents=True, exist_ok=True)

        timestamp_str = int(time.time())
        output_filename = f"vantyx_short_{candidate_id}_{timestamp_str}.mp4"
        thumb_filename = f"vantyx_thumb_{candidate_id}_{timestamp_str}.jpg"
        output_path = export_dir / output_filename
        thumb_path = export_dir / thumb_filename

        # 3. Check Local Source or Attempt Authorized yt-dlp Acquisition
        local_file = source.local_video_path
        has_local_file = bool(local_file and os.path.exists(local_file))

        if not has_local_file and not source.is_synthetic:
            try:
                from app.modules.media_resolution.yt_dlp_acquisition import YtDlpAcquisitionService
                acquired_path = await YtDlpAcquisitionService.acquire_source_media(
                    db=db,
                    source=source,
                    start_time=candidate.start_time,
                    end_time=candidate.end_time,
                    force_range_download=False,
                )
                if acquired_path and os.path.exists(acquired_path):
                    local_file = acquired_path
                    has_local_file = True
            except Exception as acq_err:
                logger.debug(f"Media acquisition note for source {source.id}: {acq_err}")

        # 4. Create RenderJob Tracking Record
        job = RenderJob(
            candidate_id=candidate_id,
            source_id=source.id,
            status="rendering",
            progress_pct=15.0,
            resolution=f"{target_w}x{target_h}",
            format_aspect="9:16",
            layout_style=config.layout_style,
            has_burned_subtitles=config.has_burned_subtitles,
            is_synthetic=bool(source.is_synthetic) or (not has_local_file),
        )
        db.add(job)
        await db.commit()
        await db.refresh(job)

        ffmpeg_exe = settings.get_ffmpeg_executable()

        try:
            # 5. Build HD Render Config Profile
            hd_config = HDRenderConfig(
                resolution=f"{target_w}x{target_h}",
                layout_style=config.layout_style,
                crop_x_offset_pct=getattr(config, "crop_x_offset_pct", 0.5),
                encoder=getattr(config, "encoder", settings.RENDER_ENCODER),
                preset=getattr(config, "preset", settings.RENDER_PRESET),
                crf=getattr(config, "crf", settings.RENDER_CRF),
                tune=settings.RENDER_TUNE,
                max_rate=settings.RENDER_MAXRATE,
                buf_size=settings.RENDER_BUFSIZE,
                lanczos_flags=settings.RENDER_LANCZOS_FLAGS,
                sharpen_filter=settings.RENDER_SHARPEN_FILTER,
                normalize_audio=config.normalize_audio,
                audio_bitrate=settings.RENDER_AUDIO_BITRATE,
                audio_samplerate=settings.RENDER_AUDIO_SAMPLERATE,
                loudnorm_i=settings.RENDER_AUDIO_LUFS,
                loudnorm_tp=settings.RENDER_AUDIO_TRUE_PEAK,
                has_burned_subtitles=config.has_burned_subtitles,
            )

            # 6. Execute Single-Pass HD Render
            logger.info(f"Starting single-pass HD render job {job.id} for candidate {candidate_id} at {target_w}x{target_h}")
            render_res = HDRenderingEngine.execute_render(
                input_path=str(local_file) if has_local_file else "",
                output_path=str(output_path),
                start_time=candidate.start_time,
                end_time=candidate.end_time,
                config=hd_config,
                src_width=getattr(source, "width", None),
                src_height=getattr(source, "height", None),
                is_synthetic=job.is_synthetic,
                timeout_seconds=300,
            )

            if not render_res.is_success:
                raise RuntimeError(render_res.error_message or "HD Rendering failed")

            # 7. Extract High-Quality Thumbnail Frame
            thumb_cmd = [
                ffmpeg_exe, "-y",
                "-ss", "0.5",
                "-i", str(output_path),
                "-vframes", "1",
                "-q:v", "2",
                str(thumb_path),
            ]
            subprocess.run(thumb_cmd, capture_output=True, text=True, timeout=15)

            # 8. Strict Quality Gate Inspection
            qc_report = QualityControlService.inspect_media_file(str(output_path))
            if not qc_report.is_valid:
                reasons = "; ".join(qc_report.rejection_reasons)
                raise QualityValidationError(f"Rendered Short failed quality gate: {reasons}")

            # 9. Mark Job Completed & Candidate Produced
            job.status = "completed"
            job.progress_pct = 100.0
            job.output_file_path = str(output_path)
            if thumb_path.exists() and thumb_path.stat().st_size > 0:
                job.thumbnail_path = str(thumb_path)

            # 10. Upload Artifacts to Persistent Storage (R2 / S3) if configured
            try:
                from app.modules.storage.persistent_storage import PersistentStorageService
                s_key, s_url, thumb_key = await PersistentStorageService.upload_render_artifacts(
                    render_job=job,
                    mp4_path=str(output_path),
                    thumb_path=str(thumb_path) if thumb_path.exists() else None,
                )
                if s_key:
                    job.storage_key = s_key
                    job.storage_url = s_url
                    job.thumbnail_storage_key = thumb_key
            except Exception as storage_exc:
                logger.warning(f"[Production] Persistent storage upload note: {storage_exc}")

            candidate.status = "produced"
            await db.commit()
            await db.refresh(job)

            logger.info(
                f"HD Render job {job.id} finished successfully: {output_path.name} "
                f"({target_w}x{target_h}, {render_res.render_time_seconds}s)"
            )
            return job

        except Exception as exc:
            logger.error(f"Render job {job.id} failed: {exc}")
            job.status = "failed"
            job.error_message = str(exc)
            await db.commit()
            await db.refresh(job)
            raise
            job.error_message = str(exc)
            await db.commit()
            await db.refresh(job)
            return job

    # ---------------- Query Helpers & Integrity ----------------

    @classmethod
    async def quarantine_orphaned_jobs(cls, db: AsyncSession) -> int:
        """Scan completed jobs and mark any with missing or empty media files as failed.
        
        Prevents ghost records where previous tests or manual file deletions leave
        completed jobs in the DB with non-existent files.
        """
        stmt = select(RenderJob).where(RenderJob.status == "completed")
        result = await db.execute(stmt)
        completed_jobs = list(result.scalars().all())
        quarantined_count = 0

        for job in completed_jobs:
            is_corrupt = False
            if not job.output_file_path:
                is_corrupt = True
            else:
                p = Path(job.output_file_path)
                if not p.is_absolute():
                    p = Path(os.getcwd()) / p
                if not p.exists() or p.stat().st_size < 1024:
                    is_corrupt = True

            if is_corrupt:
                job.status = "failed"
                job.error_message = "Rendered media file is missing on disk or corrupted (quarantined)"
                db.add(job)
                quarantined_count += 1

        if quarantined_count > 0:
            await db.commit()
            logger.info(f"Quarantined {quarantined_count} orphaned/missing render jobs.")
        return quarantined_count

    @classmethod
    async def list_jobs(
        cls,
        db: AsyncSession,
        status: Optional[str] = None,
        limit: int = 50,
    ) -> List[RenderJob]:
        """List render jobs ordered by creation date descending with integrity verification."""
        await cls.quarantine_orphaned_jobs(db)
        stmt = select(RenderJob).order_by(RenderJob.created_at.desc()).limit(limit)
        if status:
            stmt = stmt.where(RenderJob.status == status)
        result = await db.execute(stmt)
        return list(result.scalars().all())

    @staticmethod
    async def get_job(db: AsyncSession, job_id: int) -> Optional[RenderJob]:
        """Retrieve render job by ID."""
        return await db.get(RenderJob, job_id)

    @classmethod
    async def cleanup_expired_storage(
        cls,
        max_age_days: int = 30,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """Purge rendered video and thumbnail exports older than max_age_days.
        
        Preserves active render jobs and raw downloaded source assets.
        """
        export_dir = Path(settings.EXPORT_DIR).resolve()
        if not export_dir.exists():
            return {"deleted_files": 0, "freed_bytes": 0, "freed_mb": 0.0}

        cutoff_time = time.time() - (max_age_days * 86400)
        deleted_count = 0
        freed_bytes = 0

        for file_path in export_dir.iterdir():
            if file_path.is_file() and file_path.suffix.lower() in (".mp4", ".jpg", ".png"):
                try:
                    stat = file_path.stat()
                    if stat.st_mtime < cutoff_time:
                        file_size = stat.st_size
                        if not dry_run:
                            file_path.unlink()
                        deleted_count += 1
                        freed_bytes += file_size
                except Exception as exc:
                    logger.warning(f"Error inspecting or removing storage file {file_path}: {exc}")

        freed_mb = round(freed_bytes / (1024 * 1024), 2)
        logger.info(
            f"Storage cleanup completed: {deleted_count} files ({freed_mb} MB) "
            f"{'identified (dry run)' if dry_run else 'deleted'}."
        )
        return {
            "deleted_files": deleted_count,
            "freed_bytes": freed_bytes,
            "freed_mb": freed_mb,
            "cutoff_days": max_age_days,
            "dry_run": dry_run,
        }
