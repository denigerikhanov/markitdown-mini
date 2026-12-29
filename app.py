import asyncio
import io
import ipaddress
import os
import re
import socket
import subprocess
import tempfile
import time
import zipfile
from collections import defaultdict, deque
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

import requests
import uvicorn
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from markitdown import (
    FileConversionException,
    MarkItDown,
    StreamInfo,
    UnsupportedFormatException,
)
from pydantic import BaseModel

BASE_DIR = Path(__file__).resolve().parent
CHUNK_SIZE = 4 * 1024 * 1024  # 4 MB streaming chunks

# Configurable limits via env vars (0 = unlimited for local use; public defaults protect free servers).
MAX_FILE_MB = int(os.getenv("MAX_FILE_MB", "25"))
MAX_FILE_BYTES = MAX_FILE_MB * 1024 * 1024 if MAX_FILE_MB > 0 else 0
MAX_REPO_ZIP_MB = int(os.getenv("MAX_REPO_ZIP_MB", "30"))
MAX_REPO_ZIP_BYTES = MAX_REPO_ZIP_MB * 1024 * 1024 if MAX_REPO_ZIP_MB > 0 else 0
MAX_AUDIO_SECONDS = int(os.getenv("MAX_AUDIO_SECONDS", "600"))  # 10 min default
RATE_LIMIT_PER_MIN = int(os.getenv("RATE_LIMIT_PER_MIN", "10"))
MAX_CONCURRENT_JOBS = max(1, int(os.getenv("MAX_CONCURRENT_JOBS", "2")))
ALLOW_PRIVATE_URLS = os.getenv("ALLOW_PRIVATE_URLS", "0") == "1"
ENABLE_WHISPER = os.getenv("ENABLE_WHISPER", "1") == "1"
WHISPER_DEFAULT_MODEL = os.getenv("WHISPER_DEFAULT_MODEL", "small")
ALLOWED_WHISPER_MODELS = {
    m.strip()
    for m in os.getenv("ALLOWED_WHISPER_MODELS", "tiny,base,small,medium").split(",")
    if m.strip()
}

VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".mpeg", ".mpg", ".flv", ".wmv"}
AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".ogg", ".flac", ".aac", ".opus", ".wma"}
MEDIA_EXTS = VIDEO_EXTS | AUDIO_EXTS

GITHUB_SKIP_DIRS = {
    ".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build",
    ".next", ".nuxt", "target", "vendor", ".idea", ".vscode", ".pytest_cache", ".mypy_cache",
}
GITHUB_SKIP_FILES = {
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "uv.lock", "poetry.lock",
    "Cargo.lock", "composer.lock", "Gemfile.lock", ".DS_Store",
}
GITHUB_DOC_EXTS = {".pdf", ".docx", ".pptx", ".xlsx", ".xls", ".epub"}
GITHUB_BINARY_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".tiff", ".svg",
    ".mp3", ".wav", ".ogg", ".flac", ".mp4", ".mov", ".avi", ".mkv", ".webm",
    ".woff", ".woff2", ".ttf", ".otf", ".eot",
    ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".rar",
    ".exe", ".dll", ".so", ".dylib", ".bin", ".o", ".a", ".pyc", ".pyo", ".class",
    ".jar", ".war", ".wasm", ".sqlite", ".db", ".parquet",
}
CODE_LANG = {
    ".py": "python", ".js": "javascript", ".ts": "typescript", ".tsx": "tsx", ".jsx": "jsx",
    ".html": "html", ".css": "css", ".scss": "scss", ".json": "json", ".yaml": "yaml",
    ".yml": "yaml", ".toml": "toml", ".sh": "bash", ".bash": "bash", ".zsh": "zsh",
    ".go": "go", ".rs": "rust", ".java": "java", ".kt": "kotlin", ".swift": "swift",
    ".c": "c", ".h": "c", ".cpp": "cpp", ".hpp": "cpp", ".cs": "csharp", ".rb": "ruby",
    ".php": "php", ".sql": "sql", ".xml": "xml", ".md": "markdown", ".dockerfile": "dockerfile",
}
GITHUB_REPO_RE = re.compile(
    r"^https?://(?:www\.)?github\.com/([^/]+)/([^/#?]+?)(?:\.git)?(?:/(tree|blob)/([^/]+)(?:/(.*))?)?/?$"
)

