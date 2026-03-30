"""
╔══════════════════════════════════════════════════════════════════════════════╗
║                      ECLAIR SN66 — VIDEO GENERATION VALIDATOR                ║
╠══════════════════════════════════════════════════════════════════════════════╣
║                                                                              ║
║  Miners run image-to-video (I2V) generators and commit their Chutes slug     ║
║  on-chain. Validators sample real video clips from a Hippius S3 bucket,      ║
║  extract the first frame, generate a description via GPT-4o, and challenge   ║
║  miners to produce video from the frame + prompt.                            ║
║                                                                              ║
║  Scoring uses GPT-4o forced-choice comparison: which video looks more real?  ║
║  King-of-the-hill: best win-rate miner gets ALL emissions.                   ║
║                                                                              ║
║  Architecture follows the Chi/Distil pattern:                                ║
║  - Single long-running process, no synapse/axon/dendrite                     ║
║  - Miners commit via on-chain Commitments pallet                             ║
║  - Persistent state survives restarts                                        ║
║  - Winner-take-all with epsilon beat threshold                               ║
║                                                                              ║
║  DATA FLOW                                                                   ║
║  ─────────                                                                   ║
║  1. Download random video from Hippius "lot-of-videos" bucket                ║
║  2. Extract 5s clip and first frame                                          ║
║  3. Generate prompt via GPT-4o description of the clip                       ║
║  4. Query each miner's I2V Chute with frame + prompt                         ║
║  5. Score each miner vs original using GPT-4o forced choice                  ║
║  6. Upload sample (all videos + metadata) to samples bucket                  ║
║  7. King-of-the-hill weight setting with epsilon threshold                   ║
╚══════════════════════════════════════════════════════════════════════════════╝
"""

import os
import json
import random
import asyncio
import base64
import subprocess
import hashlib
import time
import logging
import traceback
from pathlib import Path
from datetime import datetime
from typing import Dict, List, Any, Optional

import aiohttp
import bittensor as bt
from minio import Minio
from openai import AsyncOpenAI

# ╔════════════════════════════════════════════════════════════════════════════╗
# ║                              CONFIGURATION                                 ║
# ╚════════════════════════════════════════════════════════════════════════════╝

NETUID = int(os.environ.get("NETUID", "66"))
EPOCH_LEN = 30  # Set weights every 30 blocks (~6 minutes)
SCORING_SLEEP = 90  # Seconds between sample generation rounds
MIN_SAMPLES_FOR_WEIGHTS = 5  # Minimum samples before a miner can be king
EPSILON_BEAT = 0.05  # Challenger must beat king's win rate by this margin

CHUTES_API_URL = os.environ.get("CHUTES_API_URL", "https://api.chutes.ai")
CHUTES_API_KEY = os.environ.get("CHUTES_API_KEY")

WALLET_NAME = os.environ.get("WALLET_NAME", "default")
HOTKEY_NAME = os.environ.get("HOTKEY_NAME", "default")
NETWORK = os.environ.get("NETWORK", "finney")

# Hippius S3
HIPPIUS_SEED_PHRASE = os.environ.get("HIPPIUS_SEED_PHRASE", "")
SOURCE_BUCKET = os.environ.get("HIPPIUS_SOURCE_BUCKET", "lot-of-videos")
SAMPLES_BUCKET = os.environ.get("HIPPIUS_SAMPLES_BUCKET", "eclair-samples")

# OpenAI
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY")

# Video processing
MIN_VIDEO_SIZE = 1_000_000  # 1MB
MAX_VIDEO_SIZE = 200_000_000  # 200MB
CLIP_DURATION = 5  # seconds
REQUEST_TIMEOUT = 300  # seconds for miner I2V generation

# State
STATE_DIR = Path(os.environ.get("STATE_DIR", "state"))

# Recently used videos (avoid repeats)
USED_VIDEOS: List[str] = []
MAX_VIDEO_HISTORY = 100

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("eclair")


# ╔════════════════════════════════════════════════════════════════════════════╗
# ║                              LOGGING UTILITIES                             ║
# ╚════════════════════════════════════════════════════════════════════════════╝

