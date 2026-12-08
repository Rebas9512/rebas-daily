"""M3 管线测试：提示词模板渲染 + 阶段编排逻辑（不打真模型）。"""

import pytest

from rebas.agents.prompts import (
    background_block, check_block, profile_block, reader_block, render_prompt,
)
from rebas.config import Interest, Profile


def make_profile():
    return Profile(board="academic", name="学术 · AI/ML",
                   interests=(Interest("LLM", 5, ("LLM", "agent")),
                              Interest("世界模型", 5, ("world model",))),
                   reader_assumed="AI/ML 从业者",
                   reader_explain="子领域专门概念给一句白话")


class TestPromptTemplates:
    def test_all_templates_render(self):
        p = make_profile()
        pb = profile_block(p)
        assert "LLM（权重5）" in pb
        screen = render_prompt("screen", board_name=p.name, profile_block=pb,
                               count=2, items_block="[1] ...\n[2] ...")
        assert '{"scores"' in screen and "覆盖全部 2 条" in screen
        editor = render_prompt("editor", board_name=p.name, issue_date="2026-07-03",
                               count=2, profile_block=pb, feature_cap=4, brief_cap=5,
                               existing_block="（本期该板块尚无选题——常规选题轮）",
                               sibling_block="## 兄弟版面「商业」本期已定选题\n- x\n",
                               recent_threads_block="（空）", items_block="[1] ...")
        assert "thread_key" in editor and "材料深度决定篇幅" in editor
        assert "本期已有选题" in editor
        assert "兄弟版面「商业」" in editor     # 兄弟版面块（2026-11-13）
        # 薄材料新闻/repo 不压排版：主编被告知下游有调查编辑补材料
        assert "调查编辑" in editor and "仅标题" in editor
        checker = render_prompt("checker", topic_title="T", materials_block="[S1] ...")
        assert "multi|single|uncertain" in checker
        researcher = render_prompt("researcher", board_name=p.name,
                                   reader_block=reader_block(p), archive_days=30,
                                   archive_block="（30 天内无往期报道）",
                                   facts_max=6, topics_block="[T1] ...",
                                   odds_block="[P1]（Polymarket）Fed 决议 ｜ 快照",
                                   odds_max=2)
        assert "教科书级" in researcher and "宁缺毋滥" in researcher
        assert "AI/ML 从业者" in researcher   # 读者画像注入
        assert "need_articles" in researcher  # 往期全文索取协议
        assert "网络搜索工具" in researcher and "最多 6 条" in researcher  # 新闻调查补充
        assert "【可配盘口】" in researcher and "[P1]" in researcher  # 盘口池协议
        assert "最多 2 个" in researcher and '"odds"' in researcher
        r2 = render_prompt("researcher_articles", board_name=p.name,
                           reader_block=reader_block(p),
                           archive_articles_block="[A1] ...",
                           facts_max=6, topics_block="[T1] ...",
                           odds_block="（本期无盘口快照——odds 一律给空列表）",
                           odds_max=2)
        assert "follow_up" in r2 and "往期报道全文" in r2
        assert "需调查补充" in r2             # 第二轮同样带调查补充协议
        assert "可配盘口" in r2 and '"odds"' in r2  # 第二轮同样带盘口协议
        story = render_prompt("researcher_story", board_name=p.name,
                              reader_block=reader_block(p), stories_max=6,
                              topics_block="[T1] 【经典鉴赏】...")
        assert "轶事猎手" in story and "最多 6 条" in story
        assert "【经典鉴赏】" in story and "【新闻专题】" in story  # 两类检索取向分开写
        assert '"stories"' in story and "只写检索结果里有的" in story
        bg_check = render_prompt("checker_background", items_block="[T1] ...")
        assert "ok|fix|drop" in bg_check and "宁删勿留" in bg_check
        assert "[F#]" in bg_check and "门槛放宽" in bg_check  # facts 按新闻口径审
        assert "[S#]" in bg_check and "宁留勿删" in bg_check  # stories 策展宽松
        classic = render_prompt("editor_classic", day_rule="今天是油画日",
                                done_block="- 星月夜", retry_block="")
        assert "wiki_title" in classic and "经典" in classic
        assert "油画日" in classic and "自由日" in classic   # 双规则常驻模板可编辑
        from rebas.agents.prompts import images_block
        img = images_block([(1, "https://x.com/a.jpg")])
        common = dict(board_name=p.name, topic_title="T", reason="r",
                      background_block="- R-hat：...", materials_block="[S1] ...")
        # 2026-11-29 叙事化改版：解释型/叙事型/速览/快讯四个新闻写稿模板
        for name, extra in [("writer_explain", {}), ("writer_narrative", {})]:
            w = render_prompt(name, target_length=1200, check_block="（无）", plan_block="- 体裁：explain",
                              think_block="- claim：X", images_block=img, **common, **extra)
            assert "全刊口径" in w and "金句要省着用" in w   # style.md 自动注入（含金句限额）
            assert "- R-hat：..." in w and "- claim：X" in w
            assert "images_keep" in w and "图片编辑" in w and "IMG编号" in w  # 图片审选协议
        narrative = render_prompt("writer_narrative", target_length=1500, check_block="（无）",
                                  plan_block="-", think_block="-", images_block=img, **common)
        assert "你知道的一切" in narrative and "引号里的原话，必须出自材料" in narrative  # v4 口径+底线
        brief = render_prompt("writer_brief", target_length=300, max_length=350,
                              images_block=images_block([], is_brief=True), **common)
        assert "card_summary" in brief and "全刊口径" in brief and "本篇无图片材料" in brief
        flash = render_prompt("writer_flash", images_block=images_block([], is_brief=True), **common)
        assert "card_summary" in flash and "images_keep" in flash
        think = render_prompt("think", plan_block="（无）", anchor_bank="- 问法", used_block="（无）", **common)
        assert "编辑部在乎什么" in think and '"anchor"' in think and "strength" not in think
        layout = render_prompt("layout", board_name=p.name, topics_block="### [T1] ...")
        assert "新闻主干" in layout and "【次要】" in layout and "strength" not in layout
        audit = render_prompt("audit_story", body_md="正文", materials_all="[S1] ...")
        assert "多余的金句" in audit and "只删不软" in audit
        assert "flagged" not in render_prompt("dehedge", flagged="- 句", body_md="正文")
        main = render_prompt("research_story_main", board_name=p.name, reader_block=reader_block(p),
                             topic_title="T", reason="r", excerpt="[S1] ...", stories_max=8)
        assert '"items"' in main
        classic_d = render_prompt("editor_classic_design",
                                  day_rule="今天是平面设计日",
                                  done_block="- 红蓝椅", retry_block="")
        assert "wiki_title" in classic_d and "设计" in classic_d
        assert "产品与工业设计日" in classic_d and "自由日" in classic_d  # 轮换表可编辑
        docent_d = render_prompt("writer_classic_design", board_name="设计",
                                 topic_title="红蓝椅 — Rietveld", reason="r",
                                 target_length=1800, think_block="（无）", recent_arcs="（无记录）",
                                 check_block="- ...", background_block="- 风格派：...",
                                 images_block=images_block(
                                     [(1, "https://x.com/a.jpg")]),
                                 materials_block="[S1] ...")
        assert "设计博物馆" in docent_d and "事实底线" in docent_d and "金句要省着用" in docent_d
        assert "写作基调" not in docent_d   # 同艺术版：自带语域不注入 style.md
        assert "images_keep" in docent_d and "card_summary" in docent_d
        docent = render_prompt("writer_classic_art", board_name="艺术",
                               topic_title="宫娥 — 委拉斯开兹", reason="r",
                               target_length=1800, think_block="（无）", recent_arcs="（无记录）",
                               check_block="- ...", background_block="- 巴洛克：...",
                               images_block=images_block(
                                   [(1, "https://x.com/a.jpg")]),
                               materials_block="[S1] ...")
        assert "导览员" in docent and "事实底线" in docent   # 栏目语域 + 纪律不放松
        assert "写作基调" not in docent   # 不注入新闻向 style.md（自带语域）
        assert "images_keep" in docent and "card_summary" in docent  # 输出契约一致

    def test_check_block_formats(self):
        raw = ('{"claims":[{"claim":"X 提升 2 倍","support":1,"confidence":"single"}],'
               '"notes":"注意营销表述"}')
        block = check_block(raw)
        assert "[single] X 提升 2 倍（1 个独立信源）" in block
        assert "注意营销表述" in block
        assert "单一信源" in check_block(None)

    def test_background_block_formats(self):
        raw = ('{"context":"MCMC 收敛诊断的实现权衡",'
               '"concepts":[{"term":"R-hat","note":"判断多条链是否一致的指标"}],'
               '"follow_up":"上期讲了实现障碍，这期量化代价"}')
        block = background_block(raw)
        assert "领域语境：MCMC 收敛诊断的实现权衡" in block
        assert "- R-hat：判断多条链是否一致的指标" in block
        assert "往期脉络（本刊此前报道过的事件线）：上期讲了实现障碍" in block
        assert background_block(None) == "（无背景材料）"
        assert background_block('{"context":"","concepts":[]}') == "（无背景材料）"
        # 新闻调查补充 facts：单独成节，带来源归因指引；无来源的给"公开报道"兜底
        raw2 = ('{"context":"","concepts":[],"facts":['
                '{"fact":"公司 A 于周一宣布收购","source":"Reuters"},'
                '{"fact":"交易额 3 亿美元","source":""}]}')
        block2 = background_block(raw2)
        assert "调查补充" in block2 and "据 Reuters 报道" in block2
        assert "- 公司 A 于周一宣布收购（来源：Reuters）" in block2
        assert "- 交易额 3 亿美元（来源：公开报道）" in block2
        # 故事素材（2026-08-30）：单独成节，措辞给撰稿人留取舍权、传说不得坐实
        raw3 = ('{"context":"","concepts":[],"stories":['
                '{"story":"传说画作在大火里被抢出……","source":"普拉多官网"}]}')
        block3 = background_block(raw3)
        assert "故事素材" in block3 and "不必全用" in block3
        assert "不得写成坐实" in block3
        assert "- 传说画作在大火里被抢出……（来源：普拉多官网）" in block3
        # 相关盘口（2026-09-02）：单独成节，可选用 + 归因口径 + 数字以快照为准
        raw4 = ('{"context":"","concepts":[],"odds":['
                '{"market":"Fed Decision in September?",'
                '"line":"预测市场盘口（截至 09-02 18:00 UTC）：维持 66%",'
                '"url":"https://polymarket.com/event/fed","source":"Polymarket",'
                '"note":"市场对本次决议的押注"}]}')
        block4 = background_block(raw4)
        assert "相关盘口" in block4 and "可选用" in block4
        assert "盘口显示」口径归因" in block4 and "禁止外推" in block4
        assert ("- 【Polymarket】Fed Decision in September? ｜ "
                "预测市场盘口（截至 09-02 18:00 UTC）：维持 66%"
                "；与本题：市场对本次决议的押注") in block4


def test_thread_key_normalize():
    from rebas.agents.stages import _normalize_thread_key
    assert _normalize_thread_key("OpenAI GPT-5.6 Release!") == "openai-gpt-56-release"
    assert _normalize_thread_key("") == "untitled"


def test_window_settle(tmp_path):
    """论文沉淀期：paper 未满 settle 不入窗；article 不受沉淀期影响；窗口下限仍生效。"""
    import dataclasses
    from datetime import datetime, timedelta, timezone

    from rebas import db as database
    from rebas.agents.stages import _window_clause
    from rebas.config import load_config

    conn = database.init_db(tmp_path / "t.sqlite")
    now = datetime.now(timezone.utc)

    def ago(h):
        return (now - timedelta(hours=h)).isoformat(timespec="seconds")

    items = [  # (标签, kind, published_at, fetched_at)
        ("paper-fresh", "paper", ago(10), ago(1)),      # 未满沉淀期 → 排除
        ("paper-settled", "paper", ago(60), ago(1)),    # 已沉淀 → 入窗
        ("paper-stale", "paper", ago(120), ago(1)),     # 超窗口下限 → 排除
        ("article-fresh", "article", ago(10), ago(1)),  # article 无沉淀期 → 入窗
        ("undated", "article", None, ago(10)),          # 无日期按 fetched_at → 入窗
    ]
    for tag, kind, pub, fet in items:
        conn.execute(
            "INSERT INTO raw_items (source_id, board, url, url_canonical, title,"
            " kind, published_at, fetched_at, status) VALUES ('s','academic',?,?,?,?,?,?,'new')",
            (f"http://e/{tag}", f"http://e/{tag}", tag, kind, pub, fet))
    conn.commit()

    conf = dataclasses.replace(load_config(), window_hours=96, paper_settle_hours=48)
    clause, params = _window_clause(conf)
    got = {r["title"] for r in conn.execute(
        f"SELECT title FROM raw_items WHERE {clause}", params)}
    assert got == {"paper-settled", "article-fresh", "undated"}

    conf0 = dataclasses.replace(conf, paper_settle_hours=0)
    clause, params = _window_clause(conf0)
    got = {r["title"] for r in conn.execute(
        f"SELECT title FROM raw_items WHERE {clause}", params)}
    assert "paper-fresh" in got                          # settle=0 恢复当天入刊


def test_pipeline_status_order():
    from rebas.pipeline import STAGES, STATUS_AFTER, STATUS_ORDER
    # 每个阶段的完成态在顺序表中单调递增
    positions = [STATUS_ORDER.index(STATUS_AFTER[s]) for s in STAGES]
    assert positions == sorted(positions)
    assert STATUS_ORDER[0] == "pending"
    # 背调在取材后、核查前：背调产物与供稿论断一并核查，错误背景不进撰写
    assert (STAGES.index("fetch") < STAGES.index("research")
            < STAGES.index("checker") < STAGES.index("writer"))


