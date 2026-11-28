"""Unit tests for YtDlpAcquisitionService and Rights Verification."""

import pytest
from app.db.models.rights import RightsRecord
from app.db.models.source import VideoSource
from app.modules.media_resolution.yt_dlp_acquisition import (
    RightsVerificationRequiredError,
    YtDlpAcquisitionService,
)


def test_is_source_authorized_with_own_gameplay():
    """Verify own_gameplay rights status is authorized."""
    rights = RightsRecord(
        source_id=1,
        permission_status="own_gameplay",
        commercial_use_allowed=True,
        attribution_text="Own Original Gameplay",
    )
    is_auth, reason = YtDlpAcquisitionService.is_source_authorized(rights)
    assert is_auth is True
    assert "Rights verified" in reason


def test_is_source_authorized_with_authorized_license():
    """Verify third-party authorized source with commercial permission is authorized."""
    rights = RightsRecord(
        source_id=2,
        permission_status="authorized",
        commercial_use_allowed=True,
        attribution_text="Licensed under Creative Commons",
    )
    is_auth, reason = YtDlpAcquisitionService.is_source_authorized(rights)
    assert is_auth is True


def test_is_source_authorized_rejects_pending_or_rejected():
    """Verify pending and rejected rights are blocked from acquisition."""
    rights_pending = RightsRecord(
        source_id=3,
        permission_status="pending",
        commercial_use_allowed=False,
    )
    is_auth, reason = YtDlpAcquisitionService.is_source_authorized(rights_pending)
    assert is_auth is False
    assert "not authorized" in reason

    rights_rejected = RightsRecord(
        source_id=4,
        permission_status="rejected",
        commercial_use_allowed=False,
    )
    is_auth, reason = YtDlpAcquisitionService.is_source_authorized(rights_rejected)
    assert is_auth is False


def test_is_source_authorized_rejects_non_commercial():
    """Verify source without commercial use rights is blocked."""
    rights = RightsRecord(
        source_id=5,
        permission_status="authorized",
        commercial_use_allowed=False,
    )
    is_auth, reason = YtDlpAcquisitionService.is_source_authorized(rights)
    assert is_auth is False
    assert "Commercial use is not allowed" in reason


def test_is_source_authorized_none_record():
    """Verify missing rights record blocks acquisition."""
    is_auth, reason = YtDlpAcquisitionService.is_source_authorized(None)
    assert is_auth is False
    assert "No rights record" in reason
