from __future__ import annotations

from dataclasses import dataclass
import html
import io
import logging
import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
from xml.etree import ElementTree as ET

from lxml import etree, html as lxml_html
import requests
import trafilatura

logger = logging.getLogger(__name__)

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

DEFAULT_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

SKIP_EXTENSIONS = (
    ".pdf",
    ".zip",
    ".tar",
    ".gz",
    ".mp4",
    ".mp3",
    ".webm",
    ".mov",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".svg",
    ".dmg",
    ".exe",
)

SKIP_DOMAINS = {
    "youtube.com",
    "www.youtube.com",
    "youtu.be",
    "m.youtube.com",
    "vimeo.com",
    "twitter.com",
    "x.com",
}

ALLOWED_TAGS = {
    "p",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "blockquote",
    "pre",
    "code",
    "ul",
    "ol",
    "li",
    "dl",
    "dt",
    "dd",
    "strong",
    "b",
    "em",
    "i",
    "u",
    "s",
    "del",
    "sub",
    "sup",
    "br",
    "hr",
    "table",
    "thead",
    "tbody",
    "tfoot",
    "tr",
    "th",
    "td",
    "a",
    "figure",
    "figcaption",
    "section",
    "article",
    "div",
    "span",
}

DROP_TREE_TAGS = {
    "script",
    "style",
    "noscript",
    "iframe",
    "object",
    "embed",
    "video",
    "audio",
    "canvas",
    "svg",
    "form",
    "input",
    "button",
    "select",
    "textarea",
    "img",
    "picture",
    "source",
    "nav",
    "header",
    "footer",
}

TRACKING_QUERY_PREFIXES = ("utm_", "at_")
TRACKING_QUERY_KEYS = {"reflink", "fbclid", "gclid", "mc_cid", "mc_eid"}

MAX_RESPONSE_BYTES = 16 * 1024 * 1024  # 16 MB cap per article page (handles inline SVG/base64 blogs)
MAX_PDF_BYTES = 25 * 1024 * 1024  # 25 MB cap per linked PDF
MAX_PDF_PAGES = 40
MIN_TEXT_CHARS = 220
CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]")
LATIN_WORD_RE = re.compile(r"\b[A-Za-z0-9_]+\b")
X_STATUS_PATH_RE = re.compile(r"^/[^/]+/status/\d+", re.IGNORECASE)
VIDEO_DOMAINS = {"youtube.com", "www.youtube.com", "youtu.be", "m.youtube.com", "vimeo.com"}
X_DOMAINS = {"x.com", "www.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com"}


def count_text_metrics(xhtml_or_text: str) -> Tuple[int, int]:
    """Return (latin_word_count, cjk_char_count) from HTML/XHTML or plain text."""
    plain = re.sub(r"<[^>]+>", " ", xhtml_or_text)
    cjk_count = len(CJK_CHAR_RE.findall(plain))
    latin_count = len(LATIN_WORD_RE.findall(plain))
    return latin_count, cjk_count


def clean_url(url: str) -> str:
    """Unescape HTML entities in URLs and strip common tracking query parameters."""
    unescaped = html.unescape(url).strip()
    parsed = urlparse(unescaped)
    if not parsed.query:
        return unescaped
    filtered = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if not k.lower().startswith(TRACKING_QUERY_PREFIXES)
        and k.lower() not in TRACKING_QUERY_KEYS
    ]
    return urlunparse(parsed._replace(query=urlencode(filtered, doseq=True)))


def extract_domain(url: str) -> str:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    return host


