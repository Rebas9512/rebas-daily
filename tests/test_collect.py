"""采集层单元测试：URL 规范化、预筛匹配、解析器、入库合并语义。"""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from rebas import db as database
from rebas.collect import arxiv, boards
from rebas.collect.base import KeywordMatcher, canonicalize_url
from rebas.config import Interest, Profile, Source
from rebas.models import RawItem


def make_profile(**kw):
    return Profile(
        board="academic", name="t",
        interests=(Interest(name="t", weight=5,
                            keywords=kw.get("keywords", ("RL", "agent", "world model"))),),
        blocklist=kw.get("blocklist", ()),
    )


def make_source(**kw):
    defaults = dict(id="t", board="academic", name="t", type="rss",
                    endpoint="http://x", content="headline",
                    fetch_interval_hours=4, enabled=True)
    return Source(**{**defaults, **kw})


class TestCanonicalize:
    def test_strips_tracking_and_fragment(self):
        url = "HTTPS://Example.com/A/b/?utm_source=x&id=3&fbclid=y#frag"
        assert canonicalize_url(url) == "https://example.com/A/b?id=3"

    def test_trailing_slash(self):
        assert canonicalize_url("http://a.com/x/") == canonicalize_url("http://a.com/x")


class TestKeywordMatcher:
    def test_word_boundary_and_suffix(self):
        m = KeywordMatcher(make_profile())
        assert m.matches("Offline RL benchmarks")          # 精确
        assert m.matches("RLHF for language models")       # 后缀扩展
        assert m.matches("Multi-agent systems")            # 前有连字符=词边界
        assert m.matches("World models for robotics")      # 词组
        assert not m.matches("The world is round")         # 词组不拆散
        assert not m.matches("curl and URL parsing")       # RL 不做子串误命中

    def test_blocklist_wins(self):
        m = KeywordMatcher(make_profile(blocklist=("survey",)))
        assert not m.matches("A survey of RL methods")


ARXIV_FIXTURE = b"""<?xml version="1.0"?>
<rss version="2.0"><channel>
<item><title>Deep RL for Robots</title>
<link>https://arxiv.org/abs/2507.00001</link>
<description>arXiv:2507.00001 Announce Type: new\nAbstract: We study RL.</description>
<category>cs.LG</category></item>
<item><title>RL Paper Updated Again</title>
<link>https://arxiv.org/abs/2401.99999</link>
<description>arXiv:2401.99999 Announce Type: replace\nAbstract: Old RL paper.</description>
<category>cs.LG</category></item>
<item><title>Watching Paint Dry</title>
<link>https://arxiv.org/abs/2507.00002</link>
<description>arXiv:2507.00002 Announce Type: new\nAbstract: Nothing relevant.</description>
<category>cs.OH</category></item>
</channel></rss>"""


def test_arxiv_parser_filters():
    # prefilter=true（学术 arXiv 配置）：replace 类公告直接丢，不相关的计入预筛
    items, filtered = arxiv.parse_arxiv_rss(
        make_source(type="arxiv_rss", prefilter=True), ARXIV_FIXTURE,
        matcher=KeywordMatcher(make_profile()))
    assert [i.title for i in items] == ["Deep RL for Robots"]
    assert filtered == 1
    assert items[0].kind == "paper"
    assert items[0].url_canonical == "https://arxiv.org/abs/2507.00001"
    assert items[0].summary == "We study RL."


GH_FIXTURE = ("""junk<article class="Box-row">
<h2 class="h3 lh-condensed"><a href="/openai/codex-plugin-cc">x</a></h2>
<p class="col-9 color-fg-muted my-1 pr-4">A codex plugin.</p>
<span itemprop="programmingLanguage">Rust</span>
<span>2,804 stars today</span></article>""").encode()


def test_gh_trending_parser():
    items, _ = boards.parse_gh_trending(make_source(type="gh_trending"), GH_FIXTURE)
    assert len(items) == 1
    it = items[0]
    assert it.title == "openai/codex-plugin-cc"
    assert it.kind == "repo"
    assert it.signals == {"stars_today": 2804, "language": "Rust"}
    assert it.summary == "A codex plugin."


PM_EVENTS_FIXTURE = json.dumps([
    {"slug": "fed-decision-september", "title": "Fed Decision in September?",
     "volume24hr": 1745593.0, "endDate": "2026-09-16T18:00:00Z",
     "image": "https://polymarket-upload.s3.us-east-2.amazonaws.com/fed.png",
     "tags": [{"slug": "fed-rates"}, {"slug": "politics"}],
     "markets": [
         {"question": "Will the Fed cut 50bps?", "groupItemTitle": "50bp cut",
          "volume24hr": 900000,
          "outcomes": "[\"Yes\", \"No\"]", "outcomePrices": "[\"0.01\", \"0.99\"]"},
         {"question": "Will the Fed maintain rates?", "groupItemTitle": "No change",
          "volume24hr": 500000,
          "outcomes": "[\"Yes\", \"No\"]", "outcomePrices": "[\"0.78\", \"0.22\"]"},
     ]},
    {"slug": "mlb-game", "title": "Dodgers vs Braves", "volume24hr": 1900000.0,
     "tags": [{"slug": "sports"}, {"slug": "mlb"}], "markets": []},
    {"slug": "thin-market", "title": "Thin", "volume24hr": 900.0,
     "tags": [{"slug": "politics"}], "markets": []},
]).encode()


def test_polymarket_events_parser():
    """tag 黑名单滤体育赌局、量阈值滤薄盘；主市场按 24h 量选、首选项概率进 pm_prob。"""
    from rebas.collect.prediction import parse_polymarket_events

    src = make_source(id="pm-pol", type="polymarket_events", board="finance")
    items, skipped = parse_polymarket_events(src, PM_EVENTS_FIXTURE)
    assert len(items) == 1 and skipped == 2
    it = items[0]
    assert it.url == "https://polymarket.com/event/fed-decision-september"
    # 多选项事件：领跑者按 Yes 价（78% 的 maintain），不是成交量最大的近清算杂项（99% No）
    assert it.signals == {"pm_vol24_k": 1746, "pm_prob": 78}
    assert "领跑 No change 78%、50bp cut 1%" in it.summary
    assert "截至" in it.summary and "2026-09-16 截" in it.summary
    assert it.published_at is None and it.image_url.endswith("fed.png")


KALSHI_EVENTS_FIXTURE = json.dumps({"events": [
    {"event_ticker": "KXFEDDECISION-26SEP", "title": "Fed decision in Sep 2026?",
     "sub_title": "On Sep 16, 2026",
     "markets": [
         {"yes_sub_title": "Fed maintains rate", "last_price_dollars": "0.69",
          "volume_24h_fp": "115466.44", "open_interest_fp": "500"},
         {"yes_sub_title": "Cut 25bps", "last_price_dollars": "0.01",
          "volume_24h_fp": "74518.87", "open_interest_fp": "300"},
     ]},
    {"event_ticker": "KXDEAD-1", "title": "Dead market",
     "markets": [{"yes_sub_title": "Yes", "last_price_dollars": "0.99",
                  "volume_24h_fp": "3.00"}]},
]}).encode()


def test_kalshi_events_parser():
    """事件级成条；主市场按 24h 量选（maintain 非 cut）；死盘被量阈值滤掉。"""
    from rebas.collect.prediction import parse_kalshi_events

    src = make_source(id="kalshi-fed", type="kalshi_events", board="finance")
    items, skipped = parse_kalshi_events(src, KALSHI_EVENTS_FIXTURE)
    assert len(items) == 1 and skipped == 1
    it = items[0]
    assert it.title == "Fed decision in Sep 2026?（On Sep 16, 2026）"
    assert it.url == "https://kalshi.com/markets/KXFEDDECISION-26SEP"
    assert it.signals["pm_prob"] == 69                       # 主市场=量最大的 maintain
    assert "Fed maintains rate 69%" in it.summary and "Cut 25bps 1%" in it.summary


HF_MODELS_FIXTURE = json.dumps([
    {"id": "acme/nova-7b", "downloads": 12000, "likes": 300,
     "trendingScore": 98, "pipeline_tag": "text-generation"},
    {"id": "beta/mini-2", "downloads": 500, "likes": 20, "trendingScore": 55},
]).encode()


def test_hf_models_parser():
    """趋势榜返回顺序即名次（API 按 trendingScore 排序）；榜单窗口语义不设 published_at。"""
    from rebas.collect import hf

    items, _ = hf.parse_models(make_source(id="hf-m", type="hf_models", board="repos"),
                               HF_MODELS_FIXTURE)
    assert [it.signals["hf_rank"] for it in items] == [1, 2]
    top = items[0]
    assert top.title == "acme/nova-7b" and top.kind == "repo"
    assert top.published_at is None
    assert top.signals["hf_trending_score"] == 98


