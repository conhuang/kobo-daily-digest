from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
import html
import json
import logging
import re
from typing import Dict, List, Optional, Sequence, Tuple

from lxml import etree
import requests

from .article_extractor import (
    USER_AGENT,
    clean_url,
    count_text_metrics,
    extract_article_xhtml,
    extract_domain,
    fetch_html_batch,
    parse_html_document,
    parse_html_fragment,
    sanitize_fragment_to_xhtml,
)
from .hsk import rate_hsk_difficulty
from .models import Article, Digest

logger = logging.getLogger(__name__)

# Curated daily text-article channels selected from CCTV's site map
# (https://m.cctv.com/quanzhannav2019/index.shtml).
CCTV_CHANNELS: Tuple[Tuple[str, str], ...] = (
    ("国内", "https://news.cctv.com/2019/07/gaiban/cmsdatainterface/page/china_1.jsonp"),
    ("国际", "https://news.cctv.com/2019/07/gaiban/cmsdatainterface/page/world_1.jsonp"),
    ("科技", "https://news.cctv.com/2019/07/gaiban/cmsdatainterface/page/tech_1.jsonp"),
    ("健康", "https://news.cctv.com/2019/07/gaiban/cmsdatainterface/page/health_1.jsonp"),
    ("生活", "https://news.cctv.com/2019/07/gaiban/cmsdatainterface/page/life_1.jsonp"),
)

CCTV_MIN_CJK_CHARS = 220

JSONP_WRAPPER_RE = re.compile(r"^\s*[A-Za-z0-9_$]+\s*\((.*)\)\s*;?\s*$", re.DOTALL)
CONTENTDATE_SINGLE_RE = re.compile(r"var\s+contentdate\s*=\s*'((?:\\.|[^'\\])*)'", re.DOTALL)
CONTENTDATE_DOUBLE_RE = re.compile(r'var\s+contentdate\s*=\s*"((?:\\.|[^"\\])*)"', re.DOTALL)
DATE_PREFIX_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")

BOILERPLATE_PREFIXES = (
    "编辑：",
    "编辑:",
    "责任编辑：",
    "责任编辑:",
    "校对：",
    "审核：",
    "监制：",
    "策划：",
    "统筹：",
    "图表：",
    "漫画：",
    "制图：",
    "摄影：",
    "图片来源：",
    "原标题：",
    "来源：",
    "正在加载",
    "视频加载中",
    "点击观看",
)
BOILERPLATE_EXACT_OR_CONTAINS = (
    "新华社摄影部出品",
    "央视网消息：视频加载中",
)
STANDALONE_REPORTER_RE = re.compile(r"^[（(]\s*(?:总台)?(?:央视|央广|新华)?记者[^）)]{1,40}[）)]$")


@dataclass
class _CctvCandidate:
    section: str
    title: str
    url: str
    pub_date: Optional[date]


def parse_cctv_jsonp(jsonp_text: str) -> List[Dict[str, str]]:
    """Parse a CCTV cmsdatainterface JSONP payload into a list of readable article items."""
    match = JSONP_WRAPPER_RE.match(jsonp_text or "")
    raw_json = match.group(1) if match else (jsonp_text or "").strip()
    if not raw_json:
        return []

    payload = json.loads(raw_json)
    raw_list = payload.get("data", {}).get("list", [])
    if not isinstance(raw_list, list):
        return []

    items: List[Dict[str, str]] = []
    seen_urls = set()
    for row in raw_list:
        if not isinstance(row, dict):
            continue
        raw_url = str(row.get("url") or "").strip()
        if not raw_url or "/ARTI" not in raw_url:
            # Skip photo galleries (/PHOA), video hubs (/VIDE), and special landing pages.
            continue
        url = clean_url(raw_url)
        if url in seen_urls:
            continue
        seen_urls.add(url)

        title = html.unescape(str(row.get("title") or "")).strip()
        if not title:
            continue
        focus_date = str(row.get("focus_date") or "").strip()
        items.append({"title": title, "url": url, "focus_date": focus_date})

    return items


def _parse_focus_date(raw_date: str) -> Optional[date]:
    match = DATE_PREFIX_RE.match(raw_date.strip())
    if not match:
        return None
    try:
        return date.fromisoformat(match.group(1))
    except ValueError:
        return None


def _unescape_js_string(raw: str) -> str:
    return (
        raw.replace("\\'", "'")
        .replace('\\"', '"')
        .replace("\\/", "/")
        .replace("\\n", "\n")
        .replace("\\r", "")
        .replace("\\t", " ")
    )


