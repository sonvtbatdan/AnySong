"""
AnySong backend.

Thin orchestrator: takes an uploaded song + a style prompt from the frontend,
forwards it to ACE-Step 1.5 API servers, polls until finished, and hands the
resulting audio back to the browser.
"""

import asyncio
from collections import Counter
from contextlib import asynccontextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid

from fastapi import FastAPI, Form, HTTPException, UploadFile
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
import httpx

ENGINE_URL_TURBO = os.environ.get("ANYSONG_ENGINE_URL_TURBO", "http://127.0.0.1:8001")
ENGINE_URL_BASE = os.environ.get("ANYSONG_ENGINE_URL_BASE", "http://127.0.0.1:8002")
GEMINI_SERVICE_URL = os.environ.get("ANYSONG_GEMINI_SERVICE_URL", "http://127.0.0.1:8004")
OUTPUT_DIR = Path(os.environ.get("ANYSONG_OUTPUT_DIR", Path(__file__).resolve().parent.parent / "outputs"))
HISTORY_PATH = OUTPUT_DIR / "history.json"
SAVED_STYLES_PATH = OUTPUT_DIR / "saved_styles.json"
EXTRACT_CACHE_DIR = OUTPUT_DIR / ".extract_cache"

POLL_INTERVAL_SECONDS = 1.5
GENERATION_TIMEOUT_SECONDS = 900.0
HISTORY_MAX_ENTRIES = 100
JOBS_TTL_SECONDS = 3600.0
JOBS_MAX_FINISHED = 100
MAX_UPLOAD_BYTES = 200 * 1024 * 1024
EXTRACT_CACHE_MAX_BYTES = 2 * 1024 * 1024 * 1024  # 2 GB LRU cap
_COVER_MAX_DURATION_S = 90.0

ALLOWED_EXTENSIONS = {".wav", ".mp3", ".m4a", ".flac", ".ogg"}
ALLOWED_FORMATS = {"mp3", "wav", "flac"}
MELODY_TRACKS = ["vocals", "instrumental"]
LRCLIB_SEARCH_URL = "https://lrclib.net/api/search"

ENGINE_DIR = Path(__file__).resolve().parent.parent / "engine" / "ACE-Step-1.5"
LOG_DIR = Path(__file__).resolve().parent.parent / "logs"
CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0

WHISPER_MODEL_SIZE = os.environ.get("ANYSONG_WHISPER_MODEL", "small")
WHISPER_DEVICE = os.environ.get("ANYSONG_WHISPER_DEVICE", "cpu")
WHISPER_COMPUTE_TYPE = os.environ.get(
    "ANYSONG_WHISPER_COMPUTE_TYPE", "float16" if WHISPER_DEVICE == "cuda" else "int8"
)

OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

_whisper_model: object | None = None
_whisper_lock = threading.Lock()
_history_lock = threading.Lock()
_saved_styles_lock = threading.Lock()
_jobs: dict[str, dict] = {}
_jobs_lock = threading.Lock()
_engine_lock = asyncio.Lock()

_http_client: httpx.AsyncClient | None = None
_active_base_proc: subprocess.Popen | None = None


def _get_http_client() -> httpx.AsyncClient:
    if _http_client is None:
        raise RuntimeError("HTTP client is not initialized")
    return _http_client


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global _http_client
    _http_client = httpx.AsyncClient(timeout=60.0)
    try:
        yield
    finally:
        if _active_base_proc is not None:
            await _kill_engine_base_process(_active_base_proc)
        if _http_client is not None:
            await _http_client.aclose()
            _http_client = None


app = FastAPI(title="AnySong", lifespan=lifespan)


def _get_whisper_model():
    """Lazy-import faster_whisper on first /api/transcribe call to keep cold start fast."""
    global _whisper_model
    if _whisper_model is None:
        with _whisper_lock:
            if _whisper_model is None:
                from faster_whisper import WhisperModel
                _whisper_model = WhisperModel(
                    WHISPER_MODEL_SIZE, device=WHISPER_DEVICE, compute_type=WHISPER_COMPUTE_TYPE
                )
    return _whisper_model


def _atomic_write_json(path: Path, data) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _safe_unlink_output(name: str) -> None:
    if not isinstance(name, str) or not name or Path(name).name != name:
        return
    try:
        root = OUTPUT_DIR.resolve()
        target = (OUTPUT_DIR / name).resolve()
        if target.parent == root:
            target.unlink(missing_ok=True)
    except OSError:
        pass


def _read_history() -> list:
    if not HISTORY_PATH.exists():
        return []
    try:
        data = json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (json.JSONDecodeError, OSError):
        return []


def _append_history(entry: dict) -> None:
    with _history_lock:
        history = _read_history()
        history.insert(0, entry)
        evicted = history[HISTORY_MAX_ENTRIES:]
        history = history[:HISTORY_MAX_ENTRIES]
        _atomic_write_json(HISTORY_PATH, history)

        if evicted:
            referenced = {
                fname
                for e in history
                for fname in e.get("files", [e.get("id")])
                if isinstance(fname, str)
            }
            for old_entry in evicted:
                for fname in old_entry.get("files", [old_entry.get("id")]):
                    if isinstance(fname, str) and fname not in referenced:
                        _safe_unlink_output(fname)


def _delete_history_entry(entry_id: str) -> bool:
    with _history_lock:
        history = _read_history()
        entry = next((e for e in history if e.get("id") == entry_id), None)
        if entry is None:
            return False
        remaining = [e for e in history if e.get("id") != entry_id]
        _atomic_write_json(HISTORY_PATH, remaining)

    for name in entry.get("files", [entry_id]):
        _safe_unlink_output(name)
    return True