# 撰写准备与核稿角色（2026-11-29 叙事化改版）：测试默认给最小合法回复，不占用写稿回复队列
_PREP_REPLIES = {
    "story_researcher": '{"items": [], "gaps": [], "assessment": "无"}',
    "thinker": '{"anchor": {"id": "无"}, "move": "", "question": "", "claim": ""}',
    "layout": '{"plans": []}',
    "auditor": '{"checks": [], "summary": "无", "revised_body_md": ""}',
}


class _FakeBackend:
    def __init__(self, *outputs, prep_replies=None):
        self.outputs = list(outputs)
        self.prompts = []
        self.images = []          # 每次调用收到的图片附件路径（撰写期图片审选）
        self.roles = []
        self.prep_replies = _PREP_REPLIES if prep_replies is None else prep_replies

    def complete(self, prompt, *, role="default", images=()):
        self.roles.append(role)
        if role in self.prep_replies:
            return self.prep_replies[role]
        self.prompts.append(prompt)
        self.images.append(tuple(images))
        return self.outputs.pop(0)


def test_stage_research(tmp_path):
    """背景调查：板块级开关、批量落库（未覆盖也落空产物）、已写报道跳过、幂等。"""
    import json

    from rebas import db as database
    from rebas.agents.stages import stage_research
    from rebas.config import load_config

    conn = database.init_db(tmp_path / "t.sqlite")
    conn.execute(
        "INSERT INTO raw_items (source_id, board, url, url_canonical, title, summary,"
        " fetched_at) VALUES ('s','quant','u','u','夏普论文','摘要','x')")
    iid = conn.execute("SELECT id FROM raw_items").fetchone()["id"]

    def add_topic(key, decision):
        conn.execute(
            "INSERT INTO topics (issue_date, board, title, thread_key, item_ids,"
            " decision, created_at, reason) VALUES"
            " ('2026-01-01','quant',?,?,?,?,'x','r')",
            (key, key, json.dumps([iid]), decision))
        return conn.execute("SELECT id FROM topics WHERE thread_key=?",
                            (key,)).fetchone()["id"]

    t1 = add_topic("t-one", "feature")
    t2 = add_topic("t-two", "brief")
    t3 = add_topic("t-done", "brief")
    conn.execute("INSERT INTO articles (topic_id, card_summary, body_md, created_at)"
                 " VALUES (?,'c','b','x')", (t3,))
    conn.commit()
    conf = load_config()

    # 无 [reader] 画像的板块整体跳过（商业/艺术）
    plain = Profile(board="finance", name="商业", interests=())
    assert "skipped" in stage_research(conn, conf, None, "finance", plain,
                                       "商业", "2026-01-01")

    profile = Profile(board="quant", name="量化", interests=(),
                      reader_assumed="懂 ML", reader_explain="金融概念要铺垫")
    backend = _FakeBackend(
        json.dumps({"topics": [
            {"id": t1, "context": "资产定价",
             "concepts": [{"term": "夏普比率", "note": "单位风险的超额收益"}]},
            "非法条目",                       # 字段级容错：非 dict 跳过
            {"id": 999999, "context": "", "concepts": []},   # 幽灵 id 忽略
        ]}, ensure_ascii=False),
        json.dumps({"topics": [{"id": t1, "stories": []}]}))   # story lane：无料可讲
    stats = stage_research(conn, conf, backend, "quant", profile, "量化", "2026-01-01")
    # 条目是 2 字摘要的 article → 两题都够薄材料新闻资格（investigated=2），模型没给 facts；
    # t1 是专题 → 进 story lane（t2 速览不进）
    assert stats == {"researched": 2, "with_background": 1, "archive_read": 0,
                     "investigated": 2, "story_topics": 1, "with_stories": 0,
                     "with_facts": 0, "odds_topics": 0, "with_odds": 0}
    assert "夏普论文" in backend.prompts[0]           # 材料节选入提示词
    assert "金融概念要铺垫" in backend.prompts[0]     # 读者画像入提示词
    assert "30 天内无往期报道" in backend.prompts[0]  # 空书架如实呈现
    assert "【需调查补充】" in backend.prompts[0]     # 薄材料新闻选题带标注

    bg1 = json.loads(conn.execute(
        "SELECT background FROM topics WHERE id=?", (t1,)).fetchone()[0])
    assert bg1 == {"context": "资产定价",
                   "concepts": [{"term": "夏普比率", "note": "单位风险的超额收益"}],
                   "facts": [], "follow_up": "", "stories": []}
    bg2 = json.loads(conn.execute(
        "SELECT background FROM topics WHERE id=?", (t2,)).fetchone()[0])
    assert bg2 == {"context": "", "concepts": [], "facts": [],
                   "follow_up": ""}  # 未覆盖也落空产物 = 幂等标记
    assert conn.execute("SELECT background FROM topics WHERE id=?",
                        (t3,)).fetchone()[0] is None  # 已有报道的不调查

    assert "skipped" in stage_research(conn, conf, backend, "quant", profile,
                                       "量化", "2026-01-01")  # 再跑无事可做


def test_stage_research_archive_followup(tmp_path):
    """往期查阅两轮协议：索引→索取全文→follow_up 落库；幽灵 id 不外传。"""
    import json

    from rebas import db as database
    from rebas.agents.stages import stage_research
    from rebas.config import load_config

    conn = database.init_db(tmp_path / "t.sqlite")
    conn.execute(
        "INSERT INTO raw_items (source_id, board, url, url_canonical, title, summary,"
        " fetched_at) VALUES ('s','quant','u','u','新进展','摘要','x')")
    iid = conn.execute("SELECT id FROM raw_items").fetchone()["id"]
    # 往期（07-01）报道过同一事件线，已有成文
    conn.execute(
        "INSERT INTO topics (issue_date, board, title, thread_key, item_ids, decision,"
        " created_at, reason) VALUES"
        " ('2026-07-01','quant','事件线首报','saga-key',?,'feature','x','r')",
        (json.dumps([iid]),))
    past = conn.execute("SELECT id FROM topics WHERE issue_date='2026-07-01'"
                        ).fetchone()["id"]
    conn.execute("INSERT INTO articles (topic_id, card_summary, body_md, created_at)"
                 " VALUES (?,'旧卡','上期正文细节','x')", (past,))
    conn.execute(
        "INSERT INTO topics (issue_date, board, title, thread_key, item_ids, decision,"
        " created_at, reason) VALUES"
        " ('2026-07-05','quant','事件线新篇','saga-key',?,'brief','x','r')",
        (json.dumps([iid]),))
    cur = conn.execute("SELECT id FROM topics WHERE issue_date='2026-07-05'"
                       ).fetchone()["id"]
    conn.commit()

    profile = Profile(board="quant", name="量化", interests=(),
                      reader_assumed="懂 ML", reader_explain="金融要铺垫")
    backend = _FakeBackend(
        json.dumps({"need_articles": [past, 999999]}),   # 幽灵 id 被过滤
        json.dumps({"topics": [{"id": cur, "context": "", "concepts": [],
                                "follow_up": "上期讲了 X，这期新在 Y"}]},
                   ensure_ascii=False))
    stats = stage_research(conn, load_config(), backend, "quant", profile,
                           "量化", "2026-07-05")
    assert stats == {"researched": 1, "with_background": 1, "archive_read": 1,
                     "investigated": 1, "story_topics": 0, "with_stories": 0,
                     "with_facts": 0, "odds_topics": 0, "with_odds": 0}
    assert f"[A{past}]" in backend.prompts[0]      # 第一轮见标题索引
    assert "上期正文细节" in backend.prompts[1]    # 第二轮见全文
    bg = json.loads(conn.execute("SELECT background FROM topics WHERE id=?",
                                 (cur,)).fetchone()[0])
    assert bg["follow_up"] == "上期讲了 X，这期新在 Y"


def test_stage_research_odds(tmp_path):
    """相关盘口（2026-09-02）：池行注入提示词、快照逐字回填、重复/幽灵编号丢弃、
    论文题不标注不吃 odds（代码层兜底）。"""
    import json
    from datetime import datetime, timezone

    from rebas import db as database
    from rebas.agents.stages import stage_research
    from rebas.config import load_config

    conn = database.init_db(tmp_path / "t.sqlite")
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    snap = "预测市场盘口（截至 09-02 18:00 UTC）：维持 66%；24h 交易 $2815k"
    conn.execute(
        "INSERT INTO raw_items (source_id, board, url, url_canonical, title, summary,"
        " fetched_at, signals) VALUES ('polymarket-hot','finance',"
        " 'https://polymarket.com/event/fed','https://polymarket.com/event/fed',"
        " 'Fed Decision in September?', ?, ?, ?)",
        (snap, now, json.dumps({"pm_vol24_k": 2815, "pm_prob": 66})))
    conn.execute(
        "INSERT INTO raw_items (source_id, board, url, url_canonical, title, summary,"
        " fetched_at) VALUES ('s','finance','u1','u1','就业数据爆冷','摘要', ?)", (now,))
    news_iid = conn.execute("SELECT id FROM raw_items WHERE url='u1'").fetchone()["id"]
    conn.execute(
        "INSERT INTO raw_items (source_id, board, url, url_canonical, title, summary,"
        " fetched_at, kind) VALUES ('s','finance','u2','u2','某论文','摘要', ?,"
        " 'paper')", (now,))
    paper_iid = conn.execute("SELECT id FROM raw_items WHERE url='u2'").fetchone()["id"]
    conn.execute(
        "INSERT INTO topics (issue_date, board, title, thread_key, item_ids, decision,"
        " created_at, reason) VALUES ('2026-01-01','finance','就业新闻','k1',?,"
        " 'brief','x','r')", (json.dumps([news_iid]),))
    t_news = conn.execute("SELECT id FROM topics WHERE thread_key='k1'").fetchone()["id"]
    conn.execute(
        "INSERT INTO topics (issue_date, board, title, thread_key, item_ids, decision,"
        " created_at, reason) VALUES ('2026-01-01','finance','论文题','k2',?,"
        " 'feature','x','r')", (json.dumps([paper_iid]),))
    t_paper = conn.execute("SELECT id FROM topics WHERE thread_key='k2'").fetchone()["id"]
    conn.commit()

    profile = Profile(board="finance", name="商业", interests=(),
                      reader_assumed="看财经新闻", reader_explain="宏观机制要铺垫")
    backend = _FakeBackend(json.dumps({"topics": [
        {"id": t_news, "context": "", "concepts": [],
         "odds": [{"p": 1, "note": "市场对本次决议的押注"},
                  {"p": 1, "note": "重复编号丢弃"},
                  {"p": 99, "note": "幽灵编号丢弃"}]},
        {"id": t_paper, "context": "", "concepts": [],
         "odds": [{"p": 1, "note": "论文题不该吃盘口"}]},
    ]}, ensure_ascii=False))
    stats = stage_research(conn, load_config(), backend, "finance", profile,
                           "商业", "2026-01-01")
    assert stats["odds_topics"] == 1 and stats["with_odds"] == 1

    assert "[P1]（Polymarket）Fed Decision in September? ｜ " + snap \
        in backend.prompts[0]                             # 池行原样入提示词
    # 新闻题双标注连排（薄材料+可配盘口）；论文题薄材料标注有、盘口标注无
    assert "就业新闻【需调查补充】【可配盘口】" in backend.prompts[0]
    assert "论文题【需调查补充】\n" in backend.prompts[0]

    bg_news = json.loads(conn.execute(
        "SELECT background FROM topics WHERE id=?", (t_news,)).fetchone()[0])
    assert bg_news["odds"] == [{
        "market": "Fed Decision in September?", "line": snap,
        "url": "https://polymarket.com/event/fed", "source": "Polymarket",
        "note": "市场对本次决议的押注"}]                  # 快照逐字回填，重复/幽灵全丢
    bg_paper = json.loads(conn.execute(
        "SELECT background FROM topics WHERE id=?", (t_paper,)).fetchone()[0])
    assert "odds" not in bg_paper                         # 未标注不吃 odds


def test_checker_background_review(tmp_path):
    """背景审核：ok 保留 / fix 换文本 / drop 删除 / 漏裁决保守保留；幂等。"""
    import json

    from rebas import db as database
    from rebas.agents.stages import stage_checker
    from rebas.config import load_config

    conn = database.init_db(tmp_path / "t.sqlite")
    bg0 = {"context": "", "follow_up": "", "concepts": [
        {"term": "对的", "note": "解释 A"},
        {"term": "小错", "note": "解释 B"},
        {"term": "大错", "note": "解释 C"},
        {"term": "漏审", "note": "解释 D"},
    ]}
    conn.execute(
        "INSERT INTO topics (issue_date, board, title, thread_key, item_ids, decision,"
        " created_at, background) VALUES"
        " ('2026-01-01','data','T','k','[]','brief','x',?)",
        (json.dumps(bg0, ensure_ascii=False),))
    tid = conn.execute("SELECT id FROM topics").fetchone()["id"]
    conn.commit()

    backend = _FakeBackend(json.dumps({"topics": [{"id": tid, "concepts": [
        {"term": "对的", "verdict": "ok", "note": ""},
        {"term": "小错", "verdict": "fix", "note": "修正后的解释 B"},
        {"term": "大错", "verdict": "drop", "note": ""},
    ]}]}, ensure_ascii=False))
    stats = stage_checker(conn, load_config(), backend, "data", "2026-01-01")
    assert stats == {"checked": 0, "bg_reviewed": 1, "bg_fixed": 1, "bg_dropped": 1,
                     "bg_facts_fixed": 0, "bg_facts_dropped": 0,
                     "bg_stories_fixed": 0, "bg_stories_dropped": 0}
    bg = json.loads(conn.execute("SELECT background FROM topics WHERE id=?",
                                 (tid,)).fetchone()[0])
    assert {c["term"]: c["note"] for c in bg["concepts"]} == {
        "对的": "解释 A", "小错": "修正后的解释 B", "漏审": "解释 D"}
    assert bg["reviewed"] is True
    # 幂等：已审的不再进清单（FakeBackend 无剩余输出，再调用会炸 → 证明没调）
    assert stage_checker(conn, load_config(), backend, "data",
                         "2026-01-01") == {"checked": 0}