class TestInsertSemantics:
    def _item(self, **kw):
        defaults = dict(source_id="t", board="academic", url="https://arxiv.org/abs/1",
                        url_canonical="https://arxiv.org/abs/1", title="T", kind="paper")
        return RawItem(**{**defaults, **kw})

    def test_merge_signals(self, tmp_path):
        conn = database.init_db(tmp_path / "t.sqlite")
        assert database.insert_item(conn, self._item()) == "new"
        # HF papers 带热度信号进来 → 合并而非丢弃
        out = database.insert_item(conn, self._item(signals={"hf_upvotes": 42}))
        assert out == "merged"
        row = conn.execute("SELECT signals FROM raw_items").fetchone()
        assert "hf_upvotes" in row["signals"]
        # 完全重复 → dup
        assert database.insert_item(conn, self._item()) == "dup"

    def test_merge_image_urls(self, tmp_path):
        conn = database.init_db(tmp_path / "t.sqlite")
        database.insert_item(conn, self._item())
        # 升级前入库的旧条目：feed 再采带图库 → 回填
        out = database.insert_item(
            conn, self._item(image_urls=["https://x.com/1.jpg", "https://x.com/2.jpg"]))
        assert out == "merged"
        row = conn.execute("SELECT image_urls FROM raw_items").fetchone()
        assert json.loads(row["image_urls"]) == ["https://x.com/1.jpg",
                                                 "https://x.com/2.jpg"]
        # 已有图库不覆盖
        assert database.insert_item(
            conn, self._item(image_urls=["https://x.com/other.jpg"])) == "dup"

    def test_revive_window(self, tmp_path):
        conn = database.init_db(tmp_path / "t.sqlite")
        database.insert_item(conn, self._item())
        old = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat(timespec="seconds")
        conn.execute("UPDATE raw_items SET status='dropped', fetched_at=?", (old,))
        # 30 天后重新上榜 → revived 且状态复位
        out = database.insert_item(conn, self._item(), revive_days=14)
        assert out == "revived"
        assert conn.execute("SELECT status FROM raw_items").fetchone()["status"] == "new"
        # 未过窗口的处理过条目 → 保持 dup
        conn.execute("UPDATE raw_items SET status='dropped'")
        assert database.insert_item(conn, self._item(), revive_days=14) == "dup"

    def _signals(self, conn):
        return json.loads(conn.execute("SELECT signals FROM raw_items").fetchone()["signals"])

    def test_trend_growth_and_streak(self, tmp_path):
        """榜单趋势信号（2026-08-26）：环比=较上次上榜旧值的涨速；streak 同日不加、
        隔日 +1；环比每次重算（数值没动就归 0，不留陈旧涨幅）。"""
        conn = database.init_db(tmp_path / "t.sqlite")
        database.insert_item(conn, self._item(signals={"hf_downloads": 1000}),
                             revive_days=14)
        out = database.insert_item(conn, self._item(signals={"hf_downloads": 1500}),
                                   revive_days=14)
        assert out == "merged"
        sig = self._signals(conn)
        assert sig["hf_downloads_growth_pct"] == 50
        assert sig["trending_streak"] == 1                       # 同日重抓不加
        y = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(timespec="seconds")
        conn.execute("UPDATE raw_items SET last_seen_at=?", (y,))
        database.insert_item(conn, self._item(signals={"hf_downloads": 1500}),
                             revive_days=14)
        sig = self._signals(conn)
        assert sig["trending_streak"] == 2                       # 隔日在榜 +1
        assert sig["hf_downloads_growth_pct"] == 0               # 重算覆盖陈旧的 50
        # 非榜单源（revive_days=None）只算环比不记 streak
        conn2 = database.init_db(tmp_path / "t2.sqlite")
        database.insert_item(conn2, self._item(signals={"hf_upvotes": 10}))
        database.insert_item(conn2, self._item(signals={"hf_upvotes": 30}))
        sig2 = json.loads(conn2.execute("SELECT signals FROM raw_items").fetchone()["signals"])
        assert sig2["hf_upvotes_growth_pct"] == 200 and "trending_streak" not in sig2

    def test_pm_move_and_rearm(self, tmp_path):
        """盘口异动重激活：已处理条目 |pm_move_pp|≥阈值复位回候选池；小幅波动不动。"""
        conn = database.init_db(tmp_path / "t.sqlite")
        database.insert_item(conn, self._item(signals={"pm_prob": 30}),
                             revive_days=14, rearm_move_pp=15)
        conn.execute("UPDATE raw_items SET status='dropped'")
        out = database.insert_item(conn, self._item(signals={"pm_prob": 60}),
                                   revive_days=14, rearm_move_pp=15)
        assert out == "revived"                              # +30pp ≥ 15 → 重激活
        row = conn.execute("SELECT status, signals FROM raw_items").fetchone()
        assert row["status"] == "new"
        assert json.loads(row["signals"])["pm_move_pp"] == 30
        conn.execute("UPDATE raw_items SET status='dropped'")
        out = database.insert_item(conn, self._item(signals={"pm_prob": 62}),
                                   revive_days=14, rearm_move_pp=15)
        assert out == "merged"                               # +2pp 只刷信号不复位
        assert conn.execute("SELECT status FROM raw_items").fetchone()["status"] == "dropped"

    def test_refresh_summary(self, tmp_path):
        """预测市场摘要=赔率快照：refresh_summary 源 merge 时整体刷新，普通源只填空。"""
        conn = database.init_db(tmp_path / "t.sqlite")
        database.insert_item(conn, self._item(summary="盘口 30%"))
        out = database.insert_item(conn, self._item(summary="盘口 60%"),
                                   refresh_summary=True)
        assert out == "merged"
        assert conn.execute("SELECT summary FROM raw_items").fetchone()["summary"] == "盘口 60%"
        assert database.insert_item(conn, self._item(summary="盘口 99%")) == "dup"  # 无 flag 不覆盖

    def test_trend_stale_baseline_guard(self, tmp_path):
        """断档（>2 天）守卫：revive 级旧基线不算环比且清掉陈旧值、streak 重置——
        否则几周的正常累积会被算成暴涨。"""
        conn = database.init_db(tmp_path / "t.sqlite")
        database.insert_item(conn, self._item(signals={"hf_downloads": 1000}),
                             revive_days=14)
        database.insert_item(conn, self._item(signals={"hf_downloads": 1100}),
                             revive_days=14)
        assert self._signals(conn)["hf_downloads_growth_pct"] == 10
        old = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat(timespec="seconds")
        conn.execute("UPDATE raw_items SET status='dropped', last_seen_at=?, fetched_at=?",
                     (old, old))
        out = database.insert_item(conn, self._item(signals={"hf_downloads": 5000}),
                                   revive_days=14)
        assert out == "revived"
        sig = self._signals(conn)
        assert "hf_downloads_growth_pct" not in sig              # 陈旧环比清掉且不重算
        assert sig["trending_streak"] == 1 and sig["hf_downloads"] == 5000


def test_all_images():
    """图库提取：顺序保留、噪声过滤、相对路径补全、WP 多尺寸归一去重、封顶。"""
    from rebas.collect.base import all_images

    html = (
        '<img src="https://cdn.x.com/a.jpg">'
        '<img src="https://cdn.x.com/a-150x150.jpg">'      # 同图缩略尺寸 → 去重
        '<img src="/uploads/b.png">'                        # 相对路径按 base 补全
        '<img src="https://x.com/logo.svg">'                # 矢量图标 → 过滤
        '<img src="data:image/gif;base64,xx">'              # data URI → 过滤
        '<img src="https://secure.gravatar.com/avatar/x.jpg">'  # 头像 → 过滤
        '<img src="https://www.facebook.com/tr?id=1&ev=PageView&noscript=1">'  # 跟踪信标
        '<img src="https://sb.scorecardresearch.com/p?c1=2&c2=6035310">'      # 跟踪信标
        '<img src="https://cdn.x.com/c.jpg?w=1200">'
    )
    imgs = all_images(html, base_url="https://x.com/post")
    assert imgs == ["https://cdn.x.com/a.jpg", "https://x.com/uploads/b.png",
                    "https://cdn.x.com/c.jpg?w=1200"]
    # 无基准的相对路径丢弃；cap 生效
    assert all_images('<img src="/rel.jpg">') == []
    many = "".join(f'<img src="https://x.com/{i}.jpg">' for i in range(9))
    assert len(all_images(many)) == 6