def _read_saved_styles() -> list:
    if not SAVED_STYLES_PATH.exists():
        return []
    try:
        data = json.loads(SAVED_STYLES_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (json.JSONDecodeError, OSError):
        return []


def _save_style(text: str) -> None:
    text = text.strip()
    if not text:
        return
    with _saved_styles_lock:
        styles = _read_saved_styles()
        styles = [s for s in styles if s.get("text") != text]
        styles.insert(0, {"id": uuid.uuid4().hex, "text": text, "created_at": time.time()})
        styles = styles[:100]
        _atomic_write_json(SAVED_STYLES_PATH, styles)


def _delete_saved_style(style_id: str) -> bool:
    with _saved_styles_lock:
        styles = _read_saved_styles()
        remaining = [s for s in styles if s.get("id") != style_id]
        if len(remaining) == len(styles):
            return False
        _atomic_write_json(SAVED_STYLES_PATH, remaining)
    return True


def _prune_old_jobs() -> None:
    """Called under _jobs_lock to prevent unbounded memory growth."""
    now = time.time()
    stale_ids = [
        jid
        for jid, j in _jobs.items()
        if j.get("status") in ("succeeded", "failed")
        and (now - j.get("updated_at", now)) > JOBS_TTL_SECONDS
    ]
    for jid in stale_ids:
        _jobs.pop(jid, None)

    finished = [
        (jid, j.get("updated_at", 0.0))
        for jid, j in _jobs.items()
        if j.get("status") in ("succeeded", "failed")
    ]
    if len(finished) > JOBS_MAX_FINISHED:
        finished.sort(key=lambda pair: pair[1])
        for jid, _ in finished[: len(finished) - JOBS_MAX_FINISHED]:
            _jobs.pop(jid, None)


def _set_job(job_id: str, **fields) -> None:
    with _jobs_lock:
        if job_id in _jobs:
            _jobs[job_id].update(fields)
            _jobs[job_id]["updated_at"] = time.time()
        _prune_old_jobs()


def _get_job(job_id: str) -> dict | None:
    with _jobs_lock:
        job = _jobs.get(job_id)
        if not job:
            return None
        return {k: v for k, v in job.items() if k != "updated_at"}


@app.get("/api/health")
async def health():
    client = _get_http_client()

    async def _check(url: str):
        try:
            resp = await client.get(f"{url}/health", timeout=1.5)
            resp.raise_for_status()
            return resp.json()
        except httpx.HTTPError as exc:
            return {"status": "unreachable", "error": str(exc)}

    base_running = _active_base_proc is not None and _active_base_proc.poll() is None
    if base_running:
        turbo, base = await asyncio.gather(_check(ENGINE_URL_TURBO), _check(ENGINE_URL_BASE))
    else:
        turbo = await _check(ENGINE_URL_TURBO)
        base = {"status": "on-demand"}
    return {"anysong": "ok", "engine_turbo": turbo, "engine_base": base}


@app.get("/api/history")
async def history():
    return JSONResponse(_read_history())


@app.delete("/api/history/{entry_id}")
async def delete_history_entry(entry_id: str):
    if not _delete_history_entry(entry_id):
        raise HTTPException(status_code=404, detail="Unknown history entry")
    return JSONResponse({"deleted": entry_id})


@app.get("/api/styles")
async def list_saved_styles():
    return JSONResponse(_read_saved_styles())


@app.delete("/api/styles/{style_id}")
async def delete_saved_style(style_id: str):
    if not _delete_saved_style(style_id):
        raise HTTPException(status_code=404, detail="Unknown saved style")
    return JSONResponse({"deleted": style_id})


@app.get("/api/lyrics/search")
async def search_lyrics(title: str = "", artist: str = ""):
    if not title.strip():
        raise HTTPException(status_code=400, detail="title is required")

    params = {"track_name": title.strip()}
    if artist.strip():
        params["artist_name"] = artist.strip()

    client = _get_http_client()
    try:
        resp = await client.get(
            LRCLIB_SEARCH_URL,
            params=params,
            headers={"User-Agent": "AnySong/1.0"},
            timeout=15.0,
        )
        resp.raise_for_status()
        results = resp.json()
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"Lyrics search failed: {exc}")

    candidates = [
        {
            "track_name": r.get("trackName"),
            "artist_name": r.get("artistName"),
            "album_name": r.get("albumName"),
            "duration": r.get("duration"),
            "instrumental": r.get("instrumental", False),
            "lyrics": r.get("plainLyrics") or "",
        }
        for r in results
        if r.get("plainLyrics") or r.get("instrumental")
    ]
    return JSONResponse(candidates[:5])


_GEMINI_STYLE_RE = re.compile(r"=+\s*STYLE\s*=+\s*(.*?)\s*=+\s*END\s*=*", re.DOTALL | re.IGNORECASE)


def _parse_gemini_enhance_response(text: str) -> str:
    style_match = _GEMINI_STYLE_RE.search(text)
    return style_match.group(1).strip() if style_match else ""


def _auto_tag_lyrics_structure(lyrics: str) -> str:
    blocks = [b.strip() for b in re.split(r"\n\s*\n", lyrics.strip()) if b.strip()]
    if not blocks:
        return lyrics

    def normalize(block: str) -> str:
        return re.sub(r"\s+", " ", block.lower()).strip()

    counts = Counter(normalize(b) for b in blocks)
    verse_num = 0
    tagged_blocks = []
    for block in blocks:
        if counts[normalize(block)] >= 2:
            tag = "[Chorus]"
        else:
            verse_num += 1
            tag = f"[Verse {verse_num}]"
        tagged_blocks.append(f"{tag}\n{block}")

    return "[Intro]\n\n" + "\n\n".join(tagged_blocks) + "\n\n[Outro - fade out]"


@app.post("/api/lyrics/auto_tag")
async def lyrics_auto_tag(lyrics: str = Form(...)):
    if not lyrics.strip():
        raise HTTPException(status_code=400, detail="lyrics is required")
    return JSONResponse({"lyrics": _auto_tag_lyrics_structure(lyrics.strip())})


