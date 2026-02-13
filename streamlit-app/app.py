import os
from typing import Any, Optional

import httpx
import streamlit as st

HTTP_TIMEOUT_SECONDS = 120.0


def init_state() -> None:
    if "articles" not in st.session_state:
        st.session_state["articles"] = []
    if "single_result" not in st.session_state:
        st.session_state["single_result"] = None
    if "batch_result" not in st.session_state:
        st.session_state["batch_result"] = None
    if "last_error" not in st.session_state:
        st.session_state["last_error"] = None


def parse_error_detail(response: httpx.Response) -> str:
    try:
        payload = response.json()
        if isinstance(payload, dict):
            detail = payload.get("detail") or payload.get("error")
            if isinstance(detail, dict):
                return str(detail.get("message", detail))
            if detail:
                return str(detail)
    except ValueError:
        pass
    return response.text.strip() or f"HTTP {response.status_code}"


def api_get(base_url: str, path: str) -> dict[str, Any]:
    url = f"{base_url.rstrip('/')}{path}"
    try:
        with httpx.Client(timeout=HTTP_TIMEOUT_SECONDS) as client:
            response = client.get(url)
    except httpx.TimeoutException as exc:
        raise RuntimeError(f"таймаут запроса: {exc}") from exc
    except httpx.HTTPError as exc:
        raise RuntimeError(f"ошибка сети: {exc}") from exc

    if response.status_code >= 400:
        raise RuntimeError(parse_error_detail(response))
    try:
        data = response.json()
    except ValueError as exc:
        raise RuntimeError("сервис вернул невалидный json") from exc
    if not isinstance(data, dict):
        raise RuntimeError("ожидался json-объект в ответе сервиса")
    return data


def api_post(base_url: str, path: str, payload: dict[str, Any]) -> dict[str, Any]:
    url = f"{base_url.rstrip('/')}{path}"
    try:
        with httpx.Client(timeout=HTTP_TIMEOUT_SECONDS) as client:
            response = client.post(url, json=payload)
    except httpx.TimeoutException as exc:
        raise RuntimeError(f"таймаут запроса: {exc}") from exc
    except httpx.HTTPError as exc:
        raise RuntimeError(f"ошибка сети: {exc}") from exc

    if response.status_code >= 400:
        raise RuntimeError(parse_error_detail(response))
    try:
        data = response.json()
    except ValueError as exc:
        raise RuntimeError("сервис вернул невалидный json") from exc
    if not isinstance(data, dict):
        raise RuntimeError("ожидался json-объект в ответе сервиса")
    return data


def to_analyzer_payload(article: dict[str, Any]) -> dict[str, Any]:
    # передаем в analyzer только поля его контракта.
    return {
        "arxiv_id": article.get("arxiv_id", ""),
        "title": article.get("title", ""),
        "abstract": article.get("abstract", ""),
        "full_text": article.get("full_text"),
        "categories": article.get("categories", []),
    }


def short_title(value: str, max_len: int = 70) -> str:
    cleaned = value.strip()
    if len(cleaned) <= max_len:
        return cleaned
    return f"{cleaned[:max_len - 1]}…"


def render_health(fetcher_url: str, analyzer_url: str) -> None:
    st.subheader("Проверка сервисов")
    left, right = st.columns(2)

    with left:
        st.markdown("**fetcher-service**")
        try:
            data = api_get(fetcher_url, "/health")
            st.success(f"ok: {data}")
        except RuntimeError as exc:
            st.error(str(exc))

    with right:
        st.markdown("**analyzer-service**")
        try:
            data = api_get(analyzer_url, "/health")
            st.success(f"ok: {data}")
        except RuntimeError as exc:
            st.error(str(exc))


def render_article_preview(article: dict[str, Any], index: int) -> None:
    article_id = article.get("arxiv_id", f"article-{index}")
    title = article.get("title", "Без названия")

    with st.expander(f"{article_id}: {short_title(title, 90)}", expanded=False):
        c1, c2 = st.columns(2)
        with c1:
            st.write(f"**Дата публикации:** {article.get('published', '-')}")
            st.write(f"**Категории:** {', '.join(article.get('categories', [])) or '-'}")
        with c2:
            st.write(f"**Авторы:** {', '.join(article.get('authors', [])) or '-'}")
            pdf_url = article.get("pdf_url")
            if pdf_url:
                st.write(f"**PDF:** {pdf_url}")

        st.markdown("**Аннотация**")
        st.write(article.get("abstract", ""))

        full_text = article.get("full_text")
        if full_text:
            st.markdown("**Фрагмент полного текста**")
            st.text_area(
                label=f"full_text_{article_id}",
                value=full_text[:3000],
                height=220,
                key=f"full_text_preview_{index}",
            )


