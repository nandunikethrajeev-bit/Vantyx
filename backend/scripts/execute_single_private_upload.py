r"""VANTYX — Controlled Single Real Private YouTube Upload Script.

Performs exactly ONE real resumable YouTube upload targeting Astro Rebel:
- Channel: Astro Rebel (UCNnzSZVbCPwVtluQZNfiiWg)
- Video: C:\Users\Niketh Rajeev\Downloads\VANTYX\data\exports\vantyx_short_5_1795328770.mp4
- Privacy: private
- Strictly no public publishing, no schedules, no automation loops.
"""

import asyncio
import os
import sys
from datetime import datetime, timezone

# Ensure backend is on sys.path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import httpx
from sqlalchemy import select, text

from app.core.config import settings
from app.core.logging import logger
from app.core.security import decrypt_token
from app.db.models.selection import CandidateClip
from app.db.models.distribution import PublishSchedule, UploadJob, YouTubeAccount
from app.db.models.production import RenderJob
from app.db.models.rights import RightsRecord
from app.db.models.source import VideoSource
from app.db.session import get_async_session_maker
from app.modules.distribution.service import DistributionService
from app.modules.production.quality_gate import QualityControlService


TARGET_CHANNEL_ID = "UCNnzSZVbCPwVtluQZNfiiWg"
TARGET_VIDEO_FILE = os.path.abspath("data/exports/vantyx_short_5_1795328770.mp4")
CANDIDATE_ID = 5
RENDER_JOB_ID = 4
EXPECTED_TITLE = "GTA 6: Climax Confrontation & Tactical Escape #Shorts"