@app.post("/api/gemini/enhance")
async def gemini_enhance(style_prompt: str = Form("")):
    seed = style_prompt.strip()
    idea = (
        f'Ý tưởng/từ khoá của người dùng: "{seed}" (kể cả khi đây là 1 khái niệm không thuộc '
        "thuật ngữ âm nhạc, vd tên game/phim/thương hiệu - hãy dịch nó sang không khí, nhạc cụ, "
        "mood âm nhạc tương ứng)."
        if seed
        else "Người dùng chưa có ý tưởng cụ thể - hãy tự sáng tạo 1 thể loại/không khí bất kỳ, "
        "càng độc đáo càng tốt (đừng chọn thể loại quá phổ biến)."
    )

    prompt = f"""Bạn đang giúp chuẩn bị 1 tham số đầu vào cho 1 model tạo nhạc AI (ACE-Step). Trả lời CHÍNH XÁC theo format sau, không thêm giải thích, không dùng markdown code fence:

===STYLE===
<1 đoạn "music caption" bằng tiếng Anh, 2-4 câu văn liền mạch, mô tả rõ thể loại/nhạc cụ/không khí/tiết tấu, LUÔN gợi ý 1 arc năng lượng theo thời gian (mở nhẹ, build dần, bùng nổ ở chorus/climax - không mô tả 1 trạng thái tĩnh xuyên suốt)>
===END===

{idea}"""

    client = _get_http_client()
    try:
        status_resp = await client.get(f"{GEMINI_SERVICE_URL}/status", timeout=10.0)
        status_resp.raise_for_status()
        gemini_status = status_resp.json()
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=503, detail=f"Không kết nối được gemini_service: {exc}")
    if not gemini_status.get("logged_in"):
        raise HTTPException(
            status_code=409,
            detail="Chưa đăng nhập Gemini trong gemini_service - mở cửa sổ Gemini và đăng nhập Google trước.",
        )

    try:
        resp = await client.post(
            f"{GEMINI_SERVICE_URL}/ask",
            json={"prompt": prompt, "timeout": 120},
            timeout=150.0,
        )
        resp.raise_for_status()
        result = resp.json()
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"Gemini request failed: {exc}")

    if not result.get("ok"):
        raise HTTPException(status_code=502, detail=f"Gemini error: {result.get('error')}")

    new_style = _parse_gemini_enhance_response(result.get("text", ""))
    if not new_style:
        raise HTTPException(status_code=502, detail="Không đọc được format trả lời từ Gemini - thử lại.")

    _save_style(new_style)
    return JSONResponse({"style_prompt": new_style or seed})


async def _stream_upload_to_file(upload: UploadFile, dest_path: str) -> None:
    """Streams UploadFile in 1 MB chunks to disk while enforcing MAX_UPLOAD_BYTES."""
    total = 0
    with open(dest_path, "wb") as out:
        while True:
            chunk = await upload.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_UPLOAD_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail=f"File vượt quá giới hạn {MAX_UPLOAD_BYTES // (1024 * 1024)} MB",
                )
            out.write(chunk)


@app.post("/api/transcribe")
async def transcribe(song: UploadFile, language: str = Form("")):
    ext = Path(song.filename or "").suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file type '{ext}'. Allowed: {sorted(ALLOWED_EXTENSIONS)}",
        )

    tmp_dir = tempfile.mkdtemp(prefix="anysong_asr_")
    tmp_path = os.path.join(tmp_dir, f"audio{ext}")
    try:
        await _stream_upload_to_file(song, tmp_path)

        def _run_transcribe():
            model = _get_whisper_model()
            segments, info = model.transcribe(
                tmp_path,
                language=language or None,
                vad_filter=True,
            )
            text = " ".join(segment.text.strip() for segment in segments).strip()
            return text, info.language

        try:
            lyrics_text, detected_language = await asyncio.to_thread(_run_transcribe)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Transcription failed: {exc}")
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    return JSONResponse({"lyrics": lyrics_text, "detected_language": detected_language})


# --- Engine call helpers -----------------------------------------------------

def _engine_api_cmd(port: int) -> list[str]:
    direct_exe = ENGINE_DIR / ".venv" / "Scripts" / "acestep-api.exe"
    if direct_exe.is_file():
        return [str(direct_exe), "--host", "127.0.0.1", "--port", str(port)]
    return ["uv", "run", "acestep-api", "--host", "127.0.0.1", "--port", str(port)]


def _kill_port_listener_win32(port: int) -> None:
    """Finds any TCP LISTENING process on `port` via fast netstat (no PowerShell/WMI) and kills its tree."""
    res = subprocess.run(
        ["netstat", "-ano", "-p", "TCP"],
        capture_output=True, text=True, timeout=10, creationflags=CREATE_NO_WINDOW,
    )
    suffix = f":{port}"
    pids: set[str] = set()
    for line in res.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[0] == "TCP" and parts[3] == "LISTENING" and parts[1].endswith(suffix):
            pid = parts[4]
            if pid.isdigit() and pid != "0":
                pids.add(pid)
    for pid in pids:
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", pid],
            creationflags=CREATE_NO_WINDOW,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=10,
        )


async def _is_engine_healthy(client: httpx.AsyncClient, engine_url: str) -> bool:
    try:
        resp = await client.get(f"{engine_url}/health", timeout=1.5)
        return resp.status_code == 200
    except httpx.HTTPError:
        return False


async def _ensure_engine_base_running(client: httpx.AsyncClient) -> subprocess.Popen:
    last_exc: Exception | None = None
    for _attempt in range(2):
        try:
            return await _spawn_engine_base_once(client)
        except Exception as exc:
            last_exc = exc
    raise last_exc


async def _spawn_engine_base_once(client: httpx.AsyncClient) -> subprocess.Popen:
    global _active_base_proc
    if sys.platform == "win32":
        await asyncio.to_thread(_kill_port_listener_win32, 8002)
        for _ in range(10):
            if not await _is_engine_healthy(client, ENGINE_URL_BASE):
                break
            await asyncio.sleep(0.25)

    LOG_DIR.mkdir(exist_ok=True)
    log_handle = open(LOG_DIR / "engine_base.log", "w", encoding="utf-8", errors="replace")
    proc = subprocess.Popen(
        _engine_api_cmd(8002),
        cwd=str(ENGINE_DIR),
        env={**os.environ, "ACESTEP_CONFIG_PATH": "acestep-v15-base", "ACESTEP_INIT_LLM": "false"},
        creationflags=CREATE_NO_WINDOW,
        stdout=log_handle,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
    )
    log_handle.close()
    _active_base_proc = proc

    deadline = time.monotonic() + 120.0
    while time.monotonic() < deadline:
        if await _is_engine_healthy(client, ENGINE_URL_BASE):
            await asyncio.sleep(0.75)
            if await _is_engine_healthy(client, ENGINE_URL_BASE):
                return proc
            await _kill_engine_base_process(proc)
            raise RuntimeError(
                "engine_base passed its health check but then went unreachable - check logs/engine_base.log"
            )
        if proc.poll() is not None:
            if _active_base_proc is proc:
                _active_base_proc = None
            raise RuntimeError(
                f"engine_base exited during startup (code {proc.returncode}) - check logs/engine_base.log"
            )
        await asyncio.sleep(0.5)
    await _kill_engine_base_process(proc)
    raise RuntimeError("engine_base did not become healthy within 120s - check logs/engine_base.log")