def render_analysis_card(result: dict[str, Any], show_raw: bool) -> None:
    analysis = result.get("analysis", {})
    category = analysis.get("category", {})
    summary = analysis.get("summary", {})

    st.write(f"**arXiv ID:** {result.get('arxiv_id', '-')}")
    st.write(f"**Confidence:** {result.get('confidence', '-')}")
    st.write(f"**Время анализа:** {result.get('analysis_timestamp', '-')}")

    st.markdown("**Основная тема**")
    st.write(analysis.get("main_topic", "-"))
    st.markdown("**Методология**")
    st.write(analysis.get("methodology", "-"))

    st.markdown("**Категоризация**")
    st.write(
        f"domain: {category.get('domain', '-')}, "
        f"subcategory: {category.get('subcategory', '-')}, "
        f"complexity: {category.get('complexity', '-')}, "
        f"article_type: {category.get('article_type', '-')}"
    )

    st.markdown("**Ключевые выводы**")
    for item in analysis.get("key_findings", []):
        st.markdown(f"- {item}")

    st.markdown("**Техники/алгоритмы**")
    for item in analysis.get("techniques", []):
        st.markdown(f"- {item}")

    st.markdown("**Краткое резюме**")
    st.write(summary.get("brief", "-"))
    for point in summary.get("key_points", []):
        st.markdown(f"- {point}")

    if show_raw:
        st.markdown("**Raw JSON**")
        st.json(result)


def handle_fetch_by_id(fetcher_url: str) -> None:
    with st.form("fetch_by_id_form"):
        arxiv_id = st.text_input("arXiv ID", value="2301.12345")
        fetch_full_text = st.checkbox("Загрузить текст из PDF (до 10 страниц)", value=False)
        submitted = st.form_submit_button("Получить статью")

    if not submitted:
        return

    payload = {"arxiv_id": arxiv_id.strip(), "fetch_full_text": fetch_full_text}
    try:
        result = api_post(fetcher_url, "/fetch", payload)
        st.session_state["articles"] = result.get("articles", [])
        st.session_state["single_result"] = None
        st.session_state["batch_result"] = None
        st.session_state["last_error"] = None
        st.success(f"Загружено статей: {result.get('total', 0)}")
    except RuntimeError as exc:
        st.session_state["last_error"] = str(exc)
        st.error(str(exc))


def handle_fetch_by_query(fetcher_url: str) -> None:
    with st.form("fetch_by_query_form"):
        query = st.text_input("Поисковый запрос", value="machine learning")
        max_results = st.slider("Максимум статей", min_value=1, max_value=20, value=5)
        fetch_full_text = st.checkbox("Загрузить текст из PDF (до 10 страниц)", value=False)
        submitted = st.form_submit_button("Найти статьи")

    if not submitted:
        return

    payload = {
        "query": query.strip(),
        "max_results": max_results,
        "fetch_full_text": fetch_full_text,
    }
    try:
        result = api_post(fetcher_url, "/fetch", payload)
        st.session_state["articles"] = result.get("articles", [])
        st.session_state["single_result"] = None
        st.session_state["batch_result"] = None
        st.session_state["last_error"] = None
        st.success(f"Найдено статей: {result.get('total', 0)}")
    except RuntimeError as exc:
        st.session_state["last_error"] = str(exc)
        st.error(str(exc))


def render_fetch_section(fetcher_url: str) -> None:
    st.subheader("1) Получение статей из arXiv")
    tab_id, tab_query = st.tabs(["По arXiv ID", "По запросу"])

    with tab_id:
        handle_fetch_by_id(fetcher_url)
    with tab_query:
        handle_fetch_by_query(fetcher_url)

    articles = st.session_state.get("articles", [])
    if not articles:
        st.info("Пока нет статей. Выполните fetch по ID или query.")
        return

    summary_rows = []
    for article in articles:
        summary_rows.append(
            {
                "arxiv_id": article.get("arxiv_id", ""),
                "title": article.get("title", ""),
                "published": article.get("published", ""),
                "categories": ", ".join(article.get("categories", [])),
                "text_length": article.get("text_length", 0),
            }
        )
    st.dataframe(summary_rows, use_container_width=True)

    for index, article in enumerate(articles):
        render_article_preview(article, index)


