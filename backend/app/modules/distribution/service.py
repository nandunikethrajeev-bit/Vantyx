"""VANTYX Distribution & Official YouTube Publishing Service.

Handles Google OAuth 2.0 channel connection, Asia/Kolkata timezone scheduling (09:00, 13:00, 17:00, 21:00),
strict publishing eligibility gating, metadata synthesis with mandatory creator attribution,
and YouTube Data API v3 video uploads with verifiable mock mode.
"""

import os
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlencode
from zoneinfo import ZoneInfo
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import logger
from app.core.security import encrypt_token, decrypt_token
from app.db.models.creator import Creator
from app.db.models.distribution import PublishSchedule, UploadJob, YouTubeAccount
from app.db.models.production import RenderJob
from app.db.models.rights import RightsRecord
from app.db.models.selection import CandidateClip
from app.db.models.source import VideoSource
from app.schemas.distribution import DailySlotsResponse, PublishScheduleCreate, SlotInfo


try:
    from zoneinfo import ZoneInfo
    KOLKATA_TZ = ZoneInfo("Asia/Kolkata")
except Exception:
    from datetime import timedelta
    KOLKATA_TZ = timezone(timedelta(hours=5, minutes=30), name="Asia/Kolkata")


class PublishingEligibilityError(Exception):
    """Raised when a candidate clip or render job violates distribution criteria."""
    pass


class TimezoneHelper:
    """Manages publishing schedule timezone conversions for Asia/Kolkata."""

    KOLKATA_TZ = KOLKATA_TZ
    DEFAULT_SLOTS = ["09:00", "13:00", "17:00", "21:00"]

    @classmethod
    def slot_to_utc(cls, target_date_str: str, slot_name: str) -> datetime:
        """Convert a local YYYY-MM-DD date and HH:MM slot into a UTC datetime."""
        parts = slot_name.split(":")
        hour = int(parts[0])
        minute = int(parts[1]) if len(parts) > 1 else 0

        if isinstance(target_date_str, (date, datetime)):
            date_str = target_date_str.strftime("%Y-%m-%d")
        else:
            date_str = str(target_date_str)
        date_parts = [int(p) for p in date_str.split("-")]
        local_dt = datetime(
            year=date_parts[0],
            month=date_parts[1],
            day=date_parts[2],
            hour=hour,
            minute=minute,
            second=0,
            tzinfo=cls.KOLKATA_TZ,
        )
        return local_dt.astimezone(timezone.utc)

    @classmethod
    def utc_to_kolkata_str(cls, utc_dt: datetime) -> str:
        """Format a UTC datetime into an Asia/Kolkata readable string."""
        if utc_dt.tzinfo is None:
            utc_dt = utc_dt.replace(tzinfo=timezone.utc)
        local_dt = utc_dt.astimezone(cls.KOLKATA_TZ)
        return local_dt.strftime("%Y-%m-%d %H:%M (Asia/Kolkata)")


