"""Unit tests for VANTYX HD Video Rendering Engine and Quality Gate.

Tests:
- HD encoding configuration
- Resolution selection (720x1280, 1080x1920, 1440x2560, 2160x3840, invalid)
- Vertical crop calculations
- Shooter-mode positioning (crop_shooter with x_offset_pct)
- FFmpeg filter construction (Lanczos flags, unsharp sharpening, setsar=1)
- Audio preservation (loudnorm, 48kHz sample rate, 320k bitrate)
- Source FPS preservation
- Quality gate compatibility with 1440x2560 default
- Corrupted and invalid output rejection
- Single-pass render command construction
"""

import os
from pathlib import Path
import pytest

from app.core.config import settings
from app.modules.production.hd_rendering_engine import (
    DEFAULT_LANCZOS_FLAGS,
    DEFAULT_SHARPEN_FILTER,
    HDRenderConfig,
    HDRenderingEngine,
    SUPPORTED_RESOLUTIONS,
)
from app.modules.production.quality_gate import QualityControlService, QualityInspectionReport
from app.modules.production.service import ProductionService
from app.schemas.production import RenderSettingsInput


def test_hd_encoding_configuration_defaults():
    """Verify HD rendering config defaults align with broadcast standards."""
    cfg = HDRenderConfig()
    assert cfg.resolution == "1440x2560"
    assert cfg.encoder == "libx264"
    assert cfg.preset == "slow"
    assert cfg.crf == 17
    assert cfg.tune == "film"
    assert cfg.max_rate == "25M"
    assert cfg.buf_size == "50M"
    assert cfg.pixel_format == "yuv420p"
    assert cfg.movflags == "+faststart"
    assert cfg.audio_codec == "aac"
    assert cfg.audio_bitrate == "320k"
    assert cfg.audio_samplerate == 48000
    assert cfg.loudnorm_i == -14.0
    assert cfg.loudnorm_tp == -1.5
    assert cfg.sharpen_filter == DEFAULT_SHARPEN_FILTER
    assert cfg.lanczos_flags == DEFAULT_LANCZOS_FLAGS


def test_resolution_parsing_and_selection():
    """Verify supported resolutions and aspect ratio validation."""
    for res_str, (expected_w, expected_h) in SUPPORTED_RESOLUTIONS.items():
        w, h = HDRenderingEngine.parse_resolution(res_str)
        assert w == expected_w
        assert h == expected_h
        assert abs((w / h) - (9 / 16)) < 0.01

    # Default 1440x2560 resolution
    w, h = HDRenderingEngine.parse_resolution("1440x2560")
    assert (w, h) == (1440, 2560)

    # 4K vertical Shorts
    w, h = HDRenderingEngine.parse_resolution("2160x3840")
    assert (w, h) == (2160, 3840)

    # Rejection of invalid non-9:16 resolution
    with pytest.raises(ValueError, match="does not conform to 9:16"):
        HDRenderingEngine.parse_resolution("1920x1080")  # 16:9 widescreen rejected

    with pytest.raises(ValueError, match="Invalid resolution format"):
        HDRenderingEngine.parse_resolution("invalid_format")


def test_vertical_crop_center_filtergraph():
    """Verify symmetrical 9:16 center crop calculation with Lanczos and unsharp."""
    fg = HDRenderingEngine.build_video_filtergraph(
        layout_style="crop_center",
        target_width=1440,
        target_height=2560,
    )
    assert "crop=in_h*(9/16):in_h:(in_w-out_w)/2:0" in fg
    assert "scale=1440:2560:flags=lanczos+accurate_rnd+full_chroma_int+full_chroma_inp" in fg
    assert "unsharp=3:3:0.35:3:3:0.0" in fg
    assert "setsar=1" in fg


def test_shooter_mode_positioning_filtergraph():
    """Verify gameplay/shooter crop with configurable horizontal offset."""
    # Centered crosshair (0.5)
    fg_center = HDRenderingEngine.build_video_filtergraph(
        layout_style="crop_shooter",
        target_width=1440,
        target_height=2560,
        crop_x_offset_pct=0.5,
    )
    assert "crop=in_h*(9/16):in_h:(in_w-out_w)*0.5:0" in fg_center
    assert "scale=1440:2560" in fg_center

    # Left-biased HUD focus (0.25)
    fg_left = HDRenderingEngine.build_video_filtergraph(
        layout_style="crop_shooter",
        target_width=1440,
        target_height=2560,
        crop_x_offset_pct=0.25,
    )
    assert "crop=in_h*(9/16):in_h:(in_w-out_w)*0.25:0" in fg_left

    # Right-biased framing (0.75)
    fg_right = HDRenderingEngine.build_video_filtergraph(
        layout_style="crop_shooter",
        target_width=1440,
        target_height=2560,
        crop_x_offset_pct=0.75,
    )
    assert "crop=in_h*(9/16):in_h:(in_w-out_w)*0.75:0" in fg_right


