import pytest
from pydantic import ValidationError

from tests.conftest import load_module

fetcher = load_module("fetcher_app", "fetcher-service/app.py")

SAMPLE_XML = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">
  <entry>
    <id>http://arxiv.org/abs/2301.12345v2</id>
    <updated>2023-01-20T01:23:45Z</updated>
    <published>2023-01-15T10:00:00Z</published>
    <title>
      Test   Paper   Title
    </title>
    <summary>
      This is a sample abstract.
    </summary>
    <author><name>Author One</name></author>
    <author><name>Author Two</name></author>
    <link rel="alternate" type="text/html" href="http://arxiv.org/abs/2301.12345v2" />
    <link title="pdf" rel="related" type="application/pdf" href="https://arxiv.org/pdf/2301.12345v2" />
    <category term="cs.AI" scheme="http://arxiv.org/schemas/atom"/>
    <category term="cs.LG" scheme="http://arxiv.org/schemas/atom"/>
  </entry>
</feed>
"""


def test_parse_arxiv_feed_extracts_metadata() -> None:
    articles = fetcher.parse_arxiv_feed(SAMPLE_XML)
    assert len(articles) == 1

    article = articles[0]
    assert article.arxiv_id == "2301.12345"
    assert article.title == "Test Paper Title"
    assert article.authors == ["Author One", "Author Two"]
    assert article.abstract == "This is a sample abstract."
    assert article.categories == ["cs.AI", "cs.LG"]
    assert article.published == "2023-01-15"
    assert article.pdf_url == "https://arxiv.org/pdf/2301.12345v2"


def test_fetch_request_rejects_invalid_arxiv_id() -> None:
    with pytest.raises(ValidationError):
        fetcher.FetchRequest(arxiv_id="invalid id", fetch_full_text=False)


def test_fetch_request_accepts_old_style_arxiv_id() -> None:
    payload = fetcher.FetchRequest(arxiv_id="math/0303001", fetch_full_text=False)
    assert payload.arxiv_id == "math/0303001"