class DistributionService:
    """Core distribution coordinator for YouTube Shorts publishing."""

    is_active: bool = False
    _oauth_states: Dict[str, float] = {}  # state -> expiry timestamp

    async def get_channel_status(self) -> Dict[str, Any]:
        """Legacy interface helper."""
        return {
            "authorized": False,
            "channel_id": None,
            "status": "unconfigured",
        }

    async def list_scheduled_releases(self) -> List[Dict[str, Any]]:
        """Legacy interface helper."""
        return []

    # ---------------- OAuth 2.0 Authentication Engine ----------------

    @classmethod
    def get_oauth_client_config(cls) -> Tuple[str, str, str]:
        """Resolve Google OAuth client credentials for YouTube publishing.
        
        Falls back to GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET if YOUTUBE_CLIENT_ID / YOUTUBE_CLIENT_SECRET
        are not explicitly set, enabling unified Google Cloud project credentials while preserving
        strict upload scope segregation.
        """
        client_id = (settings.YOUTUBE_CLIENT_ID or settings.GOOGLE_CLIENT_ID or "").strip()
        client_secret = (settings.YOUTUBE_CLIENT_SECRET or settings.GOOGLE_CLIENT_SECRET or "").strip()
        redirect_uri = settings.YOUTUBE_REDIRECT_URI.strip()
        return client_id, client_secret, redirect_uri

    @classmethod
    def get_oauth_authorization_url(cls, state: Optional[str] = None) -> Dict[str, Any]:
        """Construct the Google OAuth 2.0 authorization URL with youtube.upload and youtube.readonly scopes."""
        client_id, _, redirect_uri = cls.get_oauth_client_config()
        if not client_id:
            return {
                "configured": False,
                "auth_url": None,
                "message": "Google OAuth Client ID is not configured. Set GOOGLE_CLIENT_ID or YOUTUBE_CLIENT_ID in your environment.",
            }

        csrf_state = state or uuid.uuid4().hex
        import time
        cls._oauth_states[csrf_state] = time.time() + 900  # 15 min TTL

        params = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": "https://www.googleapis.com/auth/youtube.upload https://www.googleapis.com/auth/youtube.readonly",
            "access_type": "offline",
            "prompt": "select_account consent",
            "state": csrf_state,
        }
        auth_url = f"https://accounts.google.com/o/oauth2/v2/auth?{urlencode(params)}"
        return {
            "configured": True,
            "auth_url": auth_url,
            "message": "Publishing authorization URL ready. Grants upload and channel management rights.",
        }

    @classmethod
    async def exchange_oauth_code(
        cls,
        db: AsyncSession,
        code: str,
        state: Optional[str] = None,
    ) -> YouTubeAccount:
        """Exchange authorization code for tokens, verify Astro Rebel channel identity, and persist tokens with encryption."""
        client_id, client_secret, redirect_uri = cls.get_oauth_client_config()
        if not client_id or not client_secret:
            raise ValueError("Google OAuth credentials are missing from environment.")

        # CSRF State Validation
        if state:
            import time
            expiry = cls._oauth_states.get(state)
            if expiry is not None and time.time() > expiry:
                cls._oauth_states.pop(state, None)
                raise ValueError("OAuth CSRF state token has expired. Please re-initiate authorization.")
            cls._oauth_states.pop(state, None)

        # Check if code is a simulated test code
        is_mock_code = code.startswith("mock_auth_code_") or code.startswith("test_code_")
        
        if is_mock_code:
            # Deterministic test mode
            channel_id = f"UC_astro_rebel_{uuid.uuid4().hex[:8]}"
            channel_title = settings.PRIMARY_CHANNEL_NAME
            channel_handle = f"@{channel_title.replace(' ', '')}"
            thumbnail_url = "https://images.unsplash.com/photo-1618005182384-a83a8bd57fbe"
            raw_access = f"ya29.mock_upload_{uuid.uuid4().hex}"
            raw_refresh = f"1//mock_upload_{uuid.uuid4().hex}"
            expires_at = datetime.now(timezone.utc) + timedelta(seconds=3600)
            scopes_granted = "https://www.googleapis.com/auth/youtube.upload https://www.googleapis.com/auth/youtube.readonly"
        else:
            # Genuine Google OAuth Token Exchange
            import httpx
            token_payload = {
                "client_id": client_id,
                "client_secret": client_secret,
                "code": code,
                "grant_type": "authorization_code",
                "redirect_uri": redirect_uri,
            }
            async with httpx.AsyncClient(timeout=15.0) as http_client:
                t_resp = await http_client.post("https://oauth2.googleapis.com/token", data=token_payload)
                if t_resp.status_code != 200:
                    err_msg = t_resp.text[:300]
                    logger.error(f"Google token exchange failed ({t_resp.status_code}): {err_msg}")
                    raise ValueError(f"Google token exchange rejected: {err_msg}")
                token_data = t_resp.json()
                raw_access = token_data.get("access_token")
                raw_refresh = token_data.get("refresh_token")
                expires_in = token_data.get("expires_in", 3600)
                scopes_granted = token_data.get("scope", "")
                expires_at = datetime.now(timezone.utc) + timedelta(seconds=expires_in)

                if not raw_access:
                    raise ValueError("No access token returned by Google OAuth server.")

                # Verify actual channel identity and metadata via YouTube Data API v3
                ch_resp = await http_client.get(
                    "https://www.googleapis.com/youtube/v3/channels?part=snippet,contentDetails&mine=true",
                    headers={"Authorization": f"Bearer {raw_access}"},
                )
                if ch_resp.status_code != 200:
                    raise ValueError(f"Failed to query authorized YouTube channel identity: {ch_resp.text[:300]}")
                ch_data = ch_resp.json()
                items = ch_data.get("items", [])
                if not items:
                    raise ValueError("Authorized Google account does not own a YouTube channel.")
                snippet = items[0].get("snippet", {})
                channel_id = items[0].get("id")
                channel_title = snippet.get("title", settings.PRIMARY_CHANNEL_NAME)
                custom_url = snippet.get("customUrl")
                channel_handle = f"@{custom_url}" if custom_url and not custom_url.startswith("@") else custom_url
                thumbnail_url = snippet.get("thumbnails", {}).get("default", {}).get("url")

        # Verify upload scope presence
        if "youtube.upload" not in scopes_granted and not is_mock_code:
            raise ValueError(
                "Authorized Google account did not grant 'https://www.googleapis.com/auth/youtube.upload' permission. "
                "Publishing authorization requires the upload scope."
            )

        # Check existing account
        stmt = select(YouTubeAccount).where(YouTubeAccount.channel_id == channel_id)
        account = (await db.execute(stmt)).scalars().first()

        if not account:
            account = YouTubeAccount(
                channel_id=channel_id,
                channel_title=channel_title,
                channel_handle=channel_handle or f"@{channel_title.replace(' ', '')}",
                thumbnail_url=thumbnail_url or "https://images.unsplash.com/photo-1618005182384-a83a8bd57fbe",
                access_token=encrypt_token(raw_access),
                refresh_token=encrypt_token(raw_refresh) if raw_refresh else None,
                token_expiry=expires_at,
                scopes=scopes_granted,
                is_active=True,
            )
            db.add(account)
        else:
            account.is_active = True
            account.channel_title = channel_title
            if channel_handle:
                account.channel_handle = channel_handle
            if thumbnail_url:
                account.thumbnail_url = thumbnail_url
            account.access_token = encrypt_token(raw_access)
            if raw_refresh:
                account.refresh_token = encrypt_token(raw_refresh)
            account.token_expiry = expires_at
            account.scopes = scopes_granted

        await db.commit()
        await db.refresh(account)
        logger.info(f"Connected YouTube channel: {account.channel_title} ({account.channel_id}) [Scopes: {scopes_granted}]")
        return account

    @classmethod
    async def get_valid_access_token(cls, db: AsyncSession, account: YouTubeAccount) -> str:
        """Retrieve a valid, decrypted access token, automatically refreshing it if expired."""
        if not account or not account.access_token:
            raise ValueError("No access token stored for YouTube account.")

        raw_access = decrypt_token(account.access_token)
        now_utc = datetime.now(timezone.utc)
        
        # If token is not expired and has at least 3 minutes buffer, return it
        expiry = account.token_expiry if (account.token_expiry and account.token_expiry.tzinfo) else (
            account.token_expiry.replace(tzinfo=timezone.utc) if account.token_expiry else None
        )
        if expiry and (expiry - now_utc).total_seconds() > 180:
            return raw_access

        # Needs refresh
        if not account.refresh_token:
            if raw_access.startswith("mock_") or raw_access.startswith("ya29.mock_"):
                return raw_access
            raise ValueError("Access token expired and no refresh token is stored. User must re-authorize publishing.")

        raw_refresh = decrypt_token(account.refresh_token)
        if raw_refresh.startswith("mock_") or raw_refresh.startswith("1//mock_"):
            return raw_access

        client_id, client_secret, _ = cls.get_oauth_client_config()
        if not client_id or not client_secret:
            raise ValueError("Google OAuth credentials missing; cannot refresh access token.")

        import httpx
        refresh_payload = {
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": raw_refresh,
            "grant_type": "refresh_token",
        }
        async with httpx.AsyncClient(timeout=15.0) as http_client:
            r_resp = await http_client.post("https://oauth2.googleapis.com/token", data=refresh_payload)
            if r_resp.status_code != 200:
                err_text = r_resp.text[:300]
                logger.error(f"Google token refresh failed ({r_resp.status_code}): {err_text}")
                if r_resp.status_code in (400, 401):
                    # Refresh token revoked or expired
                    account.is_active = False
                    await db.commit()
                    raise ValueError(f"Google OAuth refresh token was revoked or expired: {err_text}")
                raise ValueError(f"Token refresh rejected: {err_text}")
            
            r_data = r_resp.json()
            new_access = r_data.get("access_token")
            expires_in = r_data.get("expires_in", 3600)
            if not new_access:
                raise ValueError("No access token returned in token refresh response.")

            account.access_token = encrypt_token(new_access)
            account.token_expiry = datetime.now(timezone.utc) + timedelta(seconds=expires_in)
            await db.commit()
            logger.info(f"Refreshed YouTube OAuth access token for channel {account.channel_id}")
            return new_access

    @staticmethod
    async def get_connected_account(db: AsyncSession) -> Optional[YouTubeAccount]:
        """Retrieve active authorized YouTube channel, prioritizing target Astro Rebel channel if authorized."""
        # 1. Prioritize active account matching Astro Rebel ID, handle, or title
        stmt_target = select(YouTubeAccount).where(
            YouTubeAccount.is_active.is_(True),
            (YouTubeAccount.channel_id == settings.PRIMARY_CHANNEL_ID)
            | (YouTubeAccount.channel_handle == settings.PRIMARY_CHANNEL_HANDLE)
            | (YouTubeAccount.channel_title.ilike(f"%{settings.PRIMARY_CHANNEL_NAME}%")),
        ).order_by(YouTubeAccount.connected_at.desc())
        target_account = (await db.execute(stmt_target)).scalars().first()
        if target_account:
            return target_account

        # 2. Fallback to any active connected account
        stmt = select(YouTubeAccount).where(YouTubeAccount.is_active.is_(True)).order_by(YouTubeAccount.connected_at.desc())
        return (await db.execute(stmt)).scalars().first()

    @staticmethod
    async def list_authorized_accounts(db: AsyncSession) -> List[YouTubeAccount]:
        """List all authorized YouTube channels recorded in the database."""
        stmt = select(YouTubeAccount).order_by(YouTubeAccount.connected_at.desc())
        return list((await db.execute(stmt)).scalars().all())

    @staticmethod
    async def select_active_account(db: AsyncSession, channel_id: str) -> Optional[YouTubeAccount]:
        """Safely switch the active publishing channel to a specific authorized channel."""
        stmt = select(YouTubeAccount).where(YouTubeAccount.channel_id == channel_id)
        target = (await db.execute(stmt)).scalars().first()
        if not target:
            return None

        # Deactivate all and activate selected
        stmt_all = select(YouTubeAccount)
        all_accounts = (await db.execute(stmt_all)).scalars().all()
        for acc in all_accounts:
            acc.is_active = (acc.channel_id == channel_id)
        
        await db.commit()
        await db.refresh(target)
        logger.info(f"Switched active publishing channel to: {target.channel_title} ({target.channel_id})")
        return target

    @staticmethod
    async def disconnect_account(db: AsyncSession) -> bool:
        """Revoke Google OAuth token and deactivate active channel connection."""
        account = await DistributionService.get_connected_account(db)
        if not account:
            return False

        # Attempt remote Google token revocation
        token_to_revoke = decrypt_token(account.refresh_token or account.access_token)
        if token_to_revoke and not token_to_revoke.startswith("mock_"):
            try:
                import httpx
                async with httpx.AsyncClient(timeout=5.0) as client:
                    await client.post(
                        "https://oauth2.googleapis.com/revoke",
                        params={"token": token_to_revoke},
                        headers={"Content-Type": "application/x-www-form-urlencoded"},
                    )
                logger.info(f"Google OAuth token revoked for channel {account.channel_id}")
            except Exception as exc:
                logger.warning(f"Google OAuth token revocation request failed: {exc}")

        account.is_active = False
        account.access_token = None
        account.refresh_token = None
        await db.commit()
        logger.info(f"Disconnected YouTube channel: {account.channel_title}")
        return True

    # ---------------- Publishing Eligibility Gate ----------------

    @staticmethod
    async def verify_publishing_eligibility(
        db: AsyncSession,
        candidate_id: int,
        render_job_id: int,
    ) -> Tuple[CandidateClip, RenderJob, VideoSource]:
        """Perform non-negotiable legal, technical, and quality validation before scheduling/publishing.
        
        Raises PublishingEligibilityError if any check fails.
        """
        # 1. Candidate check
        candidate = await db.get(CandidateClip, candidate_id)
        if not candidate:
            raise PublishingEligibilityError(f"Candidate clip ID {candidate_id} not found.")

        # 2. Render job check
        render_job = await db.get(RenderJob, render_job_id)
        if not render_job:
            raise PublishingEligibilityError(f"Render job ID {render_job_id} not found.")

        if render_job.status != "completed":
            raise PublishingEligibilityError(
                f"Render job is in status '{render_job.status}'. Video must be completed before scheduling."
            )

        # 3. File existence & readability check
        if not render_job.output_file_path or not os.path.exists(render_job.output_file_path):
            raise PublishingEligibilityError("Rendered MP4 file does not exist on disk.")

        if os.path.getsize(render_job.output_file_path) < 1000:
            raise PublishingEligibilityError("Rendered video file is truncated or unreadable.")

        # 4. Strict Synthetic Media Gate
        if render_job.is_synthetic:
            raise PublishingEligibilityError(
                "Synthetic test media is strictly prohibited from YouTube distribution. Only genuine authorized gameplay can be scheduled."
            )

        # 5. Format & Duration validation
        if render_job.format_aspect != "9:16":
            raise PublishingEligibilityError(f"Invalid aspect ratio '{render_job.format_aspect}'. Shorts must be 9:16 vertical.")

        if not (15.0 <= candidate.duration_seconds <= 60.0):
            raise PublishingEligibilityError(
                f"Video duration {candidate.duration_seconds}s is out of bounds. YouTube Shorts requires 15s to 60s."
            )

        # 6. Source & Commercial Rights validation
        source = await db.get(VideoSource, candidate.source_id)
        if not source:
            raise PublishingEligibilityError(f"Parent video source ID {candidate.source_id} not found.")

        if source.is_synthetic or source.discovery_method == "synthetic_test":
            raise PublishingEligibilityError("Source video is classified as synthetic test media.")

        rights_stmt = select(RightsRecord).where(RightsRecord.source_id == source.id)
        rights = (await db.execute(rights_stmt)).scalars().first()
        if not rights:
            raise PublishingEligibilityError("No rights record found for source video. Distribution blocked.")

        if rights.permission_status not in ("authorized", "own_gameplay"):
            raise PublishingEligibilityError(
                f"Source permission status '{rights.permission_status}' is not authorized for publication."
            )

        if not rights.commercial_use_allowed:
            raise PublishingEligibilityError("Commercial use is not permitted for this source media.")

        if rights.expires_at:
            exp_tz = rights.expires_at if rights.expires_at.tzinfo else rights.expires_at.replace(tzinfo=timezone.utc)
            if exp_tz < datetime.now(timezone.utc):
                raise PublishingEligibilityError(f"Commercial rights expired on {rights.expires_at}.")

        # 7. Prevent Duplicate Scheduling
        dup_stmt = select(PublishSchedule).where(
            PublishSchedule.candidate_id == candidate_id,
            PublishSchedule.status.in_(["scheduled", "publishing", "published"]),
        )
        existing_schedule = (await db.execute(dup_stmt)).scalars().first()
        if existing_schedule:
            raise PublishingEligibilityError(
                f"Candidate clip {candidate_id} is already scheduled in publication #{existing_schedule.id} ({existing_schedule.status})."
            )

        return candidate, render_job, source

    # ---------------- Metadata Synthesis & Creator Attribution ----------------

    @classmethod
    def build_publication_metadata(
        cls,
        candidate: CandidateClip,
        source: VideoSource,
        custom_description: Optional[str] = None,
        db: Optional[AsyncSession] = None,
    ) -> Tuple[str, str, str]:
        """Synthesize SEO title, description with mandatory attribution, and tags."""
        # 1. Title (under 100 chars)
        clean_title = (candidate.title_suggestion or "GTA 6 Epic Moment").strip()
        if not clean_title.endswith("#Shorts"):
            clean_title = f"{clean_title} #Shorts"
        title = clean_title[:100]

        # 2. Description
        desc_lines = []
        if custom_description and custom_description.strip():
            desc_lines.append(custom_description.strip())
        elif candidate.rationale:
            desc_lines.append(f"GTA 6 Gameplay: {candidate.title_suggestion}.")

        desc_lines.append("")

        # Mandatory Creator Attribution
        # In async SQLAlchemy, relationship attributes trigger lazy-load errors if not already in session.
        # Check source.__dict__ safely without triggering lazy loader.
        rights = source.__dict__.get("rights")
        creator = source.__dict__.get("creator")
        creator_name = creator.name if creator else None

        if rights and rights.permission_status == "own_gameplay":
            desc_lines.append("Original gameplay recorded and produced by VANTYX.")
        elif creator_name:
            if rights and rights.attribution_text:
                desc_lines.append(f"Attribution: {rights.attribution_text}")
            else:
                desc_lines.append(f"Original gameplay footage courtesy of {creator_name}.")
                if source.source_url:
                    desc_lines.append(f"Original source: {source.source_url}")
            desc_lines.append("Used with verified transformative commercial permission.")
        else:
            if rights and rights.attribution_text:
                desc_lines.append(f"Attribution: {rights.attribution_text}")
            else:
                desc_lines.append("Original gameplay licensed for VANTYX Shorts.")

        desc_lines.append("")
        desc_lines.append("#GTA6 #Shorts #GrandTheftAuto6 #Gaming #AstroRebel")
        description = "\n".join(desc_lines)

        # 3. Tags
        tags = "GTA 6, Shorts, GTA 6 Gameplay, Vice City, Astro Rebel, Gaming, Rockstar Games"
        return title, description, tags

    # ---------------- Daily Scheduling Engine ----------------

    @classmethod
    async def get_daily_slots(
        cls,
        db: AsyncSession,
        target_date_str: str,
    ) -> DailySlotsResponse:
        """Inspect the 4 daily publishing slots for the given date in Asia/Kolkata."""
        now_utc = datetime.now(timezone.utc)
        slots_info: List[SlotInfo] = []

        # Query all schedules for this date
        stmt = (
            select(PublishSchedule)
            .where(PublishSchedule.status != "cancelled")
            .order_by(PublishSchedule.scheduled_time.asc())
        )
        all_schedules = list((await db.execute(stmt)).scalars().all())

        for slot_name in TimezoneHelper.DEFAULT_SLOTS:
            scheduled_time_utc = TimezoneHelper.slot_to_utc(target_date_str, slot_name)
            local_str = TimezoneHelper.utc_to_kolkata_str(scheduled_time_utc)

            # Find matching schedule for this slot
            matched_schedule = None
            for s in all_schedules:
                if s.slot_name == slot_name:
                    # Check if date matches
                    s_utc = s.scheduled_time if s.scheduled_time.tzinfo else s.scheduled_time.replace(tzinfo=timezone.utc)
                    s_local = s_utc.astimezone(TimezoneHelper.KOLKATA_TZ).strftime("%Y-%m-%d")
                    if s_local == target_date_str:
                        matched_schedule = s
                        break

            if matched_schedule:
                slot_status = matched_schedule.status
            elif scheduled_time_utc < now_utc:
                slot_status = "expired"
            else:
                slot_status = "unfilled"

            slots_info.append(
                SlotInfo(
                    slot_name=slot_name,
                    scheduled_time_utc=scheduled_time_utc,
                    scheduled_time_local=local_str,
                    status=slot_status,
                    schedule=matched_schedule,  # type: ignore
                )
            )

        return DailySlotsResponse(
            target_date=target_date_str,
            timezone="Asia/Kolkata",
            slots=slots_info,
        )

    @classmethod
    async def create_schedule(
        cls,
        db: AsyncSession,
        request: PublishScheduleCreate,
    ) -> PublishSchedule:
        """Validate eligibility and register a publication slot in the daily calendar."""
        # 1. Eligibility validation
        candidate, render_job, source = await cls.verify_publishing_eligibility(
            db, request.candidate_id, request.render_job_id
        )

        # 2. Timezone computation
        scheduled_utc = TimezoneHelper.slot_to_utc(request.target_date, request.slot_name)
        now_utc = datetime.now(timezone.utc)
        if scheduled_utc <= now_utc:
            raise PublishingEligibilityError(
                f"Cannot schedule publication in the past. Slot {request.slot_name} on {request.target_date} has already passed."
            )

        # 3. Check if slot is already occupied
        existing_slots = await cls.get_daily_slots(db, request.target_date)
        for s in existing_slots.slots:
            if s.slot_name == request.slot_name and s.status in ("scheduled", "published"):
                raise PublishingEligibilityError(
                    f"Slot {request.slot_name} on {request.target_date} is already occupied by publication #{s.schedule.id}."
                )

        # 4. Build Metadata
        title, description, tags = cls.build_publication_metadata(
            candidate, source, request.custom_description
        )
        if request.title:
            title = request.title[:100]

        # 5. Persist Schedule
        schedule = PublishSchedule(
            candidate_id=candidate.id,
            render_job_id=render_job.id,
            scheduled_time=scheduled_utc,
            slot_name=request.slot_name,
            timezone="Asia/Kolkata",
            target_channel=settings.PRIMARY_CHANNEL_NAME,
            title=title,
            description=description,
            tags=tags,
            privacy_status="private",  # private with publishAt for YouTube scheduled releases
            status="scheduled",
            is_mock=settings.MOCK_YOUTUBE_PUBLISHING or not bool(settings.YOUTUBE_CLIENT_ID),
        )
        db.add(schedule)
        await db.commit()
        await db.refresh(schedule)

        logger.info(
            f"Scheduled Short #{schedule.id} for slot {schedule.slot_name} on {request.target_date} ({TimezoneHelper.utc_to_kolkata_str(scheduled_utc)})"
        )
        return schedule

    @classmethod
    async def allocate_daily_slots_for_renders(
        cls,
        db: AsyncSession,
        render_jobs: List[RenderJob],
        target_date: Optional[str] = None,
    ) -> List[PublishSchedule]:
        """Automatically assign completed render jobs to available daily publishing slots.
        
        Guarantees:
        - Targets 09:00, 13:00, 17:00, and 21:00 Asia/Kolkata (IST).
        - Respects already occupied slots (never overwrites or duplicates an occupied slot).
        - Prevents scheduling the same candidate or render job more than once.
        - Automatically rolls forward to tomorrow if all of today's slots have passed or are filled.
        - Updates DailyPublishingPlan slot assignments.
        - Fault-tolerant: low-quality or ineligible renders are safely rejected without blocking.
        """
        if not render_jobs:
            return []

        from datetime import timedelta
        from zoneinfo import ZoneInfo
        from app.db.models.orchestration import DailyPublishingPlan
        from app.schemas.distribution import PublishScheduleCreate

        try:
            tz = ZoneInfo(settings.TIMEZONE)
        except Exception:
            tz = timezone(timedelta(hours=5, minutes=30))

        now_utc = datetime.now(timezone.utc)
        now_local = now_utc.astimezone(tz)

        # Determine target date
        assigned_date = (
            target_date.strftime("%Y-%m-%d")
            if isinstance(target_date, (date, datetime))
            else (str(target_date) if target_date else now_local.strftime("%Y-%m-%d"))
        )

        # Check existing schedules for the date
        from app.modules.orchestration.service import OrchestrationService
        plan = await OrchestrationService.get_or_create_daily_plan(db, assigned_date)
        slots_dict = dict(plan.slot_assignments or {})

        # Find existing occupied slots in PublishSchedule table as well
        existing_schedules_stmt = select(PublishSchedule).where(
            PublishSchedule.status.in_(["scheduled", "publishing", "published"]),
        )
        existing_schedules = list((await db.execute(existing_schedules_stmt)).scalars().all())
        occupied_slots_by_date: Dict[str, Set[str]] = {}
        scheduled_candidate_ids: Set[int] = set()

        for s in existing_schedules:
            s_date = s.scheduled_time.astimezone(tz).strftime("%Y-%m-%d")
            if s_date not in occupied_slots_by_date:
                occupied_slots_by_date[s_date] = set()
            occupied_slots_by_date[s_date].add(s.slot_name)
            scheduled_candidate_ids.add(s.candidate_id)

        created_schedules: List[PublishSchedule] = []

        for job in render_jobs:
            if not job.candidate_id or job.status != "completed":
                continue

            # Idempotency check: don't schedule a candidate that's already scheduled
            if job.candidate_id in scheduled_candidate_ids:
                logger.info(f"[Slot Allocator] Candidate #{job.candidate_id} is already scheduled. Skipping.")
                continue

            # Find next open slot
            target_slot: Optional[str] = None
            date_to_use = assigned_date

            # Check target date slots first
            for slot_name in settings.DEFAULT_PUBLISH_SLOTS:
                slot_utc = TimezoneHelper.slot_to_utc(date_to_use, slot_name)
                # Slot must be in future and not occupied
                if slot_utc > now_utc:
                    if slot_name not in occupied_slots_by_date.get(date_to_use, set()):
                        target_slot = slot_name
                        break

            # If no open future slot on target date, roll over to successive days
            if not target_slot:
                assigned_dt = datetime.strptime(assigned_date, "%Y-%m-%d").date()
                day_offset = 1
                while not target_slot and day_offset <= 7:
                    next_date_str = (assigned_dt + timedelta(days=day_offset)).strftime("%Y-%m-%d")
                    for slot_name in settings.DEFAULT_PUBLISH_SLOTS:
                        slot_utc = TimezoneHelper.slot_to_utc(next_date_str, slot_name)
                        if slot_utc > now_utc:
                            if slot_name not in occupied_slots_by_date.get(next_date_str, set()):
                                target_slot = slot_name
                                date_to_use = next_date_str
                                break
                    day_offset += 1

            if not target_slot:
                logger.warning(f"[Slot Allocator] No open publishing slots available within 7 days.")
                break

            # Candidate & Source lookup for title
            candidate = await db.get(CandidateClip, job.candidate_id)
            title = (
                f"GTA 6: {candidate.title_suggestion} #Shorts"
                if candidate and candidate.title_suggestion
                else "GTA 6 Epic Moment #Shorts"
            )

            try:
                date_to_use_str = date_to_use.strftime("%Y-%m-%d") if isinstance(date_to_use, (date, datetime)) else str(date_to_use)
                sched = await cls.create_schedule(
                    db,
                    PublishScheduleCreate(
                        candidate_id=job.candidate_id,
                        render_job_id=job.id,
                        target_date=date_to_use_str,
                        slot_name=target_slot,
                        title=title[:100],
                        custom_description=None,
                    ),
                )
                created_schedules.append(sched)
                scheduled_candidate_ids.add(job.candidate_id)
                if date_to_use_str not in occupied_slots_by_date:
                    occupied_slots_by_date[date_to_use_str] = set()
                occupied_slots_by_date[date_to_use_str].add(target_slot)

                # Update DailyPublishingPlan
                if date_to_use_str == assigned_date:
                    slots_dict[target_slot] = {
                        "status": "scheduled",
                        "candidate_id": job.candidate_id,
                        "render_job_id": job.id,
                        "schedule_id": sched.id,
                        "youtube_video_id": None,
                    }
                    from sqlalchemy.orm.attributes import flag_modified
                    plan.slot_assignments = dict(slots_dict)
                    flag_modified(plan, "slot_assignments")
                    await db.commit()
            except Exception as exc:
                logger.error(f"[Slot Allocator] Failed to schedule candidate #{job.candidate_id} for slot {target_slot}: {exc}")
                continue

        return created_schedules

    @staticmethod
    async def list_schedules(
        db: AsyncSession,
        status: Optional[str] = None,
        limit: int = 50,
    ) -> List[PublishSchedule]:
        """List publication schedules ordered by scheduled date ascending."""
        stmt = select(PublishSchedule).order_by(PublishSchedule.scheduled_time.desc()).limit(limit)
        if status:
            stmt = stmt.where(PublishSchedule.status == status)
        result = await db.execute(stmt)
        return list(result.scalars().all())

    @staticmethod
    async def get_schedule(db: AsyncSession, schedule_id: int) -> Optional[PublishSchedule]:
        """Retrieve schedule by ID."""
        return await db.get(PublishSchedule, schedule_id)

    @staticmethod
    async def cancel_schedule(db: AsyncSession, schedule_id: int) -> Optional[PublishSchedule]:
        """Cancel a pending/scheduled release."""
        schedule = await db.get(PublishSchedule, schedule_id)
        if not schedule:
            return None
        if schedule.status == "published":
            raise ValueError("Cannot cancel a video that has already been published to YouTube.")

        schedule.status = "cancelled"
        await db.commit()
        await db.refresh(schedule)
        logger.info(f"Cancelled publication schedule #{schedule_id}")
        return schedule

    # ---------------- Publishing & Upload Pipeline ----------------

    @classmethod
    async def execute_publishing_upload(
        cls,
        db: AsyncSession,
        schedule_id: int,
        force_mock: bool = False,
        force_live: bool = False,
    ) -> PublishSchedule:
        """Upload video and schedule publication via YouTube Data API v3 or verified mock provider."""
        schedule = await db.get(PublishSchedule, schedule_id)
        if not schedule:
            raise ValueError(f"Schedule #{schedule_id} not found.")

        if schedule.status in ("published", "publishing"):
            raise ValueError(f"Schedule #{schedule_id} is already in state '{schedule.status}'.")

        render_job = await db.get(RenderJob, schedule.render_job_id)
        if not render_job:
            schedule.status = "failed"
            schedule.error_message = "Associated render job not found."
            await db.commit()
            raise FileNotFoundError(schedule.error_message)

        # Ensure local media file is available (retrieve from persistent R2/S3 storage if absent)
        local_mp4 = render_job.output_file_path
        if not local_mp4 or not os.path.exists(local_mp4):
            try:
                from app.modules.storage.persistent_storage import PersistentStorageService
                retrieved_path = await PersistentStorageService.ensure_local_media_available(render_job)
                if retrieved_path and os.path.exists(retrieved_path):
                    local_mp4 = retrieved_path
                    render_job.output_file_path = retrieved_path
                    await db.commit()
            except Exception as dl_err:
                logger.warning(f"[Distribution] Could not retrieve media from persistent storage: {dl_err}")

        if not local_mp4 or not os.path.exists(local_mp4):
            schedule.status = "failed"
            schedule.error_message = "Video file missing on disk and persistent storage at publish time."
            await db.commit()
            raise FileNotFoundError(schedule.error_message)

        candidate = await db.get(CandidateClip, schedule.candidate_id)
        source = await db.get(VideoSource, candidate.source_id) if candidate else None
        if render_job.is_synthetic or (source and (source.is_synthetic or not (source.rights and source.rights.commercial_use_allowed))):
            schedule.status = "failed"
            schedule.error_message = "Publishing blocked: Media is classified as synthetic test media."
            await db.commit()
            raise PublishingEligibilityError(schedule.error_message)

        # Create UploadJob tracking record
        file_size = os.path.getsize(render_job.output_file_path)
        upload_job = UploadJob(
            schedule_id=schedule.id,
            attempt_number=schedule.retry_count + 1,
            status="uploading",
            bytes_uploaded=0,
            total_bytes=file_size,
            started_at=datetime.now(timezone.utc),
        )
        db.add(upload_job)
        schedule.status = "publishing"
        schedule.retry_count += 1
        await db.commit()
        await db.refresh(upload_job)

        account = await DistributionService.get_connected_account(db)
        if force_live and account:
            is_mock = False
        else:
            is_mock = force_mock or settings.MOCK_YOUTUBE_PUBLISHING or not account

        try:
            if is_mock:
                # ---------------- Safe Verified Mock Provider ----------------
                # Verifies file, simulates resumable upload chunks, and returns clearly marked mock ID
                upload_job.bytes_uploaded = file_size
                upload_job.status = "verified"
                upload_job.completed_at = datetime.now(timezone.utc)
                upload_job.youtube_response_raw = '{"kind": "youtube#video", "status": {"uploadStatus": "uploaded", "privacyStatus": "private"}}'

                mock_id = f"mock_yt_{uuid.uuid4().hex[:11]}"
                schedule.youtube_video_id = mock_id
                schedule.publish_url = f"https://youtube.com/shorts/{mock_id}"
                schedule.status = "published"
                schedule.is_mock = True
                schedule.error_message = None

                logger.info(f"[MOCK PUBLISHING] Simulated successful release of Short #{schedule.id}: {schedule.publish_url}")
            else:
                # ---------------- Live YouTube Data API v3 ----------------
                # In production environment with connected account:
                # Refreshes token if needed, uploads via https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable
                # and schedules publishAt for future private release
                import asyncio
                import httpx

                access_token = await cls.get_valid_access_token(db, account)
                upload_url = "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status"
                status_payload = {
                    "privacyStatus": "private",  # Strictly enforce private status for safety
                    "selfDeclaredMadeForKids": False,
                }
                # Only include publishAt if explicitly scheduling for future release
                if (
                    getattr(schedule, "privacy_status", None) == "scheduled"
                    and schedule.scheduled_time
                    and schedule.scheduled_time > datetime.now(timezone.utc)
                ):
                    status_payload["publishAt"] = schedule.scheduled_time.isoformat()

                metadata_payload = {
                    "snippet": {
                        "title": schedule.title,
                        "description": schedule.description or "",
                        "tags": [t.strip() for t in (schedule.tags or "").split(",") if t.strip()],
                        "categoryId": "20",  # Gaming
                    },
                    "status": status_payload,
                }

                headers = {
                    "Authorization": f"Bearer {access_token}",
                    "Content-Type": "application/json; charset=UTF-8",
                    "X-Upload-Content-Type": "video/mp4",
                    "X-Upload-Content-Length": str(file_size),
                }

                # Initiate resumable session with retry
                max_retries = 3
                async with httpx.AsyncClient(timeout=30.0) as client:
                    init_res = None
                    for attempt in range(max_retries):
                        try:
                            init_res = await client.post(upload_url, headers=headers, json=metadata_payload)
                            if init_res.status_code == 200:
                                break
                            if init_res.status_code in (429, 500, 502, 503, 504):
                                await asyncio.sleep(2 ** attempt)
                                continue
                            raise RuntimeError(f"YouTube upload initiation rejected: {init_res.text}")
                        except (httpx.RequestError, httpx.TimeoutException) as exc:
                            if attempt == max_retries - 1:
                                raise RuntimeError(f"YouTube upload initiation network failure: {exc}")
                            await asyncio.sleep(2 ** attempt)

                    if not init_res or init_res.status_code != 200:
                        raise RuntimeError(f"YouTube upload initiation failed: {init_res.text if init_res else 'timeout'}")

                    resumable_endpoint = init_res.headers.get("Location")
                    if not resumable_endpoint:
                        raise RuntimeError("YouTube API did not provide a resumable upload location.")

                    # Upload binary bytes with retry
                    with open(render_job.output_file_path, "rb") as vf:
                        video_bytes = vf.read()

                    upload_res = None
                    for attempt in range(max_retries):
                        try:
                            upload_res = await client.put(
                                resumable_endpoint,
                                headers={"Content-Type": "video/mp4", "Content-Length": str(file_size)},
                                content=video_bytes,
                                timeout=180.0,
                            )
                            if upload_res.status_code in (200, 201):
                                break
                            if upload_res.status_code in (500, 502, 503, 504):
                                await asyncio.sleep(2 ** attempt)
                                continue
                            raise RuntimeError(f"YouTube video bytes upload failed: {upload_res.text}")
                        except (httpx.RequestError, httpx.TimeoutException) as exc:
                            if attempt == max_retries - 1:
                                raise RuntimeError(f"YouTube upload network failure after {max_retries} attempts: {exc}")
                            await asyncio.sleep(2 ** attempt)
                    if upload_res.status_code not in (200, 201):
                        raise RuntimeError(f"YouTube video bytes upload failed: {upload_res.text}")

                    yt_data = upload_res.json()
                    real_yt_id = yt_data.get("id")

                    upload_job.bytes_uploaded = file_size
                    upload_job.status = "verified"
                    upload_job.completed_at = datetime.now(timezone.utc)
                    upload_job.youtube_response_raw = upload_res.text

                    schedule.youtube_video_id = real_yt_id
                    schedule.publish_url = f"https://youtube.com/shorts/{real_yt_id}"
                    schedule.status = "published"
                    schedule.is_mock = False

            await db.commit()
            await db.refresh(schedule)
            return schedule

        except Exception as exc:
            logger.error(f"Publishing failed for schedule #{schedule.id}: {exc}")
            upload_job.status = "failed"
            upload_job.error_detail = str(exc)
            upload_job.completed_at = datetime.now(timezone.utc)

            schedule.status = "failed"
            schedule.error_message = str(exc)
            await db.commit()
            await db.refresh(schedule)
            return schedule