def test_facts_eligibility(tmp_path):
    """调查补充资格：新闻按仅标题级；论文以原文缓存是否到手为准（2026-07-07）。"""
    import dataclasses

    from rebas.agents.stages import _facts_eligible
    from rebas.config import load_config

    conf = dataclasses.replace(load_config(), data_dir=tmp_path)

    def row(kind="article", text=None, summary=None, id=1,
            url="https://doi.org/10.1/x"):
        return {"id": id, "kind": kind, "extracted_text": text, "summary": summary,
                "url": url, "url_canonical": url}

    assert _facts_eligible(conf, [row(summary="仅标题级短摘要")])
    assert _facts_eligible(conf, [row(kind="repo", summary="短描述")])   # repo 也按新闻口径
    assert not _facts_eligible(conf, [row(text="厚" * 600)])              # 材料够厚不需要

    # 论文：原文拿不到（无缓存）→ 放行调查；摘要级厚度（<2000）也算薄
    assert _facts_eligible(conf, [row(kind="paper", summary="短")])
    assert _facts_eligible(conf, [row(kind="paper", summary="摘" * 1500)])
    # 材料超过论文门槛的不投
    assert not _facts_eligible(conf, [row(kind="paper", text="厚" * 2500)])
    # 原文缓存已到手（取材期精读成功）→ 不调查
    conf.paper_cache_dir.mkdir(parents=True)
    (conf.paper_cache_dir / "7.txt").write_text("论文原文", encoding="utf-8")
    assert not _facts_eligible(conf, [row(kind="paper", summary="短", id=7)])
    # 混合选题按论文口径：缓存归属条目（首个论文条目）有缓存 → 不调查
    assert not _facts_eligible(
        conf, [row(summary="短", id=3), row(kind="paper", summary="短", id=7)])


def test_stage_research_facts(tmp_path):
    """新闻调查补充：仅薄材料新闻题标注；facts 按上限截断；未标注题的 facts 被剥掉。"""
    import dataclasses
    import json

    from rebas import db as database
    from rebas.agents.stages import FACTS_MARK, stage_research
    from rebas.config import load_config

    conn = database.init_db(tmp_path / "t.sqlite")
    conn.execute(
        "INSERT INTO raw_items (source_id, board, url, url_canonical, title, summary,"
        " fetched_at) VALUES ('s','tech','u1','u1','只有标题的新闻',NULL,'x')")
    conn.execute(
        "INSERT INTO raw_items (source_id, board, url, url_canonical, title,"
        " extracted_text, fetched_at) VALUES ('s','tech','u2','u2','材料充足的新闻',?,'x')",
        ("厚" * 600,))
    thin_iid, fat_iid = [r["id"] for r in conn.execute(
        "SELECT id FROM raw_items ORDER BY id")]

    def add_topic(key, iid):
        conn.execute(
            "INSERT INTO topics (issue_date, board, title, thread_key, item_ids,"
            " decision, created_at, reason) VALUES"
            " ('2026-07-06','tech',?,?,?,'brief','x','r')",
            (key, key, json.dumps([iid])))
        return conn.execute("SELECT id FROM topics WHERE thread_key=?",
                            (key,)).fetchone()["id"]

    t_thin = add_topic("thin-news", thin_iid)
    t_fat = add_topic("fat-news", fat_iid)
    conn.commit()

    profile = Profile(board="tech", name="科技", interests=(),
                      reader_assumed="", reader_explain="科技新闻读者")
    backend = _FakeBackend(json.dumps({"topics": [
        {"id": t_thin, "context": "", "concepts": [], "facts": [
            {"fact": "事实一", "source": "Reuters"},
            {"fact": "事实二", "source": "官方博客"},
            {"fact": "事实三（超上限该截掉）", "source": "X"},
            {"fact": ""},                       # 空 fact 容错跳过
        ]},
        {"id": t_fat, "context": "", "concepts": [], "facts": [
            {"fact": "越权补充（未标注题不许有）", "source": "Y"}]},
    ]}, ensure_ascii=False))
    conf = dataclasses.replace(load_config(), research_facts_max=2)
    stats = stage_research(conn, conf, backend, "tech", profile, "科技", "2026-07-06")
    assert stats["investigated"] == 1 and stats["with_facts"] == 1
    assert f"thin-news{FACTS_MARK}" in backend.prompts[0]     # 薄题带标注
    fat_header = next(ln for ln in backend.prompts[0].splitlines()
                      if ln.startswith(f"[T{t_fat}]"))
    assert FACTS_MARK not in fat_header                       # 厚材料题无标注

    bg_thin = json.loads(conn.execute("SELECT background FROM topics WHERE id=?",
                                      (t_thin,)).fetchone()[0])
    assert bg_thin["facts"] == [{"fact": "事实一", "source": "Reuters"},
                                {"fact": "事实二", "source": "官方博客"}]  # 截到上限
    bg_fat = json.loads(conn.execute("SELECT background FROM topics WHERE id=?",
                                     (t_fat,)).fetchone()[0])
    assert bg_fat["facts"] == []       # 未标注题的 facts 代码层剥掉

    # research_facts_max=0 → 整体关闭，无题被标注
    conn.execute("UPDATE topics SET background=NULL")
    conn.commit()
    backend0 = _FakeBackend(json.dumps({"topics": []}))
    conf0 = dataclasses.replace(load_config(), research_facts_max=0)
    stats0 = stage_research(conn, conf0, backend0, "tech", profile, "科技", "2026-07-06")
    assert stats0["investigated"] == 0
    assert not any(FACTS_MARK in ln for ln in backend0.prompts[0].splitlines()
                   if ln.startswith("[T"))    # 关闭后无题被标注


def test_search_templates_carry_search_budget():
    """检索预算（2026-12-01）：所有联网角色的模板都注入 search_rules.md，
    渲染后无残留占位符；不联网的模板不带（白占提示词）。"""
    import re

    from rebas.agents.prompts import CONFIG_DIR, render_prompt

    search_tpls = ("researcher", "researcher_articles", "researcher_story",
                   "research_story_main", "research_story_classic",
                   "editor_classic", "editor_classic_design", "editor_classic_paper")
    for name in search_tpls:
        text = (CONFIG_DIR / "prompts" / f"{name}.md").read_text(encoding="utf-8")
        assert "${search_rules}" in text, name
        names = set(re.findall(r"\$\{(\w+)\}", text)) - {"search_rules", "style_block"}
        out = render_prompt(name, **{k: "X" for k in names})
        assert "检索预算" in out and 'response_length: "short"' in out, name
        assert "${" not in out, name
    for name in ("checker_background", "writer_brief", "think", "layout"):
        text = (CONFIG_DIR / "prompts" / f"{name}.md").read_text(encoding="utf-8")
        assert "${search_rules}" not in text, name


def test_stage_research_story_lane(tmp_path):
    """故事素材双 lane（2026-08-30）：facts lane 之后另起一次 story lane 调用——
    非头条的新闻专题查，速览与论文题不进清单；stories 落库并按上限截断。
    2026-12-01 去重：头条与经典鉴赏交给撰写阶段的故事主料背调，不进本 lane。"""
    import dataclasses
    import json

    from rebas import db as database
    from rebas.agents.stages import (
        FACTS_MARK, STORY_CLASSIC_MARK, STORY_NEWS_MARK, stage_research,
    )
    from rebas.config import load_config

    conn = database.init_db(tmp_path / "t.sqlite")
    conn.execute(
        "INSERT INTO raw_items (source_id, board, url, url_canonical, title,"
        " extracted_text, fetched_at) VALUES"
        " ('classic-art','art','w1','w1','宫娥（百科正文）',?,'x')", ("厚" * 800,))
    for key, url in (("普通厚新闻", "w2"), ("速览新闻", "w3"), ("头条新闻", "w5")):
        conn.execute(
            "INSERT INTO raw_items (source_id, board, url, url_canonical, title,"
            " extracted_text, fetched_at) VALUES ('s','art',?,?,?,?,'x')",
            (url, url, key, "厚" * 800))
    conn.execute(
        "INSERT INTO raw_items (source_id, board, kind, url, url_canonical, title,"
        " extracted_text, fetched_at) VALUES"
        " ('arxiv','art','paper','w4','w4','一篇论文',?,'x')", ("厚" * 800,))
    classic_iid, plain_iid, brief_iid, headline_iid, paper_iid = [
        r["id"] for r in conn.execute("SELECT id FROM raw_items ORDER BY id")]

    def add_topic(key, iid, decision="feature", slot=None):
        conn.execute(
            "INSERT INTO topics (issue_date, board, title, thread_key, item_ids,"
            " decision, slot, created_at, reason) VALUES"
            " ('2026-08-30','art',?,?,?,?,?,'x','r')",
            (key, key, json.dumps([iid]), decision, slot))
        return conn.execute("SELECT id FROM topics WHERE thread_key=?",
                            (key,)).fetchone()["id"]

    t_classic = add_topic("classic-las-meninas", classic_iid)
    t_plain = add_topic("plain-news", plain_iid)
    t_brief = add_topic("brief-news", brief_iid, "brief")
    t_headline = add_topic("headline-news", headline_iid, slot="headline")
    t_paper = add_topic("paper-topic", paper_iid)
    conn.commit()

    profile = Profile(board="art", name="艺术", interests=(),
                      reader_assumed="", reader_explain="背景故事切入")
    backend = _FakeBackend(
        json.dumps({"topics": [                      # facts lane：经典题按厚材料题办
            {"id": t_classic, "context": "巴洛克宫廷肖像", "concepts": [],
             "facts": [{"fact": "越权补充（未标注题不许有）", "source": "X"}]},
        ]}, ensure_ascii=False),
        json.dumps({"topics": [                      # story lane
            {"id": t_plain, "stories": [
                {"story": "传说画中公主的裙摆改过三次……", "source": "普拉多官网"},
                {"story": "画作 1734 年宫廷大火中被抢出……", "source": "艺术史媒体"},
                {"story": "超上限该截掉的第三条", "source": "X"},
                {"story": ""},                       # 空 story 容错跳过
            ]},
            {"id": 999999, "stories": [{"story": "幽灵 id", "source": "X"}]},
        ]}, ensure_ascii=False))
    conf = dataclasses.replace(load_config(), research_stories_max=2)
    stats = stage_research(conn, conf, backend, "art", profile, "艺术", "2026-08-30")
    assert len(backend.prompts) == 2                  # 两条 lane 各一次批量调用
    facts_prompt, story_prompt = backend.prompts
    assert "教科书级" in facts_prompt                  # 第一次 = researcher.md
    assert "轶事猎手" in story_prompt                  # 第二次 = researcher_story.md
    # 经典题在 facts lane 里已无故事标注（材料厚 → 也无 FACTS_MARK）
    classic_header = next(ln for ln in facts_prompt.splitlines()
                          if ln.startswith(f"[T{t_classic}]"))
    assert FACTS_MARK not in classic_header and "故事" not in classic_header

    # story 清单：非头条新闻专题进；经典题与头条（撰写阶段有主料背调）、速览、论文题不进
    assert f"[T{t_plain}] {STORY_NEWS_MARK}" in story_prompt
    assert STORY_CLASSIC_MARK not in story_prompt.split("## 选题清单")[-1]
    for tid in (t_classic, t_headline, t_brief, t_paper):
        assert f"[T{tid}]" not in story_prompt
    assert "检索预算" in story_prompt and "检索预算" in facts_prompt   # 联网角色带检索预算
    assert stats["story_topics"] == 1 and stats["with_stories"] == 1

    bg_plain = json.loads(conn.execute("SELECT background FROM topics WHERE id=?",
                                       (t_plain,)).fetchone()[0])
    assert bg_plain["stories"] == [
        {"story": "传说画中公主的裙摆改过三次……", "source": "普拉多官网"},
        {"story": "画作 1734 年宫廷大火中被抢出……", "source": "艺术史媒体"}]  # 截到上限
    bg = json.loads(conn.execute("SELECT background FROM topics WHERE id=?",
                                 (t_classic,)).fetchone()[0])
    assert bg["facts"] == []      # 经典题不再是调查补充题 → facts 代码层剥掉
    for tid in (t_classic, t_headline, t_brief):   # 无资格的题不落该键
        bg_x = json.loads(conn.execute("SELECT background FROM topics WHERE id=?",
                                       (tid,)).fetchone()[0])
        assert "stories" not in bg_x

    # research_stories_max=0 → 整条 lane 不跑（只有一次调用；否则 FakeBackend 会炸）
    conn.execute("UPDATE topics SET background=NULL")
    conn.commit()
    backend0 = _FakeBackend(json.dumps({"topics": []}))
    conf0 = dataclasses.replace(load_config(), research_stories_max=0)
    stats0 = stage_research(conn, conf0, backend0, "art", profile, "艺术", "2026-08-30")
    assert len(backend0.prompts) == 1 and stats0["story_topics"] == 0


