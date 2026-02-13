import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from tests.conftest import load_module

analyzer = load_module("analyzer_app", "analyzer-service/app.py")


def test_build_user_prompt_truncates_full_text_to_50000() -> None:
    oversized_text = "Z" * (analyzer.MAX_FULL_TEXT_CHARS + 150)
    article = analyzer.ArticleInput(
        arxiv_id="2301.12345",
        title="Title",
        abstract="Abstract",
        full_text=oversized_text,
        categories=["cs.AI"],
    )

    prompt = analyzer.build_user_prompt(article)
    assert f"[TRUNCATED to {analyzer.MAX_FULL_TEXT_CHARS} chars]" in prompt
    assert prompt.count("Z") == analyzer.MAX_FULL_TEXT_CHARS


def test_parse_json_from_llm_content_supports_markdown_fences() -> None:
    content = """```json
{"analysis": {"main_topic":"ML","methodology":"Transformer","key_findings":[],"techniques":[],"category":{"domain":"Computer Science","subcategory":"Machine Learning","complexity":"Advanced","article_type":"Theory"},"summary":{"brief":"A. B.","key_points":["p1","p2","p3"]}}, "confidence": 0.8}
```"""
    parsed = analyzer.parse_json_from_llm_content(content)
    assert isinstance(parsed, dict)
    assert parsed["confidence"] == 0.8


def test_parse_json_from_llm_content_raises_on_invalid_json() -> None:
    with pytest.raises(HTTPException):
        analyzer.parse_json_from_llm_content("not a json payload")


def test_llm_structured_output_validation_rejects_invalid_confidence() -> None:
    with pytest.raises(ValidationError):
        analyzer.LLMStructuredOutput.model_validate(
            {
                "analysis": {
                    "main_topic": "Topic",
                    "methodology": "Method",
                    "key_findings": ["f1"],
                    "techniques": ["t1"],
                    "category": {
                        "domain": "Computer Science",
                        "subcategory": "Machine Learning",
                        "complexity": "Advanced",
                        "article_type": "Theory",
                    },
                    "summary": {
                        "brief": "One. Two.",
                        "key_points": ["p1", "p2", "p3"],
                    },
                },
                "confidence": 1.5,
            }
        )


def test_mock_structured_output_has_valid_schema() -> None:
    article = analyzer.ArticleInput(
        arxiv_id="2301.12345",
        title="A Survey of Machine Learning Methods",
        abstract="We review methods and compare results in several tasks.",
        categories=["cs.LG"],
    )
    result = analyzer.build_mock_structured_output(article)
    assert result.confidence >= 0.0
    assert result.confidence <= 1.0
    assert result.analysis.category.domain == "Computer Science"
    assert len(result.analysis.summary.key_points) >= 3


def test_ensure_llm_configured_allows_mock_mode_without_key() -> None:
    settings = analyzer.LLMSettings(
        base_url="https://example.com",
        chat_completions_path="/chat/completions",
        model="mock-model",
        api_key="",
        use_mock=True,
        timeout_seconds=30.0,
        openrouter_referer=None,
        openrouter_title=None,
        cache_ttl_seconds=60,
        cache_max_items=10,
    )
    analyzer.ensure_llm_configured(settings)