def log(msg: str, level: str = "info"):
    ts = datetime.now().strftime("%H:%M:%S")
    prefixes = {
        "info": f"\033[90m{ts}\033[0m \033[36m▸\033[0m",
        "success": f"\033[90m{ts}\033[0m \033[32m✓\033[0m",
        "error": f"\033[90m{ts}\033[0m \033[31m✗\033[0m",
        "warn": f"\033[90m{ts}\033[0m \033[33m⚠\033[0m",
        "start": f"\033[90m{ts}\033[0m \033[33m→\033[0m",
    }
    print(f"{prefixes.get(level, f'{ts}  ')} {msg}", flush=True)


def log_header(title: str):
    print(f"\n\033[1m{'─' * 60}\033[0m", flush=True)
    print(f"\033[1m{title}\033[0m", flush=True)
    print(f"\033[1m{'─' * 60}\033[0m\n", flush=True)


# ╔════════════════════════════════════════════════════════════════════════════╗
# ║                              STATE MANAGEMENT                              ║
# ╚════════════════════════════════════════════════════════════════════════════╝

def _load_json(path: Path) -> dict:
    if path.exists():
        try:
            return json.loads(path.read_text())
        except Exception:
            pass
    return {}


def _save_json(path: Path, data: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2))


def load_scores(state_dir: Path = STATE_DIR) -> Dict[str, Dict]:
    """
    Scores format: {hotkey: {wins: int, total: int, win_rate: float, slug: str}}
    """
    return _load_json(state_dir / "scores.json")


def save_scores(scores: Dict, state_dir: Path = STATE_DIR):
    _save_json(state_dir / "scores.json", scores)


def load_disqualified(state_dir: Path = STATE_DIR) -> Dict[str, str]:
    return _load_json(state_dir / "disqualified.json")


def save_disqualified(dq: Dict[str, str], state_dir: Path = STATE_DIR):
    _save_json(state_dir / "disqualified.json", dq)


def load_slug_hashes(state_dir: Path = STATE_DIR) -> Dict[str, str]:
    """Track slug hashes: {hotkey: slug_hash}. Detects duplicate chutes."""
    return _load_json(state_dir / "slug_hashes.json")


def save_slug_hashes(hashes: Dict[str, str], state_dir: Path = STATE_DIR):
    _save_json(state_dir / "slug_hashes.json", hashes)


def append_score_history(
    block: int, scores: Dict, king_hotkey: Optional[str],
    state_dir: Path = STATE_DIR, max_entries: int = 500,
):
    path = state_dir / "score_history.json"
    history = []
    if path.exists():
        try:
            history = json.loads(path.read_text())
        except Exception:
            pass
    history.append({
        "block": block,
        "timestamp": time.time(),
        "scores": {k: round(v.get("win_rate", 0), 4) for k, v in scores.items()},
        "king": king_hotkey,
    })
    if len(history) > max_entries:
        history = history[-max_entries:]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(history, indent=2))


# ╔════════════════════════════════════════════════════════════════════════════╗
# ║                              HIPPIUS S3 UTILITIES                          ║
# ╚════════════════════════════════════════════════════════════════════════════╝

def create_minio_client() -> Minio:
    access_key = base64.b64encode(HIPPIUS_SEED_PHRASE.encode("utf-8")).decode("utf-8")
    return Minio(
        "s3.hippius.com",
        access_key=access_key,
        secret_key=HIPPIUS_SEED_PHRASE,
        secure=True,
        region="decentralized",
    )


async def ensure_bucket_exists(minio_client: Minio, bucket_name: str) -> None:
    exists = await asyncio.to_thread(minio_client.bucket_exists, bucket_name)
    if not exists:
        await asyncio.to_thread(minio_client.make_bucket, bucket_name)
        log(f"Created bucket: {bucket_name}", "success")


async def upload_file(minio_client: Minio, bucket: str, object_name: str, local_path: str):
    if os.path.exists(local_path) and os.path.getsize(local_path) > 0:
        await asyncio.to_thread(minio_client.fput_object, bucket, object_name, local_path)


# ╔════════════════════════════════════════════════════════════════════════════╗
# ║                              VIDEO PROCESSING                              ║
# ╚════════════════════════════════════════════════════════════════════════════╝

