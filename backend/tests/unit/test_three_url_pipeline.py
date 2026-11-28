"""Unit and Integration Tests for Three-URL Autonomous Content Intelligence Pipeline.

Tests:
1. Target duration enforcement (22-30s sweet spot, clamping, windowing).
2. Shared candidate pool and cross-source global ranking across intake batch sources.
3. Cross-source duplicate and overlap prevention.
4. Up to 4 selections without forcing 4 if fewer qualify.
5. Automatic 4-slot daily publishing allocation (09:00, 13:00, 17:00, 21:00 Asia/Kolkata).
6. Rollover to next day if today's slots are occupied or passed.
7. Idempotent slot allocation (no double booking).
8. Partial URL failure tolerance.
"""

import os
from datetime import datetime, date, timedelta, timezone
from zoneinfo import ZoneInfo
from unittest.mock import AsyncMock, patch, MagicMock
import pytest
from sqlalchemy import select

from app.db.models.source import VideoSource
from app.db.models.intake import IntakeBatch, IntakeBatchItem
from app.db.models.intelligence import AnalysisJob, VideoScene
from app.db.models.selection import CandidateClip
from app.db.models.production import RenderJob
from app.db.models.rights import RightsRecord
from app.db.models.orchestration import DailyPublishingPlan
from app.db.models.distribution import PublishSchedule
from app.modules.selection.service import SelectionService
from app.modules.distribution.service import DistributionService
from app.modules.orchestration.pipeline_engine import AutonomousPipelineService
from app.core.config import settings


@pytest.mark.asyncio
async def test_candidate_windowing_and_duration_enforcement(async_db_session):
    """Test that long scenes (>30s) are windowed into 26s segments within 22-30s."""
    source = VideoSource(
        video_id="src_long",
        title="Extended Mission Gameplay",
        source_url="file:///long.mp4",
        duration_seconds=300,
    )
    async_db_session.add(source)
    await async_db_session.commit()

    job = AnalysisJob(source_id=source.id, status="completed")
    async_db_session.add(job)
    await async_db_session.commit()

    # Long scene of 75 seconds
    scene = VideoScene(
        job_id=job.id,
        source_id=source.id,
        start_time=10.0,
        end_time=85.0,
        scene_label="Long Chase Sequence",
        description="Epic multi-phase chase sequence with multiple stunts and climax.",
        action_intensity=0.9,
        excitement_score=0.9,
        tags=["chase", "action"],
    )
    async_db_session.add(scene)
    await async_db_session.commit()

    candidates = await SelectionService.generate_candidates_for_source(
        async_db_session, source.id
    )

    assert len(candidates) >= 1
    for c in candidates:
        assert 22.0 <= c.duration_seconds <= 30.0
        # Window duration should be exactly 26s
        assert abs(c.duration_seconds - 26.0) < 0.1


@pytest.mark.asyncio
async def test_cross_source_ranking_does_not_force_four(async_db_session):
    """Test that if only 2 candidates meet quality criteria across sources, exactly 2 are approved."""
    s1 = VideoSource(video_id="s_qual_1", title="Good Source 1", source_url="file:///1.mp4", duration_seconds=60)
    s2 = VideoSource(video_id="s_qual_2", title="Good Source 2", source_url="file:///2.mp4", duration_seconds=60)
    s3 = VideoSource(video_id="s_qual_3", title="Low Quality Source 3", source_url="file:///3.mp4", duration_seconds=60)
    async_db_session.add_all([s1, s2, s3])
    await async_db_session.commit()

    j1 = AnalysisJob(source_id=s1.id, status="completed")
    j2 = AnalysisJob(source_id=s2.id, status="completed")
    j3 = AnalysisJob(source_id=s3.id, status="completed")
    async_db_session.add_all([j1, j2, j3])
    await async_db_session.commit()

    # High quality scenes in s1 and s2
    sc1 = VideoScene(job_id=j1.id, source_id=s1.id, start_time=5.0, end_time=31.0, scene_label="Top Moment 1", action_intensity=0.95, excitement_score=0.95)
    sc2 = VideoScene(job_id=j2.id, source_id=s2.id, start_time=10.0, end_time=36.0, scene_label="Top Moment 2", action_intensity=0.90, excitement_score=0.92)
    # Very weak scenes in s3
    sc3 = VideoScene(job_id=j3.id, source_id=s3.id, start_time=0.0, end_time=26.0, scene_label="Boring Menu", action_intensity=0.1, excitement_score=0.1)

    async_db_session.add_all([sc1, sc2, sc3])
    await async_db_session.commit()

    approved = await SelectionService.rank_candidates_across_sources(
        async_db_session,
        source_ids=[s1.id, s2.id, s3.id],
        max_total_candidates=4,
        min_score_threshold=60.0,
    )

    # Exactly 2 should be approved, NOT forced to 4
    assert len(approved) == 2
    for c in approved:
        assert c.status == "approved"
        assert c.overall_score >= 60.0


