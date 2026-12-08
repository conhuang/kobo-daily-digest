from __future__ import annotations

from kobo_digest.article_extractor import _detect_html_encoding
from kobo_digest.fetcher_cctv import (
    clean_cctv_body_xhtml,
    extract_cctv_article_html,
    parse_cctv_jsonp,
    select_round_robin_articles,
)
from kobo_digest.models import Article

SAMPLE_JSONP = """china({"data":{"total":3,"list":[
  {"title":"国内要闻 &amp; 政策解读","url":"https://news.cctv.com/2026/12/08/ARTIaaa111261208.shtml?spm=123","focus_date":"2026-12-08 09:10:00"},
  {"title":"图集页面","url":"https://photo.cctv.com/2026/12/08/PHOAbbb222261208.shtml","focus_date":"2026-12-08 08:00:00"},
  {"title":"视频播报","url":"https://tv.cctv.com/2026/12/08/VIDEccc333261208.shtml","focus_date":"2026-12-08 07:00:00"},
  {"title":"重复条目","url":"https://news.cctv.com/2026/12/08/ARTIaaa111261208.shtml?spm=123","focus_date":"2026-12-08 09:10:00"}
]}});"""


def test_parse_cctv_jsonp_filters_non_articles_and_deduplicates():
    items = parse_cctv_jsonp(SAMPLE_JSONP)
    assert len(items) == 1
    assert items[0]["title"] == "国内要闻 & 政策解读"
    assert items[0]["url"] == "https://news.cctv.com/2026/12/08/ARTIaaa111261208.shtml?spm=123"
    assert items[0]["focus_date"] == "2026-12-08 09:10:00"


def test_extract_cctv_article_from_contentdate_script():
    long_para = "人工智能大模型在多模态理解与自然语言生成方面取得了显著进展，科研团队通过大量实验验证了模型对人类情绪维度的表征能力。" * 4
    raw_html = f"""\
<!DOCTYPE html>
<html>
<head><meta charset="utf-8"/></head>
<body>
  <div id="title_area">
    <h1>大模型形成&ldquo;情绪地图&rdquo;</h1>
    <div class="info1">科技日报 | 2026年12月08日 06:33:33</div>
  </div>
  <script type="text/javascript">
    var contentdate = '<p>\u3000\u3000{long_para}</p><p>编辑：甄涛</p><p>（总台央视记者 陈昱）</p>'
  </script>
  <div class="content_area" id="content_area"></div>
</body>
</html>
"""
    body_xhtml, page_title, publisher = extract_cctv_article_html(
        raw_html,
        "https://news.cctv.com/2026/12/08/ARTItest.shtml",
    )
    assert page_title == "大模型形成“情绪地图”"
    assert publisher == "科技日报"
    assert "人工智能大模型" in body_xhtml
    assert not body_xhtml.startswith("<p>\u3000")
    assert "编辑：甄涛" not in body_xhtml
    assert "总台央视记者" not in body_xhtml


def test_extract_cctv_article_from_classic_content_area():
    long_para = "冬季气候寒冷干燥，老年人应注意保暖和适度运动，保持规律作息，饮食清淡均衡，避免盲目进补导致肠胃负担加重。" * 5
    raw_html = f"""\
<!DOCTYPE html>
<html>
<head><meta charset="utf-8"/></head>
<body>
  <div id="title_area">
    <h1>冬季健康调养指南</h1>
    <div class="info">来源：<a href="https://example.com">中国青年报</a> | 2026年12月07日</div>
  </div>
  <div class="content_area" id="content_area">
    <p>\u3000\u3000{long_para}</p>
    <p>图表：宋博 漫画：朱慧卿</p>
    <p>新华社摄影部出品</p>
  </div>
</body>
</html>
"""
    body_xhtml, page_title, publisher = extract_cctv_article_html(
        raw_html,
        "https://jiankang.cctv.com/2026/12/07/ARTItest2.shtml",
    )
    assert page_title == "冬季健康调养指南"
    assert publisher == "中国青年报"
    assert "冬季气候寒冷干燥" in body_xhtml
    assert "图表：宋博" not in body_xhtml
    assert "新华社摄影部出品" not in body_xhtml


def test_clean_cctv_body_xhtml_strips_indentation_and_boilerplate():
    dirty = (
        "<p>\u3000\u3000正文第一段。</p>"
        "<p>责任编辑：刘亮</p>"
        "<p>   </p>"
        "<p>正文第二段。</p>"
    )
    cleaned = clean_cctv_body_xhtml(dirty)
    assert "<p>正文第一段。</p>" in cleaned
    assert "<p>正文第二段。</p>" in cleaned
    assert "责任编辑" not in cleaned


def test_select_round_robin_articles_balances_sections_and_deduplicates():
    def _art(section: str, title: str) -> Article:
        return Article(title=title, url=f"https://cctv.com/{title}", body_xhtml="<p>x</p>", source_name="央视网", section=section)

    buckets = [
        [_art("国内", "A1"), _art("国内", "A2"), _art("国内", "A3")],
        [_art("国际", "B1"), _art("国际", "A1")],  # duplicate title A1 skipped
        [_art("科技", "C1"), _art("科技", "C2")],
    ]
    selected = select_round_robin_articles(buckets, max_articles=5)
    assert [a.title for a in selected] == ["A1", "B1", "C1", "A2", "C2"]


def test_detect_html_encoding_handles_missing_header_charset():
    utf8_html = '<html><head><meta http-equiv="Content-Type" content="text/html; charset=utf-8"/></head><body>中文内容</body></html>'.encode("utf-8")
    assert _detect_html_encoding(utf8_html, "text/html", "ISO-8859-1").lower() == "utf-8"

    utf8_no_meta = "<html><body>纯粹的中文内容</body></html>".encode("utf-8")
    assert _detect_html_encoding(utf8_no_meta, "text/html", "ISO-8859-1").lower() == "utf-8"
