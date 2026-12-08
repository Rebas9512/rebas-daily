"""撰写阶段的叙事化改版（2026-11-29 上线；离线试写 r1–r12 定型，见 vault 09/10 与 repo trials/）。

每板块流程（stage_writer 调用）：
1. 故事主料背调（头条专题与经典鉴赏，联网）——叙事和主笔思考的原料，附原文摘录；
2. 主笔思考（专题与经典）——整期按顺序想：从 13 条价值锚点里选一条、问出具体问题、给主张；
   锚点一期最多两次、想法一期最多三次（超额带禁令重想一次）；主张合格线由代码判；
3. 版面编辑（本板块专题一次调用）——定体裁（叙事/解释/降速览）、篇幅、取材；
   头条先列不可删的新闻主干，删除须写明理由；代码兜底（非头条不叙事、叙事头条 ≥1500 字）；
4. 按体裁撰写——快讯 / 速览 / 解释 / 叙事 / 经典导览，模型分两档（见 config.toml [llm.roles]）；
5. 核稿（叙事与经典：车轱辘话、引语、史实、虚构在场、多余的金句）与去防御（防御分超线才跑）。

准备产物（主料、主笔思考、版面计划、编辑原标题）存在 topics.prep（JSON），断点续跑不重复花额度。
"""
from __future__ import annotations

import json
import logging
import re

from rebas.agents.prompts import (background_block, materials_block, reader_block,
                                  render_prompt)
from rebas.config import CONFIG_DIR, load_profile
from rebas.llm.base import complete_json

log = logging.getLogger(__name__)

FLASH_MAX = 800                 # 材料（含调查补充、故事素材）不足此数 → 快讯
STORIES_MAIN_MAX = 8            # 故事主料背调条数上限
ANCHOR_MAX_PER_ISSUE = 2        # 同一价值锚点一期最多用几次
MOVE_MAX_PER_ISSUE = 3          # 同一种想法一期最多用几次
NARRATIVE_HEADLINE_MIN = 1500   # 叙事头条篇幅下限（过了叙事门槛就要给场景留篇幅）
DEHEDGE_THRESHOLD = 1.0         # 防御分（每千字）超过此值就去防御重写
LAYOUT_ITEM_CHARS = 2500        # 版面编辑看到的每条材料长度
LAYOUT_FULLTEXT_CHARS = 8000    # 版面编辑看到的论文原文长度
REVISION_MIN_RATIO = 0.5        # 核稿/去防御的修订稿短于原稿一半 → 视为异常，弃用修订

ANCHOR_BANK: dict[str, list[str]] = json.loads(
    (CONFIG_DIR / "anchor_bank.json").read_text(encoding="utf-8"))

# 防御性写作计数（与 trials/tools/defense_lint.py 同口径；去防御闸门不计"来源限定"）
DEFENSE_CATS = {
    "保险限定": r"可能|或许|也许|在一定程度上|某种程度上|某种意义上|或将|有望|大概率|不排除",
    "否定划界": r"并不意味着|不意味着|不等于|并不等于|不能(据此|简单地?|直接)?(认为|说明|证明|推出|断定|视为|当作|理解为)|不足以|未必|并不能|无法证明|不代表|不必然",
    "待定收尾": r"仍有待|有待观察|有待验证|仍需(时间)?(检验|验证|观察)|尚待|尚不清楚|还不清楚|尚无法|仍不清楚|仍未(查明|确认|知)|还无法|能否.{0,25}(仍|还|尚)",
    "声明句": r"需要(指出|说明|强调|提醒)|值得注意|必须说明|应当指出|需要注意的是|要说明的是",
    "端水转折": r"不过|然而|但同时|与此同时，?也",
}


# ---------- 小工具 ----------

def load_prep(topic_row) -> dict:
    try:
        return json.loads(topic_row["prep"] or "{}")
    except (KeyError, IndexError, TypeError, json.JSONDecodeError):
        return {}


def save_prep(conn, topic_id: int, prep: dict) -> None:
    conn.execute("UPDATE topics SET prep=? WHERE id=?",
                 (json.dumps(prep, ensure_ascii=False), topic_id))
    conn.commit()


