import base64
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

APP_NAME = "macvarkanka-render-worker"
OUTPUT_DIR = Path(os.getenv("OUTPUT_DIR", "/tmp/macvarkanka-render"))
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

app = FastAPI(title=APP_NAME, version="4.0.0-news-cards-30s-tts-loop")


def slugify(text: str) -> str:
    text = (text or "macvarkanka").lower()
    table = str.maketrans("ığüşöçİĞÜŞÖÇ", "igusocIGUSOC")
    text = text.translate(table)
    text = re.sub(r"[^a-z0-9]+", "-", text)
    text = re.sub(r"^-+|-+$", "", text)
    return text[:80] or "macvarkanka"


def run_cmd(cmd: List[str], cwd: Optional[Path] = None) -> None:
    proc = subprocess.run(cmd, cwd=str(cwd) if cwd else None, text=True, capture_output=True)
    if proc.returncode != 0:
        raise RuntimeError(
            "Command failed: " + " ".join(cmd) + "\nSTDOUT:\n" + proc.stdout[-4000:] + "\nSTDERR:\n" + proc.stderr[-4000:]
        )


def download_file(url: str, path: Path, timeout: int = 180) -> None:
    with requests.get(url, stream=True, timeout=timeout) as r:
        r.raise_for_status()
        with path.open("wb") as f:
            for chunk in r.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    f.write(chunk)
    if not path.exists() or path.stat().st_size == 0:
        raise RuntimeError(f"Downloaded empty file: {url}")


def save_base64_image(data: str, path: Path) -> None:
    if not data or not str(data).strip():
        raise RuntimeError("Empty base64 image")
    raw = str(data).strip()
    if "," in raw and raw[:80].lower().startswith("data:image"):
        raw = raw.split(",", 1)[1]
    path.write_bytes(base64.b64decode(raw))
    if not path.exists() or path.stat().st_size == 0:
        raise RuntimeError("Decoded empty base64 image")


def make_silent_audio(path: Path, duration: float) -> None:
    run_cmd([
        "ffmpeg", "-hide_banner", "-y",
        "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
        "-t", str(max(1, duration)),
        "-c:a", "aac",
        str(path),
    ])


def estimate_duration(files: List[Path], default_per_clip: int = 10) -> float:
    total = 0.0
    for f in files:
        try:
            proc = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nk=1:nw=1", str(f)],
                text=True,
                capture_output=True,
            )
            total += float(proc.stdout.strip())
        except Exception:
            total += default_per_clip
    return max(total, default_per_clip)


def media_duration(file_path: Path, fallback: float = 0.0) -> float:
    try:
        proc = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nk=1:nw=1", str(file_path)],
            text=True,
            capture_output=True,
        )
        return float(proc.stdout.strip())
    except Exception:
        return fallback


def extend_video_to_duration(input_video: Path, output_video: Path, duration: float) -> None:
    # Loop a short Kling background clip into a full 30s news video. Re-encode for concat-safe final output.
    run_cmd([
        "ffmpeg", "-hide_banner", "-y",
        "-stream_loop", "-1", "-i", str(input_video),
        "-t", str(max(1.0, duration)),
        "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
        "-r", "30", "-an", "-movflags", "+faststart",
        str(output_video),
    ])


def fit_audio_to_duration(input_audio: Path, output_audio: Path, duration: float) -> None:
    # Pad short TTS with silence or trim long TTS, so -shortest does not cut the video early.
    run_cmd([
        "ffmpeg", "-hide_banner", "-y",
        "-i", str(input_audio),
        "-af", "apad",
        "-t", str(max(1.0, duration)),
        "-c:a", "aac",
        str(output_audio),
    ])


def openai_tts(text: str, output_path: Path, model: str, voice: str, api_key: Optional[str] = None) -> bool:
    key = (api_key or os.getenv("OPENAI_API_KEY") or os.getenv("OPENAI_TTS_API_KEY") or "").strip()
    if not key or not text.strip():
        return False
    payload = {
        "model": model or "tts-1",
        "voice": voice or "alloy",
        "input": text[:12000],
        "response_format": "mp3",
    }
    r = requests.post(
        "https://api.openai.com/v1/audio/speech",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        json=payload,
        timeout=300,
    )
    if r.status_code >= 400:
        print("OpenAI TTS failed", r.status_code, r.text[:1000])
        return False
    output_path.write_bytes(r.content)
    return output_path.exists() and output_path.stat().st_size > 0


