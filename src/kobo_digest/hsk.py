from __future__ import annotations

from collections import Counter
from functools import lru_cache
import gzip
import html
from importlib import resources
import json
import logging
import re
import threading
from typing import Dict, List, Optional, Sequence, Tuple

import jieba

from .models import Article, HskRating

logger = logging.getLogger(__name__)

_INIT_LOCK = threading.Lock()
_JIEBA_READY = False

LEVEL_KEY_TO_NUM: Dict[str, int] = {
    "1": 1,
    "2": 2,
    "3": 3,
    "4": 4,
    "5": 5,
    "6": 6,
    "7-9": 7,
}

CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
HTML_TAG_RE = re.compile(r"<[^>]+>")


def format_hsk_label(level: int) -> str:
    """Format an internal HSK 3.0 level integer (1..7) into a display badge."""
    if level >= 7:
        return "HSK 7–9"
    clamped = max(1, min(6, level))
    return f"HSK {clamped}"


def format_hsk_band(level: int) -> str:
    """Map an HSK 3.0 level (1..7) to its official three-stage proficiency band."""
    if level <= 3:
        return "初等"
    if level <= 6:
        return "中等"
    return "高等"


@lru_cache(maxsize=1)
def load_hsk30_lexicon() -> Tuple[Dict[str, int], Dict[str, int]]:
    """Load the bundled HSK 3.0 word and character tables into memory."""
    data_ref = resources.files("kobo_digest.data").joinpath("hsk30_lexicon.json.gz")
    with data_ref.open("rb") as raw_fp:
        with gzip.open(raw_fp, "rt", encoding="utf-8") as gz_fp:
            payload = json.load(gz_fp)

    word_levels: Dict[str, int] = {}
    for key, words in payload["words"].items():
        lvl = LEVEL_KEY_TO_NUM[key]
        for word in words:
            if word not in word_levels or lvl < word_levels[word]:
                word_levels[word] = lvl

    char_levels: Dict[str, int] = {}
    for key, chars in payload["chars"].items():
        lvl = LEVEL_KEY_TO_NUM[key]
        for ch in chars:
            if ch not in char_levels or lvl < char_levels[ch]:
                char_levels[ch] = lvl

    return word_levels, char_levels


def _ensure_jieba_initialized() -> None:
    global _JIEBA_READY
    if _JIEBA_READY:
        return
    with _INIT_LOCK:
        if not _JIEBA_READY:
            jieba.setLogLevel(logging.WARNING)
            jieba.initialize()
            _JIEBA_READY = True


def _decompose_oov_token(token: str, word_levels: Dict[str, int]) -> List[str]:
    """Unpack multi-word phrases glued together by jieba when cleanly composed of HSK words."""
    n = len(token)
    if n == 2:
        # Split 2-char glued elementary phrases (e.g. 看书, 每天, 七点, 这种) without breaking
        # genuine advanced 2-char compounds (e.g. 碎片, 爆燃, 超算).
        a, b = token[0], token[1]
        if word_levels.get(a, 99) <= 2 and word_levels.get(b, 99) <= 2:
            return [a, b]
        return [token]

    if n >= 3:
        dp: List[Optional[Tuple[float, List[str]]]] = [None] * (n + 1)
        dp[0] = (0.0, [])
        for i in range(n):
            state = dp[i]
            if state is None:
                continue
            cost_i, segs_i = state
            upper = min(n, i + 5)
            for j in range(i + 1, upper + 1):
                sub = token[i:j]
                if sub in word_levels:
                    # Prefer multi-character HSK words over single-character splits.
                    step_cost = 1.0 if (j - i) >= 2 else 1.4
                    cand = (cost_i + step_cost, segs_i + [sub])
                    existing = dp[j]
                    if existing is None or cand[0] < existing[0]:
                        dp[j] = cand
        final_state = dp[n]
        if final_state is not None:
            return final_state[1]

    return [token]


def _round_percentages_to_100(counts: Sequence[int]) -> List[int]:
    """Round non-negative bucket counts to integer percentages summing to 100 (largest remainder)."""
    total = sum(counts)
    if total <= 0:
        return [0 for _ in counts]
    exact = [(c * 100.0) / total for c in counts]
    floors = [int(x) for x in exact]
    remainder = 100 - sum(floors)
    order = sorted(range(len(counts)), key=lambda idx: (exact[idx] - floors[idx]), reverse=True)
    for idx in order[:remainder]:
        floors[idx] += 1
    return floors


