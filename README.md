# Scientific Publication Analysis System

Микросервисная система для получения и анализа научных публикаций из arXiv с OpenAI-совместимым API и web-демо на Streamlit.

## Что внутри

- `fetcher-service`
  - `POST /fetch` (по `arxiv_id` или `query`)
  - парсинг XML arXiv
  - опциональное извлечение текста из PDF (до 10 страниц)
  - `GET /health`
- `analyzer-service`
  - `POST /analyze`
  - `POST /batch-analyze`
  - структурированный JSON-ответ
  - кэш анализа (TTL + LRU)
  - ограничение текста анализа: 50000 символов
  - поддержка `LLM_USE_MOCK=true`
  - `GET /health`
- `streamlit-ui`
  - user-friendly web-интерфейс для демо сценария `fetch -> analyze`
  - просмотр метаданных/аннотаций/фрагментов текста
  - анализ одной статьи или пакета
  - встроенная проверка `health`

## Структура проекта

```text
.
├── analyzer-service/
├── fetcher-service/
├── streamlit-app/
├── scripts/
├── tests/
├── docker-compose.yml
├── ARCHITECTURE.md
├── CONTRIBUTING.md
└── requirements-dev.txt
```

## Быстрый запуск (Docker Compose)

1. Создайте `.env`:

```bash
cp .env.example .env
```

2. Укажите ключ или включите mock:

```env
LLM_API_KEY=your_openrouter_key
LLM_USE_MOCK=false
```

3. Запустите систему:

```bash
docker compose up --build
```

4. Откройте:
- web UI: `http://localhost:8501`
- fetcher API: `http://localhost:8001`
- analyzer API: `http://localhost:8002`

## Локальный запуск без Docker

1. Установите зависимости:

```bash
pip install -r fetcher-service/requirements.txt
pip install -r analyzer-service/requirements.txt
pip install -r streamlit-app/requirements.txt
```

2. Настройте окружение (пример PowerShell):

```powershell
$env:LLM_API_KEY="your_openrouter_key"
$env:LLM_BASE_URL="https://openrouter.ai/api/v1"
$env:LLM_MODEL="nvidia/nemotron-nano-9b-v2:free"
$env:LLM_USE_MOCK="false"
```

3. Запустите сервисы:

```bash
uvicorn app:app --app-dir fetcher-service --host 0.0.0.0 --port 8001
uvicorn app:app --app-dir analyzer-service --host 0.0.0.0 --port 8002
streamlit run streamlit-app/app.py --server.port 8501
```

## Как показать демо через UI

1. Откройте `http://localhost:8501`.
2. В sidebar проверьте `Fetcher URL` и `Analyzer URL`.
3. Нажмите `Проверить health сервисов`.
4. В блоке `Получение статей`:
   - выберите `По arXiv ID` или `По запросу`
   - при необходимости включите загрузку текста из PDF
5. В блоке `Анализ статей`:
   - `Одна статья` для детального разбора
   - `Пакет` для batch-анализа нескольких статей

## Примеры API (curl)

### Health

```bash
curl http://localhost:8001/health
curl http://localhost:8002/health
```

### Fetch по arXiv ID

```bash
curl -X POST http://localhost:8001/fetch \
  -H "Content-Type: application/json" \
  -d '{
    "arxiv_id": "2301.12345",
    "fetch_full_text": true
  }'
```

### Analyze

```bash
curl -X POST http://localhost:8002/analyze \
  -H "Content-Type: application/json" \
  -d '{
    "arxiv_id": "2301.12345",
    "title": "Title",
    "abstract": "Abstract text...",
    "full_text": "Optional full text...",
    "categories": ["cs.AI"]
  }'
```

## Переменные окружения analyzer-service

- `LLM_API_KEY` (обязателен, если `LLM_USE_MOCK=false`)
- `LLM_USE_MOCK` (`true/false`, default: `false`)
- `LLM_BASE_URL` (default: `https://openrouter.ai/api/v1`)
- `LLM_MODEL` (default: `nvidia/nemotron-nano-9b-v2:free`)
- `LLM_TIMEOUT_SECONDS` (default: `60`)
- `ANALYSIS_CACHE_TTL_SECONDS` (default: `3600`)
- `ANALYSIS_CACHE_MAX_ITEMS` (default: `1000`)
- `OPENROUTER_HTTP_REFERER` (optional)
- `OPENROUTER_APP_NAME` (optional)

## Тестирование

```bash
pip install -r requirements-dev.txt
python -m pytest -q
```

## GitHub заготовка

- CI: `.github/workflows/ci.yml`
- templates:
  - `.github/pull_request_template.md`
  - `.github/ISSUE_TEMPLATE/bug_report.md`
  - `.github/ISSUE_TEMPLATE/feature_request.md`
- dependabot: `.github/dependabot.yml`
- архитектурное описание: `ARCHITECTURE.md`
- guide по вкладу: `CONTRIBUTING.md`

## Важно по API ключам

Не коммитьте ключи (`LLM_API_KEY`) в репозиторий. Используйте только локальный `.env` или секреты CI/CD.