async def _kill_engine_base_process(proc: subprocess.Popen | None) -> None:
    global _active_base_proc
    if proc is None:
        return
    if _active_base_proc is proc:
        _active_base_proc = None
    try:
        if sys.platform == "win32":
            await asyncio.to_thread(
                subprocess.run,
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                creationflags=CREATE_NO_WINDOW,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        else:
            proc.terminate()
    except Exception:
        pass


def _friendly_engine_connection_error(engine_url: str, exc: httpx.HTTPError) -> RuntimeError:
    engine_name = (
        "engine_base (port 8002)"
        if ":8002" in engine_url
        else "engine_turbo (port 8001)"
        if ":8001" in engine_url
        else engine_url
    )
    log_hint = (
        "logs/engine_base.log"
        if ":8002" in engine_url
        else "logs/engine_turbo.log"
        if ":8001" in engine_url
        else "logs/*.log"
    )
    return RuntimeError(
        f"Mất kết nối tới {engine_name} ({exc}) - engine có thể đã crash hoặc app đã bị đóng. Kiểm tra {log_hint}."
    )


async def _submit_engine_job(
    client: httpx.AsyncClient,
    engine_url: str,
    data: dict,
    file_field: str | None = None,
    filename: str = "",
    file_bytes: bytes = b"",
    content_type: str = "",
) -> str:
    files = (
        {file_field: (filename, file_bytes, content_type or "application/octet-stream")}
        if file_field
        else None
    )
    try:
        resp = await client.post(f"{engine_url}/release_task", data=data, files=files, timeout=60.0)
    except httpx.HTTPError as exc:
        raise _friendly_engine_connection_error(engine_url, exc) from exc
    resp.raise_for_status()
    payload = resp.json()
    if payload.get("code") != 200:
        raise RuntimeError(f"ACE-Step engine rejected job: {payload.get('error')}")
    return payload["data"]["task_id"]


async def _poll_engine_job(
    client: httpx.AsyncClient, engine_url: str, task_id: str, on_progress
) -> dict:
    deadline = time.monotonic() + GENERATION_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        try:
            query_resp = await client.post(
                f"{engine_url}/query_result", json={"task_id_list": [task_id]}, timeout=30.0
            )
        except httpx.HTTPError as exc:
            raise _friendly_engine_connection_error(engine_url, exc) from exc
        query_resp.raise_for_status()
        entries = query_resp.json().get("data") or []
        if not entries:
            raise RuntimeError("ACE-Step engine returned no task status")
        entry = entries[0]
        status = entry.get("status")
        if status == 1:
            return entry
        if status == 2:
            progress_text = (entry.get("progress_text") or "").strip()
            if progress_text:
                error_detail = progress_text.rsplit("|", 1)[-1].strip()
            else:
                raw_result = entry.get("result")
                error_detail = raw_result
                try:
                    parsed = json.loads(raw_result or "[]")
                    item = parsed[0] if parsed else {}
                    error_detail = item.get("error") or item.get("status_message") or raw_result
                except (json.JSONDecodeError, IndexError, TypeError, AttributeError):
                    pass
            raise RuntimeError(f"Generation failed: {error_detail}")
        try:
            parsed = json.loads(entry.get("result") or "[]")
            item = parsed[0] if parsed else {}
            on_progress(item.get("progress", 0.0), item.get("stage", ""))
        except (json.JSONDecodeError, IndexError, TypeError):
            pass
        await asyncio.sleep(POLL_INTERVAL_SECONDS)
    raise RuntimeError("Generation timed out")


async def _download_engine_audio(client: httpx.AsyncClient, engine_url: str, file_path: str) -> bytes:
    audio_url = (
        f"{engine_url}{file_path}"
        if file_path.startswith("/v1/audio")
        else f"{engine_url}/v1/audio?path={file_path}"
    )
    try:
        resp = await client.get(audio_url, timeout=120.0)
    except httpx.HTTPError as exc:
        raise _friendly_engine_connection_error(engine_url, exc) from exc
    resp.raise_for_status()
    return resp.content


def _extract_cache_path(song_hash: str, track: str) -> Path:
    return EXTRACT_CACHE_DIR / f"{song_hash}_{track}.wav"


def _get_cached_extract(song_hash: str, track: str) -> bytes | None:
    path = _extract_cache_path(song_hash, track)
    if not path.exists():
        return None
    try:
        os.utime(path, None)  # touch mtime for LRU
    except OSError:
        pass
    return path.read_bytes()


def _enforce_extract_cache_limit() -> None:
    if not EXTRACT_CACHE_DIR.exists():
        return
    entries: list[tuple[float, int, Path]] = []
    total = 0
    for p in EXTRACT_CACHE_DIR.glob("*.wav"):
        try:
            st = p.stat()
            entries.append((st.st_mtime, st.st_size, p))
            total += st.st_size
        except OSError:
            pass
    if total <= EXTRACT_CACHE_MAX_BYTES:
        return
    entries.sort(key=lambda item: item[0])
    for _mtime, size, p in entries:
        if total <= EXTRACT_CACHE_MAX_BYTES:
            break
        try:
            p.unlink(missing_ok=True)
            total -= size
        except OSError:
            pass


def _save_extract_cache(song_hash: str, track: str, extracted_bytes: bytes) -> None:
    EXTRACT_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    target = _extract_cache_path(song_hash, track)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_bytes(extracted_bytes)
    os.replace(tmp, target)
    _enforce_extract_cache_limit()


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


async def _extract_tracks(
    client: httpx.AsyncClient,
    song_path: str,
    filename: str,
    content_type: str,
    target_track: str,
    extract_both: bool,
    on_stage,
) -> tuple[bytes, bytes | None, bytes | None, subprocess.Popen | None]:
    """Extracts the requested track (and optionally its counterpart for debug) with LRU disk cache.

    Returns (selected_bytes, vocal_bytes, instrumental_bytes, base_proc).
    """
    song_hash = await asyncio.to_thread(_sha256_file, song_path)
    want_vocal = extract_both or target_track == "vocals"
    want_instrumental = extract_both or target_track == "instrumental"

    vocal_bytes = _get_cached_extract(song_hash, "vocals") if want_vocal else None
    instrumental_bytes = _get_cached_extract(song_hash, "instrumental") if want_instrumental else None

    need_vocal = want_vocal and vocal_bytes is None
    need_instrumental = want_instrumental and instrumental_bytes is None
    if not need_vocal and not need_instrumental:
        on_stage("Dùng lại track đã tách trước đó (cache)...")
        selected = vocal_bytes if target_track == "vocals" else instrumental_bytes
        assert selected is not None
        return selected, vocal_bytes, instrumental_bytes, None

    song_bytes = await asyncio.to_thread(Path(song_path).read_bytes)

    async def _extract_one(track: str) -> bytes:
        on_stage(f"Đang tách track '{track}' từ bài gốc (chất lượng cao)...")
        extract_data = {
            "task_type": "extract",
            "track_name": track,
            "prompt": track,
            "audio_format": "wav",
            "inference_steps": 64,
            "use_adg": True,
            "guidance_scale": 7.0,
        }
        task_id = await _submit_engine_job(
            client, ENGINE_URL_BASE, extract_data, "src_audio", filename, song_bytes, content_type
        )
        result = await _poll_engine_job(
            client,
            ENGINE_URL_BASE,
            task_id,
            lambda _p, stage: on_stage(f"Đang tách track '{track}'... {stage}"),
        )
        first = json.loads(result["result"])[0]
        data = await _download_engine_audio(client, ENGINE_URL_BASE, first["file"])
        await asyncio.to_thread(_save_extract_cache, song_hash, track, data)
        return data

    last_exc: Exception | None = None
    for _attempt in range(2):
        base_proc = await _ensure_engine_base_running(client)
        try:
            if need_vocal and vocal_bytes is None:
                vocal_bytes = await _extract_one("vocals")
            if need_instrumental and instrumental_bytes is None:
                instrumental_bytes = await _extract_one("instrumental")
            selected = vocal_bytes if target_track == "vocals" else instrumental_bytes
            assert selected is not None
            return selected, vocal_bytes, instrumental_bytes, base_proc
        except RuntimeError as exc:
            last_exc = exc
            await _kill_engine_base_process(base_proc)
            if "Mất kết nối" not in str(exc):
                raise
    raise last_exc


# --- Audio helpers (ffmpeg/ffprobe/librosa) ---------------------------------

async def _get_audio_duration(path: str) -> float:
    proc = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", path,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe failed: {stderr.decode(errors='replace')}")
    return float(stdout.decode().strip())