def rate_hsk_difficulty(xhtml_or_text: str, min_cjk_chars: int = 20) -> Optional[HskRating]:
    """Rate a Simplified Chinese passage according to the HSK 3.0 standard (Levels 1–6 and 7–9).

    Returns None when the text has fewer than `min_cjk_chars` CJK characters.
    """
    if not xhtml_or_text:
        return None

    plain = html.unescape(HTML_TAG_RE.sub(" ", xhtml_or_text))
    chars = CJK_CHAR_RE.findall(plain)
    if len(chars) < min_cjk_chars:
        return None

    word_levels, char_levels = load_hsk30_lexicon()
    _ensure_jieba_initialized()

    tokens: List[str] = []
    for raw_tok in jieba.cut(plain):
        cleaned = "".join(CJK_CHAR_RE.findall(raw_tok))
        if not cleaned:
            continue
        if cleaned in word_levels:
            tokens.append(cleaned)
        else:
            tokens.extend(_decompose_oov_token(cleaned, word_levels))

    if not tokens:
        return None

    w_exact = {lvl: 0 for lvl in range(1, 9)}  # 8 = OOV (超纲)
    w_eff = {lvl: 0 for lvl in range(1, 9)}
    for tok in tokens:
        lvl = word_levels.get(tok)
        if lvl is not None:
            w_exact[lvl] += 1
            w_eff[lvl] += 1
        else:
            w_exact[8] += 1
            max_char_lvl = max(char_levels.get(ch, 8) for ch in tok)
            if max_char_lvl >= 7:
                w_eff[max_char_lvl] += 1
            else:
                # Non-HSK compound built from known HSK 1–6 characters (e.g. place names or
                # transparent compounds): estimate at max_char_lvl + 1 (at least 4, capped at 7–9).
                w_eff[min(7, max(4, max_char_lvl + 1))] += 1

    c_exact = {lvl: 0 for lvl in range(1, 9)}
    for ch in chars:
        c_exact[char_levels.get(ch, 8)] += 1

    total_words = len(tokens)
    total_chars = len(chars)

    eff_cum: Dict[int, float] = {}
    char_cum: Dict[int, float] = {}
    acc_w = 0
    acc_c = 0
    for lvl in range(1, 8):
        acc_w += w_eff[lvl]
        acc_c += c_exact[lvl]
        eff_cum[lvl] = acc_w / total_words
        char_cum[lvl] = acc_c / total_chars

    # Calibrated comprehension curve: lowest HSK 3.0 level reaching 90% combined coverage
    # (70% word coverage + 30% character coverage).
    assigned_level = 7
    for lvl in range(1, 8):
        combined = 0.70 * eff_cum[lvl] + 0.30 * char_cum[lvl]
        if combined >= 0.90:
            assigned_level = lvl
            break

    bucket_counts = [
        w_exact[1] + w_exact[2] + w_exact[3],
        w_exact[4] + w_exact[5] + w_exact[6],
        w_exact[7],
        w_exact[8],
    ]
    pct_1_3, pct_4_6, pct_7_9, pct_oov = _round_percentages_to_100(bucket_counts)
    char_coverage_6 = round(char_cum[6] * 100)

    # Pick up to 6 representative multi-character target words near or above the article's level.
    min_sample_level = max(4, min(assigned_level, 6))
    tok_freq = Counter(tokens)
    hard_candidates = [
        (word_levels[tok], tok_freq[tok], tok)
        for tok in tok_freq
        if len(tok) >= 2 and word_levels.get(tok, 0) >= min_sample_level
    ]
    hard_candidates.sort(key=lambda item: (-item[0], -item[1], item[2]))
    sample_hard_words = [tok for _, _, tok in hard_candidates[:6]]

    return HskRating(
        level=assigned_level,
        label=format_hsk_label(assigned_level),
        band_label=format_hsk_band(assigned_level),
        pct_1_3=pct_1_3,
        pct_4_6=pct_4_6,
        pct_7_9=pct_7_9,
        pct_oov=pct_oov,
        char_coverage_6=char_coverage_6,
        sample_hard_words=sample_hard_words,
    )


def format_hsk_range(articles: Sequence[Article]) -> Optional[str]:
    """Summarize the HSK difficulty span across a digest's articles."""
    levels = [a.hsk.level for a in articles if a.hsk is not None]
    if not levels:
        return None
    low, high = min(levels), max(levels)
    if low == high:
        return f"难度 {format_hsk_label(low)}"
    return f"难度 {format_hsk_label(low)} 至 {format_hsk_label(high)}"
