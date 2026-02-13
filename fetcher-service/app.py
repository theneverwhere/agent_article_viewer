import io
import logging
import re
from datetime import datetime
from typing import Optional
from xml.etree import ElementTree as ET

import httpx
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field, field_validator, model_validator

ARXIV_API_URL = "https://export.arxiv.org/api/query"
HTTP_TIMEOUT = httpx.Timeout(timeout=30.0, connect=10.0)
MAX_PDF_PAGES = 10
NAMESPACES = {
    "atom": "http://www.w3.org/2005/Atom",
    "arxiv": "http://arxiv.org/schemas/atom",
}
ID_VERSION_PATTERN = re.compile(r"(.+?)v\d+$")
NEW_ARXIV_ID_PATTERN = re.compile(r"^\d{4}\.\d{4,5}(v\d+)?$")
OLD_ARXIV_ID_PATTERN = re.compile(r"^[a-z\-]+(?:\.[a-z]{2})?/\d{7}(v\d+)?$", re.IGNORECASE)

logger = logging.getLogger(__name__)

app = FastAPI(title="Article Fetcher Service", version="1.0.0")


class FetchRequest(BaseModel):
    arxiv_id: Optional[str] = Field(default=None, description="Single arXiv article ID")
    query: Optional[str] = Field(default=None, description="Search query for arXiv")
    max_results: int = Field(default=5, ge=1, le=50)
    fetch_full_text: bool = False

    @field_validator("arxiv_id", mode="before")
    @classmethod
    def normalize_arxiv_id(cls, value: Optional[str]) -> Optional[str]:
        # валидируем id заранее, чтобы не ходить в arxiv с мусорным запросом.
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("arxiv_id must be a string.")
        normalized = value.strip()
        if not normalized:
            return None
        if not is_valid_arxiv_id(normalized):
            raise ValueError(
                "Invalid arxiv_id format. Expected new style (2301.12345) or old style (math/0303001)."
            )
        return normalized

    @field_validator("query", mode="before")
    @classmethod
    def normalize_query(cls, value: Optional[str]) -> Optional[str]:
        # приводим query к чистому виду, пустую строку считаем отсутствием поля.
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("query must be a string.")
        normalized = value.strip()
        return normalized or None

    @model_validator(mode="after")
    def validate_source(self):
        has_id = bool(self.arxiv_id)
        has_query = bool(self.query and self.query.strip())
        if has_id == has_query:
            raise ValueError("Provide exactly one of 'arxiv_id' or 'query'.")
        return self


class ArticleResponse(BaseModel):
    arxiv_id: str
    title: str
    authors: list[str]
    abstract: str
    categories: list[str]
    published: str
    pdf_url: Optional[str] = None
    full_text: Optional[str] = None
    text_length: int = 0


class FetchResponse(BaseModel):
    articles: list[ArticleResponse]
    total: int


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/fetch", response_model=FetchResponse)
async def fetch_articles(payload: FetchRequest) -> FetchResponse:
    # единая точка входа: сначала берем метаданные, потом при необходимости pdf-текст.
    params = build_arxiv_params(payload)
    xml_text = await fetch_arxiv_feed(params)
    try:
        articles = parse_arxiv_feed(xml_text)
    except ValueError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    if payload.arxiv_id and not articles:
        raise HTTPException(status_code=404, detail=f"Article '{payload.arxiv_id}' was not found.")

    if payload.fetch_full_text and articles:
        # полный текст достаем отдельно, чтобы базовый сценарий оставался быстрым.
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
            for article in articles:
                if not article.pdf_url:
                    continue
                try:
                    article.full_text = await fetch_pdf_text(client, article.pdf_url)
                    article.text_length = len(article.full_text or "")
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "Unable to fetch full text for arXiv ID %s: %s",
                        article.arxiv_id,
                        exc,
                    )
                    article.full_text = None
                    article.text_length = 0
    else:
        for article in articles:
            article.full_text = None
            article.text_length = 0

    return FetchResponse(articles=articles, total=len(articles))


def build_arxiv_params(payload: FetchRequest) -> dict[str, str | int]:
    # для query без префикса используем all:, чтобы поиск был предсказуемым.
    if payload.arxiv_id:
        return {"id_list": payload.arxiv_id.strip()}

    query = payload.query.strip()
    if ":" not in query:
        query = f"all:{query}"
    return {"search_query": query, "max_results": payload.max_results}


async def fetch_arxiv_feed(params: dict[str, str | int]) -> str:
    try:
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
            response = await client.get(ARXIV_API_URL, params=params, follow_redirects=True)
    except httpx.TimeoutException as exc:
        raise HTTPException(status_code=504, detail=f"arXiv API request timed out: {exc}") from exc
    except httpx.RequestError as exc:
        raise HTTPException(status_code=502, detail=f"Failed to fetch data from arXiv: {exc}") from exc

    if response.status_code == 404:
        raise HTTPException(status_code=404, detail="Requested article was not found on arXiv.")
    if response.status_code == 429:
        raise HTTPException(status_code=503, detail="arXiv API rate limit reached. Try again later.")

    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Unexpected arXiv API response: {response.status_code}",
        ) from exc
    return response.text