def public_base_url(request: Request) -> str:
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme
    host = request.headers.get("x-forwarded-host") or request.headers.get("host")
    return f"{proto}://{host}".rstrip("/")


def make_poster_motion_clip(image_path: Path, out_path: Path, width: int, height: int, duration: float, motion_style: str = "slow_push_in") -> None:
    frames = max(1, int(duration * 30))
    # Keep movement subtle so the generated image stays clean and premium.
    if motion_style == "slow_pull_back":
        z_expr = f"1.10-0.08*on/{frames}"
    elif motion_style == "left_to_right":
        z_expr = "1.08"
    else:
        z_expr = f"1.00+0.08*on/{frames}"

    if motion_style == "left_to_right":
        x_expr = f"(iw-iw/zoom)*on/{frames}"
        y_expr = "(ih-ih/zoom)/2"
    else:
        x_expr = "iw/2-(iw/zoom/2)"
        y_expr = "ih/2-(ih/zoom/2)"

    vf = (
        f"scale={width}:{height}:force_original_aspect_ratio=increase,"
        f"crop={width}:{height},setsar=1,"
        f"zoompan=z='{z_expr}':x='{x_expr}':y='{y_expr}':d={frames}:s={width}x{height}:fps=30,"
        f"format=yuv420p"
    )
    run_cmd([
        "ffmpeg", "-hide_banner", "-y",
        "-loop", "1", "-i", str(image_path),
        "-t", str(duration),
        "-vf", vf,
        "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
        "-r", "30", "-an", "-movflags", "+faststart",
        str(out_path),
    ])




def wrap_for_card(text: str, max_chars: int = 24, max_lines: int = 3) -> List[str]:
    text = re.sub(r"\s+", " ", str(text or "").strip())
    if not text:
        return []
    words = text.split(" ")
    lines: List[str] = []
    current = ""
    for word in words:
        candidate = (current + " " + word).strip()
        if len(candidate) <= max_chars or not current:
            current = candidate
        else:
            lines.append(current)
            current = word
        if len(lines) >= max_lines:
            break
    if current and len(lines) < max_lines:
        lines.append(current)
    return lines[:max_lines]


def normalize_news_cards(raw_cards: Any, fallback_title: str = "Futbol haberi") -> List[Dict[str, str]]:
    cards: List[Dict[str, str]] = []
    if isinstance(raw_cards, list):
        for item in raw_cards[:5]:
            if isinstance(item, dict):
                headline = str(item.get("headline") or item.get("title") or item.get("text") or "").strip()
                detail = str(item.get("detail") or item.get("subtitle") or item.get("description") or "").strip()
            else:
                headline = str(item or "").strip()
                detail = ""
            if headline or detail:
                cards.append({"headline": headline, "detail": detail})
    if not cards:
        cards = [{"headline": fallback_title or "Futbol haberi", "detail": "Maç var kanka"}]
    return cards[:5]


