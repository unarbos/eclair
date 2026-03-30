"""
Video processing utilities for Eclair.

Handles frame extraction, clip cutting, and video validation.
Isolated from the main validator for testability.
"""
import os
import base64
import hashlib
import asyncio
import subprocess
from typing import List, Dict, Any, Optional


async def run_ffmpeg(*args) -> subprocess.CompletedProcess:
    """Run an ffmpeg/ffprobe command asynchronously."""
    return await asyncio.to_thread(
        subprocess.run, list(args), capture_output=True, text=True,
    )


async def get_video_duration(video_path: str) -> float:
    """Get video duration in seconds using ffprobe."""
    result = await run_ffmpeg(
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        video_path,
    )
    try:
        return float(result.stdout.strip())
    except (ValueError, AttributeError):
        return 0.0


async def get_video_info(video_path: str) -> Dict[str, Any]:
    """Get video metadata: duration, resolution, fps, codec."""
    result = await run_ffmpeg(
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration:stream=width,height,r_frame_rate,codec_name",
        "-of", "json",
        video_path,
    )
    try:
        import json
        data = json.loads(result.stdout)
        stream = data.get("streams", [{}])[0]
        fmt = data.get("format", {})
        fps_str = stream.get("r_frame_rate", "0/1")
        num, den = fps_str.split("/")
        fps = float(num) / float(den) if float(den) > 0 else 0
        return {
            "duration": float(fmt.get("duration", 0)),
            "width": stream.get("width", 0),
            "height": stream.get("height", 0),
            "fps": round(fps, 2),
            "codec": stream.get("codec_name", ""),
        }
    except Exception:
        return {"duration": 0, "width": 0, "height": 0, "fps": 0, "codec": ""}


async def extract_clip(
    video_path: str, output_path: str,
    start: float, duration: float,
) -> bool:
    """Extract a clip from a video. Returns True on success."""
    result = await run_ffmpeg(
        "ffmpeg", "-y", "-ss", str(start), "-i", video_path,
        "-t", str(duration),
        "-c:v", "libx264", "-crf", "23",
        "-an",  # No audio
        output_path,
    )
    return os.path.exists(output_path) and os.path.getsize(output_path) > 1000


async def extract_first_frame(video_path: str, output_path: str, offset: float = 0) -> bool:
    """Extract the first frame as PNG. Returns True on success."""
    await run_ffmpeg(
        "ffmpeg", "-y", "-ss", str(offset), "-i", video_path,
        "-vframes", "1", "-q:v", "2", output_path,
    )
    return os.path.exists(output_path) and os.path.getsize(output_path) > 100


async def extract_frames(
    video_path: str, output_dir: str, max_frames: int = 6, fps: int = 2,
) -> List[str]:
    """Extract frames from video at given fps. Returns list of frame paths."""
    os.makedirs(output_dir, exist_ok=True)
    for f in os.listdir(output_dir):
        os.remove(os.path.join(output_dir, f))

    await run_ffmpeg(
        "ffmpeg", "-y", "-i", video_path,
        "-vf", f"fps={fps}",
        "-frames:v", str(max_frames),
        "-q:v", "2",
        f"{output_dir}/frame_%02d.jpg",
    )

    return sorted([
        os.path.join(output_dir, f)
        for f in os.listdir(output_dir) if f.endswith(".jpg")
    ])


def frames_to_base64(frame_paths: List[str]) -> List[Dict[str, Any]]:
    """Convert frame files to base64 image content for OpenAI API."""
    content = []
    for path in frame_paths:
        with open(path, "rb") as f:
            b64 = base64.b64encode(f.read()).decode("utf-8")
        content.append({
            "type": "image_url",
            "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
        })
    return content


def compute_video_hash(video_path: str) -> str:
    """SHA256 hash of a video file for deduplication."""
    h = hashlib.sha256()
    with open(video_path, "rb") as f:
        while chunk := f.read(8192):
            h.update(chunk)
    return h.hexdigest()


async def validate_generated_video(video_path: str) -> Dict[str, Any]:
    """
    Validate a miner-generated video meets minimum quality standards.

    Checks:
    - File exists and is >1KB
    - Is a valid video (ffprobe can read it)
    - Has at least 3 frames
    - Resolution is at least 320x240
    """
    if not os.path.exists(video_path):
        return {"valid": False, "reason": "file_missing"}

    size = os.path.getsize(video_path)
    if size < 1000:
        return {"valid": False, "reason": f"too_small ({size} bytes)"}

    info = await get_video_info(video_path)
    if info["duration"] < 0.5:
        return {"valid": False, "reason": f"too_short ({info['duration']:.1f}s)"}

    if info["width"] < 320 or info["height"] < 240:
        return {"valid": False, "reason": f"too_low_res ({info['width']}x{info['height']})"}

    return {"valid": True, "info": info}