FALLBACK_GIF = ("https://www.artnews.com/wp-content/themes/vip/pmc-artnews-2019/assets/"
                "public/lazyload-fallback.gif")


def test_lazy_image_attrs_and_placeholders():
    """懒加载取址（2026-11-29 ARTnews 配图成"灰点"）：data-lazy-src/data-src/data-original
    优先于 src；占位 gif、GitHub 头像按噪声滤掉；first_image 同样过滤（此前首图不过滤，
    svg 站标/占位图直接当了条目单图）。"""
    from rebas.collect.base import all_images, first_image, is_junk_image

    html = (
        f'<img class="c-lazy" src="{FALLBACK_GIF}" data-lazy-src="https://cdn.x/r1.jpg?w=400"'
        ' data-lazy-srcset="https://cdn.x/r1.jpg?w=800 800w">'
        '<img data-src="https://cdn.x/r2.jpg" src="data:image/gif;base64,R0lG">'
        "<img src='https://cdn.x/p.gif' data-original='https://cdn.x/r3.jpg'>"
        f'<img src="{FALLBACK_GIF}">'          # feedparser 剥掉 data-* 后的形态：只剩占位
        '<img src="https://avatars.githubusercontent.com/u/1?s=60&v=4">'
        '<img srcset="https://cdn.x/s.jpg 2x" src="https://cdn.x/r4.jpg">'   # srcset 不误当 src
    )
    assert all_images(html) == ["https://cdn.x/r1.jpg?w=400", "https://cdn.x/r2.jpg",
                                "https://cdn.x/r3.jpg", "https://cdn.x/r4.jpg"]
    assert first_image(f'<img src="{FALLBACK_GIF}"><img src="https://x.com/logo.svg">') is None
    assert first_image(f'<img src="{FALLBACK_GIF}"><img src="https://cdn.x/a.jpg">') \
        == "https://cdn.x/a.jpg"
    for u in (FALLBACK_GIF, "https://x.com/img/placeholder.png", "https://x.com/1x1.gif",
              "https://x.com/transparent.gif", "https://x.com/loading.gif"):
        assert is_junk_image(u), u
    assert not is_junk_image("https://www.artnews.com/wp-content/uploads/2026/11/37.jpg?w=1024")
    # 文件名级匹配：线上回扫抓到的误杀样本（真设计图，文件名只是含 transparent）
    assert not is_junk_image(
        "https://cms.abduzeedo.com/sites/default/files/originals/a24-home-transparent.png")


def test_entry_image_skips_junk_media():
    """feed 媒体图/附件同样过噪声：占位图在 media_content 时回落到 thumbnail。"""
    from rebas.collect.feeds import _entry_image

    entry = {"media_content": [{"url": FALLBACK_GIF}],
             "media_thumbnail": [{"url": "https://cdn.x/t.jpg"}]}
    assert _entry_image(entry) == "https://cdn.x/t.jpg"
    assert _entry_image({"enclosures": [{"type": "image/gif", "href": FALLBACK_GIF}],
                         "summary": f'<img src="{FALLBACK_GIF}">'}) is None


def test_feed_gallery():
    """feed 解析的正文图库：媒体主图作种子 + 正文多图，统一去重进 image_urls。"""
    from rebas.collect.feeds import parse_feed

    rss = b"""<?xml version="1.0"?><rss version="2.0"
        xmlns:media="http://search.yahoo.com/mrss/"
        xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel>
        <item><title>Gallery Post</title><link>https://x.com/post</link>
        <media:thumbnail url="https://cdn.x.com/lead-300x200.jpg"/>
        <content:encoded><![CDATA[
          <img src="https://cdn.x.com/lead.jpg">
          <img src="https://cdn.x.com/two.jpg">
          <img src="https://cdn.x.com/three.jpg">
        ]]></content:encoded>
        </item></channel></rss>"""
    items, _ = parse_feed(make_source(board="design"), rss, conn=None, client=None)
    it = items[0]
    assert it.image_url == "https://cdn.x.com/lead-300x200.jpg"   # 单图口径不变
    # 图库：主图种子在前，与正文里的原尺寸版归一去重
    assert it.image_urls == ["https://cdn.x.com/lead-300x200.jpg",
                             "https://cdn.x.com/two.jpg", "https://cdn.x.com/three.jpg"]


def test_feed_kind_override():
    """期刊 TOC 源 kind="paper" 覆盖生效；缺省源保持 article（沉淀期口径依赖）。"""
    from rebas.collect.feeds import parse_feed

    rss = b"""<?xml version="1.0"?><rss version="2.0"><channel>
        <item><title>Some Paper</title><link>http://j.org/p1</link>
        <pubDate>Fri, 03 Jul 2026 00:00:00 GMT</pubDate></item>
        </channel></rss>"""
    journal = make_source(id="nature", kind="paper")
    items, _ = parse_feed(journal, rss, conn=None, client=None)
    assert items[0].kind == "paper"
    plain = make_source(id="blog")
    items, _ = parse_feed(plain, rss, conn=None, client=None)
    assert items[0].kind == "article"


class TestJournalCollectors:
    """顶刊通道：OpenAlex 目录解析 + JMLR 卷页解析（arXiv 映射）。"""

    def test_openalex_journal_parser(self):
        from rebas.collect.journals import parse_openalex_journal

        payload = {"results": [
            {"display_name": "Adaptive Robust Confidence Intervals",
             "publication_date": "2026-06-01",          # 期号日期（会超窗，不应采用）
             "created_date": "2026-07-03",
             "doi": "https://doi.org/10.1214/xx",
             "locations": [{"landing_page_url": "https://doi.org/10.1214/xx"},
                           {"landing_page_url": "https://arxiv.org/abs/2301.01234v2"}],
             "abstract_inverted_index": {"robust": [1], "Adaptive": [0], "intervals.": [2]},
             "authorships": [{"author": {"display_name": "A. Zhang"}},
                             {"author": {"display_name": "B. Li"}}],
             "cited_by_count": 7},
            {"display_name": "No arXiv Version Here",
             "created_date": "2026-07-02",
             "doi": "https://doi.org/10.1214/yy",
             "locations": [], "authorships": []},
        ]}
        src = make_source(id="oa-test", board="data", type="openalex_journal")
        items, _ = parse_openalex_journal(src, json.dumps(payload).encode())
        assert len(items) == 2
        a, b = items
        assert a.kind == "paper"
        assert a.url == "https://arxiv.org/abs/2301.01234"     # arXiv 版优先且剥 vN
        assert a.published_at.startswith("2026-07-03")          # created_date 而非期号日期
        assert a.summary == "Adaptive robust intervals."
        assert a.author == "A. Zhang 等"
        assert a.signals["venue"] == "t" or a.signals["venue"]  # venue=源名
        assert a.signals["oa_paper_cites"] == 7
        assert b.url == "https://doi.org/10.1214/yy"            # 无 arXiv 退回 DOI

    def test_jmlr_volume_parser(self):
        from rebas.collect.journals import parse_jmlr_volume

        html = b"""<dl>
        <dt>Known Old Paper</dt>
        <dd><b><i>X. Yu</i></b>; (1):1-10, 2026.
        <br>[<a href='/papers/v27/26-0001.html'>abs</a>]</dd>
        <dt>Certified Machine Unlearning</dt>
        <dd><b><i>H. Zou, A. Auddy</i></b>; (2):1-58, 2026.
        <br>[<a href='/papers/v27/26-0002.html'>abs</a>]</dd>
        </dl>"""

        class FakeResp:
            status_code = 200
            text = """<feed xmlns="http://www.w3.org/2005/Atom"><entry>
                <id>http://arxiv.org/abs/2506.09999v1</id>
                <title>Certified Machine  Unlearning</title></entry></feed>"""

        class FakeClient:
            def get(self, url):
                return FakeResp()

        src = make_source(id="jmlr", type="jmlr_volume",
                          endpoint="https://www.jmlr.org/papers/v27/")
        items, _ = parse_jmlr_volume(src, html, conn=None, client=FakeClient())
        assert len(items) == 2
        assert items[0].url == "https://www.jmlr.org/papers/v27/26-0001.html"  # 标题不匹配退回 JMLR 链接
        assert items[1].url == "https://arxiv.org/abs/2506.09999"              # 精确匹配（含多空格归一）
        assert items[1].signals["jmlr_url"].endswith("26-0002.html")
        assert items[1].author == "H. Zou 等"
        assert all(i.kind == "paper" and i.published_at is None for i in items)


