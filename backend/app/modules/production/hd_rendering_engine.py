"""VANTYX HD Video Rendering Engine.

Implements high-fidelity single-pass vertical video synthesis:
1. Target resolution: 1440x2560 default (configurable: 720x1280, 1080x1920, 1440x2560, 2160x3840).
2. Lanczos scaling with flags: lanczos+accurate_rnd+full_chroma_int+full_chroma_inp.
3. Aspect-ratio agnostic framing layouts:
   - blurred_backdrop: Cinematic blurred background side-fill with crisp centered foreground.
   - crop_center: 9:16 center crop for widescreen sources.
   - crop_shooter: Configurable horizontal focal crop for gameplay/shooter action.
   - native_vertical: Direct high-fidelity scaling for pre-existing 9:16 vertical footage.
4. Controlled sharpening filter: unsharp=3:3:0.35:3:3:0.0.
5. High-definition broadcast encoding:
   - Video: libx264, preset slow, CRF 17, tune film, maxrate 25M, bufsize 50M, yuv420p, +faststart.
   - Optional NVIDIA NVENC (h264_nvenc) hardware acceleration detection.
   - Audio: AAC, 320 kbps, 48 kHz, EBU R128 loudness normalization (-14 LUFS, -1.5 dB true peak).
   - Source-native FPS preservation.
6. Single-pass pipeline: Trimming, filtering, scaling, sharpening, audio normalization, and encoding
   executed in one single FFmpeg pass without intermediate lossy transcodes.
"""

import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from app.core.config import settings
from app.core.logging import logger


SUPPORTED_RESOLUTIONS: Dict[str, Tuple[int, int]] = {
    "720x1280": (720, 1280),
    "1080x1920": (1080, 1920),
    "1440x2560": (1440, 2560),
    "2160x3840": (2160, 3840),
}

DEFAULT_LANCZOS_FLAGS = "lanczos+accurate_rnd+full_chroma_int+full_chroma_inp"
DEFAULT_SHARPEN_FILTER = "unsharp=3:3:0.35:3:3:0.0"


@dataclass
class HDRenderConfig:
    """Configuration profile for the HD Rendering Engine."""

    resolution: str = "1440x2560"
    layout_style: str = "blurred_backdrop"  # blurred_backdrop | crop_center | crop_shooter
    crop_x_offset_pct: float = 0.5  # 0.0 (left) to 1.0 (right), 0.5 = center
    encoder: str = "libx264"  # libx264 | h264_nvenc
    preset: str = "slow"  # slow | medium | fast (or p5/p6 for nvenc)
    crf: int = 17
    tune: Optional[str] = "film"  # film | animation | None
    pixel_format: str = "yuv420p"
    max_rate: str = "25M"
    buf_size: str = "50M"
    movflags: str = "+faststart"
    lanczos_flags: str = DEFAULT_LANCZOS_FLAGS
    sharpen_filter: str = DEFAULT_SHARPEN_FILTER
    preserve_source_fps: bool = True
    normalize_audio: bool = True
    audio_codec: str = "aac"
    audio_bitrate: str = "320k"
    audio_samplerate: int = 48000
    audio_channels: int = 2
    loudnorm_i: float = -14.0
    loudnorm_tp: float = -1.5
    loudnorm_lra: float = 11.0
    has_burned_subtitles: bool = False

    @property
    def target_dimensions(self) -> Tuple[int, int]:
        """Resolve (width, height) tuple from resolution string."""
        return HDRenderingEngine.parse_resolution(self.resolution)


@dataclass
class HDRenderResult:
    """Execution output and telemetry from the HD Rendering Engine."""

    is_success: bool
    output_path: str
    file_size_bytes: int
    duration_seconds: float
    render_time_seconds: float
    width: int
    height: int
    ffmpeg_command: List[str]
    error_message: Optional[str] = None
    telemetry: Dict[str, Any] = field(default_factory=dict)