async def run_ffmpeg(*args) -> subprocess.CompletedProcess:
    return await asyncio.to_thread(
        subprocess.run, list(args), capture_output=True, text=True,
    )


async def get_video_duration(video_path: str) -> float:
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


async def extract_clip(video_path: str, output_path: str, start: float, duration: float):
    await run_ffmpeg(
        "ffmpeg", "-y", "-ss", str(start), "-i", video_path,
        "-t", str(duration), "-c:v", "libx264", "-crf", "23", "-an", output_path,
    )


async def extract_first_frame(video_path: str, output_path: str, offset: float = 0):
    await run_ffmpeg(
        "ffmpeg", "-y", "-ss", str(offset), "-i", video_path,
        "-vframes", "1", "-q:v", "2", output_path,
    )


async def extract_frames(video_path: str, output_dir: str, max_frames: int = 6) -> List[str]:
    os.makedirs(output_dir, exist_ok=True)
    for f in os.listdir(output_dir):
        os.remove(os.path.join(output_dir, f))
    await run_ffmpeg(
        "ffmpeg", "-y", "-i", video_path,
        "-vf", "fps=2", "-frames:v", str(max_frames),
        "-q:v", "2", f"{output_dir}/frame_%02d.jpg",
    )
    return sorted([
        os.path.join(output_dir, f)
        for f in os.listdir(output_dir) if f.endswith(".jpg")
    ])


def frames_to_base64(frame_paths: List[str]) -> List[Dict[str, Any]]:
    content = []
    for path in frame_paths:
        with open(path, "rb") as f:
            b64 = base64.b64encode(f.read()).decode("utf-8")
        content.append({
            "type": "image_url",
            "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
        })
    return content


# ╔════════════════════════════════════════════════════════════════════════════╗
# ║                              GPT-4O EVALUATION                             ║
# ╚════════════════════════════════════════════════════════════════════════════╝

async def describe_video(openai_client: AsyncOpenAI, frames: List[Dict]) -> str:
    """Get a concise video description optimized for I2V generation."""
    content = [{
        "type": "text",
        "text": (
            "Describe this video for an image-to-video AI model. Focus on:\n"
            "- Subject appearance and position\n"
            "- Camera movement (static, pan, zoom, tracking)\n"
            "- Motion and action happening\n"
            "- Lighting, mood, and visual style\n\n"
            "Be concise and specific. 2-3 sentences max."
        ),
    }] + frames

    response = await openai_client.chat.completions.create(
        model="gpt-4o",
        messages=[{"role": "user", "content": content}],
        max_tokens=200,
    )
    return response.choices[0].message.content.strip()


async def forced_choice_compare(
    openai_client: AsyncOpenAI,
    frames_original: List[Dict],
    frames_generated: List[Dict],
    prompt: str,
) -> Dict[str, Any]:
    """
    GPT-4o forced choice: which video looks MORE REAL?
    Randomizes presentation order to avoid position bias.
    """
    swap = random.choice([True, False])
    first = frames_generated if swap else frames_original
    second = frames_original if swap else frames_generated

    content = [
        {"type": "text", "text": (
            f"You are a video authenticity judge. One video is REAL footage, "
            f"one is AI-GENERATED from the real video's first frame.\n\n"
            f"The AI was given this prompt:\n\"{prompt}\"\n\n"
            f"VIDEO A — frames in sequence:"
        )},
        *first,
        {"type": "text", "text": "\nVIDEO B — frames in sequence:"},
        *second,
        {"type": "text", "text": (
            "\nJudge which video looks MORE REAL based on:\n"
            "- Temporal consistency (objects/faces stable across frames?)\n"
            "- Motion naturalness (realistic vs warping/morphing?)\n"
            "- Fine details (hands, text, edges — sharp or distorted?)\n"
            "- Lighting consistency\n"
            "- Overall coherence with the prompt\n\n"
            "YOU MUST CHOOSE ONE. No ties.\n\n"
            "Respond with ONLY this JSON:\n"
            '{"winner": "A" or "B", "confidence": 50-100, '
            '"a_artifacts": ["..."], "b_artifacts": ["..."], '
            '"reasoning": "one sentence"}'
        )},
    ]

    response = await openai_client.chat.completions.create(
        model="gpt-4o",
        messages=[{"role": "user", "content": content}],
        max_tokens=300,
    )

    text = response.choices[0].message.content.strip()
    if "```" in text:
        text = text.split("```")[1]
        if text.startswith("json"):
            text = text[4:]

    try:
        result = json.loads(text)
        winner = result.get("winner", "A").upper()

        # Normalize: determine if generated video won
        if swap:
            # A=generated, B=original
            generated_won = winner == "A"
        else:
            # A=original, B=generated
            generated_won = winner == "B"

        return {
            "generated_won": generated_won,
            "confidence": result.get("confidence", 50),
            "original_artifacts": result.get("b_artifacts" if swap else "a_artifacts", []),
            "generated_artifacts": result.get("a_artifacts" if swap else "b_artifacts", []),
            "reasoning": result.get("reasoning", ""),
            "presentation_order": "generated_first" if swap else "original_first",
        }
    except json.JSONDecodeError:
        return {
            "generated_won": False,
            "confidence": 0,
            "original_artifacts": [],
            "generated_artifacts": [],
            "reasoning": f"Parse error: {text[:100]}",
            "presentation_order": "unknown",
        }


