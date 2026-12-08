from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, timedelta
import html
import logging
import re
from typing import List, Optional, Tuple
from urllib.parse import urlparse
from xml.etree import ElementTree as ET

from lxml import html as lxml_html
import requests

from .article_extractor import (
    DEFAULT_HEADERS,
    clean_url,
    extract_article_xhtml,
    extract_domain,
    fetch_guardian_api_xhtml,
    fetch_html_detailed,
    fetch_pdf_xhtml,
    fetch_substack_rss_xhtml,
    fetch_x_oembed_xhtml,
    is_pdf_url,
    is_video_url,
    is_x_status_url,
    should_skip_url,
)
from .models import Article, Digest

logger = logging.getLogger(__name__)

TLDR_TECH_RSS_URL = "https://tldr.tech/api/rss/tech"
TLDR_TECH_ISSUE_URL = "https://tldr.tech/tech/{issue_date}"
ISSUE_URL_DATE_RE = re.compile(r"/tech/(\d{4}-\d{2}-\d{2})(?:/)?$")
READ_TIME_SUFFIX_RE = re.compile(r"\s*\(\d+\s+minute\s+read\)\s*$", re.IGNORECASE)
SPONSOR_MARKER_RE = re.compile(r"\(\s*(?:sponsor(?:ed)?|\d+\s+minute\s+form)\s*\)", re.IGNORECASE)
PROMO_URL_SUBSTRINGS = (
    "advertise.tldr.tech",
    "typeform.com",
    "jobs.ashbyhq.com/tldr",
    "tldr.tech/community/intro",
)


@dataclass
class TldrItem:
    section: str
    title: str
    url: str
    summary: str


def strip_non_bmp_and_emoji(text: str) -> str:
    """Remove emojis/symbols that render as missing boxes on e-ink devices."""
    # Strip supplementary Unicode planes (most emojis) plus common BMP dingbats/variation selectors.
    cleaned = re.sub(r"[\U00010000-\U0010FFFF\u2600-\u27BF\uFE0E\uFE0F\u200D]", "", text)
    return " ".join(cleaned.split()).strip()


def parse_rss_issue_links(rss_xml: str) -> List[Tuple[date, str]]:
    """Parse TLDR Tech RSS XML and return [(issue_date, issue_url)] sorted newest first."""
    root = ET.fromstring(rss_xml)
    issues: List[Tuple[date, str]] = []
    seen_dates = set()

    for item in root.findall(".//item"):
        link_el = item.find("link")
        if link_el is None or not link_el.text:
            continue
        url = link_el.text.strip()
        match = ISSUE_URL_DATE_RE.search(url)
        if not match:
            continue
        try:
            issue_date = date.fromisoformat(match.group(1))
        except ValueError:
            continue
        if issue_date not in seen_dates:
            seen_dates.add(issue_date)
            issues.append((issue_date, url))

    issues.sort(key=lambda pair: pair[0], reverse=True)
    return issues


def parse_tldr_issue_html(issue_html: str) -> List[TldrItem]:
    """Parse a TLDR Tech web issue page into non-sponsored TldrItem entries."""
    doc = lxml_html.fromstring(issue_html)
    items: List[TldrItem] = []

    for section_el in doc.xpath("//section"):
        raw_header = " ".join(section_el.xpath(".//header//text()")).strip()
        section_name = strip_non_bmp_and_emoji(raw_header)
        if not section_name:
            continue
        if section_name.lower().startswith("together with"):
            continue

        for art_el in section_el.xpath(".//article"):
            raw_title = " ".join(art_el.xpath(".//h3//text()")).strip()
            if not raw_title:
                continue
            if SPONSOR_MARKER_RE.search(raw_title):
                continue

            hrefs = art_el.xpath(".//a[@href]/@href")
            if not hrefs:
                continue
            url = clean_url(hrefs[0])
            if not url.startswith(("http://", "https://")):
                continue
            if any(marker in url.lower() for marker in PROMO_URL_SUBSTRINGS):
                continue

            raw_summary = " ".join(
                art_el.xpath('.//div[contains(@class,"newsletter-html")]//text()')
            ).strip()
            summary = " ".join(raw_summary.split())
            title = READ_TIME_SUFFIX_RE.sub("", raw_title).strip()
            title = strip_non_bmp_and_emoji(title) or raw_title

            items.append(
                TldrItem(
                    section=section_name,
                    title=title,
                    url=url,
                    summary=summary,
                )
            )

    return items