def parse_arxiv_feed(xml_text: str) -> list[ArticleResponse]:
    # arxiv отдает atom xml, поэтому вручную извлекаем нужные поля из entry.
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise ValueError(f"Invalid XML received from arXiv: {exc}") from exc

    entries = root.findall("atom:entry", NAMESPACES)
    articles: list[ArticleResponse] = []
    for entry in entries:
        article = parse_entry(entry)
        if article:
            articles.append(article)
    return articles


def parse_entry(entry: ET.Element) -> Optional[ArticleResponse]:
    # если id не извлечен, запись пропускаем как неконсистентную.
    entry_id_raw = (entry.findtext("atom:id", default="", namespaces=NAMESPACES) or "").strip()
    arxiv_id = extract_arxiv_id(entry_id_raw)
    if not arxiv_id:
        return None

    title = normalize_whitespace(entry.findtext("atom:title", default="", namespaces=NAMESPACES))
    abstract = normalize_whitespace(entry.findtext("atom:summary", default="", namespaces=NAMESPACES))
    authors = [
        normalize_whitespace(author.findtext("atom:name", default="", namespaces=NAMESPACES))
        for author in entry.findall("atom:author", NAMESPACES)
    ]
    authors = [author for author in authors if author]

    categories = sorted(
        {
            category.attrib.get("term", "").strip()
            for category in entry.findall("atom:category", NAMESPACES)
            if category.attrib.get("term", "").strip()
        }
    )

    published_raw = (entry.findtext("atom:published", default="", namespaces=NAMESPACES) or "").strip()
    published = normalize_published_date(published_raw)
    pdf_url = extract_pdf_url(entry, arxiv_id)

    return ArticleResponse(
        arxiv_id=arxiv_id,
        title=title,
        authors=authors,
        abstract=abstract,
        categories=categories,
        published=published,
        pdf_url=pdf_url,
        full_text=None,
        text_length=0,
    )


def extract_arxiv_id(entry_id: str) -> str:
    # поддерживаем форматы вида 2301.12345v2 и math/0303001v1.
    if not entry_id:
        return ""
    normalized = entry_id.rstrip("/")
    if "/abs/" in normalized:
        value = normalized.split("/abs/", 1)[1]
    else:
        value = normalized.split("/")[-1]
    match = ID_VERSION_PATTERN.match(value)
    return match.group(1) if match else value


def extract_pdf_url(entry: ET.Element, arxiv_id: str) -> str:
    # сначала пытаемся взять ссылку из atom:link, иначе строим дефолтный url.
    for link in entry.findall("atom:link", NAMESPACES):
        href = link.attrib.get("href", "").strip()
        if not href:
            continue

        title = link.attrib.get("title", "").strip().lower()
        media_type = link.attrib.get("type", "").strip().lower()
        if title == "pdf" or media_type == "application/pdf" or "/pdf/" in href:
            return href

    return f"https://arxiv.org/pdf/{arxiv_id}.pdf"


def normalize_published_date(raw_date: str) -> str:
    if not raw_date:
        return ""
    try:
        parsed = datetime.fromisoformat(raw_date.replace("Z", "+00:00"))
        return parsed.date().isoformat()
    except ValueError:
        return raw_date[:10]


def normalize_whitespace(value: str) -> str:
    return " ".join(value.split())


def is_valid_arxiv_id(value: str) -> bool:
    return bool(NEW_ARXIV_ID_PATTERN.fullmatch(value) or OLD_ARXIV_ID_PATTERN.fullmatch(value))


async def fetch_pdf_text(client: httpx.AsyncClient, pdf_url: str) -> str:
    response = await client.get(pdf_url, follow_redirects=True)
    response.raise_for_status()
    return extract_text_from_pdf(response.content)


def extract_text_from_pdf(pdf_bytes: bytes) -> str:
    # читаем только первые MAX_PDF_PAGES страниц для контроля времени и размера.
    try:
        from pypdf import PdfReader
    except ModuleNotFoundError:
        try:
            from PyPDF2 import PdfReader  # type: ignore[assignment]
        except ModuleNotFoundError as exc:
            raise RuntimeError("Install 'pypdf' (or 'PyPDF2') to enable full text extraction.") from exc

    reader = PdfReader(io.BytesIO(pdf_bytes))
    page_count = min(len(reader.pages), MAX_PDF_PAGES)
    text_parts: list[str] = []
    for index in range(page_count):
        page = reader.pages[index]
        text = page.extract_text() or ""
        text = text.strip()
        if text:
            text_parts.append(text)
    return "\n\n".join(text_parts).strip()