def test_checker_background_review_facts(tmp_path):
    """facts 审核：ok 保留 / fix 换文本留来源 / drop 删 / 漏裁决保守保留；幂等。"""
    import json

    from rebas import db as database
    from rebas.agents.stages import stage_checker
    from rebas.config import load_config

    conn = database.init_db(tmp_path / "t.sqlite")
    bg0 = {"context": "", "follow_up": "", "concepts": [], "facts": [
        {"fact": "对的事实", "source": "Reuters"},
        {"fact": "小错事实", "source": "官方博客"},
        {"fact": "大错事实", "source": "X"},
        {"fact": "漏审事实", "source": ""},
    ]}
    conn.execute(
        "INSERT INTO topics (issue_date, board, title, thread_key, item_ids, decision,"
        " created_at, background) VALUES"
        " ('2026-01-01','tech','T','k','[]','brief','x',?)",
        (json.dumps(bg0, ensure_ascii=False),))
    tid = conn.execute("SELECT id FROM topics").fetchone()["id"]
    conn.commit()

    backend = _FakeBackend(json.dumps({"topics": [{"id": tid, "facts": [
        {"i": 1, "verdict": "ok", "note": ""},
        {"i": 2, "verdict": "fix", "note": "修正后的事实"},
        {"i": 3, "verdict": "drop", "note": ""},
        {"i": "非法序号", "verdict": "drop"},        # 容错跳过
    ]}]}, ensure_ascii=False))
    stats = stage_checker(conn, load_config(), backend, "tech", "2026-01-01")
    assert stats == {"checked": 0, "bg_reviewed": 1, "bg_fixed": 0, "bg_dropped": 0,
                     "bg_facts_fixed": 1, "bg_facts_dropped": 1,
                     "bg_stories_fixed": 0, "bg_stories_dropped": 0}
    assert "[F2] 小错事实（来源：官方博客）" in backend.prompts[0]  # 审核清单带编号与来源
    bg = json.loads(conn.execute("SELECT background FROM topics WHERE id=?",
                                 (tid,)).fetchone()[0])
    assert bg["facts"] == [
        {"fact": "对的事实", "source": "Reuters"},
        {"fact": "修正后的事实", "source": "官方博客"},   # fix 换文本、来源保留
        {"fact": "漏审事实", "source": ""},               # 漏裁决保守保留
    ]
    assert bg["reviewed"] is True
    # 幂等：已审的不再进清单（FakeBackend 无剩余输出，再调用会炸 → 证明没调）
    assert stage_checker(conn, load_config(), backend, "tech",
                         "2026-01-01") == {"checked": 0}


def test_checker_background_review_stories(tmp_path):
    """故事素材审核（2026-08-30）：只有 stories 的题也进审；ok/fix/drop 处置与统计；
    未落 stories 键的题不被凭空补键。"""
    import json

    from rebas import db as database
    from rebas.agents.stages import stage_checker
    from rebas.config import load_config

    conn = database.init_db(tmp_path / "t.sqlite")
    bg0 = {"context": "", "follow_up": "", "concepts": [], "facts": [],
           "stories": [
               {"story": "好故事", "source": "普拉多官网"},
               {"story": "口径要收紧的故事", "source": "艺术史媒体"},
               {"story": "查无此说的杜撰", "source": "X"},
               {"story": "漏审的故事", "source": ""},
           ]}
    conn.execute(   # check_notes 已有 = 供稿核查那步跳过，本例只看背景审核
        "INSERT INTO topics (issue_date, board, title, thread_key, item_ids, decision,"
        " created_at, background, check_notes) VALUES"
        " ('2026-08-30','art','T','k','[]','feature','x',?,'{}')",
        (json.dumps(bg0, ensure_ascii=False),))
    tid = conn.execute("SELECT id FROM topics").fetchone()["id"]
    # 同板块另一题只有 concepts（story lane 没覆盖）→ 一并进审但不长出 stories 键
    conn.execute(
        "INSERT INTO topics (issue_date, board, title, thread_key, item_ids, decision,"
        " created_at, background) VALUES"
        " ('2026-08-30','art','T2','k2','[]','brief','x',?)",
        (json.dumps({"context": "", "follow_up": "", "facts": [],
                     "concepts": [{"term": "风格派", "note": "解释"}]},
                    ensure_ascii=False),))
    tid2 = conn.execute("SELECT id FROM topics WHERE thread_key='k2'").fetchone()["id"]
    conn.commit()

    backend = _FakeBackend(json.dumps({"topics": [{"id": tid, "stories": [
        {"i": 1, "verdict": "ok", "note": ""},
        {"i": 2, "verdict": "fix", "note": "据传如此的收紧版表述"},
        {"i": 3, "verdict": "drop", "note": ""},
        {"i": "非法序号", "verdict": "drop"},        # 容错跳过
    ]}]}, ensure_ascii=False))
    stats = stage_checker(conn, load_config(), backend, "art", "2026-08-30")
    assert stats == {"checked": 0, "bg_reviewed": 2, "bg_fixed": 0, "bg_dropped": 0,
                     "bg_facts_fixed": 0, "bg_facts_dropped": 0,
                     "bg_stories_fixed": 1, "bg_stories_dropped": 1}
    assert "[S2] 口径要收紧的故事（来源：艺术史媒体）" in backend.prompts[0]
    bg = json.loads(conn.execute("SELECT background FROM topics WHERE id=?",
                                 (tid,)).fetchone()[0])
    assert bg["stories"] == [
        {"story": "好故事", "source": "普拉多官网"},
        {"story": "据传如此的收紧版表述", "source": "艺术史媒体"},  # fix 换文本留来源
        {"story": "漏审的故事", "source": ""},                      # 漏裁决保守保留
    ]
    assert bg["reviewed"] is True
    bg2 = json.loads(conn.execute("SELECT background FROM topics WHERE id=?",
                                  (tid2,)).fetchone()[0])
    assert "stories" not in bg2 and bg2["reviewed"] is True


class TestEditorSiblings:
    """兄弟版面（2026-11-13）：科技/商业、设计/艺术主编互相看到对方本期选题，同一事件
    只上一个版面（科技/商业 30 天撞题 18 次，黄仁勋辞任两版标题一字不差）。"""

    D = "2026-11-13"

    def _conf(self):
        import dataclasses

        from rebas.config import load_config
        return dataclasses.replace(load_config(), editor_sibling_boards=(
            ("tech", "finance"), ("design", "art")))

    def _conn(self, tmp_path, with_tech_topic=True):
        from rebas import db as database
        from rebas.collect.base import utcnow_iso
        conn = database.init_db(tmp_path / "t.sqlite")
        conn.execute("INSERT INTO issues (issue_date, status, updated_at)"
                     " VALUES (?, 'pending', 'x')", (self.D,))
        if with_tech_topic:
            conn.execute(
                "INSERT INTO topics (issue_date, board, title, thread_key, item_ids,"
                " decision, created_at) VALUES (?,'tech','黄仁勋辞任：英伟达进入后创始人时代',"
                " 'nvidia-jensen-huang-resignation','[]','feature','x')", (self.D,))
        for i in range(3):
            conn.execute(
                "INSERT INTO raw_items (source_id, board, kind, url, url_canonical, title,"
                " summary, fetched_at, status, signals) VALUES"
                " ('wsj-markets','finance','news',?,?,?,'摘要',?,'screened',"
                " '{\"screen_score\": 8}')",
                (f"https://x.com/{i}", f"https://x.com/{i}", f"条目{i}", utcnow_iso()))
        conn.commit()
        return conn

    def test_context_blocks(self, tmp_path):
        from rebas.agents.stages import _sibling_context
        conn = self._conn(tmp_path)
        conf = self._conf()
        # 后选方（商业）：看到科技已定选题清单 + 重复禁令
        block, keys, titles, n = _sibling_context(conn, conf, "finance", self.D)
        assert n == 1 and "本期已定选题" in block and "不要再选同一事件" in block
        assert "nvidia-jensen-huang-resignation" in block
        assert keys == {"nvidia-jensen-huang-resignation"}
        # 先选方（科技，商业尚无选题）：拿到对方定位，主线贴合对方的留给对方
        block2, keys2, _, n2 = _sibling_context(conn, conf, "tech", self.D)
        assert n2 == 0 and not keys2
        assert "留给对方" in block2 and "美股市场动态" in block2 and "商业" in block2
        # 无兄弟版面的板块 / 配置关闭：空块，提示词与旧版一致
        assert _sibling_context(conn, conf, "academic", self.D) == ("", set(), set(), 0)
        import dataclasses
        off = dataclasses.replace(conf, editor_sibling_boards=())
        assert _sibling_context(conn, off, "finance", self.D)[0] == ""

    def test_gate_drops_exact_duplicates(self, tmp_path):
        """代码兜底：thread_key 或标题与对方完全相同的直接丢，其余照常入选；
        stats 带看到的兄弟选题数与丢弃数，提示词里有兄弟版面块。"""
        import json

        from rebas.agents.stages import stage_editor
        from rebas.config import load_profile
        conn = self._conn(tmp_path)
        ids = [r[0] for r in conn.execute("SELECT id FROM raw_items ORDER BY id")]
        backend = _FakeBackend(json.dumps({"topics": [
            {"title": "英伟达换帅冲击美股", "thread_key": "Nvidia-Jensen-Huang-Resignation",
             "item_ids": [ids[0]], "decision": "feature", "slot": "headline"},   # 同 key
            {"title": "黄仁勋辞任：英伟达进入后创始人时代 ", "thread_key": "nvda-ceo",
             "item_ids": [ids[1]], "decision": "brief"},                          # 同标题
            {"title": "美债收益率跳升", "thread_key": "treasury-yields-jump",
             "item_ids": [ids[2]], "decision": "brief"},
        ], "notes": "n"}, ensure_ascii=False))
        stats = stage_editor(conn, self._conf(), backend, "finance",
                             load_profile("finance"), "商业", self.D)
        assert stats["features"] == 0 and stats["briefs"] == 1
        assert stats["sibling_topics"] == 1 and stats["sibling_dup_dropped"] == 2
        assert "兄弟版面" in backend.prompts[0]
        keys = [r[0] for r in conn.execute(
            "SELECT thread_key FROM topics WHERE board='finance'")]
        assert keys == ["treasury-yields-jump"]

    def test_first_mover_stats(self, tmp_path):
        """先选方：sibling_topics=0，无丢弃键；无兄弟版面板块的 stats 不带该键。"""
        import json

        from rebas.agents.stages import stage_editor
        from rebas.config import load_profile
        conn = self._conn(tmp_path, with_tech_topic=False)
        conn.execute("UPDATE raw_items SET board='tech'")
        conn.commit()
        iid = conn.execute("SELECT id FROM raw_items").fetchone()[0]
        backend = _FakeBackend(json.dumps({"topics": [
            {"title": "T", "thread_key": "k", "item_ids": [iid], "decision": "brief"}],
            "notes": ""}))
        stats = stage_editor(conn, self._conf(), backend, "tech",
                             load_profile("tech"), "科技", self.D)
        assert stats["sibling_topics"] == 0 and "sibling_dup_dropped" not in stats
        assert "留给对方" in backend.prompts[0]


class TestEditorCaps:
    """篇数上限（2026-12-07）：专题 feature_cap、速览 brief_cap 都由代码兜底——超配额专题降
    速览且占速览名额，速览满额后按主编给的顺序截掉；补充轮连同已有选题一起计数；提示词带上限。"""

    D = "2026-12-08"

    def _conn(self, tmp_path, n=10):
        from rebas import db as database
        from rebas.collect.base import utcnow_iso
        conn = database.init_db(tmp_path / "t.sqlite")
        conn.execute("INSERT INTO issues (issue_date, status, updated_at)"
                     " VALUES (?, 'pending', 'x')", (self.D,))
        for i in range(n):
            conn.execute(
                "INSERT INTO raw_items (source_id, board, kind, url, url_canonical, title,"
                " summary, fetched_at, status, signals) VALUES"
                " ('s','academic','news',?,?,?,'摘要',?,'screened','{\"screen_score\": 6}')",
                (f"https://x.com/{i}", f"https://x.com/{i}", f"条目{i}", utcnow_iso()))
        conn.commit()
        return conn, [r[0] for r in conn.execute("SELECT id FROM raw_items ORDER BY id")]

    def _run(self, conn, topics, refill=False):
        import dataclasses
        import json

        from rebas.agents.stages import stage_editor
        from rebas.config import load_config, load_profile
        conf = dataclasses.replace(load_config(), feature_cap=2, brief_cap=3, refill_min_topics=6)
        backend = _FakeBackend(json.dumps({"topics": topics, "notes": "n"}, ensure_ascii=False))
        s = stage_editor(conn, conf, backend, "academic", load_profile("academic"), "学术",
                         self.D, refill=refill)
        return s, backend

    def test_caps_enforced_in_order(self, tmp_path):
        conn, ids = self._conn(tmp_path)
        topics = ([{"title": f"专题{i}", "thread_key": f"f{i}", "item_ids": [ids[i]],
                    "decision": "feature", "slot": "headline" if i == 0 else None}
                   for i in range(3)]
                  + [{"title": f"速览{i}", "thread_key": f"b{i}", "item_ids": [ids[3 + i]],
                      "decision": "brief"} for i in range(4)])
        s, backend = self._run(conn, topics)
        assert "专题）0~2 篇" in backend.prompts[0] and "最多 3 条" in backend.prompts[0]
        rows = conn.execute("SELECT thread_key, decision FROM topics ORDER BY id").fetchall()
        # 第三个专题降速览、占掉一个速览名额；后面的速览按顺序只留 2 条
        assert [(r[0], r[1]) for r in rows] == [
            ("f0", "feature"), ("f1", "feature"), ("f2", "brief"), ("b0", "brief"), ("b1", "brief")]
        assert s["features"] == 2 and s["briefs"] == 3 and s["capped"] == 2

    def test_refill_counts_existing(self, tmp_path):
        import json
        conn, ids = self._conn(tmp_path)
        conn.execute("INSERT INTO topics (issue_date, board, title, thread_key, item_ids,"
                     " decision, created_at) VALUES (?, 'academic', '旧速览', 'old',"
                     " ?, 'brief', 'x')", (self.D, json.dumps([ids[0]])))
        conn.commit()
        topics = [{"title": f"补{i}", "thread_key": f"r{i}", "item_ids": [ids[1 + i]],
                   "decision": "brief"} for i in range(4)]
        s, _ = self._run(conn, topics, refill=True)
        # 已有 1 条速览，上限 3 → 补充轮只能再进 2 条
        assert s["briefs"] == 2 and s["capped"] == 2