async def _mix_audio(vocal_path: str, instrumental_path: str, out_path: str) -> None:
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-y",
        "-i", vocal_path, "-i", instrumental_path,
        "-filter_complex", "[0:a]volume=1.0[v];[1:a]volume=0.85[i];[v][i]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.95",
        out_path,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    _stdout, stderr = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg mix failed: {stderr.decode(errors='replace')}")


def _build_instrumental_structure_lyrics(duration: float) -> str:
    if duration < 30:
        return "[Intro]\n\n[Climax - powerful]"
    if duration < 90:
        return "[Intro]\n\n[Build - rising energy]\n\n[Climax - powerful]\n\n[Outro - fade out]"
    return (
        "[Intro - ambient]\n\n[Build - rising energy]\n\n[Climax - powerful]\n\n"
        "[Breakdown]\n\n[Climax - powerful]\n\n[Outro - fade out]"
    )


def _detect_bpm_sync(path: str) -> float | None:
    import librosa

    try:
        y, sr = librosa.load(path, sr=22050, mono=True, duration=60.0)
        tempo, _ = librosa.beat.beat_track(y=y, sr=sr)
        bpm = float(tempo.item() if hasattr(tempo, "item") else tempo)
        return bpm if 30.0 <= bpm <= 300.0 else None
    except Exception:
        return None


# --- Shared variation saving & job runners -----------------------------------

def _check_cover_duration(duration_s: float) -> str | None:
    if duration_s <= _COVER_MAX_DURATION_S:
        return None
    return (
        f"Bài dài {duration_s:.0f}s vượt quá giới hạn an toàn ({_COVER_MAX_DURATION_S:.0f}s) "
        f"của cover mode trên GPU này. Hãy dùng 'Giữ nguyên melody gốc' (Tách+Mix hoặc Complete AI) cho bài dài."
    )


async def _download_variations(
    client: httpx.AsyncClient, engine_url: str, results: list, audio_format: str
) -> list[dict]:
    variations = []
    for item in results:
        audio_bytes = await _download_engine_audio(client, engine_url, item["file"])
        out_name = f"{uuid.uuid4().hex}.{audio_format}"
        await asyncio.to_thread((OUTPUT_DIR / out_name).write_bytes, audio_bytes)
        variations.append({"audio_url": f"/outputs/{out_name}", "seed_value": item.get("seed_value")})
    return variations


async def _run_simple_cover_job(
    job_id: str, song_path: str, filename: str, content_type: str, p: dict
) -> None:
    duration_s = await _get_audio_duration(song_path)
    duration_error = _check_cover_duration(duration_s)
    if duration_error:
        raise RuntimeError(duration_error)

    request_data = {
        "task_type": "cover",
        "prompt": p["style_prompt"],
        "lyrics": p["lyrics_payload"],
        "vocal_language": p["vocal_language"],
        "audio_cover_strength": p["cover_strength"],
        "audio_format": p["audio_format"],
        "shift": 3.0,
        "inference_steps": p["inference_steps"],
        "batch_size": p["num_variations"],
    }
    if p["bpm"] is not None:
        request_data["bpm"] = p["bpm"]

    song_bytes = await asyncio.to_thread(Path(song_path).read_bytes)
    client = _get_http_client()
    async with _engine_lock:
        task_id = await _submit_engine_job(
            client, ENGINE_URL_TURBO, request_data, "src_audio", filename, song_bytes, content_type
        )
        del song_bytes
        result_entry = await _poll_engine_job(
            client,
            ENGINE_URL_TURBO,
            task_id,
            lambda progress, stage: _set_job(job_id, progress=progress, stage=stage or "Đang tạo nhạc..."),
        )
        results = json.loads(result_entry["result"])
        variations = await _download_variations(client, ENGINE_URL_TURBO, results, p["audio_format"])

    first = results[0]
    response_payload = {
        "audio_url": variations[0]["audio_url"],
        "variations": variations,
        "metas": first.get("metas"),
        "prompt": first.get("prompt"),
        "seed_value": first.get("seed_value"),
        "dit_model": first.get("dit_model"),
        "mode": "cover",
    }
    _append_history(
        {
            "id": Path(variations[0]["audio_url"]).name,
            "audio_url": variations[0]["audio_url"],
            "files": [Path(v["audio_url"]).name for v in variations],
            "source_filename": filename,
            "style_prompt": p["style_prompt"],
            "lyrics_preview": p["lyrics_payload"][:200],
            "mode": "cover",
            "created_at": time.time(),
        }
    )
    _set_job(job_id, status="succeeded", progress=1.0, stage="Xong!", result=response_payload)