def check_notes_block(check_notes_json: str | None) -> str:
    """核查块只给"说法冲突"备注，不给逐条 single/uncertain 标签（试写证实那是防御性写作的诱因）。"""
    if not check_notes_json:
        return "（无）"
    try:
        notes = json.loads(check_notes_json).get("notes") or ""
    except (json.JSONDecodeError, AttributeError):
        return "（无）"
    return notes or "（无）"


def bg_block(topic_row, main: dict | None) -> str:
    """背景块 = 原背景材料（概念/调查补充/故事素材/往期）+ 故事主料（[M#]，附摘录与可靠性）。"""
    text = background_block(topic_row["background"])
    items = (main or {}).get("items") or []
    if items:
        lines = ["故事主料（编辑部联网检索的叙事主料，附原文摘录与可靠性口径；'据传'的只能当佐料；"
                 "首次引用按来源归因）："]
        for i, it in enumerate(items, 1):
            lines.append(f"- [M{i}]【{it.get('element')}·{it.get('reliability')}】{it.get('content')}"
                         f"\n  摘录：{it.get('excerpt')}\n  出处：{it.get('source')}")
        text = (text if text != "（无背景材料）" else "") + "\n" + "\n".join(lines)
    return text.strip() or "（无背景材料）"


def fmt_think(obj, indent: int = 0) -> str:
    pad = "  " * indent
    if isinstance(obj, dict):
        return "\n".join(
            f"{pad}- {k}：" + (("\n" + fmt_think(v, indent + 1)) if isinstance(v, (dict, list)) else str(v))
            for k, v in obj.items())
    if isinstance(obj, list):
        return "\n".join((fmt_think(v, indent) if isinstance(v, (dict, list)) else f"{pad}- {v}")
                         for v in obj)
    return f"{pad}{obj}"


def plan_text(p: dict | None) -> str:
    if not p:
        return "（无）"
    el = p.get("elements") or {}
    lines = [f"- 体裁：{p.get('mode')}；弧线：{p.get('arc')}",
             f"- 要回答的问题：{p.get('question')}",
             f"- 开头：{p.get('opening')}",
             *([f"- 新闻主干（必须写到）：{'；'.join(p['core'])}"] if p.get("core") else []),
             f"- 展开：{'；'.join(p.get('expand') or []) or '—'}",
             f"- 一笔带过：{'；'.join(p.get('skim') or []) or '—'}",
             f"- 舍弃：{'；'.join(p.get('drop') or []) or '—'}",
             f"- 共鸣材料：{p.get('resonance') or '—'}",
             f"- 落点：{p.get('landing')}",
             "- 叙事元素清点：" + "；".join(f"{k}={v}" for k, v in el.items())]
    return "\n".join(lines)


def material_total(topic_row, rows, fulltext: dict) -> int:
    total = sum(len(fulltext.get(r["id"]) or r["extracted_text"] or r["summary"] or "") for r in rows)
    if topic_row["background"]:
        try:
            bg = json.loads(topic_row["background"])
        except json.JSONDecodeError:
            bg = {}
        total += sum(len(f.get("fact") or "") for f in bg.get("facts") or [])
        total += sum(len(s.get("story") or "") for s in bg.get("stories") or [])
    return total


_H1_RE = re.compile(r"^\s*#\s+(.+?)\s*\n+")


def split_title(body_md: str) -> tuple[str | None, str]:
    """写稿模型把标题写在正文第一行（# 标题）；页面已用 topics.title 作 H1，正文里要剥掉。"""
    m = _H1_RE.match(body_md or "")
    if not m:
        return None, body_md
    return m.group(1).strip().strip("《》"), body_md[m.end():]


def defense_lint(body: str) -> tuple[float, dict]:
    n = max(len(body or ""), 1)
    cnt = {k: len(re.findall(p, body or "")) for k, p in DEFENSE_CATS.items()}
    return round(sum(cnt.values()) * 1000 / n, 2), cnt


def defense_flagged(body: str) -> list[str]:
    sents = [x for x in re.split(r"(?<=[。！？])|\n", body or "") if x.strip()]
    return [x.strip() for x in sents if any(re.search(p, x) for p in DEFENSE_CATS.values())]


def needs_dehedge(body: str) -> bool:
    score, cnt = defense_lint(body)
    return score > DEHEDGE_THRESHOLD or bool(cnt.get("声明句")) or bool(cnt.get("待定收尾"))