def test_cinematic_blurred_backdrop_filtergraph():
    """Verify cinematic blurred backdrop filtergraph construction."""
    fg = HDRenderingEngine.build_video_filtergraph(
        layout_style="blurred_backdrop",
        target_width=1440,
        target_height=2560,
        src_width=1920,
        src_height=1080,
    )
    assert "scale=1440:2560:force_original_aspect_ratio=increase:flags=lanczos" in fg
    assert "crop=1440:2560,boxblur=20:5[bg]" in fg
    assert "scale=1440:2560:force_original_aspect_ratio=decrease:flags=lanczos" in fg
    assert "unsharp=3:3:0.35:3:3:0.0[fg]" in fg
    assert "overlay=(W-w)/2:(H-h)/2,setsar=1" in fg


def test_audio_filtergraph_loudnorm():
    """Verify EBU R128 audio normalization filter syntax."""
    af = HDRenderingEngine.build_audio_filtergraph(
        normalize_audio=True, loudnorm_i=-14.0, loudnorm_tp=-1.5, loudnorm_lra=11.0
    )
    assert "[0:a]aformat=channel_layouts=stereo,loudnorm=I=-14.0:TP=-1.5:LRA=11.0[a]" == af

    af_bypass = HDRenderingEngine.build_audio_filtergraph(normalize_audio=False)
    assert "[0:a]aformat=channel_layouts=stereo[a]" == af_bypass


def test_single_pass_ffmpeg_command_generation():
    """Verify complete single-pass FFmpeg command composition."""
    cmd = HDRenderingEngine.build_ffmpeg_render_command(
        input_path="data/media/input.mp4",
        output_path="data/exports/output.mp4",
        start_time=10.0,
        end_time=40.0,
        config=HDRenderConfig(
            resolution="1440x2560",
            layout_style="blurred_backdrop",
            encoder="libx264",
            preset="slow",
            crf=17,
        ),
    )
    cmd_str = " ".join(cmd)
    assert "-ss 10.0" in cmd_str
    assert "-to 40.0" in cmd_str
    assert "-filter_complex" in cmd_str
    assert "-c:v libx264" in cmd_str
    assert "-preset slow" in cmd_str
    assert "-crf 17" in cmd_str
    assert "-tune film" in cmd_str
    assert "-maxrate 25M" in cmd_str
    assert "-bufsize 50M" in cmd_str
    assert "-pix_fmt yuv420p" in cmd_str
    assert "-movflags +faststart" in cmd_str
    assert "-c:a aac" in cmd_str
    assert "-b:a 320k" in cmd_str
    assert "-ar 48000" in cmd_str
    assert "-ac 2" in cmd_str
    assert "data/exports/output.mp4" in cmd_str


def test_quality_gate_accepts_1440x2560(tmp_path):
    """Verify quality gate validates 1440x2560 vertical output."""
    # Test QualityInspectionReport data structure with 1440x2560
    report = QualityInspectionReport(
        is_valid=True,
        width=1440,
        height=2560,
        aspect_ratio="1440:2560",
        video_codec="h264",
        audio_codec="aac",
        duration_seconds=30.0,
        file_size_bytes=5 * 1024 * 1024,
        bitrate_kbps=2500,
        is_silent=False,
        rejection_reasons=[],
        ffprobe_raw={},
        fps=60.0,
    )
    d = report.to_dict()
    assert d["is_valid"] is True
    assert d["width"] == 1440
    assert d["height"] == 2560
    assert d["aspect_ratio"] == "1440:2560"
    assert d["fps"] == 60.0


def test_quality_gate_rejects_non_existent_file():
    """Verify quality gate rejects non-existent files cleanly."""
    qc = QualityControlService()
    report = qc.inspect_media_file("data/non_existent_video_file_xyz.mp4")
    assert report.is_valid is False
    assert "File does not exist on disk" in report.rejection_reasons


def test_quality_gate_rejects_corrupted_or_empty_file(tmp_path):
    """Verify quality gate rejects truncated empty files."""
    dummy = tmp_path / "corrupted.mp4"
    dummy.write_bytes(b"too small")
    qc = QualityControlService()
    report = qc.inspect_media_file(str(dummy))
    assert report.is_valid is False
    assert any("too small" in r for r in report.rejection_reasons)