app = FastAPI(title="MarkItDown Mini")
default_converter = MarkItDown(enable_plugins=False)
_job_semaphore = asyncio.Semaphore(MAX_CONCURRENT_JOBS)
_rate_buckets: dict[str, deque[float]] = defaultdict(deque)


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _check_rate_limit(request: Request) -> None:
    if RATE_LIMIT_PER_MIN <= 0:
        return
    ip = _client_ip(request)
    now = time.monotonic()
    bucket = _rate_buckets[ip]
    while bucket and now - bucket[0] > 60.0:
        bucket.popleft()
    if len(bucket) >= RATE_LIMIT_PER_MIN:
        raise HTTPException(
            status_code=429,
            detail=f"Слишком много запросов (лимит: {RATE_LIMIT_PER_MIN} в минуту). Подождите немного и повторите.",
        )
    bucket.append(now)


def _validate_public_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise HTTPException(
            status_code=400,
            detail="Укажите корректную ссылку, начинающуюся с http:// или https://.",
        )
    if ALLOW_PRIVATE_URLS:
        return
    try:
        infos = socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80))
    except socket.gaierror as exc:
        raise HTTPException(
            status_code=400,
            detail="Не удалось определить адрес хоста по указанной ссылке.",
        ) from exc

    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            raise HTTPException(
                status_code=400,
                detail="Локальные и внутренние сетевые адреса запрещены в целях безопасности сервера.",
            )


class _SimpleOpenAIClient:
    """Minimal OpenAI-compatible chat completions client using requests (no extra SDK)."""

    def __init__(self, api_key: str, base_url: str) -> None:
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, *, model: str, messages: list[dict], **kwargs) -> SimpleNamespace:
        res = requests.post(
            f"{self._base_url}/chat/completions",
            headers={"Authorization": f"Bearer {self._api_key}", "Content-Type": "application/json"},
            json={"model": model, "messages": messages},
            timeout=90,
        )
        res.raise_for_status()
        content = res.json()["choices"][0]["message"]["content"]
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])


def _make_converter(
    enable_plugins: bool = False,
    llm_api_key: str = "",
    llm_model: str = "",
    llm_base_url: str = "",
    llm_prompt: str = "",
) -> MarkItDown:
    if not enable_plugins and not llm_api_key.strip():
        return default_converter

    kwargs: dict = {"enable_plugins": enable_plugins}
    if llm_api_key.strip():
        base_url = llm_base_url.strip() or "https://api.openai.com/v1"
        _validate_public_url(base_url)
        kwargs["llm_client"] = _SimpleOpenAIClient(llm_api_key.strip(), base_url)
        kwargs["llm_model"] = llm_model.strip() or "gpt-4o-mini"
        if llm_prompt.strip():
            kwargs["llm_prompt"] = llm_prompt.strip()
    return MarkItDown(**kwargs)


