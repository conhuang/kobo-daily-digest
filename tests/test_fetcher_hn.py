from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any, Dict, Optional
from xml.etree import ElementTree as ET
import zipfile

import requests

from kobo_digest.cli import build_parser
from kobo_digest.epub_builder import build_epub
from kobo_digest.fetcher_hn import fetch_story_comments, sanitize_hn_html
from kobo_digest.models import Article, Comment, Digest


def test_sanitize_hn_html_wraps_opening_paragraph_and_sanitizes():
    raw = (
        'Opening line with <i>italics</i> and <a href="https://example.com" rel="nofollow">a link</a>.'
        '<p>Second paragraph.<script>alert(1)</script>'
        '<p><pre><code>x = 1 &lt; 2</code></pre>'
    )
    xhtml, words = sanitize_hn_html(raw)
    assert words >= 10
    assert "<script" not in xhtml
    assert xhtml.startswith("<p>Opening line with <i>italics</i>")
    assert 'href="https://example.com"' in xhtml
    assert "<pre><code>x = 1 &lt; 2</code></pre>" in xhtml

    # Must be strictly well-formed XML.
    ET.fromstring(f"<root>{xhtml}</root>")


def test_sanitize_hn_html_empty():
    assert sanitize_hn_html("") == ("", 0)
    assert sanitize_hn_html("   \n  ") == ("", 0)


def test_fetch_story_comments_preserves_order_skips_dead_and_respects_budget():
    items: Dict[int, Dict[str, Any]] = {
        10: {"id": 10, "type": "comment", "deleted": True},
        11: {"id": 11, "type": "comment", "by": "deaduser", "dead": True, "text": "flagged"},
        12: {
            "id": 12,
            "type": "comment",
            "by": "alice",
            "text": "First valid root comment.",
            "kids": [101, 102, 103, 104],
        },
        13: {
            "id": 13,
            "type": "comment",
            "by": "bob",
            "text": "Second valid root comment.",
            "kids": [201],
        },
        14: {
            "id": 14,
            "type": "comment",
            "by": "carol",
            "text": "Third root should not be fetched when max_threads=2.",
        },
        101: {
            "id": 101,
            "type": "comment",
            "by": "r1",
            "text": "Reply 1 to alice",
            "kids": [1001, 1002],
        },
        102: {"id": 102, "type": "comment", "deleted": True},
        103: {
            "id": 103,
            "type": "comment",
            "by": "r2",
            "text": "Reply 2 to alice",
            "kids": [1003],
        },
        104: {
            "id": 104,
            "type": "comment",
            "by": "r3",
            "text": "Reply 3 to alice (exceeds max_replies_per_comment=2)",
        },
        1001: {
            "id": 1001,
            "type": "comment",
            "by": "sub1",
            "text": "Sub-reply 1 to r1",
            "kids": [10001],
        },
        1002: {
            "id": 1002,
            "type": "comment",
            "by": "sub2",
            "text": "Sub-reply 2 to r1 (exceeds max_comments_per_thread=4)",
        },
        1003: {
            "id": 1003,
            "type": "comment",
            "by": "sub3",
            "text": "Sub-reply to r2 (exceeds max_comments_per_thread=4)",
        },
        10001: {
            "id": 10001,
            "type": "comment",
            "by": "deep",
            "text": "Depth 3 reply should not be reached",
        },
        201: {
            "id": 201,
            "type": "comment",
            "by": "b_reply",
            "text": "Reply to bob",
        },
    }

    story = {"id": 1, "type": "story", "title": "Story", "kids": [10, 11, 12, 13, 14]}

    def fake_fetch(_session: requests.Session, item_id: int) -> Optional[Dict[str, Any]]:
        return items.get(item_id)

    with requests.Session() as session:
        threads = fetch_story_comments(
            session,
            story,
            max_threads=2,
            max_depth=3,
            max_replies_per_comment=2,
            max_comments_per_thread=4,
            fetch_item=fake_fetch,
        )

    assert [t.author for t in threads] == ["alice", "bob"]

    # Breadth-first under alice: root (1) + both depth-1 replies r1, r2 (2) + 1 remaining slot for sub1 (1) = 4
    alice_thread = threads[0]
    assert alice_thread.total_count() == 4
    assert [r.author for r in alice_thread.replies] == ["r1", "r2"]
    assert [r.author for r in alice_thread.replies[0].replies] == ["sub1"]
    assert alice_thread.replies[0].replies[0].replies == []
    assert alice_thread.replies[1].replies == []

    bob_thread = threads[1]
    assert bob_thread.total_count() == 2
    assert [r.author for r in bob_thread.replies] == ["b_reply"]


