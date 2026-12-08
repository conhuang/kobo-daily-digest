from __future__ import annotations

from datetime import date
from pathlib import Path
from xml.etree import ElementTree as ET
import zipfile

from kobo_digest.article_extractor import clean_url
from kobo_digest.epub_builder import build_epub
from kobo_digest.fetcher_tldr import (
    parse_rss_issue_links,
    parse_tldr_issue_html,
    strip_non_bmp_and_emoji,
)
from kobo_digest.models import Article, Digest

SAMPLE_RSS = """\
<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
  <item><title>Issue 2</title><link>https://tldr.tech/tech/2026-11-26</link></item>
  <item><title>Issue 1</title><link>https://tldr.tech/tech/2026-11-25</link></item>
</channel></rss>
"""

SAMPLE_ISSUE_HTML = """\
<html><body>
  <section>
    <header><h3>Together With</h3></header>
    <article>
      <a href="https://sponsor.example.com/?utm_source=tldr"><h3>Buy Our Tool (Sponsor)</h3></a>
      <div class="newsletter-html">Ad copy here.</div>
    </article>
  </section>
  <section>
    <header><h3>📱 Big Tech &amp; Startups</h3></header>
    <article>
      <a href="https://example.com/story1?id=42&amp;utm_source=tldrnewsletter"><h3>Rocket Launch News (4 minute read)</h3></a>
      <div class="newsletter-html">A concise summary of the rocket launch.</div>
    </article>
  </section>
  <section>
    <header><h3>💻 Programming, Design &amp; Data Science</h3></header>
    <article>
      <a href="https://advertise.tldr.tech/book"><h3>Advertise with us (Sponsor)</h3></a>
      <div class="newsletter-html">Sponsor pitch.</div>
    </article>
    <article>
      <a href="https://blog.example.org/post?utm_source=tldrnewsletter"><h3>Clean Engineering (7 minute read)</h3></a>
      <div class="newsletter-html">Summary about software engineering craft.</div>
    </article>
  </section>
</body></html>
"""


def test_parse_rss_issue_links():
    issues = parse_rss_issue_links(SAMPLE_RSS)
    assert issues == [
        (date(2026, 11, 26), "https://tldr.tech/tech/2026-11-26"),
        (date(2026, 11, 25), "https://tldr.tech/tech/2026-11-25"),
    ]


def test_clean_url_strips_utm_and_unescapes():
    raw = "https://example.com/a?id=7&amp;utm_source=tldrnewsletter&amp;reflink=abc"
    assert clean_url(raw) == "https://example.com/a?id=7"


def test_strip_non_bmp_and_emoji():
    assert strip_non_bmp_and_emoji("📱 Big Tech & Startups") == "Big Tech & Startups"
    assert strip_non_bmp_and_emoji("⚡ Quick Links") == "Quick Links"


def test_parse_tldr_issue_filters_sponsors_and_extracts_items():
    items = parse_tldr_issue_html(SAMPLE_ISSUE_HTML)
    assert len(items) == 2

    assert items[0].section == "Big Tech & Startups"
    assert items[0].title == "Rocket Launch News"
    assert items[0].url == "https://example.com/story1?id=42"
    assert items[0].summary == "A concise summary of the rocket launch."

    assert items[1].section == "Programming, Design & Data Science"
    assert items[1].title == "Clean Engineering"
    assert items[1].url == "https://blog.example.org/post"
    assert items[1].summary == "Summary about software engineering craft."


def test_epub_renders_tldr_summary_box_as_valid_xml(tmp_path: Path):
    digest = Digest(
        source_code="TLDR",
        source_title="TLDR Tech",
        digest_date=date(2026, 11, 26),
        articles=[
            Article(
                title="Rocket Launch News",
                url="https://example.com/story1",
                body_xhtml="<p>Full extracted article body.</p>",
                source_name="TLDR Tech",
                section="Big Tech & Startups",
                domain="example.com",
                word_count=500,
                summary="Concise TLDR summary & overview.",
            )
        ],
    )
    out = tmp_path / digest.filename
    build_epub(digest, out)

    with zipfile.ZipFile(out, "r") as zf:
        chapter = zf.read("OEBPS/article_01.xhtml").decode("utf-8")
        assert "TLDR Summary" in chapter
        assert "Concise TLDR summary &amp; overview." in chapter
        assert "Big Tech &amp; Startups" in chapter
        for name in zf.namelist():
            if name.endswith((".xml", ".xhtml", ".opf", ".ncx")):
                ET.fromstring(zf.read(name))


