"""撰写阶段叙事化改版（2026-11-29，rebas.agents.writing）的单元与集成测试。"""
import dataclasses
import json

from rebas.agents import writing


def test_claim_gate():
    mats = "[S1] Jensen Huang said you can't put it in your pocket or your backpack."
    th = {"anchor": {"id": "10"}, "claim": "要查租用记录",
          "rival": {"quote": "in your pocket or your backpack"}, "hinge": {"ref": "[S1]"}}
    assert writing.claim_gate(th, mats) == "过"
    assert writing.claim_gate({**th, "hinge": {"ref": "常识"}}, mats).startswith("不过")
    assert "找不到原话" in writing.claim_gate({**th, "rival": {"quote": "编出来的一句话不在材料里"}}, mats)
    assert writing.claim_gate({**th, "claim": ""}, mats) == "无主张"
    assert writing.claim_gate({**th, "anchor": {"id": "无"}}, mats) == "无主张"


def test_split_title():
    assert writing.split_title("# 赤泥从杯口走到建材厂\n\n正文第一段") == ("赤泥从杯口走到建材厂", "正文第一段")
    assert writing.split_title("正文没有标题") == (None, "正文没有标题")
    assert writing.split_title("## 小标题\n正文")[0] is None      # 只剥一级标题


def test_drop_check_and_guard_plan():
    plan = {"mode": "narrative", "length": 1000, "core": ["[M1–M3] 个案"], "expand": ["[M4]"],
            "skim": ["[M5]"], "drop": ["【次要】[M6] 支线", "[M7] 不服务主张"]}
    dc = writing.drop_check(plan, 8)
    assert dc["用到"] == 5 and dc["删掉"] == [6, 7] and dc["未写理由的删除"] == 1
    head = {"slot": "headline"}
    g = writing.guard_plan(plan, head, 8)
    assert g["length"] == writing.NARRATIVE_HEADLINE_MIN and "drop_check" in g
    g2 = writing.guard_plan(plan, {"slot": "regular"}, 0)
    assert g2["mode"] == "explain" and "drop_check" not in g2   # 非头条不叙事


def test_dehedge_gate_and_revision_guard():
    clean = "这台机柜在上海。记者查到了序列号。" * 10
    assert not writing.needs_dehedge(clean)
    assert writing.needs_dehedge(clean + "需要指出的是，这仍有待观察。")
    assert writing.accept_revision("原稿" * 50, "改稿" * 40) == "改稿" * 40
    assert writing.accept_revision("原稿" * 50, "截断") == "原稿" * 50   # 过短的修订弃用
    assert writing.accept_revision("原稿", None) == "原稿"


class _RoleBackend:
    """按角色回复；thinker 依次吐出给定的思考结果。"""

    def __init__(self, thinks=(), plans=None, story="正文"):
        self.thinks = list(thinks)
        self.plans = plans or []
        self.story = story
        self.calls = []

    def complete(self, prompt, *, role="default", images=()):
        self.calls.append((role, prompt))
        if role == "story_researcher":
            return json.dumps({"items": [{"element": "人物", "content": "科尔马科夫 1968 年到沃尔库塔",
                                          "excerpt": "he asked", "source": "NYT", "reliability": "一手"}]},
                              ensure_ascii=False)
        if role == "thinker":
            return json.dumps(self.thinks.pop(0) if self.thinks else
                              {"anchor": {"id": "无"}, "claim": ""}, ensure_ascii=False)
        if role == "layout":
            return json.dumps({"plans": self.plans}, ensure_ascii=False)
        if role == "auditor":
            return json.dumps({"checks": [], "summary": "无", "revised_body_md": ""})
        return json.dumps({"card_summary": "卡", "body_md": f"# 写稿人的标题\n\n{self.story}"},
                          ensure_ascii=False)


