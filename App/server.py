"""Local web server and Render Edge TTS proxy for AI Dubber Free."""
from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import ctypes
import hashlib
import io
import importlib.util
import ipaddress
import json
import math
import mimetypes
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import unicodedata
import uuid
import webbrowser
import wave
import zipfile
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
APP_VERSION = (ROOT / "VERSION").read_text(encoding="ascii").strip() if (ROOT / "VERSION").is_file() else "1.0.0"
APP_UPDATE_REPOSITORY = "rohotkamsan-ship-it/AI-Dubber-Free"
APP_UPDATE_ASSET = "AI-Dubber-Free-Installer.zip"
# Keep temporary media on the same drive as the installed app instead of
# silently filling the Windows system TEMP drive (usually C:). Users may
# override either location when the app folder is read-only or low on space.
DATA_DIR = Path(os.environ.get("AI_DUBBER_DATA_DIR", str(ROOT / "Data"))).expanduser()
APP_TEMP_DIR = Path(os.environ.get("AI_DUBBER_TEMP_DIR", str(DATA_DIR / "Temp"))).expanduser()
APP_TEMP_DIR.mkdir(parents=True, exist_ok=True)
tempfile.tempdir = str(APP_TEMP_DIR)
MEDIA_TEMP_DIR = APP_TEMP_DIR / "srt-smart-voice-media"
GENERATED_AUDIO = MEDIA_TEMP_DIR / "generated-audio.mp3"
GENERATED_VIDEO = MEDIA_TEMP_DIR / "generated-video.mp4"
BATCH_JOB_DIR = MEDIA_TEMP_DIR / "batch-jobs"
GENERATED_SUBTITLES = ROOT / ".export-subtitles.srt"
BACKGROUND_AUDIO = MEDIA_TEMP_DIR / "background-no-vocals.mp3"
BACKGROUND_SOURCE_HASH = MEDIA_TEMP_DIR / "background-no-vocals.sha256"
OVERLAY_ASSET_DIR = APP_TEMP_DIR / "srt-smart-voice-overlays"
SUBTITLE_FONTS = {"Khmer OS Muol Light", "!Khmer OS Siemreap", "Khmer OS Muol", "Khmer OS Fasthand"}
RENDER_SPEAK_URL = "https://khmer-voice-popw.onrender.com/speak"
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.8-flash")
GEMINI_MODEL_CYCLE = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-flash-lite-latest", "gemini-flash-latest", "gemini-3.5-flash", "gemini-3.8-flash", "gemini-3-flash-preview"]
GEMINI_PAID_MODELS = {"gemini-4-carbon"}
GEMINI_MODELS = set(GEMINI_MODEL_CYCLE) | GEMINI_PAID_MODELS
MAX_GEMINI_API_KEYS = 100
# Gemini TTS Free Tier can be limited to 3 requests/minute. Serialize calls
# across batch jobs and keep a conservative 21-second minimum between starts.
GEMINI_TTS_LOCK = threading.Lock()
GEMINI_TTS_MODELS = ["gemini-3.8-flash-tts", "gemini-3.8-flash-lite-tts", "gemini-3.1-flash-tts-preview"]
GEMINI_TTS_NEXT_CALL: dict[str, float] = {}
GEMINI_TTS_COOLDOWN: dict[str, float] = {}
GEMINI_TTS_DISABLED_MODELS: set[str] = set()
GEMINI_TTS_DISABLED_KEYS: set[str] = set()
GEMINI_TTS_MODEL_INDEX = 0
GEMINI_TTS_KEY_INDEX = 0
GEMINI_TTS_MIN_INTERVAL = 21.0
KEY_ROTATION_LOCK = threading.Lock()
KEY_ROTATION_INDEX = 0
VIDEO_CHUNK_SECONDS = 40  # Short chunks improve first-result latency and keep dialogue turns focused.
VIDEO_TRANSCRIBE_WORKERS = 8
TTS_WORKERS = 8
TTS_FIT_WORKERS = 4
MAX_TTS_FIT_TEMPO = 1.8
FFMPEG_EXPORT_LOCK = threading.Lock()
# CPU H.264 preset used when the video must be re-encoded (subtitles/overlays).
# veryfast is ~3-4x quicker than medium with a small quality cost. Override with
# SRT_X264_PRESET=medium (slower, smaller) or ultrafast (fastest, largest).
X264_PRESET = os.environ.get("SRT_X264_PRESET", "veryfast")
CUE_CACHE = APP_TEMP_DIR / "srt-smart-voice-cue-cache"
CUE_CACHE_LOCK = threading.Lock()
VIDEO_CACHE = APP_TEMP_DIR / "srt-smart-voice-video-cache"
VIDEO_CACHE_LOCK = threading.Lock()
TRANSCRIPT_CACHE_DIR = DATA_DIR / "TranscriptCache"
TRANSCRIPT_CACHE_DIR.mkdir(parents=True, exist_ok=True)
MAX_VIDEO_BYTES = 2 * 1024 * 1024 * 1024
MAX_OVERLAY_BYTES = 512 * 1024 * 1024
REMOVE_VOCAL_VERSION = "demucs-chunk90-crossfade3-minus-v3"
BATCH_JOB_ID_RE = re.compile(r"[0-9a-f]{32}")
VIDEO_EXTENSIONS = {".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v", ".mpeg", ".mpg", ".wmv", ".3gp"}
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}
VOICES = {"male": "km-KH-PisethNeural", "female": "km-KH-SreymomNeural"}
PROGRESS_LOCK = threading.Lock()
PROGRESS = {"phase": "idle", "done": 0, "total": 0}


def cleanup_temporary_media() -> None:
    # These are working copies only; the browser receives separate downloads.
    for path in (GENERATED_AUDIO, GENERATED_VIDEO, BACKGROUND_AUDIO, BACKGROUND_SOURCE_HASH,
                 ROOT / ".generated-audio.mp3", ROOT / ".generated-video.mp4",
                 ROOT / ".background-no-vocals.mp3", ROOT / ".background-no-vocals.sha256"):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
    if OVERLAY_ASSET_DIR.is_dir():
        for path in OVERLAY_ASSET_DIR.iterdir():
            try:
                if path.is_file():
                    path.unlink(missing_ok=True)
            except OSError:
                pass
    MEDIA_TEMP_DIR.mkdir(parents=True, exist_ok=True)
    if BATCH_JOB_DIR.is_dir():
        for job_dir in BATCH_JOB_DIR.iterdir():
            if job_dir.is_dir() and BATCH_JOB_ID_RE.fullmatch(job_dir.name):
                shutil.rmtree(job_dir, ignore_errors=True)


def batch_job_file(job_id: str, filename: str) -> Path:
    if not BATCH_JOB_ID_RE.fullmatch(str(job_id)):
        raise ValueError("លេខ Job Batch មិនត្រឹមត្រូវទេ។")
    job_dir = BATCH_JOB_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    return job_dir / filename