class HDRenderingEngine:
    """High-Definition Vertical Video Rendering Engine for YouTube Shorts."""

    @staticmethod
    def parse_resolution(resolution_str: str) -> Tuple[int, int]:
        """Parse resolution string (e.g. '1440x2560' or '1080x1920') and validate 9:16 aspect ratio."""
        clean = resolution_str.lower().strip()
        if clean in SUPPORTED_RESOLUTIONS:
            return SUPPORTED_RESOLUTIONS[clean]

        match = re.match(r"^(\d+)[xX:](\d+)$", clean)
        if not match:
            raise ValueError(
                f"Invalid resolution format: '{resolution_str}'. "
                f"Supported: {', '.join(SUPPORTED_RESOLUTIONS.keys())} or WxH."
            )
        w, h = int(match.group(1)), int(match.group(2))
        if w <= 0 or h <= 0:
            raise ValueError(f"Resolution dimensions must be positive, got {w}x{h}.")

        aspect_ratio = w / h
        if abs(aspect_ratio - (9 / 16)) > 0.05:
            raise ValueError(
                f"Resolution {w}x{h} does not conform to 9:16 vertical aspect ratio "
                f"(aspect ratio is {aspect_ratio:.3f}, expected ~0.5625)."
            )
        return w, h

    @staticmethod
    def detect_nvenc_support() -> bool:
        """Detect whether NVIDIA NVENC H.264 hardware acceleration is available in FFmpeg."""
        try:
            ffmpeg_exe = settings.get_ffmpeg_executable()
            res = subprocess.run([ffmpeg_exe, "-encoders"], capture_output=True, text=True, timeout=5)
            return "h264_nvenc" in res.stdout
        except Exception as exc:
            logger.debug(f"NVENC detection note: {exc}")
            return False

    # ---------------- Filtergraph Construction ----------------

    @classmethod
    def build_video_filtergraph(
        cls,
        layout_style: str = "blurred_backdrop",
        target_width: int = 1440,
        target_height: int = 2560,
        src_width: Optional[int] = None,
        src_height: Optional[int] = None,
        crop_x_offset_pct: float = 0.5,
        lanczos_flags: str = DEFAULT_LANCZOS_FLAGS,
        sharpen_filter: str = DEFAULT_SHARPEN_FILTER,
        input_label: str = "0:v",
        output_label: str = "v",
    ) -> str:
        """Construct aspect-ratio agnostic vertical filtergraph with Lanczos scaling and sharpening.
        
        Supports:
        - blurred_backdrop: Cinematic blurred background fill with crisp center foreground.
        - crop_center: Symmetrical 9:16 center crop.
        - crop_shooter: Configurable horizontal framing (0.0=left, 0.5=center, 1.0=right).
        - native_vertical: Direct scale and sharpen when input is already vertical.
        """
        w, h = target_width, target_height
        flags = lanczos_flags
        sharpen = sharpen_filter

        # 1. Check if source input is already native vertical (9:16 within 5% tolerance)
        if src_width and src_height and abs((src_width / src_height) - (9 / 16)) < 0.05:
            return f"[{input_label}]scale={w}:{h}:flags={flags},{sharpen},setsar=1[{output_label}]"

        # 2. Crop Center: Crop 9:16 strip from the center of widescreen source
        if layout_style == "crop_center":
            return (
                f"[{input_label}]crop=in_h*(9/16):in_h:(in_w-out_w)/2:0,"
                f"scale={w}:{h}:flags={flags},"
                f"{sharpen},setsar=1[{output_label}]"
            )

        # 3. Crop Shooter: Configurable horizontal positioning (e.g. crosshair focus)
        if layout_style in ("crop_shooter", "crop_gameplay"):
            # Clamp offset to 0.0 - 1.0 range
            offset = max(0.0, min(1.0, float(crop_x_offset_pct)))
            return (
                f"[{input_label}]crop=in_h*(9/16):in_h:(in_w-out_w)*{offset}:0,"
                f"scale={w}:{h}:flags={flags},"
                f"{sharpen},setsar=1[{output_label}]"
            )

        # 4. Default: Blurred Backdrop Layout
        # Background: Lanczos scaled to fill canvas, center-cropped, blurred
        # Foreground: Aspect preserved, scaled with Lanczos, sharpened, centered overlay
        return (
            f"[{input_label}]scale={w}:{h}:force_original_aspect_ratio=increase:flags={flags},"
            f"crop={w}:{h},boxblur=20:5[bg];"
            f"[{input_label}]scale={w}:{h}:force_original_aspect_ratio=decrease:flags={flags},"
            f"{sharpen}[fg];"
            f"[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1[{output_label}]"
        )

    @staticmethod
    def build_audio_filtergraph(
        normalize_audio: bool = True,
        loudnorm_i: float = -14.0,
        loudnorm_tp: float = -1.5,
        loudnorm_lra: float = 11.0,
        input_label: str = "0:a",
        output_label: str = "a",
    ) -> str:
        """Construct EBU R128 loudness normalization audio filter."""
        if normalize_audio:
            return f"[{input_label}]aformat=channel_layouts=stereo,loudnorm=I={loudnorm_i}:TP={loudnorm_tp}:LRA={loudnorm_lra}[{output_label}]"
        return f"[{input_label}]aformat=channel_layouts=stereo[{output_label}]"

    # ---------------- Command Construction ----------------

    @classmethod
    def build_ffmpeg_render_command(
        cls,
        input_path: str,
        output_path: str,
        start_time: float,
        end_time: float,
        config: Optional[HDRenderConfig] = None,
        src_width: Optional[int] = None,
        src_height: Optional[int] = None,
        is_synthetic: bool = False,
    ) -> List[str]:
        """Construct single-pass FFmpeg rendering command with all scaling, filtering, and encoding."""
        cfg = config or HDRenderConfig()
        ffmpeg_exe = settings.get_ffmpeg_executable()
        target_w, target_h = cfg.target_dimensions
        duration = max(1.0, round(end_time - start_time, 3))

        # Build video filtergraph
        video_fg = cls.build_video_filtergraph(
            layout_style=cfg.layout_style,
            target_width=target_w,
            target_height=target_h,
            src_width=src_width,
            src_height=src_height,
            crop_x_offset_pct=cfg.crop_x_offset_pct,
            lanczos_flags=cfg.lanczos_flags,
            sharpen_filter=cfg.sharpen_filter,
            input_label="0:v",
            output_label="v",
        )

        # Build audio filtergraph
        audio_fg = cls.build_audio_filtergraph(
            normalize_audio=cfg.normalize_audio,
            loudnorm_i=cfg.loudnorm_i,
            loudnorm_tp=cfg.loudnorm_tp,
            loudnorm_lra=cfg.loudnorm_lra,
            input_label="0:a" if not is_synthetic else "1:a",
            output_label="a",
        )

        combined_filter = f"{video_fg};{audio_fg}"

        cmd = [ffmpeg_exe, "-y"]

        if is_synthetic:
            # Synthetic source generator for offline testing
            cmd.extend([
                "-f", "lavfi",
                "-i", f"testsrc=size=1920x1080:rate=30:duration={duration}",
                "-f", "lavfi",
                "-i", f"sine=frequency=440:duration={duration}",
            ])
        else:
            # Real media input with fast stream trimming
            cmd.extend([
                "-ss", str(round(start_time, 3)),
                "-to", str(round(end_time, 3)),
                "-i", str(input_path),
            ])

        cmd.extend([
            "-filter_complex", combined_filter,
            "-map", "[v]",
            "-map", "[a]",
        ])

        # Video Encoding Flags
        if cfg.encoder == "h264_nvenc" and cls.detect_nvenc_support():
            nvenc_preset = "p6" if cfg.preset in ("slow", "veryslow") else "p4"
            cmd.extend([
                "-c:v", "h264_nvenc",
                "-preset", nvenc_preset,
                "-cq", str(cfg.crf),
                "-maxrate", cfg.max_rate,
                "-bufsize", cfg.buf_size,
                "-pix_fmt", cfg.pixel_format,
            ])
        else:
            # CPU libx264 high-quality broadcast profile (fast preset used only for synthetic tests)
            chosen_preset = "ultrafast" if is_synthetic else cfg.preset
            cmd.extend([
                "-c:v", "libx264",
                "-preset", chosen_preset,
                "-crf", str(cfg.crf),
            ])
            if cfg.tune:
                cmd.extend(["-tune", cfg.tune])
            cmd.extend([
                "-maxrate", cfg.max_rate,
                "-bufsize", cfg.buf_size,
                "-pix_fmt", cfg.pixel_format,
            ])

        # Faststart for streaming web playback
        if cfg.movflags:
            cmd.extend(["-movflags", cfg.movflags])

        # Audio Encoding Flags
        cmd.extend([
            "-c:a", cfg.audio_codec,
            "-b:a", cfg.audio_bitrate,
            "-ar", str(cfg.audio_samplerate),
            "-ac", str(cfg.audio_channels),
            str(output_path),
        ])

        return cmd

    # ---------------- Execution ----------------

    @classmethod
    def execute_render(
        cls,
        input_path: str,
        output_path: str,
        start_time: float,
        end_time: float,
        config: Optional[HDRenderConfig] = None,
        src_width: Optional[int] = None,
        src_height: Optional[int] = None,
        is_synthetic: bool = False,
        timeout_seconds: int = 300,
    ) -> HDRenderResult:
        """Execute single-pass FFmpeg HD rendering operation with comprehensive validation."""
        cfg = config or HDRenderConfig()
        out_p = Path(output_path).resolve()
        out_p.parent.mkdir(parents=True, exist_ok=True)

        cmd = cls.build_ffmpeg_render_command(
            input_path=input_path,
            output_path=str(out_p),
            start_time=start_time,
            end_time=end_time,
            config=cfg,
            src_width=src_width,
            src_height=src_height,
            is_synthetic=is_synthetic,
        )

        logger.info(f"[HD RENDERER] Executing single-pass render: {out_p.name} ({cfg.resolution}, {cfg.layout_style})")
        t_start = time.time()
        try:
            res = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
            )
            render_elapsed = round(time.time() - t_start, 2)

            if res.returncode != 0:
                err_excerpt = res.stderr[-800:] if res.stderr else "FFmpeg process failed with no output"
                logger.error(f"[HD RENDERER] FFmpeg failed with code {res.returncode}: {err_excerpt}")
                return HDRenderResult(
                    is_success=False,
                    output_path=str(out_p),
                    file_size_bytes=0,
                    duration_seconds=0.0,
                    render_time_seconds=render_elapsed,
                    width=cfg.target_dimensions[0],
                    height=cfg.target_dimensions[1],
                    ffmpeg_command=cmd,
                    error_message=f"FFmpeg error (code {res.returncode}): {err_excerpt}",
                )

            if not out_p.exists() or out_p.stat().st_size < 10 * 1024:
                return HDRenderResult(
                    is_success=False,
                    output_path=str(out_p),
                    file_size_bytes=out_p.stat().st_size if out_p.exists() else 0,
                    duration_seconds=0.0,
                    render_time_seconds=render_elapsed,
                    width=cfg.target_dimensions[0],
                    height=cfg.target_dimensions[1],
                    ffmpeg_command=cmd,
                    error_message="Rendered file is missing or suspiciously truncated (<10 KB).",
                )

            file_size = out_p.stat().st_size
            clip_duration = max(0.0, round(end_time - start_time, 2))

            logger.info(
                f"[HD RENDERER] Render complete in {render_elapsed}s: "
                f"{out_p.name} ({file_size / (1024*1024):.2f} MB)"
            )
            return HDRenderResult(
                is_success=True,
                output_path=str(out_p),
                file_size_bytes=file_size,
                duration_seconds=clip_duration,
                render_time_seconds=render_elapsed,
                width=cfg.target_dimensions[0],
                height=cfg.target_dimensions[1],
                ffmpeg_command=cmd,
                error_message=None,
            )

        except subprocess.TimeoutExpired:
            return HDRenderResult(
                is_success=False,
                output_path=str(out_p),
                file_size_bytes=0,
                duration_seconds=0.0,
                render_time_seconds=round(time.time() - t_start, 2),
                width=cfg.target_dimensions[0],
                height=cfg.target_dimensions[1],
                ffmpeg_command=cmd,
                error_message=f"FFmpeg render operation timed out after {timeout_seconds} seconds.",
            )
        except Exception as exc:
            return HDRenderResult(
                is_success=False,
                output_path=str(out_p),
                file_size_bytes=0,
                duration_seconds=0.0,
                render_time_seconds=round(time.time() - t_start, 2),
                width=cfg.target_dimensions[0],
                height=cfg.target_dimensions[1],
                ffmpeg_command=cmd,
                error_message=f"Unexpected render failure: {str(exc)}",
            )