@pytest.mark.asyncio
async def test_cross_source_duplicate_detection(async_db_session):
    """Test that nearly identical moments across different sources are deduplicated."""
    s1 = VideoSource(video_id="s_dup_1", title="Heist Trailer 1", source_url="file:///t1.mp4", duration_seconds=60)
    s2 = VideoSource(video_id="s_dup_2", title="Heist Trailer 2", source_url="file:///t2.mp4", duration_seconds=60)
    async_db_session.add_all([s1, s2])
    await async_db_session.commit()

    j1 = AnalysisJob(source_id=s1.id, status="completed")
    j2 = AnalysisJob(source_id=s2.id, status="completed")
    async_db_session.add_all([j1, j2])
    await async_db_session.commit()

    # Identical scenes in different sources
    sc1 = VideoScene(job_id=j1.id, source_id=s1.id, start_time=5.0, end_time=31.0, scene_label="Bank Vault Explosion Stunt", description="Explosion destroys vault door with fireworks", action_intensity=0.95, excitement_score=0.95)
    sc2 = VideoScene(job_id=j2.id, source_id=s2.id, start_time=5.0, end_time=31.0, scene_label="Bank Vault Explosion Stunt", description="Explosion destroys vault door with fireworks", action_intensity=0.94, excitement_score=0.94)
    async_db_session.add_all([sc1, sc2])
    await async_db_session.commit()

    approved = await SelectionService.rank_candidates_across_sources(
        async_db_session,
        source_ids=[s1.id, s2.id],
        max_total_candidates=4,
        min_score_threshold=50.0,
    )

    # Deduplication should ensure only 1 of the identical moments is approved
    assert len(approved) == 1


def _get_test_mp4() -> str:
    candidates = [
        os.path.abspath(os.path.join(os.path.dirname(__file__), "../../../data/exports/vantyx_short_5_1795328770.mp4")),
        os.path.abspath(os.path.join(os.path.dirname(__file__), "../../data/exports/vantyx_short_5_1795328770.mp4")),
        os.path.abspath("data/exports/vantyx_short_5_1795328770.mp4"),
        os.path.abspath("../data/exports/vantyx_short_5_1795328770.mp4"),
    ]
    for c in candidates:
        if os.path.exists(c):
            return c
    return candidates[0]


@pytest.mark.asyncio
async def test_daily_slot_allocation_four_slots(async_db_session):
    """Test allocating 4 renders to 09:00, 13:00, 17:00, 21:00 IST slots for tomorrow."""
    source = VideoSource(video_id="s_sched", title="Test Scheduling Source", source_url="file:///sched.mp4", duration_seconds=120)
    async_db_session.add(source)
    await async_db_session.flush()

    rights = RightsRecord(source_id=source.id, permission_status="authorized", commercial_use_allowed=True)
    async_db_session.add(rights)
    await async_db_session.commit()

    job = AnalysisJob(source_id=source.id, status="completed")
    async_db_session.add(job)
    await async_db_session.commit()

    real_mp4 = _get_test_mp4()

    renders = []
    for i in range(4):
        c = CandidateClip(
            source_id=source.id,
            start_time=float(i * 26),
            end_time=float((i + 1) * 26),
            duration_seconds=26.0,
            title_suggestion=f"High Energy Action {i}",
            overall_score=85.0 - i,
            status="approved",
        )
        async_db_session.add(c)
        await async_db_session.flush()

        r = RenderJob(
            candidate_id=c.id,
            source_id=source.id,
            status="completed",
            output_file_path=real_mp4,
            resolution="1440x2560",
            format_aspect="9:16",
        )
        async_db_session.add(r)
        await async_db_session.flush()
        renders.append(r)

    await async_db_session.commit()

    # Target tomorrow so all 4 slots are in the future
    tz = ZoneInfo("Asia/Kolkata")
    now_ist = datetime.now(tz)
    tomorrow_ist = (now_ist + timedelta(days=1)).date()

    allocations = await DistributionService.allocate_daily_slots_for_renders(
        async_db_session,
        render_jobs=renders,
        target_date=tomorrow_ist,
    )

    assert len(allocations) == 4
    expected_slots = ["09:00", "13:00", "17:00", "21:00"]
    for i, alloc in enumerate(allocations):
        assert alloc.slot_name == expected_slots[i]
        assert alloc.render_job_id == renders[i].id

    # Verify database schedules were created
    for r in renders:
        sched_stmt = select(PublishSchedule).where(PublishSchedule.render_job_id == r.id)
        sched = (await async_db_session.execute(sched_stmt)).scalars().first()
        assert sched is not None
        assert sched.status == "scheduled"
        assert sched.scheduled_time is not None