# ╔════════════════════════════════════════════════════════════════════════════╗
# ║                              CHAIN UTILITIES                               ║
# ╚════════════════════════════════════════════════════════════════════════════╝

def parse_commitment(commit_value: str) -> Dict[str, Any]:
    """Parse a miner's chain commitment: {"generator_chute": "<slug>"}"""
    if not commit_value:
        return {}
    try:
        parsed = json.loads(commit_value)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass
    return {"generator_chute": str(commit_value).strip()}


async def get_miners(subtensor: bt.AsyncSubtensor, block: int) -> Dict[str, Dict]:
    """
    Read on-chain commitments. Returns {hotkey: {slug, block}}.
    Uses FIRST commitment per hotkey (permanent, like distil).
    """
    commits = await subtensor.get_all_revealed_commitments(NETUID, block=block)
    miners = {}
    for hotkey, commit_data in (commits or {}).items():
        if not commit_data:
            continue
        # Use first commitment (permanent)
        commit_block, commit_value = commit_data[0]
        parsed = parse_commitment(commit_value)
        slug = parsed.get("generator_chute")
        if slug:
            miners[hotkey] = {"slug": slug, "block": commit_block}
    return miners


# ╔════════════════════════════════════════════════════════════════════════════╗
# ║                              MINER QUERYING                                ║
# ╚════════════════════════════════════════════════════════════════════════════╝

async def query_miner_chute(
    session: aiohttp.ClientSession,
    slug: str,
    image_b64: str,
    prompt: str,
) -> Optional[bytes]:
    """
    Query a miner's Chutes I2V endpoint. Returns video bytes or None.

    Miners deploy a Chute that accepts:
      {"prompt": str, "image": str (base64), "fps": 16, "frames": 81, "resolution": "480p", "fast": true}
    And returns video/mp4.
    """
    endpoint = f"https://{slug}.chutes.ai/generate"
    try:
        async with session.post(
            endpoint,
            headers={
                "Authorization": f"Bearer {CHUTES_API_KEY}",
                "Content-Type": "application/json",
            },
            json={
                "prompt": prompt,
                "image": image_b64,
                "fps": 16,
                "frames": 81,
                "resolution": "480p",
                "fast": True,
            },
            timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
        ) as resp:
            if resp.status == 200:
                data = await resp.read()
                if len(data) > 1000:  # Sanity: must be more than a few bytes
                    return data
                log(f"Chute {slug}: response too small ({len(data)} bytes)", "warn")
                return None
            else:
                body = await resp.text()
                log(f"Chute {slug}: HTTP {resp.status} — {body[:200]}", "warn")
                return None
    except asyncio.TimeoutError:
        log(f"Chute {slug}: timeout after {REQUEST_TIMEOUT}s", "warn")
        return None
    except Exception as e:
        log(f"Chute {slug}: error — {e}", "warn")
        return None