def accept_revision(original: str, revised: str | None) -> str:
    """核稿/去防御的修订稿：空的或短于原稿一半（模型截断/误删）就弃用，保留原稿。"""
    if revised and len(revised.strip()) >= len(original.strip()) * REVISION_MIN_RATIO:
        return revised.strip()
    return original


# ---------- 主笔思考 ----------

def _norm(x: str) -> str:
    return re.sub(r"[\s\"'“”‘’「」『』《》〈〉()（）\[\]【】.,，。:：;；!！?？、—–-]", "", x or "").lower()


def claim_gate(think: dict, materials_text: str) -> str:
    """主张合格线（替代 strength 评级）：默认读法的原话能在材料（[S#]/[M#]，不含标题和主编理由）
    里查到，且支点有材料编号 → 过；否则不过（主张只在结尾用一次）；没有主张 → 无主张。"""
    claim = (think.get("claim") or "").strip()
    anchor = str((think.get("anchor") or {}).get("id") or "无").strip()
    if not claim or anchor in ("无", "", "None", "null"):
        return "无主张"
    hay = _norm(materials_text)
    q = _norm((think.get("rival") or {}).get("quote") or "")
    w = min(10, len(q))
    why = []
    if not (q and any(q[i:i + w] in hay for i in range(0, max(1, len(q) - w + 1)))):
        why.append("默认读法找不到原话" if q else "默认读法没给原话")
    if not re.search(r"\[[SM]\d+\]", str((think.get("hinge") or {}).get("ref") or "")):
        why.append("支点没有材料编号")
    return "过" if not why else "不过（" + "；".join(why) + "）"


def _move_key(m) -> str:
    return re.sub(r"[（(].*", "", str(m or "")).strip()[:8]


def capped_choices(used: list[dict]) -> tuple[list[str], list[str]]:
    """本期已用满的锚点与想法（2026-12-07）：首次思考就写进提示词，而不是等超额后重想
    ——原先约三成主笔思考调用是超额重想（每次 ~1.5k 输出 token）。"""
    anchors: dict[str, int] = {}
    moves: dict[str, int] = {}
    for u in used:
        a = str(u.get("anchor") or "无")
        if a not in ("无", ""):
            anchors[a] = anchors.get(a, 0) + 1
        mk = _move_key(u.get("move"))
        if mk:
            moves[mk] = moves.get(mk, 0) + 1
    return ([a for a, n in anchors.items() if n >= ANCHOR_MAX_PER_ISSUE],
            [m for m, n in moves.items() if n >= MOVE_MAX_PER_ISSUE])


def _used_text(used: list[dict]) -> str:
    if not used:
        return "（还没有，这是本期第一篇）"
    return "\n".join(f"- {u['board']}《{u['title']}》：锚点 {u['anchor']}，想法：{u['move']}，主张：{u['claim']}"
                     for u in used)


def issue_used(conn, issue_date: str) -> list[dict]:
    """本期已定下的主笔思考（跨板块、跨批次），按选题 id 排。"""
    out = []
    for r in conn.execute("SELECT id, board, title, prep FROM topics WHERE issue_date=?"
                          " AND prep IS NOT NULL ORDER BY id", (issue_date,)).fetchall():
        th = load_prep(r).get("think")
        if not th or th.get("error"):
            continue
        out.append({"board": load_profile(r["board"]).name.split(" ")[0], "title": r["title"],
                    "anchor": str((th.get("anchor") or {}).get("id") or "无"),
                    "move": th.get("move"), "claim": th.get("claim")})
    return out


def think_one(backend, topic_row, rows, fulltext, main, board_name: str, used: list[dict],
              forbid_anchor: str | None = None, forbid_move: str | None = None) -> dict:
    ub = _used_text(used)
    full_a, full_m = capped_choices(used)
    if forbid_anchor and forbid_anchor not in full_a:
        full_a.append(forbid_anchor)
    if forbid_move and _move_key(forbid_move) not in full_m:
        full_m.append(str(forbid_move))
    if full_a:
        ub += f"\n\n**本期已用满两次的锚点：{'、'.join(full_a)}——这篇不能再用。**"
    if full_m:
        ub += (f"\n\n**本期已用满三次的想法：{'、'.join(f'“{m}”' for m in full_m)}——这篇换一种；"
               f"换不出站得住的，claim 留空也可以。**")
    bg = bg_block(topic_row, main)
    mats = materials_block(rows, per_item_limit=6000, fulltext=fulltext)
    prompt = render_prompt(
        "think", board_name=board_name, topic_title=topic_row["title"],
        reason=topic_row["reason"] or "（未附理由）", plan_block="（无）",
        anchor_bank="\n".join(f"- {x}" for x in ANCHOR_BANK.get(topic_row["board"]) or []) or "（无）",
        used_block=ub, background_block=bg, materials_block=mats)
    out = complete_json(backend, prompt, role="thinker")
    gate = claim_gate(out, mats + "\n" + bg)
    return {"主张合格": gate, **{k: v for k, v in out.items() if k not in ("strength", "strength_why")}}


