from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date
import logging
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests

from .article_extractor import (
    extract_article_xhtml,
    extract_domain,
    fetch_html_batch,
    sanitize_fragment_to_xhtml,
    should_skip_url,
)
from .models import Article, Comment, Digest

logger = logging.getLogger(__name__)

HN_API_BASE = "https://hacker-news.firebaseio.com/v0"
HN_ITEM_WEB_URL = "https://news.ycombinator.com/item?id={item_id}"

DEFAULT_MAX_COMMENT_THREADS = 5
DEFAULT_MAX_COMMENT_DEPTH = 3
DEFAULT_MAX_REPLIES_PER_COMMENT = 3
DEFAULT_MAX_COMMENTS_PER_THREAD = 8

_HN_BLOCK_START_RE = re.compile(
    r"^\s*<(?:p|pre|blockquote|div|ul|ol|h[1-6])\b",
    re.IGNORECASE,
)


def sanitize_hn_html(raw_html: str) -> Tuple[str, int]:
    """Sanitize HN post/comment HTML into strict XHTML.

    HN omits the opening ``<p>`` tag before the first paragraph and separates
    subsequent paragraphs with ``<p>``. Prepending ``<p>`` ensures inline tags
    such as ``<i>`` or ``<a>`` in the opening paragraph stay wrapped together.
    """
    if not raw_html or not raw_html.strip():
        return "", 0
    text = raw_html.strip()
    if not _HN_BLOCK_START_RE.match(text):
        text = f"<p>{text}"
    return sanitize_fragment_to_xhtml(text)


def _fetch_hn_item(session: requests.Session, item_id: int) -> Optional[Dict[str, Any]]:
    try:
        resp = session.get(f"{HN_API_BASE}/item/{item_id}.json", timeout=10)
        if resp.status_code != 200:
            return None
        data = resp.json()
        if not isinstance(data, dict) or data.get("deleted") or data.get("dead"):
            return None
        return data
    except Exception as exc:
        logger.debug("Failed fetching HN item %s: %s", item_id, exc)
        return None


def _parse_hn_comment(item: Optional[Dict[str, Any]]) -> Optional[Comment]:
    if not isinstance(item, dict):
        return None
    if item.get("type") != "comment" or item.get("deleted") or item.get("dead"):
        return None
    author = (item.get("by") or "").strip()
    if not author:
        return None
    body_xhtml, _ = sanitize_hn_html(item.get("text") or "")
    if not body_xhtml:
        return None
    raw_time = item.get("time")
    timestamp = raw_time if isinstance(raw_time, int) else None
    return Comment(author=author, body_xhtml=body_xhtml, timestamp=timestamp)


def fetch_story_comments(
    session: requests.Session,
    story_item: Dict[str, Any],
    max_threads: int = DEFAULT_MAX_COMMENT_THREADS,
    max_depth: int = DEFAULT_MAX_COMMENT_DEPTH,
    max_replies_per_comment: int = DEFAULT_MAX_REPLIES_PER_COMMENT,
    max_comments_per_thread: int = DEFAULT_MAX_COMMENTS_PER_THREAD,
    fetch_item: Optional[Callable[[requests.Session, int], Optional[Dict[str, Any]]]] = None,
) -> List[Comment]:
    """Fetch top-ranked HN comment threads for a story in HN display order.

    Expands each top-level thread breadth-first so top direct replies are
    preserved before spending the per-thread budget on deeper sub-replies.
    """
    if max_threads <= 0 or max_depth <= 0 or max_comments_per_thread <= 0:
        return []

    raw_kids = story_item.get("kids") or []
    if not raw_kids:
        return []

    getter = fetch_item or _fetch_hn_item
    roots: List[Tuple[Dict[str, Any], Comment]] = []
    max_root_inspect = max(max_threads * 3, max_threads + 5)
    inspected_roots = 0

    for cid in raw_kids:
        if len(roots) >= max_threads or inspected_roots >= max_root_inspect:
            break
        if not isinstance(cid, int):
            continue
        inspected_roots += 1
        item = getter(session, cid)
        comment = _parse_hn_comment(item)
        if comment is not None and item is not None:
            roots.append((item, comment))

    if max_depth <= 1 or max_comments_per_thread <= 1:
        return [comment for _, comment in roots]

    for root_item, root_comment in roots:
        remaining = max_comments_per_thread - 1
        current_level: List[Tuple[Dict[str, Any], Comment]] = [(root_item, root_comment)]

        for _depth in range(1, max_depth):
            if remaining <= 0 or not current_level:
                break
            next_level: List[Tuple[Dict[str, Any], Comment]] = []

            for parent_item, parent_comment in current_level:
                if remaining <= 0:
                    break
                child_ids = parent_item.get("kids") or []
                if not child_ids:
                    continue

                per_parent_limit = min(max_replies_per_comment, remaining)
                max_child_inspect = max(per_parent_limit * 3, per_parent_limit + 2)
                inspected = 0
                collected = 0

                for cid in child_ids:
                    if collected >= per_parent_limit or remaining <= 0 or inspected >= max_child_inspect:
                        break
                    if not isinstance(cid, int):
                        continue
                    inspected += 1
                    child_item = getter(session, cid)
                    child_comment = _parse_hn_comment(child_item)
                    if child_comment is None or child_item is None:
                        continue
                    parent_comment.replies.append(child_comment)
                    next_level.append((child_item, child_comment))
                    collected += 1
                    remaining -= 1

            current_level = next_level

    return [comment for _, comment in roots]