def test_window_clause_journal_pool(tmp_path):
    """顶刊池：池源候选在 pool_days 内可入窗（含无日期条目），过期出窗；非池源不受影响。"""
    from rebas.agents.stages import _window_clause
    from rebas.config import load_config

    conn = database.init_db(tmp_path / "t.sqlite")
    now = datetime.now(timezone.utc)

    def put(source_id, days_ago, with_date=True, url_suffix=""):
        ts = (now - timedelta(days=days_ago)).isoformat(timespec="seconds")
        item = RawItem(source_id=source_id, board="academic", kind="paper",
                       url=f"http://x/{source_id}/{days_ago}{url_suffix}",
                       url_canonical=f"http://x/{source_id}/{days_ago}{url_suffix}",
                       title=f"{source_id}-{days_ago}",
                       published_at=ts if with_date else None)
        database.insert_item(conn, item)
        if not with_date:
            conn.execute("UPDATE raw_items SET fetched_at=? WHERE url_canonical=?",
                         (ts, item.url_canonical))
            conn.commit()

    put("jmlr", 10)                                     # 池内（10 天前发表）
    put("jmlr", 40)                                     # 池过期
    put("jmlr", 11, with_date=False, url_suffix="-nd")  # 池内（无日期按 fetched_at）
    put("arxiv-x", 10)                                  # 非池源同龄 → 出窗

    clause, params = _window_clause(load_config(), pool_groups={30: ["jmlr"]})
    got = {r["title"] for r in conn.execute(
        f"SELECT title FROM raw_items WHERE {clause}", params)}
    assert got == {"jmlr-10", "jmlr-11"}   # 有日期+无日期在池，过期与非池源出窗

    # include_pool=False（主编清扫口径）：池内旧条目不在窗，不会被扫
    clause2, params2 = _window_clause(load_config(), include_pool=False)
    got2 = {r["title"] for r in conn.execute(
        f"SELECT title FROM raw_items WHERE {clause2}", params2)}
    assert "jmlr-10" not in got2


def test_openalex_dup_merge_and_lookup():
    """同题重复记录合并（时效取新+arXiv 取有）；DOI-only 记录走 arXiv 标题检索兜底。"""
    from rebas.collect.journals import parse_openalex_journal

    payload = {"results": [
        # 同一篇论文的两条记录：新 DOI-only + 旧 arXiv 版（07-06 期 JASA 实况）
        {"display_name": "Anytime-Valid Inference in Linear Models",
         "created_date": "2026-06-24", "doi": "https://doi.org/10.1080/yy",
         "locations": [], "authorships": []},
        {"display_name": "Anytime Valid Inference in Linear Models",
         "created_date": "2022-10-20", "doi": "https://doi.org/10.1080/yy",
         "locations": [{"landing_page_url": "https://arxiv.org/abs/2210.08589"}],
         "authorships": [{"author": {"display_name": "M. Lindon"}}]},
        # 纯 DOI 记录 → 标题检索兜底命中
        {"display_name": "Lonely Paper Without Locations",
         "created_date": "2026-07-01", "doi": "https://doi.org/10.1080/zz",
         "locations": [], "authorships": []},
    ]}

    class FakeResp:
        status_code = 200
        text = """<feed xmlns="http://www.w3.org/2005/Atom"><entry>
            <id>http://arxiv.org/abs/2507.11111v2</id>
            <title>Lonely Paper Without  Locations</title></entry></feed>"""

    class FakeClient:
        def get(self, url):
            return FakeResp()

    src = make_source(id="oa-test", board="data", type="openalex_journal")
    items, _ = parse_openalex_journal(src, json.dumps(payload).encode(),
                                      conn=None, client=FakeClient())
    assert len(items) == 2                                     # 三条记录 → 两篇论文
    a = next(i for i in items if "2210.08589" in i.url)
    assert a.published_at.startswith("2026-06-24")             # 时效取最新记录
    assert a.signals["doi"] == "https://doi.org/10.1080/yy"    # DOI 保留在信号
    assert a.author == "M. Lindon"                             # 作者从旧记录补齐
    b = next(i for i in items if "Lonely" in i.title)
    assert b.url == "https://arxiv.org/abs/2507.11111"         # 检索兜底命中


def test_prune_pool_exemption(tmp_path):
    """瘦身豁免：顶刊池源在池窗内保留摘要，非池源与出池条目照常清空。"""
    conn = database.init_db(tmp_path / "t.sqlite")
    now = datetime.now(timezone.utc)

    def put(source_id, days_ago):
        database.insert_item(conn, RawItem(
            source_id=source_id, board="data", kind="paper",
            url=f"http://x/{source_id}/{days_ago}", url_canonical=f"http://x/{source_id}/{days_ago}",
            title=f"{source_id}-{days_ago}", summary="摘要在此"))
        conn.execute("UPDATE raw_items SET fetched_at=? WHERE url_canonical=?",
                     ((now - timedelta(days=days_ago)).isoformat(timespec="seconds"),
                      f"http://x/{source_id}/{days_ago}"))
        conn.commit()

    put("oa-jasa", 10)     # 池内（10 天 < 30）→ 保留
    put("oa-jasa", 40)     # 出池 → 清空
    put("blog", 10)        # 非池源过 7 天 → 清空

    cutoff = (now - timedelta(days=7)).isoformat(timespec="seconds")
    pool_cut = (now - timedelta(days=30)).isoformat(timespec="seconds")
    n = database.prune_texts(conn, cutoff, pool_exemptions={pool_cut: ["oa-jasa"]})
    assert n == 2
    kept = {r["title"] for r in conn.execute(
        "SELECT title FROM raw_items WHERE summary IS NOT NULL")}
    assert kept == {"oa-jasa-10"}


def test_openalex_url_change_guard(tmp_path):
    """已以 DOI 入库的论文，本轮合并出 arXiv URL → 跳过不重复入池。"""
    from rebas.collect.journals import parse_openalex_journal

    conn = database.init_db(tmp_path / "t.sqlite")
    from rebas.collect.base import content_hash
    database.insert_item(conn, RawItem(
        source_id="oa-test", board="data", kind="paper",
        url="https://doi.org/10.1080/yy", url_canonical="https://doi.org/10.1080/yy",
        title="Anytime-Valid Inference in Linear Models",
        content_hash=content_hash("Anytime-Valid Inference in Linear Models")))
    payload = {"results": [
        {"display_name": "Anytime-Valid Inference in Linear Models",
         "created_date": "2026-07-04", "doi": "https://doi.org/10.1080/yy",
         "locations": [{"landing_page_url": "https://arxiv.org/abs/2210.08589"}],
         "authorships": []},
    ]}
    src = make_source(id="oa-test", board="data", type="openalex_journal")
    items, _ = parse_openalex_journal(src, json.dumps(payload).encode(), conn=conn)
    assert items == []      # 跨 URL 重复被拦下


REDDIT_FIXTURE = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:media="http://search.yahoo.com/mrss/">
<entry>
  <author><name>/u/builder</name></author>
  <content type="html">&lt;table&gt;&lt;tr&gt;&lt;td&gt;&lt;span&gt;&lt;a href="https://huggingface.co/acme/model-x"&gt;[link]&lt;/a&gt;&lt;/span&gt; &lt;span&gt;&lt;a href="https://www.reddit.com/r/LocalLLaMA/comments/aaa/model_x/"&gt;[comments]&lt;/a&gt;&lt;/span&gt;&lt;/td&gt;&lt;/tr&gt;&lt;/table&gt;</content>
  <link href="https://www.reddit.com/r/LocalLLaMA/comments/aaa/model_x/"/>
  <updated>2026-07-06T08:00:00+00:00</updated>
  <title>New open model X released</title>
  <media:thumbnail url="https://external-preview.redd.it/thumb1.png"/>
</entry>
<entry>
  <author><name>/u/asker</name></author>
  <content type="html">&lt;!-- SC_OFF --&gt;&lt;div class="md"&gt;&lt;p&gt;I benchmarked five quant runtimes and here are the numbers...&lt;/p&gt;&lt;/div&gt;&lt;!-- SC_ON --&gt; &lt;span&gt;&lt;a href="https://www.reddit.com/r/LocalLLaMA/comments/bbb/benchmarks/"&gt;[link]&lt;/a&gt;&lt;/span&gt;</content>
  <link href="https://www.reddit.com/r/LocalLLaMA/comments/bbb/benchmarks/"/>
  <updated>2026-07-06T09:30:00+00:00</updated>
  <title>Benchmark: five quant runtimes compared</title>