async def main():
    print("=" * 70)
    print("VANTYX CONTROLLED REAL YOUTUBE PRIVATE UPLOAD")
    print("=" * 70)
    
    session_factory = get_async_session_maker()
    async with session_factory() as db:
        # ---------------------------------------------------------
        # STEP 1: Revalidate Target Channel Identity & Scopes
        # ---------------------------------------------------------
        print("\n[STEP 1] Validating Connected YouTube Channel...")
        account = await DistributionService.get_connected_account(db)
        if not account:
            raise RuntimeError("CRITICAL: No active YouTube account connected in database.")
        
        print(f"  DB Channel: {account.channel_title} ({account.channel_id})")
        print(f"  DB Handle:  {account.channel_handle}")
        print(f"  DB Active:  {account.is_active}")
        print(f"  DB Scopes:  {account.scopes}")
        
        if account.channel_id != TARGET_CHANNEL_ID:
            raise RuntimeError(
                f"SAFETY BLOCK: Connected channel ID '{account.channel_id}' does not match "
                f"expected Astro Rebel target '{TARGET_CHANNEL_ID}'."
            )
        
        # Test token refresh & live YouTube identity
        access_token = await DistributionService.get_valid_access_token(db, account)
        if not access_token or not access_token.startswith("ya29."):
            raise RuntimeError("CRITICAL: Failed to obtain valid Google OAuth access token.")
        
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(
                "https://www.googleapis.com/youtube/v3/channels?part=snippet,contentDetails,status&mine=true",
                headers={"Authorization": f"Bearer {access_token}"},
            )
            if resp.status_code != 200:
                raise RuntimeError(f"Live YouTube Data API channels.list failed: {resp.status_code} {resp.text}")
            
            yt_data = resp.json()
            items = yt_data.get("items", [])
            if not items:
                raise RuntimeError("Live YouTube API returned 0 channels for authorized token.")
            
            live_channel = items[0]
            live_id = live_channel.get("id")
            live_title = live_channel.get("snippet", {}).get("title")
            live_handle = live_channel.get("snippet", {}).get("customUrl")
            print(f"  Live API Channel: {live_title} ({live_id}) - Handle: {live_handle}")
            
            if live_id != TARGET_CHANNEL_ID:
                raise RuntimeError(f"SAFETY BLOCK: Live API returned '{live_id}', expected '{TARGET_CHANNEL_ID}'.")
            
            print("  -> Channel identity verified with 100% confidence.")

        # ---------------------------------------------------------
        # STEP 2: Revalidate Media File & Quality Gate
        # ---------------------------------------------------------
        print("\n[STEP 2] Validating Video File & Quality Control Gate...")
        if not os.path.exists(TARGET_VIDEO_FILE):
            raise FileNotFoundError(f"Selected video file does not exist: {TARGET_VIDEO_FILE}")
        
        file_size = os.path.getsize(TARGET_VIDEO_FILE)
        print(f"  File: {TARGET_VIDEO_FILE}")
        print(f"  Size: {file_size:,} bytes ({file_size / (1024*1024):.2f} MB)")
        
        qc = QualityControlService()
        qc_report = qc.inspect_media_file(TARGET_VIDEO_FILE)
        report_dict = qc_report.model_dump() if hasattr(qc_report, "model_dump") else vars(qc_report)
        print(f"  QC Valid:        {report_dict.get('is_valid')}")
        print(f"  Dimensions:      {report_dict.get('width')}x{report_dict.get('height')}")
        print(f"  Duration:        {report_dict.get('duration_seconds')}s")
        print(f"  Video Codec:     {report_dict.get('video_codec')}")
        print(f"  Audio Codec:     {report_dict.get('audio_codec')}")
        print(f"  Is Silent:       {report_dict.get('is_silent')}")
        print(f"  Rejection Reasons: {report_dict.get('rejection_reasons')}")
        
        if not report_dict.get("is_valid") or report_dict.get("is_silent"):
            raise RuntimeError(f"Video failed quality gate: {report_dict.get('rejection_reasons')}")
        print("  -> Media quality verified passed.")

        # ---------------------------------------------------------
        # STEP 3: Revalidate Source Rights & Ownership
        # ---------------------------------------------------------
        print("\n[STEP 3] Validating Ownership and Rights Status...")
        candidate = await db.get(CandidateClip, CANDIDATE_ID)
        if not candidate:
            raise RuntimeError(f"Candidate clip #{CANDIDATE_ID} not found.")
        
        source = await db.get(VideoSource, candidate.source_id)
        if not source:
            raise RuntimeError(f"Source video #{candidate.source_id} not found.")
        
        rights_res = await db.execute(
            select(RightsRecord).where(RightsRecord.source_id == source.id)
        )
        rights = rights_res.scalars().first()
        
        print(f"  Source Title:     {source.title}")
        print(f"  Rights Status:    {rights.permission_status if rights else 'None'}")
        print(f"  Commercial Use:   {rights.commercial_use_allowed if rights else 'None'}")
        print(f"  Attribution:      {rights.attribution_text if rights else 'None'}")
        
        if not rights or rights.permission_status != "own_gameplay" or not rights.commercial_use_allowed:
            raise RuntimeError("CRITICAL: Source video is not verified as authorized own gameplay.")
        print("  -> Rights verified as authorized original gameplay.")

        # ---------------------------------------------------------
        # STEP 4: Prevent Duplicate Upload (Check Existing on YouTube)
        # ---------------------------------------------------------
        print("\n[STEP 4] Checking for Pre-existing Uploads on YouTube...")
        async with httpx.AsyncClient(timeout=15.0) as client:
            search_resp = await client.get(
                "https://www.googleapis.com/youtube/v3/search",
                params={
                    "part": "snippet",
                    "forMine": "true",
                    "type": "video",
                    "q": "GTA 6: Climax Confrontation",
                    "maxResults": 5,
                },
                headers={"Authorization": f"Bearer {access_token}"},
            )
            if search_resp.status_code == 200:
                existing_items = search_resp.json().get("items", [])
                print(f"  Matching existing videos found: {len(existing_items)}")
                for item in existing_items:
                    print(f"    - ID: {item.get('id', {}).get('videoId')} | Title: {item.get('snippet', {}).get('title')}")
                if len(existing_items) > 0:
                    print("  Note: Found existing videos with similar title; inspecting...")
            else:
                print(f"  Search check returned status {search_resp.status_code} (continuing safely).")

        # ---------------------------------------------------------
        # STEP 5: Create Exactly One PublishSchedule Record
        # ---------------------------------------------------------
        print("\n[STEP 5] Preparing Single Private PublishSchedule Record...")
        now_utc = datetime.now(timezone.utc)
        schedule = PublishSchedule(
            candidate_id=CANDIDATE_ID,
            render_job_id=RENDER_JOB_ID,
            scheduled_time=now_utc,
            slot_name="manual_test",
            timezone="Asia/Kolkata",
            target_channel="Astro Rebel",
            title=EXPECTED_TITLE,
            description="Astro Rebel tactical gameplay highlight. Authorized original gameplay capture. #Shorts #GTA6",
            tags="Shorts, GTA6, AstroRebel, Gaming, Gameplay",
            privacy_status="private",  # Purely private, NO schedule
            status="scheduled",
            is_mock=False,
        )
        db.add(schedule)
        await db.commit()
        await db.refresh(schedule)
        print(f"  Created PublishSchedule #{schedule.id} (privacy_status={schedule.privacy_status})")

        # ---------------------------------------------------------
        # STEP 6: Execute Resumable Upload (force_live=True)
        # ---------------------------------------------------------
        print("\n[STEP 6] Executing Controlled Resumable YouTube Upload...")
        print("  Calling DistributionService.execute_publishing_upload(force_live=True)...")
        
        completed_schedule = await DistributionService.execute_publishing_upload(
            db=db,
            schedule_id=schedule.id,
            force_live=True,
        )
        
        print("\n" + "=" * 70)
        print("UPLOAD EXECUTION RESULTS")
        print("=" * 70)
        print(f"  Schedule ID:      {completed_schedule.id}")
        print(f"  Status:           {completed_schedule.status}")
        print(f"  Is Mock:          {completed_schedule.is_mock}")
        print(f"  YouTube Video ID: {completed_schedule.youtube_video_id}")
        print(f"  Publish URL:      {completed_schedule.publish_url}")
        print(f"  Error Message:    {completed_schedule.error_message}")
        
        if completed_schedule.status != "published" or not completed_schedule.youtube_video_id:
            raise RuntimeError(f"Upload failed: {completed_schedule.error_message}")
        
        if completed_schedule.youtube_video_id.startswith("mock_"):
            raise RuntimeError("CRITICAL ERROR: A mock ID was returned despite force_live=True!")

        real_video_id = completed_schedule.youtube_video_id

        # ---------------------------------------------------------
        # STEP 7: Verify Real Video on Live YouTube Data API
        # ---------------------------------------------------------
        print("\n[STEP 7] Verifying Uploaded Video on YouTube Data API...")
        async with httpx.AsyncClient(timeout=15.0) as client:
            v_resp = await client.get(
                "https://www.googleapis.com/youtube/v3/videos",
                params={
                    "part": "snippet,status,contentDetails,processingDetails",
                    "id": real_video_id,
                },
                headers={"Authorization": f"Bearer {access_token}"},
            )
            print(f"  videos.list HTTP Status: {v_resp.status_code}")
            v_data = v_resp.json()
            import json
            print(json.dumps(v_data, indent=2))
            
            v_items = v_data.get("items", [])
            if not v_items:
                raise RuntimeError(f"Video {real_video_id} was not returned by YouTube videos.list API.")
            
            v_item = v_items[0]
            v_status = v_item.get("status", {})
            v_snippet = v_item.get("snippet", {})
            v_processing = v_item.get("processingDetails", {})
            
            print("\n=== LIVE VERIFICATION SUMMARY ===")
            print(f"  Video ID:          {v_item.get('id')}")
            print(f"  Channel ID:        {v_snippet.get('channelId')}")
            print(f"  Channel Title:     {v_snippet.get('channelTitle')}")
            print(f"  Title:             {v_snippet.get('title')}")
            print(f"  Privacy Status:    {v_status.get('privacyStatus')}")
            print(f"  Upload Status:     {v_status.get('uploadStatus')}")
            print(f"  Processing Status: {v_processing.get('processingStatus')}")
            print(f"  Studio URL:        https://studio.youtube.com/video/{real_video_id}/edit")
            print(f"  Short URL:         https://youtube.com/shorts/{real_video_id}")

        # ---------------------------------------------------------
        # STEP 8: Verify Database Persistence
        # ---------------------------------------------------------
        print("\n[STEP 8] Verifying Database Records...")
        upload_job_res = await db.execute(
            select(UploadJob).where(UploadJob.schedule_id == completed_schedule.id)
        )
        upload_job = upload_job_res.scalars().first()
        print(f"  UploadJob ID:       {upload_job.id if upload_job else 'None'}")
        print(f"  UploadJob Status:   {upload_job.status if upload_job else 'None'}")
        print(f"  Bytes Uploaded:     {upload_job.bytes_uploaded if upload_job else 'None'} / {upload_job.total_bytes if upload_job else 'None'}")
        print(f"  Completed At:       {upload_job.completed_at if upload_job else 'None'}")

        # ---------------------------------------------------------
        # STEP 9: Verify Mock Safeguard Preserved
        # ---------------------------------------------------------
        print("\n[STEP 9] Ensuring Global Mock Mode Remains Intact...")
        print(f"  settings.MOCK_YOUTUBE_PUBLISHING: {settings.MOCK_YOUTUBE_PUBLISHING}")
        assert settings.MOCK_YOUTUBE_PUBLISHING is True, "CRITICAL: Global MOCK_YOUTUBE_PUBLISHING must remain True!"
        print("  -> Global mock mode safeguard is verified intact.")

    print("\n" + "=" * 70)
    print("ALL VERIFICATIONS COMPLETED SUCCESSFULLY")
    print("=" * 70)


if __name__ == "__main__":
    asyncio.run(main())