def think_with_caps(backend, topic_row, rows, fulltext, main, board_name: str,
                    used: list[dict]) -> dict:
    out = think_one(backend, topic_row, rows, fulltext, main, board_name, used)
    aid = str((out.get("anchor") or {}).get("id") or "无")
    mv = _move_key(out.get("move"))
    over_a = aid not in ("无", "") and sum(u["anchor"] == aid for u in used) >= ANCHOR_MAX_PER_ISSUE
    over_m = bool(out.get("claim")) and sum(_move_key(u["move"]) == mv for u in used) >= MOVE_MAX_PER_ISSUE
    if over_a or over_m:
        log.info("[think] %s 超额重想（锚点 %s / 想法 %s）", topic_row["id"], aid, mv)
        out = think_one(backend, topic_row, rows, fulltext, main, board_name, used,
                        forbid_anchor=aid if over_a else None,
                        forbid_move=str(out.get("move")) if over_m else None)
    return out


# ---------- 故事主料背调 ----------

def research_main(backend, topic_row, rows, board_name: str, classic: bool) -> dict:
    excerpt = "\n".join(
        f"[S{i}] {r['title']}：{(r['extracted_text'] or r['summary'] or '')[:1200]}"
        for i, r in enumerate(rows, 1))
    prompt = render_prompt(
        "research_story_classic" if classic else "research_story_main",
        board_name=board_name, reader_block=reader_block(load_profile(topic_row["board"])),
        topic_title=topic_row["title"], reason=topic_row["reason"] or "", excerpt=excerpt,
        stories_max=STORIES_MAIN_MAX)
    out = complete_json(backend, prompt, role="story_researcher")
    items = [it for it in (out.get("items") or []) if isinstance(it, dict) and it.get("content")]
    return {**out, "items": items[:STORIES_MAIN_MAX]}


# ---------- 版面编辑 ----------

def drop_check(plan: dict, n_main: int) -> dict:
    """删减体检：故事主料用了几条、删了几条；drop 里没写明理由的有几条；主干是否被删。
    一条主料常含几件事（主干用一件、drop 删另一件）会误报"主干被删"——只作提示，不拦截。"""
    def refs(xs):
        got: set[int] = set()
        for x in xs or []:
            for a, b in re.findall(r"M(\d+)\s*[–—~-]\s*M?(\d+)", str(x)):
                got |= set(range(int(a), int(b) + 1))
            got |= {int(m) for m in re.findall(r"M(\d+)", str(x))}
        return got
    used = refs((plan.get("core") or []) + (plan.get("expand") or []) + (plan.get("skim") or [])
                + [plan.get("opening"), plan.get("resonance"), plan.get("landing")])
    untagged = [d for d in plan.get("drop") or []
                if not re.match(r"\s*[【\[]\s*(琐碎|重复|离题|站不住|次要)", str(d))]
    return {"主料": n_main, "用到": len(used & set(range(1, n_main + 1))),
            "删掉": sorted(refs(plan.get("drop")) - used), "未写理由的删除": len(untagged),
            "主干被删": sorted(refs(plan.get("core")) & refs(plan.get("drop")))}