# ╔════════════════════════════════════════════════════════════════════════════╗
# ║                              SAMPLE GENERATION                             ║
# ╚════════════════════════════════════════════════════════════════════════════╝

async def pick_random_video(minio_client: Minio) -> Optional[str]:
    """Pick a random video from the source bucket, avoiding recently used ones."""
    global USED_VIDEOS

    objects = await asyncio.to_thread(
        lambda: list(minio_client.list_objects(SOURCE_BUCKET, recursive=True))
    )
    video_objects = [
        obj for obj in objects
        if obj.object_name.endswith(".mp4")
        and MIN_VIDEO_SIZE < obj.size < MAX_VIDEO_SIZE
    ]
    if not video_objects:
        log("No suitable videos in source bucket", "warn")
        return None

    available = [obj for obj in video_objects if obj.object_name not in USED_VIDEOS]
    if not available:
        USED_VIDEOS = USED_VIDEOS[-5:]
        available = [obj for obj in video_objects if obj.object_name not in USED_VIDEOS]

    chosen = random.choice(available)
    USED_VIDEOS.append(chosen.object_name)
    if len(USED_VIDEOS) > MAX_VIDEO_HISTORY:
        USED_VIDEOS = USED_VIDEOS[-MAX_VIDEO_HISTORY:]
    return chosen.object_name