def test_parse_tldr_filters_community_intro_but_keeps_threads():
    html_doc = """\
    <html><body>
      <section>
        <header><h3>💻 Programming</h3></header>
        <article>
          <a href="https://tldr.tech/community/intro"><h3>Join 5,000 builders in TLDR Community (&lt;1 minute)</h3></a>
          <div class="newsletter-html">Promo intro.</div>
        </article>
        <article>
          <a href="https://tldr.tech/community/t/ai-discussion"><h3>Is AI job loss overblown?</h3></a>
          <div class="newsletter-html">Community discussion thread.</div>
        </article>
      </section>
    </body></html>
    """
    items = parse_tldr_issue_html(html_doc)
    assert len(items) == 1
    assert items[0].url == "https://tldr.tech/community/t/ai-discussion"


def test_fetch_html_detailed_accepts_206_retries_and_classifies_waf(monkeypatch):
    from kobo_digest.article_extractor import fetch_html_detailed

    class DummyResp:
        def __init__(self, status_code, body=b"", headers=None):
            self.status_code = status_code
            self._body = body
            self.headers = headers or {"Content-Type": "text/html; charset=utf-8"}
            self.encoding = "utf-8"
            self.apparent_encoding = "utf-8"

        def iter_content(self, chunk_size=32768):
            yield self._body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class DummySession:
        def __init__(self, responses):
            self._responses = list(responses)

        def get(self, *args, **kwargs):
            return self._responses.pop(0)

    monkeypatch.setattr("kobo_digest.article_extractor.time.sleep", lambda _: None)

    # 1. HTTP 206 Partial Content is accepted
    res_206 = fetch_html_detailed(DummySession([DummyResp(206, b"<html><body>Hello 206</body></html>")]), "https://example.com")
    assert res_206.html == "<html><body>Hello 206</body></html>"
    assert res_206.status_code == 206

    # 2. Retryable 429 followed by 200 succeeds
    res_retry = fetch_html_detailed(
        DummySession([DummyResp(429), DummyResp(200, b"<html><body>Recovered</body></html>")]),
        "https://example.com",
    )
    assert res_retry.html == "<html><body>Recovered</body></html>"

    # 3. PerimeterX 403 classification
    res_px = fetch_html_detailed(
        DummySession([DummyResp(403, headers={"Set-Cookie": "_pxhd=abc; Path=/"})]),
        "https://www.bloomberg.com/news/test",
    )
    assert res_px.html is None
    assert res_px.failure_reason == "bot_protection"
    assert "PerimeterX" in res_px.detail

    # 4. DataDome 401 classification
    res_dd = fetch_html_detailed(
        DummySession([DummyResp(401, headers={"x-datadome": "protected"})]),
        "https://www.wsj.com/tech/test",
    )
    assert res_dd.html is None
    assert res_dd.failure_reason == "bot_protection"
    assert "DataDome" in res_dd.detail


def test_parse_substack_feed_for_url():
    from kobo_digest.article_extractor import parse_substack_feed_for_url

    body_text = "Detailed newsletter essay content about engineering leadership and careers. " * 8
    feed_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/">\n'
        "  <channel>\n"
        "    <item>\n"
        "      <title>Target Post</title>\n"
        "      <link>https://example.substack.com/p/target-post</link>\n"
        f"      <content:encoded><![CDATA[<p>{body_text}</p>]]></content:encoded>\n"
        "    </item>\n"
        "  </channel>\n"
        "</rss>\n"
    )
    xhtml, words = parse_substack_feed_for_url(feed_xml, "https://example.substack.com/p/target-post?utm_source=tldr")
    assert words >= 50
    assert "Detailed newsletter essay" in xhtml
    ET.fromstring(f"<root>{xhtml}</root>")