def layout_board(backend, board_name: str, feats: list, rows_of: dict, fts: dict,
                 preps: dict) -> dict[int, dict]:
    blocks = []
    for t in feats:
        p = preps[t["id"]]
        ft = {k: v[:LAYOUT_FULLTEXT_CHARS] for k, v in (fts.get(t["id"]) or {}).items()}
        blocks.append(
            f"### [T{t['id']}] {t['title']}\n主编理由：{t['reason']}\n"
            f"原定：{'头条' if t['slot'] == 'headline' else '专题'}，主编给的篇幅 {t['target_length']}\n\n"
            f"**供稿材料**\n{materials_block(rows_of[t['id']], per_item_limit=LAYOUT_ITEM_CHARS, fulltext=ft)}\n\n"
            f"**背景、调查补充、故事素材、故事主料**\n{bg_block(t, p.get('main'))}"
            + (f"\n\n**主笔思考**\n{fmt_think(p['think'])}" if p.get("think") else ""))
    prompt = render_prompt("layout", board_name=board_name, topics_block="\n\n---\n\n".join(blocks))
    out = complete_json(backend, prompt, role="layout")
    plans: dict[int, dict] = {}
    for p in out.get("plans") or []:
        try:
            plans[int(p["id"])] = p
        except (KeyError, TypeError, ValueError):
            continue
    return plans


def guard_plan(plan: dict, topic_row, n_main: int) -> dict:
    """代码兜底：只有头条可以叙事；叙事头条不少于 NARRATIVE_HEADLINE_MIN 字；头条做删减体检。"""
    p = dict(plan)
    headline = topic_row["slot"] == "headline"
    if p.get("mode") == "narrative" and not headline:
        p["mode"], p["guard"] = "explain", "非头条叙事 → 解释型"
    if p.get("mode") == "narrative":
        try:
            length = int(p.get("length") or 0)
        except (TypeError, ValueError):
            length = 0
        if length < NARRATIVE_HEADLINE_MIN:
            p["length"], p["guard"] = NARRATIVE_HEADLINE_MIN, f"叙事头条篇幅 {length} → {NARRATIVE_HEADLINE_MIN}"
    if headline:
        p["drop_check"] = drop_check(p, n_main)
    return p


# ---------- 准备（每板块一次） ----------

def is_classic(conf, topic_row) -> bool:
    return ((topic_row["thread_key"] or "").startswith("classic-")
            and topic_row["board"] in (conf.classic_board, conf.classic_design_board))


def prepare_board(conn, conf, backend, board: str, board_name: str, issue_date: str,
                  topics: list, rows_of: dict, fts: dict, say=log.info) -> dict[int, dict]:
    """主料背调 → 主笔思考 → 版面编辑。产物落 topics.prep，已有的跳过（断点续跑零重复）；
    带 error 的（额度耗尽、超时等调用失败时的降级产物）下次续跑重做，不让一次失败永久降级。"""
    preps = {t["id"]: load_prep(t) for t in topics}
    for t in topics:
        preps[t["id"]].setdefault("editor_title", t["title"])
    feats = [t for t in topics if t["decision"] == "feature" and not is_classic(conf, t)]
    classics = [t for t in topics if t["decision"] == "feature" and is_classic(conf, t)]

    # 1. 故事主料背调：头条（论文精读题除外）与经典鉴赏
    for t in feats + classics:
        p = preps[t["id"]]
        if "main" in p and not p["main"].get("error"):
            continue
        headline_story = t["slot"] == "headline" and not fts.get(t["id"])
        if not (headline_story or t in classics):
            continue
        try:
            p["main"] = research_main(backend, t, rows_of[t["id"]], board_name, classic=t in classics)
            say(f"[writer] 主料背调 {t['id']}：{len(p['main'].get('items') or [])} 条")
        except Exception as e:  # noqa: BLE001 —— 主料是增量，失败不拦写稿
            p["main"] = {"items": [], "error": str(e)[:200]}
            say(f"[writer] 主料背调 {t['id']} 失败（按无主料继续）：{e}")
        save_prep(conn, t["id"], p)

    # 2. 主笔思考：头条在前；看得到本期（跨板块、跨批次）已定的锚点与想法
    used = issue_used(conn, issue_date)
    for t in sorted(feats + classics, key=lambda t: (t["slot"] != "headline", t["id"])):
        p = preps[t["id"]]
        if "think" in p and not p["think"].get("error"):
            continue
        try:
            p["think"] = think_with_caps(backend, t, rows_of[t["id"]], fts.get(t["id"]) or {},
                                         p.get("main"), board_name, used)
        except Exception as e:  # noqa: BLE001 —— 想不出就按材料写，不拦写稿
            p["think"] = {"主张合格": "无主张", "claim": "", "error": str(e)[:200]}
            say(f"[writer] 主笔思考 {t['id']} 失败（按无主张继续）：{e}")
        th = p["think"]
        used.append({"board": board_name.split(" ")[0], "title": t["title"],
                     "anchor": str((th.get("anchor") or {}).get("id") or "无"),
                     "move": th.get("move"), "claim": th.get("claim")})
        save_prep(conn, t["id"], p)
        say(f"[writer] 主笔思考 {t['id']}：{th.get('主张合格')} · 锚点 "
            f"{(th.get('anchor') or {}).get('id')} · {th.get('move')}")

    # 3. 版面编辑：本板块还没有计划的专题一次排
    todo = [t for t in feats if "plan" not in preps[t["id"]] or preps[t["id"]]["plan"].get("error")]
    if todo:
        failed = None
        try:
            plans = layout_board(backend, board_name, todo, rows_of, fts, preps)
        except Exception as e:  # noqa: BLE001 —— 版面失败 → 各篇按解释型写
            plans, failed = {}, str(e)[:200]
            say(f"[writer] 版面编辑失败（按解释型继续）：{e}")
        for t in todo:
            p = preps[t["id"]]
            raw = plans.get(t["id"]) or {"mode": "explain", "length": t["target_length"] or 1200,
                                         "guard": "版面无计划 → 解释型",
                                         **({"error": failed} if failed else {})}
            p["plan"] = guard_plan(raw, t, len((p.get("main") or {}).get("items") or []))
            save_prep(conn, t["id"], p)
            say(f"[writer] 版面 {t['id']}：{p['plan'].get('mode')} {p['plan'].get('length')}"
                + (f" · {p['plan']['guard']}" if p["plan"].get("guard") else "")
                + (f" · 删减体检 {p['plan']['drop_check']}" if p["plan"].get("drop_check") else ""))
    return preps