def _format_ts(seconds: float) -> str:
    total = max(0, int(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


@lru_cache(maxsize=2)
def _get_whisper_model(model_size: str):
    from faster_whisper import WhisperModel

    return WhisperModel(model_size, device="cpu", compute_type="int8")


def _probe_duration_seconds(path: Path) -> float | None:
    try:
        proc = subprocess.run(
            [
                "ffprobe", "-v", "error", "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1", str(path),
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return float(proc.stdout.strip())
    except Exception:
        return None
    return None


def _transcribe_media(
    tmp_path: Path,
    safe_name: str,
    whisper_model: str = WHISPER_DEFAULT_MODEL,
    whisper_language: str = "",
) -> str:
    if not ENABLE_WHISPER:
        raise HTTPException(
            status_code=422,
            detail="Расшифровка видео и аудио отключена на этом сервере из-за лимита памяти. Для видео запустите приложение локально или через Docker.",
        )
    if MAX_AUDIO_SECONDS > 0:
        duration_sec = _probe_duration_seconds(tmp_path)
        if duration_sec is not None and duration_sec > MAX_AUDIO_SECONDS:
            mins = MAX_AUDIO_SECONDS // 60
            raise HTTPException(
                status_code=413,
                detail=f"Длительность медиа превышает лимит сервера ({mins} мин). Обрежьте файл или запустите приложение локально без ограничений.",
            )

    fallback = WHISPER_DEFAULT_MODEL if WHISPER_DEFAULT_MODEL in ALLOWED_WHISPER_MODELS else sorted(ALLOWED_WHISPER_MODELS)[0]
    model_name = whisper_model if whisper_model in ALLOWED_WHISPER_MODELS else fallback
    lang = whisper_language.strip().lower() or None

    wav_fd, wav_name = tempfile.mkstemp(suffix=".wav")
    os.close(wav_fd)
    wav_path = Path(wav_name)
    try:
        proc = subprocess.run(
            [
                "ffmpeg", "-y", "-i", str(tmp_path),
                "-vn", "-ac", "1", "-ar", "16000", "-f", "wav", str(wav_path),
            ],
            capture_output=True,
            text=True,
            timeout=300,
        )
        if proc.returncode != 0 or not wav_path.exists() or wav_path.stat().st_size < 100:
            raise HTTPException(
                status_code=422,
                detail="Не удалось извлечь аудиодорожку из видео/аудио. Проверьте, что в файле есть звук.",
            )

        model = _get_whisper_model(model_name)
        segments_iter, info = model.transcribe(
            str(wav_path),
            language=lang,
            vad_filter=True,
            beam_size=5,
        )
        segments = [
            (seg.start, seg.end, seg.text.strip())
            for seg in segments_iter
            if seg.text and seg.text.strip()
        ]
    finally:
        wav_path.unlink(missing_ok=True)

    detected_lang = getattr(info, "language", lang or "unknown")
    prob = round(getattr(info, "language_probability", 0.0) * 100)
    duration = _format_ts(getattr(info, "duration", 0.0))

    if not segments:
        return f"# {safe_name}\n\nДлительность: {duration} · Модель: {model_name}\n\nРечь в файле не обнаружена."

    timed_lines = [
        f"- **[{_format_ts(start)} — {_format_ts(end)}]** {text}"
        for start, end, text in segments
    ]
    full_text = " ".join(text for _, _, text in segments)

    return "\n".join([
        f"# {safe_name}",
        "",
        f"Язык: {detected_lang} ({prob}%) · Длительность: {duration} · Модель: {model_name}",
        "",
        "## Транскрипт с таймкодами",
        "",
        *timed_lines,
        "",
        "## Полный текст",
        "",
        full_text,
    ])


def _convert_local_file(
    tmp_path: Path,
    safe_name: str,
    content_type: str | None,
    md: MarkItDown,
    keep_data_uris: bool,
) -> str:
    ext = Path(safe_name).suffix.lower() or None
    info = StreamInfo(extension=ext, mimetype=content_type or None, filename=safe_name)
    result = md.convert_local(tmp_path, stream_info=info, keep_data_uris=keep_data_uris)
    return result.text_content or ""


def _convert_github_repo(
    owner: str,
    repo: str,
    branch: str | None,
    subpath: str | None,
    github_token: str,
    md: MarkItDown,
    keep_data_uris: bool,
) -> tuple[str, str, int]:
    zip_url = f"https://api.github.com/repos/{owner}/{repo}/zipball"
    if branch:
        zip_url = f"{zip_url}/{branch}"

    headers = {"Accept": "application/vnd.github+json", "User-Agent": "MarkItDown-Mini"}
    if github_token.strip():
        headers["Authorization"] = f"Bearer {github_token.strip()}"

    res = requests.get(zip_url, headers=headers, stream=True, timeout=60)
    if res.status_code == 404:
        raise HTTPException(
            status_code=404,
            detail=f"Репозиторий {owner}/{repo} не найден или приватный. Для приватного репозитория укажите GitHub Token в настройках.",
        )
    if res.status_code == 403:
        raise HTTPException(
            status_code=429,
            detail="GitHub ограничил запросы (rate limit). Добавьте GitHub Token в настройках и повторите.",
        )
    res.raise_for_status()

    tmp_fd, tmp_zip = tempfile.mkstemp(suffix=".zip")
    total_bytes = 0
    try:
        with os.fdopen(tmp_fd, "wb") as f:
            for chunk in res.iter_content(chunk_size=CHUNK_SIZE):
                if chunk:
                    total_bytes += len(chunk)
                    if MAX_REPO_ZIP_BYTES > 0 and total_bytes > MAX_REPO_ZIP_BYTES:
                        raise HTTPException(
                            status_code=413,
                            detail=f"Архив репозитория превышает лимит сервера ({MAX_REPO_ZIP_MB} МБ). Укажите ссылку на конкретную папку (/tree/main/subfolder).",
                        )
                    f.write(chunk)

        prefix_filter = (subpath or "").strip("/")
        included_paths: list[str] = []
        sections: list[str] = []
        skipped_binary = 0

        with zipfile.ZipFile(tmp_zip, "r") as zf:
            infos = sorted(zf.infolist(), key=lambda x: x.filename)
            for info in infos:
                if info.is_dir():
                    continue
                parts = info.filename.split("/", 1)
                if len(parts) < 2 or not parts[1]:
                    continue
                rel_path = parts[1]

                if prefix_filter and not (rel_path == prefix_filter or rel_path.startswith(prefix_filter + "/")):
                    continue

                path_parts = Path(rel_path).parts
                if any(p in GITHUB_SKIP_DIRS for p in path_parts):
                    continue
                if Path(rel_path).name in GITHUB_SKIP_FILES:
                    continue

                ext = Path(rel_path).suffix.lower()
                if ext in GITHUB_BINARY_EXTS:
                    skipped_binary += 1
                    continue

                raw = zf.read(info.filename)
                if not raw:
                    continue

                if ext in GITHUB_DOC_EXTS:
                    try:
                        converted = md.convert_stream(
                            io.BytesIO(raw),
                            stream_info=StreamInfo(extension=ext, filename=Path(rel_path).name),
                            keep_data_uris=keep_data_uris,
                        ).text_content
                        if converted and converted.strip():
                            included_paths.append(rel_path)
                            sections.append(f"## {rel_path}\n\n{converted.strip()}")
                    except Exception:
                        skipped_binary += 1
                    continue

                if b"\x00" in raw[:8192]:
                    skipped_binary += 1
                    continue

                try:
                    text = raw.decode("utf-8")
                except UnicodeDecodeError:
                    text = raw.decode("latin-1", errors="replace")

                included_paths.append(rel_path)
                if ext == ".md":
                    sections.append(f"## {rel_path}\n\n{text.strip()}")
                else:
                    lang = CODE_LANG.get(ext, "")
                    fence = "````" if "```" in text else "```"
                    sections.append(f"## {rel_path}\n\n{fence}{lang}\n{text.rstrip()}\n{fence}")

        title = f"{owner}/{repo}" + (f"/{prefix_filter}" if prefix_filter else "")
        header_lines = [
            f"# {title}",
            "",
            f"Источник: https://github.com/{owner}/{repo}" + (f"/tree/{branch}/{prefix_filter}" if branch and prefix_filter else ""),
            f"Файлов включено: {len(included_paths)}" + (f" · Пропущено бинарных: {skipped_binary}" if skipped_binary else ""),
            "",
            "## Структура",
            "",
            "```text",
            *included_paths,
            "```",
            "",
        ]
        markdown = "\n".join(header_lines) + "\n\n".join(sections)
        out_name = f"{owner}-{repo}.md"
        return markdown, out_name, total_bytes
    finally:
        Path(tmp_zip).unlink(missing_ok=True)


class UrlConvertRequest(BaseModel):
    url: str
    enable_plugins: bool = False
    keep_data_uris: bool = False
    github_token: str = ""
    llm_api_key: str = ""
    llm_model: str = ""
    llm_base_url: str = ""
    llm_prompt: str = ""


@app.get("/", include_in_schema=False)
async def index() -> FileResponse:
    return FileResponse(BASE_DIR / "index.html")


@app.get("/health", include_in_schema=False)
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/config")
async def get_config() -> dict:
    return {
        "max_file_mb": MAX_FILE_MB,
        "max_repo_zip_mb": MAX_REPO_ZIP_MB,
        "max_audio_minutes": MAX_AUDIO_SECONDS // 60 if MAX_AUDIO_SECONDS > 0 else 0,
        "rate_limit_per_min": RATE_LIMIT_PER_MIN,
        "whisper_enabled": ENABLE_WHISPER,
        "whisper_default_model": WHISPER_DEFAULT_MODEL,
        "allowed_whisper_models": sorted(ALLOWED_WHISPER_MODELS) if ENABLE_WHISPER else [],
        "stateless": True,
    }


@app.post("/convert")
async def convert_file(
    request: Request,
    file: UploadFile = File(...),
    enable_plugins: bool = Form(False),
    keep_data_uris: bool = Form(False),
    whisper_model: str = Form(WHISPER_DEFAULT_MODEL),
    whisper_language: str = Form(""),
    llm_api_key: str = Form(""),
    llm_model: str = Form(""),
    llm_base_url: str = Form(""),
    llm_prompt: str = Form(""),
) -> dict[str, str | int]:
    _check_rate_limit(request)
    safe_name = Path(file.filename or "document").name
    ext = Path(safe_name).suffix.lower()
    stem = Path(safe_name).stem or "document"
    started = time.perf_counter()

    # Stream upload to an ephemeral temp file; always deleted in finally (zero persistence).
    tmp_fd, tmp_name = tempfile.mkstemp(suffix=ext)
    tmp_path = Path(tmp_name)
    total_bytes = 0
    try:
        with os.fdopen(tmp_fd, "wb") as out:
            while chunk := await file.read(CHUNK_SIZE):
                total_bytes += len(chunk)
                if MAX_FILE_BYTES > 0 and total_bytes > MAX_FILE_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail=f"Файл превышает лимит сервера ({MAX_FILE_MB} МБ). Уменьшите размер или запустите локально без ограничений.",
                    )
                out.write(chunk)

        if total_bytes == 0:
            raise HTTPException(
                status_code=400,
                detail="Файл пустой. Выберите непустой документ.",
            )

        async with _job_semaphore:
            is_media = ext in MEDIA_EXTS or (file.content_type or "").startswith(("video/", "audio/"))
            if is_media:
                markdown = await run_in_threadpool(
                    _transcribe_media, tmp_path, safe_name, whisper_model, whisper_language
                )
            else:
                md = _make_converter(
                    enable_plugins=enable_plugins,
                    llm_api_key=llm_api_key,
                    llm_model=llm_model,
                    llm_base_url=llm_base_url,
                    llm_prompt=llm_prompt,
                )
                markdown = await run_in_threadpool(
                    _convert_local_file, tmp_path, safe_name, file.content_type, md, keep_data_uris
                )
    except HTTPException:
        raise
    except UnsupportedFormatException as exc:
        raise HTTPException(
            status_code=415,
            detail=f"Формат «{ext or safe_name}» не поддерживается MarkItDown.",
        ) from exc
    except FileConversionException as exc:
        raise HTTPException(
            status_code=422,
            detail="Не удалось разобрать файл. Проверьте, что документ не повреждён и не защищён паролем.",
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Ошибка конвертации: {exc}",
        ) from exc
    finally:
        tmp_path.unlink(missing_ok=True)

    elapsed_ms = max(1, round((time.perf_counter() - started) * 1000))
    return {
        "markdown": markdown,
        "filename": f"{stem}.md",
        "source_name": safe_name,
        "bytes": total_bytes,
        "elapsed_ms": elapsed_ms,
    }


@app.post("/convert-url")
async def convert_url(request: Request, req: UrlConvertRequest) -> dict[str, str | int]:
    _check_rate_limit(request)
    url = req.url.strip()
    _validate_public_url(url)
    parsed = urlparse(url)

    started = time.perf_counter()
    md = _make_converter(
        enable_plugins=req.enable_plugins,
        llm_api_key=req.llm_api_key,
        llm_model=req.llm_model,
        llm_base_url=req.llm_base_url,
        llm_prompt=req.llm_prompt,
    )

    try:
        async with _job_semaphore:
            gh_match = GITHUB_REPO_RE.match(url)
            if gh_match:
                owner, repo, kind, branch, subpath = gh_match.groups()
                if kind == "blob" and branch and subpath:
                    raw_url = f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/{subpath}"
                    result = await run_in_threadpool(
                        md.convert_uri, raw_url, keep_data_uris=req.keep_data_uris
                    )
                    markdown = result.text_content or ""
                    out_name = f"{Path(subpath).stem or repo}.md"
                    size_bytes = len(markdown.encode("utf-8"))
                    source_name = f"{owner}/{repo}/{subpath}"
                else:
                    markdown, out_name, size_bytes = await run_in_threadpool(
                        _convert_github_repo,
                        owner,
                        repo,
                        branch,
                        subpath,
                        req.github_token,
                        md,
                        req.keep_data_uris,
                    )
                    source_name = f"{owner}/{repo}"
            else:
                result = await run_in_threadpool(
                    md.convert_uri, url, keep_data_uris=req.keep_data_uris
                )
                markdown = result.text_content or ""
                slug = Path(parsed.path.rstrip("/")).stem or parsed.netloc
                out_name = f"{slug}.md"
                size_bytes = len(markdown.encode("utf-8"))
                source_name = url
    except HTTPException:
        raise
    except UnsupportedFormatException as exc:
        raise HTTPException(
            status_code=415,
            detail="Ресурс по ссылке имеет неподдерживаемый формат.",
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Не удалось загрузить или конвертировать ссылку: {exc}",
        ) from exc

    elapsed_ms = max(1, round((time.perf_counter() - started) * 1000))
    return {
        "markdown": markdown,
        "filename": out_name,
        "source_name": source_name,
        "bytes": size_bytes,
        "elapsed_ms": elapsed_ms,
    }


if __name__ == "__main__":
    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run(app, host=host, port=port)