def test_fetch_story_comments_respects_disabled_and_depth_one():
    items = {
        1: {"id": 1, "type": "comment", "by": "alice", "text": "Top comment", "kids": [2]},
        2: {"id": 2, "type": "comment", "by": "bob", "text": "Reply"},
    }
    story = {"id": 99, "type": "story", "kids": [1]}

    with requests.Session() as session:
        assert fetch_story_comments(session, story, max_threads=0, fetch_item=lambda _s, i: items.get(i)) == []
        depth_one = fetch_story_comments(
            session,
            story,
            max_threads=3,
            max_depth=1,
            fetch_item=lambda _s, i: items.get(i),
        )
    assert len(depth_one) == 1
    assert depth_one[0].author == "alice"
    assert depth_one[0].replies == []


def test_epub_renders_hn_comment_threads_and_nested_toc(tmp_path: Path):
    digest = Digest(
        source_code="HN",
        source_title="Hacker News",
        digest_date=date(2026, 12, 11),
        articles=[
            Article(
                title="Fast SQLite Internals",
                url="https://example.com/sqlite",
                body_xhtml="<p>Article body about SQLite.</p>",
                source_name="Hacker News",
                author="poster1",
                domain="example.com",
                score=310,
                comment_count=42,
                comments_url="https://news.ycombinator.com/item?id=12345",
                word_count=600,
                comments=[
                    Comment(
                        author="commenter_a",
                        body_xhtml="<p>Great writeup &amp; benchmarks.</p>",
                        replies=[
                            Comment(
                                author="poster1",
                                body_xhtml="<p>Thanks! Here is a follow-up detail.</p>",
                                replies=[
                                    Comment(
                                        author="commenter_b",
                                        body_xhtml="<p>Makes sense, appreciated.</p>",
                                    )
                                ],
                            )
                        ],
                    ),
                    Comment(
                        author="commenter_c",
                        body_xhtml="<p>Second independent thread.</p>",
                    ),
                ],
            ),
            Article(
                title="Quiet Link With No Comments",
                url="https://example.com/quiet",
                body_xhtml="<p>Another article.</p>",
                source_name="Hacker News",
                author="poster2",
                domain="example.com",
                score=15,
                comment_count=0,
                comments_url="https://news.ycombinator.com/item?id=67890",
                word_count=300,
            ),
        ],
    )

    out_file = tmp_path / digest.filename
    build_epub(digest, out_file)

    with zipfile.ZipFile(out_file, "r") as zf:
        overview = zf.read("OEBPS/overview.xhtml").decode("utf-8")
        art1 = zf.read("OEBPS/article_01.xhtml").decode("utf-8")
        art2 = zf.read("OEBPS/article_02.xhtml").decode("utf-8")
        nav = zf.read("OEBPS/nav.xhtml").decode("utf-8")
        ncx = zf.read("OEBPS/toc.ncx").decode("utf-8")

        # Overview links directly to comments for article 1, not article 2.
        assert 'href="article_01.xhtml#hn-comments">42 comments</a>' in overview
        assert "article_02.xhtml#hn-comments" not in overview

        # Article 1 contains the comment section, thread badges, OP badge, and depth classes.
        assert 'id="hn-comments"' in art1
        assert "Top Hacker News Comment Threads" in art1
        assert "Showing top 2 threads (4 of 42 comments)" in art1
        assert 'href="#hn-comments">42 comments</a>' in art1
        assert '<span class="thread-badge">Thread 1</span>' in art1
        assert '<span class="thread-badge">Thread 2</span>' in art1
        assert '<span class="comment-author">poster1</span> <span class="comment-op">OP</span>' in art1
        assert "comment-depth-0" in art1
        assert "comment-depth-1" in art1
        assert "comment-depth-2" in art1

        # Article 2 has no comments section.
        assert 'id="hn-comments"' not in art2

        # Nav and NCX include nested entries for article 1 only, with depth=2 and sequential playOrder.
        assert 'href="article_01.xhtml#hn-comments">Top Comment Threads (2)</a>' in nav
        assert "article_02.xhtml#hn-comments" not in nav

        ncx_root = ET.fromstring(ncx)
        ns = {"ncx": "http://www.daisy.org/z3986/2005/ncx/"}
        depth_meta = ncx_root.find('.//ncx:meta[@name="dtb:depth"]', ns)
        assert depth_meta is not None and depth_meta.attrib["content"] == "2"

        play_orders = [
            int(np.attrib["playOrder"])
            for np in ncx_root.findall(".//ncx:navPoint", ns)
        ]
        assert play_orders == [1, 2, 3, 4]

        # Every XML / XHTML / OPF / NCX member must be strictly well-formed XML.
        for name in zf.namelist():
            if name.endswith((".xml", ".xhtml", ".opf", ".ncx")):
                ET.fromstring(zf.read(name))


def test_cli_parser_comment_options():
    parser = build_parser()
    defaults = parser.parse_args(["build", "--source", "hn"])
    assert defaults.max_comment_threads == 5
    assert defaults.max_comment_depth == 3

    custom = parser.parse_args(
        ["build", "--source", "hn", "--max-comment-threads", "0", "--max-comment-depth", "2"]
    )
    assert custom.max_comment_threads == 0
    assert custom.max_comment_depth == 2
