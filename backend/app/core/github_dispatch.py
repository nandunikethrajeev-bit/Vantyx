"""VANTYX GitHub Actions Workflow Dispatch Client.

Dispatches heavy video acquisition and HD rendering jobs to GitHub Actions
runners (2 vCPUs, 7 GB RAM, pre-installed FFmpeg) when running in cloud environments
with constrained memory (e.g. Render 512 MB free tier).
"""

import json
import urllib.request
import urllib.error
from typing import Optional
from app.core.config import settings
from app.core.logging import logger


async def dispatch_render_workflow(batch_id: str) -> bool:
    """Dispatches render_pipeline.yml via GitHub REST API if PAT is configured.
    
    Returns True if successfully dispatched, False if unconfigured or failed.
    """
    if not settings.GITHUB_REPOSITORY or not settings.GITHUB_WORKFLOW_PAT:
        logger.debug("[GitHub Dispatch] Skipped: GITHUB_REPOSITORY or GITHUB_WORKFLOW_PAT not configured.")
        return False

    url = f"https://api.github.com/repos/{settings.GITHUB_REPOSITORY}/actions/workflows/render_pipeline.yml/dispatches"
    headers = {
        "Accept": "application/vnd.github.v3+json",
        "Authorization": f"Bearer {settings.GITHUB_WORKFLOW_PAT}",
        "User-Agent": "VANTYX-Autonomous-Publisher",
        "Content-Type": "application/json",
    }
    payload = json.dumps({
        "ref": "main",
        "inputs": {
            "batch_id": batch_id,
        },
    }).encode("utf-8")

    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")

    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            if resp.status in (204, 200, 201):
                logger.info(f"[GitHub Dispatch] Successfully dispatched HD render workflow for batch '{batch_id}'.")
                return True
            logger.warning(f"[GitHub Dispatch] Unexpected response status: {resp.status}")
            return False
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="ignore")
        logger.error(f"[GitHub Dispatch] HTTP Error {exc.code} dispatching workflow: {err_body}")
        return False
    except Exception as exc:
        logger.error(f"[GitHub Dispatch] Failed to dispatch workflow: {exc}")
        return False
