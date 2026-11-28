import asyncio
from app.db.session import get_async_session_maker
from app.db.models.source import VideoSource
from app.db.models.rights import RightsRecord
from app.db.models.selection import CandidateClip
from sqlalchemy import select

async def main():
    maker = get_async_session_maker()
    async with maker() as session:
        result = await session.execute(
            select(CandidateClip, VideoSource, RightsRecord)
            .join(VideoSource, CandidateClip.source_id == VideoSource.id)
            .outerjoin(RightsRecord, VideoSource.id == RightsRecord.source_id)
            .where(RightsRecord.permission_status.in_(["own_gameplay", "authorized"]))
            .limit(10)
        )
        rows = result.all()
        print(f"Found {len(rows)} candidates with authorized/own_gameplay rights:")
        for cand, src, rights in rows:
            print(f"- Candidate #{cand.id}: title='{cand.title_suggestion}', duration={cand.duration_seconds}s ({cand.start_time}-{cand.end_time}), source='{src.title}' (local_path={src.local_video_path}), status={rights.permission_status}")

if __name__ == "__main__":
    asyncio.run(main())