async def _run_melody_lock_job(
    job_id: str, song_path: str, tmp_dir: str, filename: str, content_type: str, p: dict
) -> None:
    track = p["melody_track"]
    bpm_detect_task = asyncio.create_task(asyncio.to_thread(_detect_bpm_sync, song_path))
    client = _get_http_client()

    async with _engine_lock:
        base_proc = None
        try:
            selected_bytes, vocal_bytes, instrumental_bytes, base_proc = await _extract_tracks(
                client,
                song_path,
                filename,
                content_type,
                track,
                p["extract_both_tracks"],
                lambda stage: _set_job(job_id, progress=0.1, stage=stage),
            )
        finally:
            await _kill_engine_base_process(base_proc)

        preserved_path = os.path.join(tmp_dir, f"extract_{track}.wav")
        await asyncio.to_thread(Path(preserved_path).write_bytes, selected_bytes)
        vocal_duration = await _get_audio_duration(preserved_path)

        detected_bpm = await bpm_detect_task
        bpm_to_use = p["bpm"] if p["bpm"] is not None else detected_bpm
        bpm_label = f"~{round(bpm_to_use)} BPM" if bpm_to_use else "BPM tự do"
        _set_job(job_id, progress=0.3, stage=f"Đang sinh nhạc nền mới (Turbo, {bpm_label})...")

        instrumental_data = {
            "task_type": "text2music",
            "prompt": p["style_prompt"],
            "lyrics": _build_instrumental_structure_lyrics(vocal_duration),
            "vocal_language": p["vocal_language"],
            "audio_format": "wav",
            "duration": max(10.0, min(600.0, vocal_duration)),
            "shift": 3.0,
            "thinking": False,
            "inference_steps": p["inference_steps"],
            "batch_size": p["num_variations"],
        }
        if bpm_to_use is not None:
            instrumental_data["bpm"] = round(bpm_to_use)
        instrumental_task_id = await _submit_engine_job(client, ENGINE_URL_TURBO, instrumental_data)

        instrumental_result = await _poll_engine_job(
            client,
            ENGINE_URL_TURBO,
            instrumental_task_id,
            lambda progress, stage: _set_job(
                job_id, progress=0.3 + progress * 0.5, stage=f"Đang sinh nhạc nền mới... {stage}"
            ),
        )
        instrumental_results = json.loads(instrumental_result["result"])

        instrumental_paths = []
        for idx, item in enumerate(instrumental_results):
            instrumental_bytes_gen = await _download_engine_audio(client, ENGINE_URL_TURBO, item["file"])
            path_i = os.path.join(tmp_dir, f"instrumental_{idx}.wav")
            await asyncio.to_thread(Path(path_i).write_bytes, instrumental_bytes_gen)
            instrumental_paths.append(path_i)

    job_uid = uuid.uuid4().hex
    debug_files: list[str] = []
    vocal_debug_name: str | None = None
    instrumental_extract_debug_name: str | None = None

    if vocal_bytes is not None:
        vocal_debug_name = f"{job_uid}_vocal.wav"
        await asyncio.to_thread((OUTPUT_DIR / vocal_debug_name).write_bytes, vocal_bytes)
        debug_files.append(vocal_debug_name)
    if instrumental_bytes is not None:
        instrumental_extract_debug_name = f"{job_uid}_extract_instrumental.wav"
        await asyncio.to_thread((OUTPUT_DIR / instrumental_extract_debug_name).write_bytes, instrumental_bytes)
        debug_files.append(instrumental_extract_debug_name)

    instrumental_debug_name = f"{job_uid}_instrumental.wav"
    await asyncio.to_thread(shutil.copy, instrumental_paths[0], OUTPUT_DIR / instrumental_debug_name)
    debug_files.append(instrumental_debug_name)

    _set_job(job_id, progress=0.8, stage="Đang mix track gốc với nhạc nền mới...")
    variations = []
    for idx, instrumental_path in enumerate(instrumental_paths):
        out_name = f"{job_uid}_{idx}.{p['audio_format']}"
        await _mix_audio(preserved_path, instrumental_path, str(OUTPUT_DIR / out_name))
        variations.append(
            {"audio_url": f"/outputs/{out_name}", "seed_value": instrumental_results[idx].get("seed_value")}
        )

    instrumental_first = instrumental_results[0]
    response_payload = {
        "audio_url": variations[0]["audio_url"],
        "variations": variations,
        "vocal_track_url": f"/outputs/{vocal_debug_name}" if vocal_debug_name else None,
        "instrumental_extract_url": (
            f"/outputs/{instrumental_extract_debug_name}" if instrumental_extract_debug_name else None
        ),
        "instrumental_track_url": f"/outputs/{instrumental_debug_name}",
        "metas": instrumental_first.get("metas"),
        "prompt": p["style_prompt"],
        "seed_value": instrumental_first.get("seed_value"),
        "dit_model": instrumental_first.get("dit_model"),
        "mode": "melody_lock",
        "melody_track": track,
    }
    _append_history(
        {
            "id": Path(variations[0]["audio_url"]).name,
            "audio_url": variations[0]["audio_url"],
            "files": [Path(v["audio_url"]).name for v in variations] + debug_files,
            "source_filename": filename,
            "style_prompt": p["style_prompt"],
            "lyrics_preview": p["lyrics_payload"][:200],
            "mode": "melody_lock",
            "melody_track": track,
            "created_at": time.time(),
        }
    )
    _set_job(job_id, status="succeeded", progress=1.0, stage="Xong!", result=response_payload)