def _human_fallback_reason(reason_code: Optional[str], domain: str, got_html: bool) -> str:
    if reason_code == "bot_protection":
        return f"Blocked by publisher bot protection ({domain})"
    if reason_code == "paywall_or_auth":
        return f"Requires login or subscription ({domain})"
    if reason_code == "rate_limited":
        return f"Temporarily rate-limited ({domain})"
    if reason_code == "not_found":
        return f"Article page not found ({domain})"
    if reason_code == "timeout":
        return f"Timed out fetching from {domain}"
    if reason_code == "too_large":
        return f"Page exceeded size limit ({domain})"
    if reason_code == "non_html":
        return f"Non-article content on {domain}"
    if got_html:
        return f"Article requires JavaScript or has a paywall ({domain})"
    return f"Could not fetch full article from {domain}"


def _enrich_tldr_item(item: TldrItem) -> Article:
    """Fetch the full linked article for a TLDR item, falling back cleanly to the TLDR summary."""
    domain = extract_domain(item.url)
    summary_words = len(re.findall(r"\b\w+\b", item.summary))

    body_xhtml = ""
    word_count = summary_words
    fallback_reason: Optional[str] = None
    log_detail = ""
    session = requests.Session()

    if is_pdf_url(item.url):
        extracted_xhtml, extracted_words, pdf_err = fetch_pdf_xhtml(session, item.url)
        if extracted_xhtml:
            body_xhtml = extracted_xhtml
            word_count = summary_words + extracted_words
        else:
            fallback_reason = f"Could not extract text from PDF ({domain})"
            log_detail = pdf_err or "pdf_extract_failed"
    elif is_x_status_url(item.url):
        extracted_xhtml, extracted_words, x_err = fetch_x_oembed_xhtml(session, item.url)
        if extracted_xhtml:
            body_xhtml = extracted_xhtml
            word_count = summary_words + extracted_words
        elif x_err == "x_article":
            fallback_reason = "X Article must be viewed in a browser on x.com"
            log_detail = "x_article (oEmbed has bare t.co link)"
        else:
            fallback_reason = "X post could not be fetched without a browser"
            log_detail = f"x_oembed ({x_err})"
    elif should_skip_url(item.url):
        if is_video_url(item.url):
            fallback_reason = f"Video link on {domain}"
            log_detail = "skipped_video"
        else:
            fallback_reason = f"Unsupported link format ({domain})"
            log_detail = "skipped_url"
    else:
        fetch_res = fetch_html_detailed(session, item.url)
        if fetch_res.html:
            extracted_xhtml, extracted_words = extract_article_xhtml(fetch_res.html, item.url)
            if extracted_xhtml:
                body_xhtml = extracted_xhtml
                word_count = summary_words + extracted_words

        # First-party RSS/API fallbacks when direct HTML fetch fails or yields no readable text.
        if not body_xhtml:
            path = urlparse(item.url).path
            if domain.endswith("substack.com") or path.startswith("/p/"):
                rss_xhtml, rss_words = fetch_substack_rss_xhtml(session, item.url)
                if rss_xhtml:
                    body_xhtml = rss_xhtml
                    word_count = summary_words + rss_words
                    logger.info("Recovered via Substack RSS [%s]: %s", domain, item.title)

        if not body_xhtml and domain == "theguardian.com":
            g_xhtml, g_words = fetch_guardian_api_xhtml(session, item.url)
            if g_xhtml:
                body_xhtml = g_xhtml
                word_count = summary_words + g_words
                logger.info("Recovered via Guardian API: %s", item.title)

        if not body_xhtml:
            fallback_reason = _human_fallback_reason(
                fetch_res.failure_reason,
                domain,
                got_html=bool(fetch_res.html),
            )
            log_detail = fetch_res.detail or ("empty_extraction" if fetch_res.html else "fetch_failed")

    is_fallback = not bool(body_xhtml)
    if is_fallback:
        reason_text = fallback_reason or f"Could not fetch full article from {domain}"
        logger.info("TLDR summary-only [%s] (%s): %s", domain, log_detail, item.title)
        body_xhtml = (
            f'<p class="fallback-note"><em>{html.escape(reason_text)}. '
            "TLDR summary shown above.</em></p>"
        )

    return Article(
        title=item.title,
        url=item.url,
        body_xhtml=body_xhtml,
        source_name="TLDR Tech",
        section=item.section,
        domain=domain,
        word_count=word_count,
        summary=item.summary or None,
        is_fallback=is_fallback,
        fallback_reason=fallback_reason if is_fallback else None,
    )


