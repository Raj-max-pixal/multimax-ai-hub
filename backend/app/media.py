"""
Media Module — Free image, video, and voice generation.

- Images: Pollinations.ai. Free with no signup, paced to its documented
  1-image-per-45-seconds-per-IP limit; an optional free API key
  (POLLINATIONS_API_KEY) lifts that to ~20/minute.
- Narration: pyttsx3 (fully offline, local text-to-speech).
- Video: AI storyboard (Ollama) + generated scene images + narration + ffmpeg
  assembly into a real, downloadable .mp4 with burned-in subtitles.
- Voice chat: text transcript -> Ollama reply (speech capture/playback stays
  in the browser, which is also free and unlimited).

Everything here runs with free tools only — no paid API keys required.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse

from app.core.config import get_settings
from app.core.logger import get_logger

logger = get_logger("app.media")

POLLINATIONS_FREE_BASE = "https://image.pollinations.ai/prompt"
POLLINATIONS_KEYED_BASE = "https://gen.pollinations.ai/image"
SIZE_MAP: Dict[str, Tuple[int, int]] = {
    "square": (1024, 1024),
    "wide": (1280, 720),
    "portrait": (768, 1344),
}
MEDIA_CATEGORIES = {"images", "videos", "audio"}

# Pollinations' no-key tier is documented as "one image per 45 seconds per
# IP" — every request (even concurrent ones) goes through this single
# throttle so the whole process never exceeds that shared limit. With a free
# API key the limit is far higher (~20/min), so keyed calls use a much
# shorter spacing instead.
_POLLINATIONS_THROTTLE_LOCK = asyncio.Lock()
_POLLINATIONS_LAST_CALL_AT = 0.0
_POLLINATIONS_MIN_INTERVAL_NO_KEY = 46.0
_POLLINATIONS_MIN_INTERVAL_KEYED = 3.2
_POLLINATIONS_RETRYABLE_STATUS = {429, 500, 502, 503}


async def _wait_for_pollinations_turn(min_interval: float) -> None:
    global _POLLINATIONS_LAST_CALL_AT
    async with _POLLINATIONS_THROTTLE_LOCK:
        now = asyncio.get_event_loop().time()
        remaining = _POLLINATIONS_LAST_CALL_AT + min_interval - now
        if remaining > 0:
            await asyncio.sleep(remaining)
        _POLLINATIONS_LAST_CALL_AT = asyncio.get_event_loop().time()


def _media_root() -> Path:
    base = Path(get_settings().UPLOAD_DIR or "./uploads") / "media"
    base.mkdir(parents=True, exist_ok=True)
    return base


def _media_dir(category: str) -> Path:
    path = _media_root() / category
    path.mkdir(parents=True, exist_ok=True)
    return path


def _media_url(category: str, filename: str) -> str:
    return f"/api/media/{category}/{filename}"


def _save_bytes(category: str, data: bytes, ext: str) -> Tuple[str, Path]:
    filename = f"{uuid.uuid4().hex}.{ext}"
    path = _media_dir(category) / filename
    path.write_bytes(data)
    return filename, path


async def _fetch_pollinations_image(
    prompt: str, width: int, height: int, seed: Optional[int] = None
) -> bytes:
    """Fetch a free AI image from Pollinations.ai.

    Uses the no-key free tier (paced to its documented 1-image-per-45s-per-IP
    limit) unless a free POLLINATIONS_API_KEY is configured, in which case it
    uses the keyed endpoint at a much shorter, still-free pace.
    """
    api_key = get_settings().POLLINATIONS_API_KEY.strip()
    encoded = quote(prompt[:800])
    params = f"width={width}&height={height}&nologo=true"
    if seed is not None:
        params += f"&seed={seed}"

    if api_key:
        url = f"{POLLINATIONS_KEYED_BASE}/{encoded}?{params}"
        headers = {"Authorization": f"Bearer {api_key}"}
        min_interval = _POLLINATIONS_MIN_INTERVAL_KEYED
    else:
        url = f"{POLLINATIONS_FREE_BASE}/{encoded}?{params}"
        headers = {}
        min_interval = _POLLINATIONS_MIN_INTERVAL_NO_KEY

    last_error: Optional[Exception] = None
    for attempt in range(3):
        await _wait_for_pollinations_turn(min_interval)
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(90.0, connect=15.0)) as client:
                response = await client.get(url, headers=headers)
            if response.status_code in _POLLINATIONS_RETRYABLE_STATUS:
                last_error = httpx.HTTPStatusError(
                    f"{response.status_code} from Pollinations (attempt {attempt + 1}/3)",
                    request=response.request,
                    response=response,
                )
                logger.warning(f"Pollinations returned {response.status_code}, retrying...")
                continue
            response.raise_for_status()
            return response.content
        except httpx.HTTPError as e:
            last_error = e

    assert last_error is not None
    raise last_error


def _get_ai_manager(app: FastAPI) -> Optional[Any]:
    state = getattr(app.state, "multimax", None)
    return getattr(state, "ai_manager", None) if state else None


async def _ai_complete(app: FastAPI, model: str, prompt: str, system_prompt: str) -> str:
    """Run a one-shot completion, preferring fast free cloud providers
    (gemini -> groq -> deepseek) ahead of local Ollama, with a final direct
    Ollama HTTP fallback if the AI manager itself is unavailable."""
    ai_manager = _get_ai_manager(app)
    if ai_manager:
        try:
            from app.ai.base import GenerationRequest

            request = GenerationRequest(
                model=model,
                messages=[{"role": "user", "content": prompt}],
                system_prompt=system_prompt,
            )
            response = await ai_manager.generate_auto(request)
            return response.content
        except Exception as e:  # noqa: BLE001
            logger.warning(f"AI manager completion failed, falling back: {e}")

    ollama_url = get_settings().ollama_url
    async with httpx.AsyncClient(timeout=httpx.Timeout(120.0)) as client:
        res = await client.post(
            f"{ollama_url}/api/chat",
            json={
                "model": model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": prompt},
                ],
                "stream": False,
            },
        )
        res.raise_for_status()
        data = res.json()
        return data.get("message", {}).get("content") or data.get("response") or ""


# --------------------------------------------------------------------------- #
# Video storyboard generation
# --------------------------------------------------------------------------- #

def _scene_count(duration_seconds: int) -> int:
    return max(3, min(6, duration_seconds // 12 or 3))


def _parse_scene_json(raw: str) -> List[Dict[str, str]]:
    """Extract a JSON array of {visual, narration} objects from free-form
    model output (small local models often wrap JSON in prose or fences)."""
    start, end = raw.find("["), raw.rfind("]")
    if start == -1 or end == -1 or end <= start:
        return []
    try:
        data = json.loads(raw[start : end + 1])
    except json.JSONDecodeError:
        return []

    scenes: List[Dict[str, str]] = []
    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict):
                visual = str(item.get("visual") or "").strip()
                narration = str(item.get("narration") or "").strip()
                if visual and narration:
                    scenes.append({"visual": visual, "narration": narration})
    return scenes


async def _generate_storyboard(
    app: FastAPI, prompt: str, style: str, duration_seconds: int, model: str
) -> Tuple[List[Dict[str, str]], str]:
    """Return (scenes, full_plan_markdown). Each scene has visual + narration."""
    num_scenes = _scene_count(duration_seconds)
    instruction = (
        f"Create a {style} video storyboard, {duration_seconds} seconds long, for this idea:\n"
        f"{prompt}\n\n"
        f"Respond with ONLY a JSON array of exactly {num_scenes} objects — no other text, no markdown "
        'fences, no explanation. Each object must have exactly two string fields: "visual" (a short '
        'visual description for an image generator) and "narration" (one or two natural spoken '
        "sentences for a voice-over).\n\n"
        'Example shape: [{"visual": "...", "narration": "..."}, {"visual": "...", "narration": "..."}]'
    )
    raw = await _ai_complete(
        app,
        model,
        instruction,
        "You are Multimax Video Studio. Reply with strictly valid JSON only — no commentary, no markdown.",
    )

    scenes = _parse_scene_json(raw)

    if not scenes:
        # Fallback: the model didn't follow the format — build simple scenes
        # from the prompt itself so the pipeline still produces a real video.
        scenes = [
            {"visual": f"{prompt}, scene {i + 1}", "narration": prompt}
            for i in range(num_scenes)
        ]

    scenes = scenes[:num_scenes]

    plan_lines = [f"# {prompt}", "", f"**Style:** {style} · **Duration:** {duration_seconds}s", ""]
    for i, scene in enumerate(scenes, start=1):
        plan_lines += [f"### Scene {i}", f"**Visual:** {scene['visual']}", f"**Narration:** {scene['narration']}", ""]
    plan = "\n".join(plan_lines)
    return scenes, plan


# --------------------------------------------------------------------------- #
# Narration (offline text-to-speech via pyttsx3, run in a subprocess so each
# call gets a clean COM apartment — avoids pyttsx3's known "hangs on reuse"
# issue when an engine is reused inside a shared worker thread).
# --------------------------------------------------------------------------- #


def _synthesize_narration_sync(text: str, out_path: Path) -> None:
    script = (
        "import pyttsx3\n"
        "engine = pyttsx3.init()\n"
        "engine.setProperty('rate', 175)\n"
        f"engine.save_to_file({text!r}, {str(out_path)!r})\n"
        "engine.runAndWait()\n"
        "engine.stop()\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        timeout=120,
    )
    if result.returncode != 0 or not out_path.exists():
        stderr = result.stderr.decode(errors="ignore")[:500]
        raise RuntimeError(f"Narration (pyttsx3) failed: {stderr}")


async def _synthesize_narration(text: str, out_path: Path) -> None:
    await asyncio.to_thread(_synthesize_narration_sync, text, out_path)


async def _probe_duration_seconds(path: Path) -> Optional[float]:
    proc = await asyncio.create_subprocess_exec(
        "ffprobe",
        "-v", "error",
        "-show_entries", "format=duration",
        "-of", "csv=p=0",
        str(path),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    stdout, _ = await proc.communicate()
    try:
        return float(stdout.decode().strip())
    except (ValueError, AttributeError):
        return None


def _format_srt_timestamp(seconds: float) -> str:
    seconds = max(0.0, seconds)
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    millis = int(round((secs - int(secs)) * 1000))
    return f"{int(hours):02d}:{int(minutes):02d}:{int(secs):02d},{millis:03d}"


async def _assemble_video(
    scenes: List[Dict[str, str]],
    scene_image_paths: List[Path],
    narration_text: str,
    requested_duration: int,
    work_dir: Path,
) -> Path:
    """Build a real .mp4 from scene images + narration audio + subtitles."""
    narration_path = work_dir / "narration.wav"
    await _synthesize_narration(narration_text, narration_path)

    audio_duration = await _probe_duration_seconds(narration_path)
    total_duration = audio_duration if audio_duration and audio_duration > 1 else float(requested_duration)
    per_scene = total_duration / len(scenes)

    # ffmpeg concat demuxer list (absolute paths — ffmpeg runs with cwd=work_dir,
    # which differs from where these scene images actually live).
    list_path = work_dir / "scenes.txt"
    lines: List[str] = []
    for image_path in scene_image_paths:
        lines.append(f"file '{image_path.resolve().as_posix()}'")
        lines.append(f"duration {per_scene:.3f}")
    lines.append(f"file '{scene_image_paths[-1].resolve().as_posix()}'")
    list_path.write_text("\n".join(lines), encoding="utf-8")

    # Subtitles timed to each scene's share of the narration.
    srt_path = work_dir / "subs.srt"
    srt_lines: List[str] = []
    cursor = 0.0
    for i, scene in enumerate(scenes, start=1):
        start, end = cursor, cursor + per_scene
        srt_lines += [
            str(i),
            f"{_format_srt_timestamp(start)} --> {_format_srt_timestamp(end)}",
            scene["narration"],
            "",
        ]
        cursor = end
    srt_path.write_text("\n".join(srt_lines), encoding="utf-8")

    output_path = work_dir / "output.mp4"
    cmd = [
        "ffmpeg", "-y",
        "-f", "concat", "-safe", "0", "-i", "scenes.txt",
        "-i", "narration.wav",
        "-vf", "scale=1280:720:force_original_aspect_ratio=decrease,pad=1280:720:(ow-iw)/2:(oh-ih)/2,subtitles=subs.srt:force_style='Fontsize=22,PrimaryColour=&H00FFFFFF,OutlineColour=&H66000000,BorderStyle=3'",
        "-c:v", "libx264", "-r", "24", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k",
        "-shortest",
        "output.mp4",
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=str(work_dir),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    _, stderr = await proc.communicate()
    if proc.returncode != 0 or not output_path.exists():
        raise RuntimeError(f"ffmpeg assembly failed: {stderr.decode(errors='ignore')[-800:]}")
    return output_path


# --------------------------------------------------------------------------- #
# Route registration
# --------------------------------------------------------------------------- #


def setup_media_endpoints(app: FastAPI) -> None:
    """Register free image/video/voice generation endpoints."""

    @app.get("/api/media/{category}/{filename}", tags=["media"])
    async def get_media_file(category: str, filename: str):
        if category not in MEDIA_CATEGORIES:
            raise HTTPException(status_code=404, detail="Not found")
        safe_name = Path(filename).name
        path = _media_dir(category) / safe_name
        if not path.is_file():
            raise HTTPException(status_code=404, detail="Media not found")
        return FileResponse(path)

    @app.post("/api/images/generate", tags=["media"])
    async def generate_image(request: Request):
        body = await request.json()
        prompt = str(body.get("prompt") or "").strip()
        style = str(body.get("style") or "illustration").strip()
        size = str(body.get("size") or "square").strip()
        if not prompt:
            raise HTTPException(status_code=422, detail="prompt is required")

        width, height = SIZE_MAP.get(size, SIZE_MAP["square"])
        styled_prompt = f"{prompt}, {style} style, highly detailed"
        try:
            image_bytes = await _fetch_pollinations_image(styled_prompt, width, height)
        except httpx.HTTPError as e:
            raise HTTPException(status_code=502, detail=f"Image generation service unavailable: {e}")

        filename, _ = _save_bytes("images", image_bytes, "jpg")
        return {
            "prompt": prompt,
            "style": style,
            "size": size,
            "image_url": _media_url("images", filename),
            "note": "Generated for free via Pollinations.ai (no API key required).",
        }

    @app.post("/api/video/generate", tags=["media"])
    async def generate_video(request: Request):
        body = await request.json()
        prompt = str(body.get("prompt") or "").strip()
        style = str(body.get("style") or "shorts").strip()
        duration_seconds = int(body.get("duration_seconds") or 30)
        model = str(body.get("model") or "phi3:latest").strip()
        if not prompt:
            raise HTTPException(status_code=422, detail="prompt is required")

        scenes, plan = await _generate_storyboard(app, prompt, style, duration_seconds, model)

        width, height = SIZE_MAP["wide"]
        try:
            scene_images = await asyncio.gather(
                *[
                    _fetch_pollinations_image(f"{scene['visual']}, {style} style, cinematic", width, height, seed=i + 1)
                    for i, scene in enumerate(scenes)
                ]
            )
        except httpx.HTTPError as e:
            raise HTTPException(status_code=502, detail=f"Image generation service unavailable: {e}")

        frame_urls: List[str] = []
        scene_image_paths: List[Path] = []
        for image_bytes in scene_images:
            filename, path = _save_bytes("images", image_bytes, "jpg")
            frame_urls.append(_media_url("images", filename))
            scene_image_paths.append(path)

        narration_text = " ".join(scene["narration"] for scene in scenes)

        try:
            with tempfile.TemporaryDirectory(prefix="multimax_video_") as tmp:
                work_dir = Path(tmp)
                output_path = await _assemble_video(
                    scenes, scene_image_paths, narration_text, duration_seconds, work_dir
                )
                video_bytes = output_path.read_bytes()
        except Exception as e:  # noqa: BLE001
            logger.error(f"Video assembly failed: {e}")
            raise HTTPException(status_code=502, detail=f"Video assembly failed: {e}")

        video_filename, _ = _save_bytes("videos", video_bytes, "mp4")

        return {
            "prompt": prompt,
            "style": style,
            "duration_seconds": duration_seconds,
            "plan": plan,
            "frames": frame_urls,
            "video_url": _media_url("videos", video_filename),
        }

    @app.post("/api/voice/chat", tags=["media"])
    async def voice_chat(request: Request):
        body = await request.json()
        transcript = str(body.get("transcript") or "").strip()
        model = str(body.get("model") or "phi3:latest").strip()
        if not transcript:
            raise HTTPException(status_code=422, detail="transcript is required")

        answer = await _ai_complete(
            app,
            model,
            transcript,
            "You are Multimax Voice Assistant. Reply naturally and concisely for spoken playback.",
        )
        return {"transcript": transcript, "answer": answer}
