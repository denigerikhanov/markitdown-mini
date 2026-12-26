# MarkItDown Mini

Локальный конвертер файлов, видео/аудио, ссылок и GitHub-репозиториев в Markdown (`.md`) на базе [microsoft/markitdown](https://github.com/microsoft/markitdown) и `faster-whisper`.

Страница проекта: **https://denigerikhanov.github.io/markitdown-mini/**

## Запуск через Docker (рекомендуется)

```bash
docker run --rm -p 8000:8000 ghcr.io/denigerikhanov/markitdown-mini:latest
```

В образ уже входят Python 3.11, `markitdown[all]`, `faster-whisper` и `ffmpeg`. После запуска откройте **http://127.0.0.1:8000**.

## Запуск локально без Docker

```bash
git clone https://github.com/denigerikhanov/markitdown-mini.git
cd markitdown-mini
./run.sh
```

Или напрямую через `uv`:

```bash
uv run python app.py
```

Для локальной расшифровки видео и аудио нужен `ffmpeg` (`brew install ffmpeg` на macOS) и Python 3.10–3.13.