# ---------- 撰写 ----------

def recent_arcs(conn, board: str, issue_date: str, n: int = 6) -> str:
    arcs = []
    for r in conn.execute(
            "SELECT a.model_meta FROM articles a JOIN topics t ON t.id=a.topic_id"
            " WHERE t.board=? AND t.thread_key LIKE 'classic-%' AND t.issue_date<?"
            " ORDER BY t.issue_date DESC LIMIT ?", (board, issue_date, n)).fetchall():
        try:
            arc = (json.loads(r["model_meta"] or "{}") or {}).get("arc")
        except json.JSONDecodeError:
            arc = None
        if arc:
            arcs.append(str(arc)[:1])
    return "、".join(arcs) or "（无记录）"


def writer_kind(conf, topic_row, prep: dict, total: int) -> str:
    if topic_row["decision"] == "brief":
        return "flash" if total < FLASH_MAX else "brief"
    if is_classic(conf, topic_row):
        return "classic"
    mode = (prep.get("plan") or {}).get("mode") or "explain"
    return {"narrative": "narrative", "brief": "brief"}.get(mode, "explain")


def build_writer_prompt(conf, conn, kind: str, topic_row, rows, fulltext, prep: dict,
                        board_name: str, issue_date: str, img_block: str, total: int) -> tuple[str, str]:
    """返回（提示词, 角色）。角色→模型见 config.toml [llm.roles]：叙事与经典 writer_story、
    解释型 writer、速览与快讯 writer_brief（量最大，用省额度档）。"""
    t = topic_row
    common = dict(board_name=board_name, topic_title=t["title"],
                  reason=t["reason"] or "（主编未附理由）", images_block=img_block)
    main = prep.get("main")
    if kind in ("flash", "brief"):
        mats = materials_block(rows, per_item_limit=4000, fulltext=fulltext)
        bg = background_block(t["background"])
        if kind == "flash":
            return render_prompt("writer_flash", background_block=bg, materials_block=mats, **common), "writer_brief"
        tl, mx = (250, 300) if total < 3000 else (300, 350)
        return render_prompt("writer_brief", target_length=tl, max_length=mx, background_block=bg,
                             materials_block=mats, **common), "writer_brief"
    think = prep.get("think")
    think_block = fmt_think({k: v for k, v in think.items() if k != "error"}) if think else "（无）"
    mats = materials_block(rows, per_item_limit=6000, fulltext=fulltext)
    if kind == "classic":
        tpl = "writer_classic_art" if t["board"] == conf.classic_board else "writer_classic_design"
        return render_prompt(tpl, target_length=t["target_length"] or 1800,
                             recent_arcs=recent_arcs(conn, t["board"], issue_date),
                             check_block=check_notes_block(t["check_notes"]),
                             background_block=bg_block(t, main), materials_block=mats,
                             think_block=think_block, **common), "writer_story"
    plan = prep.get("plan") or {}
    try:
        target = int(plan.get("length") or t["target_length"] or 1200)
    except (TypeError, ValueError):
        target = t["target_length"] or 1200
    if total < 500:              # 薄材料封顶（沿用旧口径）
        target = min(target, 600)
    tpl, role = ("writer_narrative", "writer_story") if kind == "narrative" else ("writer_explain", "writer")
    return render_prompt(tpl, target_length=target, plan_block=plan_text(plan),
                         check_block=check_notes_block(t["check_notes"]),
                         background_block=bg_block(t, main), materials_block=mats,
                         think_block=think_block, **common), role