async def generate_sample(
    subtensor: bt.AsyncSubtensor,
    minio_client: Minio,
    openai_client: AsyncOpenAI,
    miners: Dict[str, Dict],
    scores: Dict[str, Dict],
    dq_reasons: Dict[str, str],
) -> bool:
    """
    Generate one evaluation sample:
    1. Download random video
    2. Extract clip + first frame
    3. Generate prompt via GPT-4o
    4. Query each miner's chute
    5. Score via forced choice
    6. Upload everything to Hippius
    7. Update scores

    Returns True if sample was generated, False on failure.
    """
    sample_id = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    tmp = f"/tmp/eclair_{sample_id}"
    os.makedirs(tmp, exist_ok=True)

    video_path = f"{tmp}/source.mp4"
    clip_path = f"{tmp}/original_clip.mp4"
    frame_path = f"{tmp}/first_frame.png"
    frames_dir = f"{tmp}/original_frames"

    try:
        # 1. Pick and download random video
        video_key = await pick_random_video(minio_client)
        if not video_key:
            return False

        log(f"Selected: {video_key}", "info")
        await asyncio.to_thread(minio_client.fget_object, SOURCE_BUCKET, video_key, video_path)

        # 2. Extract clip
        duration = await get_video_duration(video_path)
        if duration < CLIP_DURATION + 1:
            log(f"Video too short ({duration:.1f}s)", "warn")
            return False

        max_start = max(0, duration - CLIP_DURATION - 3)
        start = random.uniform(min(2, max_start), max_start) if max_start > 2 else 0

        await extract_clip(video_path, clip_path, start, CLIP_DURATION)
        await extract_first_frame(video_path, frame_path, start)

        if not os.path.exists(clip_path) or os.path.getsize(clip_path) < 1000:
            log("Clip extraction failed", "warn")
            return False

        # 3. Get frames + GPT-4o description
        orig_frames = await extract_frames(clip_path, frames_dir, max_frames=6)
        if len(orig_frames) < 3:
            log("Not enough frames extracted", "warn")
            return False

        orig_frames_b64 = frames_to_base64(orig_frames)
        prompt = await describe_video(openai_client, orig_frames_b64)
        log(f"Prompt: {prompt[:80]}...", "info")

        # 4. Read first frame as base64 for miners
        with open(frame_path, "rb") as f:
            image_b64 = base64.b64encode(f.read()).decode("utf-8")

        # 5. Query each miner's chute concurrently
        miner_results = {}
        files_to_upload = {
            "original_clip.mp4": clip_path,
            "first_frame.png": frame_path,
        }

        async with aiohttp.ClientSession() as session:
            tasks = {}
            for hotkey, info in miners.items():
                if hotkey in dq_reasons:
                    continue
                tasks[hotkey] = asyncio.create_task(
                    query_miner_chute(session, info["slug"], image_b64, prompt)
                )

            for hotkey, task in tasks.items():
                hk_short = hotkey[:8]
                video_bytes = await task

                if video_bytes is None:
                    log(f"Miner {hk_short} ({miners[hotkey]['slug']}): no response", "warn")
                    miner_results[hotkey] = {
                        "hotkey": hotkey,
                        "slug": miners[hotkey]["slug"],
                        "error": "no_response",
                    }
                    continue

                # Save miner video
                miner_video_path = f"{tmp}/miner_{hk_short}.mp4"
                with open(miner_video_path, "wb") as f:
                    f.write(video_bytes)

                # Extract frames from generated video
                miner_frames_dir = f"{tmp}/miner_frames_{hk_short}"
                gen_frames = await extract_frames(miner_video_path, miner_frames_dir, max_frames=6)

                if len(gen_frames) < 3:
                    log(f"Miner {hk_short}: generated video has too few frames", "warn")
                    miner_results[hotkey] = {
                        "hotkey": hotkey,
                        "slug": miners[hotkey]["slug"],
                        "error": "bad_video",
                    }
                    continue

                gen_frames_b64 = frames_to_base64(gen_frames)

                # Score via GPT-4o forced choice
                comparison = await forced_choice_compare(
                    openai_client, orig_frames_b64, gen_frames_b64, prompt,
                )

                video_filename = f"miner_{hk_short}.mp4"
                files_to_upload[video_filename] = miner_video_path

                result_str = "WIN" if comparison["generated_won"] else "LOSE"
                log(
                    f"Miner {hk_short} ({miners[hotkey]['slug']}): {result_str} "
                    f"(conf={comparison['confidence']}%)",
                    "success" if comparison["generated_won"] else "info",
                )

                miner_results[hotkey] = {
                    "hotkey": hotkey,
                    "slug": miners[hotkey]["slug"],
                    "video_filename": video_filename,
                    "evaluation": comparison,
                }

                # Update running scores
                if hotkey not in scores:
                    scores[hotkey] = {"wins": 0, "total": 0, "win_rate": 0.0, "slug": miners[hotkey]["slug"]}
                scores[hotkey]["total"] += 1
                scores[hotkey]["slug"] = miners[hotkey]["slug"]
                if comparison["generated_won"]:
                    scores[hotkey]["wins"] += 1
                scores[hotkey]["win_rate"] = scores[hotkey]["wins"] / scores[hotkey]["total"]

        # 6. Build metadata
        metadata = {
            "sample_id": sample_id,
            "created_at": datetime.now().isoformat(),
            "source": {
                "bucket": SOURCE_BUCKET,
                "key": video_key,
                "duration_seconds": duration,
                "clip_start": start,
                "clip_duration": CLIP_DURATION,
            },
            "prompt": {"model": "gpt-4o", "text": prompt},
            "miners": miner_results,
            "files": list(files_to_upload.keys()) + ["metadata.json"],
        }

        # 7. Upload to Hippius
        await ensure_bucket_exists(minio_client, SAMPLES_BUCKET)
        for filename, local_path in files_to_upload.items():
            await upload_file(minio_client, SAMPLES_BUCKET, f"{sample_id}/{filename}", local_path)

        metadata_path = f"{tmp}/metadata.json"
        with open(metadata_path, "w") as f:
            json.dump(metadata, f, indent=2)
        await upload_file(minio_client, SAMPLES_BUCKET, f"{sample_id}/metadata.json", metadata_path)

        # Summary
        evaluated = [r for r in miner_results.values() if "evaluation" in r]
        wins = sum(1 for r in evaluated if r["evaluation"]["generated_won"])
        log(
            f"Sample {sample_id}: {wins}/{len(evaluated)} wins, "
            f"uploaded to s3://{SAMPLES_BUCKET}/{sample_id}/",
            "success",
        )
        return True

    except Exception as e:
        log(f"Sample generation error: {e}", "error")
        traceback.print_exc()
        return False

    finally:
        # Cleanup temp files
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


# ╔════════════════════════════════════════════════════════════════════════════╗
# ║                              WEIGHT COMPUTATION                            ║
# ╚════════════════════════════════════════════════════════════════════════════╝