def _extract_publisher(doc: etree._Element) -> Optional[str]:
    info1_texts = doc.xpath('//*[contains(@class, "info1")]//text()')
    if info1_texts:
        raw = " ".join("".join(info1_texts).split()).strip()
        if "|" in raw:
            pub = raw.split("|", 1)[0].strip()
            if pub:
                return pub

    info_texts = doc.xpath('//*[contains(@class, "info")]//text()')
    if info_texts:
        raw = " ".join("".join(info_texts).split()).strip()
        m = re.search(r"来源[：:]\s*([^|｜\s]+)", raw)
        if m:
            return m.group(1).strip()

    return None


def clean_cctv_body_xhtml(body_xhtml: str) -> str:
    """Strip CCTV boilerplate paragraphs and normalize fullwidth paragraph indentation."""
    if not body_xhtml:
        return ""
    try:
        wrapper = parse_html_fragment(body_xhtml, create_parent="div")
    except Exception:
        return body_xhtml

    for child in list(wrapper):
        if not isinstance(child.tag, str):
            continue
        tag = child.tag.lower()

        # Trim leading fullwidth ideographic spaces (　　) used for print indentation.
        if child.text:
            child.text = child.text.lstrip("\u3000 \t\r\n")

        text = " ".join("".join(child.itertext()).replace("\u3000", " ").split()).strip()
        if tag == "p" and not text:
            wrapper.remove(child)
            continue

        if tag in ("p", "div") and len(text) < 120:
            if any(text.startswith(prefix) for prefix in BOILERPLATE_PREFIXES):
                wrapper.remove(child)
                continue
            if any(marker in text for marker in BOILERPLATE_EXACT_OR_CONTAINS):
                wrapper.remove(child)
                continue
            if STANDALONE_REPORTER_RE.match(text):
                wrapper.remove(child)
                continue

    parts = [etree.tostring(c, method="xml", encoding="unicode") for c in wrapper]
    return "\n".join(parts).strip()


def extract_cctv_article_html(
    raw_html: str,
    url: str,
) -> Tuple[str, Optional[str], Optional[str]]:
    """Extract (clean_body_xhtml, page_title, publisher) from a CCTV article page."""
    page_title: Optional[str] = None
    publisher: Optional[str] = None
    doc: Optional[etree._Element] = None

    try:
        doc = parse_html_document(raw_html)
        h1_nodes = doc.xpath('//*[@id="title_area"]//h1//text()') or doc.xpath("//h1//text()")
        h1_text = " ".join(" ".join(h1_nodes).split()).strip()
        if h1_text:
            page_title = h1_text
        publisher = _extract_publisher(doc)
    except Exception:
        doc = None

    # Tier 1: CCTV's 2026 template stores article HTML inside `var contentdate = '...'`.
    raw_fragment = ""
    match_cd = CONTENTDATE_SINGLE_RE.search(raw_html) or CONTENTDATE_DOUBLE_RE.search(raw_html)
    if match_cd:
        raw_fragment = _unescape_js_string(match_cd.group(1))

    # Tier 2: Classic CCTV template renders directly inside `<div id="content_area">`.
    if not raw_fragment and doc is not None:
        ca_nodes = doc.xpath('//*[@id="content_area"]')
        if ca_nodes:
            raw_fragment = "".join(
                etree.tostring(child, method="html", encoding="unicode")
                for child in ca_nodes[0]
            )
            if not raw_fragment.strip():
                ca_text = (ca_nodes[0].text or "").strip()
                if ca_text:
                    raw_fragment = f"<p>{html.escape(ca_text)}</p>"

    body_xhtml = ""
    if raw_fragment.strip():
        body_xhtml, _ = sanitize_fragment_to_xhtml(raw_fragment)
        body_xhtml = clean_cctv_body_xhtml(body_xhtml)

    # Tier 3: Trafilatura fallback for unusual CCTV sub-sites.
    _, cjk_chars = count_text_metrics(body_xhtml)
    if cjk_chars < CCTV_MIN_CJK_CHARS:
        fallback_xhtml, _ = extract_article_xhtml(raw_html, url, min_chars=CCTV_MIN_CJK_CHARS)
        if fallback_xhtml:
            fallback_xhtml = clean_cctv_body_xhtml(fallback_xhtml)
            _, fb_cjk = count_text_metrics(fallback_xhtml)
            if fb_cjk > cjk_chars:
                body_xhtml = fallback_xhtml

    return body_xhtml, page_title, publisher