async def _run_melody_complete_job(
    job_id: str, song_path: str, filename: str, content_type: str, p: dict
) -> None:
    track = p["melody_track"]
    client = _get_http_client()

    async with _engine_lock:
        base_proc = None
        try:
            extracted_bytes, vocal_bytes, instrumental_bytes, base_proc = await _extract_tracks(
                client,
                song_path,
                filename,
                content_type,
                track,
                p["extract_both_tracks"],
                lambda stage: _set_job(job_id, progress=0.1, stage=stage),
            )

            # Fix: when extract hits disk cache, base_proc is None so ensure engine_base is up before Complete!
            if base_proc is None:
                _set_job(job_id, progress=0.2, stage="Đang khởi động engine Base cho Complete AI...")
                base_proc = await _ensure_engine_base_running(client)

            if track == "vocals":
                track_classes = [
                    "backing_vocals", "guitar", "bass", "drums", "keyboard",
                    "synth", "strings", "brass", "woodwinds", "percussion", "fx",
                ]
            else:
                track_classes = ["vocals", "backing_vocals"]

            _set_job(job_id, progress=0.25, stage="Đang tạo lại toàn bộ bài hát bám theo giai điệu...")
            complete_data = {
                "task_type": "complete",
                "prompt": p["style_prompt"],
                "lyrics": p["lyrics_payload"],
                "vocal_language": p["vocal_language"],
                "audio_format": p["audio_format"],
                "shift": 3.0,
                "inference_steps": 64,
                "use_adg": True,
                "guidance_scale": 7.0,
                "batch_size": p["num_variations"],
                "track_classes": track_classes,
            }

            async def _do_complete() -> list:
                task_id = await _submit_engine_job(
                    client, ENGINE_URL_BASE, complete_data, "src_audio", "vocal.wav", extracted_bytes, "audio/wav"
                )
                result = await _poll_engine_job(
                    client,
                    ENGINE_URL_BASE,
                    task_id,
                    lambda progress, stage: _set_job(
                        job_id, progress=0.25 + progress * 0.7, stage=f"Đang tạo lại toàn bộ bài hát... {stage}"
                    ),
                )
                return json.loads(result["result"])

            try:
                complete_results = await _do_complete()
            except RuntimeError as exc:
                if "Mất kết nối" not in str(exc):
                    raise
                await _kill_engine_base_process(base_proc)
                base_proc = await _ensure_engine_base_running(client)
                complete_results = await _do_complete()

            variations = await _download_variations(client, ENGINE_URL_BASE, complete_results, p["audio_format"])
        finally:
            await _kill_engine_base_process(base_proc)

    job_uid = uuid.uuid4().hex
    debug_files: list[str] = []
    vocal_debug_name: str | None = None
    instrumental_extract_debug_name: str | None = None

    if vocal_bytes is not None:
        vocal_debug_name = f"{job_uid}_vocal.wav"
        await asyncio.to_thread((OUTPUT_DIR / vocal_debug_name).write_bytes, vocal_bytes)
        debug_files.append(vocal_debug_name)
    if instrumental_bytes is not None:
        instrumental_extract_debug_name = f"{job_uid}_extract_instrumental.wav"
        await asyncio.to_thread((OUTPUT_DIR / instrumental_extract_debug_name).write_bytes, instrumental_bytes)
        debug_files.append(instrumental_extract_debug_name)

    first = complete_results[0]
    response_payload = {
        "audio_url": variations[0]["audio_url"],
        "variations": variations,
        "vocal_track_url": f"/outputs/{vocal_debug_name}" if vocal_debug_name else None,
        "instrumental_extract_url": (
            f"/outputs/{instrumental_extract_debug_name}" if instrumental_extract_debug_name else None
        ),
        "metas": first.get("metas"),
        "prompt": first.get("prompt"),
        "seed_value": first.get("seed_value"),
        "dit_model": first.get("dit_model"),
        "mode": "melody_complete",
        "melody_track": track,
    }
    _append_history(
        {
            "id": Path(variations[0]["audio_url"]).name,
            "audio_url": variations[0]["audio_url"],
            "files": [Path(v["audio_url"]).name for v in variations] + debug_files,
            "source_filename": filename,
            "style_prompt": p["style_prompt"],
            "lyrics_preview": p["lyrics_payload"][:200],
            "mode": "melody_complete",
            "melody_track": track,
            "created_at": time.time(),
        }
    )
    _set_job(job_id, status="succeeded", progress=1.0, stage="Xong!", result=response_payload)


async def _run_text2music_job(job_id: str, p: dict) -> None:
    lyrics_payload = p["lyrics_payload"] or _build_instrumental_structure_lyrics(p["duration"])
    request_data = {
        "task_type": "text2music",
        "prompt": p["style_prompt"],
        "lyrics": lyrics_payload,
        "vocal_language": p["vocal_language"],
        "audio_format": p["audio_format"],
        "duration": p["duration"],
        "shift": 3.0,
        "thinking": False,
        "inference_steps": p["inference_steps"],
        "batch_size": p["num_variations"],
    }
    if p["bpm"] is not None:
        request_data["bpm"] = p["bpm"]

    client = _get_http_client()
    async with _engine_lock:
        task_id = await _submit_engine_job(client, ENGINE_URL_TURBO, request_data)
        result_entry = await _poll_engine_job(
            client,
            ENGINE_URL_TURBO,
            task_id,
            lambda progress, stage: _set_job(job_id, progress=progress, stage=stage or "Đang tạo nhạc..."),
        )
        results = json.loads(result_entry["result"])
        variations = await _download_variations(client, ENGINE_URL_TURBO, results, p["audio_format"])

    first = results[0]
    response_payload = {
        "audio_url": variations[0]["audio_url"],
        "variations": variations,
        "metas": first.get("metas"),
        "prompt": first.get("prompt"),
        "seed_value": first.get("seed_value"),
        "dit_model": first.get("dit_model"),
        "mode": "create",
    }
    _append_history(
        {
            "id": Path(variations[0]["audio_url"]).name,
            "audio_url": variations[0]["audio_url"],
            "files": [Path(v["audio_url"]).name for v in variations],
            "source_filename": None,
            "style_prompt": p["style_prompt"],
            "lyrics_preview": lyrics_payload[:200],
            "mode": "create",
            "created_at": time.time(),
        }
    )
    _set_job(job_id, status="succeeded", progress=1.0, stage="Xong!", result=response_payload)


