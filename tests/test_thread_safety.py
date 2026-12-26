from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date
import threading
from typing import List

from kobo_digest import article_extractor, fetcher_bbc_zh, fetcher_cctv, fetcher_hn, fetcher_tldr
from kobo_digest.article_extractor import (
    extract_article_xhtml,
    fetch_html_batch,
    parse_html_document,
    parse_html_fragment,
    sanitize_fragment_to_xhtml,
)


def test_fetch_html_batch_preserves_order_and_skips_none(monkeypatch):
    calls: List[tuple[str, int]] = []
    lock = threading.Lock()

    def fake_fetch_html(_session, url: str, timeout: int = 12):
        with lock:
            calls.append((url, timeout))
        return f"<html><body>{url}</body></html>"

    monkeypatch.setattr(article_extractor, "fetch_html", fake_fetch_html)

    assert fetch_html_batch([]) == []

    urls = ["https://a.example/1", None, "", "https://b.example/2", "https://c.example/3"]
    results = fetch_html_batch(urls, timeout=15, max_workers=4)
    assert results == [
        "<html><body>https://a.example/1</body></html>",
        None,
        None,
        "<html><body>https://b.example/2</body></html>",
        "<html><body>https://c.example/3</body></html>",
    ]
    assert sorted(calls) == [
        ("https://a.example/1", 15),
        ("https://b.example/2", 15),
        ("https://c.example/3", 15),
    ]

    # Single-worker path produces identical results.
    assert fetch_html_batch(["https://solo.example"], timeout=9, max_workers=1) == [
        "<html><body>https://solo.example</body></html>"
    ]


def test_concurrent_html_parsing_and_extraction_is_thread_safe():
    sample_doc = (
        "<!DOCTYPE html><html><head><title>Sample</title></head><body>"
        "<article><h1>Test Heading</h1>"
        "<p>" + ("Readable article content for concurrency testing. " * 20) + "</p>"
        "</article></body></html>"
    )
    sample_frag = "<p>Hello <b>world</b></p>\n<script>bad()</script>\n<p>Second paragraph.</p>"

    def _worker(idx: int) -> tuple[str, str]:
        doc = parse_html_document(sample_doc)
        assert doc.xpath("//h1/text()") == ["Test Heading"]

        frag = parse_html_fragment(sample_frag)
        assert len(frag) >= 2

        sanitized, words = sanitize_fragment_to_xhtml(sample_frag)
        assert "<script" not in sanitized
        assert words >= 4

        extracted, ext_words = extract_article_xhtml(
            sample_doc,
            f"https://example.com/article/{idx}",
            min_chars=50,
        )
        assert "Readable article content" in extracted
        assert ext_words > 20
        return sanitized, extracted

    with ThreadPoolExecutor(max_workers=8) as pool:
        outputs = list(pool.map(_worker, range(24)))

    assert len(outputs) == 24


def test_bbc_zh_fetcher_parses_only_on_calling_thread(monkeypatch):
    caller_thread = threading.current_thread()
    parse_threads: List[threading.Thread] = []

    sample_rss = b"""\
<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
  <item>
    <title>Story 1</title>
    <link>https://www.bbc.com/zhongwen/articles/c111/trad</link>
    <pubDate>Fri, 25 Dec 2026 04:00:00 GMT</pubDate>
  </item>
  <item>
    <title>Story 2</title>
    <link>https://www.bbc.com/zhongwen/articles/c222/trad</link>
    <pubDate>Fri, 25 Dec 2026 03:00:00 GMT</pubDate>
  </item>
</channel></rss>
"""

    class _FakeResp:
        content = sample_rss

        def raise_for_status(self):
            return None

    body_text = "这是一段用于测试简体中文新闻正文提取的长段落内容，确保字符数量达到最低要求。" * 10
    fake_page = f"<html><body><article><h1>简体标题</h1><p>{body_text}</p></article></body></html>"

    monkeypatch.setattr(
        "kobo_digest.fetcher_bbc_zh.requests.Session.get",
        lambda self, *args, **kwargs: _FakeResp(),
    )
    monkeypatch.setattr(
        article_extractor,
        "fetch_html",
        lambda _session, _url, timeout=12: fake_page,
    )

    real_extract = fetcher_bbc_zh.extract_article_xhtml

    def _spy_extract(*args, **kwargs):
        parse_threads.append(threading.current_thread())
        return real_extract(*args, **kwargs)

    monkeypatch.setattr(fetcher_bbc_zh, "extract_article_xhtml", _spy_extract)

    digest = fetcher_bbc_zh.fetch_bbc_zh_digest(
        digest_date=date(2026, 12, 25),
        max_articles=1,
        max_workers=4,
    )
    assert digest is not None
    assert len(digest.articles) == 1
    assert digest.articles[0].title == "简体标题"
    # Parsing happened on the calling thread and stopped early after max_articles=1.
    assert parse_threads == [caller_thread]