def _seed(tmp_path, topics):
    from rebas import db as database
    from rebas.config import load_config
    conn = database.init_db(tmp_path / "t.sqlite")
    conn.execute("INSERT INTO raw_items (source_id, board, url, url_canonical, title, summary, fetched_at)"
                 " VALUES ('s','art','https://x/1','https://x/1','标题','材料正文' || ?, 'x')", ("长" * 3000,))
    iid = conn.execute("SELECT id FROM raw_items").fetchone()["id"]
    for title, key, decision, slot in topics:
        conn.execute("INSERT INTO topics (issue_date, board, title, thread_key, item_ids, decision, slot,"
                     " created_at, reason) VALUES ('2026-01-01','art',?,?,?,?,?,'x','r')",
                     (title, key, json.dumps([iid]), decision, slot))
    conn.commit()
    conf = dataclasses.replace(load_config(), data_dir=tmp_path)
    return conn, conf


def test_stage_writer_headline_narrative_flow(tmp_path):
    from rebas.agents.stages import stage_writer
    from rebas.pipeline import _rewind_products
    conn, conf = _seed(tmp_path, [("编辑标题", "gulag", "feature", "headline"),
                                  ("一条速览", "b1", "brief", "regular")])
    head_id = conn.execute("SELECT id FROM topics WHERE thread_key='gulag'").fetchone()["id"]
    think = {"anchor": {"id": "13", "question": "现场还能认出谁"}, "move": "拆成条件",
             "claim": "要让到场的人认得出受难者", "rival": {"quote": "材料正文"}, "hinge": {"ref": "[M1]"}}
    be = _RoleBackend(thinks=[think], plans=[{"id": head_id, "mode": "narrative", "length": 900,
                                              "core": ["[M1] 个案"]}])
    assert stage_writer(conn, conf, be, "art", "艺术", "2026-01-01", log=lambda *_: None) == {"written": 2}
    roles = [r for r, _ in be.calls]
    assert roles.count("story_researcher") == 1 and roles.count("thinker") == 1   # 速览不背调不思考
    assert "writer_story" in roles and "auditor" in roles                         # 叙事走强档+核稿
    assert roles.count("writer_brief") == 1 and "writer" not in roles            # 速览走省额度档
    narrative_prompt = next(p for r, p in be.calls if r == "writer_story")
    assert "[M1]" in narrative_prompt and "约 1500 字" in narrative_prompt         # 主料进稿；篇幅兜底
    t = conn.execute("SELECT title, prep FROM topics WHERE id=?", (head_id,)).fetchone()
    assert t["title"] == "写稿人的标题"
    prep = json.loads(t["prep"])
    assert prep["editor_title"] == "编辑标题" and prep["think"]["主张合格"] == "过"
    a = conn.execute("SELECT body_md, model_meta FROM articles WHERE topic_id=?", (head_id,)).fetchone()
    assert not a["body_md"].startswith("#")                                       # 正文剥掉了标题
    meta = json.loads(a["model_meta"])
    assert meta["kind"] == "narrative" and meta["think"]["anchor"] == "13"
    brief = conn.execute("SELECT title FROM topics WHERE thread_key='b1'").fetchone()
    assert brief["title"] == "一条速览"                                            # 速览不换标题
    # 回拨撰写：稿子删掉、准备产物清空、标题还原为编辑原标题
    _rewind_products(conn, conf, "2026-01-01", "writer", log=lambda *_: None)
    t = conn.execute("SELECT title, prep FROM topics WHERE id=?", (head_id,)).fetchone()
    assert t["title"] == "编辑标题" and t["prep"] is None


def test_think_anchor_cap_retries(tmp_path):
    from rebas.agents.stages import stage_writer
    conn, conf = _seed(tmp_path, [("专题一", "k1", "feature", "regular")])
    # 本期已有两篇用了锚点 4 → 第三次用要带禁令重想
    for i in range(2):
        conn.execute("INSERT INTO topics (issue_date, board, title, thread_key, item_ids, decision,"
                     " created_at, prep) VALUES ('2026-01-01','tech',?,?,'[]','feature','x',?)",
                     (f"旧{i}", f"old{i}", json.dumps({"think": {"anchor": {"id": "4"}, "move": "版本史",
                                                                 "claim": "x"}})))
    conn.commit()
    th = {"anchor": {"id": "4"}, "move": "改写问题", "claim": "c", "rival": {}, "hinge": {}}
    be = _RoleBackend(thinks=[th, {**th, "anchor": {"id": "7"}}])
    stage_writer(conn, conf, be, "art", "艺术", "2026-01-01", log=lambda *_: None)
    think_prompts = [p for r, p in be.calls if r == "thinker"]
    # 2026-12-07：已满额的锚点在首次思考就写进提示词；模型仍硬用才重想
    assert len(think_prompts) == 2
    assert all("已用满两次的锚点：4" in p for p in think_prompts)
    prep = json.loads(conn.execute("SELECT prep FROM topics WHERE thread_key='k1'").fetchone()["prep"])
    assert prep["think"]["anchor"]["id"] == "7"


