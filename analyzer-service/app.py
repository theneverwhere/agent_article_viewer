import asyncio
import hashlib
import json
import os
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal, Optional

import httpx
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field, ValidationError, field_validator

DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_CHAT_COMPLETIONS_PATH = "/chat/completions"
DEFAULT_MODEL = "nvidia/nemotron-nano-9b-v2:free"
DEFAULT_TIMEOUT_SECONDS = 60.0
MAX_FULL_TEXT_CHARS = 50_000
MIN_CONFIDENCE = 0.0
MAX_CONFIDENCE = 1.0
DEFAULT_CACHE_TTL_SECONDS = 3600
DEFAULT_CACHE_MAX_ITEMS = 1000
DEFAULT_USE_MOCK = False

SYSTEM_PROMPT = """
You are an expert scientific publication analyst.
Analyze the provided article metadata and text and return a STRICT JSON object.

Output schema:
{
  "analysis": {
    "main_topic": "string",
    "methodology": "string",
    "key_findings": ["string", "..."],
    "techniques": ["string", "..."],
    "category": {
      "domain": "Computer Science | Physics | Mathematics | Statistics | Quantitative Biology | Quantitative Finance | Economics | Electrical Engineering and Systems Science | Interdisciplinary",
      "subcategory": "string",
      "complexity": "Beginner | Intermediate | Advanced",
      "article_type": "Theory | Application | Survey | Tutorial"
    },
    "summary": {
      "brief": "2-3 sentences",
      "key_points": ["string", "string", "string"]
    }
  },
  "confidence": 0.0
}

Rules:
- Return valid JSON only. No markdown. No comments. No extra keys.
- If a field is uncertain, still provide your best estimate.
- Use concise, factual language.
- Keep key_findings and techniques as short phrases.
- Keep summary.key_points to 3-6 items.
- confidence must be in range [0, 1].
""".strip()

app = FastAPI(title="Article Analyzer Service", version="1.0.0")


@dataclass
class LLMSettings:
    base_url: str
    chat_completions_path: str
    model: str
    api_key: str
    use_mock: bool
    timeout_seconds: float
    openrouter_referer: Optional[str]
    openrouter_title: Optional[str]
    cache_ttl_seconds: int
    cache_max_items: int


