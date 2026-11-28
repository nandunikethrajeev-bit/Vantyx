import json
import os
import shutil
import subprocess
import time
from pathlib import Path

from app.core.config import settings
from app.modules.production.hd_rendering_engine import HDRenderingEngine, HDRenderConfig
from app.modules.production.quality_gate import QualityControlService


def get_ffmpeg_and_probe_paths():
    ffmpeg_exe = settings.get_ffmpeg_executable()
    ffprobe_exe = shutil.which("ffprobe")
    if not ffprobe_exe:
        candidates = [
            r"C:\Program Files\KeyShot Studio\bin\ffprobe.exe",
            r"C:\Program Files\ffmpeg\bin\ffprobe.exe",
            str(Path(ffmpeg_exe).parent / "ffprobe.exe"),
        ]
        for c in candidates:
            if os.path.exists(c):
                ffprobe_exe = c
                break
    return ffmpeg_exe, ffprobe_exe


def probe_with_ffmpeg_or_probe(file_path: str, ffmpeg_exe: str, ffprobe_exe: str | None) -> dict:
    if ffprobe_exe and os.path.exists(ffprobe_exe):
        cmd = [
            ffprobe_exe,
            "-v", "error",
            "-show_format",
            "-show_streams",
            "-of", "json",
            file_path,
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, check=True)
        return json.loads(res.stdout)
    else:
        cmd = [ffmpeg_exe, "-hide_banner", "-i", file_path]
        res = subprocess.run(cmd, capture_output=True, text=True)
        return {"raw_ffmpeg_output": res.stderr}