def _resolve_issue_for_date(
    session: requests.Session,
    target_date: date,
    max_lookback_days: int = 3,
    exact_date: bool = False,
) -> Optional[Tuple[date, str]]:
    """Find the TLDR Tech issue URL for `target_date` (or the newest issue within lookback window)."""
    if exact_date:
        return target_date, TLDR_TECH_ISSUE_URL.format(issue_date=target_date.isoformat())

    try:
        resp = session.get(TLDR_TECH_RSS_URL, timeout=15, headers=DEFAULT_HEADERS)
        resp.raise_for_status()
        issues = parse_rss_issue_links(resp.text)
    except Exception as exc:
        logger.warning("Failed fetching TLDR RSS (%s); trying direct URL for %s", exc, target_date)
        return target_date, TLDR_TECH_ISSUE_URL.format(issue_date=target_date.isoformat())

    min_date = target_date - timedelta(days=max_lookback_days)
    for issue_date, issue_url in issues:
        if min_date <= issue_date <= target_date:
            return issue_date, issue_url

    logger.info(
        "No TLDR Tech issue found between %s and %s (latest in RSS: %s).",
        min_date,
        target_date,
        issues[0][0] if issues else "none",
    )
    return None


def fetch_tldr_digest(
    digest_date: Optional[date] = None,
    max_articles: int = 20,
    max_workers: int = 8,
    exact_date: bool = False,
) -> Optional[Digest]:
    """Fetch the latest TLDR Tech newsletter issue and enrich each link with full article text."""
    target_date = digest_date or date.today()
    session = requests.Session()

    resolved = _resolve_issue_for_date(session, target_date, exact_date=exact_date)
    if resolved is None:
        return None

    issue_date, issue_url = resolved
    logger.info("Fetching TLDR Tech issue for %s: %s", issue_date, issue_url)
    resp = session.get(issue_url, timeout=15, headers=DEFAULT_HEADERS)
    if resp.status_code == 404:
        logger.info("TLDR Tech issue %s returned 404 (likely weekend/holiday).", issue_url)
        return None
    resp.raise_for_status()

    tldr_items = parse_tldr_issue_html(resp.text)[:max_articles]
    if not tldr_items:
        logger.warning("Parsed 0 articles from TLDR Tech issue %s.", issue_url)
        return None

    logger.info("Parsed %d TLDR Tech items; fetching full linked articles...", len(tldr_items))
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        enriched = list(pool.map(_enrich_tldr_item, tldr_items))

    # Place full articles first and group summary-only fallbacks at the end for uninterrupted reading.
    full_articles = [a for a in enriched if not a.is_fallback]
    fallback_articles = [a for a in enriched if a.is_fallback]
    articles = full_articles + fallback_articles

    logger.info(
        "Built TLDR Tech digest for %s: %d full article(s), %d summary-only fallback(s).",
        issue_date,
        len(full_articles),
        len(fallback_articles),
    )
    return Digest(
        source_code="TLDR",
        source_title="TLDR Tech",
        digest_date=issue_date,
        articles=articles,
    )
