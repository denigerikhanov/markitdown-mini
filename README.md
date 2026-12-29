# MarkItDown Mini

Бесплатный stateless-конвертер файлов, видео/аудио, ссылок и GitHub-репозиториев в Markdown (`.md`) на базе [microsoft/markitdown](https://github.com/microsoft/markitdown) и `faster-whisper`.

- **Ноль хранения данных:** загруженные файлы живут во временном каталоге ровно на время запроса и удаляются сразу в `finally`. Базы данных нет — после перезагрузки сервера ничего не остаётся.
- **Защита сервера из коробки:** лимит размера файла, длительности видео/аудио, размера GitHub-архива, rate-limit по IP, ограничение параллельных задач и блокировка приватных/внутренних URL (SSRF).

## Деплой на бесплатный сервер

### Вариант 1: Render.com (Docker, Free plan, через `render.yaml`)
1. Откройте [render.com](https://render.com) → **New** → **Blueprint**.
2. Подключите репозиторий `denigerikhanov/markitdown-mini` — Render автоматически подхватит [render.yaml](render.yaml) с безопасными лимитами (`25 МБ`, `10 req/min`, `2` параллельных задачи, Whisper `tiny/base`).

### Вариант 2: Hugging Face Spaces (бесплатно 16 ГБ RAM — лучше всего для видео)
1. Создайте новый Space → SDK **Docker** (Blank).
2. Подключите этот репозиторий и задайте `PORT=7860`, `HOST=0.0.0.0`.

### Вариант 3: Свой VPS / Docker
```bash
docker build -t markitdown-mini .
docker run --rm -p 8000:8000 \
  -e MAX_FILE_MB=25 \
  -e MAX_AUDIO_SECONDS=600 \
  -e RATE_LIMIT_PER_MIN=10 \
  -e MAX_CONCURRENT_JOBS=2 \
  markitdown-mini
```

## Переменные окружения (лимиты)

| Переменная | По умолчанию | Описание |
|---|---|---|
| `MAX_FILE_MB` | `25` | Лимит файла в МБ (`0` — без лимита) |
| `MAX_REPO_ZIP_MB` | `30` | Лимит архива GitHub-репозитория в МБ |
| `MAX_AUDIO_SECONDS` | `600` | Лимит длительности видео/аудио в секундах (10 мин) |
| `RATE_LIMIT_PER_MIN` | `10` | Макс. запросов в минуту с одного IP (`0` — отключить) |
| `MAX_CONCURRENT_JOBS` | `2` | Макс. одновременных конвертаций на сервере |
| `WHISPER_DEFAULT_MODEL` | `small` | Модель Whisper по умолчанию (`tiny`/`base`/`small`/`medium`) |
| `ALLOWED_WHISPER_MODELS` | `tiny,base,small,medium` | Разрешённые модели Whisper |

## Запуск локально (без лимитов)

```bash
./run.sh
```

Скрипт выставляет все лимиты в `0` и поднимает сервер на **http://127.0.0.1:8000**.