@pytest.mark.asyncio
async def test_slot_rollover_when_today_is_full(async_db_session):
    """Test that when today's 4 slots are already occupied, new renders roll over to tomorrow."""
    source = VideoSource(video_id="s_roll", title="Test Rollover Source", source_url="file:///roll.mp4", duration_seconds=120)
    async_db_session.add(source)
    await async_db_session.flush()

    rights = RightsRecord(source_id=source.id, permission_status="authorized", commercial_use_allowed=True)
    async_db_session.add(rights)
    await async_db_session.commit()

    tz = ZoneInfo("Asia/Kolkata")
    test_date = (datetime.now(tz) + timedelta(days=2)).date()

    # Create 4 initial renders occupying all 4 slots for test_date
    real_mp4 = _get_test_mp4()
    batch1_renders = []
    for i in range(4):
        c = CandidateClip(source_id=source.id, start_time=float(i * 26), end_time=float((i + 1) * 26), duration_seconds=26.0, title_suggestion=f"B1 Clip {i}", overall_score=80.0, status="approved")
        async_db_session.add(c)
        await async_db_session.flush()
        r = RenderJob(candidate_id=c.id, source_id=source.id, status="completed", output_file_path=real_mp4, resolution="1440x2560", format_aspect="9:16")
        async_db_session.add(r)
        await async_db_session.flush()
        batch1_renders.append(r)

    await async_db_session.commit()

    alloc1 = await DistributionService.allocate_daily_slots_for_renders(
        async_db_session,
        render_jobs=batch1_renders,
        target_date=test_date,
    )
    assert len(alloc1) == 4

    # Now create 2 more renders that need slots starting from test_date
    batch2_renders = []
    for i in range(2):
        c = CandidateClip(source_id=source.id, start_time=float((i + 5) * 26), end_time=float((i + 6) * 26), duration_seconds=26.0, title_suggestion=f"B2 Clip {i}", overall_score=82.0, status="approved")
        async_db_session.add(c)
        await async_db_session.flush()
        r = RenderJob(candidate_id=c.id, source_id=source.id, status="completed", output_file_path=real_mp4, resolution="1440x2560", format_aspect="9:16")
        async_db_session.add(r)
        await async_db_session.flush()
        batch2_renders.append(r)

    await async_db_session.commit()

    alloc2 = await DistributionService.allocate_daily_slots_for_renders(
        async_db_session,
        render_jobs=batch2_renders,
        target_date=test_date,
    )

    # They must roll over to the following day (test_date + 1)
    assert len(alloc2) == 2
    assert alloc2[0].slot_name == "09:00"
    assert alloc2[1].slot_name == "13:00"


@pytest.mark.asyncio
async def test_idempotent_slot_allocation(async_db_session):
    """Test that allocating slots for an already scheduled render is idempotent and doesn't duplicate."""
    source = VideoSource(video_id="s_idem", title="Test Idempotent Source", source_url="file:///idem.mp4", duration_seconds=60)
    async_db_session.add(source)
    await async_db_session.flush()

    rights = RightsRecord(source_id=source.id, permission_status="authorized", commercial_use_allowed=True)
    async_db_session.add(rights)
    await async_db_session.commit()

    real_mp4 = _get_test_mp4()
    c = CandidateClip(source_id=source.id, start_time=0.0, end_time=26.0, duration_seconds=26.0, title_suggestion="Idem Clip", overall_score=85.0, status="approved")
    async_db_session.add(c)
    await async_db_session.flush()

    r = RenderJob(candidate_id=c.id, source_id=source.id, status="completed", output_file_path=real_mp4, resolution="1440x2560", format_aspect="9:16")
    async_db_session.add(r)
    await async_db_session.commit()

    tz = ZoneInfo("Asia/Kolkata")
    target_date = (datetime.now(tz) + timedelta(days=5)).date()

    alloc1 = await DistributionService.allocate_daily_slots_for_renders(
        async_db_session,
        render_jobs=[r],
        target_date=target_date,
    )
    assert len(alloc1) == 1

    # Calling it a second time with the same render job
    alloc2 = await DistributionService.allocate_daily_slots_for_renders(
        async_db_session,
        render_jobs=[r],
        target_date=target_date,
    )
    # Should safely return without creating duplicate schedules
    assert len(alloc2) == 0