class TestEditorEmpty:
    """主编明确全拒候选（2026-11-29 量化感恩节周末 3 条候选全拒，整期卡 pending）：
    收尾批（allow_empty）接受板块轮空，部分批仍抛错；条目非法被滤空任何批次都抛错；
    轮空不消费候选（screened 不被打成 dropped）。"""

    D = "2026-11-30"

    def _conn(self, tmp_path, board="quant"):
        from rebas import db as database
        from rebas.collect.base import utcnow_iso
        conn = database.init_db(tmp_path / "t.sqlite")
        conn.execute("INSERT INTO issues (issue_date, status, updated_at)"
                     " VALUES (?, 'pending', 'x')", (self.D,))
        for i in range(3):
            conn.execute(
                "INSERT INTO raw_items (source_id, board, kind, url, url_canonical, title,"
                " summary, fetched_at, status, signals) VALUES"
                " ('gnews-quant',?,'news',?,?,?,'摘要',?,'screened',"
                " '{\"screen_score\": 4}')",
                (board, f"https://x.com/{i}", f"https://x.com/{i}", f"条目{i}", utcnow_iso()))
        conn.commit()
        return conn

    def _run(self, conn, topics, allow_empty, board="quant", conf=None):
        import json

        from rebas.agents.stages import stage_editor
        from rebas.config import load_config, load_profile
        backend = _FakeBackend(json.dumps(
            {"topics": topics, "notes": "候选均不足以成题"}, ensure_ascii=False))
        return stage_editor(conn, conf or load_config(), backend, board,
                            load_profile(board), "板块", self.D, allow_empty=allow_empty)

    def _statuses(self, conn):
        return {r[0] for r in conn.execute("SELECT status FROM raw_items")}

    def test_partial_batch_still_raises(self, tmp_path):
        conn = self._conn(tmp_path)
        with pytest.raises(RuntimeError, match="零有效选题"):
            self._run(conn, [], allow_empty=False)
        assert self._statuses(conn) == {"screened"}

    def test_closing_batch_accepts_explicit_empty(self, tmp_path):
        conn = self._conn(tmp_path)
        s = self._run(conn, [], allow_empty=True)
        assert "empty" in s and s["candidates"] == 3 and "不足以成题" in s["notes"]
        assert conn.execute("SELECT count(*) FROM topics").fetchone()[0] == 0
        assert self._statuses(conn) == {"screened"}       # 不消费、不毁池

    def test_invalid_items_raise_even_when_closing(self, tmp_path):
        """模型给了选题但 item_ids 全不在候选里 = 模型故障，不当轮空吞掉。"""
        conn = self._conn(tmp_path)
        with pytest.raises(RuntimeError, match="零有效选题"):
            self._run(conn, [{"title": "T", "thread_key": "k", "item_ids": [99999],
                              "decision": "brief"}], allow_empty=True)

    def test_all_sibling_dropped_counts_as_empty(self, tmp_path):
        import dataclasses

        from rebas.config import load_config
        conn = self._conn(tmp_path, board="finance")
        conn.execute(
            "INSERT INTO topics (issue_date, board, title, thread_key, item_ids,"
            " decision, created_at) VALUES (?,'tech','某事件','same-event','[]','brief','x')",
            (self.D,))
        conn.commit()
        conf = dataclasses.replace(load_config(), editor_sibling_boards=(("tech", "finance"),))
        iid = conn.execute("SELECT id FROM raw_items WHERE board='finance'").fetchone()[0]
        s = self._run(conn, [{"title": "另一个标题", "thread_key": "same-event",
                              "item_ids": [iid], "decision": "brief"}],
                      allow_empty=True, board="finance", conf=conf)
        assert "empty" in s
        assert conn.execute(
            "SELECT count(*) FROM topics WHERE board='finance'").fetchone()[0] == 0


class TestEditorRefill:
    """补充轮（2026-07-05）：门控逻辑不打模型即可验证。"""

    def _setup(self, tmp_path, n_topics):
        from rebas import db as database
        conn = database.init_db(tmp_path / "t.sqlite")
        conn.execute("INSERT INTO issues (issue_date, status, updated_at)"
                     " VALUES ('2026-07-06', 'pending', 'x')")
        for i in range(n_topics):
            conn.execute(
                "INSERT INTO topics (issue_date, board, title, thread_key, item_ids,"
                " decision, created_at) VALUES ('2026-07-06','art',?,?,'[]','brief','x')",
                (f"T{i}", f"k{i}"))
        return conn

    def _profile(self):
        return Profile(board="art", name="艺术", interests=(),
                       reader_assumed="", reader_explain="")

    def test_enough_topics_skips(self, tmp_path):
        from rebas.agents.stages import stage_editor
        from rebas.config import load_config
        conn = self._setup(tmp_path, 6)      # refill_min_topics=6 → 已足
        s = stage_editor(conn, load_config(), None, "art", self._profile(),
                         "艺术", "2026-07-06", refill=True)
        assert "选题充足" in s["skipped"]

    def test_thin_board_but_no_candidates(self, tmp_path):
        from rebas.agents.stages import stage_editor
        from rebas.config import load_config
        conn = self._setup(tmp_path, 3)      # 少于阈值 → 进补选，但池子空
        s = stage_editor(conn, load_config(), None, "art", self._profile(),
                         "艺术", "2026-07-06", refill=True)
        assert s["skipped"] == "无入围候选"

    def test_without_refill_flag_keeps_old_behavior(self, tmp_path):
        from rebas.agents.stages import stage_editor
        from rebas.config import load_config
        conn = self._setup(tmp_path, 1)
        s = stage_editor(conn, load_config(), None, "art", self._profile(),
                         "艺术", "2026-07-06")
        assert s["skipped"] == "topics 已存在"


class TestClassicColumn:
    """《经典鉴赏》栏目：提名成功成题、图片闸门换选题重试、幂等、周中/周末门类规则。"""

    def _conn(self, tmp_path):
        from rebas import db as database
        return database.init_db(tmp_path / "t.sqlite")

    def _conf(self):
        import dataclasses

        from rebas.config import load_config
        return dataclasses.replace(load_config(), classic_board="art")

    def test_nominate_success_and_idempotent(self, tmp_path, monkeypatch):
        import json

        from rebas.agents import stages

        conn = self._conn(tmp_path)
        monkeypatch.setattr(stages, "_wiki_resolve",
                            lambda c, t: (t, "https://upload.wikimedia.org/starry.jpg"))
        monkeypatch.setattr(stages, "_validate_classic_image", lambda c, u: True)
        backend = _FakeBackend(json.dumps({
            "artwork": "星月夜", "artist": "Vincent van Gogh", "year": "1889",
            "title": "疗养院窗外的漩涡星空", "wiki_title": "The Starry Night",
            "image_url": "", "reason": "后印象派最著名的作品之一",
            "thread_key": "classic-starry-night"}, ensure_ascii=False))
        s = stages._nominate_classic(conn, self._conf(), backend, "art", "2026-07-06")
        assert "星月夜" in s["classic"]
        assert "油画日" in backend.prompts[0]          # 2026-07-06 = 周一
        t = conn.execute("SELECT * FROM topics").fetchone()
        assert t["decision"] == "feature" and t["thread_key"] == "classic-starry-night"
        assert t["reason"].startswith("【经典鉴赏栏目】")
        item = conn.execute("SELECT * FROM raw_items").fetchone()
        assert item["source_id"] == "classic-art" and item["status"] == "selected"
        assert "en.wikipedia.org/wiki/The_Starry_Night" in item["url"]
        assert json.loads(item["image_urls"]) == ["https://upload.wikimedia.org/starry.jpg"]
        # 幂等：已有栏目选题即跳过（backend 无剩余输出，再调用会炸 → 证明没调）
        assert stages._nominate_classic(conn, self._conf(), backend, "art",
                                        "2026-07-06")["classic"] == "已有栏目选题"

    def test_nominate_design_variant(self, tmp_path, monkeypatch):
        """设计版（2026-08-05）：门类按星期轮换、独立虚拟源与统计键，闸门机制同艺术版。"""
        import json

        from rebas.agents import stages

        conn = self._conn(tmp_path)
        monkeypatch.setattr(stages, "_wiki_resolve",
                            lambda c, t: (t, "https://upload.wikimedia.org/chair.jpg"))
        monkeypatch.setattr(stages, "_validate_classic_image", lambda c, u: True)
        backend = _FakeBackend(json.dumps({
            "artwork": "红蓝椅", "artist": "Gerrit Rietveld", "year": "1917",
            "title": "一把只用木条和色块的椅子", "wiki_title": "Red and Blue Chair",
            "image_url": "", "reason": "风格派宣言的三维化",
            "thread_key": "classic-red-blue-chair"}, ensure_ascii=False))
        s = stages._nominate_classic(
            conn, self._conf(), backend, "design", "2026-08-05",
            source_id="classic-design", template="editor_classic_design",
            day_rule=stages._classic_design_day_rule("2026-08-05"),
            stat_key="classic_design")
        assert "红蓝椅" in s["classic_design"]
        assert "平面设计日" in backend.prompts[0]      # 2026-08-05 = 周三
        item = conn.execute("SELECT * FROM raw_items").fetchone()
        assert item["source_id"] == "classic-design" and item["status"] == "selected"
        t = conn.execute("SELECT * FROM topics").fetchone()
        assert t["board"] == "design" and t["thread_key"] == "classic-red-blue-chair"

    def test_stage_editor_design_column_wrapper(self, tmp_path, monkeypatch):
        """设计板块的 stage_editor 触发设计版提名（参数带 classic-design 一套）。"""
        import dataclasses
        import json

        from rebas.agents import stages

        conn = self._conn(tmp_path)
        conn.execute(
            "INSERT INTO topics (issue_date, board, title, thread_key, item_ids,"
            " decision, created_at) VALUES"
            " ('2026-08-05','design','已有题','existing',?,'brief','x')",
            (json.dumps([1]),))
        conn.commit()
        seen = {}

        def fake_nominate(conn_, conf_, backend_, board_, date_, **kw):
            seen.update(kw)
            return {kw.get("stat_key", "classic"): "提名成功桩"}
        monkeypatch.setattr(stages, "_nominate_classic", fake_nominate)
        conf = dataclasses.replace(self._conf(), classic_design_board="design")
        profile = Profile(board="design", name="设计", interests=())
        s = stages.stage_editor(conn, conf, None, "design", profile,
                                "设计", "2026-08-05")
        assert s["skipped"] == "topics 已存在"
        assert s["classic_design"] == "提名成功桩"
        assert seen["source_id"] == "classic-design"
        assert seen["template"] == "editor_classic_design"
        assert "平面设计日" in seen["day_rule"]        # 周三

    def test_image_gate_retry_then_giveup(self, tmp_path, monkeypatch):
        import json

        from rebas.agents import stages

        conn = self._conn(tmp_path)
        monkeypatch.setattr(stages, "_wiki_resolve", lambda c, t: (t, None))
        monkeypatch.setattr(stages, "_validate_classic_image", lambda c, u: False)

        def nom(name):
            return json.dumps({"artwork": name, "artist": "A", "year": "1900",
                               "title": name, "wiki_title": name, "image_url": "",
                               "reason": "r", "thread_key": f"classic-{name}"},
                              ensure_ascii=False)
        backend = _FakeBackend(nom("作品甲"), nom("作品乙"), nom("作品丙"),
                               nom("作品丁"), nom("作品戊"))
        s = stages._nominate_classic(conn, self._conf(), backend, "art", "2026-07-11")
        assert s["classic"].startswith("放弃")
        assert "自由日" in backend.prompts[0]          # 2026-07-11 = 周六
        assert "作品甲" in backend.prompts[1]          # 重试提示带上拿不到图的作品
        assert conn.execute("SELECT count(*) FROM topics").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM raw_items").fetchone()[0] == 0

    def test_dedupe_window_cross_column(self, tmp_path, monkeypatch):
        """滑窗防重复（2026-09-02，Fallingwater 实况复盘）：四条规则各接一手、
        窗口外同一作品放行再登。（清空 reset_dates——生产配置里的艺术版系列重置
        会豁免这些老日期，测试要的是无重置的基线行为。）"""
        import dataclasses
        import json

        from rebas.agents import stages

        conn = self._conn(tmp_path)
        conf = dataclasses.replace(self._conf(), classic_reset_dates={})
        # 规范名解析桩：别名/重定向条目名 → 规范名（真实 API 是 redirects=1）
        redirects = {"Fallingwater (Kaufmann Residence)": "Fallingwater"}
        monkeypatch.setattr(
            stages, "_wiki_resolve",
            lambda c, t: (redirects.get(t, t), "https://upload.wikimedia.org/x.jpg"))
        monkeypatch.setattr(stages, "_validate_classic_image", lambda c, u: True)

        def nom(name, wiki, thread=None):
            return json.dumps({"artwork": name, "artist": "A", "year": "1935",
                               "title": name, "wiki_title": wiki, "image_url": "",
                               "reason": "r",
                               "thread_key": thread or f"classic-{wiki}"},
                              ensure_ascii=False)

        # 艺术版先鉴赏流水别墅
        backend = _FakeBackend(nom("流水别墅", "Fallingwater"))
        s = stages._nominate_classic(conn, conf, backend, "art", "2026-08-08")
        assert "流水别墅" in s["classic"]

        # 三天后设计版（建筑日）重提同一作品的四种姿势，每条规则各接一手：
        # ①同名（作品名归一键）②改名+同 slug（thread_key）③改名+改 slug+同条目名
        # （原始 URL）④改名+改 slug+重定向别名条目（规范名解析后现原形）——
        # 全被退回，第 5 次换潘顿椅才成题
        backend2 = _FakeBackend(
            nom("流水别墅", "Fallingwater"),
            nom("落水山庄", "Kaufmann House", thread="classic-fallingwater"),
            nom("落水山庄", "Fallingwater", thread="classic-kaufmann-house"),
            nom("落水山庄", "Fallingwater (Kaufmann Residence)",
                thread="classic-kaufmann-house"),
            nom("潘顿椅", "Panton Chair"))
        s2 = stages._nominate_classic(
            conn, conf, backend2, "design", "2026-08-11",
            source_id="classic-design", template="editor_classic_design",
            day_rule=stages._classic_design_day_rule("2026-08-11"),
            stat_key="classic_design")
        assert "潘顿椅" in s2["classic_design"]
        assert "流水别墅 — A（1935）" in backend2.prompts[0]   # 导流清单跨栏目可见
        assert "天内已鉴赏过" in backend2.prompts[1]            # 退回原因进重试提示
        assert backend2.prompts[4].count("已鉴赏过") >= 1       # 四次退回都在括注里
        assert conn.execute(
            "SELECT count(*) FROM topics WHERE thread_key='classic-fallingwater'"
        ).fetchone()[0] == 1                                    # 始终没有第二次成题

        # 窗口外（classic_dedupe_days=180，约 7 个月后）：规则放行，同一作品允许再登
        backend3 = _FakeBackend(nom("流水别墅", "Fallingwater"))
        s3 = stages._nominate_classic(conn, conf, backend3, "art",
                                      "2027-03-15")
        assert "流水别墅" in s3["classic"]

    def test_reset_dates_clears_column_history(self, tmp_path, monkeypatch):
        """系列重置（2026-09-03）：重置日前的本板块栏目历史不再挡重提（新写法可
        重做旧选题）；另一板块的栏目历史不受影响照常挡。"""
        import dataclasses
        import json

        from rebas.agents import stages

        conn = self._conn(tmp_path)
        monkeypatch.setattr(stages, "_wiki_resolve",
                            lambda c, t: (t, "https://upload.wikimedia.org/x.jpg"))
        monkeypatch.setattr(stages, "_validate_classic_image", lambda c, u: True)

        def nom(name, wiki):
            return json.dumps({"artwork": name, "artist": "A", "year": "1935",
                               "title": name, "wiki_title": wiki, "image_url": "",
                               "reason": "r", "thread_key": f"classic-{wiki}"},
                              ensure_ascii=False)

        base = dataclasses.replace(self._conf(), classic_reset_dates={})
        # 历史：艺术版 08-08 流水别墅，设计版 08-11 潘顿椅
        stages._nominate_classic(conn, base, _FakeBackend(
            nom("流水别墅", "Fallingwater")), "art", "2026-08-08")
        stages._nominate_classic(
            conn, base, _FakeBackend(nom("潘顿椅", "Panton Chair")),
            "design", "2026-08-11", source_id="classic-design",
            template="editor_classic_design", stat_key="classic_design")

        # 艺术版系列重置于 09-03：09-04 重提流水别墅放行（art 历史清零）……
        reset = dataclasses.replace(self._conf(),
                                    classic_reset_dates={"art": "2026-09-03"})
        backend_fw = _FakeBackend(nom("流水别墅", "Fallingwater"))
        s = stages._nominate_classic(conn, reset, backend_fw, "art", "2026-09-04")
        assert "流水别墅" in s["classic"]
        assert "流水别墅" not in backend_fw.prompts[0]   # 重置后清单也不再展示它
        # ……但设计版历史（潘顿椅）不在重置范围，艺术版（次日）重提仍被退回
        backend = _FakeBackend(nom("潘顿椅", "Panton Chair"),
                               nom("吻", "The Kiss (Klimt)"))
        s2 = stages._nominate_classic(conn, reset, backend, "art", "2026-09-05")
        assert "吻" in s2["classic"]
        assert "潘顿椅 — A（1935）" in backend.prompts[0]  # 设计版历史仍在清单里
        assert "天内已鉴赏过" in backend.prompts[1]   # 潘顿椅被设计版历史挡下

    def test_stage_editor_runs_classic_even_when_regular_skips(self, tmp_path,
                                                               monkeypatch):
        import json

        from rebas.agents import stages

        conn = self._conn(tmp_path)
        conn.execute(
            "INSERT INTO topics (issue_date, board, title, thread_key, item_ids,"
            " decision, created_at) VALUES"
            " ('2026-07-06','art','已有题','existing',?,'brief','x')",
            (json.dumps([1]),))
        conn.commit()
        monkeypatch.setattr(stages, "_nominate_classic",
                            lambda *a, **k: {"classic": "提名成功桩"})
        profile = Profile(board="art", name="艺术", interests=())
        s = stages.stage_editor(conn, self._conf(), None, "art", profile,
                                "艺术", "2026-07-06")
        assert s["skipped"] == "topics 已存在"          # 常规轮跳过
        assert s["classic"] == "提名成功桩"             # 栏目照常跑


