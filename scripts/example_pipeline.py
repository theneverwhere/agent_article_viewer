import argparse
import asyncio
import json
from typing import Any

import httpx

DEFAULT_FETCHER_URL = "http://localhost:8001"
DEFAULT_ANALYZER_URL = "http://localhost:8002"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run fetch + analyze pipeline.")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--arxiv-id", type=str, help="arXiv ID, e.g. 2301.12345")
    source.add_argument("--query", type=str, help="Search query, e.g. machine learning")

    parser.add_argument("--max-results", type=int, default=3, help="Max results for query mode")
    parser.add_argument("--fetch-full-text", action="store_true", help="Fetch full text from PDF")
    parser.add_argument("--batch", action="store_true", help="Use /batch-analyze endpoint")
    parser.add_argument("--max-concurrent", type=int, default=3, help="Batch concurrency")
    parser.add_argument("--fetcher-url", type=str, default=DEFAULT_FETCHER_URL, help="Fetcher base URL")
    parser.add_argument("--analyzer-url", type=str, default=DEFAULT_ANALYZER_URL, help="Analyzer base URL")
    return parser.parse_args()


def build_fetch_payload(args: argparse.Namespace) -> dict[str, Any]:
    # формируем payload под оба сценария fetch: по id или по query.
    if args.arxiv_id:
        return {"arxiv_id": args.arxiv_id, "fetch_full_text": args.fetch_full_text}
    return {
        "query": args.query,
        "max_results": args.max_results,
        "fetch_full_text": args.fetch_full_text,
    }


def to_analyzer_input(article: dict[str, Any]) -> dict[str, Any]:
    return {
        "arxiv_id": article.get("arxiv_id", ""),
        "title": article.get("title", ""),
        "abstract": article.get("abstract", ""),
        "full_text": article.get("full_text"),
        "categories": article.get("categories", []),
    }


async def run_pipeline(args: argparse.Namespace) -> None:
    # сначала получаем статьи из fetcher, потом отправляем их в analyzer.
    fetch_payload = build_fetch_payload(args)

    async with httpx.AsyncClient(timeout=120.0) as client:
        fetch_response = await client.post(f"{args.fetcher_url.rstrip('/')}/fetch", json=fetch_payload)
        fetch_response.raise_for_status()
        fetch_data = fetch_response.json()
        articles = fetch_data.get("articles", [])
        if not articles:
            print("No articles found.")
            return

        analyzer_articles = [to_analyzer_input(article) for article in articles]

        if args.batch:
            # batch-режим уменьшает накладные расходы на множестве статей.
            analyze_payload = {"articles": analyzer_articles, "max_concurrent": args.max_concurrent}
            analyze_response = await client.post(
                f"{args.analyzer_url.rstrip('/')}/batch-analyze",
                json=analyze_payload,
            )
            analyze_response.raise_for_status()
            print(json.dumps(analyze_response.json(), ensure_ascii=False, indent=2))
            return

        results = []
        for article in analyzer_articles:
            analyze_response = await client.post(f"{args.analyzer_url.rstrip('/')}/analyze", json=article)
            analyze_response.raise_for_status()
            results.append(analyze_response.json())
        print(json.dumps({"results": results, "total": len(results)}, ensure_ascii=False, indent=2))


def main() -> None:
    args = parse_args()
    asyncio.run(run_pipeline(args))


if __name__ == "__main__":
    main()