def _extract_story_fetch_url(item: Dict[str, Any]) -> Optional[str]:
    """Return the external URL to download for an HN story item, or None if no external fetch is needed."""
    item_id = item.get("id")
    title = (item.get("title") or "").strip()
    if not item_id or not title or item.get("type") != "story":
        return None
    url = (item.get("url") or "").strip()
    if not url or should_skip_url(url):
        if url:
            logger.debug("Skipping non-article URL: %s", url)
        return None
    return url


def _build_hn_article(item: Dict[str, Any], raw_html: Optional[str]) -> Optional[Article]:
    item_id = item.get("id")
    title = (item.get("title") or "").strip()
    if not item_id or not title:
        return None
    if item.get("type") != "story":
        return None

    comments_url = HN_ITEM_WEB_URL.format(item_id=item_id)
    url = (item.get("url") or "").strip()
    score = item.get("score")
    comment_count = item.get("descendants", 0)
    author = item.get("by")

    # Handle Ask HN / Show HN / text-only posts directly.
    if not url:
        text_html = (item.get("text") or "").strip()
        if not text_html:
            return None
        xhtml, word_count = sanitize_hn_html(text_html)
        if not xhtml:
            return None
        return Article(
            title=title,
            url=comments_url,
            body_xhtml=xhtml,
            source_name="Hacker News",
            author=author,
            domain="news.ycombinator.com",
            score=score,
            comment_count=comment_count,
            comments_url=comments_url,
            word_count=word_count,
        )

    if should_skip_url(url) or not raw_html:
        return None

    xhtml, word_count = extract_article_xhtml(raw_html, url)
    if not xhtml:
        logger.debug("Could not extract enough readable text from %s", url)
        return None

    return Article(
        title=title,
        url=url,
        body_xhtml=xhtml,
        source_name="Hacker News",
        author=author,
        domain=extract_domain(url),
        score=score,
        comment_count=comment_count,
        comments_url=comments_url,
        word_count=word_count,
    )


def fetch_hn_digest(
    digest_date: Optional[date] = None,
    max_articles: int = 15,
    candidate_pool: int = 40,
    max_workers: int = 8,
    max_comment_threads: int = DEFAULT_MAX_COMMENT_THREADS,
    max_comment_depth: int = DEFAULT_MAX_COMMENT_DEPTH,
    max_replies_per_comment: int = DEFAULT_MAX_REPLIES_PER_COMMENT,
    max_comments_per_thread: int = DEFAULT_MAX_COMMENTS_PER_THREAD,
) -> Digest:
    """Fetch top Hacker News stories, full articles, and top comment threads into a Digest."""
    target_date = digest_date or date.today()
    with requests.Session() as session:
        logger.info("Fetching Hacker News top stories...")
        resp = session.get(f"{HN_API_BASE}/topstories.json", timeout=15)
        resp.raise_for_status()
        story_ids: List[int] = resp.json()[: max(candidate_pool, max_articles * 2)]

    def _fetch_item_isolated(sid: int) -> Optional[Dict[str, Any]]:
        with requests.Session() as item_session:
            return _fetch_hn_item(item_session, sid)

    # Fetch HN item metadata concurrently, preserving HN front-page rank order.
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        items = list(pool.map(_fetch_item_isolated, story_ids))

    valid_items = [item for item in items if item is not None]
    logger.info("Fetched %d candidate HN items; extracting articles...", len(valid_items))

    # Download external article HTML concurrently, then parse sequentially on the main thread.
    story_urls = [_extract_story_fetch_url(item) for item in valid_items]
    raw_htmls = fetch_html_batch(story_urls, timeout=12, max_workers=max_workers)

    selected_pairs: List[Tuple[Dict[str, Any], Article]] = []
    for item, raw_html in zip(valid_items, raw_htmls):
        article = _build_hn_article(item, raw_html)
        if article is not None:
            selected_pairs.append((item, article))
            if len(selected_pairs) >= max_articles:
                break

    if max_comment_threads > 0 and selected_pairs:
        logger.info(
            "Fetching top %d Hacker News comment thread(s) for %d articles...",
            max_comment_threads,
            len(selected_pairs),
        )

        def _attach_comments(pair: Tuple[Dict[str, Any], Article]) -> Article:
            item, article = pair
            with requests.Session() as story_session:
                article.comments = fetch_story_comments(
                    story_session,
                    item,
                    max_threads=max_comment_threads,
                    max_depth=max_comment_depth,
                    max_replies_per_comment=max_replies_per_comment,
                    max_comments_per_thread=max_comments_per_thread,
                )
            return article

        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            articles = list(pool.map(_attach_comments, selected_pairs))
    else:
        articles = [article for _, article in selected_pairs]

    total_threads = sum(len(a.comments) for a in articles)
    logger.info(
        "Collected %d readable Hacker News articles (%d comment threads).",
        len(articles),
        total_threads,
    )
    return Digest(
        source_code="HN",
        source_title="Hacker News",
        digest_date=target_date,
        articles=articles,
    )