async def _run_create_job(job_id: str, p: dict) -> None:
    try:
        await _run_text2music_job(job_id, p)
    except Exception as exc:
        _set_job(job_id, status="failed", error=str(exc))


async def _run_job(
    job_id: str, song_path: str, tmp_dir: str, filename: str, content_type: str, p: dict
) -> None:
    try:
        if p["melody_lock"] and p["melody_method"] == "complete":
            await _run_melody_complete_job(job_id, song_path, filename, content_type, p)
        elif p["melody_lock"]:
            await _run_melody_lock_job(job_id, song_path, tmp_dir, filename, content_type, p)
        else:
            await _run_simple_cover_job(job_id, song_path, filename, content_type, p)
    except Exception as exc:
        _set_job(job_id, status="failed", error=str(exc))
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _validate_common_params(
    style_prompt: str,
    inference_steps: int,
    num_variations: int,
    audio_format: str,
    bpm: str,
) -> int | None:
    if not style_prompt.strip():
        raise HTTPException(status_code=400, detail="style_prompt is required")
    if not 1 <= inference_steps <= 30:
        raise HTTPException(status_code=400, detail="inference_steps must be between 1 and 30")
    if not 1 <= num_variations <= 4:
        raise HTTPException(status_code=400, detail="num_variations must be between 1 and 4")
    if audio_format not in ALLOWED_FORMATS:
        raise HTTPException(
            status_code=400, detail=f"audio_format must be one of {sorted(ALLOWED_FORMATS)}"
        )

    bpm_value = None
    if bpm.strip():
        try:
            bpm_value = int(float(bpm))
        except ValueError:
            raise HTTPException(status_code=400, detail="bpm must be a number")
        if not 30 <= bpm_value <= 300:
            raise HTTPException(status_code=400, detail="bpm must be between 30 and 300")
    return bpm_value


@app.get("/api/generate/status/{job_id}")
async def generate_status(job_id: str):
    job = _get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Unknown job_id")
    return JSONResponse(job)


@app.post("/api/generate")
async def generate(
    song: UploadFile,
    style_prompt: str = Form(...),
    lyrics: str = Form(""),
    vocal_language: str = Form("vi"),
    cover_strength: float = Form(0.7),
    bpm: str = Form(""),
    inference_steps: int = Form(8),
    audio_format: str = Form("mp3"),
    melody_lock: bool = Form(False),
    melody_track: str = Form("vocals"),
    melody_method: str = Form("mix"),
    num_variations: int = Form(1),
    extract_both_tracks: bool = Form(False),
):
    ext = Path(song.filename or "").suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file type '{ext}'. Allowed: {sorted(ALLOWED_EXTENSIONS)}",
        )
    if not 0.0 <= cover_strength <= 1.0:
        raise HTTPException(status_code=400, detail="cover_strength must be between 0.0 and 1.0")
    if melody_track not in MELODY_TRACKS:
        raise HTTPException(status_code=400, detail=f"melody_track must be one of {MELODY_TRACKS}")
    if melody_method not in ("mix", "complete"):
        raise HTTPException(status_code=400, detail="melody_method must be 'mix' or 'complete'")

    bpm_value = _validate_common_params(
        style_prompt, inference_steps, num_variations, audio_format, bpm
    )

    tmp_dir = tempfile.mkdtemp(prefix="anysong_")
    song_path = os.path.join(tmp_dir, f"original{ext}")
    try:
        await _stream_upload_to_file(song, song_path)
    except Exception:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise

    params = {
        "style_prompt": style_prompt,
        "lyrics_payload": lyrics.strip() or "[Instrumental]",
        "vocal_language": vocal_language,
        "cover_strength": cover_strength,
        "bpm": bpm_value,
        "inference_steps": inference_steps,
        "audio_format": audio_format,
        "melody_lock": melody_lock,
        "melody_track": melody_track,
        "melody_method": melody_method,
        "num_variations": num_variations,
        "extract_both_tracks": extract_both_tracks,
    }

    job_id = uuid.uuid4().hex
    with _jobs_lock:
        _jobs[job_id] = {
            "status": "running",
            "progress": 0.0,
            "stage": "Đang gửi job...",
            "result": None,
            "error": None,
            "updated_at": time.time(),
        }

    asyncio.create_task(
        _run_job(job_id, song_path, tmp_dir, song.filename or f"song{ext}", song.content_type or "", params)
    )
    return JSONResponse({"job_id": job_id})


@app.post("/api/generate/create")
async def generate_create(
    style_prompt: str = Form(...),
    lyrics: str = Form(""),
    vocal_language: str = Form("vi"),
    bpm: str = Form(""),
    inference_steps: int = Form(8),
    audio_format: str = Form("mp3"),
    num_variations: int = Form(1),
    duration: float = Form(120.0),
):
    if not 10.0 <= duration <= 300.0:
        raise HTTPException(status_code=400, detail="duration must be between 10 and 300 seconds")

    bpm_value = _validate_common_params(
        style_prompt, inference_steps, num_variations, audio_format, bpm
    )

    params = {
        "style_prompt": style_prompt,
        "lyrics_payload": lyrics.strip(),
        "vocal_language": vocal_language,
        "bpm": bpm_value,
        "inference_steps": inference_steps,
        "audio_format": audio_format,
        "num_variations": num_variations,
        "duration": duration,
    }

    job_id = uuid.uuid4().hex
    with _jobs_lock:
        _jobs[job_id] = {
            "status": "running",
            "progress": 0.0,
            "stage": "Đang gửi job...",
            "result": None,
            "error": None,
            "updated_at": time.time(),
        }

    asyncio.create_task(_run_create_job(job_id, params))
    return JSONResponse({"job_id": job_id})


app.mount("/outputs", StaticFiles(directory=str(OUTPUT_DIR)), name="outputs")
app.mount(
    "/",
    StaticFiles(directory=str(Path(__file__).resolve().parent.parent / "frontend"), html=True),
    name="frontend",
)