def add_news_card_overlay(input_video: Path, output_video: Path, job_dir: Path, width: int, height: int, duration: float, headline_text: str, raw_cards: Any) -> bool:
    cards = normalize_news_cards(raw_cards, headline_text or "Futbol haberi")
    if not cards:
        return False
    font_bold = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
    font_regular = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
    filters: List[str] = []

    # Persistent top bug so the clip clearly reads as a news video.
    top_file = job_dir / "news_top_label.txt"
    top_file.write_text("FUTBOL HABERİ", encoding="utf-8")
    filters.append(
        f"drawtext=fontfile={font_bold}:textfile={top_file.as_posix()}:"
        f"x=(w-text_w)/2:y=78:fontsize=44:fontcolor=white:"
        f"borderw=4:bordercolor=black:box=1:boxcolor=black@0.60:boxborderw=18"
    )

    # Small brand label.
    brand_file = job_dir / "brand_label.txt"
    brand_file.write_text("macvarkanka", encoding="utf-8")
    filters.append(
        f"drawtext=fontfile={font_bold}:textfile={brand_file.as_posix()}:"
        f"x=(w-text_w)/2:y=h-92:fontsize=38:fontcolor=white:"
        f"borderw=3:bordercolor=black:box=1:boxcolor=black@0.45:boxborderw=14"
    )

    seg = max(1.0, float(duration or 5.0) / max(1, len(cards)))
    for i, card in enumerate(cards):
        start = i * seg
        end = min(float(duration or 5.0), (i + 1) * seg + 0.05)
        enable = f"between(t,{start:.2f},{end:.2f})"
        headline = card.get("headline", "")
        detail = card.get("detail", "")
        lines = []
        h_lines = wrap_for_card(headline.upper(), 22, 2)
        d_lines = wrap_for_card(detail, 28, 2)
        for l in h_lines:
            lines.append((l, 58, font_bold))
        for l in d_lines:
            lines.append((l, 40, font_regular))
        if not lines:
            continue
        total_h = sum(size + 18 for _, size, _ in lines)
        y0 = max(260, int((height - total_h) / 2) - 40)
        y = y0
        for line_idx, (text, size, font) in enumerate(lines):
            fpath = job_dir / f"news_card_{i+1:02d}_{line_idx+1:02d}.txt"
            fpath.write_text(text, encoding="utf-8")
            box_alpha = "0.68" if line_idx < len(h_lines) else "0.52"
            filters.append(
                f"drawtext=fontfile={font}:textfile={fpath.as_posix()}:"
                f"x=(w-text_w)/2:y={y}:fontsize={size}:fontcolor=white:"
                f"borderw=5:bordercolor=black:box=1:boxcolor=black@{box_alpha}:boxborderw=24:"
                f"enable='{enable}'"
            )
            y += size + 22

    if not filters:
        return False
    vf = ",".join(filters)
    run_cmd([
        "ffmpeg", "-hide_banner", "-y",
        "-i", str(input_video),
        "-vf", vf,
        "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
        "-movflags", "+faststart",
        "-an",
        str(output_video),
    ])
    return output_video.exists() and output_video.stat().st_size > 0


class TTSOptions(BaseModel):
    provider: Optional[str] = "openai"
    model: Optional[str] = "tts-1"
    voice: Optional[str] = "alloy"
    api_key: Optional[str] = None


class RenderPayload(BaseModel):
    job_id: Optional[str] = None
    channel_name: Optional[str] = "macvarkanka"
    title: Optional[str] = "macvarkanka-final-video"
    width: int = 1080
    height: int = 1920
    clip_urls: List[str] = Field(default_factory=list)
    image_urls: List[str] = Field(default_factory=list)
    image_base64s: List[str] = Field(default_factory=list)
    image_clip_duration_seconds: float = 7.0
    motion_style: Optional[str] = "slow_push_in"
    target_duration_seconds: Optional[float] = None
    loop_video_to_target: bool = True
    subtitles_srt: Optional[str] = ""
    headline_text: Optional[str] = ""
    news_cards: List[Any] = Field(default_factory=list)
    voiceover_text: Optional[str] = ""
    tts: TTSOptions = Field(default_factory=TTSOptions)
    background_music_url: Optional[str] = None
    background_music_file: Optional[str] = None
    output_filename: Optional[str] = "final.mp4"
    metadata: Dict[str, Any] = Field(default_factory=dict)


@app.get("/")
def root() -> Dict[str, Any]:
    return {"ok": True, "service": APP_NAME, "version": "4.0.0-news-cards-30s-tts-loop", "use": "POST /render", "health": "/health"}


@app.get("/health")
def health() -> Dict[str, Any]:
    ffmpeg = shutil.which("ffmpeg") is not None
    return {"ok": True, "service": APP_NAME, "version": "4.0.0-news-cards-30s-tts-loop", "ffmpeg": ffmpeg, "output_dir": str(OUTPUT_DIR)}