def set_progress(**values: object) -> None:
    with PROGRESS_LOCK:
        PROGRESS.update(values)


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def end_headers(self):
        # The UI changes frequently during local development. Avoid stale HTML/JS
        # so the browser always loads the matching Generate handler and API flow.
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        super().end_headers()

    def do_GET(self):
        requested_path = urllib.parse.unquote(urllib.parse.urlsplit(self.path).path)
        if requested_path == "/api/transcript-cache":
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            cache_key = query.get("key", [""])[0]
            if not re.fullmatch(r"[0-9a-f]{64}", cache_key):
                self._send_json(400, {"ok": False, "error": "Cache key មិនត្រឹមត្រូវទេ។"})
                return
            cache_path = TRANSCRIPT_CACHE_DIR / f"{cache_key}.json"
            try:
                cached = json.loads(cache_path.read_text(encoding="utf-8"))
                if not isinstance(cached, dict) or not cached.get("source_srt") or not cached.get("khmer_srt"):
                    raise ValueError("Invalid transcript cache")
                srt_time_re = re.compile(r"(?m)^\s*\d{2}:\d{2}:\d{2}[,.]\d{3}\s*-->\s*\d{2}:\d{2}:\d{2}[,.]\d{3}\s*$")
                if not srt_time_re.search(cached["source_srt"]) or not srt_time_re.search(cached["khmer_srt"]):
                    raise ValueError("Invalid transcript cache")
                self._send_json(200, {"ok": True, "cached": True, **cached})
            except FileNotFoundError:
                self._send_json(404, {"ok": False, "cached": False})
            except Exception:
                try:
                    cache_path.unlink(missing_ok=True)
                except OSError:
                    pass
                self._send_json(404, {"ok": False, "cached": False})
            return
        if requested_path == "/api/remove-vocals/check":
            self.handle_remove_vocals_check()
            return
        if self.path.startswith("/api/export-video/download"):
            try:
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                job_id = query.get("job_id", [""])[0]
                video_path = batch_job_file(job_id, "dubbed.mp4") if job_id else GENERATED_VIDEO
                if not video_path.is_file():
                    self.send_error(404, "មិនទាន់មានវីដេអូ Export សម្រាប់ទាញយកទេ។")
                    return
                size = video_path.stat().st_size
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(size))
                filename = query.get("filename", ["dubbed.mp4"])[0]
                safe_ascii = re.sub(r"[^A-Za-z0-9._-]", "_", filename) or "dubbed.mp4"
                disposition = "inline" if query.get("preview") == ["1"] else "attachment"
                self.send_header("Content-Disposition", f"{disposition}; filename=\"{safe_ascii}\"; filename*=UTF-8''{urllib.parse.quote(filename)}")
                self.end_headers()
                with video_path.open("rb") as video_file:
                    shutil.copyfileobj(video_file, self.wfile, length=1024 * 1024)
            except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                return
            except ValueError as exc:
                self.send_error(400, str(exc))
            return
        if self.path.startswith("/api/download"):
            if not GENERATED_AUDIO.is_file():
                self.send_error(404, "មិនទាន់មាន MP3 សម្រាប់ទាញយកទេ។")
                return
            try:
                size = GENERATED_AUDIO.stat().st_size
                self.send_response(200)
                self.send_header("Content-Type", "audio/mpeg")
                self.send_header("Content-Length", str(size))
                preview = "preview=1" in self.path
                self.send_header("Content-Disposition", "inline" if preview else 'attachment; filename="voice-km.mp3"')
                self.end_headers()
                with GENERATED_AUDIO.open("rb") as audio_file:
                    shutil.copyfileobj(audio_file, self.wfile, length=1024 * 1024)
            except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                return
            return
        if self.path.startswith("/api/remove-vocals/download"):
            if not BACKGROUND_AUDIO.is_file():
                self.send_error(404, "មិនទាន់មានសំឡេងផ្ទៃក្រោយដែលបានដកសម្លេងតួអង្គទេ។")
                return
            try:
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                filename = query.get("filename", ["background-no-vocals.mp3"])[0]
                safe_ascii = re.sub(r"[^A-Za-z0-9._-]", "_", filename) or "background-no-vocals.mp3"
                self.send_response(200)
                self.send_header("Content-Type", "audio/mpeg")
                self.send_header("Content-Length", str(BACKGROUND_AUDIO.stat().st_size))
                self.send_header("Content-Disposition", f"attachment; filename=\"{safe_ascii}\"; filename*=UTF-8''{urllib.parse.quote(filename)}")
                self.end_headers()
                with BACKGROUND_AUDIO.open("rb") as audio_file:
                    shutil.copyfileobj(audio_file, self.wfile, length=1024 * 1024)
            except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                return
            return
        if requested_path == "/api/progress":
            with PROGRESS_LOCK:
                body = json.dumps(PROGRESS, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if requested_path == "/api/health":
            body = json.dumps({"ok": True, "voices": VOICES, "appVersion": APP_VERSION}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if requested_path == "/api/app-update/check":
            try:
                request = urllib.request.Request(
                    f"https://api.github.com/repos/{APP_UPDATE_REPOSITORY}/releases/latest",
                    headers={"Accept": "application/vnd.github+json", "User-Agent": "AI-Dubber-Free-Updater"},
                )
                with urllib.request.urlopen(request, timeout=12) as response:
                    release = json.loads(response.read().decode("utf-8"))
                assets = release.get("assets", []) if isinstance(release, dict) else []
                asset = next((item for item in assets if item.get("name") == APP_UPDATE_ASSET), None)
                latest = str(release.get("tag_name", "")).strip().lstrip("vV")
                if not latest:
                    raise ValueError("GitHub Release មិនមាន version tag ទេ។")
                current_parts = tuple(int(part) for part in re.findall(r"\d+", APP_VERSION))
                latest_parts = tuple(int(part) for part in re.findall(r"\d+", latest))
                width = max(len(current_parts), len(latest_parts), 3)
                current_key = current_parts + (0,) * (width - len(current_parts))
                latest_key = latest_parts + (0,) * (width - len(latest_parts))
                payload = {
                    "ok": True, "repository": APP_UPDATE_REPOSITORY,
                    "currentVersion": APP_VERSION, "latestVersion": latest,
                    "updateAvailable": latest_key > current_key,
                    "downloadUrl": asset.get("browser_download_url") if asset else None,
                    "releaseUrl": release.get("html_url"),
                }
                if not asset:
                    payload["assetMissing"] = True
                self._send_json(200, payload)
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    self._send_json(200, {"ok": True, "repository": APP_UPDATE_REPOSITORY,
                                          "currentVersion": APP_VERSION, "releaseAvailable": False})
                else:
                    self._send_json(502, {"ok": False, "error": f"GitHub Release ពិនិត្យមិនបាន (HTTP {exc.code})។"})
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                self._send_json(502, {"ok": False, "error": "មិនអាចពិនិត្យ GitHub Release បានទេ៖ " + str(exc)})
            return
        if self.path == "/":
            self.path = "/index.html"
        super().do_GET()

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def handle_app_update_install(self) -> None:
        update_dir = None
        try:
            with PROGRESS_LOCK:
                current_phase = str(PROGRESS.get("phase", "idle"))
            if current_phase not in {"idle", "done", "error", "disconnected"}:
                raise RuntimeError("សូមរង់ចាំការងារបច្ចុប្បន្នឱ្យចប់ មុន Update កម្មវិធី។")
            request = urllib.request.Request(
                f"https://api.github.com/repos/{APP_UPDATE_REPOSITORY}/releases/latest",
                headers={"Accept": "application/vnd.github+json", "User-Agent": "AI-Dubber-Free-Updater"},
            )
            with urllib.request.urlopen(request, timeout=20) as response:
                release = json.loads(response.read().decode("utf-8"))
            latest = str(release.get("tag_name", "")).strip().lstrip("vV")
            asset = next((item for item in release.get("assets", [])
                          if item.get("name") == APP_UPDATE_ASSET), None)
            if not latest or not asset:
                raise RuntimeError("GitHub Release មិនមាន Installer ZIP ទេ។")
            current_parts = tuple(int(part) for part in re.findall(r"\d+", APP_VERSION))
            latest_parts = tuple(int(part) for part in re.findall(r"\d+", latest))
            width = max(len(current_parts), len(latest_parts), 3)
            if latest_parts + (0,) * (width - len(latest_parts)) <= current_parts + (0,) * (width - len(current_parts)):
                self._send_json(200, {"ok": True, "updateAvailable": False, "currentVersion": APP_VERSION})
                return
            update_dir = APP_TEMP_DIR / ("ai-dubber-update-" + uuid.uuid4().hex)
            staging = update_dir / "staged"
            update_dir.mkdir(parents=True, exist_ok=False)
            archive_path = update_dir / APP_UPDATE_ASSET
            download_request = urllib.request.Request(
                str(asset.get("browser_download_url", "")),
                headers={"User-Agent": "AI-Dubber-Free-Updater", "Accept": "application/octet-stream"},
            )
            with urllib.request.urlopen(download_request, timeout=180) as response, archive_path.open("wb") as target:
                length = int(response.headers.get("Content-Length", "0") or 0)
                if length > 100 * 1024 * 1024:
                    raise RuntimeError("Installer ZIP ធំពេក មិនអាច Update ដោយស្វ័យប្រវត្តិបានទេ។")
                shutil.copyfileobj(response, target, length=1024 * 1024)
            digest = str(asset.get("digest", ""))
            if digest.startswith("sha256:") and hashlib.sha256(archive_path.read_bytes()).hexdigest() != digest[7:]:
                raise RuntimeError("Installer ZIP មិនត្រូវនឹង SHA-256 ពី GitHub ទេ។")
            staging.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(archive_path) as package:
                root = staging.resolve()
                for member in package.infolist():
                    target = (staging / member.filename).resolve()
                    if os.path.commonpath((str(root), str(target))) != str(root):
                        raise RuntimeError("Installer ZIP មានផ្លូវឯកសារមិនត្រឹមត្រូវ។")
                package.extractall(staging)
            updater = staging / "Update-AI-Dubber-Free.ps1"
            if not updater.is_file() or not (staging / "App" / "server.py").is_file():
                raise RuntimeError("Installer ZIP ខ្វះឯកសារសម្រាប់ Update ដោយស្វ័យប្រវត្តិ។")
            startup = subprocess.STARTUPINFO() if hasattr(subprocess, "STARTUPINFO") else None
            creation_flags = 0
            if startup is not None:
                startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                startup.wShowWindow = 0
                creation_flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            subprocess.Popen(
                ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(updater),
                 "-AppPath", str(ROOT), "-ServerPid", str(os.getpid()), "-StagingPath", str(staging),
                 "-UpdateRoot", str(update_dir), "-Version", latest],
                cwd=str(ROOT), startupinfo=startup, creationflags=creation_flags, close_fds=True,
            )
            self._send_json(202, {"ok": True, "restarting": True, "latestVersion": latest})
        except Exception as exc:
            if update_dir:
                shutil.rmtree(update_dir, ignore_errors=True)
            message = str(exc)
            self.log_error("App update failed: %s", message)
            self._send_json(502, {"ok": False, "error": message})
    def handle_translate_srt(self) -> None:
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if size < 1 or size > 10_000_000:
                raise ValueError("SRT ត្រូវមានទំហំតិចជាង 10 MB។")
            payload_in = json.loads(self.rfile.read(size).decode("utf-8-sig"))
            if not isinstance(payload_in, dict):
                raise ValueError("ទិន្នន័យ SRT មិនត្រឹមត្រូវទេ។")
            source = str(payload_in.get("srt", "")).strip()
            api_keys = list(dict.fromkeys(k.strip() for k in payload_in.get("geminiKeys", []) if isinstance(k, str) and k.strip()))
            models = list(dict.fromkeys(m.strip() for m in payload_in.get("models", []) if isinstance(m, str) and m.strip()))
            if not source:
                raise ValueError("សូមបើក ឬបិទភ្ជាប់ឯកសារ SRT ជាមុនសិន។")
            if not api_keys:
                raise ValueError("សូមបន្ថែម Gemini API Key មុនពេលបកប្រែ។")
            if len(api_keys) > MAX_GEMINI_API_KEYS or any(m not in GEMINI_MODELS for m in models):
                raise ValueError("Gemini Key ឬ Model មិនត្រឹមត្រូវទេ។")
            if not models:
                models = GEMINI_MODEL_CYCLE[:]

            blocks = re.split(r"\n\s*\n", source.replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff").strip())
            cues = []
            time_re = re.compile(r"^\s*(\d+)\s*\n\s*(\d{2}:\d{2}:\d{2}[,.]\d{3}\s*-->\s*\d{2}:\d{2}:\d{2}[,.]\d{3})\s*\n([\s\S]+)$")
            for block in blocks:
                match = time_re.match(block.strip())
                if not match:
                    continue
                number, timestamp, text = match.groups()
                text = "\n".join(line.strip() for line in text.splitlines()).strip()
                marker = ""
                marker_match = re.match(r"^(\s*(?:♂️|♀️|♂|♀|\[\s*[MF]\s*\]|(?:male|female|man|woman|ប្រុស|ស្រី)\s*:)\s*)", text, re.I)
                if marker_match:
                    marker = marker_match.group(1)
                    text = text[len(marker):].strip()
                cues.append({"number": number, "time": timestamp.strip(), "text": text, "marker": marker})
            if not cues:
                raise ValueError("មិនឃើញជួរ SRT ត្រឹមត្រូវទេ។")

            chunks = [(start, cues[start:start + 30]) for start in range(0, len(cues), 30)]

            def translate_chunk(chunk_start: int, chunk: list[dict]) -> tuple[int, list[str]]:
                source_rows = [{"index": i, "text": cue["text"]} for i, cue in enumerate(chunk)]
                request_payload = {
                    "contents": [{"role": "user", "parts": [{"text": (
                        "Translate every subtitle into concise, natural spoken Khmer. Preserve the complete meaning, names (transliterate names into Khmer), tone and short dialogue style. "
                        "Return one Khmer translation per supplied index; do not omit, merge, split, add or reorder subtitles. Keep nonverbal reactions as suitable Khmer words. "
                        "Use Khmer script only for translated words; do not copy source-language text. Return JSON only.\n" + json.dumps(source_rows, ensure_ascii=False)
                    )}]}],
                    "generationConfig": {"responseMimeType": "application/json", "responseJsonSchema": {
                        "type": "object", "properties": {"translations": {"type": "array", "items": {"type": "object", "properties": {
                            "index": {"type": "integer"}, "khmer_text": {"type": "string"}}, "required": ["index", "khmer_text"]}}}, "required": ["translations"]
                    }, "maxOutputTokens": 8192},
                }
                errors = []
                for attempt in range(len(api_keys) * len(models)):
                    key = api_keys[attempt % len(api_keys)]
                    model = models[(attempt // len(api_keys)) % len(models)]
                    try:
                        set_progress(phase="translate-srt", message=f"Gemini កំពុងបកប្រែ SRT បាច់ទី {chunk_start // 30 + 1}/{len(chunks)}...")
                        body, _ = gemini_request(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent", key,
                            json.dumps(request_payload, ensure_ascii=False).encode("utf-8"), headers={"Content-Type": "application/json"}, timeout=120)
                        result = json.loads(body.decode("utf-8"))
                        candidates = result.get("candidates", [])
                        response_text = "".join(part.get("text", "") for part in candidates[0].get("content", {}).get("parts", []) if isinstance(part, dict)) if candidates else ""
                        parsed = parse_gemini_json(response_text)
                        rows = parsed.get("translations", [])
                        by_index = {int(row["index"]): str(row.get("khmer_text", "")).strip() for row in rows if isinstance(row, dict) and "index" in row}
                        values = [by_index.get(i, "") for i in range(len(chunk))]
                        if len(by_index) != len(chunk) or any(not value for value in values):
                            raise RuntimeError("Gemini មិនបានបកប្រែគ្រប់ជួរទេ។")
                        if any(contains_non_khmer_letters(value) for value in values):
                            raise RuntimeError("មានអក្សរភាសាដើមនៅសល់ក្នុងលទ្ធផល។")
                        return chunk_start, values
                    except Exception as exc:
                        errors.append(str(exc))
                raise RuntimeError(f"បកប្រែ SRT បរាជ័យនៅជួរទី {chunk_start + 1}៖ {errors[-1] if errors else 'Gemini error'}")

            translated_count = 0
            worker_count = min(VIDEO_TRANSCRIBE_WORKERS, len(chunks), max(1, len(api_keys) * 2))
            set_progress(phase="translate-srt", done=0, total=len(cues),
                         message=f"កំពុងបកប្រែ SRT {len(cues)} ជួរ (ដំណើរការ {worker_count} បាច់ស្របគ្នា)...")
            with concurrent.futures.ThreadPoolExecutor(max_workers=worker_count) as pool:
                futures = {pool.submit(translate_chunk, start, chunk): (start, chunk) for start, chunk in chunks}
                for future in concurrent.futures.as_completed(futures):
                    chunk_start, values = future.result()
                    chunk = cues[chunk_start:chunk_start + len(values)]
                    for cue, value in zip(chunk, values):
                        cue["translated"] = value
                    translated_count += len(values)
                    set_progress(phase="translate-srt", done=translated_count, total=len(cues),
                                 message=f"បានបកប្រែ SRT {translated_count}/{len(cues)} ជួរ...")
            output = "\n\n".join(f"{cue['number']}\n{cue['time']}\n{cue['marker']}{cue['translated']}" for cue in cues) + "\n"
            self._send_json(200, {"ok": True, "srt": output, "count": len(cues)})
            set_progress(phase="done", done=len(cues), total=len(cues), message="បកប្រែ SRT រួចរាល់។")
        except Exception as exc:
            message = str(exc)
            set_progress(phase="error", error=message, message=message)
            self._send_json(400, {"error": message})

    def handle_refine_khmer(self) -> None:
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if size < 1 or size > 10_000_000:
                raise ValueError("បញ្ជី subtitle ត្រូវមានទំហំតិចជាង 10 MB។")
            request_data = json.loads(self.rfile.read(size).decode("utf-8-sig"))
            if not isinstance(request_data, dict):
                raise ValueError("ទិន្នន័យ subtitle មិនត្រឹមត្រូវទេ។")
            texts = request_data.get("texts")
            api_keys = request_data.get("geminiKeys")
            models = request_data.get("models")
            if not isinstance(texts, list) or not texts or len(texts) > 5000:
                raise ValueError("ចំនួនជួរ subtitle ត្រូវស្ថិតចន្លោះ 1 ដល់ 5000។")
            if not isinstance(api_keys, list):
                raise ValueError("បញ្ជី Gemini API Key មិនត្រឹមត្រូវទេ។")
            api_keys = list(dict.fromkeys(key.strip() for key in api_keys if isinstance(key, str) and key.strip()))
            if not api_keys or len(api_keys) > MAX_GEMINI_API_KEYS:
                raise ValueError("សូមបញ្ចូល Gemini API Key យ៉ាងតិចមួយ។")
            if not isinstance(models, list):
                models = []
            models = list(dict.fromkeys(model.strip() for model in models if isinstance(model, str) and model.strip()))
            if any(model not in GEMINI_MODELS for model in models):
                raise ValueError("មាន Gemini model មួយមិនស្គាល់ ឬមិនគាំទ្រ។")
            if not models:
                models = GEMINI_MODEL_CYCLE[:]

            cleaned = []
            for index, text in enumerate(texts):
                if not isinstance(text, str):
                    raise ValueError(f"អត្ថបទជួរទី {index + 1} មិនត្រឹមត្រូវទេ។")
                cleaned.append(text.strip())
            output = [""] * len(cleaned)
            chunk_starts = list(range(0, len(cleaned), 60))

            def polish_chunk(chunk_start: int) -> tuple[int, list[str]]:
                chunk = cleaned[chunk_start:chunk_start + 60]
                rows = [{"index": i, "khmer_text": value} for i, value in enumerate(chunk) if value]
                if not rows:
                    return chunk_start, chunk
                prompt = (
                    "Prepare every supplied subtitle line as polished, natural, engaging spoken Khmer for a story narration. Some input lines may still contain Thai, Chinese, English, or other source-language text because an earlier translation was incomplete: translate all such content into Khmer, then polish any Khmer that is already present. "
                    "Preserve the complete meaning, facts, character intent, emotional tone, and approximate length. Do not add information, remove meaning, explain, summarize, merge or split lines, or change their order. Return exactly one Khmer-only line for every supplied index. "
                    "Do not leave Thai, Chinese, Japanese, Korean, Latin, or other non-Khmer letters in the output. Transliterate names into Khmer. Keep dialogue natural and speakable; avoid stiff literal wording. Return JSON only.\n"
                    + json.dumps(rows, ensure_ascii=False)
                )
                payload = {"contents": [{"role": "user", "parts": [{"text": prompt}]}], "generationConfig": {
                    "responseMimeType": "application/json", "responseJsonSchema": {"type": "object", "properties": {
                        "translations": {"type": "array", "items": {"type": "object", "properties": {
                            "index": {"type": "integer"}, "khmer_text": {"type": "string"}}, "required": ["index", "khmer_text"]}}
                    }, "required": ["translations"]}, "maxOutputTokens": 8192}}
                polished = None
                errors = []
                for attempt in range(len(api_keys) * len(models)):
                    key = api_keys[attempt % len(api_keys)]
                    model = models[(attempt // len(api_keys)) % len(models)]
                    try:
                        set_progress(phase="refining", done=chunk_start, total=len(cleaned),
                                     message=f"Gemini កំពុងសម្រួលឃ្លាខ្មែរ {chunk_start + 1}-{min(chunk_start + len(chunk), len(cleaned))}/{len(cleaned)} មុនបង្កើតសំឡេង...")
                        body, _ = gemini_request(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent", key,
                            json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers={"Content-Type": "application/json"}, timeout=120)
                        response = json.loads(body.decode("utf-8"))
                        candidates = response.get("candidates", [])
                        response_text = "".join(part.get("text", "") for part in candidates[0].get("content", {}).get("parts", []) if isinstance(part, dict)) if candidates else ""
                        parsed = parse_gemini_json(response_text)
                        translations = parsed.get("translations", [])
                        by_index = {int(row["index"]): str(row.get("khmer_text", "")).strip() for row in translations if isinstance(row, dict) and "index" in row}
                        expected_indexes = {row["index"] for row in rows}
                        if set(by_index) != expected_indexes or any(not by_index[index] for index in expected_indexes):
                            raise RuntimeError("Gemini មិនបានកែអត្ថបទគ្រប់ជួរទេ។")
                        foreign_rows = [index for index in expected_indexes if contains_non_khmer_letters(by_index[index])]
                        if foreign_rows:
                            raise RuntimeError(f"Gemini នៅទុកអក្សរភាសាដើមក្នុងជួរលេខ {foreign_rows[0] + chunk_start + 1}។ កំពុងសាក model/key ផ្សេង។")
                        polished = by_index
                        break
                    except Exception as exc:
                        errors.append(str(exc))
                if polished is None:
                    raise RuntimeError(f"សម្រួលអត្ថបទខ្មែរបរាជ័យនៅជួរទី {chunk_start + 1}៖ {errors[-1] if errors else 'Gemini error'}")
                return chunk_start, [polished.get(offset, original) if original else original for offset, original in enumerate(chunk)]

            worker_count = min(8, len(chunk_starts), max(1, len(api_keys) * 2))
            completed_rows = 0
            with concurrent.futures.ThreadPoolExecutor(max_workers=worker_count) as pool:
                futures = [pool.submit(polish_chunk, start) for start in chunk_starts]
                for future in concurrent.futures.as_completed(futures):
                    chunk_start, values = future.result()
                    output[chunk_start:chunk_start + len(values)] = values
                    completed_rows += len(values)
                    set_progress(phase="refining", done=completed_rows, total=len(cleaned),
                                 message=f"សម្រួលឃ្លាខ្មែរ {completed_rows}/{len(cleaned)} ជួរ • {worker_count} ផ្នែកស្របគ្នា...")

            self._send_json(200, {"ok": True, "texts": output, "count": len(output)})
            set_progress(phase="done", done=len(output), total=len(output), message="សម្រួលឃ្លាខ្មែរ រួចរាល់។")
        except Exception as exc:
            message = str(exc)
            set_progress(phase="error", error=message, message=message)
            self._send_json(400, {"error": message})

    def handle_video_to_srt(self) -> None:
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if size < 1 or size > MAX_VIDEO_BYTES:
                raise ValueError("វីដេអូត្រូវមានទំហំតិចជាង 2 GB។")
            keys_header = self.headers.get("X-Gemini-Keys", "")
            try:
                api_keys = json.loads(keys_header) if keys_header else []
            except json.JSONDecodeError as exc:
                raise ValueError("បញ្ជី Gemini API key មិនត្រឹមត្រូវទេ។") from exc
            if not isinstance(api_keys, list):
                raise ValueError("បញ្ជី Gemini API key ត្រូវតែជាបញ្ជី។")
            if not api_keys and self.headers.get("X-Gemini-Key"):
                api_keys = [self.headers.get("X-Gemini-Key", "").strip()]
            api_keys = list(dict.fromkeys(key.strip() for key in api_keys if isinstance(key, str) and key.strip()))
            if not api_keys:
                raise ValueError("សូមបន្ថែម Gemini API key យ៉ាងតិចមួយពី Google AI Studio មុនសិន។")
            if len(api_keys) > MAX_GEMINI_API_KEYS:
                raise ValueError(f"អាចរក្សាទុក Gemini API key បានអតិបរមា {MAX_GEMINI_API_KEYS} គ្រាប់។")
            model = self.headers.get("X-Gemini-Model", GEMINI_MODEL).strip()
            try:
                requested_models = json.loads(self.headers.get("X-Gemini-Models", "[]"))
            except json.JSONDecodeError as exc:
                raise ValueError("បញ្ជី Gemini models មិនត្រឹមត្រូវទេ។") from exc
            if not isinstance(requested_models, list):
                raise ValueError("បញ្ជី Gemini models ត្រូវតែជាបញ្ជី។")
            models = list(dict.fromkeys(item.strip() for item in requested_models if isinstance(item, str) and item.strip()))
            if not models:
                models = [model]
            if model not in GEMINI_MODELS or any(item not in GEMINI_MODELS for item in models):
                raise ValueError("មាន Gemini model មួយមិនស្គាល់ ឬមិនគាំទ្រ។")
            if model in models:
                start_model = models.index(model)
                models = models[start_model:] + models[:start_model]
            raw_name = urllib.parse.unquote(self.headers.get("X-Filename", "video.mp4"))
            filename = Path(raw_name.replace("\\", "/")).name or "video.mp4"
            suffix = Path(filename).suffix.lower()
            if suffix not in VIDEO_EXTENSIONS:
                raise ValueError("ឯកសារនេះមិនមែនជាទម្រង់វីដេអូដែលគាំទ្រទេ។")

            set_progress(phase="upload", done=0, total=size, message="កំពុងទទួលវីដេអូ...")
            with tempfile.TemporaryDirectory(prefix="srt-video-") as temp_name:
                temp = Path(temp_name)
                video_path = temp / ("input" + suffix)
                remaining = size
                received = 0
                with video_path.open("wb") as video_file:
                    while remaining:
                        block = self.rfile.read(min(1024 * 1024, remaining))
                        if not block:
                            raise ConnectionError("ការផ្ទុកវីដេអូត្រូវបានកាត់ផ្តាច់។")
                        video_file.write(block)
                        received += len(block)
                        remaining -= len(block)
                        if received == size or received % (8 * 1024 * 1024) < len(block):
                            set_progress(done=received, total=size)
                result = gemini_transcribe_and_translate_video(video_path, temp, api_keys, models)

            cache_key = self.headers.get("X-Transcript-Cache-Key", "").strip().lower()
            if re.fullmatch(r"[0-9a-f]{64}", cache_key):
                cache_path = TRANSCRIPT_CACHE_DIR / f"{cache_key}.json"
                cache_temp = cache_path.with_suffix(f".{uuid.uuid4().hex}.tmp")
                try:
                    cache_temp.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
                    os.replace(cache_temp, cache_path)
                except OSError as exc:
                    self.log_error("Could not save transcript cache: %s", exc)
                    try:
                        cache_temp.unlink(missing_ok=True)
                    except OSError:
                        pass

            self._send_json(200, result)
            set_progress(phase="done", done=result["count"], total=result["count"], message="រួចរាល់។")
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            set_progress(phase="disconnected", error="ការតភ្ជាប់ត្រូវបានបិទកំឡុងពេលផ្ទុកវីដេអូ។")
        except Exception as exc:
            message = str(exc)
            set_progress(phase="error", error=message, message=message)
            try:
                self._send_json(500, {"error": message})
            except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                return

    def do_POST(self):
        # Log request arrival immediately; the standard HTTP access log is emitted
        # only when the long-running media job sends its response.
        self.log_message("POST %s started (%s bytes)", self.path, self.headers.get("Content-Length", "unknown"))
        if self.path == "/api/app-update/install":
            self.handle_app_update_install()
            return
        if self.path == "/api/video-to-srt":
            self.handle_video_to_srt()
            return
        if self.path == "/api/translate-srt":
            self.handle_translate_srt()
            return
        if self.path == "/api/refine-khmer":
            self.handle_refine_khmer()
            return
        if self.path == "/api/overlay-upload":
            self.handle_overlay_upload()
            return
        if self.path == "/api/export-video":
            self.handle_export_video()
            return
        if self.path == "/api/export-video/captions":
            self.handle_export_captions()
            return
        if self.path == "/api/remove-vocals":
            self.handle_remove_vocals()
            return
        if self.path != "/api/generate":
            self.send_error(404)
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if size < 1 or size > 10_000_000:
                raise ValueError("សំណើមានទំហំមិនត្រឹមត្រូវ។")
            payload = json.loads(self.rfile.read(size))
            segments = payload.get("segments", [])
            if not segments or len(segments) > 5000:
                raise ValueError("សូមផ្ទុកអត្ថបទពី 1 ដល់ 5000 ជួរ។")
            job_id = str(payload.get("jobId", "")).strip()
            if job_id:
                audio_path = batch_job_file(job_id, "generated-audio.mp3")
            else:
                audio_path = GENERATED_AUDIO
            set_progress(phase="speech", done=0, total=len(segments), error="")
            audio, fallback_count, skipped_count = asyncio.run(render_segments(
                segments, payload.get("renderUrls"), payload.get("voiceStyle", "story"),
                payload.get("voiceEffect", "warm"), payload.get("ttsProvider", "edge"),
                payload.get("geminiKeys", []), payload.get("ttsModel", "gemini-3.8-flash-tts"),
            ))
            audio_path.write_bytes(audio)
            set_progress(phase="done", done=len(segments), total=len(segments))
            body = json.dumps({"ok": True, "size": len(audio), "fallbacks": fallback_count, "skipped": skipped_count}, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            # The browser or host security software may close a large MP3 response.
            # Do not try to send a second error response on the already-closed socket.
            set_progress(phase="disconnected", error="ការតភ្ជាប់ត្រូវបានបិទមុនពេលផ្ញើ MP3 ចប់។")
            return
        except Exception as exc:  # return service errors to the UI
            set_progress(phase="error", error=str(exc))
            message = json.dumps({"error": str(exc)}, ensure_ascii=False).encode("utf-8")
            self.send_response(400)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(message)))
            self.end_headers()
            try:
                self.wfile.write(message)
            except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                return

    def handle_overlay_upload(self) -> None:
        target: Path | None = None
        try:
            kind = self.headers.get("X-Overlay-Kind", "")
            raw_name = urllib.parse.unquote(self.headers.get("X-Filename", "overlay"))
            extension = Path(raw_name.replace("\\", "/")).suffix.lower()
            allowed = IMAGE_EXTENSIONS if kind == "logo" else VIDEO_EXTENSIONS if kind == "video" else set()
            if extension not in allowed:
                raise ValueError("Logo ត្រូវជា PNG/JPG/WebP ហើយ Video Ad ត្រូវជាទម្រង់វីដេអូដែលគាំទ្រ។")
            size = int(self.headers.get("Content-Length", "0"))
            if size < 1 or size > MAX_OVERLAY_BYTES:
                raise ValueError("ឯកសារ Overlay ត្រូវមានទំហំក្រោម 512 MB។")
            OVERLAY_ASSET_DIR.mkdir(parents=True, exist_ok=True)
            target = OVERLAY_ASSET_DIR / (uuid.uuid4().hex + extension)
            remaining = size
            with target.open("wb") as output:
                while remaining:
                    block = self.rfile.read(min(1024 * 1024, remaining))
                    if not block:
                        raise ConnectionError("ការផ្ទុកឯកសារ Overlay ត្រូវបានកាត់ផ្តាច់។")
                    output.write(block)
                    remaining -= len(block)
            has_audio = False
            if kind == "video":
                ffprobe = shutil.which("ffprobe")
                if ffprobe:
                    probe = subprocess.run(
                        [ffprobe, "-v", "error", "-show_entries", "stream=codec_type", "-of", "json", str(target)],
                        capture_output=True, text=True, timeout=60,
                    )
                    if probe.returncode == 0:
                        try:
                            has_audio = any(stream.get("codec_type") == "audio" for stream in json.loads(probe.stdout).get("streams", []))
                        except (json.JSONDecodeError, AttributeError, TypeError):
                            pass
            self._send_json(200, {"ok": True, "assetId": target.stem, "kind": kind, "size": size, "hasAudio": has_audio})
        except Exception as exc:
            if target and target.exists():
                target.unlink(missing_ok=True)
            try:
                self._send_json(400, {"error": str(exc)})
            except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                return

    def handle_export_video(self) -> None:
        try:
            job_id = self.headers.get("X-Batch-Job-Id", "").strip()
            if job_id:
                audio_path = batch_job_file(job_id, "generated-audio.mp3")
                subtitles_path = batch_job_file(job_id, "subtitles.srt")
                generated_video_path = batch_job_file(job_id, "dubbed.mp4")
                background_audio_path = batch_job_file(job_id, "background-no-vocals.mp3")
                background_hash_path = batch_job_file(job_id, "background-source.sha256")
            else:
                audio_path = GENERATED_AUDIO
                subtitles_path = GENERATED_SUBTITLES
                generated_video_path = GENERATED_VIDEO
                background_audio_path = BACKGROUND_AUDIO
                background_hash_path = BACKGROUND_SOURCE_HASH
            if not audio_path.is_file() or audio_path.stat().st_size == 0:
                raise ValueError("សូម Generate MP3 មុន Export Video។")
            size = int(self.headers.get("Content-Length", "0"))
            if size < 1 or size > MAX_VIDEO_BYTES:
                raise ValueError("វីដេអូត្រូវមានទំហំចន្លោះ 1 byte ដល់ 2 GB។")
            raw_name = urllib.parse.unquote(self.headers.get("X-Filename", "video.mp4"))
            filename = Path(raw_name.replace("\\", "/")).name or "video.mp4"
            suffix = Path(filename).suffix.lower()
            if suffix not in VIDEO_EXTENSIONS:
                raise ValueError("ទម្រង់វីដេអូនេះមិនគាំទ្រទេ។")
            include_subtitles = self.headers.get("X-Burn-Subtitles", "false").lower() == "true"
            subtitle_mode = self.headers.get("X-Subtitle-Mode", "burn").lower()
            if subtitle_mode not in {"burn", "track"}:
                subtitle_mode = "burn"
            burn_subtitles = include_subtitles and subtitle_mode == "burn"
            subtitle_track = include_subtitles and subtitle_mode == "track"
            blur_source_subtitles = self.headers.get("X-Blur-Original-Subtitles", "false").lower() == "true"
            try:
                blur_x_percent = max(0.0, min(95.0, float(self.headers.get("X-Blur-Subtitle-X", "5"))))
                blur_y_percent = max(0.0, min(95.0, float(self.headers.get("X-Blur-Subtitle-Y", "76"))))
                blur_width_percent = max(5.0, min(100.0, float(self.headers.get("X-Blur-Subtitle-Width", "90"))))
                blur_height_percent = max(5.0, min(100.0, float(self.headers.get("X-Blur-Subtitle-Height", "18"))))
            except ValueError:
                blur_x_percent, blur_y_percent, blur_width_percent, blur_height_percent = 5.0, 76.0, 90.0, 18.0
            blur_x_percent = min(blur_x_percent, 100.0 - blur_width_percent)
            blur_y_percent = min(blur_y_percent, 100.0 - blur_height_percent)
            try:
                watermark_config = json.loads(urllib.parse.unquote(self.headers.get("X-Text-Watermark", "%7B%7D")))
            except json.JSONDecodeError as exc:
                raise ValueError("ការកំណត់អក្សរ Watermark មិនត្រឹមត្រូវទេ។") from exc
            if not isinstance(watermark_config, dict):
                watermark_config = {}
            watermark_text = str(watermark_config.get("text", "")).strip()[:120]
            watermark_color = str(watermark_config.get("color", "#ffffff"))
            if not re.fullmatch(r"#[0-9a-fA-F]{6}", watermark_color):
                watermark_color = "#ffffff"
            provided_color_segments = watermark_config.get("colorSegments")
            watermark_color_segments = []
            if isinstance(provided_color_segments, list) and len(provided_color_segments) <= 120:
                for segment in provided_color_segments:
                    if not isinstance(segment, dict):
                        continue
                    segment_text = str(segment.get("text", ""))[:120]
                    segment_color = str(segment.get("color", watermark_color))
                    if segment_text and re.fullmatch(r"#[0-9a-fA-F]{6}", segment_color):
                        watermark_color_segments.append((segment_text, segment_color))
            if not watermark_color_segments or "".join(part for part, _ in watermark_color_segments) != watermark_text:
                watermark_color_segments = [(watermark_text, watermark_color)] if watermark_text else []
            watermark_enabled = bool(watermark_config.get("enabled")) and bool(watermark_text)
            try:
                watermark_opacity = max(0.10, min(0.80, float(watermark_config.get("opacity", 0.28))))
                watermark_size = max(0.02, min(0.10, float(watermark_config.get("size", 0.045))))
                watermark_speed = max(6.0, min(60.0, float(watermark_config.get("speed", 18))))
                watermark_direction = str(watermark_config.get("direction", "left"))
                watermark_x = max(5.0, min(95.0, float(watermark_config.get("x", 50))))
                watermark_y = max(5.0, min(95.0, float(watermark_config.get("y", 50))))
                if watermark_direction not in {"left", "right", "up", "down"}:
                    watermark_direction = "left"
            except (TypeError, ValueError):
                watermark_opacity, watermark_size, watermark_speed, watermark_direction, watermark_x, watermark_y = 0.28, 0.045, 18.0, "left", 50.0, 50.0
            if include_subtitles and not subtitles_path.is_file():
                raise ValueError("មិនមាន Subtitle សម្រាប់បញ្ចូលទេ។ សូមពិនិត្យ Subtitle នៅ Editor ហើយ Export ម្តងទៀត។")
            try:
                overlay_config = json.loads(self.headers.get("X-Overlay-Config", "[]"))
            except json.JSONDecodeError as exc:
                raise ValueError("ការកំណត់ Logo/Ad Overlay មិនត្រឹមត្រូវទេ។") from exc
            if not isinstance(overlay_config, list) or len(overlay_config) > 20:
                raise ValueError("អាចដាក់ Logo និង Video Ads បានអតិបរមា 20 ស្រទាប់។")
            overlay_assets = []
            for item in overlay_config:
                if not isinstance(item, dict):
                    raise ValueError("ការកំណត់ Overlay មិនត្រឹមត្រូវទេ។")
                kind = item.get("kind")
                asset_id = str(item.get("assetId", ""))
                if kind not in {"logo", "video"} or not re.fullmatch(r"[0-9a-f]{32}", asset_id):
                    raise ValueError("ឯកសារ Overlay មិនត្រឹមត្រូវ ឬត្រូវបានដកចេញហើយ។")
                extensions = IMAGE_EXTENSIONS if kind == "logo" else VIDEO_EXTENSIONS
                asset_path = next((OVERLAY_ASSET_DIR / (asset_id + ext) for ext in extensions if (OVERLAY_ASSET_DIR / (asset_id + ext)).is_file()), None)
                if asset_path is None:
                    raise ValueError("ឯកសារ Logo/Ad មិនមាននៅលើ Server ទេ។ សូមបន្ថែមឯកសារនោះម្តងទៀត។")
                try:
                    start_time = max(0.0, float(item.get("start", 0)))
                    end_time = max(0.0, float(item.get("end", 0)))
                    x_percent = max(0.0, min(100.0, float(item.get("x", 0))))
                    y_percent = max(0.0, min(100.0, float(item.get("y", 0))))
                    width_percent = max(5.0, min(70.0, float(item.get("width", 20))))
                except (TypeError, ValueError) as exc:
                    raise ValueError("ទីតាំង ទំហំ ឬពេលបង្ហាញ Overlay មិនត្រឹមត្រូវទេ។") from exc
                if end_time <= start_time:
                    raise ValueError("ម៉ោងបញ្ចប់ Overlay ត្រូវធំជាងម៉ោងចាប់ផ្តើម។")
                overlay_assets.append({"kind": kind, "path": asset_path, "start": start_time, "end": end_time,
                                       "x": x_percent, "y": y_percent, "width": width_percent,
                                       "includeAudio": bool(item.get("includeAudio", False))})
            style_used = {}
            ffmpeg = shutil.which("ffmpeg")
            if not ffmpeg:
                raise RuntimeError("ត្រូវដំឡើង FFmpeg និងបន្ថែមវាទៅ PATH ដើម្បី Export Video។")
            set_progress(phase="export", done=0, total=size, message="កំពុងផ្ទុកវីដេអូសម្រាប់ Export...")
            with tempfile.TemporaryDirectory(prefix="srt-export-") as temp_name:
                temp = Path(temp_name)
                source = temp / ("source" + suffix)
                output = temp / "dubbed.mp4"
                remaining = size
                received = 0
                use_background_audio = self.headers.get("X-Use-Background-Audio", "false").lower() == "true"
                source_digest = hashlib.sha256() if use_background_audio else None
                with source.open("wb") as video_file:
                    while remaining:
                        block = self.rfile.read(min(1024 * 1024, remaining))
                        if not block:
                            raise ConnectionError("ការផ្ទុកវីដេអូត្រូវបានកាត់ផ្តាច់។")
                        video_file.write(block)
                        if source_digest is not None:
                            source_digest.update(block)
                        received += len(block)
                        remaining -= len(block)
                        if received == size or received % (8 * 1024 * 1024) < len(block):
                            set_progress(done=received, total=size, message="កំពុងផ្ទុកវីដេអូសម្រាប់ Export...")
                use_background_audio = self.headers.get("X-Use-Background-Audio", "false").lower() == "true"
                if use_background_audio:
                    if not background_audio_path.is_file() or not background_hash_path.is_file():
                        raise ValueError("មិនទាន់មានសំឡេងរឿងដែលបាន Remove Vocal សម្រាប់វីដេអូនេះទេ។")
                    stored_background_metadata = background_hash_path.read_text(encoding="ascii").splitlines()
                    if not stored_background_metadata or stored_background_metadata[0].strip() != source_digest.hexdigest():
                        raise ValueError("សំឡេង Remove Vocal មិនត្រូវនឹងវីដេអូដែលបានជ្រើសទេ។ សូម Remove Vocal ម្តងទៀត។")
                set_progress(phase="export", done=0, total=1, message="កំពុងបញ្ចូលសំឡេងខ្មែរទៅក្នុងវីដេអូ...")
                video_filters = []
                ffprobe = shutil.which("ffprobe")
                if not ffprobe:
                    raise RuntimeError("ត្រូវដំឡើង ffprobe ដើម្បីពិនិត្យវីដេអូសម្រាប់ Export។")
                source_duration = ffprobe_duration(source)
                for overlay in overlay_assets:
                    overlay["end"] = min(overlay["end"], source_duration)
                    if overlay["start"] >= source_duration or overlay["end"] <= overlay["start"]:
                        raise ValueError("ពេលបង្ហាញ Logo/Ad ត្រូវស្ថិតក្នុងរយៈពេលវីដេអូដើម។")
                    if overlay["kind"] == "video" and overlay["includeAudio"]:
                        ad_probe = subprocess.run(
                            [ffprobe, "-v", "error", "-show_entries", "stream=codec_type", "-of", "json", str(overlay["path"])],
                            capture_output=True, text=True, timeout=60,
                        )
                        try:
                            has_ad_audio = any(stream.get("codec_type") == "audio" for stream in json.loads(ad_probe.stdout).get("streams", []))
                        except (json.JSONDecodeError, AttributeError, TypeError):
                            has_ad_audio = False
                        if not has_ad_audio:
                            raise ValueError("Video Ad ដែលបានជ្រើសមិនមានសំឡេងទេ។")
                codec_probe = subprocess.run(
                    [ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_name,width,height",
                     "-of", "json", str(source)],
                    capture_output=True, text=True, timeout=60,
                )
                try:
                    video_stream = json.loads(codec_probe.stdout)["streams"][0]
                except (json.JSONDecodeError, KeyError, IndexError, TypeError) as exc:
                    detail = (codec_probe.stderr or "").strip()[-300:]
                    raise RuntimeError("មិនអាចអានព័ត៌មានវីដេអូសម្រាប់ Export បានទេ។ " + detail) from exc
                video_codec = video_stream.get("codec_name", "")
                copy_video = not burn_subtitles and not overlay_assets and not blur_source_subtitles and not watermark_enabled and video_codec in {"h264", "hevc", "av1"}
                hardware_encode_args = None
                source_avg_bitrate = max(1, int(size * 8 / max(source_duration, 0.1)))
                target_video_bitrate = max(2_500_000, int(source_avg_bitrate * 1.25))
                bitrate_args = [
                    "-b:v", str(target_video_bitrate),
                    "-maxrate", str(max(target_video_bitrate, int(target_video_bitrate * 1.1))),
                    "-bufsize", str(target_video_bitrate * 2),
                ]
                if copy_video:
                    video_encode_args = ["-c:v", "copy"]
                else:
                    # Burning captions requires re-encoding the picture. Use
                    # NVIDIA hardware encoding when both the driver and FFmpeg
                    # encoder are available; otherwise use a fast CPU preset
                    # with a higher CRF to prevent output files ballooning.
                    ffmpeg_encoders = subprocess.run(
                        [ffmpeg, "-hide_banner", "-encoders"],
                        capture_output=True, text=True, timeout=20,
                    )
                    nvidia_smi = shutil.which("nvidia-smi")
                    gpu_ready = False
                    if nvidia_smi and "h264_nvenc" in ffmpeg_encoders.stdout:
                        try:
                            gpu_ready = subprocess.run(
                                [nvidia_smi, "-L"], capture_output=True, text=True, timeout=5,
                            ).returncode == 0
                        except (OSError, subprocess.TimeoutExpired):
                            gpu_ready = False
                    if gpu_ready:
                        hardware_encode_args = [
                            "-c:v", "h264_nvenc", "-preset", "p1", "-tune", "hq", "-profile:v", "high",
                            "-rc", "vbr", *bitrate_args, "-pix_fmt", "yuv420p",
                        ]
                        video_encode_args = hardware_encode_args
                    elif "h264_qsv" in ffmpeg_encoders.stdout:
                        # Intel Quick Sync can encode filtered frames much
                        # faster than the CPU on supported Intel systems.
                        hardware_encode_args = [
                            "-c:v", "h264_qsv", "-preset", "veryfast", "-profile:v", "high", *bitrate_args, "-pix_fmt", "nv12",
                        ]
                        video_encode_args = hardware_encode_args
                    elif "h264_amf" in ffmpeg_encoders.stdout:
                        # Use AMD's hardware encoder when the local FFmpeg
                        # build provides it; the normal CPU fallback handles
                        # systems without an available AMF device.
                        hardware_encode_args = [
                            "-c:v", "h264_amf", "-quality", "speed", "-profile:v", "high", *bitrate_args, "-pix_fmt", "yuv420p",
                        ]
                        video_encode_args = hardware_encode_args
                    else:
                        video_encode_args = [
                            "-c:v", "libx264", "-preset", X264_PRESET, "-profile:v", "high", *bitrate_args, "-pix_fmt", "yuv420p",
                        ]
                if burn_subtitles:
                    font_name = urllib.parse.unquote(self.headers.get("X-Subtitle-Font", "Khmer%20OS%20Muol%20Light"))
                    if font_name not in SUBTITLE_FONTS:
                        font_name = "Khmer OS Muol Light"
                    try:
                        font_size = max(10, min(120, int(self.headers.get("X-Subtitle-Size", "52"))))
                    except ValueError:
                        font_size = 52
                    text_color = str(self.headers.get("X-Subtitle-Color", "#ffffff"))
                    if not re.fullmatch(r"#[0-9a-fA-F]{6}", text_color):
                        text_color = "#ffffff"
                    try:
                        subtitle_x = max(5.0, min(95.0, float(self.headers.get("X-Subtitle-X", "50"))))
                        subtitle_y = max(5.0, min(95.0, float(self.headers.get("X-Subtitle-Y", "82"))))
                    except ValueError:
                        subtitle_x, subtitle_y = 50.0, 82.0
                    style_used = {"fontFamily": font_name, "fontSize": font_size, "textColor": text_color}
                    try:
                        width, height = int(video_stream["width"]), int(video_stream["height"])
                    except (ValueError, TypeError, KeyError) as exc:
                        raise RuntimeError("មិនអាចអានទំហំវីដេអូសម្រាប់កំណត់ Subtitle បានទេ។") from exc
                    styled_captions = temp / "captions.ass"
                    write_styled_ass(
                        subtitles_path.read_text(encoding="utf-8"),
                        styled_captions, font_name, font_size, text_color, width, height, subtitle_x, subtitle_y,
                    )
                    # H.264 yuv420p requires even frame dimensions. Some source
                    # clips have odd dimensions and libx264 otherwise fails to
                    # open with EINVAL before writing any packets.
                    video_filters = ["-vf", "ass=captions.ass,scale=trunc(iw/2)*2:trunc(ih/2)*2"]
                command = [ffmpeg, "-nostdin", "-y", "-hide_banner", "-loglevel", "error",
                           "-filter_threads", "1", "-filter_complex_threads", "1",
                           "-i", str(source), "-i", str(audio_path)]
                if use_background_audio:
                    command.extend(["-i", str(background_audio_path)])
                next_input = 3 if use_background_audio else 2
                subtitle_input_index = None
                if subtitle_track:
                    subtitle_input_index = next_input
                    command.extend(["-i", str(subtitles_path)])
                    next_input += 1
                for overlay in overlay_assets:
                    overlay["input_index"] = next_input
                    overlay_span = f'{max(0.1, overlay["end"] - overlay["start"]) + 0.5:.3f}'
                    if overlay["kind"] == "logo":
                        command.extend(["-loop", "1", "-framerate", "30", "-t", overlay_span, "-i", str(overlay["path"])])
                    else:
                        command.extend(["-stream_loop", "-1", "-t", overlay_span, "-i", str(overlay["path"])])
                    next_input += 1

                filter_parts = []
                video_map = "0:v:0"
                audio_map = "1:a:0"
                video_filters = []
                if watermark_enabled:
                    width, height = int(video_stream["width"]), int(video_stream["height"])
                    safe_text = watermark_text.replace("\\", "\\\\").replace("{", "｛").replace("}", "｝").replace("\n", " ").replace("\r", " ")
                    alpha = round((1.0 - watermark_opacity) * 255)
                    font_size = max(18, round(height * watermark_size))
                    watermark_ass = temp / "watermark.ass"
                    playres_x, playres_y = width, height
                    color_rgb = watermark_color[1:]
                    color_bgr = color_rgb[4:6] + color_rgb[2:4] + color_rgb[0:2]
                    style = f"Style: Watermark,Khmer OS Siemreap,{font_size},&H{alpha:02X}{color_bgr},&H{alpha:02X}{color_bgr},&H{alpha:02X}000000,&H{alpha:02X}000000,0,0,0,0,100,100,0,0,1,1,0,5,10,10,10,1"
                    ass_lines = ["[Script Info]", "ScriptType: v4.00+", f"PlayResX: {playres_x}", f"PlayResY: {playres_y}", "WrapStyle: 2", "", "[V4+ Styles]", "Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding", style, "", "[Events]", "Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text"]
                    duration = max(0.1, source_duration)
                    span = max(6.0, watermark_speed)
                    copies = max(1, int(duration / span) + 1)
                    ass_text_parts = []
                    for segment_text, segment_color in watermark_color_segments:
                        safe_segment = segment_text.replace("\\", "\\\\").replace("{", "｛").replace("}", "｝").replace("\n", " ").replace("\r", " ")
                        segment_rgb = segment_color[1:]
                        segment_bgr = segment_rgb[4:6] + segment_rgb[2:4] + segment_rgb[0:2]
                        ass_text_parts.append(f"{{\\c&H{segment_bgr}&}}{safe_segment}")
                    repeated = "".join(ass_text_parts) or safe_text
                    for cycle in range(copies):
                        start = cycle * span
                        end = min(duration, start + span)
                        if end <= start:
                            continue
                        start_stamp = f"{int(start//3600)}:{int(start%3600//60):02d}:{start%60:05.2f}"
                        end_stamp = f"{int(end//3600)}:{int(end%3600//60):02d}:{end%60:05.2f}"
                        if watermark_direction == "left":
                            x1, y1, x2, y2 = width * 1.4, height * watermark_y / 100, -width, height * watermark_y / 100
                        elif watermark_direction == "right":
                            x1, y1, x2, y2 = -width, height * watermark_y / 100, width * 1.4, height * watermark_y / 100
                        elif watermark_direction == "down":
                            x1, y1, x2, y2 = width * watermark_x / 100, -height, width * watermark_x / 100, height * 1.4
                        else:
                            x1, y1, x2, y2 = width * watermark_x / 100, height * 1.4, width * watermark_x / 100, -height
                        move = f"{{\\move({int(x1)},{int(y1)},{int(x2)},{int(y2)},0,{int((end-start)*1000)})}}"
                        ass_lines.append(f"Dialogue: 0,{start_stamp},{end_stamp},Watermark,,0,0,0,,{move}{repeated}")
                    watermark_ass.write_text("\n".join(ass_lines), encoding="utf-8-sig")
                if overlay_assets or blur_source_subtitles or watermark_enabled:
                    width, height = int(video_stream["width"]), int(video_stream["height"])
                    if blur_source_subtitles:
                        blur_width_px = max(2, min(width, int(width * blur_width_percent / 100) // 2 * 2))
                        blur_height_px = max(2, min(height, int(height * blur_height_percent / 100) // 2 * 2))
                        blur_x_px = max(0, min(width - blur_width_px, int(width * blur_x_percent / 100) // 2 * 2))
                        blur_y_px = max(0, min(height - blur_height_px, int(height * blur_y_percent / 100) // 2 * 2))
                        blur_target_radius = max(18, min(50, round(min(height, width) * 0.025)))
                        blur_min_dimension = min(blur_width_px, blur_height_px)
                        blur_luma_radius = max(0, min(blur_target_radius, blur_min_dimension // 2 - 1))
                        blur_chroma_radius = max(0, min(blur_target_radius, blur_min_dimension // 4 - 1))
                        blur_filter = (
                            f"boxblur=luma_radius={blur_luma_radius}:luma_power=2:"
                            f"chroma_radius={blur_chroma_radius}:chroma_power=2"
                        )
                        filter_parts.extend([
                            "[0:v]split=2[blurbase][blursource]",
                            f"[blursource]crop=w={blur_width_px}:h={blur_height_px}:x={blur_x_px}:y={blur_y_px},{blur_filter}[blurpatch]",
                            f"[blurbase][blurpatch]overlay=x={blur_x_px}:y={blur_y_px}[vbase0]",
                        ])
                    else:
                        filter_parts.append("[0:v]setpts=PTS-STARTPTS[vbase0]")
                    previous_video = "vbase0"
                    for overlay_index, overlay in enumerate(overlay_assets):
                        overlay_width = max(2, round(width * overlay["width"] / 100 / 2) * 2)
                        x_px = max(0, min(width - overlay_width, round(width * overlay["x"] / 100 / 2) * 2))
                        y_px = max(0, min(height - 2, round(height * overlay["y"] / 100 / 2) * 2))
                        start_time = overlay["start"]
                        end_time = overlay["end"]
                        input_index = overlay["input_index"]
                        overlay_label = f"overlay{overlay_index}"
                        output_label = f"vbase{overlay_index + 1}"
                        filter_parts.append(
                            f"[{input_index}:v]scale={overlay_width}:-2,format=rgba,setpts=PTS-STARTPTS+{start_time:.3f}/TB[{overlay_label}]"
                        )
                        filter_parts.append(
                            f"[{previous_video}][{overlay_label}]overlay=x={x_px}:y={y_px}:"
                            f"enable='between(t,{start_time:.3f},{end_time:.3f})':eof_action=pass:shortest=0[{output_label}]"
                        )
                        previous_video = output_label
                    if watermark_enabled:
                        filter_parts.append(f"[{previous_video}]ass=watermark.ass" + (",ass=captions.ass" if burn_subtitles else "") + ",scale=trunc(iw/2)*2:trunc(ih/2)*2[vout]")
                    elif burn_subtitles:
                        filter_parts.append(
                            f"[{previous_video}]ass=captions.ass,scale=trunc(iw/2)*2:trunc(ih/2)*2[vout]"
                        )
                    else:
                        filter_parts.append(
                            f"[{previous_video}]scale=trunc(iw/2)*2:trunc(ih/2)*2[vout]"
                        )
                    video_map = "[vout]"
                elif burn_subtitles:
                    video_filters = ["-vf", "ass=captions.ass,scale=trunc(iw/2)*2:trunc(ih/2)*2"]
                elif not copy_video:
                    video_filters = ["-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2"]

                ad_audio_overlays = [overlay for overlay in overlay_assets if overlay["kind"] == "video" and overlay["includeAudio"]]
                if use_background_audio or ad_audio_overlays:
                    if use_background_audio:
                        try:
                            khmer_gain = max(0.5, min(1.5, float(self.headers.get("X-Khmer-Volume", "100")) / 100))
                            story_gain = max(0.0, min(1.0, float(self.headers.get("X-Story-Volume", "18")) / 100))
                        except ValueError:
                            khmer_gain, story_gain = 1.0, 0.18
                        filter_parts.append(
                            f"[1:a]volume={khmer_gain:.2f},highpass=f=85,"
                            "equalizer=f=3000:t=q:w=1.0:g=1.5,"
                            "acompressor=threshold=0.10:ratio=2.5:attack=12:release=150:makeup=1.4,"
                            "alimiter=limit=0.97,apad[voice];"
                            f"[2:a]volume={story_gain:.2f},apad[story];"
                            "[voice][story]amix=inputs=2:duration=longest:dropout_transition=0:normalize=0,"
                            "loudnorm=I=-12:TP=-1.0:LRA=7,alimiter=limit=0.97[mainaudio]"
                        )
                    else:
                        # Keep the already mastered dub loud and consistent after AAC conversion.
                        filter_parts.append(
                            "[1:a]highpass=f=75,equalizer=f=3000:t=q:w=1.0:g=1.2,"
                            "loudnorm=I=-12:TP=-1.0:LRA=7,alimiter=limit=0.97,apad[mainaudio]"
                        )
                    audio_labels = ["[mainaudio]"]
                    for ad_index, overlay in enumerate(ad_audio_overlays):
                        delay_ms = round(overlay["start"] * 1000)
                        clip_duration = max(0.1, overlay["end"] - overlay["start"])
                        label = f"adaudio{ad_index}"
                        filter_parts.append(
                            f"[{overlay['input_index']}:a]atrim=duration={clip_duration:.3f},asetpts=PTS-STARTPTS,"
                            f"adelay={delay_ms}|{delay_ms}[{label}]"
                        )
                        audio_labels.append(f"[{label}]")
                    if ad_audio_overlays:
                        mix_inputs = "".join(audio_labels)
                        filter_parts.append(
                            f"{mix_inputs}amix=inputs={len(audio_labels)}:duration=longest:dropout_transition=0:normalize=0,"
                            "alimiter=limit=0.98,loudnorm=I=-13:TP=-1.0:LRA=7,alimiter=limit=0.98[aout]"
                        )
                        audio_map = "[aout]"
                    else:
                        # Keep the background mix's dynamics after its single loudness pass.
                        audio_map = "[mainaudio]"

                if filter_parts:
                    command.extend(["-filter_complex", ";".join(filter_parts)])
                command.extend(["-map", video_map, "-map", audio_map])
                if not copy_video:
                    # Keep source frame timestamps when filters force video encoding.
                    command.extend(["-fps_mode:v", "passthrough"])
                if subtitle_input_index is not None:
                    command.extend(["-map", f"{subtitle_input_index}:s:0", "-c:s", "mov_text",
                                    "-metadata:s:s:0", "language=khm", "-metadata:s:s:0", "title=Khmer"])
                # When no mix graph is needed, apply matching vocal clarity and loudness
                # in the audio filter so the AAC master remains audible after export.
                if audio_map == "1:a:0":
                    command.extend(["-af", "highpass=f=75,equalizer=f=3000:t=q:w=1.0:g=1.2,loudnorm=I=-12:TP=-1.0:LRA=7,alimiter=limit=0.97,apad"])
                # A soft subtitle track ends at its last cue, so -shortest would cut the video there.
                # Stop at the source video length instead in that case.
                end_args = ["-t", f"{source_duration:.3f}"] if subtitle_track else ["-shortest"]
                command.extend([*video_filters, *video_encode_args,
                                "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
                                "-metadata:s:a:0", "language=khm", "-metadata:s:a:0", "title=Khmer Voice",
                                "-disposition:a:0", "default", *end_args, "-movflags", "+faststart", str(output)])
                encoder_name = "GPU" if hardware_encode_args else ("Copy វីដេអូ (រហ័ស)" if copy_video else "CPU ល្បឿនលឿន")
                video_quality = "រក្សា H.264 High Profile និង Resolution ដើម" if not copy_video else "ចម្លង Frame និង Resolution ដើម ដោយមិន Encode វីដេអូឡើងវិញ"
                set_progress(phase="encoding", done=0, total=1,
                             message=f"កំពុង Export ({encoder_name}) • {video_quality} • រក្សា Frame Timestamp • Khmer Voice ជា Master Audio Track 48 kHz/192 kbps...")
                # Batch jobs may prepare more than one video at once. Run only
                # one FFmpeg mux/export process at a time to avoid exhausting
                # Windows commit memory on long videos.
                with FFMPEG_EXPORT_LOCK:
                    return_code, ffmpeg_error = run_ffmpeg_with_progress(
                        command, source_duration, temp, f"កំពុង Export ({encoder_name})",
                    )
                    if return_code != 0 and hardware_encode_args:
                        # Some PCs expose a GPU while its FFmpeg encoder cannot
                        # initialize. Retry once with the compatible CPU encoder.
                        set_progress(phase="export", done=0, total=1,
                                     message="កំពុងប្តូរទៅការបម្លែងដែលត្រូវនឹងកុំព្យូទ័រនេះ...")
                        video_encode_args = [
                            "-c:v", "libx264", "-preset", X264_PRESET, "-profile:v", "high", *bitrate_args, "-pix_fmt", "yuv420p",
                        ]
                        retry_command = command.copy()
                        video_start = retry_command.index("-c:v")
                        audio_codec_index = retry_command.index("-c:a", video_start)
                        retry_command[video_start:audio_codec_index] = video_encode_args
                        return_code, ffmpeg_error = run_ffmpeg_with_progress(
                            retry_command, source_duration, temp, "កំពុង Export (CPU)",
                        )
                if return_code != 0 or not output.is_file() or output.stat().st_size == 0:
                    error_lines = [line.strip() for line in (ffmpeg_error or "").splitlines() if line.strip()]
                    detail = "\n".join(error_lines[:6] + error_lines[-16:])[-1800:]
                    raise RuntimeError("FFmpeg មិនអាចបញ្ចូលសំឡេងទៅក្នុងវីដេអូបានទេ។ " + detail)
                try:
                    os.replace(output, generated_video_path)
                except OSError:
                    shutil.copyfile(output, generated_video_path)
                output_size = generated_video_path.stat().st_size
            self._send_json(200, {"ok": True, "size": output_size, "subtitleStyle": style_used,
                                  "overlaysApplied": len(overlay_assets), "blurApplied": blur_source_subtitles,
                                  "videoMode": "copy" if copy_video else "encode", "jobId": job_id})
            set_progress(phase="done", done=1, total=1, message="Export Video រួចរាល់។")
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            set_progress(phase="disconnected", error="ការតភ្ជាប់ត្រូវបានបិទកំឡុងពេល Export Video។")
        except Exception as exc:
            message = str(exc)
            set_progress(phase="error", error=message, message=message)
            try:
                self._send_json(400, {"error": message})
            except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                return

    def handle_export_captions(self) -> None:
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if size < 1 or size > 10_000_000:
                raise ValueError("Subtitle មានទំហំមិនត្រឹមត្រូវ។")
            payload = json.loads(self.rfile.read(size))
            segments = payload.get("segments", [])
            job_id = str(payload.get("jobId", "")).strip()
            subtitles_path = batch_job_file(job_id, "subtitles.srt") if job_id else GENERATED_SUBTITLES
            if not isinstance(segments, list) or not segments or len(segments) > 5000:
                raise ValueError("ត្រូវមាន Subtitle ពី 1 ដល់ 5000 ជួរ។")
            blocks = []
            for index, item in enumerate(segments, 1):
                text = str(item.get("text", "")).strip()
                if not text:
                    continue
                start_ms = int(item.get("startMs", 0))
                end_ms = int(item.get("endMs", 0))
                if start_ms < 0 or end_ms <= start_ms:
                    raise ValueError(f"ម៉ោង Subtitle ជួរទី {index} មិនត្រឹមត្រូវទេ។")
                blocks.append(f"{len(blocks) + 1}\n{srt_timestamp(start_ms)} --> {srt_timestamp(end_ms)}\n{text}")
            if not blocks:
                raise ValueError("មិនមានអត្ថបទ Subtitle សម្រាប់បញ្ចូលទេ។")
            subtitles_path.write_text("\n\n".join(blocks) + "\n", encoding="utf-8")
            self._send_json(200, {"ok": True, "count": len(blocks)})
        except Exception as exc:
            self._send_json(400, {"error": str(exc)})

    def handle_remove_vocals_check(self) -> None:
        """Check model/runtime readiness before the browser uploads a large video."""
        try:
            missing_audio_packages = [name for name in ("numpy", "torch", "demucs")
                                      if importlib.util.find_spec(name) is None]
            if missing_audio_packages:
                missing_names = ", ".join(missing_audio_packages)
                raise RuntimeError(
                    f"ខ្វះ package {missing_names} សម្រាប់ AI Remove Vocal។ "
                    "សូមដំណើរការ install-remove-vocals.bat ម្តងទៀត។"
                )
            import torch
            if not shutil.which("ffmpeg"):
                raise RuntimeError("ត្រូវការដំឡើង FFmpeg ដើម្បីដកសំឡេងចេញពីវីដេអូ។")
            self._send_json(200, {"ok": True, "device": "cuda" if torch.cuda.is_available() else "cpu"})
        except Exception as exc:
            message = str(exc)
            self.log_error("Remove Vocal preflight failed: %s", message)
            self._send_json(503, {"ok": False, "error": message})
    def handle_remove_vocals(self) -> None:
        try:
            job_id = self.headers.get("X-Batch-Job-Id", "").strip()
            if job_id:
                background_audio_path = batch_job_file(job_id, "background-no-vocals.mp3")
                background_hash_path = batch_job_file(job_id, "background-source.sha256")
            else:
                background_audio_path = BACKGROUND_AUDIO
                background_hash_path = BACKGROUND_SOURCE_HASH
            missing_audio_packages = [name for name in ("numpy", "torch", "demucs") if importlib.util.find_spec(name) is None]
            if missing_audio_packages:
                missing_names = ", ".join(missing_audio_packages)
                raise RuntimeError(f"ខ្វះ package {missing_names} សម្រាប់ AI Remove Vocal។ សូមដំណើរការ install-remove-vocals.bat ម្តងទៀត។")
            import torch
            demucs_device = "cuda" if torch.cuda.is_available() else "cpu"
            ffmpeg = shutil.which("ffmpeg")
            if not ffmpeg:
                raise RuntimeError("ត្រូវការដំឡើង FFmpeg ដើម្បីដកសំឡេងចេញពីវីដេអូ។")
            size = int(self.headers.get("Content-Length", "0"))
            if size < 1 or size > MAX_VIDEO_BYTES:
                raise ValueError("វីដេអូត្រូវមានទំហំចន្លោះ 1 byte ដល់ 2 GB។")
            raw_name = urllib.parse.unquote(self.headers.get("X-Filename", "video.mp4"))
            filename = Path(raw_name.replace("\\", "/")).name or "video.mp4"
            suffix = Path(filename).suffix.lower()
            if suffix not in VIDEO_EXTENSIONS:
                raise ValueError("ទម្រង់វីដេអូនេះមិនគាំទ្រទេ។")

            set_progress(phase="remove-vocals", done=0, total=size, message="កំពុងផ្ទុកវីដេអូសម្រាប់ AI Remove Vocal...")
            with tempfile.TemporaryDirectory(prefix="srt-remove-vocals-") as temp_name:
                temp = Path(temp_name)
                source = temp / ("source" + suffix)
                remaining = size
                digest = hashlib.sha256()
                with source.open("wb") as target:
                    while remaining:
                        block = self.rfile.read(min(1024 * 1024, remaining))
                        if not block:
                            raise ConnectionError("ការផ្ទុកវីដេអូត្រូវបានកាត់ផ្តាច់។")
                        target.write(block)
                        digest.update(block)
                        remaining -= len(block)
                        set_progress(done=size - remaining, total=size)
                # Keep the raw digest first in the sidecar because Export
                # compares it with the uploaded original.
                source_hash = digest.hexdigest()
                stored_background_metadata = (
                    background_hash_path.read_text(encoding="ascii").splitlines()
                    if background_hash_path.is_file() else []
                )
                if (background_audio_path.is_file() and len(stored_background_metadata) >= 2
                        and stored_background_metadata[0].strip() == source_hash
                        and stored_background_metadata[1].strip() == REMOVE_VOCAL_VERSION):
                    self._send_json(200, {"ok": True, "size": background_audio_path.stat().st_size, "cached": True})
                    set_progress(phase="done", done=1, total=1, message="បានប្រើសំឡេងផ្ទៃក្រោយដែលបំបែករួចហើយ។")
                    return

                # Demucs allocates an output tensor for its input track. Long
                # videos can exhaust RAM, so separate bounded chunks that
                # overlap by 3 seconds and crossfade their stems afterwards.
                chunks_dir = temp / "audio-chunks"
                chunks_dir.mkdir()
                source_duration = ffprobe_duration(source)
                chunk_seconds, crossfade_seconds = 90.0, 3.0
                stride_seconds = chunk_seconds - crossfade_seconds
                chunk_starts = [0.0]
                while chunk_starts[-1] + chunk_seconds < source_duration - 0.01:
                    chunk_starts.append(chunk_starts[-1] + stride_seconds)
                chunks = []
                for chunk_index, start_seconds in enumerate(chunk_starts):
                    chunk_duration = min(chunk_seconds, source_duration - start_seconds)
                    audio_chunk = chunks_dir / f"audio-{chunk_index:04d}.wav"
                    extracted = subprocess.run(
                        [ffmpeg, "-nostdin", "-y", "-hide_banner", "-loglevel", "error",
                         "-ss", f"{start_seconds:.3f}", "-i", str(source), "-t", f"{chunk_duration:.3f}",
                         "-map", "0:a:0", "-vn", "-ac", "2", "-ar", "44100", "-c:a", "pcm_s16le",
                         str(audio_chunk)],
                        capture_output=True, text=True, timeout=1800,
                    )
                    if extracted.returncode != 0 or not audio_chunk.is_file() or audio_chunk.stat().st_size < 44:
                        detail = (extracted.stderr or "").strip()[-500:]
                        raise RuntimeError(f"មិនអាចបង្កើតសំឡេងផ្នែក {chunk_index + 1} បានទេ។ {detail}")
                    chunks.append(audio_chunk)

                separated_dir = temp / "separated"
                set_progress(
                    phase="remove-vocals", done=0, total=len(chunks),
                    message=(f"AI កំពុង Remove Vocal {len(chunks)} ផ្នែក "
                             f"({'GPU' if demucs_device == 'cuda' else 'CPU'}) • កំពុងបើក model ម្តង..."),
                )
                # Keep one Demucs process for every bounded chunk. Its CLI
                # loads the model once, then processes each track in sequence;
                # starting it per chunk repeatedly reloads a large model and
                # adds substantial latency on both CPU and GPU.
                separated = subprocess.run(
                    [sys.executable, "-m", "demucs", "--two-stems=vocals", "--other-method", "minus", "-n", "htdemucs",
                     "--shifts", "2", "--overlap", "0.25", "--device", demucs_device,
                     "--out", str(separated_dir), *[str(audio_chunk) for audio_chunk in chunks]],
                    capture_output=True, text=True, timeout=7200,
                )
                separated_parts = [
                    separated_dir / "htdemucs" / audio_chunk.stem / "minus_vocals.wav"
                    for audio_chunk in chunks
                ]
                missing_part = next((index for index, part in enumerate(separated_parts, 1)
                                     if not part.is_file() or part.stat().st_size == 0), None)
                if separated.returncode != 0 or missing_part is not None:
                    detail = (separated.stderr or separated.stdout or "").strip()[-900:]
                    failed_chunk = missing_part or len(chunks)
                    raise RuntimeError(
                        f"AI មិនអាចបំបែកសំឡេងតួអង្គនៅផ្នែក {failed_chunk}/{len(chunks)} បានទេ។ {detail}"
                    )
                set_progress(
                    phase="remove-vocals", done=len(chunks), total=len(chunks),
                    message=f"បាន Remove Vocal {len(chunks)}/{len(chunks)} ផ្នែក។ កំពុងភ្ជាប់សំឡេង...",
                )

                background_audio_path.parent.mkdir(parents=True, exist_ok=True)
                join_command = [ffmpeg, "-nostdin", "-y", "-hide_banner", "-loglevel", "error"]
                for part in separated_parts:
                    join_command.extend(["-i", str(part)])
                if len(separated_parts) > 1:
                    fade_filters = []
                    previous_label = "0:a:0"
                    for part_index in range(1, len(separated_parts)):
                        next_label = f"xfade{part_index}"
                        fade_filters.append(
                            f"[{previous_label}][{part_index}:a:0]acrossfade=d={crossfade_seconds:.3f}:c1=tri:c2=tri[{next_label}]"
                        )
                        previous_label = next_label
                    join_command.extend(["-filter_complex", ";".join(fade_filters), "-map", f"[{previous_label}]"])
                else:
                    join_command.extend(["-map", "0:a:0"])
                join_command.extend(["-ar", "44100", "-ac", "2", "-c:a", "libmp3lame", "-b:a", "320k",
                                     str(background_audio_path)])
                joined = subprocess.run(join_command, capture_output=True, text=True, timeout=7200)
                if joined.returncode != 0 or not background_audio_path.is_file():
                    detail = (joined.stderr or "").strip()[-700:]
                    raise RuntimeError("មិនអាចភ្ជាប់សំឡេងផ្ទៃក្រោយបានទេ។ " + detail)
                if not background_audio_path.is_file() or background_audio_path.stat().st_size == 0:
                    raise RuntimeError("មិនអាចរក្សាទុកសំឡេងផ្ទៃក្រោយជា MP3 បានទេ។")
                background_hash_path.write_text(f"{source_hash}\n{REMOVE_VOCAL_VERSION}\n", encoding="ascii")
            self._send_json(200, {"ok": True, "size": background_audio_path.stat().st_size, "cached": False})
            set_progress(phase="done", done=1, total=1, message="បានដកសំឡេងតួអង្គរួច។ សំឡេងផ្ទៃក្រោយនឹងចូល Export Video។")
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            set_progress(phase="disconnected", error="ការតភ្ជាប់ត្រូវបានបិទកំឡុងពេល AI Remove Vocal។")
        except Exception as exc:
            message = str(exc)
            self.log_error("Remove Vocal failed: %s", message)
            set_progress(phase="error", error=message, message=message)
            try:
                self._send_json(500, {"error": message})
            except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                return


def format_duration_km(seconds: float) -> str:
    seconds = max(0, int(seconds))
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours} ម៉ោង {minutes} នាទី"
    if minutes:
        return f"{minutes} នាទី {secs} វិនាទី"
    return f"{secs} វិនាទី"


def run_ffmpeg_with_progress(command: list[str], duration: float, cwd: Path, label: str,
                             timeout: int = 14400) -> tuple[int, str]:
    """Run FFmpeg and publish real percentage, speed and ETA through PROGRESS."""
    cmd = [command[0], "-progress", "pipe:1", "-nostats", *command[1:]]
    started = time.monotonic()
    stderr_path = Path(cwd) / "ffmpeg-stderr.log"
    with stderr_path.open("w+", encoding="utf-8", errors="replace") as stderr_file:
        process = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=stderr_file, text=True,
            encoding="utf-8", errors="replace", cwd=cwd,
        )
        watchdog = threading.Timer(timeout, process.kill)
        watchdog.start()
        speed = ""
        try:
            for line in process.stdout:
                key, _, value = line.strip().partition("=")
                if key == "speed":
                    speed = value.strip()
                elif key == "out_time_us" and value.isdigit() and duration > 0:
                    percent = max(0.0, min(99.0, int(value) / 1_000_000 / duration * 100))
                    elapsed = time.monotonic() - started
                    eta = ""
                    if percent >= 2:
                        eta = f" • នៅសល់ប្រហែល {format_duration_km(elapsed * (100 - percent) / percent)}"
                    speed_text = f" • ល្បឿន {speed}" if speed and speed != "N/A" else ""
                    set_progress(phase="encoding", done=int(percent * 10), total=1000,
                                 message=f"{label} {percent:.0f}%{speed_text}{eta}")
            process.wait()
        finally:
            watchdog.cancel()
            if process.poll() is None:
                process.kill()
                process.wait()
        stderr_file.flush()
        stderr_file.seek(0)
        error_text = stderr_file.read()
    return process.returncode, error_text


def timestamp_ms(value: object) -> int:
    text = str(value or "")
    match = __import__("re").fullmatch(r"\s*(\d{2}):(\d{2}):(\d{2})[,.](\d{3})\s*", text)
    if not match:
        raise ValueError("ពេលវេលា SRT មិនត្រឹមត្រូវទេ។")
    hours, minutes, seconds, millis = map(int, match.groups())
    return ((hours * 60 + minutes) * 60 + seconds) * 1000 + millis


def srt_timestamp(milliseconds: int) -> str:
    milliseconds = max(0, int(milliseconds))
    hours, remainder = divmod(milliseconds, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    seconds, millis = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def write_styled_ass(srt_text: str, target: Path, font_name: str, font_size: int, text_color: str,
                     width: int, height: int, position_x: float = 50, position_y: float = 82) -> None:
    red, green, blue = text_color[1:3], text_color[3:5], text_color[5:7]
    ass_color = f"&H00{blue}{green}{red}".upper()
    safe_margin = max(24, round(width * 0.06))
    safe_bottom = max(36, round(height * 0.06), round(font_size * 1.5))
    position_x_px = round(width * max(5.0, min(95.0, position_x)) / 100)
    position_y_px = round(height * max(5.0, min(95.0, position_y)) / 100)
    max_line_units = max(1.0, (width - 2 * safe_margin) / max(1, font_size * 0.92))

    def wrap_caption(value: str) -> str:
        """Wrap long subtitle lines to the safe width, keeping Khmer marks attached."""
        wrapped: list[str] = []
        for source_line in value.splitlines() or [value]:
            clusters: list[str] = []
            for char in source_line:
                if clusters and (unicodedata.category(char) in {"Mn", "Mc", "Me"} or char == "\u200d"):
                    clusters[-1] += char
                else:
                    clusters.append(char)

            current: list[str] = []
            current_units = 0.0
            for cluster in clusters:
                if cluster.isspace():
                    if current and current_units < max_line_units:
                        current.append(cluster)
                        current_units += 0.35
                    continue
                codepoint = ord(cluster[0])
                units = 1.0 if 0x1780 <= codepoint <= 0x17FF else 0.58
                if current and current_units + units > max_line_units:
                    wrapped.append("".join(current).rstrip())
                    current = []
                    current_units = 0.0
                current.append(cluster)
                current_units += units
            if current:
                wrapped.append("".join(current).rstrip())
        return r"\N".join(wrapped)

    def ass_time(value: str) -> str:
        match = re.fullmatch(r"\s*(\d{2}):(\d{2}):(\d{2})[,.](\d{3})\s*", value)
        if not match:
            raise ValueError("ពេលវេលា Subtitle សម្រាប់ Export មិនត្រឹមត្រូវទេ។")
        hours, minutes, seconds, milliseconds = map(int, match.groups())
        return f"{hours}:{minutes:02d}:{seconds:02d}.{milliseconds // 10:02d}"

    dialogues = []
    for block in re.split(r"\r?\n\s*\r?\n", srt_text.strip()):
        lines = block.splitlines()
        time_index = next((index for index, line in enumerate(lines) if "-->" in line), None)
        if time_index is None or time_index + 1 >= len(lines):
            continue
        match = re.fullmatch(r"\s*(\d{2}:\d{2}:\d{2}[,.]\d{3})\s*-->\s*(\d{2}:\d{2}:\d{2}[,.]\d{3})\s*", lines[time_index])
        if not match:
            continue
        text = r"\N".join(
            part.replace("\\", r"\\").replace("{", r"\{").replace("}", r"\}")
            for part in wrap_caption("\n".join(lines[time_index + 1:])).split(r"\N")
        )
        if text.strip():
            dialogues.append(
                f"Dialogue: 0,{ass_time(match.group(1))},{ass_time(match.group(2))},Default,,0,0,0,,"
                f"{{\\an5\\pos({position_x_px},{position_y_px})}}{text}"
            )
    if not dialogues:
        raise ValueError("មិនមាន Subtitle ត្រឹមត្រូវសម្រាប់បញ្ចូលក្នុងវីដេអូទេ។")

    ass = (
        "[Script Info]\nScriptType: v4.00+\nWrapStyle: 0\nScaledBorderAndShadow: yes\n"
        f"PlayResX: {max(1, width)}\nPlayResY: {max(1, height)}\n\n"
        "[V4+ Styles]\n"
        "Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding\n"
         f"Style: Default,{font_name},{font_size},{ass_color},&H000000FF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,{max(2, round(font_size * 0.06))},{max(1, round(font_size * 0.025))},5,{safe_margin},{safe_margin},{safe_bottom},1\n\n"
        "[Events]\nFormat: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text\n"
        + "\n".join(dialogues) + "\n"
    )
    target.write_text(ass, encoding="utf-8-sig")


def ffprobe_duration(path: Path) -> float:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise RuntimeError("ត្រូវដំឡើង FFmpeg និង ffprobe ដើម្បីដកសំឡេងពីវីដេអូ។")
    result = subprocess.run(
        [ffprobe, "-v", "error", "-show_entries", "format=duration:stream=codec_type,duration,duration_ts,time_base", "-of", "json", str(path)],
        capture_output=True, text=True, timeout=60,
    )
    if result.returncode != 0:
        detail = (result.stderr or "").strip()[-300:]
        raise RuntimeError("មិនអាចអានរយៈពេលផ្នែកសំឡេងបានទេ។ " + detail)

    try:
        metadata = json.loads(result.stdout)
    except json.JSONDecodeError:
        metadata = {}

    candidates = []
    format_duration = metadata.get("format", {}).get("duration")
    if format_duration not in (None, "N/A", ""):
        candidates.append(format_duration)
    for stream in metadata.get("streams", []):
        if stream.get("codec_type") != "audio":
            continue
        duration = stream.get("duration")
        if duration not in (None, "N/A", ""):
            candidates.append(duration)
        ticks, time_base = stream.get("duration_ts"), stream.get("time_base")
        if ticks not in (None, "N/A", "") and time_base:
            try:
                numerator, denominator = map(int, time_base.split("/", 1))
                if denominator:
                    candidates.append(int(ticks) * numerator / denominator)
            except (TypeError, ValueError):
                pass
    for candidate in candidates:
        try:
            duration = float(candidate)
            if math.isfinite(duration) and duration > 0:
                return duration
        except (TypeError, ValueError):
            continue

    # Some segmented/variable-bitrate MP3 files report N/A for both format
    # and stream duration. Decode the short audio chunk and read FFmpeg's final
    # progress timestamp instead of trying float("N/A").
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        decoded = subprocess.run(
            [ffmpeg, "-hide_banner", "-nostats", "-v", "error", "-progress", "pipe:1", "-i", str(path),
             "-map", "0:a:0", "-f", "null", "-"],
            capture_output=True, text=True, timeout=600,
        )
        for line in reversed(decoded.stdout.splitlines()):
            if line.startswith("out_time="):
                stamp = line.partition("=")[2]
                try:
                    hours, minutes, seconds = stamp.split(":")
                    duration = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
                    if math.isfinite(duration) and duration > 0:
                        return duration
                except (TypeError, ValueError):
                    continue
    # Metadata and progress output can both omit the duration for MP3 segment
    # files. Decode to raw PCM as a last resort; the decoded sample count gives
    # an exact duration and also detects empty/truncated segments.
    if ffmpeg:
        decoded_pcm = subprocess.run(
            [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-i", str(path),
             "-map", "0:a:0", "-vn", "-ac", "1", "-ar", "16000", "-f", "s16le", "pipe:1"],
            capture_output=True, timeout=600,
        )
        if decoded_pcm.returncode == 0 and decoded_pcm.stdout:
            duration = len(decoded_pcm.stdout) / (16000 * 2)
            if math.isfinite(duration) and duration > 0:
                return duration
        detail = (decoded_pcm.stderr or b"").decode("utf-8", "replace").strip()[-240:]
        if not decoded_pcm.stdout and detail:
            raise RuntimeError(f"ផ្នែកសំឡេង {path.name} ទទេ ឬខូច មិនអាច Decode បានទេ។ {detail}")
    raise RuntimeError(f"FFprobe មិនអាចរករយៈពេលសំឡេងរបស់ផ្នែក {path.name} បានទេ (បានរាយការណ៍ N/A)។ សូមពិនិត្យឯកសារវីដេអូ ឬបម្លែងទៅជា MP4 ហើយសាកម្តងទៀត។")


def cache_key(prefix: str, value: bytes) -> Path:
    digest = hashlib.sha256(prefix.encode("utf-8") + b"\0" + value).hexdigest()
    return VIDEO_CACHE / (digest + ".json")


def save_json_cache(path: Path, value: dict) -> None:
    VIDEO_CACHE.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.stem + f"-{threading.get_ident()}.tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    os.replace(temporary, path)


def gemini_request(url: str, api_key: str, body: bytes | None = None, method: str = "POST", headers: dict | None = None, timeout: int = 900) -> tuple[bytes, object]:
    request_headers = {"x-goog-api-key": api_key, "Accept": "application/json"}
    request_headers.update(headers or {})
    request = urllib.request.Request(url, data=body, headers=request_headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read(), response.headers
    except urllib.error.HTTPError as exc:
        detail = exc.read(1600).decode("utf-8", errors="replace")
        try:
            detail = json.loads(detail).get("error", {}).get("message", detail)
        except (json.JSONDecodeError, AttributeError):
            pass
        if exc.code == 400 or exc.code == 401 or exc.code == 403:
            raise RuntimeError(f"Gemini API key ឬសំណើមិនត្រឹមត្រូវ (HTTP {exc.code})៖ {detail}") from exc
        if exc.code == 429:
            raise RuntimeError(f"Gemini Free លើសកម្រិតប្រើប្រាស់បណ្ដោះអាសន្ន (HTTP 429)៖ {detail}") from exc
        if exc.code == 402:
            raise RuntimeError(f"Gemini project អស់ prepayment credits (HTTP 402)។ សម្រាប់សាកល្បង free សូមប្រើ API key ពី project ដែលមិនបានភ្ជាប់ billing; keys ច្រើនពី project ដូចគ្នាចែករំលែក credits ដូចគ្នា។ {detail}") from exc
        raise RuntimeError(f"Gemini បរាជ័យ (HTTP {exc.code})៖ {detail}") from exc
    except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
        raise RuntimeError(f"មិនអាចភ្ជាប់ទៅ Gemini API បាន៖ {exc}") from exc


def upload_gemini_file(path: Path, api_key: str, display_name: str) -> dict:
    size = path.stat().st_size
    mime_type = "audio/wav" if path.suffix.lower() == ".wav" else "audio/mpeg"
    start_body = json.dumps({"file": {"display_name": display_name}}).encode("utf-8")
    start_url = "https://generativelanguage.googleapis.com/upload/v1beta/files"
    _, headers = gemini_request(start_url, api_key, start_body, headers={
        "Content-Type": "application/json",
        "X-Goog-Upload-Protocol": "resumable",
        "X-Goog-Upload-Command": "start",
        "X-Goog-Upload-Header-Content-Length": str(size),
        "X-Goog-Upload-Header-Content-Type": mime_type,
    }, timeout=60)
    upload_url = headers.get("x-goog-upload-url")
    if not upload_url:
        raise RuntimeError("Gemini មិនបានផ្ញើ URL សម្រាប់ផ្ទុកសំឡេងទេ។")
    upload_headers = {
        "Content-Length": str(size),
        "X-Goog-Upload-Offset": "0",
        "X-Goog-Upload-Command": "upload, finalize",
        "Content-Type": mime_type,
    }
    with path.open("rb") as audio_file:
        request = urllib.request.Request(upload_url, data=audio_file.read(), headers=upload_headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=900) as response:
                result = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read(1200).decode("utf-8", errors="replace")
            raise RuntimeError(f"Gemini មិនអាចផ្ទុកសំឡេងបាន (HTTP {exc.code})៖ {detail}") from exc
    file_info = result.get("file", result) if isinstance(result, dict) else None
    if not isinstance(file_info, dict) or not file_info.get("uri") or not file_info.get("name"):
        raise RuntimeError("Gemini ផ្ញើព័ត៌មានឯកសារមិនត្រឹមត្រូវមកវិញ។")
    return file_info


def contains_non_khmer_letters(text: str) -> bool:
    return any(character.isalpha() and not ("\u1780" <= character <= "\u17ff") for character in text)


def parse_gemini_json(response_text: str) -> dict:
    """Parse model JSON defensively; Gemini occasionally emits raw newlines in string values."""
    cleaned = response_text.strip().lstrip("\ufeff")
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.IGNORECASE).strip()
    try:
        value = json.loads(cleaned)
    except json.JSONDecodeError:
        # strict=False accepts literal control characters inside quoted text,
        # which the model sometimes returns despite responseMimeType JSON.
        value = json.loads(cleaned, strict=False)
    if not isinstance(value, dict):
        raise RuntimeError("Gemini បានផ្ញើ JSON ដែលមិនមែនជាវត្ថុទិន្នន័យត្រឹមត្រូវ។")
    return value


def repair_khmer_translations(result: dict, api_key: str, model: str) -> dict:
    segments = result.get("segments", [])
    repairs = []
    for index, segment in enumerate(segments):
        if not isinstance(segment, dict):
            continue
        translation = str(segment.get("khmer_text", "")).strip()
        if not translation or contains_non_khmer_letters(translation):
            repairs.append({
                "index": index,
                "original_text": str(segment.get("original_text", "")).strip(),
                "current_translation": translation,
            })
    if not repairs:
        return result

    set_progress(message=f"កំពុងសម្អាតជួរដែលលាយភាសា {len(repairs)} ជួរ ឱ្យនៅជាខ្មែរប៉ុណ្ណោះ...")
    payload = {
        "contents": [{"role": "user", "parts": [{"text": (
            "Rewrite each current_translation as a complete, natural, concise spoken Khmer translation of original_text. "
            "Return Khmer script only in every khmer_text value. Never copy, quote, or leave any original-language words, "
            "Latin words, Chinese/Japanese/Korean characters, or other non-Khmer letters. Transliterate names into Khmer. "
            "Preserve all essential meaning, but choose short everyday Khmer equivalents and avoid explanatory wording, "
            "filler, repeated ideas, or extra politeness absent from the source. Keep each line close to the spoken duration. "
            "Do not omit facts. If the source is truly unintelligible, write [ស្តាប់មិនច្បាស់]. "
            "Return only JSON matching the schema; preserve every supplied index exactly.\n" +
            json.dumps(repairs, ensure_ascii=False)
        )}]}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "responseJsonSchema": {
                "type": "object",
                "properties": {"translations": {"type": "array", "items": {"type": "object", "properties": {
                    "index": {"type": "integer"}, "khmer_text": {"type": "string"},
                }, "required": ["index", "khmer_text"]}}},
                "required": ["translations"],
            },
            "maxOutputTokens": 4096,
        },
    }
    body, _ = gemini_request(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        api_key, json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"}, timeout=90,
    )
    response = json.loads(body.decode("utf-8"))
    candidates = response.get("candidates", [])
    response_text = "".join(
        part.get("text", "") for part in candidates[0].get("content", {}).get("parts", []) if isinstance(part, dict)
    ) if candidates else ""
    repaired = parse_gemini_json(response_text)
    translations = repaired.get("translations", [])
    by_index = {
        int(row["index"]): str(row.get("khmer_text", "")).strip()
        for row in translations if isinstance(row, dict) and "index" in row
    }
    for item in repairs:
        translation = by_index.get(item["index"], "")
        if not translation or contains_non_khmer_letters(translation):
            raise RuntimeError(f"Gemini នៅតែមិនអាចបង្កើតភាសាខ្មែរសុទ្ធបាននៅជួរទី {item['index'] + 1}។ សូមពិនិត្យវា ឬសាក Gemini model ផ្សេង។")
        segments[item["index"]]["khmer_text"] = translation
    return result


def subtitle_letter_count(text: str) -> int:
    """Count visible letters/numbers, ignoring Khmer vowel marks and punctuation."""
    return sum(
        1 for character in text
        if unicodedata.category(character)[0] in {"L", "N"}
    )


def split_long_subtitle_segments(result: dict, api_key: str, model: str, duration: float) -> dict:
    segments = result.get("segments", [])
    long_rows = [
        {"index": index, "start_seconds": float(row.get("start_seconds", 0)),
         "end_seconds": float(row.get("end_seconds", 0)),
         "original_text": str(row.get("original_text", "")).strip(),
         "khmer_text": str(row.get("khmer_text", "")).strip(),
         "speaker_gender": str(row.get("speaker_gender", "unknown")),
         "emotion": str(row.get("emotion", "neutral"))}
        for index, row in enumerate(segments)
        if isinstance(row, dict) and (
            subtitle_letter_count(str(row.get("khmer_text", ""))) > 44
            or subtitle_letter_count(str(row.get("original_text", ""))) > 36
        )
    ]
    if not long_rows:
        return result

    set_progress(message=f"កំពុងបំបែក Subtitle វែង {len(long_rows)} ជួរ ឱ្យត្រូវនឹងឃ្លាដើម...")
    payload = {
        "contents": [{"role": "user", "parts": [{"text": (
            "Re-segment only the supplied subtitle rows into shorter, accurately aligned cues. "
            "For each source_index, preserve every spoken word and the complete meaning; never summarize, omit, or combine it with another source_index. "
            "Split at natural pauses or clause boundaries so each cue is one short spoken phrase. "
            "Keep original_text and khmer_text paired phrase-for-phrase in the same row. "
            "Aim for no more than 28 visible letters in original_text and 36 visible Khmer letters in khmer_text per cue. "
            "Use sequential start/end times inside that source row's original time window; keep all cues in spoken order and avoid overlaps. "
            "Keep speaker_gender and emotion unchanged. Return only JSON with a segments array; include source_index in every row.\n" +
            json.dumps(long_rows, ensure_ascii=False)
        )}]}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "responseJsonSchema": {
                "type": "object",
                "properties": {"segments": {"type": "array", "items": {"type": "object", "properties": {
                    "source_index": {"type": "integer"},
                    "start_seconds": {"type": "number"}, "end_seconds": {"type": "number"},
                    "original_text": {"type": "string"}, "khmer_text": {"type": "string"},
                    "speaker_gender": {"type": "string", "enum": ["male", "female", "unknown"]},
                    "emotion": {"type": "string", "enum": ["neutral", "happy", "sad", "angry", "afraid", "soothing", "excited", "serious", "crying", "shouting", "laughing"]},
                }, "required": ["source_index", "start_seconds", "end_seconds", "original_text", "khmer_text", "speaker_gender", "emotion"]}}},
                "required": ["segments"],
            },
            "maxOutputTokens": 8192,
        },
    }
    body, _ = gemini_request(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        api_key, json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"}, timeout=90,
    )
    response = json.loads(body.decode("utf-8"))
    candidates = response.get("candidates", [])
    response_text = "".join(
        part.get("text", "") for part in candidates[0].get("content", {}).get("parts", []) if isinstance(part, dict)
    ) if candidates else ""
    repaired = parse_gemini_json(response_text)
    split_rows = repaired.get("segments")
    if not isinstance(split_rows, list) or not split_rows:
        raise RuntimeError("Gemini មិនបានបំបែក Subtitle វែងឱ្យត្រូវជួរទេ។")

    parent_by_index = {row["index"]: row for row in long_rows}
    grouped: dict[int, list[dict]] = {index: [] for index in parent_by_index}
    for row in split_rows:
        if not isinstance(row, dict):
            raise RuntimeError("Gemini បានផ្ញើជួរ Subtitle បំបែកមិនត្រឹមត្រូវ។")
        try:
            source_index = int(row["source_index"])
            start = float(row["start_seconds"])
            end = float(row["end_seconds"])
        except (KeyError, TypeError, ValueError) as exc:
            raise RuntimeError("Gemini បានផ្ញើពេលវេលា Subtitle បំបែកមិនត្រឹមត្រូវ។") from exc
        parent = parent_by_index.get(source_index)
        original_text = " ".join(str(row.get("original_text", "")).split())
        khmer_text = " ".join(str(row.get("khmer_text", "")).split())
        if parent is None or not original_text or not khmer_text or end <= start:
            raise RuntimeError("Gemini បានផ្ញើ Subtitle បំបែកដែលបាត់អត្ថបទ ឬពេលវេលា។")
        if start < parent["start_seconds"] - 0.05 or end > parent["end_seconds"] + 0.05 or end > duration + 0.05:
            raise RuntimeError("Gemini បានកំណត់ពេល Subtitle បំបែកចេញពីជួរដើម។")
        if subtitle_letter_count(original_text) > 36 or subtitle_letter_count(khmer_text) > 44:
            raise RuntimeError("Gemini នៅតែបង្កើត Subtitle វែងពេកក្រោយបំបែក។")
        grouped[source_index].append({
            "start_seconds": max(0.0, start), "end_seconds": min(duration, end),
            "original_text": original_text, "khmer_text": khmer_text,
            "speaker_gender": row.get("speaker_gender", parent["speaker_gender"]),
            "emotion": row.get("emotion", parent.get("emotion", "neutral")),
        })

    output = []
    for index, row in enumerate(segments):
        if index not in grouped:
            output.append(row)
            continue
        pieces = grouped[index]
        if not pieces:
            raise RuntimeError("Gemini រំលង Subtitle មួយពេលកំពុងបំបែកឃ្លាវែង។")
        pieces.sort(key=lambda item: item["start_seconds"])
        if any(current["start_seconds"] < previous["end_seconds"] - 0.05
               for previous, current in zip(pieces, pieces[1:])):
            raise RuntimeError("ពេលវេលា Subtitle បំបែកត្រួតគ្នា។")
        output.extend(pieces)
    result["segments"] = output
    return result


def wait_gemini_file_active(file_info: dict, api_key: str) -> None:
    deadline = time.monotonic() + 240
    while time.monotonic() < deadline:
        body, _ = gemini_request(
            "https://generativelanguage.googleapis.com/v1beta/" + urllib.parse.quote(str(file_info["name"]), safe="/"),
            api_key, method="GET", timeout=60,
        )
        response = json.loads(body.decode("utf-8"))
        current = response.get("file", response) if isinstance(response, dict) else {}
        state = current.get("state")
        if state == "ACTIVE":
            file_info.update(current)
            return
        if state == "FAILED":
            raise RuntimeError("Gemini មិនអាចដំណើរការឯកសារសំឡេងនេះបានទេ។")
        time.sleep(3)
    raise RuntimeError("Gemini ចំណាយពេលយូរពេកក្នុងការរៀបចំឯកសារសំឡេង។")


def _gemini_transcribe_chunk_with_key(path: Path, api_key: str, index: int, total: int, duration: float, model: str) -> dict:
    digest = hashlib.sha256(path.read_bytes()).digest()
    cached = cache_key(f"gemini-transcript-km-v10-dialogue-turn-completeness-wav:{model}", digest)
    try:
        result = json.loads(cached.read_text(encoding="utf-8"))
        if isinstance(result.get("segments"), list) and result["segments"]:
            set_progress(message=f"ប្រើ Gemini transcript ដែលបានរក្សាទុក {index + 1}/{total} ផ្នែក...")
            return result
    except (OSError, json.JSONDecodeError, AttributeError):
        pass

    # Inline audio avoids a separate upload and ACTIVE polling round trip for
    # the small chunks produced by this app. Keep Files API for large inputs.
    file_info = None
    audio_mime = "audio/wav" if path.suffix.lower() == ".wav" else "audio/mpeg"
    if path.stat().st_size <= 10 * 1024 * 1024:
        audio_part = {"inline_data": {"mime_type": audio_mime, "data": base64.b64encode(path.read_bytes()).decode("ascii")}}
    else:
        set_progress(message=f"កំពុងបញ្ចូលសំឡេងទៅ Gemini {index + 1}/{total} ផ្នែក...")
        file_info = upload_gemini_file(path, api_key, f"srt-voice-audio-{index + 1}")
        try:
            wait_gemini_file_active(file_info, api_key)
        except Exception:
            try:
                gemini_request(
                    "https://generativelanguage.googleapis.com/v1beta/" + urllib.parse.quote(str(file_info["name"]), safe="/"),
                    api_key, method="DELETE", timeout=30,
                )
            except Exception:
                pass
            raise
        audio_part = {"file_data": {"mime_type": audio_mime, "file_uri": file_info["uri"]}}
    try:
        prompt = (
            "Carefully listen to the ENTIRE audio from beginning to end. Produce a verbatim transcript, not a summary. "
            "Include every audible spoken word in the original language and original writing system, in the order spoken. "
            "Treat this as a dialogue transcript: make a separate row for each speaker's turn and short utterance, and never combine different characters' lines into one row. "
            "Do not skip short replies, interjections, repeated words, quiet speech, or speech that overlaps another speaker. "
            "If a word is difficult to hear, make your best transcription instead of omitting it; mark only truly unintelligible speech as [unintelligible]. "
            "Then translate every transcript segment into concise, natural spoken Khmer without dropping, combining, or summarizing spoken content. "
            "Keep the translation close to the original phrase's speaking time: choose short everyday Khmer equivalents, "
            "avoid explanations, filler, repeated ideas, and extra politeness not present in the source. Do not add meaning. "
            "The khmer_text field must contain Khmer only: never copy or include the original-language words, Chinese/Japanese/Korean characters, "
            "Latin words, or any other non-Khmer letters. Transliterate character and place names into Khmer script. "
            "Align subtitle rows to short spoken phrases and natural pauses, not to processing-chunk boundaries. "
            "Keep a strict one-to-one pairing: each original_text phrase and its Khmer translation must be in the same row; do not merge adjacent replies, clauses, or different characters' turns. "
            "Never leave original_text empty when the audio contains speech, and never put Khmer translation in original_text. "
            "If a phrase is long, split both original_text and khmer_text into matching consecutive rows with accurate sub-times inside the spoken phrase. "
            "Keep each Khmer cue concise: aim for at most 36 visible Khmer letters per row (ignore combining vowel marks when estimating); avoid long multi-clause sentences. "
            "Preserve speaker changes and omit only music and non-speech sound effects. "
            "Before responding, review the audio again from start to end and check for any skipped line between consecutive turns, especially very short answers and the first/last words. Every audible line must have both an original-language transcript and a matching Khmer translation. "
            "Do not invent dialogue. Return ONLY JSON matching the required schema. "
            "Timestamps are seconds relative to the beginning of this audio file; estimate start/end accurately and keep segments in spoken order. "
            "For each segment include original text, Khmer translation, speaker gender ('male', 'female', or 'unknown'), "
            "and the dominant emotion clearly heard in the ORIGINAL voice: neutral, happy, sad, angry, afraid, soothing, excited, serious, crying, shouting, or laughing. "
            "Judge emotion from vocal tone, not words alone. Also detect audible crying/sobbing, shouting/screaming, and laughter; label them crying, shouting, or laughing. "
            "For clear nonverbal vocal reactions, include a short natural Khmer vocal cue (e.g. ហាៗ for laughter, អូ៎! for a cry) so the Khmer dub does not omit the reaction. "
            "Use neutral when delivery is truly plain or the emotion is unclear. "
            f"The audio duration is approximately {duration:.3f} seconds. Keep each segment inside this duration."
        )
        payload = {
            "contents": [{"role": "user", "parts": [
                {"text": prompt},
                audio_part,
            ]}],
            "generationConfig": {
                "responseMimeType": "application/json",
                "responseJsonSchema": {
                    "type": "object",
                    "properties": {
                        "segments": {"type": "array", "items": {"type": "object", "properties": {
                            "start_seconds": {"type": "number"},
                            "end_seconds": {"type": "number"},
                            "original_text": {"type": "string"},
                            "khmer_text": {"type": "string"},
                            "speaker_gender": {"type": "string", "enum": ["male", "female", "unknown"]},
                            "emotion": {"type": "string", "enum": ["neutral", "happy", "sad", "angry", "afraid", "soothing", "excited", "serious", "crying", "shouting", "laughing"]},
                        }, "required": ["start_seconds", "end_seconds", "original_text", "khmer_text", "speaker_gender", "emotion"]}},
                    },
                    "required": ["segments"],
                },
                "maxOutputTokens": 8192,
            },
        }
        set_progress(message=f"Gemini កំពុងសម្គាល់អត្ថបទ និងបកប្រែជាខ្មែរ {index + 1}/{total} ផ្នែក...")
        body, _ = gemini_request(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
            api_key, json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"}, timeout=90,
        )
        response = json.loads(body.decode("utf-8"))
        candidates = response.get("candidates", [])
        if candidates and candidates[0].get("finishReason") == "MAX_TOKENS":
            raise RuntimeError("Gemini កាត់ចម្លើយ SRT មិនទាន់ចប់ (MAX_TOKENS)។ សូមសាក model/key បន្ទាប់។")
        response_text = "".join(part.get("text", "") for part in candidates[0].get("content", {}).get("parts", []) if isinstance(part, dict)) if candidates else ""
        result = parse_gemini_json(response_text)
        if not isinstance(result.get("segments"), list):
            raise RuntimeError("Gemini មិនបានផ្ញើបញ្ជី subtitle ត្រឹមត្រូវមកវិញទេ។")
        if not result["segments"]:
            raise RuntimeError("Gemini មិនបានបង្កើត subtitle ក្នុងផ្នែកនេះទេ។ កំពុងសាក Key និង Model បន្ទាប់។")
        result = repair_khmer_translations(result, api_key, model)
        result = split_long_subtitle_segments(result, api_key, model, duration)
        result = repair_khmer_translations(result, api_key, model)
        # Do not cache a partial translation or silently discard malformed
        # timestamps. The caller will retry another key/model for this chunk.
        for row_index, row in enumerate(result["segments"], 1):
            original = " ".join(str(row.get("original_text", "")).split())
            khmer = " ".join(str(row.get("khmer_text", "")).split())
            if not original and not khmer:
                continue
            if not original:
                raise RuntimeError(f"Gemini បានទុកអត្ថបទដើមទទេនៅជួរទី {row_index} ទោះមានការបកប្រែ។ សូមសាកម្ដងទៀត ដើម្បីកុំឲ្យបាត់ឃ្លា។")
            if not khmer:
                raise RuntimeError(f"Gemini រំលងការបកប្រែខ្មែរនៅជួរទី {row_index}។")
            try:
                start_seconds = float(row["start_seconds"])
                end_seconds = float(row["end_seconds"])
            except (KeyError, TypeError, ValueError) as exc:
                raise RuntimeError(f"Gemini ផ្ញើពេលវេលាមិនត្រឹមត្រូវនៅជួរទី {row_index}។") from exc
            if (not math.isfinite(start_seconds) or not math.isfinite(end_seconds)
                    or end_seconds <= start_seconds
                    or start_seconds >= duration + 1.0 or end_seconds > duration + 1.0):
                raise RuntimeError(f"Gemini ផ្ញើពេលចាប់ផ្ដើម/បញ្ចប់មិនត្រឹមត្រូវនៅជួរទី {row_index}។")
            # Gemini may estimate the final cue a few milliseconds past the
            # extracted WAV duration. Clamp small overruns instead of rejecting
            # the whole transcript and preventing MP3 generation.
            row["start_seconds"] = max(0.0, min(duration - 0.001, start_seconds))
            row["end_seconds"] = min(duration, end_seconds)
            if row["end_seconds"] <= row["start_seconds"]:
                raise RuntimeError(f"Gemini ផ្ញើពេលវេលាខ្លីពេកនៅជួរទី {row_index}។")
        with VIDEO_CACHE_LOCK:
            save_json_cache(cached, result)
        return result
    finally:
        if file_info:
            try:
                gemini_request(
                    "https://generativelanguage.googleapis.com/v1beta/" + urllib.parse.quote(str(file_info["name"]), safe="/"),
                    api_key, method="DELETE", timeout=30,
                )
            except Exception:
                pass


def restore_audio_chunk(video_path: Path, chunk_path: Path, index: int, duration: float) -> None:
    """Recreate a missing temporary WAV chunk from the still-live source video."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not video_path.is_file():
        raise RuntimeError("វីដេអូដើម ឬ FFmpeg មិនមានសម្រាប់បង្កើតផ្នែកសំឡេងឡើងវិញទេ។")
    chunk_path.parent.mkdir(parents=True, exist_ok=True)
    recovered_path = chunk_path.with_name(chunk_path.stem + ".recovered.wav")
    recovered_path.unlink(missing_ok=True)
    result = subprocess.run(
        [ffmpeg, "-nostdin", "-y", "-hide_banner", "-loglevel", "error",
         "-ss", str(index * VIDEO_CHUNK_SECONDS), "-i", str(video_path),
         "-t", f"{duration:.3f}", "-map", "0:a:0", "-vn", "-ac", "1",
         "-ar", "16000", "-c:a", "pcm_s16le", str(recovered_path)],
        capture_output=True, text=True, timeout=900,
    )
    if result.returncode != 0 or not recovered_path.is_file() or recovered_path.stat().st_size < 44:
        recovered_path.unlink(missing_ok=True)
        detail = (result.stderr or "").strip()[-300:]
        raise RuntimeError(f"មិនអាចបង្កើតផ្នែកសំឡេងទី {index + 1} ឡើងវិញបានទេ។ {detail}")
    os.replace(recovered_path, chunk_path)


def gemini_transcribe_chunk(path: Path, api_keys: list[str], index: int, total: int, duration: float, models: list[str], video_path: Path) -> tuple[dict, str]:
    global KEY_ROTATION_INDEX
    with KEY_ROTATION_LOCK:
        start = KEY_ROTATION_INDEX % len(api_keys)
        KEY_ROTATION_INDEX = (KEY_ROTATION_INDEX + 1) % len(api_keys)
    ordered_keys = api_keys[start:] + api_keys[:start]
    if not models:
        models = GEMINI_MODEL_CYCLE
    model_start = index % len(models)
    ordered_models = models[model_start:] + models[:model_start]
    key_count = len(ordered_keys)
    model_count = len(ordered_models)

    # Each retry advances both the API key and model. The pair list visits
    # every key/model combination once while keeping both rotations moving.
    pairs: list[tuple[int, int]] = []
    seen_pairs: set[tuple[int, int]] = set()
    key_position = 0
    model_position = 0
    while len(pairs) < key_count * model_count:
        pair = (key_position, model_position)
        if pair not in seen_pairs:
            pairs.append(pair)
            seen_pairs.add(pair)
        next_pair = None
        for key_step in range(1, key_count + 1):
            next_key = (key_position + key_step) % key_count
            for model_step in range(1, model_count + 1):
                next_model = (model_position + model_step) % model_count
                candidate = (next_key, next_model)
                if candidate not in seen_pairs:
                    next_pair = candidate
                    break
            if next_pair:
                break
        if not next_pair:
            break
        key_position, model_position = next_pair

    # Skip a key/model pair when Gemini reports a per-day quota, and skip all
    # models for a key when its project has no prepayment credits. Neither
    # condition recovers during this job, so endless retries only look like a hang.
    attempt_position = 0
    unavailable_pairs: set[tuple[int, int]] = set()
    while True:
        available_pairs = [pair for pair in pairs if pair not in unavailable_pairs]
        if not available_pairs:
            raise RuntimeError(
                f"Gemini quota ឬ credits អស់សម្រាប់ផ្នែកទី {index + 1}/{total} លើ Key និង Model ទាំងអស់។ "
                "សូមពិនិត្យ billing/quota ឬប្រើ API key ពី Project ផ្សេងដែលនៅមាន quota រួចចុច Transcript/Translate ម្តងទៀត។ "
                "ផ្នែកដែលបានដំណើរការរួចត្រូវបានរក្សាទុកក្នុង cache នៅលើម៉ាស៊ីននេះ។"
            )
        pair_position = attempt_position % len(available_pairs)
        key_position, model_position = available_pairs[pair_position]
        api_key = ordered_keys[key_position]
        model = ordered_models[model_position]
        key_number = ((start + key_position) % len(api_keys)) + 1
        set_progress(message=f"Gemini {index + 1}/{total} ផ្នែក • សាកលើកទី {attempt_position + 1} • Model {model_position + 1}/{model_count}: {model} • API key {key_number}/{len(api_keys)}...")
        try:
            result = _gemini_transcribe_chunk_with_key(path, api_key, index, total, duration, model)
            return result, model
        except FileNotFoundError:
            try:
                set_progress(phase="transcribing", message=f"រកមិនឃើញឯកសារសំឡេងផ្នែក {index + 1}/{total} • កំពុងបង្កើតឡើងវិញពីវីដេអូដើម...")
                restore_audio_chunk(video_path, path, index, duration)
            except Exception as recovery_error:
                raise RuntimeError(f"បាត់ឯកសារសំឡេងផ្នែក {index + 1}/{total} ហើយបង្កើតឡើងវិញមិនបាន៖ {recovery_error}") from recovery_error
        except Exception as exc:
            error_text = str(exc)
            status_match = re.search(r"HTTP (\\d{3})", error_text)
            status_code = int(status_match.group(1)) if status_match else None
            lowered_error = error_text.lower()
            daily_quota = status_code == 429 and any(marker in lowered_error for marker in (
                "requests per day", "requestsperday", "perday", "daily quota",
                "day limit exceeded", "_requests_per_day", "requests_per_day",
            ))
            project_credits_empty = status_code == 402
            if daily_quota or project_credits_empty:
                if project_credits_empty:
                    unavailable_pairs.update(pair for pair in pairs if pair[0] == key_position)
                else:
                    unavailable_pairs.add((key_position, model_position))
                remaining_pairs = [pair for pair in pairs if pair not in unavailable_pairs]
                if not remaining_pairs:
                    raise RuntimeError(
                        f"Gemini quota ឬ credits អស់សម្រាប់ផ្នែកទី {index + 1}/{total} លើ Key និង Model ទាំងអស់។ "
                        "សូមពិនិត្យ billing/quota ឬប្រើ API key ពី Project ផ្សេងដែលនៅមាន quota រួចចុច Transcript/Translate ម្តងទៀត។ "
                        "ផ្នែកដែលបានដំណើរការរួចត្រូវបានរក្សាទុកក្នុង cache នៅលើម៉ាស៊ីននេះ។"
                    ) from exc
                next_key_position, next_model_position = remaining_pairs[0]
                next_key_number = ((start + next_key_position) % len(api_keys)) + 1
                next_model = ordered_models[next_model_position]
                if project_credits_empty:
                    set_progress(
                        phase="transcribing",
                        message=(f"Project របស់ Gemini Key {key_number} អស់ prepayment credits។ "
                                 f"កំពុងសាក Key {next_key_number}/{len(api_keys)} និង Model {next_model}។")
                    )
                else:
                    set_progress(
                        phase="transcribing",
                        message=(f"Gemini ផ្នែក {index + 1}/{total} ដល់ quota ប្រចាំថ្ងៃលើ Key {key_number} និង Model {model}។ "
                                 f"កំពុងសាក Key {next_key_number}/{len(api_keys)} និង Model {next_model}។")
                    )
                attempt_position = 0
                continue

            next_pairs = [pair for pair in pairs if pair not in unavailable_pairs]
            next_attempt = attempt_position + 1
            next_pair_position = next_attempt % len(next_pairs)
            next_key_position, next_model_position = next_pairs[next_pair_position]
            next_key_number = ((start + next_key_position) % len(api_keys)) + 1
            next_model = ordered_models[next_model_position]
            error_summary = " ".join(error_text.split())[:220]
            cycle_number = next_attempt // len(next_pairs) + 1
            retryable = status_code not in {400, 401, 403, 404}
            set_progress(
                phase="transcribing",
                message=(f"Gemini {index + 1}/{total} ផ្នែក មានបញ្ហា៖ {error_summary} • "
                         + ("រង់ចាំ 5 វិនាទី រួច" if retryable else "កំពុង")
                         + f"សាក Key {next_key_number}/{len(api_keys)} និង Model {next_model} "
                         + (f"(ជុំទី {cycle_number})។ ការងារនឹងបន្តស្វ័យប្រវត្តិ។" if retryable else "ភ្លាមៗ។"))
            )
            if retryable:
                time.sleep(5)
            attempt_position = next_attempt


def gemini_transcribe_and_translate_video(video_path: Path, temp: Path, api_keys: list[str], models: list[str]) -> dict:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ត្រូវដំឡើង FFmpeg និងបន្ថែមវាទៅ PATH ដើម្បីដកសំឡេងពីវីដេអូ។")
    duration_seconds = ffprobe_duration(video_path)
    required_bytes = int(duration_seconds * 32_000 * 1.15 + 128 * 1024 * 1024)
    free_bytes = shutil.disk_usage(temp).free
    if free_bytes < required_bytes:
        required_gb = required_bytes / (1024 ** 3)
        free_gb = free_bytes / (1024 ** 3)
        raise RuntimeError(
            f"ដ្រាយដែលផ្ទុក TEMP មិនមានទំហំគ្រប់គ្រាន់សម្រាប់ WAV បណ្ដោះអាសន្នទេ "
            f"(ត្រូវការ​ប្រហែល {required_gb:.1f} GB បន្ថែម; មាន {free_gb:.1f} GB)។ "
            "សូមសម្អាតថាស TEMP ឬកំណត់ TEMP ទៅដ្រាយដែលមានទំហំទំនេរច្រើន រួចបើក run.bat ឡើងវិញ។"
        )
    set_progress(phase="extracting", done=0, total=1, message="កំពុងដកសំឡេងពីវីដេអូ...")
    pattern = temp / "audio-%04d.wav"
    extracted = subprocess.run(
        [ffmpeg, "-nostdin", "-y", "-hide_banner", "-loglevel", "error", "-i", str(video_path),
         "-map", "0:a:0", "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le",
         "-f", "segment", "-segment_time", str(VIDEO_CHUNK_SECONDS), "-reset_timestamps", "1",
         "-segment_format", "wav", str(pattern)],
        capture_output=True, text=True, timeout=7200,
    )
    if extracted.returncode != 0:
        detail = (extracted.stderr or "").strip()[-500:]
        if "no space left on device" in detail.lower() or "not enough space" in detail.lower():
            raise RuntimeError(
                "ដ្រាយ TEMP អស់ទំហំខណៈ FFmpeg កំពុងបង្កើត WAV បណ្ដោះអាសន្ន។ "
                "សូមសម្អាតថាស TEMP ឬកំណត់ TEMP ទៅដ្រាយដែលមានទំហំទំនេរច្រើន រួចសាកម្ដងទៀត។"
            )
        raise RuntimeError(f"មិនអាចដកសំឡេងពីវីដេអូបានទេ។ {detail}")
    chunks = sorted(temp.glob("audio-*.wav"))
    if not chunks:
        raise RuntimeError("វីដេអូនេះមិនមានសំឡេងសម្រាប់ស្គាល់អត្ថបទទេ។")

    durations = [ffprobe_duration(chunk) for chunk in chunks]
    chunk_results: list[dict | None] = [None] * len(chunks)
    completed_chunks = 0
    # Allow two requests per key so a single saved key does not serialize every
    # audio chunk, while keeping a global cap to avoid flooding Gemini.
    worker_count = min(VIDEO_TRANSCRIBE_WORKERS, len(chunks), max(1, len(api_keys) * 2))
    set_progress(phase="transcribing", done=0, total=len(chunks),
                 message=f"កំពុងសម្គាល់ឃ្លាតាមវេនតួអង្គ និងបកប្រែ {len(chunks)} ផ្នែក {VIDEO_CHUNK_SECONDS} វិនាទី (ដំណើរការ {worker_count} ផ្នែកស្របគ្នា)...")
    with concurrent.futures.ThreadPoolExecutor(max_workers=worker_count) as pool:
        futures = {
            pool.submit(gemini_transcribe_chunk, chunk, api_keys, index, len(chunks), durations[index], models, video_path): index
            for index, chunk in enumerate(chunks)
        }
        for future in concurrent.futures.as_completed(futures):
            index = futures[future]
            result, _model = future.result()
            chunk_results[index] = result
            completed_chunks += 1
            set_progress(phase="transcribing", done=completed_chunks, total=len(chunks),
                         message=f"បានដំណើរការ Transcript/Translate {completed_chunks}/{len(chunks)} ផ្នែក...")

    captions: list[dict] = []
    for index, result in enumerate(chunk_results):
        duration = durations[index]
        # Audio chunks are cut at fixed segment_time boundaries. Do not build
        # offsets by summing probe durations: tiny packet-rounding differences
        # in every WAV would otherwise accumulate across long videos.
        offset_ms = index * VIDEO_CHUNK_SECONDS * 1000
        if result is None:
            raise RuntimeError(f"មិនបានទទួលលទ្ធផល Transcript ពីផ្នែកទី {index + 1} ទេ។")
        for row in result["segments"]:
            original = " ".join(str(row.get("original_text", "")).split())
            khmer = " ".join(str(row.get("khmer_text", "")).split())
            if not original and not khmer:
                continue
            try:
                start_seconds = float(row["start_seconds"])
                end_seconds = float(row["end_seconds"])
                if not math.isfinite(start_seconds) or not math.isfinite(end_seconds):
                    raise ValueError("non-finite timestamp")
                start_ms = offset_ms + round(start_seconds * 1000)
                end_ms = offset_ms + round(end_seconds * 1000)
            except (KeyError, TypeError, ValueError) as exc:
                if original or khmer:
                    raise RuntimeError(f"មានអត្ថបទនៅជួរទី {len(captions) + 1} ប៉ុន្តែពេលវេលា SRT បាត់ ឬមិនត្រឹមត្រូវ។") from exc
                continue
            chunk_end = offset_ms + round(duration * 1000)
            start_ms = min(max(offset_ms, chunk_end - 250), max(offset_ms, start_ms))
            end_ms = min(chunk_end, max(start_ms + 1, end_ms))
            gender = str(row.get("speaker_gender", "unknown")).lower()
            tag = "[F] " if gender == "female" else ("[M] " if gender == "male" else "")
            captions.append({
                "start_ms": start_ms, "end_ms": end_ms,
                "text": original, "khmer": khmer,
                "gender_tag": tag,
                "speaker_gender": gender if gender in {"male", "female", "unknown"} else "unknown",
                "emotion": str(row.get("emotion", "neutral")).lower() if str(row.get("emotion", "neutral")).lower() in {"neutral", "happy", "sad", "angry", "afraid", "soothing", "excited", "serious", "crying", "shouting", "laughing"} else "neutral",
            })
            if len(captions) > 5000:
                raise RuntimeError("Gemini បានស្គាល់លើស 5000 ជួរ។ សូមបំបែកវីដេអូជាផ្នែកតូចៗ។")
    if not captions:
        raise RuntimeError("Gemini មិនបានរកឃើញពាក្យនិយាយក្នុងវីដេអូនេះទេ។")

    captions.sort(key=lambda row: row["start_ms"])
    if any(contains_non_khmer_letters(row["khmer"]) for row in captions):
        raise RuntimeError("SRT ខ្មែរនៅមានអក្សរភាសាដើម។ សូមសាក Transcript ម្តងទៀត ដោយជ្រើស Gemini model ផ្សេង។")
    original_blocks = []
    khmer_blocks = []
    for index, row in enumerate(captions, 1):
        time_line = f"{srt_timestamp(row['start_ms'])} --> {srt_timestamp(row['end_ms'])}"
        original_blocks.append(f"{index}\n{time_line}\n{row['text']}")
        khmer_blocks.append(f"{index}\n{time_line}\n{row['gender_tag']}{row['khmer']}")
    return {
        "count": len(captions),
        "language": "ស្វ័យប្រវត្តិដោយ Gemini",
        "source_srt": "\n\n".join(original_blocks) + "\n",
        "khmer_srt": "\n\n".join(khmer_blocks) + "\n",
        "speechProfile": [{"startMs": row["start_ms"], "endMs": row["end_ms"],
                           "speaker": row["speaker_gender"], "emotion": row["emotion"]}
                          for row in captions],
    }


def normalize_render_urls(values: object) -> list[str]:
    urls: list[str] = []
    if isinstance(values, list):
        for value in values[:20]:
            raw = str(value).strip()
            if not raw:
                continue
            parsed = urllib.parse.urlsplit(raw)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                continue
            path = parsed.path.rstrip("/")
            if not path:
                path = "/speak"
            elif not path.endswith("/speak"):
                path += "/speak"
            normalized = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))
            if normalized not in urls:
                urls.append(normalized)
    return urls or [RENDER_SPEAK_URL]


def narration_prosody(text: str, voice: str, voice_style: str, emotion: str = "neutral") -> tuple[int, int]:
    """Use gentle per-cue prosody changes; Khmer Edge voices have no named emotion styles."""
    style = voice_style if voice_style in {"story", "neutral", "lively"} else "story"
    female = voice == VOICES["female"]
    if style == "neutral":
        rate, pitch = 0, 0
    elif style == "lively":
        rate, pitch = 5, 2 if female else 1
    else:
        rate, pitch = -6, 0 if female else -1

    emotion_shift = {
        "neutral": (0, 0), "happy": (10, 4), "sad": (-10, -3), "angry": (13, -4),
        "afraid": (12, 6), "soothing": (-12, -2), "excited": (16, 7), "serious": (-6, -2),
        "crying": (-14, 6), "shouting": (18, 7), "laughing": (14, 8),
    }.get(str(emotion).lower(), (0, 0))
    rate = max(-20, min(20, rate + emotion_shift[0]))
    pitch = max(-12, min(12, pitch + emotion_shift[1]))
    trimmed = text.rstrip()
    if trimmed.endswith(("?", "？")) or re.search(r"(?:តើ|ឬ)$", trimmed):
        rate = min(12, rate + 2)
        pitch = min(5, pitch + 2)
    elif trimmed.endswith(("!", "！")):
        rate = min(15, rate + (6 if style != "neutral" else 3))
        pitch = min(5, pitch + 2)
    elif trimmed.endswith(("…", "...")):
        rate = max(-18, rate - 5)
        pitch = max(-5, pitch - 1)
    return rate, pitch


def gemini_retry_seconds(detail: str) -> float | None:
    match = re.search(r"retry\s+in\s+((?:\d+(?:\.\d+)?\s*h)?(?:\d+(?:\.\d+)?\s*m)?(?:\d+(?:\.\d+)?\s*s)?)", detail, flags=re.I)
    if not match or not match.group(1).strip():
        return None
    total = 0.0
    for value, unit in re.findall(r"(\d+(?:\.\d+)?)\s*([hms])", match.group(1), flags=re.I):
        total += float(value) * {"h": 3600, "m": 60, "s": 1}[unit.lower()]
    return total if total > 0 else None


def gemini_tts_audio(cue: dict, api_keys: list[str], model: str) -> bytes:
    """Round-robin Gemini TTS keys/models while respecting each model's rate limit."""
    global GEMINI_TTS_MODEL_INDEX, GEMINI_TTS_KEY_INDEX
    if not api_keys:
        raise RuntimeError("សូមបញ្ចូល Gemini API key មុន Generate សំឡេង Gemini TTS។")
    voice = str(cue.get("voice", "Kore")).strip()
    allowed_voices = {"Zephyr", "Puck", "Charon", "Kore", "Fenrir", "Leda", "Orus", "Aoede", "Callirrhoe", "Autonoe", "Enceladus", "Iapetus", "Umbriel", "Algieba", "Despina", "Erinome", "Algenib", "Rasalgethi", "Laomedeia", "Achernar", "Alnilam", "Schedar", "Gacrux", "Pulcherrima", "Achird", "Zubenelgenubi", "Vindemiatrix", "Sadachbia", "Sadaltager", "Sulafat"}
    if voice not in allowed_voices and not re.fullmatch(r"voice_[A-Za-z0-9_-]{6,100}", voice):
        raise ValueError("Gemini voice មិនត្រឹមត្រូវ។ សូមជ្រើស voice ក្នុងបញ្ជី។")
    emotion_styles = {
        "happy": "cheerful and warm", "excited": "energetic and enthusiastic", "sad": "sad, gentle, and subdued",
        "angry": "firm and angry, controlled", "afraid": "worried and tense", "soothing": "soft and comforting",
        "serious": "serious and composed", "crying": "tearful and emotional", "shouting": "projected and urgent, not harsh",
        "laughing": "smiling and amused", "neutral": "natural conversational narration",
    }
    style = emotion_styles.get(str(cue.get("emotion", "neutral")).lower(), "natural conversational narration")
    if cue.get("voiceStyle") == "lively":
        style += ", lively pacing"
    elif cue.get("voiceStyle") == "story":
        style += ", expressive story narration"
    payload_base = {
        "input": [{"type": "user_input", "content": [{
            "type": "text", "text": cue["text"],
            "annotations": [{"type": "speech_metadata", "style": style}],
        }]}],
        "response_format": {"type": "audio"},
        "generation_config": {"speech_config": [{"voice": voice}]},
    }
    model_cycle = [model] + [candidate for candidate in GEMINI_TTS_MODELS if candidate != model]
    transient_failures = 0
    while True:
        # Reserve a slot per model under one lock, then release it while the API runs.
        # This lets available models run in parallel without exceeding 3 calls/min/model.
        while True:
            with GEMINI_TTS_LOCK:
                now = time.monotonic()
                available_models = [candidate for candidate in model_cycle if candidate not in GEMINI_TTS_DISABLED_MODELS]
                if not available_models:
                    raise RuntimeError("Gemini TTS Model ទាំងអស់ក្នុងបញ្ជីមិនអាចប្រើបានទេ។ សូមពិនិត្យ model ឬ API key។")
                ordered = [available_models[(GEMINI_TTS_MODEL_INDEX + offset) % len(available_models)]
                           for offset in range(len(available_models))]
                selected_model = next((candidate for candidate in ordered
                                       if max(GEMINI_TTS_NEXT_CALL.get(candidate, 0.0),
                                              GEMINI_TTS_COOLDOWN.get(candidate, 0.0)) <= now), None)
                if selected_model:
                    keys = [key for key in api_keys if key not in GEMINI_TTS_DISABLED_KEYS]
                    if not keys:
                        raise RuntimeError("Gemini API key ទាំងអស់បរាជ័យ។ សូមដក Key ដែលខូច ហើយបន្ថែម Key ថ្មី។")
                    selected_key = keys[GEMINI_TTS_KEY_INDEX % len(keys)]
                    GEMINI_TTS_KEY_INDEX = (GEMINI_TTS_KEY_INDEX + 1) % max(1, len(keys))
                    GEMINI_TTS_MODEL_INDEX = (model_cycle.index(selected_model) + 1) % len(model_cycle)
                    GEMINI_TTS_NEXT_CALL[selected_model] = now + GEMINI_TTS_MIN_INTERVAL
                    break
                next_available = min(max(GEMINI_TTS_NEXT_CALL.get(candidate, 0.0),
                                          GEMINI_TTS_COOLDOWN.get(candidate, 0.0))
                                      for candidate in available_models)
                wait_seconds = max(0.1, next_available - now)
                if wait_seconds > 300:
                    wait_label = (f"{int(wait_seconds // 3600)} ម៉ោង {int((wait_seconds % 3600) // 60)} នាទី"
                                  if wait_seconds >= 3600 else f"{math.ceil(wait_seconds / 60)} នាទី")
                    raise RuntimeError(
                        f"Gemini TTS quota របស់ Free Tier អស់លើ Model ទាំងអស់ដែលកំពុងបង្វិល។ "
                        f"Model បន្ទាប់នឹងអាចសាកម្ដងទៀតក្រោយប្រហែល {wait_label}។ "
                        "សំឡេងជួរដែលបានបង្កើតរួចត្រូវបានរក្សាទុក; សូមរង់ចាំ quota កំណត់ឡើងវិញ ឬប្រើ Edge TTS។"
                    )
            set_progress(phase="speech", message=f"Gemini TTS កំពុងចាត់សំណើបង្វិលតាម Model/Key • បន្តក្នុង {math.ceil(wait_seconds)} វិនាទី...")
            time.sleep(wait_seconds)

        if selected_model == "gemini-3.1-flash-tts-preview":
            # The legacy preview uses generateContent and returns headerless PCM.
            payload = {
                "contents": [{"parts": [{"text": (
                    f"Read only the following Khmer text aloud in a {style} style. "
                    "Do not speak these instructions.\n\n" + cue["text"]
                )}]}],
                "generationConfig": {
                    "responseModalities": ["AUDIO"],
                    "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}}},
                },
            }
            endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{selected_model}:generateContent"
        else:
            payload = {**payload_base, "model": selected_model}
            endpoint = "https://generativelanguage.googleapis.com/v1beta/interactions"
        request = urllib.request.Request(
            endpoint, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "x-goog-api-key": selected_key}, method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=180) as response:
                result = json.loads(response.read().decode("utf-8"))
            audio_parts = []
            if selected_model == "gemini-3.1-flash-tts-preview":
                candidates = result.get("candidates", [])
                if candidates:
                    for part in candidates[0].get("content", {}).get("parts", []):
                        inline = part.get("inlineData", part.get("inline_data", {}))
                        if inline.get("data"):
                            audio_parts.append((base64.b64decode(inline["data"]), str(inline.get("mimeType", inline.get("mime_type", "audio/L16")))))
            else:
                for step in result.get("steps", []):
                    if step.get("type") == "model_output":
                        for part in step.get("content", []):
                            if part.get("type") == "audio" and part.get("data"):
                                audio_parts.append((base64.b64decode(part["data"]), str(part.get("mime_type", "audio/wav"))))
            for audio, mime_type in audio_parts:
                if audio.startswith(b"RIFF") and audio[8:12] == b"WAVE":
                    return audio
                if selected_model == "gemini-3.1-flash-tts-preview" and len(audio) >= 2:
                    wav_buffer = io.BytesIO()
                    with wave.open(wav_buffer, "wb") as wav_output:
                        wav_output.setnchannels(1)
                        wav_output.setsampwidth(2)
                        wav_output.setframerate(24000)
                        wav_output.writeframes(audio)
                    return wav_buffer.getvalue()
            transient_failures += 1
            if transient_failures >= 4:
                raise RuntimeError("Gemini TTS បន្តមិនផ្ញើសំឡេងមក ទោះបានសាក Model/Key ផ្សេងៗក៏ដោយ។")
            set_progress(phase="speech", message=f"Gemini TTS មិនបានផ្ញើសំឡេងពី {selected_model} • កំពុងបង្វិលទៅ Model/Key បន្ទាប់...")


        except urllib.error.HTTPError as exc:
            detail = re.sub(r"\s+", " ", exc.read(800).decode("utf-8", errors="replace"))[:500]
            server_wait = gemini_retry_seconds(detail)
            rate_limited = exc.code == 429 and bool(
                server_wait is not None or re.search(r"rate.?limit|requests? per (minute|day)", detail, flags=re.I)
            )
            if rate_limited:
                if server_wait is None:
                    server_wait = 24 * 3600 if re.search(r"per day|daily", detail, flags=re.I) else GEMINI_TTS_MIN_INTERVAL
                with GEMINI_TTS_LOCK:
                    GEMINI_TTS_COOLDOWN[selected_model] = max(
                        GEMINI_TTS_COOLDOWN.get(selected_model, 0.0),
                        time.monotonic() + max(GEMINI_TTS_MIN_INTERVAL, server_wait),
                    )
                cooldown_label = (f"{int(server_wait // 3600)} ម៉ោង {int((server_wait % 3600) // 60)} នាទី"
                                  if server_wait >= 3600 else f"{math.ceil(server_wait / 60)} នាទី" if server_wait >= 60 else f"{math.ceil(server_wait)} វិនាទី")
                set_progress(phase="speech", message=f"Gemini {selected_model} ដល់ Rate Limit • Cooldown {cooldown_label} • កំពុងបង្វិលទៅ Model/Key ដែលនៅអាចប្រើបាន...")
                continue
            if exc.code in {401, 403} and len(api_keys) > 1:
                with GEMINI_TTS_LOCK:
                    GEMINI_TTS_DISABLED_KEYS.add(selected_key)
                transient_failures += 1
                if transient_failures < len(api_keys):
                    set_progress(phase="speech", message=f"Gemini API Key មួយមិនដំណើរការ • កំពុងប្ដូរ Key បន្ទាប់...")
                    continue
            if exc.code == 404 and re.search(r"model|not found", detail, flags=re.I):
                with GEMINI_TTS_LOCK:
                    GEMINI_TTS_DISABLED_MODELS.add(selected_model)
                set_progress(phase="speech", message=f"Gemini Model {selected_model} មិនអាចប្រើបាន • កំពុងបង្វិលទៅ Model បន្ទាប់...")
                continue
            if exc.code in {500, 502, 503, 504} and transient_failures < 4:
                transient_failures += 1
                set_progress(phase="speech", message=f"Gemini TTS មានបញ្ហាបណ្ដោះអាសន្ន • កំពុងបង្វិល Model/Key ({transient_failures}/4)...")
                continue
            raise RuntimeError(f"Gemini TTS បរាជ័យ (HTTP {exc.code})៖ {detail}") from exc
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            transient_failures += 1
            if transient_failures >= 4:
                raise RuntimeError(f"មិនអាចភ្ជាប់ Gemini TTS បានក្រោយបង្វិល Model/Key៖ {exc}") from exc
            set_progress(phase="speech", message=f"Gemini TTS មានបញ្ហាបណ្ដោះអាសន្ន • កំពុងបង្វិល Model/Key ({transient_failures}/4)...")


async def render_segments(segments: list[dict], render_urls: object = None,
                          voice_style: str = "story", voice_effect: str = "warm",
                          tts_provider: str = "edge", gemini_keys: object = None,
                          tts_model: str = "gemini-3.8-flash-tts",
) -> tuple[bytes, int, int]:
    speak_urls = normalize_render_urls(render_urls)
    tts_provider = str(tts_provider).lower()
    if tts_provider not in {"edge", "gemini"}:
        tts_provider = "edge"
    api_keys = [str(key).strip() for key in gemini_keys if isinstance(key, str) and key.strip()][:20] if isinstance(gemini_keys, list) else []
    if tts_provider == "gemini":
        if not api_keys:
            raise ValueError("Gemini TTS ត្រូវការ Gemini API key ដែលបានរក្សាទុកក្នុង Browser។")
        if tts_model not in {"gemini-3.8-flash-tts", "gemini-3.8-flash-lite-tts"}:
            raise ValueError("Gemini TTS model មិនត្រឹមត្រូវទេ។")
    cues: list[dict] = []
    for item in segments:
        text = str(item.get("text", "")).strip()
        if not text:
            continue
        if len(text) > 3000:
            raise ValueError("អត្ថបទក្នុងមួយជួរវែងពេក (កំណត់ 3000 តួអក្សរ)។")
        speaker_value = str(item.get("speaker", "male")).strip().lower()
        is_female = speaker_value in {"female", "f", "woman", "girl", "ស្រី", VOICES["female"].lower()}
        voice = str(item.get("ttsVoice", "")).strip() if tts_provider == "gemini" else ""
        if tts_provider == "gemini" and not voice:
            voice = "Kore" if is_female else "Puck"
        if tts_provider == "edge":
            voice = VOICES["female"] if is_female else VOICES["male"]
        start_ms = int(item["startMs"]) if "startMs" in item else timestamp_ms(item.get("start"))
        end_ms = int(item["endMs"]) if "endMs" in item else timestamp_ms(item.get("end"))
        if start_ms < 0 or end_ms <= start_ms:
            raise ValueError("ពេលចាប់ផ្តើម/បញ្ចប់របស់ជួរ SRT មិនត្រឹមត្រូវទេ។")
        emotion = str(item.get("emotion", "neutral")).lower()
        rate, pitch = narration_prosody(text, voice, voice_style, emotion)
        cues.append({"text": text, "voice": voice, "rate": rate, "pitch": pitch, "emotion": emotion,
                     "index": len(cues) + 1,
                     "fallback_voice": VOICES["female"] if is_female else VOICES["male"],
                     "voiceStyle": voice_style, "start_ms": start_ms, "end_ms": end_ms})
    if not cues:
        raise ValueError("មិនមានអត្ថបទសម្រាប់បង្កើតសំឡេងទេ។")
    cues.sort(key=lambda cue: cue["start_ms"])
    tts_workers = min(TTS_WORKERS, len(cues))
    set_progress(phase="speech", done=0, total=len(cues),
                 message=f"កំពុងបង្កើតសំឡេង {len(cues)} ជួរ ({tts_workers} ជួរស្របគ្នា • {len(speak_urls)} Render URL)...")

    def cache_path(cue: dict) -> Path:
        key = f"{tts_provider}\0{tts_model}\0{cue['voice']}\0{cue['text']}\0{cue['rate']}\0{cue['pitch']}\0{cue['emotion']}\0{cue.get('voiceStyle')}\0v6".encode("utf-8")
        return CUE_CACHE / (hashlib.sha256(key).hexdigest() + ".mp3")

    def store_audio(path: Path, audio: bytes) -> None:
        CUE_CACHE.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.stem + f"-{threading.get_ident()}.tmp")
        temporary.write_bytes(audio)
        os.replace(temporary, path)

    def request_cue_from(cue: dict, speak_url: str, attempts: int = 4, timeout: int = 120) -> bytes:
        cached = cache_path(cue)
        try:
            audio = cached.read_bytes()
            if audio:
                return audio
        except OSError:
            pass
        body = json.dumps(
            {"text": cue["text"], "voice": cue["voice"],
             "rate": cue["rate"], "pitch": cue["pitch"]}, ensure_ascii=False
        ).encode("utf-8")
        transient = {429, 500, 502, 503, 504, 520, 522, 524}
        last_error: Exception | None = None
        attempts = max(1, attempts)
        for attempt in range(attempts):
            request = urllib.request.Request(
                speak_url,
                data=body,
                headers={"Content-Type": "application/json", "Accept": "audio/mpeg"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(request, timeout=timeout) as response:
                    audio = response.read()
                    if not audio or not response.headers.get("Content-Type", "").startswith("audio/"):
                        raise RuntimeError("Render មិនបានផ្ញើឯកសារសំឡេង MP3 ត្រឡប់មកទេ។")
                    try:
                        with CUE_CACHE_LOCK:
                            store_audio(cached, audio)
                    except OSError:
                        # Audio generation should still succeed if the temp cache is unavailable.
                        pass
                    return audio
            except urllib.error.HTTPError as exc:
                last_error = exc
                if exc.code == 404:
                    raise RuntimeError(
                        "Render មិនទាន់មានមុខងារ /speak ទេ។ សូម Deploy កំណែថ្មីបំផុតនៃសេវា Khmer-Voice នៅ Render រួចសាកម្ដងទៀត។"
                    ) from exc
                if exc.code in transient and attempt < attempts - 1:
                    time.sleep(1.5 * (2 ** attempt))
                    continue
                detail = exc.read(800).decode("utf-8", errors="replace")
                title = re.search(r"<title[^>]*>(.*?)</title>", detail, flags=re.I | re.S)
                if title:
                    detail = re.sub(r"\s+", " ", title.group(1)).strip()
                else:
                    detail = re.sub(r"<[^>]+>", " ", detail)
                    detail = re.sub(r"\s+", " ", detail).strip()[:240]
                if exc.code in transient:
                    raise RuntimeError(
                        f"Render នៅតែមានបញ្ហាបណ្ដោះអាសន្ន (HTTP {exc.code}) ក្រោយសាក {attempts} ដង។ សូមរង់ចាំបន្តិច ហើយសាកម្ដងទៀត។ {detail}"
                    ) from exc
                raise RuntimeError(f"Render បរាជ័យ (HTTP {exc.code})៖ {detail}") from exc
            except (urllib.error.URLError, TimeoutError, ConnectionAbortedError,
                    ConnectionResetError, BrokenPipeError) as exc:
                last_error = exc
                if attempt < attempts - 1:
                    time.sleep(1.5 * (2 ** attempt))
                    continue
                raise RuntimeError(
                    f"មិនអាចភ្ជាប់ទៅ Render បាន ក្រោយសាក {attempts} ដង។ សូមពិនិត្យអ៊ីនធឺណិត ហើយសាកម្ដងទៀត។"
                ) from exc
        raise RuntimeError(f"Render បរាជ័យ៖ {last_error}")

    def request_cue_inner(cue: dict, cue_index: int) -> bytes:
        if tts_provider == "gemini":
            cached = cache_path(cue)
            try:
                audio = cached.read_bytes()
                if audio.startswith(b"RIFF"):
                    return audio
            except OSError:
                pass
            set_progress(phase="speech", message=f"Gemini TTS កំពុងបង្កើតជួរ {cue_index + 1}/{len(cues)}...")
            audio = gemini_tts_audio(cue, api_keys, tts_model)
            try:
                with CUE_CACHE_LOCK:
                    store_audio(cached, audio)
            except OSError:
                pass
            return audio
        errors: list[str] = []
        for offset in range(len(speak_urls)):
            url_index = (cue_index + offset) % len(speak_urls)
            speak_url = speak_urls[url_index]
            try:
                return request_cue_from(cue, speak_url)
            except Exception as exc:
                errors.append(f"Render {url_index + 1}/{len(speak_urls)}: {' '.join(str(exc).split())[:180]}")
                next_url = (url_index + 1) % len(speak_urls)
                set_progress(
                    phase="speech",
                    message=(f"ជួរទី {cue_index + 1}/{len(cues)} បង្កើតមិនទាន់បាន • កំពុងសាក Render "
                             f"{next_url + 1}/{len(speak_urls)}..."),
                )
        with fallback_lock:
            fallback_counter["skipped"] += 1
            skipped_total = fallback_counter["skipped"]
            if skipped_total > 2:
                render_abort.set()
        set_progress(
            phase="speech",
            message=(f"ជួរទី {cue_index + 1}/{len(cues)} បង្កើតសំឡេងមិនបានក្រោយសាក Render ទាំងអស់ • "
                     f"រំលងជួរនេះ ហើយបន្តជួរបន្ទាប់ (បានរំលង {skipped_total}/2 ជួរ)"),
        )
        return b""

    # Each caption is synthesized separately so its audio can fit its SRT time window.
    # Successful cues are cached so a retry after a long batch failure only re-fetches missing cues.
    audio_parts: list[bytes | None] = [None] * len(cues)
    done_count = 0
    fallback_counter = {"count": 0, "skipped": 0}
    fallback_lock = threading.Lock()
    render_abort = threading.Event()

    def request_cue(cue: dict, cue_index: int) -> bytes:
        if render_abort.is_set():
            return b""
        return request_cue_inner(cue, cue_index)

    with concurrent.futures.ThreadPoolExecutor(max_workers=tts_workers) as pool:
        # Keep the existing provider-specific request function, wrapped with a
        # circuit breaker so a Render-wide outage does not fan out to all cues.
        futures = {pool.submit(request_cue, cue, index): index for index, cue in enumerate(cues)}
        for future in concurrent.futures.as_completed(futures):
            index = futures[future]
            try:
                audio_parts[index] = future.result()
                if not audio_parts[index] and fallback_counter["skipped"] > 2:
                    render_abort.set()
                    raise RuntimeError(
                        f"Render មិនអាចបង្កើតសំឡេងបានលើស 2 ជួរ (ឧ. ជួរទី {index + 1})។ "
                        "បានបញ្ឈប់ MP3 ដើម្បីកុំឱ្យបាត់សំឡេងច្រើន។ សូមរង់ចាំ Render ដំណើរការវិញ រួចចុច Generate ម្តងទៀត។"
                    )
            except Exception as exc:
                cue = cues[index]
                raise RuntimeError(
                    f"បង្កើតសំឡេងបរាជ័យនៅជួរទី {index + 1} ({cue['start_ms']} ms)៖ {exc} "
                    "ជួរដែលបានបង្កើតរួចត្រូវបានរក្សាទុក។ ចុច Generate ម្តងទៀតដើម្បីបន្ត។"
                ) from exc
            done_count += 1
            set_progress(done=done_count, total=len(cues),
                         message=f"បានដំណើរការ {done_count}/{len(cues)} ជួរ • រំលងសំឡេង {fallback_counter['skipped']} ជួរ។")
    set_progress(phase="mixing")
    return make_timed_mp3(cues, [part or b"" for part in audio_parts], voice_effect), fallback_counter["count"], fallback_counter["skipped"]


def make_timed_mp3(cues: list[dict], audio_parts: list[bytes], voice_effect: str = "warm") -> bytes:
    # Gemini can return cues out of timeline order. Sort the paired cue/audio
    # records before building sequential and overlapping timeline groups.
    ordered = sorted(zip(cues, audio_parts), key=lambda pair: (pair[0]["start_ms"], pair[0]["end_ms"]))
    cues = [pair[0] for pair in ordered]
    audio_parts = [pair[1] for pair in ordered]
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        raise RuntimeError("ត្រូវដំឡើង FFmpeg (ffmpeg និង ffprobe) ហើយបន្ថែមវាទៅ PATH ដើម្បីឱ្យសំឡេងស៊ីពេល SRT។")

    sample_rate = 24000
    with tempfile.TemporaryDirectory(prefix="srt-voice-") as temp_name:
        temp = Path(temp_name)
        fitted_results: dict[int, tuple[Path, int]] = {}
        set_progress(phase="fitting", done=0, total=len(cues), message="កំពុងសម្របសំឡេងតាម SRT (កំណត់ល្បឿនអានឱ្យច្បាស់)...")

        def fit_cue(index: int, cue: dict, audio: bytes) -> tuple[Path, int]:
            start = cue["start_ms"]
            end = cue["end_ms"]
            fitted = temp / f"caption-{index:04d}.wav"
            if not audio:
                # Keep the SRT timeline intact when an isolated Render cue is
                # unavailable; write silence for this cue and continue.
                silence_ms = max(1, end - start)
                with wave.open(str(fitted), "wb") as wav:
                    wav.setnchannels(1)
                    wav.setsampwidth(2)
                    wav.setframerate(sample_rate)
                    wav.writeframes(b"\0\0" * round(sample_rate * silence_ms / 1000))
                return fitted, silence_ms
            source_suffix = ".wav" if audio.startswith(b"RIFF") and audio[8:12] == b"WAVE" else ".mp3"
            source = temp / f"source-{index:04d}{source_suffix}"
            source.write_bytes(audio)
            probe = subprocess.run(
                [ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(source)],
                capture_output=True, text=True, timeout=30,
            )
            if probe.returncode != 0:
                raise RuntimeError("មិនអាចអានរយៈពេលសំឡេងដែល Render ផ្ញើមកបានទេ។")
            audio_seconds = float(probe.stdout.strip())
            slot_seconds = (end - start) / 1000
            if audio_seconds <= 0:
                raise RuntimeError("Render បានផ្ញើសំឡេងទទេមកវិញ។")
            # Fit translated Khmer closer to its source cue. Concise translation
            # plus a moderate speed-up reduces spill into the next speaker.
            tempo = min(MAX_TTS_FIT_TEMPO, max(1.0, audio_seconds / slot_seconds))
            target_seconds = max(slot_seconds, audio_seconds / tempo)
            delivery_filters = {
                "crying": ["vibrato=f=5:d=0.22", "tremolo=f=4:d=0.08"],
                "laughing": ["tremolo=f=6:d=0.12"],
                "shouting": ["equalizer=f=2400:t=q:w=1.1:g=2.2", "volume=1.25"],
                "angry": ["equalizer=f=1800:t=q:w=1.0:g=1.6"],
            }.get(cue.get("emotion", "neutral"), [])
            audio_filter = ",".join([f"atempo={tempo:.6f}", *delivery_filters,
                                     "apad", f"atrim=duration={target_seconds:.3f}"])
            converted = subprocess.run(
                [ffmpeg, "-y", "-v", "error", "-i", str(source),
                 "-af", audio_filter,
                 "-ar", str(sample_rate), "-ac", "1", "-threads", "1", str(fitted)],
                capture_output=True, text=True, timeout=120,
            )
            if converted.returncode != 0:
                raise RuntimeError("FFmpeg មិនអាចកែសំឡេងឱ្យស៊ីពេល SRT បានទេ។")
            fitted_probe = subprocess.run(
                [ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(fitted)],
                capture_output=True, text=True, timeout=30,
            )
            if fitted_probe.returncode != 0:
                raise RuntimeError("មិនអាចពិនិត្យរយៈពេលសំឡេងក្រោយកែបានទេ។")
            fitted_seconds = float(fitted_probe.stdout.strip())
            return fitted, max(1, round(fitted_seconds * 1000))

        with concurrent.futures.ThreadPoolExecutor(max_workers=min(TTS_FIT_WORKERS, len(cues))) as pool:
            futures = {
                pool.submit(fit_cue, index, cue, audio): index
                for index, (cue, audio) in enumerate(zip(cues, audio_parts))
            }
            for future in concurrent.futures.as_completed(futures):
                index = futures[future]
                try:
                    fitted_results[index] = future.result()
                except Exception as exc:
                    raise RuntimeError(f"មិនអាចកែសំឡេងតាម SRT នៅជួរទី {index + 1} បានទេ៖ {exc}") from exc
                set_progress(done=len(fitted_results))
            fitted_paths = [fitted_results[index][0] for index in range(len(cues))]
            fitted_durations = [fitted_results[index][1] for index in range(len(cues))]

        set_progress(phase="mixing", done=0, total=1, message="កំពុងលាយ និងរក្សាទុកជា MP3...")
        timeline: list[Path] = []
        cursor_ms = 0
        index = 0
        group_number = 0
        while index < len(cues):
            # Mix cues whose rendered speech spans overlap; this preserves their
            # original start times while preventing long lines from being cut off.
            group = [index]
            group_end = cues[index]["start_ms"] + fitted_durations[index]
            next_index = index + 1
            while next_index < len(cues) and cues[next_index]["start_ms"] < group_end:
                group.append(next_index)
                group_end = max(group_end, cues[next_index]["start_ms"] + fitted_durations[next_index])
                next_index += 1

            group_start = cues[group[0]]["start_ms"]
            if group_start < cursor_ms:
                raise ValueError("មិនអាចរៀបចំ timeline នៃជួរ SRT ដែលត្រួតគ្នាបានទេ។")
            gap_ms = group_start - cursor_ms
            if gap_ms:
                silence = temp / f"silence-{group_number:04d}.wav"
                with wave.open(str(silence), "wb") as wav:
                    wav.setnchannels(1)
                    wav.setsampwidth(2)
                    wav.setframerate(sample_rate)
                    wav.writeframes(b"\0\0" * round(sample_rate * gap_ms / 1000))
                timeline.append(silence)

            if len(group) == 1:
                timeline.append(fitted_paths[group[0]])
            else:
                filters: list[str] = []
                labels: list[str] = []
                mix_command = [ffmpeg, "-y", "-v", "error"]
                for local_index, cue_index in enumerate(group):
                    label = f"o{local_index}"
                    relative_start = cues[cue_index]["start_ms"] - group_start
                    # Open each WAV as a normal FFmpeg input. amovie() inside a
                    # filter script resolves relative paths differently across
                    # FFmpeg builds and can fail for otherwise valid cue files.
                    mix_command.extend(["-i", str(fitted_paths[cue_index])])
                    filters.append(
                        f"[{local_index}:a:0]asetpts=PTS-STARTPTS,"
                        f"adelay=delays={relative_start}:all=1[{label}]"
                    )
                    labels.append(f"[{label}]")
                duration = (group_end - group_start) / 1000
                filters.append(
                    "".join(labels)
                    + f"amix=inputs={len(group)}:duration=longest:dropout_transition=0:normalize=0,"
                    + f"apad,atrim=duration={duration:.3f}[out]"
                )
                mixed = temp / f"overlap-{group_number:04d}.wav"
                mix_command.extend([
                    "-filter_complex", ";".join(filters), "-map", "[out]",
                    "-t", f"{duration:.3f}", "-ar", str(sample_rate), "-ac", "1",
                    "-c:a", "pcm_s16le", str(mixed),
                ])
                result = subprocess.run(
                    mix_command, capture_output=True, text=True, timeout=120,
                )
                if result.returncode != 0:
                    detail = " ".join((result.stderr or "").split())[-500:]
                    raise RuntimeError(f"FFmpeg មិនអាចលាយជួរ SRT ដែលត្រួតគ្នាបានទេ។ {detail}")
                timeline.append(mixed)

            cursor_ms = group_end
            group_number += 1
            index = next_index

        concat_list = temp / "timeline.txt"
        concat_list.write_text("".join(f"file '{path.name}'\n" for path in timeline), encoding="utf-8")
        output = temp / "voice-km.mp3"
        effect_filters = {
            "none": ["loudnorm=I=-13:TP=-1.0:LRA=7", "alimiter=limit=0.98"],
            "warm": [
                "highpass=f=75",
                "equalizer=f=180:t=q:w=0.9:g=1.2",
                "equalizer=f=3200:t=q:w=1.0:g=0.8",
                "acompressor=threshold=0.10:ratio=2.0:attack=18:release=160:makeup=2.0",
                "volume=1.4",
                "loudnorm=I=-13:TP=-1.0:LRA=7",
                "alimiter=limit=0.98",
            ],
            "cinematic": [
                "highpass=f=75",
                "equalizer=f=180:t=q:w=0.9:g=1.2",
                "equalizer=f=3200:t=q:w=1.0:g=0.8",
                "acompressor=threshold=0.10:ratio=2.0:attack=18:release=160:makeup=2.0",
                "aecho=0.8:0.88:55|110:0.12|0.06",
                "volume=1.4",
                "loudnorm=I=-13:TP=-1.0:LRA=7",
                "alimiter=limit=0.98",
            ],
        }
        audio_filter = ",".join(effect_filters.get(voice_effect, effect_filters["warm"]))
        encoded = subprocess.run(
            [ffmpeg, "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", concat_list.name,
             "-af", audio_filter, "-ar", str(sample_rate), "-ac", "1", "-c:a", "libmp3lame", "-b:a", "128k", output.name],
            capture_output=True, text=True, timeout=7200, cwd=temp,
        )
        if encoded.returncode != 0:
            detail = (encoded.stderr or "").strip()[-500:]
            raise RuntimeError(f"FFmpeg មិនអាចលាយសំឡេងតាម timeline SRT បានទេ។ {detail}")
        return output.read_bytes()


if __name__ == "__main__":
    address = ("127.0.0.1", 8766)
    server = ThreadingHTTPServer(address, Handler)
    cleanup_temporary_media()
    print(f"AI Dubber Free: http://{address[0]}:{address[1]}")
    print("Press Ctrl+C to stop the server.")
    if os.environ.get("SRT_STUDIO_NO_BROWSER") != "1":
        webbrowser.open(f"http://{address[0]}:{address[1]}")
    keep_awake = False
    try:
        # Keep Windows from sleeping while this server can be processing a
        # long transcript, TTS, or export. The display may still turn off.
        # serve_forever runs on this same thread, so the request stays active
        # until the server exits.
        if os.name == "nt":
            keep_awake = bool(ctypes.windll.kernel32.SetThreadExecutionState(0x80000001))
            if keep_awake:
                print("Windows Sleep is disabled while AI Dubber Free is running (display can still turn off).")
            else:
                print("Could not change Windows Sleep setting; check your power policy.")
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if keep_awake:
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)
        server.server_close()
        cleanup_temporary_media()