def test_force_rewind_excludes_classic_item(tmp_path):
    """force-stage 级联清理不把栏目合成条目放回候选池：editor 回拨时普通候选
    回 screened、栏目条目置 dropped；screen 回拨时栏目条目也不重置为 new
    （否则《宫娥》的 Wikipedia 条目会混进粗筛/主编的正常选题流）。"""
    import json

    from rebas import db as database
    from rebas.collect.base import utcnow_iso
    from rebas.config import load_config
    from rebas.pipeline import _rewind_products

    conn = database.init_db(tmp_path / "t.sqlite")
    now = utcnow_iso()
    for sid, url in (("dezeen", "http://x/a"), ("classic-art", "http://wiki/b"),
                     ("classic-paper", "http://arxiv/c"),
                     ("classic-design", "http://wiki/d")):
        conn.execute(
            "INSERT INTO raw_items (source_id, board, url, url_canonical, title,"
            " fetched_at, status) VALUES (?,?,?,?,'t',?,'selected')",
            (sid, "art", url, url, now))
    ids = [r["id"] for r in conn.execute("SELECT id FROM raw_items ORDER BY id")]
    conn.execute(
        "INSERT INTO topics (issue_date, board, title, thread_key, item_ids,"
        " decision, created_at) VALUES"
        " ('2026-01-01','art','题','k',?,'feature','x')", (json.dumps(ids),))
    conn.commit()

    _rewind_products(conn, load_config(), "2026-01-01", "editor", lambda *_: None)
    st = {r["source_id"]: r["status"] for r in conn.execute(
        "SELECT source_id, status FROM raw_items")}
    assert st["dezeen"] == "screened"        # 普通候选回粗筛池
    assert st["classic-art"] == "dropped"    # 栏目条目不回池
    assert st["classic-paper"] == "dropped"  # 经典重读合成条目同样不回池
    assert st["classic-design"] == "dropped"  # 设计版栏目条目同样不回池
    assert conn.execute("SELECT count(*) FROM topics").fetchone()[0] == 0

    _rewind_products(conn, load_config(), "2026-01-01", "screen", lambda *_: None)
    st = {r["source_id"]: r["status"] for r in conn.execute(
        "SELECT source_id, status FROM raw_items")}
    assert st["dezeen"] == "new"             # 窗口内候选重置待粗筛
    assert st["classic-art"] == "dropped"    # 栏目条目仍隔离在池外
    assert st["classic-paper"] == "dropped"


class TestClassicPaperColumn:
    """《经典重读》栏目：淡日触发、原文闸门（题录核对+全文抓取）、跨期硬去重、
    幂等、收尾批（refill）门控。"""

    def _conn(self, tmp_path):
        from rebas import db as database
        return database.init_db(tmp_path / "t.sqlite")

    def _conf(self, tmp_path):
        import dataclasses

        from rebas.config import load_config
        return dataclasses.replace(load_config(), classic_paper_board="academic",
                                   data_dir=tmp_path / "data")

    def _profile(self):
        return Profile(board="academic", name="学术", interests=())

    @staticmethod
    def _nom(paper="Attention Is All You Need", aid="1706.03762"):
        import json
        return json.dumps({"paper": paper, "authors": "Vaswani et al.",
                           "year": "2017", "arxiv_id": aid,
                           "title": "八年前，注意力改写了一切",
                           "reason": "推理时代回望源头"}, ensure_ascii=False)

    def test_nominate_success_and_idempotent(self, tmp_path, monkeypatch):
        import json

        from rebas.agents import stages

        conn = self._conn(tmp_path)
        conf = self._conf(tmp_path)
        monkeypatch.setattr(stages, "_arxiv_api_meta", lambda c, a: {
            "title": "Attention Is All You Need",
            "authors": "Ashish Vaswani, Noam Shazeer, Niki Parmar",
            "summary": "The dominant sequence transduction models are based on...",
            "published": "2017-06-12"})
        monkeypatch.setattr(stages, "_fetch_arxiv_fulltext",
                            lambda c, a, cap: "正文" * 2000)
        monkeypatch.setattr(stages, "_openalex_classic_cites",
                            lambda c, a: 190_000)
        backend = _FakeBackend(self._nom())
        s = stages._nominate_classic_paper(conn, conf, backend, "academic",
                                           self._profile(), "2026-07-10")
        assert "1706.03762" in s["classic_paper"]
        t = conn.execute("SELECT * FROM topics").fetchone()
        assert t["decision"] == "feature" and t["slot"] == "headline"  # 淡日头条
        assert t["thread_key"] == "classic-1706-03762"
        assert t["reason"].startswith("【经典重读栏目】")
        assert t["target_length"] == stages.CLASSIC_PAPER_TARGET_LENGTH
        item = conn.execute("SELECT * FROM raw_items").fetchone()
        assert item["source_id"] == "classic-paper" and item["kind"] == "paper"
        assert item["status"] == "selected"
        assert item["title"] == "Attention Is All You Need"  # 题录以 arXiv API 为准
        assert json.loads(item["signals"])["oa_paper_cites"] == 190_000
        cache = conf.paper_cache_dir / f"{item['id']}.txt"
        assert cache.exists()                    # 全文在闸门期已落缓存，fetch 不双抓
        # 幂等：已有栏目选题即跳过（backend 无剩余输出，再调用会炸 → 证明没调）
        assert stages._nominate_classic_paper(
            conn, conf, backend, "academic", self._profile(),
            "2026-07-10")["classic_paper"] == "已有栏目选题"

    def test_not_triggered_on_feature_day(self, tmp_path):
        import json

        from rebas.agents import stages

        conn = self._conn(tmp_path)
        conn.execute(
            "INSERT INTO topics (issue_date, board, title, thread_key, item_ids,"
            " decision, created_at) VALUES"
            " ('2026-07-10','academic','正常专题','k',?,'feature','x')",
            (json.dumps([1]),))
        conn.commit()
        s = stages._nominate_classic_paper(conn, self._conf(tmp_path), None,
                                           "academic", self._profile(), "2026-07-10")
        assert s["classic_paper"].startswith("非淡日")

    def test_fulltext_gate_retry_then_giveup(self, tmp_path, monkeypatch):
        from rebas.agents import stages

        conn = self._conn(tmp_path)
        monkeypatch.setattr(stages, "_arxiv_api_meta", lambda c, a: {
            "title": "Generative Adversarial Networks", "authors": "",
            "summary": "s", "published": "2014-06-10"})
        monkeypatch.setattr(stages, "_fetch_arxiv_fulltext", lambda c, a, cap: None)
        nom = self._nom("Generative Adversarial Networks", "1406.2661")
        backend = _FakeBackend(nom, nom, nom)
        s = stages._nominate_classic_paper(conn, self._conf(tmp_path), backend,
                                           "academic", self._profile(), "2026-07-10")
        assert s["classic_paper"].startswith("放弃")
        assert "拿不到全文" in backend.prompts[1]     # 重试提示带上不可用原因
        assert conn.execute("SELECT count(*) FROM topics").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM raw_items").fetchone()[0] == 0

    def test_title_mismatch_rejected_before_fetch(self, tmp_path, monkeypatch):
        """ID 合法但指向别的论文：题录核对不上 → 提名作废且不抓全文
        （这是比抓不到更危险的失败模式——writer 会精读错误原文）。"""
        from rebas.agents import stages

        conn = self._conn(tmp_path)
        monkeypatch.setattr(stages, "_arxiv_api_meta", lambda c, a: {
            "title": "A Completely Different Paper", "authors": "",
            "summary": "s", "published": "2016-01-01"})
        fetched = []
        monkeypatch.setattr(stages, "_fetch_arxiv_fulltext",
                            lambda c, a, cap: fetched.append(a) or "x" * 9999)
        backend = _FakeBackend(self._nom(), self._nom(), self._nom())
        s = stages._nominate_classic_paper(conn, self._conf(tmp_path), backend,
                                           "academic", self._profile(), "2026-07-10")
        assert s["classic_paper"].startswith("放弃") and not fetched
        assert "题录核对不上" in backend.prompts[1]

    def test_cross_issue_dedup_hard_guard(self, tmp_path):
        import json

        from rebas.agents import stages

        conn = self._conn(tmp_path)
        conn.execute(
            "INSERT INTO topics (issue_date, board, title, thread_key, item_ids,"
            " decision, created_at) VALUES ('2026-07-01','academic','往期栏目',"
            " 'classic-1706-03762',?,'feature','x')", (json.dumps([1]),))
        conn.commit()
        backend = _FakeBackend(self._nom(), self._nom(), self._nom())
        s = stages._nominate_classic_paper(conn, self._conf(tmp_path), backend,
                                           "academic", self._profile(), "2026-07-10")
        assert s["classic_paper"].startswith("放弃")
        assert "已精读过" in backend.prompts[1]

    def test_stage_editor_gates_on_refill(self, tmp_path, monkeypatch):
        import dataclasses
        import json

        from rebas.agents import stages

        conn = self._conn(tmp_path)
        conf = dataclasses.replace(self._conf(tmp_path), refill_min_topics=1)
        conn.execute(
            "INSERT INTO topics (issue_date, board, title, thread_key, item_ids,"
            " decision, created_at) VALUES"
            " ('2026-07-10','academic','速览','k',?,'brief','x')", (json.dumps([1]),))
        conn.commit()
        monkeypatch.setattr(stages, "_nominate_classic_paper",
                            lambda *a, **k: {"classic_paper": "提名成功桩"})
        s = stages.stage_editor(conn, conf, None, "academic", self._profile(),
                                "学术", "2026-07-10")             # 非收尾批
        assert "classic_paper" not in s
        s = stages.stage_editor(conn, conf, None, "academic", self._profile(),
                                "学术", "2026-07-10", refill=True)  # 收尾批触发
        assert s["classic_paper"] == "提名成功桩"