@app.post("/render")
def render_video(payload: RenderPayload, request: Request, x_render_worker_token: Optional[str] = Header(default=None)) -> JSONResponse:
    expected_token = os.getenv("WORKER_AUTH_TOKEN", "").strip()
    if expected_token and x_render_worker_token != expected_token:
        raise HTTPException(status_code=401, detail="Invalid render worker token")
    has_clip = bool(payload.clip_urls)
    has_image = bool(payload.image_urls or payload.image_base64s)
    if not has_clip and not has_image:
        raise HTTPException(status_code=400, detail="clip_urls and image inputs are empty")
    if not shutil.which("ffmpeg"):
        raise HTTPException(status_code=500, detail="ffmpeg is not installed")

    job_id = slugify(payload.job_id or f"{payload.title}-{int(time.time())}")
    job_dir = OUTPUT_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    try:
        raw_files: List[Path] = []

        # Existing MP4 clip flow.
        for idx, url in enumerate(payload.clip_urls, start=1):
            raw = job_dir / f"raw_{idx:02d}.mp4"
            download_file(url, raw)
            raw_files.append(raw)

        # New poster-motion image flow.
        image_paths: List[Path] = []
        for idx, img64 in enumerate(payload.image_base64s, start=1):
            img = job_dir / f"image_base64_{idx:02d}.jpg"
            save_base64_image(img64, img)
            image_paths.append(img)
        for idx, url in enumerate(payload.image_urls, start=1):
            suffix = Path(url.split("?", 1)[0]).suffix.lower() or ".jpg"
            if suffix not in {".jpg", ".jpeg", ".png", ".webp"}:
                suffix = ".jpg"
            img = job_dir / f"image_url_{idx:02d}{suffix}"
            download_file(url, img)
            image_paths.append(img)

        for idx, img in enumerate(image_paths, start=1):
            motion = job_dir / f"poster_motion_{idx:02d}.mp4"
            make_poster_motion_clip(
                img,
                motion,
                payload.width,
                payload.height,
                max(3.0, float(payload.image_clip_duration_seconds or 7.0)),
                payload.motion_style or "slow_push_in",
            )
            raw_files.append(motion)

        # Normalize each clip so concat is reliable.
        norm_files: List[Path] = []
        for idx, raw in enumerate(raw_files, start=1):
            norm = job_dir / f"scene_{idx:02d}_norm.mp4"
            vf = f"scale={payload.width}:{payload.height}:force_original_aspect_ratio=decrease,pad={payload.width}:{payload.height}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30"
            run_cmd([
                "ffmpeg", "-hide_banner", "-y",
                "-i", str(raw),
                "-vf", vf,
                "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
                "-r", "30", "-an",
                str(norm),
            ])
            norm_files.append(norm)

        # Concat.
        concat_file = job_dir / "concat.txt"
        concat_file.write_text("".join([f"file '{f.as_posix()}'\n" for f in norm_files]), encoding="utf-8")
        combined = job_dir / "combined.mp4"
        run_cmd([
            "ffmpeg", "-hide_banner", "-y",
            "-f", "concat", "-safe", "0", "-i", str(concat_file),
            "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
            "-movflags", "+faststart",
            str(combined),
        ])

        # Duration estimate before visual overlays/audio.
        duration = estimate_duration(norm_files)
        target_duration = float(payload.target_duration_seconds or 0)
        if payload.loop_video_to_target and target_duration > duration + 0.2:
            extended = job_dir / "combined_looped_to_target.mp4"
            extend_video_to_duration(combined, extended, target_duration)
            combined = extended
            duration = target_duration

        # Optional large news-card overlay. This makes the output clearly read as a news video,
        # while Kling/visual clips stay as atmospheric background.
        visual_base = combined
        rendered_with_news_cards = False
        if payload.news_cards or payload.headline_text:
            try:
                with_cards = job_dir / "combined_news_cards.mp4"
                rendered_with_news_cards = add_news_card_overlay(
                    combined,
                    with_cards,
                    job_dir,
                    payload.width,
                    payload.height,
                    duration,
                    payload.headline_text or payload.title or "Futbol haberi",
                    payload.news_cards,
                )
                if rendered_with_news_cards:
                    visual_base = with_cards
            except Exception as e:
                print("news card overlay failed", repr(e))

        # Subtitles.
        subtitle_file = job_dir / "subtitles.srt"
        if payload.subtitles_srt:
            subtitle_file.write_text(payload.subtitles_srt, encoding="utf-8")
        else:
            subtitle_file.write_text("", encoding="utf-8")

        # TTS or silent audio.
        voice_file = job_dir / "voice.mp3"
        have_voice = False
        tts_error = ""
        if payload.tts.provider == "openai":
            try:
                have_voice = openai_tts(
                    payload.voiceover_text or "Maç var kanka.",
                    voice_file,
                    payload.tts.model or "tts-1",
                    payload.tts.voice or "alloy",
                    payload.tts.api_key,
                )
                if not have_voice:
                    tts_error = "OpenAI TTS returned no audio. Check API key/model/credit."
            except Exception as e:
                tts_error = repr(e)
                have_voice = False
        if have_voice:
            fitted = job_dir / "voice_fit_to_duration.m4a"
            try:
                fit_audio_to_duration(voice_file, fitted, duration)
                voice_file = fitted
            except Exception as e:
                tts_error = "Audio fit failed: " + repr(e)
                have_voice = False
        if not have_voice:
            voice_file = job_dir / "silent.m4a"
            make_silent_audio(voice_file, duration)

        # Optional background music URL.
        audio_file = voice_file
        if payload.background_music_url:
            bg = job_dir / "background_music.mp3"
            try:
                download_file(payload.background_music_url, bg)
                mixed = job_dir / "audio_mix.m4a"
                run_cmd([
                    "ffmpeg", "-hide_banner", "-y",
                    "-i", str(voice_file), "-stream_loop", "-1", "-i", str(bg),
                    "-filter_complex", "[1:a]volume=0.08[m];[0:a][m]amix=inputs=2:duration=first:dropout_transition=2[a]",
                    "-map", "[a]", "-c:a", "aac", str(mixed),
                ])
                audio_file = mixed
            except Exception as e:
                print("background music failed", repr(e))

        # Final with subtitles; fallback without subtitles.
        final_file = job_dir / "final.mp4"
        rendered_with_subs = False
        if subtitle_file.exists() and subtitle_file.stat().st_size > 0:
            try:
                subs_filter = f"subtitles={subtitle_file.as_posix()}:force_style='Fontsize=30,Outline=3,Alignment=2,MarginV=130'"
                run_cmd([
                    "ffmpeg", "-hide_banner", "-y",
                    "-i", str(visual_base), "-i", str(audio_file),
                    "-vf", subs_filter,
                    "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-shortest", "-movflags", "+faststart",
                    str(final_file),
                ])
                rendered_with_subs = True
            except Exception as e:
                print("subtitle render failed, fallback no subtitles", repr(e))
        if not final_file.exists():
            run_cmd([
                "ffmpeg", "-hide_banner", "-y",
                "-i", str(visual_base), "-i", str(audio_file),
                "-c:v", "copy", "-c:a", "aac", "-shortest", "-movflags", "+faststart",
                str(final_file),
            ])

        base = public_base_url(request)
        final_url = f"{base}/files/{job_id}/final.mp4"
        return JSONResponse({
            "success": True,
            "job_id": job_id,
            "final_video_url": final_url,
            "final_video_path": str(final_file),
            "rendered_with_subtitles": rendered_with_subs,
            "rendered_with_news_cards": rendered_with_news_cards,
            "tts_used": have_voice,
            "tts_error": tts_error,
            "clip_count": len(payload.clip_urls),
            "image_count": len(image_paths),
            "duration_estimate_seconds": duration,
            "target_duration_seconds": payload.target_duration_seconds,
            "loop_video_to_target": payload.loop_video_to_target,
            "motion_style": payload.motion_style,
        })
    except Exception as e:
        return JSONResponse(status_code=500, content={
            "success": False,
            "job_id": job_id,
            "error": str(e)[-4000:],
        })


@app.get("/files/{job_id}/{filename}")
def get_file(job_id: str, filename: str) -> FileResponse:
    safe_job = slugify(job_id)
    if filename not in {"final.mp4", "combined.mp4", "subtitles.srt"}:
        raise HTTPException(status_code=404, detail="File not allowed")
    path = OUTPUT_DIR / safe_job / filename
    if not path.exists():
        raise HTTPException(status_code=404, detail="File not found")
    media_type = "video/mp4" if filename.endswith(".mp4") else "text/plain"
    return FileResponse(path, media_type=media_type, filename=filename)