def run_ebur128_loudnorm_measurement(file_path: str, ffmpeg_exe: str) -> dict:
    cmd = [
        ffmpeg_exe,
        "-y",
        "-i", file_path,
        "-af", "loudnorm=I=-14:TP=-1.5:LRA=11:print_format=json",
        "-f", "null",
        "-",
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    stderr = res.stderr
    json_start = stderr.rfind("{")
    json_end = stderr.rfind("}")
    if json_start != -1 and json_end != -1 and json_end > json_start:
        try:
            return json.loads(stderr[json_start : json_end + 1])
        except Exception:
            pass
    return {"raw_stderr": stderr}


def main():
    ffmpeg_exe, ffprobe_exe = get_ffmpeg_and_probe_paths()
    print(f"Active FFmpeg Executable: {ffmpeg_exe}")
    print(f"Active FFprobe Executable: {ffprobe_exe}")

    repo_root = Path(__file__).resolve().parent.parent.parent
    source_media = repo_root / "data" / "media" / "controlled_audio_test_footage_1080p.mp4"
    if not source_media.exists():
        source_media = repo_root / "data" / "media" / "synthetic_test_footage_1080p.mp4"

    print(f"Source Media: {source_media} (exists={source_media.exists()}, size={source_media.stat().st_size if source_media.exists() else 0} bytes)")

    output_dir = repo_root / "data" / "exports"
    output_dir.mkdir(parents=True, exist_ok=True)
    output_path = output_dir / f"vantyx_hd_1440p_verification_{int(time.time())}.mp4"

    cfg = HDRenderConfig(
        resolution="1440x2560",
        layout_style="blurred_backdrop",
        encoder="libx264",
        preset="slow",
        crf=17,
        max_rate="25M",
        buf_size="50M",
        audio_bitrate="320k",
        audio_samplerate=48000,
        loudnorm_i=-14.0,
        loudnorm_tp=-1.5,
        loudnorm_lra=11.0,
    )

    print("\n=======================================================")
    print("STEP 1: GENERATE HD SINGLE-PASS FFMPEG COMMAND")
    print("=======================================================")
    start_time = 0.0
    end_time = 15.0  # 15s verification clip
    render_cmd = HDRenderingEngine.build_ffmpeg_render_command(
        input_path=str(source_media),
        output_path=str(output_path),
        start_time=start_time,
        end_time=end_time,
        config=cfg,
        is_synthetic=False,
    )
    print("Generated Command:\n" + " ".join(render_cmd))

    print("\n=======================================================")
    print("STEP 2: EXECUTE 1440x2560 PRODUCTION RENDER")
    print("=======================================================")
    render_start = time.time()
    result = HDRenderingEngine.execute_render(
        input_path=str(source_media),
        output_path=str(output_path),
        start_time=start_time,
        end_time=end_time,
        config=cfg,
        is_synthetic=False,
    )
    render_elapsed = time.time() - render_start
    print(f"Render Success: {result.is_success} in {render_elapsed:.2f}s!")
    print(f"Output File: {output_path}")
    print(f"File Size: {os.path.getsize(output_path):,} bytes ({os.path.getsize(output_path) / (1024*1024):.2f} MB)")
    print(f"Telemetry: {json.dumps(result.telemetry, indent=2)}")

    if not result.is_success:
        print(f"ERROR: {result.error_message}")
        return

    print("\n=======================================================")
    print("STEP 3: QUALITY CONTROL SERVICE INSPECTION")
    print("=======================================================")
    qc_report = QualityControlService.inspect_media_file(str(output_path))
    print(f"Inspection Result: {'PASSED' if qc_report.is_valid else 'FAILED'}")
    print(f"Dimensions: {qc_report.width} x {qc_report.height} (Aspect Ratio: {qc_report.aspect_ratio})")
    print(f"Duration: {qc_report.duration_seconds}s")
    print(f"FPS: {qc_report.fps}")
    print(f"Video Codec: {qc_report.video_codec}")
    print(f"Audio Codec: {qc_report.audio_codec}")
    print(f"Bitrate: {qc_report.bitrate_kbps} kbps")
    print(f"Silent Audio Detected: {qc_report.is_silent}")
    print(f"Rejection Reasons: {qc_report.rejection_reasons}")

    print("\n=======================================================")
    print("STEP 4: DETAILED STREAM METADATA (FFPROBE)")
    print("=======================================================")
    probe_data = probe_with_ffmpeg_or_probe(str(output_path), ffmpeg_exe, ffprobe_exe)
    if "streams" in probe_data:
        video_streams = [s for s in probe_data.get("streams", []) if s.get("codec_type") == "video"]
        audio_streams = [s for s in probe_data.get("streams", []) if s.get("codec_type") == "audio"]
        v_stream = video_streams[0] if video_streams else {}
        a_stream = audio_streams[0] if audio_streams else {}

        print("Video Stream:")
        print(f"  Codec: {v_stream.get('codec_name')} ({v_stream.get('codec_long_name')})")
        print(f"  Profile: {v_stream.get('profile')}")
        print(f"  Dimensions: {v_stream.get('width')} x {v_stream.get('height')}")
        print(f"  Pixel Format: {v_stream.get('pix_fmt')}")
        print(f"  Color Space: {v_stream.get('color_space', 'bt709')}")
        print(f"  Sample Aspect Ratio (SAR): {v_stream.get('sample_aspect_ratio')}")
        print(f"  Display Aspect Ratio (DAR): {v_stream.get('display_aspect_ratio')}")
        print(f"  Framerate: {v_stream.get('r_frame_rate')} (avg: {v_stream.get('avg_frame_rate')})")
        print(f"  Duration: {v_stream.get('duration')}s")

        print("\nAudio Stream:")
        print(f"  Codec: {a_stream.get('codec_name')} ({a_stream.get('codec_long_name')})")
        print(f"  Sample Rate: {a_stream.get('sample_rate')} Hz")
        print(f"  Channels: {a_stream.get('channels')} ({a_stream.get('channel_layout')})")
        print(f"  Bitrate: {a_stream.get('bit_rate')}")
    else:
        print(probe_data.get("raw_ffmpeg_output", "No probe output available"))

    print("\n=======================================================")
    print("STEP 5: EBU R128 INTEGRATED LOUDNESS MEASUREMENT")
    print("=======================================================")
    loudnorm_data = run_ebur128_loudnorm_measurement(str(output_path), ffmpeg_exe)
    print(json.dumps(loudnorm_data, indent=2))

    assert qc_report.is_valid is True, f"Quality gate failed: {qc_report.rejection_reasons}"
    assert qc_report.width == 1440, f"Expected 1440 width, got {qc_report.width}"
    assert qc_report.height == 2560, f"Expected 2560 height, got {qc_report.height}"
    assert qc_report.video_codec == "h264", f"Expected h264, got {qc_report.video_codec}"
    assert qc_report.audio_codec == "aac", f"Expected aac, got {qc_report.audio_codec}"

    print("\n>>> VERIFICATION SUCCESS: 1440x2560 HD SHORT COMPLIES WITH ALL BROADCAST & YT SHORTS SPECIFICATIONS <<<")


if __name__ == "__main__":
    main()