</entry>
<entry>
  <author><name>/u/imgposter</name></author>
  <content type="html">&lt;span&gt;&lt;a href="https://i.redd.it/pic.png"&gt;[link]&lt;/a&gt;&lt;/span&gt;</content>
  <link href="https://www.reddit.com/r/LocalLLaMA/comments/ccc/meme/"/>
  <updated>2026-07-06T10:00:00+00:00</updated>
  <title>Look at this chart</title>
  <media:thumbnail url="https://preview.redd.it/pic.png?width=640"/>
</entry>
</feed>"""


def test_reddit_rss_parser():
    """链接帖用外链（发现层合并去重）；自文帖用讨论页+selftext；redd.it 媒体不算外链。"""
    from rebas.collect.reddit import parse_reddit_rss

    src = make_source(id="reddit-t", type="reddit_rss", board="repos",
                      pace_seconds=90)
    items, filtered = parse_reddit_rss(src, REDDIT_FIXTURE)
    assert filtered == 0 and len(items) == 3
    link_post, self_post, img_post = items

    assert link_post.url == "https://huggingface.co/acme/model-x"   # 外链为条目 URL
    assert link_post.author == "builder"                            # /u/ 前缀剥掉
    assert link_post.image_url == "https://external-preview.redd.it/thumb1.png"
    assert link_post.summary is None                                # 链接帖无 selftext

    assert "reddit.com/r/LocalLLaMA/comments/bbb" in self_post.url  # 自文帖用讨论页
    assert "benchmarked five quant runtimes" in self_post.summary   # selftext 进 summary
    assert self_post.published_at == "2026-07-06T09:30:00+00:00"

    assert "reddit.com/r/LocalLLaMA/comments/ccc" in img_post.url   # redd.it 媒体≠外链


# Next.js flight 形态：数据以转义 JSON 埋在 self.__next_f.push([1,"…"]) 的字符串里
OPENROUTER_RANKINGS_FIXTURE = (
    b'<html><script>self.__next_f.push([1,"noise"])</script>'
    b'<script>self.__next_f.push([1,"{\\"initialRanking\\":{\\"rankingData\\":['
    b'{\\"date\\":\\"2026-08-26 00:00:00\\",\\"model_permaslug\\":\\"stealth/ox-alpha\\",'
    b'\\"total_completion_tokens\\":400000000000,\\"total_prompt_tokens\\":26600000000000,'
    b'\\"count\\":343000000,\\"change\\":null},'
    b'{\\"date\\":\\"2026-08-26 00:00:00\\",\\"model_permaslug\\":\\"z-ai/glm-5.3-20260816\\",'
    b'\\"total_completion_tokens\\":30000000000,\\"total_prompt_tokens\\":900000000000,'
    b'\\"count\\":11000000,\\"change\\":12.7},'
    b'{\\"date\\":\\"2026-08-26 00:00:00\\",\\"model_permaslug\\":\\"ds/v4-flash-20260731\\",'
    b'\\"total_completion_tokens\\":0,\\"total_prompt_tokens\\":400000000000,'
    b'\\"count\\":5000000,\\"change\\":0.5},'
    b'{\\"date\\":\\"2026-08-26 00:00:00\\",\\"model_permaslug\\":\\"ds/v4-flash-20260423\\",'
    b'\\"total_completion_tokens\\":0,\\"total_prompt_tokens\\":100000000000,'
    b'\\"count\\":1000000,\\"change\\":-0.9}'
    b']}}"])</script></html>'
)


def test_openrouter_rankings_parser():
    """flight 内嵌数据解析：名次按日 tokens 自算、permaslug 剥日期后缀、增速进信号；
    榜单语义（kind=repo、published_at=None）与 gh_trending/hf_models 对齐。"""
    from rebas.collect.openrouter import parse_openrouter_rankings

    src = make_source(id="or-rank", type="openrouter_rankings", board="repos")
    items, _ = parse_openrouter_rankings(src, OPENROUTER_RANKINGS_FIXTURE)
    # tokens 降序；同 slug 双版本（ds/v4-flash）聚合成一条
    assert [it.title for it in items] == ["stealth/ox-alpha", "z-ai/glm-5.3", "ds/v4-flash"]
    ox, glm, ds = items
    assert ox.url == "https://openrouter.ai/stealth/ox-alpha"        # 无日期后缀不剥
    assert glm.url == "https://openrouter.ai/z-ai/glm-5.3"           # -20260816 剥掉
    assert ox.signals["or_rank"] == 1 and "or_growth_pct" not in ox.signals  # change=null
    assert glm.signals["or_growth_pct"] == 1270                      # 12.7 → +1270%
    assert glm.signals["or_tokens_b"] == 930.0
    assert "第 2 位" in glm.summary and "+1270%" in glm.summary
    assert ox.kind == "repo" and ox.published_at is None             # 榜单窗口语义
    assert ox.author == "stealth"
    assert ds.signals["or_tokens_b"] == 500.0                        # 双版本 tokens 求和
    assert ds.signals["or_requests_m"] == 6.0
    assert ds.signals["or_growth_pct"] == 50                         # 增速取主导版本（0.5 非 -0.9）


def test_openrouter_rankings_missing_data_raises():
    """Next.js 构建产物改版（找不到 rankingData）必须抛错走 error 路径，不静默返回空。"""
    import pytest

    from rebas.collect.openrouter import parse_openrouter_rankings

    src = make_source(id="or-rank", type="openrouter_rankings", board="repos")
    with pytest.raises(RuntimeError, match="rankingData"):
        parse_openrouter_rankings(src, b'<html>self.__next_f.push([1,"nothing here"])</html>')


# 2026-09-02 改版后的 flight 形态：rankingData 只剩引用（"$4a:…"），真实数组在
# React Query 脱水态 "state":{"data":[…]}；且榜内残留改名模型的陈旧日期行
OPENROUTER_RANKINGS_DEHYDRATED_FIXTURE = (
    b'<html><script>self.__next_f.push([1,"102:[\\"$\\",\\"$L104\\",null,'
    b'{\\"initialRanking\\":{\\"rankingData\\":\\"$4a:props:state:queries:0:state:data\\",'
    b'\\"rankingType\\":\\"week\\"}}]\\n"])</script>'
    b'<script>self.__next_f.push([1,"4a:[\\"$\\",\\"$L100\\",null,{\\"state\\":'
    b'{\\"mutations\\":[],\\"queries\\":[{\\"dehydratedAt\\":1788391549923,\\"state\\":{\\"data\\":['
    b'{\\"date\\":\\"2026-09-01 00:00:00\\",\\"model_permaslug\\":\\"z-ai/glm-5.3-flash-20260826\\",'
    b'\\"total_completion_tokens\\":400000000000,\\"total_prompt_tokens\\":9600000000000,'
    b'\\"count\\":290000000,\\"change\\":null},'
    b'{\\"date\\":\\"2026-09-01 00:00:00\\",\\"model_permaslug\\":\\"openai/gpt-5.6-luna-20260709\\",'
    b'\\"total_completion_tokens\\":500000000000,\\"total_prompt_tokens\\":9000000000000,'
    b'\\"count\\":280000000,\\"change\\":1.29},'
    b'{\\"date\\":\\"2026-08-26 00:00:00\\",\\"model_permaslug\\":\\"stealth/ox-alpha\\",'
    b'\\"total_completion_tokens\\":400000000000,\\"total_prompt_tokens\\":3600000000000,'
    b'\\"count\\":120000000,\\"change\\":null}'
    b']}}]}}]\\n"])</script></html>'
)


def test_openrouter_rankings_dehydrated_format():
    """2026-09 改版：脱水态里挖数组照常出条目；陈旧日期行（揭面马甲）滤掉计入第二返回值。"""
    from rebas.collect.openrouter import parse_openrouter_rankings

    src = make_source(id="or-rank", type="openrouter_rankings", board="repos")
    items, stale = parse_openrouter_rankings(src, OPENROUTER_RANKINGS_DEHYDRATED_FIXTURE)
    assert stale == 1                                                # ox-alpha 旧行滤掉
    assert [it.title for it in items] == ["z-ai/glm-5.3-flash", "openai/gpt-5.6-luna"]
    glm, luna = items
    assert glm.signals["or_rank"] == 1 and "or_growth_pct" not in glm.signals
    assert luna.signals["or_growth_pct"] == 129
    assert glm.url == "https://openrouter.ai/z-ai/glm-5.3-flash"     # 日期后缀照剥


def test_openrouter_models_parser():
    """目录流：created 回看窗过滤（老模型永不出条目）、published_at=created 走正常出刊窗。"""
    import time as _time

    from rebas.collect.openrouter import parse_openrouter_models

    now = int(_time.time())
    catalog = json.dumps({"data": [
        {"id": "acme/nova-1", "name": "Acme: Nova 1", "created": now - 86400,
         "description": "d" * 600, "context_length": 200000},
        {"id": "old/model", "name": "Old", "created": now - 40 * 86400},
    ]}).encode()
    src = make_source(id="or-new", type="openrouter_models", board="repos")
    items, _ = parse_openrouter_models(src, catalog)
    assert len(items) == 1                                           # 老模型滤掉
    it = items[0]
    assert it.title == "Acme: Nova 1" and it.author == "acme"
    assert it.url == "https://openrouter.ai/acme/nova-1"
    assert it.published_at and it.published_at.endswith("+00:00")    # UTC ISO
    assert len(it.summary) == 500                                    # 描述截断
    assert it.signals["or_context"] == 200000 and it.kind == "repo"


def test_paced_lane_source_parsing():
    """pace_seconds 配置加载 + 双车道分流语义（bool(pace) == paced）。"""
    from rebas.config import load_sources

    # 含停用源一起查：nitter 源 2026-08-27 起因 xcancel 收 X Corp 停止函全体禁用，
    # reddit 源 2026-11-29 因 Reddit RSS 全站下线全体禁用——启用集里慢车道可以为空，
    # 但配置不变量对停用源同样成立（复活时直接生效，不能带着错配置回来）
    sources = load_sources(enabled_only=False)
    paced = [s for s in sources if s.pace_seconds > 0]
    # 慢车道成员只能是限速源类型（子集语义：出现别的类型才是错）
    assert paced and {s.type for s in paced} <= {"reddit_rss", "nitter_rss"}
    assert all(s.pace_seconds >= 60 for s in paced)        # 实测限速 ~1req/min，间隔须 ≥60s
    fast = {s.type for s in sources if not s.pace_seconds}
    assert not fast & {"reddit_rss", "nitter_rss"}         # 限速源绝不进并发快车道
    # xcancel RSS 按阅读器 UA 白名单放行（2026-08-26）：浏览器 UA 只拿占位 feed，
    # user_agent 覆盖是该通道的生存条件，掉了= 9 源静默空转（复活时仍须成立）
    for s in sources:
        if s.type == "nitter_rss":
            assert "rss.xcancel.com" in s.endpoint and s.user_agent


NITTER_FIXTURE = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss xmlns:dc="http://purl.org/dc/elements/1.1/" version="2.0"><channel>
<title>Andrej Karpathy / @karpathy</title><link>https://nitter.net/karpathy</link>
<item>
  <title>LLM agents are basically new operating systems</title>
  <dc:creator>@karpathy</dc:creator>
  <link>https://nitter.net/karpathy/status/123456789#m</link>
  <pubDate>Mon, 06 Jul 2026 08:00:00 GMT</pubDate>
  <description>&lt;p&gt;LLM agents are basically new operating systems&lt;/p&gt;</description>
</item>
<item>
  <title>nanochat is out</title>
  <dc:creator>@karpathy</dc:creator>
  <link>https://rss.xcancel.com/karpathy/status/987654321#m</link>
  <pubDate>Mon, 06 Jul 2026 09:00:00 GMT</pubDate>
  <description>&lt;p&gt;nanochat is out&lt;/p&gt;</description>
</item>
</channel></rss>"""