def test_tldr_cctv_and_hn_fetchers_parse_on_calling_thread(monkeypatch):
    caller_thread = threading.current_thread()

    # Verify TLDR parses linked articles on the calling thread.
    tldr_threads: List[threading.Thread] = []
    real_tldr_extract = fetcher_tldr.extract_article_xhtml

    def _spy_tldr_extract(*args, **kwargs):
        tldr_threads.append(threading.current_thread())
        return real_tldr_extract(*args, **kwargs)

    monkeypatch.setattr(fetcher_tldr, "extract_article_xhtml", _spy_tldr_extract)
    monkeypatch.setattr(
        fetcher_tldr,
        "fetch_html_batch",
        lambda urls, **kwargs: [
            "<html><body><article><p>" + ("Full TLDR linked article body. " * 20) + "</p></article></body></html>"
            for _ in urls
        ],
    )

    class _FakeTldrResp:
        status_code = 200
        text = """\
<html><body><section>
  <header><h3>Big Tech</h3></header>
  <article>
    <a href="https://example.com/post"><h3>Example Story (3 minute read)</h3></a>
    <div class="newsletter-html">Summary text.</div>
  </article>
</section></body></html>
"""

        def raise_for_status(self):
            return None

    monkeypatch.setattr(
        "kobo_digest.fetcher_tldr.requests.Session.get",
        lambda self, *args, **kwargs: _FakeTldrResp(),
    )
    tldr_digest = fetcher_tldr.fetch_tldr_digest(
        digest_date=date(2026, 12, 25),
        max_articles=1,
        max_workers=4,
        exact_date=True,
    )
    assert tldr_digest is not None
    assert len(tldr_digest.articles) == 1
    assert tldr_threads == [caller_thread]

    # Verify CCTV parses articles on the calling thread.
    cctv_threads: List[threading.Thread] = []
    real_cctv_extract = fetcher_cctv.extract_cctv_article_html

    def _spy_cctv_extract(*args, **kwargs):
        cctv_threads.append(threading.current_thread())
        return real_cctv_extract(*args, **kwargs)

    monkeypatch.setattr(fetcher_cctv, "extract_cctv_article_html", _spy_cctv_extract)
    long_zh = "人工智能大模型在多模态理解与自然语言生成方面取得了显著进展，科研团队通过大量实验验证了模型能力。" * 6
    cctv_html = (
        f"<!DOCTYPE html><html><body><div id='title_area'><h1>测试新闻</h1></div>"
        f"<div id='content_area'><p>{long_zh}</p></div></body></html>"
    )
    monkeypatch.setattr(
        fetcher_cctv,
        "fetch_html_batch",
        lambda urls, **kwargs: [cctv_html for _ in urls],
    )

    class _FakeCctvResp:
        content = (
            'china({"data":{"list":[{"title":"测试新闻",'
            '"url":"https://news.cctv.com/2026/12/25/ARTI123.shtml",'
            '"focus_date":"2026-12-25 08:00:00"}]}});'
        ).encode("utf-8")

        def raise_for_status(self):
            return None

    monkeypatch.setattr(
        "kobo_digest.fetcher_cctv.requests.Session.get",
        lambda self, *args, **kwargs: _FakeCctvResp(),
    )
    cctv_digest = fetcher_cctv.fetch_cctv_digest(
        digest_date=date(2026, 12, 25),
        max_articles=1,
        max_workers=4,
        channels=(("国内", "https://news.cctv.com/fake.jsonp"),),
    )
    assert cctv_digest is not None
    assert len(cctv_digest.articles) == 1
    assert cctv_threads == [caller_thread]

    # Verify HN parses story bodies on the calling thread.
    hn_threads: List[threading.Thread] = []
    real_hn_extract = fetcher_hn.extract_article_xhtml

    def _spy_hn_extract(*args, **kwargs):
        hn_threads.append(threading.current_thread())
        return real_hn_extract(*args, **kwargs)

    monkeypatch.setattr(fetcher_hn, "extract_article_xhtml", _spy_hn_extract)
    monkeypatch.setattr(
        fetcher_hn,
        "fetch_html_batch",
        lambda urls, **kwargs: [
            "<html><body><article><p>" + ("Detailed Hacker News article body. " * 20) + "</p></article></body></html>"
            for _ in urls
        ],
    )

    class _FakeHnTopResp:
        def raise_for_status(self):
            return None

        def json(self):
            return [101]

    monkeypatch.setattr(
        "kobo_digest.fetcher_hn.requests.Session.get",
        lambda self, *args, **kwargs: _FakeHnTopResp(),
    )
    monkeypatch.setattr(
        fetcher_hn,
        "_fetch_hn_item",
        lambda _session, sid: {
            "id": sid,
            "type": "story",
            "title": "HN Story",
            "url": "https://example.com/hn-story",
            "by": "alice",
            "score": 100,
            "descendants": 0,
        },
    )
    hn_digest = fetcher_hn.fetch_hn_digest(
        digest_date=date(2026, 12, 25),
        max_articles=1,
        max_workers=4,
        max_comment_threads=0,
    )
    assert len(hn_digest.articles) == 1
    assert hn_threads == [caller_thread]