def _writer_brief_conn(tmp_path, summary="这是摘要，比较薄"):
    import json

    from rebas import db as database
    conn = database.init_db(tmp_path / "t.sqlite")
    conn.execute(
        "INSERT INTO raw_items (source_id, board, url, url_canonical, title, summary,"
        " kind, fetched_at) VALUES"
        " ('arxiv-ai','academic','https://arxiv.org/abs/2507.01234',"
        " 'https://arxiv.org/abs/2507.01234','论文标题',?,'paper','x')", (summary,))
    iid = conn.execute("SELECT id FROM raw_items").fetchone()["id"]
    conn.execute(
        "INSERT INTO topics (issue_date, board, title, thread_key, item_ids, decision,"
        " created_at, reason) VALUES"
        " ('2026-01-01','academic','速览题','k',?,'brief','x','r')",
        (json.dumps([iid]),))
    conn.commit()
    return conn, iid


def test_stage_writer_brief_reads_fulltext(tmp_path):
    """论文类速览也精读（2026-07-06）：brief 加载原文、裁到速览上限、写完即删缓存。"""
    import dataclasses
    import json

    from rebas.agents.stages import stage_writer
    from rebas.config import load_config

    conn, iid = _writer_brief_conn(tmp_path)
    conf = dataclasses.replace(load_config(), data_dir=tmp_path,
                               paper_brief_fulltext_max_chars=30)
    conf.paper_cache_dir.mkdir(parents=True, exist_ok=True)
    (conf.paper_cache_dir / f"{iid}.txt").write_text("原" * 100, encoding="utf-8")

    backend = _FakeBackend(json.dumps({"card_summary": "卡", "body_md": "正文"},
                                      ensure_ascii=False))
    assert stage_writer(conn, conf, backend, "academic", "学术", "2026-01-01") == {
        "written": 1}
    prompt = backend.prompts[0]
    assert "已抓取的全文" in prompt              # 速览也拿到原文（materials_block 精读标注）
    assert "原" * 30 in prompt and "原" * 31 not in prompt   # 裁到 brief 上限
    assert not (conf.paper_cache_dir / f"{iid}.txt").exists()   # 写完即删
    assert conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0] == 1


def test_stage_writer_brief_fulltext_disabled(tmp_path):
    """brief 精读上限=0 → 回旧行为：速览只用摘要，不加载也不删缓存。"""
    import dataclasses
    import json

    from rebas.agents.stages import stage_writer
    from rebas.config import load_config

    conn, iid = _writer_brief_conn(tmp_path)
    conf = dataclasses.replace(load_config(), data_dir=tmp_path,
                               paper_brief_fulltext_max_chars=0)
    conf.paper_cache_dir.mkdir(parents=True, exist_ok=True)
    (conf.paper_cache_dir / f"{iid}.txt").write_text("不该被读到的原文", encoding="utf-8")

    backend = _FakeBackend(json.dumps({"card_summary": "卡", "body_md": "正文"},
                                      ensure_ascii=False))
    stage_writer(conn, conf, backend, "academic", "学术", "2026-01-01")
    prompt = backend.prompts[0]
    assert "已抓取的全文" not in prompt and "这是摘要" in prompt   # 未加载原文，用摘要
    assert (conf.paper_cache_dir / f"{iid}.txt").exists()   # 未触碰


def test_stage_writer_classic_art_docent_template(tmp_path):
    """经典鉴赏选题走导览员模板（2026-08-05）：栏目语域替代新闻稿；
    同板块常规选题不受影响，仍走 writer.md + style.md。"""
    import dataclasses
    import json

    from rebas import db as database
    from rebas.agents.stages import stage_writer
    from rebas.config import load_config

    conn = database.init_db(tmp_path / "t.sqlite")
    conn.execute(
        "INSERT INTO raw_items (source_id, board, url, url_canonical, title, summary,"
        " fetched_at) VALUES ('classic-art','art','https://en.wikipedia.org/wiki/X',"
        " 'https://en.wikipedia.org/wiki/X','宫娥 — 委拉斯开兹（1656）','维基正文','x')")
    iid = conn.execute("SELECT id FROM raw_items").fetchone()["id"]
    for title, key in (("宫娥", "classic-las-meninas"), ("常规专题", "k2")):
        conn.execute(
            "INSERT INTO topics (issue_date, board, title, thread_key, item_ids,"
            " decision, created_at, reason) VALUES"
            " ('2026-01-01','art',?,?,?,'feature','x','r')",
            (title, key, json.dumps([iid])))
    conn.commit()
    conf = dataclasses.replace(load_config(), data_dir=tmp_path)
    assert conf.classic_board == "art"   # 路由条件依赖生产配置的栏目板块
    out = json.dumps({"card_summary": "卡", "body_md": "正文"}, ensure_ascii=False)
    backend = _FakeBackend(out, out)
    assert stage_writer(conn, conf, backend, "art", "艺术", "2026-01-01") == {
        "written": 2}
    docent = next(p for p in backend.prompts if "经典鉴赏" in p)
    regular = next(p for p in backend.prompts if "经典鉴赏" not in p)
    assert "导览员" in docent and "全刊口径" not in docent
    assert "导览员" not in regular and "全刊口径" in regular


def test_stage_writer_classic_design_docent_template(tmp_path):
    """设计版经典鉴赏走设计博物馆导览员模板（2026-08-05）。"""
    import dataclasses
    import json

    from rebas import db as database
    from rebas.agents.stages import stage_writer
    from rebas.config import load_config

    conn = database.init_db(tmp_path / "t.sqlite")
    conn.execute(
        "INSERT INTO raw_items (source_id, board, url, url_canonical, title, summary,"
        " fetched_at) VALUES ('classic-design','design','https://en.wikipedia.org/wiki/Y',"
        " 'https://en.wikipedia.org/wiki/Y','红蓝椅 — Rietveld（1917）','维基正文','x')")
    iid = conn.execute("SELECT id FROM raw_items").fetchone()["id"]
    conn.execute(
        "INSERT INTO topics (issue_date, board, title, thread_key, item_ids,"
        " decision, created_at, reason) VALUES"
        " ('2026-01-01','design','红蓝椅','classic-red-blue-chair',?,'feature','x','r')",
        (json.dumps([iid]),))
    conn.commit()
    conf = dataclasses.replace(load_config(), data_dir=tmp_path)
    assert conf.classic_design_board == "design"   # 路由条件依赖生产配置
    backend = _FakeBackend(json.dumps({"card_summary": "卡", "body_md": "正文"},
                                      ensure_ascii=False))
    assert stage_writer(conn, conf, backend, "design", "设计", "2026-01-01") == {
        "written": 1}
    assert "设计博物馆" in backend.prompts[0] and "写作基调" not in backend.prompts[0]


def _writer_design_conn(tmp_path):
    import json

    from rebas import db as database
    conn = database.init_db(tmp_path / "t.sqlite")
    conn.execute(
        "INSERT INTO raw_items (source_id, board, url, url_canonical, title, summary,"
        " fetched_at) VALUES ('designboom','design','https://x.com/p','https://x.com/p',"
        " '设计条目','摘要文字','x')")
    iid = conn.execute("SELECT id FROM raw_items").fetchone()["id"]
    conn.execute(
        "INSERT INTO topics (issue_date, board, title, thread_key, item_ids, decision,"
        " created_at, reason) VALUES"
        " ('2026-01-01','design','设计题','k',?,'feature','x','r')",
        (json.dumps([iid]),))
    conn.commit()
    return conn


def test_stage_fetch_gallery_refetch(tmp_path, monkeypatch):
    """图库补抓：审选板块材料够厚的条目（取材主路径跳过）且图库为空 → 单独抓页收图，
    不动 extracted_text；gnews 等标题源的正文图库由此补上。"""
    import dataclasses
    import json

    from rebas import db as database
    from rebas.agents import stages
    from rebas.config import load_config

    conn = database.init_db(tmp_path / "t.sqlite")
    conn.execute(
        "INSERT INTO raw_items (source_id, board, url, url_canonical, title,"
        " extracted_text, fetched_at) VALUES ('gnews-art','art','https://x.com/a',"
        " 'https://x.com/a','条目',?, 'x')", ("厚" * 600,))
    iid = conn.execute("SELECT id FROM raw_items").fetchone()["id"]
    conn.execute(
        "INSERT INTO topics (issue_date, board, title, thread_key, item_ids, decision,"
        " created_at, reason) VALUES"
        " ('2026-01-01','art','题','k',?,'brief','x','r')", (json.dumps([iid]),))
    conn.commit()

    class _FakeResp:
        text = ('<img src="https://cdn.x/1.jpg"><img src="https://cdn.x/2.jpg">'
                '<img src="https://cdn.x/logo.svg">')

    class _FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url):
            return _FakeResp()

    monkeypatch.setattr(stages, "make_client", lambda: _FakeClient())
    monkeypatch.setattr(stages.time, "sleep", lambda *_: None)
    conf = dataclasses.replace(load_config(), data_dir=tmp_path)
    s = stages.stage_fetch(conn, conf, "art", "2026-01-01")
    assert s.get("gallery") == 1
    row = conn.execute("SELECT image_url, image_urls, extracted_text"
                       " FROM raw_items").fetchone()
    assert json.loads(row["image_urls"]) == ["https://cdn.x/1.jpg",
                                             "https://cdn.x/2.jpg"]   # svg 已滤
    assert row["image_url"] == "https://cdn.x/1.jpg"     # 单图口径顺带补上
    assert row["extracted_text"] == "厚" * 600            # 正文不动
    # 幂等：已有图库不重抓
    assert "gallery" not in stages.stage_fetch(conn, conf, "art", "2026-01-01")


def test_topic_items_feed_topic_images(tmp_path):
    """回归锁定：writer 期取候选图走 _topic_items 行 + 导出层 _topic_images——
    行对象必须带 image_urls 列（缺列时 sqlite3.Row 抛 IndexError 直接崩掉板块）。"""
    import json

    from rebas.agents.stages import _topic_items
    from rebas.render.export import _topic_images

    conn = _writer_design_conn(tmp_path)
    conn.execute("UPDATE raw_items SET image_urls=?",
                 (json.dumps(["https://img.x/1.jpg", "https://img.x/2.jpg"]),))
    conn.commit()
    t = conn.execute("SELECT * FROM topics").fetchone()
    rows = _topic_items(conn, t)
    assert _topic_images(None, rows) == ["https://img.x/1.jpg", "https://img.x/2.jpg"]


def test_topic_images_og_first_and_generic_filter(tmp_path):
    """单图（feed 配图/页面 og:image）排在图库前：网页图库常以站点图标/导航素材打头，
    真图不能被它们顶掉头图、也不能被审选候选上限截掉（2026-11-07 Yahoo 紫色图标事故：
    财经头图 6 成是页面 64px 图标；GitHub 页面素材占满 6 张把仓库预览图挤出候选）。
    Yahoo 无配图文章的 og:image 兜底品牌图按通用卡片滤掉。"""
    import json

    from rebas.agents.stages import _topic_items
    from rebas.render.export import _topic_images

    conn = _writer_design_conn(tmp_path)
    chrome = [f"https://github.githubassets.com/assets/nav-{i}.png" for i in range(6)]
    conn.execute("UPDATE raw_items SET image_url=?, image_urls=?",
                 ("https://repository-images.x/preview.png", json.dumps(chrome)))
    conn.commit()
    rows = _topic_items(conn, conn.execute("SELECT * FROM topics").fetchone())
    out = _topic_images(None, rows, cap=4)
    assert out[0] == "https://repository-images.x/preview.png"   # 真图打头、不被截掉
    assert out[1:] == chrome[:3]
    # og:image 同时在图库里：去重后仍在首位
    conn.execute("UPDATE raw_items SET image_urls=?",
                 (json.dumps(["https://s.yimg.com/eo/icon.png",
                              "https://repository-images.x/preview.png"]),))
    conn.commit()
    rows = _topic_items(conn, conn.execute("SELECT * FROM topics").fetchone())
    assert _topic_images(None, rows) == ["https://repository-images.x/preview.png",
                                         "https://s.yimg.com/eo/icon.png"]
    # Yahoo 兜底品牌图过滤
    conn.execute("UPDATE raw_items SET image_url=?, image_urls=NULL", (
        "https://s.yimg.com/cv/apiv2/cv/apiv2/social/images/yahoo-finance-default-logo.png",))
    conn.commit()
    rows = _topic_items(conn, conn.execute("SELECT * FROM topics").fetchone())
    assert _topic_images(None, rows) == []


GIF = ("https://www.artnews.com/wp-content/themes/vip/pmc-artnews-2019/assets/public/"
       "lazyload-fallback.gif")


def test_topic_images_drop_junk_at_render(tmp_path):
    """渲染期兜底（2026-11-29 ARTnews 灰点）：未审选/审选回退时，条目图、图库与
    image_refs 里的懒加载占位图/站标都不展示——全站按库重建，旧刊随之修正。"""
    import json

    from rebas.agents.stages import _topic_items
    from rebas.render.export import _topic_images

    conn = _writer_design_conn(tmp_path)
    conn.execute("UPDATE raw_items SET image_url=?, image_urls=?",
                 (GIF, json.dumps([GIF, "https://cdn.x/real.jpg"])))
    conn.commit()
    rows = _topic_items(conn, conn.execute("SELECT * FROM topics").fetchone())
    assert _topic_images(None, rows) == ["https://cdn.x/real.jpg"]
    conn.execute("UPDATE raw_items SET image_urls=?", (json.dumps([GIF]),))
    conn.commit()
    rows = _topic_items(conn, conn.execute("SELECT * FROM topics").fetchone())
    article = {"image_refs": json.dumps([GIF, "https://pola.rs/logo.svg"])}
    assert _topic_images(article, rows) == []