def test_nitter_rss_parser():
    """条目 URL 按主机改写回 x.com——镜像无关（nitter.net 死后切 xcancel 的教训：
    改写不能只认 nitter.* 域）；实例代理图丢弃。"""
    from rebas.collect.feeds import parse_nitter_rss

    src = make_source(id="x-t", type="nitter_rss", board="tech", pace_seconds=120)
    items, _ = parse_nitter_rss(src, NITTER_FIXTURE, conn=None, client=None)
    assert len(items) == 2
    it, it2 = items
    assert it.url == "https://x.com/karpathy/status/123456789"      # 改写 + 剥 #m
    assert it.url_canonical.startswith("https://x.com/")
    assert it.image_url is None                                     # 代理图不入库
    assert it.author == "@karpathy"
    assert it2.url == "https://x.com/karpathy/status/987654321"     # xcancel 域同样改写


def test_nitter_rss_placeholder_feed_raises():
    """xcancel 把 UA 移出白名单时返回 200 占位 feed（非 4xx）——必须抛错走 error 路径，
    否则是 admin 看不到的静默断供。"""
    import pytest

    from rebas.collect.feeds import parse_nitter_rss

    blocked = NITTER_FIXTURE.replace(
        b"<title>LLM agents are basically new operating systems</title>",
        b"<title>RSS reader not yet whitelisted!</title>")
    src = make_source(id="x-t", type="nitter_rss", board="tech", pace_seconds=120)
    with pytest.raises(RuntimeError, match="xcancel"):
        parse_nitter_rss(src, blocked, conn=None, client=None)


def test_fetch_url_user_agent_override():
    """源级 user_agent 须落到请求头——xcancel 白名单通道的生存条件
    （浏览器 UA 拿到的是 200 占位 feed，不报错、纯静默空转）。"""
    from types import SimpleNamespace

    from rebas.collect.base import fetch_url

    seen: dict = {}

    class StubClient:
        def get(self, url, headers=None):
            seen.update(headers or {})
            return SimpleNamespace(status_code=200, content=b"ok", headers={}, url="")

    r = fetch_url(StubClient(), "https://e/", user_agent="FreshRSS/1.24.0")
    assert seen["User-Agent"] == "FreshRSS/1.24.0" and r.status == 200
    seen.clear()
    fetch_url(StubClient(), "https://e/")
    assert "User-Agent" not in seen                       # 缺省不覆盖，走全局浏览器 UA


TRUTH_FIXTURE = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Donald J. Trump</title>
<item>
  <title>[No Title] - Post from July 6, 2026</title>
  <link>https://trumpstruth.org/statuses/39861</link>
  <description>Tariffs on semiconductor imports will be announced next week. Companies building in America pay NOTHING!</description>
  <pubDate>Mon, 06 Jul 2026 16:03:25 +0000</pubDate>
</item>
<item>
  <title>[No Title] - Post from July 6, 2026</title>
  <link>https://trumpstruth.org/statuses/39860</link>
  <description></description>
  <pubDate>Mon, 06 Jul 2026 15:00:00 +0000</pubDate>
</item>
</channel></rss>"""


def test_truth_rss_parser():
    """占位标题换成正文头部（粗筛候选行才有信息量）；纯转发无正文保持原样。"""
    from rebas.collect.feeds import parse_truth_rss

    src = make_source(id="truth-t", type="truth_rss", board="finance")
    items, _ = parse_truth_rss(src, TRUTH_FIXTURE, conn=None, client=None)
    assert len(items) == 2
    assert items[0].title.startswith("Tariffs on semiconductor imports")
    assert items[0].content_hash != items[1].content_hash   # 换标题后哈希重算
    assert items[1].title.startswith("[No Title]")          # 无正文保持原样


# ---- 信息源自修复兜底（2026-07-09）----

RSS_FALLBACK_FIXTURE = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>HN RSS</title>
<item><title>New LLM agent framework released</title>
  <link>https://example.com/llm-agent</link>
  <pubDate>Thu, 09 Jul 2026 12:00:00 GMT</pubDate></item>
<item><title>10 Best Coffee Shops in Berlin</title>
  <link>https://example.com/coffee</link>
  <pubDate>Thu, 09 Jul 2026 11:00:00 GMT</pubDate></item>
</channel></rss>"""


def test_error_backoff_ladder():
    """重试节律梯：首错回拨整间隔（下一轮 collect 立即重试，不受批次网格错位摆布）
    → 连败半间隔加密探测 → 长期死源（≥8）回正常间隔不高频空打。"""
    from rebas.collect.runner import _error_backoff_hours

    assert _error_backoff_hours(11, 1) == 11
    assert _error_backoff_hours(11, 2) == 5.5
    assert _error_backoff_hours(11, 7) == 5.5
    assert _error_backoff_hours(11, 8) == 0.0


