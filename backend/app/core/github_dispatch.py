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


async def dispatch_render_workflow(batch_id: str) -> tuple[bool, str]:
    """Dispatches render_pipeline.yml via GitHub REST API if PAT is configured.
    
    Returns (success: bool, message: str).
    """
    if not settings.GITHUB_REPOSITORY:
        msg = "GITHUB_REPOSITORY environment variable is not configured."
        logger.error(f"[GitHub Dispatch] {msg}")
        return False, msg

    if not settings.GITHUB_WORKFLOW_PAT:
        msg = "GITHUB_WORKFLOW_PAT environment variable is not configured. Add a GitHub Personal Access Token with repo/actions scope."
        logger.error(f"[GitHub Dispatch] {msg}")
        return False, msg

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
                msg = f"Successfully dispatched HD render workflow for batch '{batch_id}' to {settings.GITHUB_REPOSITORY}."
                logger.info(f"[GitHub Dispatch] {msg}")
                return True, msg
            msg = f"Unexpected GitHub API response status: {resp.status}"
            logger.warning(f"[GitHub Dispatch] {msg}")
            return False, msg
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="ignore")
        msg = f"GitHub API HTTP Error {exc.code}: {err_body}"
        logger.error(f"[GitHub Dispatch] {msg}")
        return False, msg
    except Exception as exc:
        msg = f"Failed to dispatch workflow: {exc}"
        logger.error(f"[GitHub Dispatch] {msg}")
        return False, msg
