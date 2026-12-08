from __future__ import annotations

from datetime import date
from pathlib import Path
from xml.etree import ElementTree as ET
import zipfile

from kobo_digest.epub_builder import build_epub
from kobo_digest.hsk import format_hsk_range, load_hsk30_lexicon, rate_hsk_difficulty
from kobo_digest.models import Article, Digest


def test_hsk30_lexicon_loads_expected_size():
    words, chars = load_hsk30_lexicon()
    assert len(words) >= 10000
    assert len(chars) == 3000
    assert words["爱"] == 1
    assert chars["爱"] == 1


def test_hsk_rating_orders_easy_medium_hard_passages():
    easy = (
        "我叫小明，今年二十岁。我每天早上七点起床，八点去学校上课。"
        "中午我和朋友在学校一起吃午饭，我们都喜欢吃米饭和面条。"
        "下午我有汉语课，老师很好，我非常喜欢学习汉语。"
    )
    intermediate = (
        "随着智能手机的普及，越来越多的人习惯在地铁或公交车上阅读新闻和电子书。"
        "这种方式虽然方便了大家利用碎片时间获取信息，但也让不少人养成了熬夜看手机的习惯，"
        "对视力和睡眠质量造成了一定影响。因此，专家建议合理安排电子设备的使用时间，"
        "保持健康的生活节奏。"
    )
    advanced = (
        "国际地缘政治博弈叠加宏观货币政策周期错位，导致新兴市场跨境资本流动波动加剧。"
        "监管机构亟须健全宏观审慎评估框架，防范系统性金融风险外溢，并在深化结构性改革的同时"
        "着力培育战略性新兴产业集群，以增强产业链供应链的韧性与自主可控能力。"
    )

    r_easy = rate_hsk_difficulty(easy)
    r_mid = rate_hsk_difficulty(intermediate)
    r_hard = rate_hsk_difficulty(advanced)

    assert r_easy is not None and r_mid is not None and r_hard is not None
    assert r_easy.level <= 2
    assert r_easy.band_label == "初等"
    assert r_easy.level < r_mid.level < r_hard.level
    assert r_hard.level >= 6

    for rating in (r_easy, r_mid, r_hard):
        assert rating.pct_1_3 + rating.pct_4_6 + rating.pct_7_9 + rating.pct_oov == 100
        assert 0 <= rating.char_coverage_6 <= 100


def test_hsk_rating_returns_none_for_english_or_short_text():
    assert rate_hsk_difficulty("This is purely English prose with no Chinese.") is None
    assert rate_hsk_difficulty("你好世界") is None


def test_hsk_renders_in_epub_toc_header_and_breakdown(tmp_path: Path):
    body_easy = (
        "<p>我叫小明，今年二十岁。我每天早上七点起床，八点去学校上课。"
        "中午我和朋友在学校一起吃午饭，我们都喜欢吃米饭和面条。"
        "下午我有汉语课，老师很好，我非常喜欢学习汉语。</p>"
    )
    body_hard = (
        "<p>监管机构亟须健全宏观审慎评估框架，防范系统性金融风险外溢，"
        "并在深化结构性改革的同时着力培育战略性新兴产业集群，"
        "以增强产业链供应链的韧性与自主可控能力。</p>"
    )
    r1 = rate_hsk_difficulty(body_easy)
    r2 = rate_hsk_difficulty(body_hard)
    assert r1 is not None and r2 is not None

    digest = Digest(
        source_code="CCTV",
        source_title="央视网精选",
        digest_date=date(2026, 12, 8),
        language="zh-Hans",
        articles=[
            Article(
                title="校园生活",
                url="https://news.cctv.com/2026/12/08/ARTI0001.shtml",
                body_xhtml=body_easy,
                source_name="央视网",
                section="生活",
                cjk_char_count=65,
                hsk=r1,
            ),
            Article(
                title="宏观金融观察",
                url="https://news.cctv.com/2026/12/08/ARTI0002.shtml",
                body_xhtml=body_hard,
                source_name="央视网",
                section="国内",
                cjk_char_count=72,
                hsk=r2,
            ),
        ],
    )
    assert format_hsk_range(digest.articles) == f"难度 {r1.label} 至 {r2.label}"

    out = tmp_path / digest.filename
    build_epub(digest, out)
    with zipfile.ZipFile(out, "r") as zf:
        overview = zf.read("OEBPS/overview.xhtml").decode("utf-8")
        assert f'class="hsk-badge">{r1.label}</span>' in overview
        assert f'class="hsk-badge">{r2.label}</span>' in overview
        assert f"难度 {r1.label} 至 {r2.label}" in overview

        nav = zf.read("OEBPS/nav.xhtml").decode("utf-8")
        assert f"1. [{r1.label}] 校园生活" in nav
        assert f"2. [{r2.label}] 宏观金融观察" in nav

        ncx = zf.read("OEBPS/toc.ncx").decode("utf-8")
        assert f"2. [{r2.label}] 宏观金融观察" in ncx

        art2 = zf.read("OEBPS/article_02.xhtml").decode("utf-8")
        assert 'class="hsk-box"' in art2
        assert f"HSK 3.0 难度：{r2.label}" in art2
        assert "词汇分布：" in art2

        for name in zf.namelist():
            if name.endswith((".xml", ".xhtml", ".opf", ".ncx")):
                ET.fromstring(zf.read(name))
