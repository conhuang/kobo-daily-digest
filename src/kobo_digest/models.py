from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import List, Optional


@dataclass
class HskRating:
    """HSK 3.0 difficulty assessment and vocabulary breakdown for a Chinese article."""

    level: int  # 1..6, or 7 representing HSK 7–9
    label: str  # e.g. "HSK 5" or "HSK 7–9"
    band_label: str  # Official HSK 3.0 stage: "初等" (1-3), "中等" (4-6), "高等" (7-9)
    pct_1_3: int
    pct_4_6: int
    pct_7_9: int
    pct_oov: int
    char_coverage_6: int  # % of CJK characters covered by HSK 1–6 (1,800 chars)
    sample_hard_words: List[str] = field(default_factory=list)


@dataclass
class Comment:
    """A single discussion comment (possibly with nested replies), e.g. from Hacker News."""

    author: str
    body_xhtml: str
    replies: List[Comment] = field(default_factory=list)
    timestamp: Optional[int] = None

    def total_count(self) -> int:
        """Total number of comments in this subtree, including self."""
        return 1 + sum(reply.total_count() for reply in self.replies)


@dataclass
class Article:
    """A single cleaned article ready to be rendered as an EPUB chapter."""

    title: str
    url: str
    body_xhtml: str
    source_name: str
    section: Optional[str] = None
    author: Optional[str] = None
    domain: Optional[str] = None
    score: Optional[int] = None
    comment_count: Optional[int] = None
    comments_url: Optional[str] = None
    word_count: int = 0
    cjk_char_count: int = 0
    summary: Optional[str] = None
    hsk: Optional[HskRating] = None
    comments: List[Comment] = field(default_factory=list)

    @property
    def read_minutes(self) -> int:
        if self.cjk_char_count > 0:
            # ~260 CJK chars/min (comfortable upper-intermediate learner pace)
            mins = (self.cjk_char_count / 260.0) + (self.word_count / 220.0)
            return max(1, round(mins))
        if self.word_count <= 0:
            return 1
        return max(1, round(self.word_count / 220))


@dataclass
class Digest:
    """A collection of articles for one source on one calendar day."""

    source_code: str  # e.g. "HN", "TLDR", "BBC-ZH", "RUANYF", "CCTV"
    source_title: str  # e.g. "Hacker News", "TLDR Tech", "BBC 中文", "阮一峰科技爱好者周刊", "央视网精选"
    digest_date: date
    articles: List[Article] = field(default_factory=list)
    language: str = "en"  # BCP-47 language tag, e.g. "en", "zh-Hans"
    custom_title: Optional[str] = None

    @property
    def filename(self) -> str:
        return f"{self.digest_date.isoformat()}-{self.source_code}.epub"

    @property
    def title(self) -> str:
        if self.custom_title:
            return self.custom_title
        if self.language.startswith("zh"):
            return f"{self.source_title} — {self.digest_date.isoformat()}"
        return f"{self.source_title} Daily — {self.digest_date.isoformat()}"