class ArticleInput(BaseModel):
    arxiv_id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    abstract: str = Field(min_length=1)
    full_text: Optional[str] = None
    categories: list[str] = Field(default_factory=list)

    @field_validator("arxiv_id", "title", "abstract", mode="before")
    @classmethod
    def strip_required_fields(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip()
        return value

    @field_validator("categories", mode="before")
    @classmethod
    def normalize_categories(cls, value: Any) -> list[str]:
        if value is None:
            return []
        if not isinstance(value, list):
            raise ValueError("categories must be a list of strings.")
        cleaned = []
        for item in value:
            if isinstance(item, str):
                normalized = item.strip()
                if normalized:
                    cleaned.append(normalized)
        return cleaned


class CategoryAnalysis(BaseModel):
    domain: str
    subcategory: str
    complexity: Literal["Beginner", "Intermediate", "Advanced"]
    article_type: Literal["Theory", "Application", "Survey", "Tutorial"]


class SummaryAnalysis(BaseModel):
    brief: str
    key_points: list[str] = Field(min_length=1, max_length=10)


class AnalysisResult(BaseModel):
    main_topic: str
    methodology: str
    key_findings: list[str] = Field(default_factory=list)
    techniques: list[str] = Field(default_factory=list)
    category: CategoryAnalysis
    summary: SummaryAnalysis


class AnalyzeResponse(BaseModel):
    arxiv_id: str
    analysis: AnalysisResult
    confidence: float = Field(ge=MIN_CONFIDENCE, le=MAX_CONFIDENCE)
    analysis_timestamp: str


class LLMStructuredOutput(BaseModel):
    analysis: AnalysisResult
    confidence: float = Field(ge=MIN_CONFIDENCE, le=MAX_CONFIDENCE)


class BatchAnalyzeRequest(BaseModel):
    articles: list[ArticleInput] = Field(min_length=1, max_length=100)
    max_concurrent: int = Field(default=3, ge=1, le=10)


class BatchAnalyzeErrorItem(BaseModel):
    arxiv_id: str
    error: str


class BatchAnalyzeResponse(BaseModel):
    results: list[AnalyzeResponse | BatchAnalyzeErrorItem]
    total: int
    succeeded: int
    failed: int


@dataclass
class CacheEntry:
    expires_at: float
    response: AnalyzeResponse


ANALYSIS_CACHE: OrderedDict[str, CacheEntry] = OrderedDict()
CACHE_LOCK = asyncio.Lock()


@app.get("/health")
async def health() -> dict[str, Any]:
    settings = load_settings()
    return {
        "status": "ok",
        "llm_configured": bool(settings.api_key or settings.use_mock),
        "llm_use_mock": settings.use_mock,
        "llm_base_url": settings.base_url,
        "llm_model": settings.model,
        "cache_size": len(ANALYSIS_CACHE),
    }


@app.post("/analyze", response_model=AnalyzeResponse)
async def analyze_article(article: ArticleInput) -> AnalyzeResponse:
    # сначала проверяем кэш, чтобы не тратить токены повторно.
    settings = load_settings()
    ensure_llm_configured(settings)

    cache_key = build_article_cache_key(article)
    cached = await get_cached_analysis(cache_key)
    if cached:
        return cached

    if settings.use_mock:
        # mock-режим нужен для локальной разработки без внешнего llm api.
        structured = build_mock_structured_output(article)
    else:
        async with httpx.AsyncClient(timeout=httpx.Timeout(settings.timeout_seconds)) as client:
            structured = await request_structured_analysis(client=client, settings=settings, article=article)

    response = AnalyzeResponse(
        arxiv_id=article.arxiv_id,
        analysis=structured.analysis,
        confidence=structured.confidence,
        analysis_timestamp=utc_timestamp(),
    )
    await set_cached_analysis(cache_key, response, settings)
    return response


@app.post("/batch-analyze", response_model=BatchAnalyzeResponse)
async def batch_analyze(payload: BatchAnalyzeRequest) -> BatchAnalyzeResponse:
    # batch-обработку ограничиваем семафором, чтобы контролировать нагрузку.
    settings = load_settings()
    ensure_llm_configured(settings)

    semaphore = asyncio.Semaphore(payload.max_concurrent)

    async with httpx.AsyncClient(timeout=httpx.Timeout(settings.timeout_seconds)) as client:

        async def analyze_one(article: ArticleInput) -> AnalyzeResponse | BatchAnalyzeErrorItem:
            cache_key = build_article_cache_key(article)
            cached = await get_cached_analysis(cache_key)
            if cached:
                return cached

            async with semaphore:
                try:
                    if settings.use_mock:
                        structured = build_mock_structured_output(article)
                    else:
                        structured = await request_structured_analysis(
                            client=client,
                            settings=settings,
                            article=article,
                        )
                    response = AnalyzeResponse(
                        arxiv_id=article.arxiv_id,
                        analysis=structured.analysis,
                        confidence=structured.confidence,
                        analysis_timestamp=utc_timestamp(),
                    )
                    await set_cached_analysis(cache_key, response, settings)
                    return response
                except HTTPException as exc:
                    return BatchAnalyzeErrorItem(arxiv_id=article.arxiv_id, error=str(exc.detail))
                except Exception as exc:  # noqa: BLE001
                    return BatchAnalyzeErrorItem(arxiv_id=article.arxiv_id, error=str(exc))

        results = await asyncio.gather(*(analyze_one(article) for article in payload.articles))

    succeeded = sum(1 for item in results if isinstance(item, AnalyzeResponse))
    failed = len(results) - succeeded
    return BatchAnalyzeResponse(
        results=results,
        total=len(results),
        succeeded=succeeded,
        failed=failed,
    )


def load_settings() -> LLMSettings:
    # параметры читаем из env, чтобы легко переключать провайдера и модель.
    return LLMSettings(
        base_url=os.getenv("LLM_BASE_URL", DEFAULT_BASE_URL).rstrip("/"),
        chat_completions_path=os.getenv("LLM_CHAT_COMPLETIONS_PATH", DEFAULT_CHAT_COMPLETIONS_PATH),
        model=os.getenv("LLM_MODEL", DEFAULT_MODEL),
        api_key=os.getenv("LLM_API_KEY", "").strip(),
        use_mock=parse_bool_env("LLM_USE_MOCK", DEFAULT_USE_MOCK),
        timeout_seconds=parse_float_env("LLM_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS, min_value=1.0),
        openrouter_referer=os.getenv("OPENROUTER_HTTP_REFERER"),
        openrouter_title=os.getenv("OPENROUTER_APP_NAME"),
        cache_ttl_seconds=parse_int_env("ANALYSIS_CACHE_TTL_SECONDS", DEFAULT_CACHE_TTL_SECONDS, min_value=1),
        cache_max_items=parse_int_env("ANALYSIS_CACHE_MAX_ITEMS", DEFAULT_CACHE_MAX_ITEMS, min_value=1),
    )


def ensure_llm_configured(settings: LLMSettings) -> None:
    if settings.use_mock:
        return
    if not settings.api_key:
        raise HTTPException(status_code=500, detail="LLM_API_KEY is not configured.")


def parse_bool_env(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def parse_int_env(name: str, default: int, min_value: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return max(value, min_value)


def parse_float_env(name: str, default: float, min_value: float) -> float:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return max(value, min_value)


def truncate_for_analysis(text: Optional[str]) -> str:
    # ограничиваем длину текста, чтобы не выйти за лимиты контекста и бюджета.
    if not text:
        return ""
    cleaned = text.strip()
    if len(cleaned) <= MAX_FULL_TEXT_CHARS:
        return cleaned
    return cleaned[:MAX_FULL_TEXT_CHARS]


def build_user_prompt(article: ArticleInput) -> str:
    # промпт фиксированного формата упрощает парсинг и повышает повторяемость результата.
    categories = ", ".join(article.categories) if article.categories else "Not provided"
    full_text = truncate_for_analysis(article.full_text)
    truncated_marker = ""
    if article.full_text and len(article.full_text.strip()) > MAX_FULL_TEXT_CHARS:
        truncated_marker = f"\n[TRUNCATED to {MAX_FULL_TEXT_CHARS} chars]"

    return (
        "Article data for analysis:\n"
        f"arXiv ID: {article.arxiv_id}\n"
        f"Title: {article.title}\n"
        f"Categories: {categories}\n\n"
        f"Abstract:\n{article.abstract}\n\n"
        f"Full text excerpt (optional):\n{full_text if full_text else 'Not provided'}{truncated_marker}\n\n"
        "Return JSON according to the schema from the system message."
    )


def build_article_cache_key(article: ArticleInput) -> str:
    # ключ кэша основан на содержимом статьи после нормализации.
    normalized = {
        "arxiv_id": article.arxiv_id,
        "title": article.title,
        "abstract": article.abstract,
        "full_text": truncate_for_analysis(article.full_text),
        "categories": sorted(article.categories),
    }
    payload = json.dumps(normalized, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


async def get_cached_analysis(cache_key: str) -> Optional[AnalyzeResponse]:
    now = time.time()
    async with CACHE_LOCK:
        entry = ANALYSIS_CACHE.get(cache_key)
        if not entry:
            return None
        if entry.expires_at < now:
            ANALYSIS_CACHE.pop(cache_key, None)
            return None
        ANALYSIS_CACHE.move_to_end(cache_key)
        return entry.response.model_copy(deep=True)


async def set_cached_analysis(cache_key: str, response: AnalyzeResponse, settings: LLMSettings) -> None:
    expires_at = time.time() + settings.cache_ttl_seconds
    async with CACHE_LOCK:
        ANALYSIS_CACHE[cache_key] = CacheEntry(expires_at=expires_at, response=response.model_copy(deep=True))
        ANALYSIS_CACHE.move_to_end(cache_key)
        prune_cache(settings.cache_max_items)


def prune_cache(max_items: int) -> None:
    # чистим истекшие записи и удерживаем размер в пределах max_items.
    now = time.time()
    expired_keys = [key for key, entry in ANALYSIS_CACHE.items() if entry.expires_at < now]
    for key in expired_keys:
        ANALYSIS_CACHE.pop(key, None)

    while len(ANALYSIS_CACHE) > max_items:
        ANALYSIS_CACHE.popitem(last=False)


async def request_structured_analysis(
    client: httpx.AsyncClient,
    settings: LLMSettings,
    article: ArticleInput,
) -> LLMStructuredOutput:
    # делаем один вызов в openai-совместимый api и строго валидируем структуру.
    url = f"{settings.base_url}{settings.chat_completions_path}"
    headers = {
        "Authorization": f"Bearer {settings.api_key}",
        "Content-Type": "application/json",
    }
    if settings.openrouter_referer:
        headers["HTTP-Referer"] = settings.openrouter_referer
    if settings.openrouter_title:
        headers["X-Title"] = settings.openrouter_title

    payload: dict[str, Any] = {
        "model": settings.model,
        "temperature": 0.1,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": build_user_prompt(article)},
        ],
        "response_format": {"type": "json_object"},
    }

    response_data = await post_with_json_mode_fallback(
        client=client,
        url=url,
        headers=headers,
        payload=payload,
    )

    llm_content = extract_message_content(response_data)
    parsed_json = parse_json_from_llm_content(llm_content)

    try:
        return LLMStructuredOutput.model_validate(parsed_json)
    except ValidationError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"LLM response validation failed: {exc.errors()}",
        ) from exc


async def post_with_json_mode_fallback(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
) -> dict[str, Any]:
    # если провайдер не поддерживает response_format, повторяем запрос без него.
    response = await send_llm_request(client=client, url=url, headers=headers, payload=payload)

    if response.status_code == 400 and "response_format" in response.text.lower():
        payload_without_json_mode = dict(payload)
        payload_without_json_mode.pop("response_format", None)
        response = await send_llm_request(
            client=client,
            url=url,
            headers=headers,
            payload=payload_without_json_mode,
        )

    if response.status_code == 429:
        raise HTTPException(status_code=429, detail="LLM API rate limit reached. Try again later.")

    if response.status_code in {408, 504}:
        raise HTTPException(status_code=504, detail="LLM API request timed out.")

    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise HTTPException(status_code=502, detail=f"LLM API error: {extract_error_detail(response)}") from exc

    try:
        return response.json()
    except ValueError as exc:
        raise HTTPException(status_code=502, detail="LLM API returned invalid JSON response.") from exc


async def send_llm_request(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
) -> httpx.Response:
    try:
        return await client.post(url, headers=headers, json=payload)
    except httpx.TimeoutException as exc:
        raise HTTPException(status_code=504, detail=f"LLM request timed out: {exc}") from exc
    except httpx.RequestError as exc:
        raise HTTPException(status_code=502, detail=f"LLM request failed: {exc}") from exc


def extract_error_detail(response: httpx.Response) -> str:
    detail = response.text
    try:
        payload = response.json()
        if isinstance(payload, dict):
            error = payload.get("error")
            if isinstance(error, dict):
                message = error.get("message")
                if message:
                    detail = str(message)
            elif error:
                detail = str(error)
    except ValueError:
        pass
    return detail


def extract_message_content(response_data: dict[str, Any]) -> str:
    try:
        message = response_data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise HTTPException(status_code=502, detail="Unexpected LLM response structure.") from exc

    if isinstance(message, list):
        parts: list[str] = []
        for item in message:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text", "")))
        return "".join(parts).strip()
    if isinstance(message, str):
        return message.strip()
    raise HTTPException(status_code=502, detail="LLM message content is not a string.")


def parse_json_from_llm_content(content: str) -> dict[str, Any]:
    # извлекаем json даже если модель обернула его в markdown-блок.
    cleaned = content.strip()
    if not cleaned:
        raise HTTPException(status_code=502, detail="LLM returned empty content.")

    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].strip().startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()

    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise HTTPException(status_code=502, detail="LLM did not return valid JSON content.")

    try:
        parsed = json.loads(cleaned[start : end + 1])
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=502, detail=f"Unable to parse JSON from LLM output: {exc}") from exc

    if not isinstance(parsed, dict):
        raise HTTPException(status_code=502, detail="LLM JSON response must be an object.")
    return parsed


def utc_timestamp() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def build_mock_structured_output(article: ArticleInput) -> LLMStructuredOutput:
    # mock-ответ помогает тестировать интеграцию без реального llm.
    domain, subcategory = infer_domain_and_subcategory(article.categories, article.title, article.abstract)
    complexity = infer_complexity(article.full_text, article.abstract)
    article_type = infer_article_type(article.title, article.abstract)
    main_topic = article.title.strip() or "Scientific research topic"
    methodology = infer_methodology(article.abstract, article.full_text)
    key_findings = build_key_findings(article.abstract)
    techniques = build_techniques(article.abstract, article.full_text)
    summary_brief, summary_points = build_summary(article.abstract, article.full_text)
    confidence = 0.55

    return LLMStructuredOutput(
        analysis=AnalysisResult(
            main_topic=main_topic,
            methodology=methodology,
            key_findings=key_findings,
            techniques=techniques,
            category=CategoryAnalysis(
                domain=domain,
                subcategory=subcategory,
                complexity=complexity,
                article_type=article_type,
            ),
            summary=SummaryAnalysis(
                brief=summary_brief,
                key_points=summary_points,
            ),
        ),
        confidence=confidence,
    )


def infer_domain_and_subcategory(categories: list[str], title: str, abstract: str) -> tuple[str, str]:
    source = " ".join([*categories, title, abstract]).lower()
    if any(tag.startswith("cs.") for tag in categories) or "machine learning" in source or "nlp" in source:
        return "Computer Science", "Machine Learning"
    if any(tag.startswith("math.") for tag in categories):
        return "Mathematics", "Applied Mathematics"
    if any(tag.startswith("physics.") for tag in categories):
        return "Physics", "General Physics"
    if any(tag.startswith("stat.") for tag in categories):
        return "Statistics", "Statistical Learning"
    if any(tag.startswith("q-bio.") for tag in categories):
        return "Quantitative Biology", "Computational Biology"
    if any(tag.startswith("q-fin.") for tag in categories):
        return "Quantitative Finance", "Financial Modeling"
    if any(tag.startswith("econ.") for tag in categories):
        return "Economics", "Computational Economics"
    if any(tag.startswith("eess.") for tag in categories):
        return "Electrical Engineering and Systems Science", "Signal Processing"
    return "Interdisciplinary", "General Research"


def infer_complexity(full_text: Optional[str], abstract: str) -> Literal["Beginner", "Intermediate", "Advanced"]:
    text_size = len((full_text or "").strip()) + len(abstract.strip())
    if text_size > 12_000:
        return "Advanced"
    if text_size > 2_000:
        return "Intermediate"
    return "Beginner"


def infer_article_type(title: str, abstract: str) -> Literal["Theory", "Application", "Survey", "Tutorial"]:
    source = f"{title} {abstract}".lower()
    if "survey" in source or "review" in source:
        return "Survey"
    if "tutorial" in source:
        return "Tutorial"
    if "application" in source or "experiment" in source or "benchmark" in source:
        return "Application"
    return "Theory"


def infer_methodology(abstract: str, full_text: Optional[str]) -> str:
    source = f"{abstract} {full_text or ''}".lower()
    if "transformer" in source:
        return "Transformer-based modeling"
    if "diffusion" in source:
        return "Diffusion-based modeling"
    if "graph neural network" in source or "gnn" in source:
        return "Graph neural network approach"
    if "bayesian" in source:
        return "Bayesian inference"
    if "optimization" in source:
        return "Optimization-based method"
    return "Empirical and analytical study"


def build_key_findings(abstract: str) -> list[str]:
    sentence = abstract.strip().split(".")[0].strip()
    if sentence:
        return [f"Primary claim: {sentence[:160]}".strip()]
    return ["Primary claim extracted from abstract"]


def build_techniques(abstract: str, full_text: Optional[str]) -> list[str]:
    source = f"{abstract} {full_text or ''}".lower()
    candidates = [
        ("attention", "Attention mechanism"),
        ("transformer", "Transformer architecture"),
        ("transfer learning", "Transfer learning"),
        ("fine-tuning", "Fine-tuning"),
        ("bayesian", "Bayesian modeling"),
        ("graph", "Graph-based modeling"),
        ("reinforcement learning", "Reinforcement learning"),
    ]
    selected = [label for keyword, label in candidates if keyword in source]
    if not selected:
        selected = ["Domain-specific modeling"]
    return selected[:5]


def build_summary(abstract: str, full_text: Optional[str]) -> tuple[str, list[str]]:
    first = abstract.strip().split(".")[0].strip() or "The paper studies a scientific problem."
    brief = f"{first}. The work is summarized automatically in mock mode."
    points = [
        "defines the core research problem",
        "describes an approach and assumptions",
        "reports key outcomes and practical relevance",
    ]
    if full_text and len(full_text.strip()) > 5_000:
        points.append("includes additional implementation or evaluation details")
    return brief, points