def _build_cctv_article(
    candidate: _CctvCandidate,
    raw_html: Optional[str],
) -> Optional[Article]:
    if not raw_html:
        return None

    body_xhtml, page_title, publisher = extract_cctv_article_html(raw_html, candidate.url)
    if not body_xhtml:
        return None

    latin_words, cjk_chars = count_text_metrics(body_xhtml)
    if cjk_chars < CCTV_MIN_CJK_CHARS:
        return None

    title = page_title or candidate.title
    hsk = rate_hsk_difficulty(body_xhtml)
    return Article(
        title=title,
        url=candidate.url,
        body_xhtml=body_xhtml,
        source_name="央视网",
        section=candidate.section,
        author=publisher,
        domain=extract_domain(candidate.url) or "cctv.com",
        word_count=latin_words,
        cjk_char_count=cjk_chars,
        hsk=hsk,
    )


def select_round_robin_articles(
    by_section: Sequence[List[Article]],
    max_articles: int,
) -> List[Article]:
    """Interleave articles across sections so each channel gets balanced representation."""
    selected: List[Article] = []
    seen_titles = set()
    cursors = [0] * len(by_section)

    while len(selected) < max_articles:
        progressed = False
        for idx, bucket in enumerate(by_section):
            while cursors[idx] < len(bucket):
                art = bucket[cursors[idx]]
                cursors[idx] += 1
                norm_title = re.sub(r"\s+", "", art.title)
                if norm_title in seen_titles:
                    continue
                seen_titles.add(norm_title)
                selected.append(art)
                progressed = True
                break
            if len(selected) >= max_articles:
                break
        if not progressed:
            break

    return selected


def fetch_cctv_digest(
    digest_date: Optional[date] = None,
    max_articles: int = 10,
    max_age_days: int = 3,
    max_workers: int = 6,
    channels: Sequence[Tuple[str, str]] = CCTV_CHANNELS,
) -> Optional[Digest]:
    """Fetch curated Simplified Chinese articles from CCTV channels with HSK 3.0 difficulty ratings."""
    target_date = digest_date or date.today()
    cutoff = target_date - timedelta(days=max_age_days)

    per_channel_target = max(2, (max_articles + len(channels) - 1) // max(1, len(channels)))
    per_channel_pool = max(per_channel_target * 3, 6)

    seen_urls = set()
    seen_titles = set()
    channel_candidates: List[List[_CctvCandidate]] = []

    with requests.Session() as session:
        for section_name, feed_url in channels:
            try:
                logger.info("Fetching CCTV [%s] feed...", section_name)
                resp = session.get(feed_url, timeout=15, headers={"User-Agent": USER_AGENT})
                resp.raise_for_status()
                items = parse_cctv_jsonp(resp.content.decode("utf-8", errors="replace"))
            except Exception as exc:
                logger.warning("Failed to fetch CCTV [%s] feed (%s): %s", section_name, feed_url, exc)
                channel_candidates.append([])
                continue

            parsed_rows: List[_CctvCandidate] = []
            for item in items:
                url = item["url"]
                norm_title = re.sub(r"\s+", "", item["title"])
                if url in seen_urls or norm_title in seen_titles:
                    continue
                pub_date = _parse_focus_date(item["focus_date"])
                parsed_rows.append(
                    _CctvCandidate(
                        section=section_name,
                        title=item["title"],
                        url=url,
                        pub_date=pub_date,
                    )
                )

            recent = [c for c in parsed_rows if c.pub_date is None or c.pub_date >= cutoff]
            chosen = (recent or parsed_rows)[:per_channel_pool]
            for c in chosen:
                seen_urls.add(c.url)
                seen_titles.add(re.sub(r"\s+", "", c.title))
            channel_candidates.append(chosen)

    flat_candidates = [c for bucket in channel_candidates for c in bucket]
    if not flat_candidates:
        return None

    logger.info("Fetching %d CCTV candidate articles across %d sections...", len(flat_candidates), len(channels))
    raw_htmls = fetch_html_batch(
        [c.url for c in flat_candidates],
        timeout=15,
        max_workers=max_workers,
    )
    fetched = [
        _build_cctv_article(candidate, raw_html)
        for candidate, raw_html in zip(flat_candidates, raw_htmls)
    ]

    by_section: List[List[Article]] = []
    offset = 0
    for bucket in channel_candidates:
        chunk = fetched[offset : offset + len(bucket)]
        offset += len(bucket)
        by_section.append([art for art in chunk if art is not None])

    articles = select_round_robin_articles(by_section, max_articles=max_articles)
    if not articles:
        return None

    logger.info("Collected %d CCTV select articles.", len(articles))
    return Digest(
        source_code="CCTV",
        source_title="央视网精选",
        digest_date=target_date,
        articles=articles,
        language="zh-Hans",
    )