def test_parse_feed_prefilter():
    """RSS 通道预筛（备用通道场景）：prefilter 源按画像关键词过滤，非 prefilter 不受影响。"""
    from rebas.collect.base import KeywordMatcher
    from rebas.collect.feeds import parse_feed
    from rebas.config import Interest, Profile

    matcher = KeywordMatcher(Profile(board="tech", name="t", interests=(
        Interest(name="AI", weight=5, keywords=("LLM", "agent")),)))
    src = make_source(id="hn", type="rss", prefilter=True)
    items, skipped = parse_feed(src, RSS_FALLBACK_FIXTURE, conn=None, client=None,
                                matcher=matcher)
    assert [i.title for i in items] == ["New LLM agent framework released"]
    assert skipped == 1
    items, skipped = parse_feed(make_source(id="hn2", type="rss"),
                                RSS_FALLBACK_FIXTURE, conn=None, client=None,
                                matcher=matcher)
    assert len(items) == 2 and skipped == 0


def test_parse_feed_gnews_skips_index_pages(tmp_path):
    """gnews 还原出的翻页归档页（/page/N）不入库（2026-08-08 artnet-news 实锤）。"""
    from rebas.collect.feeds import parse_feed

    conn = database.init_db(tmp_path / "t.sqlite")
    database.gnews_cache_put(conn, "https://news.google.com/rss/articles/a1",
                             "https://news.artnet.com/market/story-123")
    database.gnews_cache_put(conn, "https://news.google.com/rss/articles/a2",
                             "https://news.artnet.com/page/36?lid=")
    rss = """<?xml version="1.0"?><rss version="2.0"><channel>
      <item><title>Real Story - Artnet News</title>
        <link>https://news.google.com/rss/articles/a1</link></item>
      <item><title>Artnet PRO - Artnet News</title>
        <link>https://news.google.com/rss/articles/a2</link></item>
    </channel></rss>"""
    src = make_source(id="g", type="gnews_rss", board="art")
    items, skipped = parse_feed(src, rss, conn=conn, client=None)
    assert [i.url for i in items] == ["https://news.artnet.com/market/story-123"]
    assert skipped == 1


def test_runner_fallback_channel(tmp_path, monkeypatch):
    """备用通道：主通道抛错同轮改走备用端点（解析器按 fallback_type）——条目照常
    入库、last_status=fallback、连败计数照记；主通道恢复后 ok 归零 + 重定向提示。"""
    import dataclasses
    import urllib.error

    from rebas import db as database
    from rebas.collect import runner
    from rebas.collect.base import FetchResult
    from rebas.config import Interest, Profile, load_config

    src = make_source(id="hn-t", board="tech", type="hn_algolia",
                      endpoint="https://primary/api", prefilter=True,
                      fallback_type="rss", fallback_endpoint="https://fallback/rss")
    profile = Profile(board="tech", name="科技", interests=(
        Interest(name="AI", weight=5, keywords=("LLM", "agent")),))
    conf = dataclasses.replace(load_config(), data_dir=tmp_path)
    monkeypatch.setattr(runner, "load_config", lambda: conf)
    monkeypatch.setattr(runner, "load_sources", lambda enabled_only=False: [src])
    monkeypatch.setattr(runner, "load_profile", lambda b: profile)

    def fake_fetch(client, url, *, etag=None, last_modified=None, retries=2,
                   user_agent=None):
        if url == "https://primary/api":
            raise urllib.error.HTTPError(url, 400, "Bad Request", None, None)
        return FetchResult(status=200, data=RSS_FALLBACK_FIXTURE)
    monkeypatch.setattr(runner, "fetch_url", fake_fetch)

    s = {x.source_id: x for x in runner.run_collect()}["hn-t"]
    assert s.status == "fallback" and s.new == 1 and s.filtered_out == 1
    assert "备用通道" in s.counts_line()
    conn = database.connect(conf.db_path)
    st = conn.execute("SELECT * FROM fetch_state WHERE source_id='hn-t'").fetchone()
    assert st["last_status"] == "fallback" and st["error_streak"] == 1
    conn.close()

    # 主通道恢复（带一跳重定向）→ ok、连败归零、日志提示更新 endpoint
    monkeypatch.setattr(runner, "fetch_url", lambda client, url, **kw: FetchResult(
        status=200, data=b'{"hits": []}', final_url="https://primary/api/"))
    s = {x.source_id: x for x in runner.run_collect(force=True)}["hn-t"]
    assert s.status == "ok" and s.redirect == "https://primary/api/"
    assert "建议更新 endpoint" in s.counts_line()
    conn = database.connect(conf.db_path)
    st = conn.execute("SELECT * FROM fetch_state WHERE source_id='hn-t'").fetchone()
    assert st["last_status"] == "ok" and st["error_streak"] == 0
    conn.close()


def test_error_streak_accumulates_and_fast_retry(tmp_path, monkeypatch):
    """无备用通道的源：连败计数累计；首错后 last_fetch_at 回拨整间隔 → 立即再到期。"""
    import dataclasses
    import urllib.error
    from datetime import datetime, timezone

    from rebas import db as database
    from rebas.collect import runner
    from rebas.config import Interest, Profile, load_config

    src = make_source(id="s1", board="tech", type="rss",
                      endpoint="https://dead/feed", fetch_interval_hours=11)
    profile = Profile(board="tech", name="科技", interests=(
        Interest(name="AI", weight=5, keywords=("LLM",)),))
    conf = dataclasses.replace(load_config(), data_dir=tmp_path)
    monkeypatch.setattr(runner, "load_config", lambda: conf)
    monkeypatch.setattr(runner, "load_sources", lambda enabled_only=False: [src])
    monkeypatch.setattr(runner, "load_profile", lambda b: profile)

    def dead_fetch(client, url, **kw):
        raise urllib.error.HTTPError(url, 500, "Internal", None, None)
    monkeypatch.setattr(runner, "fetch_url", dead_fetch)

    runner.run_collect()
    conn = database.connect(conf.db_path)
    st = conn.execute("SELECT * FROM fetch_state WHERE source_id='s1'").fetchone()
    assert st["error_streak"] == 1
    # 首错：回拨整间隔 → 不等下个周期，下一轮 collect 立即到期重试
    assert runner._is_due(conn, src, datetime.now(timezone.utc))
    conn.close()

    runner.run_collect()          # 第二轮（已到期）再失败
    conn = database.connect(conf.db_path)
    st = conn.execute("SELECT * FROM fetch_state WHERE source_id='s1'").fetchone()
    assert st["error_streak"] == 2
    conn.close()


# ---------- TabArena 表格模型榜（2026-09-18） ----------

_TA_FIXTURE = (Path(__file__).parent / "fixtures"
               / "tabarena_leaderboard_2026-09-18.csv").read_bytes()


def test_tabarena_parser():
    """生产原样 CSV（09-18 快照，91 行）：按方法聚合变体取 Elo 前 20，ta_* 信号入库；
    榜单语义（kind=repo、published_at=None）与 gh_trending/openrouter_rankings 对齐。"""
    from rebas.collect.boards import parse_tabarena

    src = make_source(id="tabarena", type="tabarena_leaderboard", board="data")
    items, cut = parse_tabarena(src, _TA_FIXTURE)
    assert len(items) == 20 and cut == 71          # 91 行 → 聚合+截断
    top = items[0]
    assert top.title == "LimiX-2" and top.signals["ta_rank"] == 1
    assert top.signals["ta_elo"] == 1936
    assert top.signals["ta_class"] == "Foundation Model"
    assert top.signals["ta_variant"] == "default"           # 变体不进标题，进信号
    assert top.signals["ta_commercial"] is False            # 非商用许可=选题看点
    assert top.signals["ta_train_s1k"] == 30.94
    assert "第 1 位" in top.summary and "Elo 1936" in top.summary
    assert "不可商用" in top.summary
    assert top.kind == "repo" and top.published_at is None  # 榜单窗口语义
    assert top.url == "https://arxiv.org/abs/2609.17488"    # 读者点原址
    assert top.url_canonical == "https://tabarena.ai/?model=limix-2"
    # 名次严格按 Elo 降序
    elos = [it.signals["ta_elo"] for it in items]
    assert elos == sorted(elos, reverse=True)
    assert [it.signals["ta_rank"] for it in items] == list(range(1, 21))
    # github 条目取 owner 作者，arXiv 条目不瞎认
    causilo = next(it for it in items if it.title == "Causilo")
    assert causilo.author == "nums-ai"
    assert top.author is None


def test_tabarena_sibling_methods_keep_distinct_identity():
    """同一篇论文挂多个方法（TabPFN-3.5 与 -Fast 同指 arXiv:2609.17895）——身份按方法
    slug，不能用论文 URL 当 url_canonical，否则后来者被唯一约束静默吞掉。"""
    from rebas.collect.boards import parse_tabarena

    src = make_source(id="tabarena", type="tabarena_leaderboard", board="data")
    items, _ = parse_tabarena(src, _TA_FIXTURE)
    fast = next(it for it in items if it.title == "TabPFN-3.5-Fast")
    base = next(it for it in items if it.title == "TabPFN-3.5")
    assert fast.url == base.url                              # 同一篇论文
    assert fast.url_canonical != base.url_canonical          # 身份仍两条
    assert len({it.url_canonical for it in items}) == len(items)
    assert len({it.content_hash for it in items}) == len(items)