def test_parse_x_oembed_response_tweet_vs_x_article():
    from kobo_digest.article_extractor import parse_x_oembed_response

    # Regular tweet succeeds
    tweet_payload = {
        "author_name": "Jane Dev",
        "author_url": "https://x.com/janedev",
        "html": (
            '<blockquote class="twitter-tweet">'
            '<p lang="en">Building reliable offline readers for e-ink devices is surprisingly rewarding.</p>'
            '&mdash; Jane Dev (@janedev)</blockquote>'
        ),
    }
    xhtml, words, reason = parse_x_oembed_response(tweet_payload)
    assert reason is None
    assert words >= 8
    assert "Jane Dev" in xhtml
    ET.fromstring(f"<root>{xhtml}</root>")

    # X Article (bare t.co link) is identified cleanly
    article_payload = {
        "author_name": "Addy Osmani",
        "author_url": "https://x.com/addyosmani",
        "html": (
            '<blockquote class="twitter-tweet">'
            '<p lang="zxx"><a href="https://t.co/SJFsXypMvJ">https://t.co/SJFsXypMvJ</a></p>'
            '&mdash; Addy Osmani (@addyosmani)</blockquote>'
        ),
    }
    xhtml2, words2, reason2 = parse_x_oembed_response(article_payload)
    assert xhtml2 == ""
    assert words2 == 0
    assert reason2 == "x_article"


def test_epub_fallback_articles_render_qr_and_grouped_toc(tmp_path: Path):
    digest = Digest(
        source_code="TLDR",
        source_title="TLDR Tech",
        digest_date=date(2026, 12, 4),
        articles=[
            Article(
                title="Readable Full Story",
                url="https://example.com/full",
                body_xhtml="<p>Complete extracted article body text.</p>",
                source_name="TLDR Tech",
                section="Programming",
                domain="example.com",
                word_count=660,
                summary="Short summary.",
                is_fallback=False,
            ),
            Article(
                title="Blocked Bloomberg Story",
                url="https://www.bloomberg.com/news/articles/2026-12-03/story?accessToken=abc123",
                body_xhtml='<p class="fallback-note"><em>Blocked by publisher bot protection (bloomberg.com). TLDR summary shown above.</em></p>',
                source_name="TLDR Tech",
                section="Big Tech & Startups",
                domain="bloomberg.com",
                word_count=40,
                summary="Bloomberg summary text.",
                is_fallback=True,
                fallback_reason="Blocked by publisher bot protection (bloomberg.com)",
            ),
        ],
    )
    out = tmp_path / digest.filename
    build_epub(digest, out)

    with zipfile.ZipFile(out, "r") as zf:
        names = set(zf.namelist())
        assert "OEBPS/images/qr_02.png" in names
        assert "OEBPS/images/qr_01.png" not in names
        assert zf.read("OEBPS/images/qr_02.png").startswith(b"\x89PNG")

        opf = zf.read("OEBPS/content.opf").decode("utf-8")
        assert 'href="images/qr_02.png" media-type="image/png"' in opf

        overview = zf.read("OEBPS/overview.xhtml").decode("utf-8")
        assert "1 full articles · 1 summary-only" in overview
        assert "Summary-Only Links (Scan QR to Read)" in overview
        assert "Summary only" in overview

        nav = zf.read("OEBPS/nav.xhtml").decode("utf-8")
        assert "[Summary] Blocked Bloomberg Story" in nav
        ncx = zf.read("OEBPS/toc.ncx").decode("utf-8")
        assert "[Summary] Blocked Bloomberg Story" in ncx

        art2 = zf.read("OEBPS/article_02.xhtml").decode("utf-8")
        assert 'src="images/qr_02.png"' in art2
        assert "gifted article link" in art2

        for name in names:
            if name.endswith((".xml", ".xhtml", ".opf", ".ncx")):
                ET.fromstring(zf.read(name))