def render_analyze_single(analyzer_url: str, show_raw: bool) -> None:
    articles = st.session_state.get("articles", [])
    if not articles:
        st.info("Сначала получите статьи в блоке выше.")
        return

    options = [f"{a.get('arxiv_id', '-')}: {short_title(a.get('title', ''))}" for a in articles]
    selected = st.selectbox("Выберите статью", options=options, index=0)
    selected_index = options.index(selected)
    selected_article = articles[selected_index]

    if st.button("Анализировать выбранную статью", use_container_width=True):
        payload = to_analyzer_payload(selected_article)
        try:
            result = api_post(analyzer_url, "/analyze", payload)
            st.session_state["single_result"] = result
            st.session_state["last_error"] = None
        except RuntimeError as exc:
            st.session_state["single_result"] = None
            st.session_state["last_error"] = str(exc)
            st.error(str(exc))

    result = st.session_state.get("single_result")
    if result:
        st.success("Анализ готов")
        render_analysis_card(result, show_raw=show_raw)


def render_analyze_batch(analyzer_url: str, show_raw: bool) -> None:
    articles = st.session_state.get("articles", [])
    if not articles:
        st.info("Сначала получите статьи в блоке выше.")
        return

    max_concurrent = st.slider("Параллелизм batch-анализа", min_value=1, max_value=10, value=3)
    if st.button("Анализировать все статьи пакетом", use_container_width=True):
        payload = {
            "articles": [to_analyzer_payload(article) for article in articles],
            "max_concurrent": max_concurrent,
        }
        try:
            result = api_post(analyzer_url, "/batch-analyze", payload)
            st.session_state["batch_result"] = result
            st.session_state["last_error"] = None
        except RuntimeError as exc:
            st.session_state["batch_result"] = None
            st.session_state["last_error"] = str(exc)
            st.error(str(exc))

    result = st.session_state.get("batch_result")
    if not result:
        return

    st.success(
        f"Готово: total={result.get('total', 0)}, "
        f"succeeded={result.get('succeeded', 0)}, "
        f"failed={result.get('failed', 0)}"
    )

    for idx, item in enumerate(result.get("results", [])):
        if "analysis" in item:
            with st.expander(f"[OK] {item.get('arxiv_id', idx)}", expanded=False):
                render_analysis_card(item, show_raw=show_raw)
        else:
            with st.expander(f"[ERROR] {item.get('arxiv_id', idx)}", expanded=False):
                st.error(item.get("error", "unknown error"))
                if show_raw:
                    st.json(item)


def render_analyze_section(analyzer_url: str, show_raw: bool) -> None:
    st.subheader("2) Анализ статей")
    mode = st.radio("Режим анализа", options=["Одна статья", "Пакет"], horizontal=True)
    if mode == "Одна статья":
        render_analyze_single(analyzer_url, show_raw=show_raw)
    else:
        render_analyze_batch(analyzer_url, show_raw=show_raw)


def main() -> None:
    st.set_page_config(
        page_title="arXiv Analyzer Demo",
        page_icon="📚",
        layout="wide",
    )
    init_state()

    default_fetcher = os.getenv("FETCHER_URL", "http://localhost:8001")
    default_analyzer = os.getenv("ANALYZER_URL", "http://localhost:8002")

    st.title("Система анализа научных публикаций")
    st.caption("Демо UI: получение статей из arXiv и анализ через LLM в 2 шага.")

    with st.sidebar:
        st.header("Настройки")
        fetcher_url = st.text_input("Fetcher URL", value=default_fetcher)
        analyzer_url = st.text_input("Analyzer URL", value=default_analyzer)
        show_raw = st.checkbox("Показывать raw JSON", value=False)
        if st.button("Сбросить текущие результаты"):
            st.session_state["articles"] = []
            st.session_state["single_result"] = None
            st.session_state["batch_result"] = None
            st.session_state["last_error"] = None
            st.rerun()

        if st.button("Проверить health сервисов"):
            render_health(fetcher_url=fetcher_url, analyzer_url=analyzer_url)

    render_fetch_section(fetcher_url=fetcher_url)
    st.divider()
    render_analyze_section(analyzer_url=analyzer_url, show_raw=show_raw)

    if st.session_state.get("last_error"):
        st.warning(f"Последняя ошибка: {st.session_state['last_error']}")


if __name__ == "__main__":
    main()
