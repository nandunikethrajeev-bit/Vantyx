"""VANTYX Headless Batch Pipeline Runner.

Executes autonomous processing of an intake batch on headless environments
(such as GitHub Actions runners with 7 GB RAM and native FFmpeg).
Performs media acquisition, AI analysis, cross-source global ranking,
single-pass 1440x2560 HD rendering, and IST publishing slot scheduling.

Usage:
    python -m scripts.run_headless_batch --batch-id <batch_id>
    python -m scripts.run_headless_batch --latest
"""

import argparse
import asyncio
import json
import logging
import sys
from sqlalchemy import select

from app.core.config import settings
from app.core.logging import logger
from app.db.models.intake import IntakeBatch
from app.db.session import get_async_session_maker, init_db
from app.modules.orchestration.pipeline_engine import AutonomousPipelineService


async def main():
    parser = argparse.ArgumentParser(description="VANTYX Headless Batch Pipeline Runner")
    parser.add_argument("--batch-id", type=str, help="Specific batch ID to process")
    parser.add_argument("--latest", action="store_true", help="Process the latest pending batch")
    args = parser.parse_args()

    # Ensure tables exist
    await init_db()
    session_maker = get_async_session_maker()

    async with session_maker() as db:
        target_batch_id = args.batch_id

        if not target_batch_id:
            # Query the latest pending/received batch
            stmt = (
                select(IntakeBatch)
                .where(IntakeBatch.status.in_(["received", "pending", "awaiting_authorized_media"]))
                .order_by(IntakeBatch.id.desc())
            )
            batch = (await db.execute(stmt)).scalars().first()
            if not batch:
                logger.info("[Headless Runner] No pending intake batches found to process.")
                print(json.dumps({"status": "no_pending_batches"}))
                return 0
            target_batch_id = batch.batch_id

        logger.info(f"[Headless Runner] Starting processing for Batch: {target_batch_id}")
        print(f"=== PROCESSING BATCH: {target_batch_id} ===")

        try:
            summary = await AutonomousPipelineService.process_batch(
                db=db,
                batch_id=target_batch_id,
                auto_render_top=True,
            )
            print("\n=== BATCH PROCESSING SUMMARY ===")
            print(json.dumps(summary, indent=2, default=str))
            logger.info(f"[Headless Runner] Batch {target_batch_id} finished successfully.")
            return 0
        except Exception as exc:
            logger.error(f"[Headless Runner] Batch {target_batch_id} failed: {exc}", exc_info=True)
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1


if __name__ == "__main__":
    exit_code = asyncio.run(main())
    sys.exit(exit_code)