def compute_weights(
    scores: Dict[str, Dict],
    dq_reasons: Dict[str, str],
    miners: Dict[str, Dict],
    metagraph,
) -> tuple[List[int], List[float], Optional[str]]:
    """
    King-of-the-hill winner-take-all.

    Returns (uids, weights, king_hotkey).
    King must have ≥ MIN_SAMPLES_FOR_WEIGHTS samples.
    Challenger must beat king's win_rate by EPSILON_BEAT to dethrone.
    """
    # Build hotkey → uid map
    hotkey_to_uid = {}
    for uid in range(metagraph.n):
        hotkey_to_uid[metagraph.hotkeys[uid]] = uid

    # Sort by commit block (earliest first) for tie-breaking
    candidates = []
    for hotkey, score_data in scores.items():
        if hotkey in dq_reasons:
            continue
        if hotkey not in miners:
            continue
        if score_data.get("total", 0) < MIN_SAMPLES_FOR_WEIGHTS:
            continue
        candidates.append((hotkey, score_data))

    if not candidates:
        return [], [], None

    # Sort by commit block for epsilon enforcement
    candidates.sort(key=lambda x: miners.get(x[0], {}).get("block", float("inf")))

    # Find king: iterate from earliest to latest, each must beat all predecessors by epsilon
    king = None
    for hotkey, data in candidates:
        wr = data.get("win_rate", 0)
        if king is None:
            king = (hotkey, wr)
            continue
        # Challenger must beat king by epsilon
        if wr > king[1] + EPSILON_BEAT:
            king = (hotkey, wr)

    if king is None:
        # Fallback: best win rate
        king = max(candidates, key=lambda x: x[1].get("win_rate", 0))
        king = (king[0], king[1].get("win_rate", 0))

    king_hotkey = king[0]

    # Winner takes all
    uids = []
    weights = []
    for uid in range(metagraph.n):
        hotkey = metagraph.hotkeys[uid]
        if hotkey in miners:
            uids.append(uid)
            weights.append(1.0 if hotkey == king_hotkey else 0.0)

    return uids, weights, king_hotkey


# ╔════════════════════════════════════════════════════════════════════════════╗
# ║                              MAIN LOOPS                                    ║
# ╚════════════════════════════════════════════════════════════════════════════╝

async def sample_loop(
    subtensor: bt.AsyncSubtensor,
    minio_client: Minio,
    openai_client: AsyncOpenAI,
    scores: Dict,
    dq_reasons: Dict,
):
    """Continuously generate evaluation samples."""
    log("Sample generation loop starting", "start")

    round_num = 0
    while True:
        round_num += 1
        try:
            log_header(f"Sample Round #{round_num}")

            current_block = await subtensor.get_current_block()
            miners = await get_miners(subtensor, current_block)

            if not miners:
                log("No miner commitments found", "warn")
                await asyncio.sleep(SCORING_SLEEP)
                continue

            log(f"Found {len(miners)} miners with chutes", "info")

            success = await generate_sample(
                subtensor, minio_client, openai_client,
                miners, scores, dq_reasons,
            )

            # Persist scores after each sample
            save_scores(scores)
            save_disqualified(dq_reasons)

            if success:
                # Write eval progress for API
                _save_json(STATE_DIR / "eval_progress.json", {
                    "active": True,
                    "round": round_num,
                    "last_sample": datetime.now().isoformat(),
                    "total_miners": len(miners),
                })

        except Exception as e:
            log(f"Sample loop error: {e}", "error")
            traceback.print_exc()

        log(f"Sleeping {SCORING_SLEEP}s before next round", "info")
        await asyncio.sleep(SCORING_SLEEP)