class _FlakyBackend(_RoleBackend):
    """指定角色第一次调用抛错（模拟额度耗尽），之后正常。"""

    def __init__(self, fail_roles, **kw):
        super().__init__(**kw)
        self.fail_roles = set(fail_roles)

    def complete(self, prompt, *, role="default", images=()):
        if role in self.fail_roles:
            self.fail_roles.discard(role)
            self.calls.append((role, prompt))
            raise RuntimeError("You've hit your usage limit")
        return super().complete(prompt, role=role, images=images)


def test_failed_prep_retried_on_resume(tmp_path):
    from rebas.agents import writing as w
    conn, conf = _seed(tmp_path, [("编辑标题", "gulag", "feature", "headline")])
    t = conn.execute("SELECT * FROM topics").fetchone()
    rows = {t["id"]: []}
    think = {"anchor": {"id": "13"}, "move": "拆成条件", "claim": "c", "rival": {}, "hinge": {}}
    be = _FlakyBackend({"story_researcher", "thinker", "layout"}, thinks=[think],
                       plans=[{"id": t["id"], "mode": "narrative", "length": 1600}])
    p1 = w.prepare_board(conn, conf, be, "art", "艺术", "2026-01-01", [t], rows, {}, say=lambda *_: None)[t["id"]]
    assert p1["main"].get("error") and p1["think"].get("error") and p1["plan"].get("error")
    assert w.issue_used(conn, "2026-01-01") == []                  # 失败的思考不占本期锚点
    t = conn.execute("SELECT * FROM topics").fetchone()            # 断点续跑：带 error 的三步都重做
    p2 = w.prepare_board(conn, conf, be, "art", "艺术", "2026-01-01", [t], rows, {}, say=lambda *_: None)[t["id"]]
    assert not p2["main"].get("error") and p2["main"]["items"]
    assert p2["think"]["anchor"]["id"] == "13" and p2["plan"]["mode"] == "narrative"
    assert "error" not in p2["plan"]


def test_think_capped_choices_upfront():
    """首次思考就告诉主笔哪些锚点/想法本期已用满（省掉超额重想那次调用）。"""
    used = [{"anchor": "4", "move": "版本史（追溯）", "claim": "x"},
            {"anchor": "4", "move": "版本史", "claim": "y"},
            {"anchor": "7", "move": "版本史", "claim": "z"},
            {"anchor": "无", "move": "", "claim": ""}]
    full_a, full_m = writing.capped_choices(used)
    assert full_a == ["4"] and full_m == ["版本史"]
    assert writing.capped_choices([]) == ([], [])


def test_dehedge_apply_changes():
    """去防御改由代码套用模型给的 before/after（不再整篇重抄）：逐字命中才替换，
    整句删除后的空段收拢；找不到的、空的、未改的跳过。"""
    body = "第一段。可能这会改变格局。\n\n需要指出的是，这仍有待观察。\n\n第三段。"
    new, n = writing.apply_changes(body, [
        {"before": "可能这会改变格局。", "after": "这会改变格局。"},
        {"before": "需要指出的是，这仍有待观察。", "after": ""},
        {"before": "原文里没有的句子。", "after": "x"},
        {"before": "第三段。", "after": "第三段。"},
        "非法条目",
    ])
    assert n == 2
    assert new == "第一段。这会改变格局。\n\n第三段。"
    assert writing.apply_changes(body, None) == (body, 0)