def is_pdf_url(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme in ("http", "https") and parsed.path.lower().endswith(".pdf")


def is_x_status_url(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    return parsed.scheme in ("http", "https") and host in X_DOMAINS and bool(X_STATUS_PATH_RE.match(parsed.path))


def is_video_url(url: str) -> bool:
    parsed = urlparse(url)
    return (parsed.hostname or "").lower() in VIDEO_DOMAINS


def should_skip_url(url: str) -> bool:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return True
    host = (parsed.hostname or "").lower()
    if host in SKIP_DOMAINS:
        return True
    path_lower = parsed.path.lower()
    if any(path_lower.endswith(ext) for ext in SKIP_EXTENSIONS):
        return True
    return False


def sanitize_fragment_to_xhtml(raw_html: str) -> Tuple[str, int]:
    """Convert an arbitrary HTML fragment into strict, e-ink-friendly XHTML.

    Returns (xhtml_string, word_count).
    """
    if not raw_html or not raw_html.strip():
        return "", 0

    try:
        root = lxml_html.fragment_fromstring(raw_html, create_parent="div")
    except Exception:
        escaped = html.escape(raw_html)
        words = len(re.findall(r"\w+", raw_html))
        return f"<p>{escaped}</p>", words

    def _clean(el: etree._Element) -> Optional[etree._Element]:
        if not isinstance(el.tag, str):
            return None
        tag = el.tag.lower()
        if tag in DROP_TREE_TAGS:
            return None

        attrs = dict(el.attrib)
        el.attrib.clear()
        if tag == "a":
            href = attrs.get("href", "").strip()
            if href.startswith(("http://", "https://")):
                el.set("href", href)
        elif tag in ("td", "th"):
            for attr_name in ("colspan", "rowspan"):
                val = attrs.get(attr_name, "").strip()
                if val.isdigit():
                    el.set(attr_name, val)

        new_children: List[etree._Element] = []
        for child in list(el):
            el.remove(child)
            if not isinstance(child.tag, str):
                if child.tail:
                    if new_children:
                        new_children[-1].tail = (new_children[-1].tail or "") + child.tail
                    else:
                        el.text = (el.text or "") + child.tail
                continue

            child_tag = child.tag.lower()
            if child_tag in DROP_TREE_TAGS:
                if child.tail:
                    if new_children:
                        new_children[-1].tail = (new_children[-1].tail or "") + child.tail
                    else:
                        el.text = (el.text or "") + child.tail
                continue

            cleaned = _clean(child)
            if cleaned is None:
                continue

            if cleaned.tag not in ALLOWED_TAGS:
                if cleaned.text:
                    if new_children:
                        new_children[-1].tail = (new_children[-1].tail or "") + cleaned.text
                    else:
                        el.text = (el.text or "") + cleaned.text
                for grand in list(cleaned):
                    cleaned.remove(grand)
                    new_children.append(grand)
                if cleaned.tail:
                    if new_children:
                        new_children[-1].tail = (new_children[-1].tail or "") + cleaned.tail
                    else:
                        el.text = (el.text or "") + cleaned.tail
            else:
                new_children.append(cleaned)

        el.tag = tag
        for child in new_children:
            el.append(child)
        # Drop empty <p> elements left behind after stripping <img>/<script>.
        if tag == "p" and len(el) == 0 and not (el.text and el.text.strip()):
            return None
        return el

    cleaned_root = _clean(root)
    if cleaned_root is None:
        return "", 0

    plain_text = " ".join("".join(cleaned_root.itertext()).split())
    word_count = len(re.findall(r"\b\w+\b", plain_text))

    parts: List[str] = []
    if cleaned_root.text and cleaned_root.text.strip():
        parts.append(f"<p>{html.escape(cleaned_root.text.strip())}</p>")
    for child in cleaned_root:
        parts.append(etree.tostring(child, method="xml", encoding="unicode"))
    xhtml = "\n".join(parts).strip()
    return xhtml, word_count


RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
INVALID_XML_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
BARE_TCO_RE = re.compile(r"^https?://t\.co/[A-Za-z0-9]+/?$")
RSS_CONTENT_ENCODED_TAG = "{http://purl.org/rss/1.0/modules/content/}encoded"
META_CHARSET_RE = re.compile(
    rb"""<meta[^>]+charset=["']?\s*([A-Za-z0-9._-]+)""",
    re.IGNORECASE,
)


def _detect_html_encoding(raw: bytes, content_type: str, resp_encoding: Optional[str]) -> str:
    """Resolve the true HTML character encoding without falling prey to requests' ISO-8859-1 default."""
    if "charset=" in content_type and resp_encoding:
        return resp_encoding
    head = raw[:4096]
    match = META_CHARSET_RE.search(head)
    if match:
        candidate = match.group(1).decode("ascii", errors="ignore").strip()
        if candidate:
            return candidate
    try:
        raw.decode("utf-8")
        return "utf-8"
    except UnicodeDecodeError:
        return resp_encoding or "utf-8"


@dataclass
class FetchResult:
    """Outcome of fetching a web page, including structured diagnostics on failure."""

    html: Optional[str] = None
    status_code: Optional[int] = None
    failure_reason: Optional[str] = None
    detail: str = ""


def _classify_http_failure(resp: requests.Response) -> Tuple[str, str]:
    """Classify a non-OK HTTP response into (reason_code, concise_detail)."""
    code = resp.status_code
    headers_lower = {k.lower(): v for k, v in resp.headers.items()}
    server = headers_lower.get("server", "").lower()
    set_cookie = headers_lower.get("set-cookie", "").lower()

    if "x-datadome" in headers_lower or "datadome=" in set_cookie:
        return "bot_protection", f"HTTP {code} (DataDome)"
    if "_px" in set_cookie or "x-px-" in " ".join(headers_lower.keys()):
        return "bot_protection", f"HTTP {code} (PerimeterX)"
    if "cf-mitigated" in headers_lower or ("cloudflare" in server and code in (403, 503)):
        return "bot_protection", f"HTTP {code} (Cloudflare)"
    if code == 403:
        return "bot_protection", "HTTP 403"
    if code in (401, 402):
        return "paywall_or_auth", f"HTTP {code}"
    if code in (404, 410):
        return "not_found", f"HTTP {code}"
    if code == 429:
        return "rate_limited", "HTTP 429"
    return "http_error", f"HTTP {code}"


def fetch_html_detailed(
    session: requests.Session,
    url: str,
    timeout: int = 12,
    max_retries: int = 2,
) -> FetchResult:
    """Fetch a web page with 206 support, size cap, retries, and structured failure diagnostics."""
    attempts = max(1, max_retries + 1)
    last_result = FetchResult(failure_reason="network_error", detail="unknown error")

    for attempt in range(attempts):
        try:
            with session.get(
                url,
                timeout=timeout,
                stream=True,
                allow_redirects=True,
                headers=DEFAULT_HEADERS,
            ) as resp:
                if resp.status_code in RETRYABLE_STATUS_CODES and attempt < attempts - 1:
                    logger.debug("Retryable HTTP %s for %s (attempt %d)", resp.status_code, url, attempt + 1)
                    time.sleep(1.0 * (attempt + 1))
                    continue

                if resp.status_code not in (200, 206):
                    reason, detail = _classify_http_failure(resp)
                    logger.debug("%s for %s", detail, url)
                    return FetchResult(status_code=resp.status_code, failure_reason=reason, detail=detail)

                content_type = resp.headers.get("Content-Type", "").lower()
                if (
                    content_type
                    and "html" not in content_type
                    and "text/plain" not in content_type
                    and "xml" not in content_type
                ):
                    detail = f"non-HTML Content-Type ({content_type.split(';')[0].strip()})"
                    logger.debug("Skipping %s for %s", detail, url)
                    return FetchResult(status_code=resp.status_code, failure_reason="non_html", detail=detail)

                chunks: List[bytes] = []
                total = 0
                for chunk in resp.iter_content(chunk_size=32768):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > MAX_RESPONSE_BYTES:
                        detail = f"page exceeded {MAX_RESPONSE_BYTES // (1024 * 1024)} MB cap"
                        logger.debug("%s: %s", detail, url)
                        return FetchResult(status_code=resp.status_code, failure_reason="too_large", detail=detail)
                    chunks.append(chunk)

                raw = b"".join(chunks)
                encoding = _detect_html_encoding(raw, content_type, resp.encoding)
                decoded = raw.decode(encoding, errors="replace")
                return FetchResult(html=decoded, status_code=resp.status_code)
        except requests.Timeout as exc:
            last_result = FetchResult(failure_reason="timeout", detail=f"timeout ({exc.__class__.__name__})")
            if attempt < attempts - 1:
                time.sleep(1.0 * (attempt + 1))
                continue
        except requests.RequestException as exc:
            last_result = FetchResult(failure_reason="network_error", detail=f"{exc.__class__.__name__}")
            if attempt < attempts - 1:
                time.sleep(1.0 * (attempt + 1))
                continue
        except Exception as exc:
            logger.debug("Failed fetching %s: %s", url, exc)
            return FetchResult(failure_reason="network_error", detail=exc.__class__.__name__)

    logger.debug("Failed fetching %s after %d attempt(s): %s", url, attempts, last_result.detail)
    return last_result


def fetch_html(session: requests.Session, url: str, timeout: int = 12) -> Optional[str]:
    """Fetch a web page with size cap and content-type check."""
    return fetch_html_detailed(session, url, timeout=timeout).html


def extract_article_xhtml(raw_html: str, url: str, min_chars: int = MIN_TEXT_CHARS) -> Tuple[str, int]:
    """Extract main readable article body via trafilatura and serialize as strict XHTML."""
    extracted = trafilatura.extract(
        raw_html,
        url=url,
        output_format="html",
        include_formatting=True,
        include_links=True,
        include_tables=True,
        include_images=False,
        include_comments=False,
        favor_precision=False,
    )
    if not extracted:
        return "", 0

    xhtml, word_count = sanitize_fragment_to_xhtml(extracted)
    text_only = re.sub(r"<[^>]+>", " ", xhtml)
    if len(" ".join(text_only.split())) < min_chars:
        return "", 0
    return xhtml, word_count


def extract_pdf_xhtml(
    pdf_bytes: bytes,
    max_pages: int = MAX_PDF_PAGES,
    min_chars: int = MIN_TEXT_CHARS,
) -> Tuple[str, int]:
    """Extract readable text from PDF bytes into strict e-ink XHTML."""
    try:
        from pypdf import PdfReader
    except ImportError:
        logger.debug("pypdf not installed; cannot extract PDF text.")
        return "", 0

    logging.getLogger("pypdf").setLevel(logging.ERROR)
    try:
        reader = PdfReader(io.BytesIO(pdf_bytes), strict=False)
    except Exception as exc:
        logger.debug("Failed parsing PDF: %s", exc)
        return "", 0

    total_pages = len(reader.pages)
    if total_pages == 0:
        return "", 0

    paragraphs: List[str] = []
    for page in reader.pages[:max_pages]:
        try:
            page_text = page.extract_text() or ""
        except Exception:
            continue
        cleaned = INVALID_XML_CHAR_RE.sub("", page_text)
        for block in re.split(r"\n\s*\n+", cleaned):
            normalized = " ".join(block.split()).strip()
            if normalized:
                paragraphs.append(normalized)

    plain = " ".join(paragraphs)
    if len(plain) < min_chars:
        return "", 0

    html_parts = [f"<p>{html.escape(p)}</p>" for p in paragraphs]
    if total_pages > max_pages:
        html_parts.append(
            f'<p class="fallback-note"><em>Showing text from the first {max_pages} of '
            f"{total_pages} pages of the linked PDF.</em></p>"
        )
    word_count = len(re.findall(r"\b\w+\b", plain))
    return "\n".join(html_parts), word_count


def fetch_pdf_xhtml(
    session: requests.Session,
    url: str,
    timeout: int = 20,
    max_pages: int = MAX_PDF_PAGES,
) -> Tuple[str, int, str]:
    """Download and extract text from a linked PDF. Returns (xhtml, words, failure_detail)."""
    try:
        with session.get(
            url,
            timeout=timeout,
            stream=True,
            allow_redirects=True,
            headers={"User-Agent": USER_AGENT, "Accept": "application/pdf,*/*;q=0.8"},
        ) as resp:
            if resp.status_code not in (200, 206):
                _, detail = _classify_http_failure(resp)
                return "", 0, detail

            chunks: List[bytes] = []
            total = 0
            for chunk in resp.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                total += len(chunk)
                if total > MAX_PDF_BYTES:
                    return "", 0, f"PDF exceeded {MAX_PDF_BYTES // (1024 * 1024)} MB cap"
                chunks.append(chunk)
            raw = b"".join(chunks)
    except Exception as exc:
        return "", 0, f"PDF fetch error ({exc.__class__.__name__})"

    xhtml, words = extract_pdf_xhtml(raw, max_pages=max_pages)
    if not xhtml:
        return "", 0, "PDF had no extractable text (likely scanned/image-only)"
    return xhtml, words, ""


def _normalize_path(url: str) -> str:
    return urlparse(url).path.rstrip("/").lower()


def parse_substack_feed_for_url(
    feed_xml: bytes | str,
    target_url: str,
    min_chars: int = MIN_TEXT_CHARS,
) -> Tuple[str, int]:
    """Extract a specific post's full HTML body from a Substack RSS `/feed` document."""
    try:
        root = ET.fromstring(feed_xml)
    except ET.ParseError:
        return "", 0

    target_path = _normalize_path(target_url)
    if not target_path:
        return "", 0

    for item in root.findall(".//item"):
        link = (item.findtext("link") or "").strip()
        if _normalize_path(link) != target_path:
            continue
        content_html = (item.findtext(RSS_CONTENT_ENCODED_TAG) or "").strip()
        if not content_html:
            continue
        xhtml, words = sanitize_fragment_to_xhtml(content_html)
        text_only = re.sub(r"<[^>]+>", " ", xhtml)
        if len(" ".join(text_only.split())) >= min_chars:
            return xhtml, words
    return "", 0


def fetch_substack_rss_xhtml(
    session: requests.Session,
    url: str,
    timeout: int = 12,
) -> Tuple[str, int]:
    """Fallback to `<origin>/feed` RSS XML for Substack posts blocked on HTML fetch."""
    parsed = urlparse(url)
    if not parsed.scheme or not parsed.netloc:
        return "", 0
    feed_url = f"{parsed.scheme}://{parsed.netloc}/feed"
    try:
        resp = session.get(
            feed_url,
            timeout=timeout,
            headers={"User-Agent": USER_AGENT, "Accept": "application/rss+xml,application/xml,text/xml,*/*"},
        )
        if resp.status_code != 200:
            return "", 0
        return parse_substack_feed_for_url(resp.content, url)
    except Exception as exc:
        logger.debug("Substack RSS fallback failed for %s: %s", url, exc)
        return "", 0


def parse_x_oembed_response(payload: Dict[str, Any]) -> Tuple[str, int, Optional[str]]:
    """Parse X public oEmbed JSON into (xhtml, words, special_reason).

    Returns special_reason='x_article' when the post is merely a t.co link to an X Article.
    """
    embed_html = (payload.get("html") or "").strip()
    if not embed_html:
        return "", 0, "empty"

    try:
        doc = lxml_html.fragment_fromstring(embed_html, create_parent="div")
    except Exception:
        return "", 0, "parse_error"

    p_nodes = doc.xpath(".//blockquote//p")
    if not p_nodes:
        return "", 0, "empty"

    raw_text = " ".join(" ".join("".join(p.itertext()).split()) for p in p_nodes).strip()
    if not raw_text:
        return "", 0, "empty"

    # X Articles appear in oEmbed as a single bare t.co redirect link with no body text.
    if BARE_TCO_RE.match(raw_text):
        return "", 0, "x_article"

    author_name = (payload.get("author_name") or "").strip()
    author_url = (payload.get("author_url") or "").strip()
    body_fragments = [etree.tostring(p, method="html", encoding="unicode") for p in p_nodes]
    inner_xhtml, words = sanitize_fragment_to_xhtml("\n".join(body_fragments))
    if not inner_xhtml or words < 5:
        return "", 0, "too_short"

    attr_html = ""
    if author_name:
        if author_url.startswith(("http://", "https://")):
            attr_html = f'<p>— <a href="{html.escape(author_url, quote=True)}">{html.escape(author_name)}</a></p>'
        else:
            attr_html = f"<p>— {html.escape(author_name)}</p>"

    xhtml = f"<blockquote>\n{inner_xhtml}\n</blockquote>\n{attr_html}".strip()
    return xhtml, words, None


def fetch_x_oembed_xhtml(
    session: requests.Session,
    url: str,
    timeout: int = 10,
) -> Tuple[str, int, Optional[str]]:
    """Fetch a standard X/Twitter post via X's public oEmbed endpoint (no login required)."""
    try:
        resp = session.get(
            "https://publish.x.com/oembed",
            params={"url": url, "omit_script": "true"},
            timeout=timeout,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        )
        if resp.status_code != 200:
            return "", 0, f"http_{resp.status_code}"
        return parse_x_oembed_response(resp.json())
    except Exception as exc:
        logger.debug("X oEmbed lookup failed for %s: %s", url, exc)
        return "", 0, "network_error"


def fetch_guardian_api_xhtml(
    session: requests.Session,
    url: str,
    api_key: Optional[str] = None,
    timeout: int = 12,
) -> Tuple[str, int]:
    """Optional fallback for theguardian.com articles when GUARDIAN_API_KEY is configured."""
    key = api_key if api_key is not None else os.environ.get("GUARDIAN_API_KEY", "").strip()
    if not key:
        return "", 0
    path = urlparse(url).path.lstrip("/")
    if not path:
        return "", 0
    try:
        resp = session.get(
            f"https://content.guardianapis.com/{path}",
            params={"api-key": key, "show-fields": "body"},
            timeout=timeout,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        )
        if resp.status_code != 200:
            return "", 0
        body_html = resp.json().get("response", {}).get("content", {}).get("fields", {}).get("body", "")
        if not body_html:
            return "", 0
        xhtml, words = sanitize_fragment_to_xhtml(body_html)
        text_only = re.sub(r"<[^>]+>", " ", xhtml)
        if len(" ".join(text_only.split())) < MIN_TEXT_CHARS:
            return "", 0
        return xhtml, words
    except Exception as exc:
        logger.debug("Guardian API fallback failed for %s: %s", url, exc)
        return "", 0