def audit(backend, topic_row, rows, fulltext, prep: dict, body: str) -> dict:
    mats = (materials_block(rows, per_item_limit=6000, fulltext=fulltext)
            + "\n\n" + bg_block(topic_row, prep.get("main")))
    return complete_json(backend, render_prompt("audit_story", body_md=body, materials_all=mats),
                         role="auditor")


def apply_changes(body: str, changes) -> tuple[str, int]:
    """去防御的改动由代码套用（2026-12-07）：模型只回 before/after，不再整篇重抄——
    原先每次 ~1k 输出 token，大半是照抄全文。before 须逐字出现在原文里，找不到的跳过。"""
    applied = 0
    for c in changes or []:
        if not isinstance(c, dict):
            continue
        before = (c.get("before") or "").strip()
        after = (c.get("after") or "").strip()
        if not before or before == after or before not in body:
            continue
        body = body.replace(before, after, 1)
        applied += 1
    if applied:
        body = re.sub(r"\n{3,}", "\n\n", body)       # 整句删掉后留下的空段
    return body, applied


def dehedge(backend, body: str) -> dict:
    flagged = defense_flagged(body)
    return complete_json(backend, render_prompt(
        "dehedge", flagged="\n".join(f"- {x}" for x in flagged), body_md=body), role="dehedge")


def postprocess(backend, kind: str, topic_row, rows, fulltext, prep: dict, body: str,
                say=log.info) -> tuple[str, dict]:
    """核稿（叙事/经典）→ 去防御（超线才跑）。返回（终稿, 记录）。失败都退回上一步的稿子。"""
    meta: dict = {}
    if kind in ("narrative", "classic"):
        try:
            a = audit(backend, topic_row, rows, fulltext, prep, body)
            body = accept_revision(body, a.get("revised_body_md"))
            meta["audit"] = {"summary": a.get("summary"), "checks": len(a.get("checks") or []),
                             "repetition_chars": a.get("repetition_chars")}
        except Exception as e:  # noqa: BLE001
            say(f"[writer] 核稿 {topic_row['id']} 失败（用原稿）：{e}")
    score, cnt = defense_lint(body)
    meta["defense"] = {"score": score, **{k: v for k, v in cnt.items() if v}}
    if needs_dehedge(body):
        try:
            d = dehedge(backend, body)
            revised, applied = apply_changes(body, d.get("changes"))
            if not applied and d.get("revised_body_md"):   # 模型仍按旧格式整篇回的，照旧接
                revised = d["revised_body_md"]
            body = accept_revision(body, revised)
            meta["dehedge"] = {"changes": len(d.get("changes") or []), "applied": applied,
                               "score_after": defense_lint(body)[0]}
        except Exception as e:  # noqa: BLE001
            say(f"[writer] 去防御 {topic_row['id']} 失败（用原稿）：{e}")
    return body, meta


def think_meta(prep: dict) -> dict:
    th = prep.get("think") or {}
    plan = prep.get("plan") or {}
    out = {}
    if th:
        out["think"] = {"gate": th.get("主张合格"), "anchor": (th.get("anchor") or {}).get("id"),
                        "move": th.get("move"), "claim": th.get("claim")}
    if plan:
        out["plan"] = {"mode": plan.get("mode"), "length": plan.get("length"),
                       **({"guard": plan["guard"]} if plan.get("guard") else {}),
                       **({"drop_check": plan["drop_check"]} if plan.get("drop_check") else {})}
    if prep.get("main"):
        out["story_main"] = len(prep["main"].get("items") or [])
    return out