_TA_MINI_HEADER = ("#,Type,TypeName,Model,Elo [⬆️],Score [⬆️],Rank [⬇️],"
                   "Improvability (%) [⬇️],Median Train Time (s/1K) [⬇️],"
                   "Median Predict Time (s/1K) [⬇️],Commercial\n")


def test_tabarena_variant_aggregation_keeps_best():
    """一个方法三个变体（default/tuned/tuned + ensembled）聚成一条，取 Elo 最好的那个
    ——不聚合的话三行同 slug 会在批内互相顶掉，且榜位语义变成"变体位次"。"""
    from rebas.collect.boards import parse_tabarena

    csv_bytes = (_TA_MINI_HEADER +
                 "0,x,GBDT,[LightGBM (default)](https://github.com/microsoft/LightGBM),"
                 "1200.0,0.5,30.0,9.0,1.0,0.1,True\n"
                 "1,x,GBDT,[LightGBM (tuned + ensembled)](https://github.com/microsoft/LightGBM),"
                 "1400.0,0.7,20.0,5.0,3.0,0.2,True\n"
                 "2,x,GBDT,[LightGBM (tuned)](https://github.com/microsoft/LightGBM),"
                 "1300.0,0.6,25.0,7.0,2.0,0.15,True\n").encode()
    items, cut = parse_tabarena(make_source(id="ta", type="tabarena_leaderboard",
                                           board="data"), csv_bytes)
    assert len(items) == 1 and cut == 2
    it = items[0]
    assert it.title == "LightGBM"                            # 变体后缀不进标题
    assert it.signals["ta_elo"] == 1400 and it.signals["ta_variant"] == "tuned + ensembled"
    assert it.signals["ta_commercial"] is True and "可商用" in it.summary


def test_tabarena_header_decoration_change_still_parses():
    """表头排序箭头是装饰字符——换了/掉了仍要按前缀定位到列（openrouter 改版教训）。"""
    from rebas.collect.boards import parse_tabarena

    csv_bytes = ("#,Type,TypeName,Model,Elo [↑],Score,Rank,Improvability (%),"
                 "Median Train Time (s/1K),Median Predict Time (s/1K),Commercial\n"
                 "0,x,NN,[RealMLP (tuned)](https://github.com/dholzmueller/pytabkit),"
                 "1500.0,0.8,12.0,4.0,6.0,0.3,True\n").encode()
    items, _ = parse_tabarena(make_source(id="ta", type="tabarena_leaderboard",
                                          board="data"), csv_bytes)
    assert items[0].signals["ta_elo"] == 1500
    assert items[0].signals["ta_score"] == 0.8
    assert items[0].signals["ta_train_s1k"] == 6.0


def test_tabarena_missing_columns_raises():
    """导出格式改版（没了 Model/Elo 列）必须抛错走 error 路径，绝不静默返回空。"""
    import pytest

    from rebas.collect.boards import parse_tabarena

    src = make_source(id="ta", type="tabarena_leaderboard", board="data")
    with pytest.raises(RuntimeError, match="TabArena CSV"):
        parse_tabarena(src, b"method,rating\nLightGBM,1200\n")
    with pytest.raises(RuntimeError, match="TabArena CSV"):
        parse_tabarena(src, _TA_MINI_HEADER.encode())        # 只有表头无数据行


def test_tabarena_elo_move_signal(tmp_path):
    """Elo 走绝对值变动（1936→1960 是 +24 分，说成 +1.2% 无意义）；与盘口 pm_move_pp
    同享基线新鲜度守卫，且不触发预测市场的重激活口径。"""
    conn = database.init_db(tmp_path / "t.sqlite")
    base = dict(source_id="tabarena", board="data", kind="repo",
                url="https://arxiv.org/abs/2609.17488",
                url_canonical="https://tabarena.ai/?model=limix-2",
                title="LimiX-2", content_hash="h1")
    assert database.insert_item(conn, RawItem(**base, signals={"ta_elo": 1936}),
                                revive_days=14) == "new"
    out = database.insert_item(conn, RawItem(**base, signals={"ta_elo": 1960}),
                               revive_days=14)
    assert out == "merged"
    sig = json.loads(conn.execute(
        "SELECT signals FROM raw_items WHERE url_canonical=?",
        (base["url_canonical"],)).fetchone()["signals"])
    assert sig["ta_elo"] == 1960 and sig["ta_elo_move"] == 24
    assert sig["trending_streak"] == 1                    # 榜单源记在榜天数
    assert "pm_move_pp" not in sig
    conn.close()


def test_tabarena_registered_in_runner():
    """解析器注册 + 14 天回榜窗口（方法跌出前 20 再回来=趋势事件）。"""
    from rebas.collect import runner as collect_runner

    assert collect_runner.PARSERS["tabarena_leaderboard"] is not None
    assert collect_runner.REVIVE_DAYS["tabarena_leaderboard"] == 14


def test_tabarena_source_configured():
    """配置项自洽：开源板块（2026-12-07 数据版砍掉后并入，原 data）、榜单型 content=headline、
    端点指向 models 子集的 CSV。"""
    from rebas.config import load_sources

    src = next(s for s in load_sources() if s.id == "tabarena")
    assert src.board == "repos" and src.type == "tabarena_leaderboard"
    assert src.content == "headline" and src.enabled
    assert src.endpoint.endswith("/entrants_models/imputation_yes/splits_all"
                                 "/tasks_all/datasets_all/website_leaderboard.csv")


# ---- 2026-10-22 信息源维护：0 条护栏 + wp_json ----

def test_parse_feed_zero_entries_raises():
    """端点被跳转到 HTML 页仍回 200（pfn-tech 静默断供）→ 抛错进 error 路径。"""
    import pytest

    from rebas.collect import feeds
    html = b"<!doctype html><html><head><title>Blog</title></head><body>x</body></html>"
    with pytest.raises(RuntimeError, match="0 条"):
        feeds.parse_feed(make_source(type="rss"), html, conn=None, client=None)


def test_parse_feed_zero_entries_gnews_exempt():
    from rebas.collect import feeds
    empty = b'<?xml version="1.0"?><rss version="2.0"><channel><title>t</title></channel></rss>'
    assert feeds.parse_feed(make_source(type="gnews_rss"), empty,
                            conn=None, client=None) == ([], 0)


def test_parse_wp_json():
    from rebas.collect import feeds
    posts = [{
        "id": 1, "date": "2026-10-19T09:31:06", "date_gmt": "2026-10-19T13:31:06",
        "link": "https://www.printmag.com/design/a-post/",
        "title": {"rendered": "Type &#8217;s Future"},
        "excerpt": {"rendered": "<p>摘要</p>"},
        "content": {"rendered": '<p>正文全文</p><img src="https://www.printmag.com/i/2.jpg"/>'},
        "jetpack_featured_media_url": "https://www.printmag.com/i/1.jpg",
        "yoast_head_json": {"author": "Jane Doe"},
    }, {"id": 2, "link": "", "title": {"rendered": "无链接丢弃"}}]
    items, extra = feeds.parse_wp_json(
        make_source(type="wp_json", content="fulltext"), json.dumps(posts).encode())
    assert extra == 0 and len(items) == 1
    it = items[0]
    assert it.title == "Type ’s Future" and it.author == "Jane Doe"
    assert it.published_at == "2026-10-19T13:31:06+00:00"
    assert it.summary == "摘要" and "正文全文" in it.extracted_text
    assert it.image_url == "https://www.printmag.com/i/1.jpg"
    assert "https://www.printmag.com/i/2.jpg" in it.image_urls


def test_parse_wp_json_og_image_fallback_and_empty():
    import pytest

    from rebas.collect import feeds
    posts = [{"link": "https://x.org/p/", "title": {"rendered": "T"},
              "yoast_head_json": {"og_image": [{"url": "https://x.org/og.jpg"}]}}]
    items, _ = feeds.parse_wp_json(make_source(type="wp_json"), json.dumps(posts).encode())
    assert items[0].image_url == "https://x.org/og.jpg" and items[0].extracted_text is None
    with pytest.raises(RuntimeError):
        feeds.parse_wp_json(make_source(type="wp_json"), b"[]")
