import asyncio
import json
import subprocess
from pathlib import Path
from app.db.session import get_async_session_maker
from sqlalchemy import text

async def inspect():
    async with get_async_session_maker()() as db:
        res = await db.execute(text("""
            SELECT r.id, r.candidate_id, r.output_file_path, r.resolution, 
                   r.is_synthetic, c.title_suggestion, 
                   s.title AS source_title, rr.permission_status, s.source_url,
                   s.id AS source_id, s.local_video_path
            FROM render_jobs r 
            JOIN candidate_clips c ON r.candidate_id = c.id 
            JOIN video_sources s ON r.source_id = s.id 
            LEFT JOIN rights_records rr ON s.id = rr.source_id
            WHERE r.status = 'completed' 
            ORDER BY r.id DESC
        """))
        rows = res.fetchall()
        print(f"Total Completed Render Jobs: {len(rows)}")
        for r in rows:
            path_str = r[2]
            p = Path(path_str) if path_str else None
            exists = p.exists() if p else False
            size = p.stat().st_size if exists else 0
            print("-" * 60)
            print(f"Render Job ID: {r[0]}")
            print(f"Candidate ID: {r[1]}")
            print(f"File Exists: {exists} ({size / (1024*1024):.2f} MB)")
            print(f"Path: {path_str}")
            print(f"Synthetic: {r[4]}")
            print(f"Title Suggestion: {r[5]}")
            print(f"Source: ID={r[9]}, Title='{r[6]}', PermStatus={r[7]}, LocalSourcePath='{r[10]}'")
            
            # If genuine and exists, run ffprobe
            if exists:
                print("\n  FFPROBE ANALYSIS:")
                cmd = [
                    "ffprobe", "-v", "error",
                    "-show_entries", "stream=width,height,codec_name,codec_type,r_frame_rate,duration,channels,sample_rate",
                    "-show_entries", "format=duration,size,bit_rate,format_name",
                    "-of", "json",
                    str(p)
                ]
                try:
                    probe_out = subprocess.check_output(cmd, text=True)
                    data = json.loads(probe_out)
                    streams = data.get("streams", [])
                    format_info = data.get("format", {})
                    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
                    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
                    
                    if v_stream:
                        print(f"  Video: {v_stream.get('codec_name')} | {v_stream.get('width')}x{v_stream.get('height')} | FPS={v_stream.get('r_frame_rate')}")
                    if a_stream:
                        print(f"  Audio: {a_stream.get('codec_name')} | Channels={a_stream.get('channels')} | SampleRate={a_stream.get('sample_rate')}")
                    print(f"  Duration: {float(format_info.get('duration', 0)):.2f}s | Bitrate: {int(format_info.get('bit_rate', 0))/1000:.0f} kbps")
                except Exception as e:
                    print(f"  FFprobe error: {e}")

if __name__ == "__main__":
    asyncio.run(inspect())