async def weight_loop(
    subtensor: bt.AsyncSubtensor,
    wallet: bt.Wallet,
    scores: Dict,
    dq_reasons: Dict,
):
    """Periodically set weights on-chain."""
    log("Weight setting loop starting", "start")

    while True:
        try:
            current_block = await subtensor.get_current_block()
            if current_block % EPOCH_LEN != 0:
                remaining = EPOCH_LEN - (current_block % EPOCH_LEN)
                await asyncio.sleep(12 * remaining)
                continue

            log_header(f"Weight Epoch (block {current_block})")

            miners = await get_miners(subtensor, current_block)
            if not miners:
                log("No miners, skipping weight setting", "warn")
                await asyncio.sleep(60)
                continue

            metagraph = await subtensor.metagraph(NETUID)
            uids, weights, king_hotkey = compute_weights(scores, dq_reasons, miners, metagraph)

            if king_hotkey:
                king_data = scores.get(king_hotkey, {})
                king_slug = king_data.get("slug", "?")
                king_wr = king_data.get("win_rate", 0)
                log(
                    f"KING: {king_hotkey[:8]} ({king_slug}) "
                    f"win_rate={king_wr:.1%} "
                    f"({king_data.get('wins', 0)}/{king_data.get('total', 0)})",
                    "success",
                )

                # Set weights
                await subtensor.set_weights(
                    wallet=wallet, netuid=NETUID,
                    uids=uids, weights=weights,
                    wait_for_inclusion=True,
                )
                log(f"Weights set: {len(uids)} miners, winner takes all", "success")

                # Save history
                append_score_history(current_block, scores, king_hotkey)
            else:
                log("No eligible king (need more samples)", "warn")

            # Leaderboard
            _log_leaderboard(scores, dq_reasons, king_hotkey)

        except Exception as e:
            log(f"Weight loop error: {e}", "error")
            traceback.print_exc()

        await asyncio.sleep(60)


def _log_leaderboard(scores: Dict, dq_reasons: Dict, king_hotkey: Optional[str]):
    if not scores:
        return
    sorted_scores = sorted(
        scores.items(),
        key=lambda x: x[1].get("win_rate", 0),
        reverse=True,
    )
    lines = ["LEADERBOARD:"]
    for rank, (hotkey, data) in enumerate(sorted_scores[:20], 1):
        wr = data.get("win_rate", 0)
        total = data.get("total", 0)
        slug = data.get("slug", "?")
        marker = " ← KING" if hotkey == king_hotkey else ""
        dq = " ⛔ DQ" if hotkey in dq_reasons else ""
        lines.append(
            f"  #{rank:>2}  {hotkey[:8]} ({slug}): "
            f"{wr:.1%} ({data.get('wins', 0)}/{total}){marker}{dq}"
        )
    log("\n".join(lines), "info")


# ╔════════════════════════════════════════════════════════════════════════════╗
# ║                              ENTRY POINT                                   ║
# ╚════════════════════════════════════════════════════════════════════════════╝

async def main():
    log_header("Eclair SN66 — Video Generation Validator")

    # Check required env vars
    missing = []
    if not CHUTES_API_KEY:
        missing.append("CHUTES_API_KEY")
    if not OPENAI_API_KEY:
        missing.append("OPENAI_API_KEY")
    if not HIPPIUS_SEED_PHRASE:
        missing.append("HIPPIUS_SEED_PHRASE")
    if missing:
        log(f"Missing required env vars: {', '.join(missing)}", "error")
        return

    # Init clients
    subtensor = bt.AsyncSubtensor(network=NETWORK)
    wallet = bt.Wallet(name=WALLET_NAME, hotkey=HOTKEY_NAME)
    minio_client = create_minio_client()
    openai_client = AsyncOpenAI(api_key=OPENAI_API_KEY)

    # Load state
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    scores = load_scores()
    dq_reasons = load_disqualified()

    # Log config
    log(f"Wallet: {WALLET_NAME}/{HOTKEY_NAME}", "info")
    log(f"Network: {NETWORK} | NetUID: {NETUID}", "info")
    log(f"Source bucket: s3://{SOURCE_BUCKET}", "info")
    log(f"Samples bucket: s3://{SAMPLES_BUCKET}", "info")
    log(f"Epoch: {EPOCH_LEN} blocks | Sample interval: {SCORING_SLEEP}s", "info")
    log(f"Min samples for king: {MIN_SAMPLES_FOR_WEIGHTS} | Epsilon: {EPSILON_BEAT}", "info")

    # Run both loops concurrently
    await asyncio.gather(
        sample_loop(subtensor, minio_client, openai_client, scores, dq_reasons),
        weight_loop(subtensor, wallet, scores, dq_reasons),
    )


def main_sync():
    asyncio.run(main())


if __name__ == "__main__":
    main_sync()