def test_stage_writer_all_junk_candidates_drop(tmp_path, monkeypatch):
    """审选候选全是确定垃圾（下载成功但非图片/像素级小图）→ 记"全弃"（kept 空=无图版式），
    不再回退展示；普通的下载全失败（网络，读者浏览器可能照常加载）仍 NULL 回退。"""
    import dataclasses
    import json

    from rebas.agents import stages
    from rebas.config import load_config

    conn = _writer_design_conn(tmp_path)
    conf = dataclasses.replace(load_config(), data_dir=tmp_path)
    junk = stages._PreparedImages()
    junk.all_junk = True
    monkeypatch.setattr(stages, "_prepare_topic_images", lambda *_: junk)
    backend = _FakeBackend(json.dumps({"card_summary": "卡", "body_md": "正文"},
                                      ensure_ascii=False))
    stages.stage_writer(conn, conf, backend, "design", "设计", "2026-01-01")
    row = conn.execute("SELECT image_plan, model_meta FROM articles").fetchone()
    assert json.loads(row["image_plan"]) == {"kept": []}
    assert json.loads(row["model_meta"])["images_all_junk"] is True
    assert "本篇无图片材料" in backend.prompts[0]

    conn2 = _writer_design_conn(tmp_path / "b")
    monkeypatch.setattr(stages, "_prepare_topic_images", lambda *_: stages._PreparedImages())
    stages.stage_writer(conn2, conf, _FakeBackend(json.dumps(
        {"card_summary": "卡", "body_md": "正文"}, ensure_ascii=False)),
        "design", "设计", "2026-01-01")
    assert conn2.execute("SELECT image_plan FROM articles").fetchone()[0] is None


def test_prepare_topic_images_junk_vs_network(tmp_path, monkeypatch):
    """_prepare_topic_images 区分两类剔除：200 但非图片/过小=确定垃圾（all_junk），
    网络错误/非 200 不算（不确定，保留回退）。"""
    import dataclasses

    from rebas.agents import stages
    from rebas.config import load_config

    class _Resp:
        def __init__(self, status, ctype, body):
            self.status_code, self.headers, self.content = status, {"Content-Type": ctype}, body

    responses = {}

    class _Client:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url):
            r = responses[url]
            if isinstance(r, Exception):
                raise r
            return r

    monkeypatch.setattr(stages, "make_client", lambda: _Client())
    import rebas.render.export as export
    conf = dataclasses.replace(load_config(), data_dir=tmp_path)

    urls = ["https://cdn.x/a.gif", "https://cdn.x/b.html"]
    monkeypatch.setattr(export, "_topic_images", lambda *_a, **_k: urls)
    responses.update({urls[0]: _Resp(200, "image/gif", b"G" * 43),       # 像素级小图
                      urls[1]: _Resp(200, "text/html", b"<html>" * 900)})  # 不是图
    out = stages._prepare_topic_images(conf, 1, [])
    assert out == [] and out.all_junk is True

    responses[urls[1]] = OSError("timeout")                               # 网络失败
    out = stages._prepare_topic_images(conf, 1, [])
    assert out == [] and out.all_junk is False


def test_stage_fetch_gallery_refetch_junk_only(tmp_path, monkeypatch):
    """历史条目图库只剩占位图 → 照样补抓页面；og:image 排最前并顶替占位单图，
    页面懒加载图按 data-lazy-src 取真图（ARTnews 形态）。"""
    import dataclasses
    import json

    from rebas import db as database
    from rebas.agents import stages
    from rebas.config import load_config

    conn = database.init_db(tmp_path / "t.sqlite")
    conn.execute(
        "INSERT INTO raw_items (source_id, board, url, url_canonical, title, extracted_text,"
        " image_url, image_urls, fetched_at) VALUES ('artnews','art','https://x.com/a',"
        " 'https://x.com/a','条目',?,?,?, 'x')", ("厚" * 600, GIF, json.dumps([GIF])))
    iid = conn.execute("SELECT id FROM raw_items").fetchone()["id"]
    conn.execute(
        "INSERT INTO topics (issue_date, board, title, thread_key, item_ids, decision,"
        " created_at, reason) VALUES ('2026-01-01','art','题','k',?,'brief','x','r')",
        (json.dumps([iid]),))
    conn.commit()

    class _FakeResp:
        text = ('<meta property="og:image" content="https://cdn.x/hero.jpg?w=1024" />'
                '<img src="https://cdn.x/logo.svg">'
                '<img src="https://cdn.x/hero.jpg?w=1000&h=750">'          # 同图多尺寸
                f'<img src="{GIF}" data-lazy-src="https://cdn.x/body.jpg?w=400">')

    class _FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url):
            return _FakeResp()

    monkeypatch.setattr(stages, "make_client", lambda: _FakeClient())
    monkeypatch.setattr(stages.time, "sleep", lambda *_: None)
    conf = dataclasses.replace(load_config(), data_dir=tmp_path)
    assert stages.stage_fetch(conn, conf, "art", "2026-01-01").get("gallery") == 1
    row = conn.execute("SELECT image_url, image_urls FROM raw_items").fetchone()
    assert json.loads(row["image_urls"]) == ["https://cdn.x/hero.jpg?w=1024",
                                             "https://cdn.x/body.jpg?w=400"]
    assert row["image_url"] == "https://cdn.x/hero.jpg?w=1024"


def test_images_block_single_vs_multi():
    """单图版式板块的审选口径：明说只展示头图、通常选一张；正文插图收窄到图表类。
    多图板块（艺术/设计）原口径不变。站点 logo/界面图标等噪声在审选规则里点名。"""
    from rebas.agents.prompts import images_block

    numbered = [(1, "https://x.com/a.jpg"), (2, "https://x.com/b.jpg")]
    multi = images_block(numbered)
    single = images_block(numbered, multi=False)
    single_brief = images_block(numbered, is_brief=True, multi=False)
    assert "单图版式" not in multi and "图组" in multi
    assert "单图版式" in single and "选出一张头图" in single and "图表" in single
    assert "速览不要正文插图" in single_brief
    for text in (multi, single, single_brief):
        assert "界面小图标" in text and "images_keep" in text and "IMG编号" in text
    assert images_block([], multi=False) == "（本篇无图片材料）"


def test_stage_writer_single_image_board_review(tmp_path, monkeypatch):
    """审选扩到单图板块（2026-11-07）：候选上限按单图口径传入、提示词带单图说明，
    images_keep 照常落 image_plan。"""
    import dataclasses
    import json

    from rebas.agents import stages
    from rebas.config import load_config

    conn = _writer_design_conn(tmp_path)
    conn.execute("UPDATE topics SET board='finance'")
    conn.execute("UPDATE raw_items SET board='finance'")
    conn.commit()
    conf = dataclasses.replace(load_config(), data_dir=tmp_path,
                               image_review_boards=("finance",))
    p1 = tmp_path / "t1-1.jpg"
    p1.write_bytes(b"x")
    caps = []

    def _fake_prepare(conf_, topic_id, rows, cap=stages.IMAGE_REVIEW_CAP):
        caps.append(cap)
        return [(1, "https://img.x/1.jpg", p1)]

    monkeypatch.setattr(stages, "_prepare_topic_images", _fake_prepare)
    backend = _FakeBackend(json.dumps(
        {"card_summary": "卡", "body_md": "正文", "images_keep": [1]},
        ensure_ascii=False))
    assert stages.stage_writer(conn, conf, backend, "finance", "商业",
                               "2026-01-01") == {"written": 1}
    assert caps == [stages.IMAGE_REVIEW_CAP_SINGLE]
    assert "单图版式" in backend.prompts[0]
    assert json.loads(conn.execute("SELECT image_plan FROM articles").fetchone()[0]) \
        == {"kept": [[1, "https://img.x/1.jpg"]]}
    assert not p1.exists()


def test_stage_writer_image_review(tmp_path, monkeypatch):
    """撰写期图片审选：候选图附给 writer、images_keep 按展示顺序落 image_plan
    （幽灵编号忽略、去重），临时图用完即删。"""
    import dataclasses
    import json

    from rebas.agents import stages
    from rebas.config import load_config

    conn = _writer_design_conn(tmp_path)
    conf = dataclasses.replace(load_config(), data_dir=tmp_path)
    p1, p2 = tmp_path / "t1-1.jpg", tmp_path / "t1-2.jpg"
    p1.write_bytes(b"x")
    p2.write_bytes(b"y")
    monkeypatch.setattr(
        stages, "_prepare_topic_images",
        lambda *_: [(1, "https://img.x/1.jpg", p1), (2, "https://img.x/2.jpg", p2)])

    backend = _FakeBackend(json.dumps({
        "card_summary": "卡片 ![x](IMG1) 摘要", "body_md": "正文\n\n![现场](IMG2)",
        "images_keep": [2, 1, 99, 2]}, ensure_ascii=False))
    assert stages.stage_writer(conn, conf, backend, "design", "设计",
                               "2026-01-01") == {"written": 1}
    assert conn.execute("SELECT card_summary FROM articles").fetchone()[0] \
        == "卡片 摘要"                                       # 卡片摘要剥令牌
    assert "图1: https://img.x/1.jpg" in backend.prompts[0]   # 图片材料块
    assert "images_keep" in backend.prompts[0]
    assert backend.images[0] == (p1, p2)                       # 附件按编号顺序
    plan = json.loads(conn.execute(
        "SELECT image_plan FROM articles").fetchone()[0])
    assert plan == {"kept": [[2, "https://img.x/2.jpg"],
                             [1, "https://img.x/1.jpg"]]}      # 顺序保留，99/重复忽略
    assert not p1.exists() and not p2.exists()                 # 用完即删


def test_stage_writer_image_review_drop_all_and_fallback(tmp_path, monkeypatch):
    """全弃 = kept 空列表照样落库（有效裁决→无图版式）；带图调用失败时摘图重试，
    本篇降级为不审选（image_plan NULL 回退旧行为）。"""
    import dataclasses
    import json

    from rebas.agents import stages
    from rebas.config import load_config
    from rebas.llm import LLMError

    # 场景 1：全弃
    conn = _writer_design_conn(tmp_path)
    conf = dataclasses.replace(load_config(), data_dir=tmp_path)
    p1 = tmp_path / "a.jpg"
    p1.write_bytes(b"x")
    monkeypatch.setattr(stages, "_prepare_topic_images",
                        lambda *_: [(1, "https://img.x/1.jpg", p1)])
    backend = _FakeBackend(json.dumps(
        {"card_summary": "卡", "body_md": "正文", "images_keep": []},
        ensure_ascii=False))
    stages.stage_writer(conn, conf, backend, "design", "设计", "2026-01-01")
    assert json.loads(conn.execute("SELECT image_plan FROM articles").fetchone()[0]) \
        == {"kept": []}

    # 场景 2：带图调用炸 → 摘图重试成功，image_plan 为 NULL
    conn2 = _writer_design_conn(tmp_path / "b")
    p2 = tmp_path / "b.jpg"
    p2.write_bytes(b"x")
    monkeypatch.setattr(stages, "_prepare_topic_images",
                        lambda *_: [(1, "https://img.x/1.jpg", p2)])

    class _FlakyImages(_FakeBackend):
        def complete(self, prompt, *, role="default", images=()):
            if images:
                raise LLMError("附件失败")
            return super().complete(prompt, role=role, images=images)

    backend2 = _FlakyImages(json.dumps(
        {"card_summary": "卡", "body_md": "正文"}, ensure_ascii=False))
    assert stages.stage_writer(conn2, conf, backend2, "design", "设计",
                               "2026-01-01") == {"written": 1}
    assert "本篇无图片材料" in backend2.prompts[0]   # 重试提示词已摘图
    assert conn2.execute("SELECT image_plan FROM articles").fetchone()[0] is None
    assert not p2.exists()


def test_stage_writer_shared_paper_cache_refcount(tmp_path):
    """同一论文被选进两个选题（brief+feature）时，先写的选题不能删掉后写选题仍需要的
    精读缓存——引用计数归零才清（回归锁定：2026-07-06 review 发现的缓存误删）。"""
    import dataclasses
    import json

    from rebas import db as database
    from rebas.agents.stages import stage_writer
    from rebas.config import load_config

    conn = database.init_db(tmp_path / "t.sqlite")
    conn.execute(
        "INSERT INTO raw_items (source_id, board, url, url_canonical, title, summary,"
        " kind, fetched_at) VALUES"
        " ('arxiv-ai','academic','https://arxiv.org/abs/2507.09999',"
        " 'https://arxiv.org/abs/2507.09999','共享论文','薄摘要','paper','x')")
    xid = conn.execute("SELECT id FROM raw_items").fetchone()["id"]
    # B（brief）先插入 → 更小 topic id → writer 先处理；F（feature）后
    for key, dec in (("b-brief", "brief"), ("f-feat", "feature")):
        conn.execute(
            "INSERT INTO topics (issue_date, board, title, thread_key, item_ids,"
            " decision, created_at, reason) VALUES"
            " ('2026-01-01','academic',?,?,?,?,'x','r')",
            (key, key, json.dumps([xid]), dec))
    conn.commit()

    conf = dataclasses.replace(load_config(), data_dir=tmp_path,
                               paper_brief_fulltext_max_chars=8000)
    conf.paper_cache_dir.mkdir(parents=True, exist_ok=True)
    (conf.paper_cache_dir / f"{xid}.txt").write_text("原文正文" * 500, encoding="utf-8")

    backend = _FakeBackend(
        json.dumps({"card_summary": "c1", "body_md": "b1"}, ensure_ascii=False),
        json.dumps({"card_summary": "c2", "body_md": "b2"}, ensure_ascii=False))
    assert stage_writer(conn, conf, backend, "academic", "学术", "2026-01-01") == {
        "written": 2}
    assert all("已抓取的全文" in p for p in backend.prompts)   # 两篇都拿到原文，无降级
    assert not (conf.paper_cache_dir / f"{xid}.txt").exists()  # 全写完才清缓存
