"""叙事化改版 · 离线试写台（2026-11-29）。

用快照里的真实选题跑新版提示词（trials/prompts/），不写库、不发布；线上已发出的
成稿留作对照。调用本机 codex（VS Code 插件自带，默认 CODEX_HOME=~/.codex）。

  .venv/bin/python trials/run_trial.py --snapshot trials/snapshot/round1.json \
      --run r1-gpt56sol --model gpt-5.6-sol
  # 换模型复用第一轮的背调和版面计划，只重跑撰写（比较写作模型）：
  .venv/bin/python trials/run_trial.py ... --run r2-gpt62astra --model gpt-6.2-astra \
      --reuse-from r1-gpt56sol --only 13201,13190

流程：速览与快讯（按材料量分流）‖ 头条的故事主料背调（联网）→ 每板块一次
版面编辑（定体裁、弧线、计划）→ 按体裁撰写 → 叙事稿核稿。
输出 trials/out/<run>/：每题一个 .json（全部中间产物）和 .md（新稿 vs 线上稿），
加 summary.md（体裁、弧线、字数、耗时、token）。
"""
from __future__ import annotations

import argparse
import glob
import json
import re
import os
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from string import Template

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from rebas.agents.prompts import background_block, check_block, materials_block, reader_block  # noqa: E402
from rebas.config import load_profile  # noqa: E402
from rebas.llm.base import extract_json  # noqa: E402

TRIALS = Path(__file__).resolve().parent
PROMPTS = TRIALS / "prompts"
STYLE = (PROMPTS / "style_v2.md").read_text(encoding="utf-8").strip()
FLASH_MAX = 800            # 材料（含调查补充、故事素材）不足此数 → 快讯
STORIES_MAIN_MAX = 8
NARRATIVE_TPL = "writer_narrative"
THINK = False        # 叙事稿和经典稿撰写前先跑一步"主笔思考"（think.md）
ANCHOR_BANK_MODE = False   # v9 价值锚点
ISSUE_WIDE = False         # v10 整期计数
CLAIM_GATE = False         # v11 主张合格线（替代 strength）
SUFFIX = ""          # 提示词版本后缀，如 _v5：有 <name>_v5.md 就用它
CHECK_NOTES_ONLY = False
_print_lock = threading.Lock()


def log(*a):
    with _print_lock:
        print(time.strftime("%H:%M:%S"), *a, flush=True)


def find_codex() -> str:
    cands = glob.glob(os.path.expanduser("~/.vscode/extensions/openai.chatgpt-*/bin/linux-*/codex"))
    if not cands:
        sys.exit("找不到 VS Code 插件自带的 codex")
    return sorted(cands, key=os.path.getmtime)[-1]


CODEX = find_codex()


def render(name: str, **v) -> str:
    v.setdefault("style_block", STYLE)
    path = PROMPTS / f"{name}.md"
    for suf in [x for x in SUFFIX.split(",") if x]:   # 如 "_v6,_v5"：按顺序找第一个存在的版本
        if (PROMPTS / f"{name}{suf}.md").exists():
            path = PROMPTS / f"{name}{suf}.md"
            break
    return Template(path.read_text(encoding="utf-8")).substitute(**v)


def ck_block(check_notes):
    """核查块：CHECK_NOTES_ONLY 时只给"说法冲突"备注，不给逐条 single/uncertain 标签（防御性写作的诱因）。"""
    if not CHECK_NOTES_ONLY:
        return check_block(check_notes)
    notes = (json.loads(check_notes) if check_notes else {}).get("notes") or ""
    return notes or "（无）"


def call(prompt: str, *, model: str, effort: str | None, search: bool = False,
         timeout: int = 900) -> tuple[str, dict]:
    """codex exec 一次；返回（最后一条消息，用量）。用量来自 --json 事件流。"""
    with tempfile.NamedTemporaryFile(suffix=".txt", delete=False) as tmp:
        out = Path(tmp.name)
    cmd = [CODEX, "exec", "--skip-git-repo-check", "-s", "read-only", "--json",
           "-o", str(out), "-m", model]
    if effort:
        cmd += ["-c", f'model_reasoning_effort="{effort}"']
    if search:
        cmd += ["-c", "tools.web_search=true"]
    cmd.append("-")
    t0 = time.time()
    try:
        proc = subprocess.run(cmd, input=prompt, capture_output=True, text=True,
                              timeout=timeout, cwd=tempfile.gettempdir())
        usage = {"elapsed_s": round(time.time() - t0, 1)}
        for line in proc.stdout.splitlines():
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            u = ev.get("usage") if isinstance(ev, dict) else None
            if isinstance(u, dict):
                for k, val in u.items():
                    if isinstance(val, (int, float)):
                        usage[k] = usage.get(k, 0) + val
        if proc.returncode != 0:
            raise RuntimeError(f"codex rc={proc.returncode}: {proc.stderr[-400:]}")
        return out.read_text(encoding="utf-8").strip(), usage
    finally:
        out.unlink(missing_ok=True)


def call_json(prompt: str, **kw) -> tuple[dict, dict]:
    text, usage = call(prompt, **kw)
    try:
        return extract_json(text), usage
    except Exception:  # noqa: BLE001
        text2, u2 = call(prompt + "\n\n（上一次输出不是合法 JSON。只输出 JSON，不要任何别的文字。）", **kw)
        for k, v in u2.items():
            usage[k] = usage.get(k, 0) + v
        return extract_json(text2), usage


# ---------- 材料 ----------

def fetch_fulltext(rec) -> dict:
    """论文题：本机重抓 arXiv 原文（生产缓存写完即删）。"""
    if not rec.get("arxiv_id"):
        return {}
    from rebas.agents.stages import _fetch_arxiv_fulltext
    from rebas.collect.base import make_client
    with make_client() as client:
        text = _fetch_arxiv_fulltext(client, rec["arxiv_id"], 40000)
    return {rec["paper_owner_id"]: text} if text else {}


def material_total(rec, ft) -> int:
    n = sum(len(ft.get(r["id"]) or r.get("extracted_text") or r.get("summary") or "")
            for r in rec["items"])
    bg = json.loads(rec["topic"]["background"]) if rec["topic"]["background"] else {}
    n += sum(len(f.get("fact") or "") for f in bg.get("facts") or [])
    n += sum(len(s.get("story") or "") for s in bg.get("stories") or [])
    return n


def bg_block(rec, main=None) -> str:
    text = background_block(rec["topic"]["background"])
    items = (main or {}).get("items") or []
    if items:
        lines = ["故事主料（编辑部联网检索的叙事主料，附原文摘录与可靠性口径；场景细节只能取自摘录，"
                 "'据传'的只能当佐料；首次引用按来源归因）："]
        for i, it in enumerate(items, 1):
            lines.append(f"- [M{i}]【{it.get('element')}·{it.get('reliability')}】{it.get('content')}"
                         f"\n  摘录：{it.get('excerpt')}\n  出处：{it.get('source')}")
        text = (text if text != "（无背景材料）" else "") + "\n" + "\n".join(lines)
    return text.strip() or "（无背景材料）"


def plan_text(p: dict) -> str:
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
             *([f"- 确定度声明：{p['certainty']}"] if p.get("certainty") else []),
             "- 叙事元素清点：" + "；".join(f"{k}={v}" for k, v in el.items())]
    return "\n".join(lines)


# ---------- 各步 ----------

def step_brief(rec, ft, model, effort):
    t = rec["topic"]
    total = material_total(rec, ft)
    common = dict(board_name=rec["board_name"], topic_title=t["title"],
                  reason=t["reason"] or "（主编未附理由）",
                  background_block=background_block(t["background"]),
                  materials_block=materials_block(rec["items"], per_item_limit=4000, fulltext=ft))
    if total < FLASH_MAX:
        kind, prompt = "flash", render("writer_flash", **common)
    else:
        tl, mx = (250, 300) if total < 3000 else (300, 350)
        kind, prompt = "brief", render("writer_brief_v2", target_length=tl, max_length=mx, **common)
    out, usage = call_json(prompt, model=model, effort=effort)
    return {"kind": kind, "material_total": total, "out": out, "usage": usage}


def step_research(rec, model, effort, tpl="research_story_main"):
    t = rec["topic"]
    excerpt = "\n".join(f"[S{i}] {r['title']}：{(r.get('extracted_text') or r.get('summary') or '')[:1200]}"
                        for i, r in enumerate(rec["items"], 1))
    prompt = render(tpl, board_name=rec["board_name"],
                    reader_block=reader_block(load_profile(t["board"])),
                    topic_title=t["title"], reason=t["reason"] or "", excerpt=excerpt,
                    stories_max=STORIES_MAIN_MAX)
    out, usage = call_json(prompt, model=model, effort=effort, search=True, timeout=1500)
    return {"out": out, "usage": usage}


def step_layout(board, recs, fts, mains, model, effort, thinks=None):
    blocks = []
    for rec in recs:
        t = rec["topic"]
        ft = {k: v[:8000] for k, v in fts.get(t["id"], {}).items()}
        blocks.append(
            f"### [T{t['id']}] {t['title']}\n主编理由：{t['reason']}\n"
            f"原定：{'头条' if t['slot'] == 'headline' else '专题'}，主编给的篇幅 {t['target_length']}\n\n"
            f"**供稿材料**\n{materials_block(rec['items'], per_item_limit=2500, fulltext=ft)}\n\n"
            f"**背景、调查补充、故事素材、故事主料**\n{bg_block(rec, mains.get(t['id']))}"
            + (f"\n\n**主笔思考**\n{fmt_think(thinks[t['id']])}" if thinks and thinks.get(t["id"]) else ""))
    prompt = render("layout", board_name=recs[0]["board_name"],
                    topics_block="\n\n---\n\n".join(blocks))
    out, usage = call_json(prompt, model=model, effort=effort)
    plans = {int(p["id"]): p for p in out.get("plans") or []}
    return {"plans": plans, "usage": usage}


def fmt_think(obj, indent=0) -> str:
    pad = "  " * indent
    if isinstance(obj, dict):
        return "\n".join(f"{pad}- {k}：" + (("\n" + fmt_think(v, indent + 1)) if isinstance(v, (dict, list)) else str(v)) for k, v in obj.items())
    if isinstance(obj, list):
        return "\n".join((fmt_think(v, indent) if isinstance(v, (dict, list)) else f"{pad}- {v}") for v in obj)
    return f"{pad}{obj}"


ANCHOR_BANK = json.loads((PROMPTS / "anchor_bank.json").read_text(encoding="utf-8"))
ANCHOR_MAX_PER_BOARD = 2


def _norm(x: str) -> str:
    return re.sub(r"[\s\"'“”‘’「」『』《》〈〉()（）\[\]【】.,，。:：;；!！?？、—–-]", "", x or "").lower()


def judge_strength(think: dict, rec, ft, main) -> tuple[str, list[str]]:
    """strength 由代码判：主张非空、锚点非'无'；默认读法的原话能在标题/理由/材料里找到；支点有材料编号 → strong；否则 light。"""
    claim = (think.get("claim") or "").strip()
    anchor = str((think.get("anchor") or {}).get("id") or "无").strip()
    if not claim or anchor in ("无", "", "None", "null"):
        return "none", ["无主张"]
    t = rec["topic"]
    parts = [materials_block(rec["items"], per_item_limit=100000, fulltext=ft), bg_block(rec, main)]
    if not ISSUE_WIDE:   # v9：标题、主编理由也算；v10 起只认材料里的外部说法
        parts += [t["title"], t["reason"] or ""]
    hay = _norm(" ".join(parts))
    q = _norm((think.get("rival") or {}).get("quote") or "")
    why = []
    w = min(10, len(q))
    quote_ok = bool(q) and any(q[i:i + w] in hay for i in range(0, max(1, len(q) - w + 1)))
    if not quote_ok:
        why.append("默认读法找不到原话" if q else "默认读法没给原话")
    ref_ok = bool(re.search(r"\[[SM]\d+\]", str((think.get("hinge") or {}).get("ref") or "")))
    if not ref_ok:
        why.append("支点没有材料编号")
    return ("strong" if quote_ok and ref_ok else "light"), why


def used_text(used: list[dict]) -> str:
    if not used:
        return "（还没有，这是本板块第一篇）"
    return "\n".join(f"- {u.get('board', '')}《{u['title']}》：锚点 {u['anchor']}，想法：{u['move']}，主张：{u['claim']}" for u in used)


def step_think(rec, ft, plan, main, model, effort, used=None, forbid=None, forbid_moves=None):
    t = rec["topic"]
    bank = ANCHOR_BANK.get(t["board"]) or []
    ub = used_text(used or [])
    scope = "本期" if ISSUE_WIDE else "本板块今天"
    if forbid:
        ub += f"\n\n**锚点 {', '.join(forbid)} {scope}已经用满两次，这篇不能再用。**"
    if forbid_moves:
        ub += f"\n\n**想法\"{'、'.join(forbid_moves)}\" {scope}已经用满三次，这篇换一种；换不出站得住的，claim 留空也可以。**"
    prompt = render("think", board_name=rec["board_name"], topic_title=t["title"],
                    reason=t["reason"] or "（未附理由）", plan_block=plan_text(plan),
                    anchor_bank="\n".join(f"- {x}" for x in bank) or "（无）", used_block=ub,
                    background_block=bg_block(rec, main),
                    materials_block=materials_block(rec["items"], per_item_limit=6000, fulltext=ft))
    out, usage = call_json(prompt, model=model, effort=effort)
    if CLAIM_GATE:   # v11：不再分 strong/light，只判主张过不过合格线
        st, why = judge_strength(out, rec, ft, main)
        gate = "无主张" if st == "none" else ("过" if st == "strong" else "不过（" + "；".join(why) + "）")
        out = {"主张合格": gate, **{k: v for k, v in out.items() if k not in ("strength", "strength_why")}}
    elif "strength" not in out or ANCHOR_BANK_MODE:
        st, why = judge_strength(out, rec, ft, main)
        out = {"strength": st, "strength_why": "；".join(why) or "三项都过", **{k: v for k, v in out.items() if k != "strength"}}
    return out, usage


MOVE_MAX_PER_ISSUE = 3


def _move_key(m) -> str:
    return re.sub(r"[（(].*", "", str(m or "")).strip()[:8]


def think_issue(rs, fts, mains, model, effort):
    """v10：整期按顺序想（头条在前），锚点一期最多两次、想法一期最多三次，超了带禁令重想一次。"""
    used, outs = [], {}
    rs = sorted(rs, key=lambda r: r["topic"]["slot"] != "headline")
    for r in rs:
        tid = r["topic"]["id"]
        args = (r, fts.get(tid, {}), None, mains.get(tid))
        out, usage = step_think(*args, model=model, effort=effort, used=used)
        aid = str((out.get("anchor") or {}).get("id") or "无")
        mv = _move_key(out.get("move"))
        over_a = aid not in ("无", "") and sum(u["anchor"] == aid for u in used) >= ANCHOR_MAX_PER_BOARD
        over_m = bool(out.get("claim")) and sum(_move_key(u["move"]) == mv for u in used) >= MOVE_MAX_PER_ISSUE
        if over_a or over_m:
            log("超额，重想", tid, "锚点" if over_a else "", aid, "想法" if over_m else "", mv)
            out, usage2 = step_think(*args, model=model, effort=effort, used=used,
                                     forbid=[aid] if over_a else None,
                                     forbid_moves=[str(out.get("move"))] if over_m else None)
            usage = {"first": usage, "retry": usage2}
            aid = str((out.get("anchor") or {}).get("id") or "无")
        used.append({"board": r["board_name"].split(" ")[0], "title": r["topic"]["title"], "anchor": aid,
                     "move": out.get("move"), "claim": out.get("claim")})
        outs[tid] = (out, usage)
        log("主笔思考", tid, out.get("主张合格") or out.get("strength"), "锚点", aid, out.get("move"), out.get("strength_why", ""))
    return outs


def drop_check(plan: dict, n_main: int) -> dict:
    """删减体检：故事主料用了几条、删了几条；drop 里没写明理由（【琐碎】【重复】【离题】【站不住】）的有几条。"""
    def refs(xs):
        got = set()
        for x in xs or []:
            for a, b in re.findall(r"M(\d+)\s*[–—~-]\s*M?(\d+)", str(x)):
                got |= set(range(int(a), int(b) + 1))
            got |= {int(m) for m in re.findall(r"M(\d+)", str(x))}
        return got
    used = refs((plan.get("core") or []) + (plan.get("expand") or []) + (plan.get("skim") or []) + [plan.get("opening"), plan.get("resonance"), plan.get("landing")])
    dropped = refs(plan.get("drop")) - used
    untagged = [d for d in plan.get("drop") or [] if not re.match(r"\s*[【\[]\s*(琐碎|重复|离题|站不住|次要)", str(d))]
    core = refs(plan.get("core"))
    core_dropped = sorted(core & refs(plan.get("drop")))
    return {"主料": n_main, "用到": len(used & set(range(1, n_main + 1))), "删掉": sorted(dropped),
            "未写理由的删除": len(untagged), "主干被删": core_dropped, "skim 条数": len(plan.get("skim") or [])}


def think_board(rs, fts, mains, model, effort):
    """同板块按顺序想：后一篇看得到前几篇的锚点；锚点超额就带禁令重想一次。"""
    used, outs = [], {}
    for r in rs:
        tid = r["topic"]["id"]
        args = (r, fts.get(tid, {}), None, mains.get(tid))
        out, usage = step_think(*args, model=model, effort=effort, used=used)
        aid = str((out.get("anchor") or {}).get("id") or "无")
        cnt = sum(1 for u in used if u["anchor"] == aid)
        if ANCHOR_BANK_MODE and aid not in ("无", "") and cnt >= ANCHOR_MAX_PER_BOARD:
            log("锚点超额，重想", tid, aid)
            out, usage2 = step_think(*args, model=model, effort=effort, used=used, forbid=[aid])
            usage = {"first": usage, "retry": usage2}
            aid = str((out.get("anchor") or {}).get("id") or "无")
        used.append({"title": r["topic"]["title"], "anchor": aid, "move": out.get("move"),
                     "claim": out.get("claim")})
        outs[tid] = (out, usage)
        log("主笔思考", tid, out.get("strength"), "锚点", aid, out.get("move"), out.get("strength_why", ""))
    return outs


def step_write_feature(rec, ft, plan, main, model, effort, think_pre=None):
    t = rec["topic"]
    mode = (plan or {}).get("mode") or "explain"
    if mode == "brief":
        r = step_brief(rec, ft, model, effort)
        r["mode"] = "brief(降级)"
        return r
    tpl = NARRATIVE_TPL if mode == "narrative" else "writer_explain"
    think = (think_pre, None) if think_pre else None
    if think is None and THINK and mode == "narrative":
        think = step_think(rec, ft, plan, main, model, effort)
    prompt = render(tpl, board_name=rec["board_name"], topic_title=t["title"],
                    reason=t["reason"] or "（主编未附理由）",
                    target_length=(plan or {}).get("length") or t["target_length"] or 1400,
                    plan_block=plan_text(plan), check_block=ck_block(t["check_notes"]),
                    background_block=bg_block(rec, main),
                    materials_block=materials_block(rec["items"], per_item_limit=6000, fulltext=ft),
                    think_block=fmt_think(think[0]) if think else "（无）")
    out, usage = call_json(prompt, model=model, effort=effort)
    return {"mode": mode, "out": out, "usage": usage, "think": think[0] if think else None,
            "think_usage": think[1] if think else None}


def step_write_classic(rec, ft, main, model, effort, think_pre=None):
    t = rec["topic"]
    tpl = "writer_classic_art_v2" if t["board"] == "art" else "writer_classic_design_v2"
    think = (think_pre, None) if think_pre else (step_think(rec, ft, None, main, model, effort) if THINK else None)
    prompt = render(tpl, board_name=rec["board_name"], topic_title=t["title"],
                    reason=t["reason"] or "（未附理由）", target_length=t["target_length"] or 1800,
                    recent_arcs="（试写，无记录）", check_block=ck_block(t["check_notes"]),
                    background_block=bg_block(rec, main),
                    materials_block=materials_block(rec["items"], per_item_limit=6000, fulltext=ft),
                    think_block=fmt_think(think[0]) if think else "（无）")
    out, usage = call_json(prompt, model=model, effort=effort)
    return {"mode": "classic", "out": out, "usage": usage, "think": think[0] if think else None,
            "think_usage": think[1] if think else None}


def step_audit(rec, ft, main, body, model, effort, tpl="audit"):
    mats = (materials_block(rec["items"], per_item_limit=6000, fulltext=ft)
            + "\n\n" + bg_block(rec, main))
    prompt = render(tpl, body_md=body, materials_all=mats)
    out, usage = call_json(prompt, model=model, effort=effort)
    return {"out": out, "usage": usage}


# ---------- 主流程 ----------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--snapshot", required=True)
    ap.add_argument("--run", required=True)
    ap.add_argument("--model", default="gpt-5.6-sol")
    ap.add_argument("--effort", default=None)
    ap.add_argument("--reuse-from", default=None, help="复用某次运行的故事主料背调")
    ap.add_argument("--reuse-plans", action="store_true", help="连版面计划也复用（比较写作模型时用）")
    ap.add_argument("--only", default=None, help="逗号分隔的选题 id")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--no-audit", action="store_true")
    ap.add_argument("--style", default="style_v2", help="全刊口径文件名（不含 .md）")
    ap.add_argument("--narrative-tpl", default="writer_narrative")
    ap.add_argument("--narrative-audit", default="audit")
    ap.add_argument("--prompt-suffix", default="")
    ap.add_argument("--think", action="store_true", help="叙事稿和经典稿先跑主笔思考")
    ap.add_argument("--think-first", action="store_true", help="主笔思考提到版面编辑之前，覆盖全部专题与经典")
    ap.add_argument("--anchors", action="store_true", help="v9：主笔思考带价值锚点，strength 由代码判，同板块按顺序想")
    ap.add_argument("--claim-gate", action="store_true", help="v11：去掉 strength 评级，改为主张合格线；头条做删减体检")
    ap.add_argument("--issue-wide", action="store_true", help="v10：整期按顺序想，锚点/想法按期计数；默认读法只认材料原话；叙事头条≥1500")
    ap.add_argument("--check-notes-only", action="store_true")
    ap.add_argument("--dehedge", type=float, default=None, help="防御分（每千字）超过此值就去防御重写")
    a = ap.parse_args()
    global STYLE, NARRATIVE_TPL, SUFFIX, CHECK_NOTES_ONLY, THINK, ANCHOR_BANK_MODE, ISSUE_WIDE, CLAIM_GATE
    THINK = a.think
    ANCHOR_BANK_MODE = a.anchors
    ISSUE_WIDE = a.issue_wide
    CLAIM_GATE = a.claim_gate
    SUFFIX = a.prompt_suffix
    CHECK_NOTES_ONLY = a.check_notes_only
    STYLE = (PROMPTS / f"{a.style}.md").read_text(encoding="utf-8").strip()
    NARRATIVE_TPL = a.narrative_tpl

    recs = json.loads(Path(a.snapshot).read_text(encoding="utf-8"))
    if a.only:
        keep = {int(x) for x in a.only.split(",")}
        recs = [r for r in recs if r["topic"]["id"] in keep]
    for r in recs:
        r["board_name"] = load_profile(r["topic"]["board"]).name
    out_dir = TRIALS / "out" / a.run
    out_dir.mkdir(parents=True, exist_ok=True)
    reuse = TRIALS / "out" / a.reuse_from if a.reuse_from else None
    kw = dict(model=a.model, effort=a.effort)
    res: dict[int, dict] = {r["topic"]["id"]: {"topic_id": r["topic"]["id"], "model": a.model,
                                               "effort": a.effort} for r in recs}

    def load_prev(tid):
        p = reuse / f"{tid}.json" if reuse else None
        return json.loads(p.read_text(encoding="utf-8")) if p and p.exists() else {}

    fts = {}
    for r in recs:
        if r.get("arxiv_id"):
            fts[r["topic"]["id"]] = fetch_fulltext(r)
            log("原文", r["topic"]["id"], len(next(iter(fts[r["topic"]["id"]].values()), "")))
    briefs = [r for r in recs if r["topic"]["decision"] == "brief"]
    feats = [r for r in recs if r["topic"]["decision"] == "feature"]
    classics = [r for r in feats if (r["topic"]["thread_key"] or "").startswith("classic-")]
    feats = [r for r in feats if r not in classics]
    heads = [r for r in feats if r["topic"]["slot"] == "headline" and not r.get("arxiv_id")]

    mains: dict[int, dict] = {}
    with ThreadPoolExecutor(a.workers) as ex:
        futs = {}
        for r in briefs:
            futs[ex.submit(step_brief, r, fts.get(r["topic"]["id"], {}), **kw)] = ("brief", r)
        for r in heads + classics:
            prev = load_prev(r["topic"]["id"]).get("research")
            if prev:
                mains[r["topic"]["id"]] = prev["out"]
                res[r["topic"]["id"]]["research"] = prev
            else:
                tpl = "research_story_classic" if r in classics else "research_story_main"
                futs[ex.submit(step_research, r, tpl=tpl, **kw)] = ("research", r)
        for f, (k, r) in futs.items():
            tid = r["topic"]["id"]
            try:
                out = f.result()
            except Exception as e:  # noqa: BLE001
                log("失败", k, tid, e); res[tid][k + "_error"] = str(e); continue
            res[tid]["write" if k == "brief" else "research"] = out
            if k == "research":
                mains[tid] = out["out"]
            log("完成", k, tid, out["usage"].get("elapsed_s"))

    thinks: dict[int, dict] = {}
    if a.think_first:
        groups: dict[str, list] = {}
        for r in feats + classics:
            key = r["topic"]["board"] + (":classic" if r in classics else "")
            groups.setdefault(key, []).append(r)
        # 头条先想，常规专题后想（后者看得到前者的锚点）
        for g in groups.values():
            g.sort(key=lambda r: r["topic"]["slot"] != "headline")
        if ISSUE_WIDE:   # 整期一组，按顺序想
            groups = {"issue": feats + classics}
        fn = think_issue if ISSUE_WIDE else think_board
        with ThreadPoolExecutor(a.workers) as ex:
            futs = {ex.submit(fn, rs, fts, mains, **kw): key for key, rs in groups.items()}
            for f, key in futs.items():
                try:
                    for tid, (out, usage) in f.result().items():
                        thinks[tid] = out
                        res[tid]["think"] = {"out": out, "usage": usage}
                except Exception as e:  # noqa: BLE001
                    log("主笔思考失败", key, e)
    by_board: dict[str, list] = {}
    for r in feats:
        by_board.setdefault(r["topic"]["board"], []).append(r)
    plans: dict[int, dict] = {}
    with ThreadPoolExecutor(a.workers) as ex:
        futs = {}
        for board, rs in by_board.items():
            prev = [load_prev(r["topic"]["id"]).get("plan") for r in rs]
            if reuse and a.reuse_plans and all(prev):
                for r, p in zip(rs, prev):
                    plans[r["topic"]["id"]] = p
                continue
            futs[ex.submit(step_layout, board, rs, fts, mains, thinks=thinks, **kw)] = (board, rs)
        for f, (board, rs) in futs.items():
            try:
                out = f.result()
            except Exception as e:  # noqa: BLE001
                log("版面编辑失败", board, e); continue
            plans.update(out["plans"])
            for r in rs:
                res[r["topic"]["id"]]["layout_usage"] = out["usage"]
            log("版面编辑", board, {k: v.get("mode") for k, v in out["plans"].items()})
    slot = {r["topic"]["id"]: r["topic"]["slot"] for r in feats}
    for tid, p in plans.items():
        # 代码兜底：这一阶段只有头条可以叙事（设计稿 09 第十二节第 2 条）
        if p.get("mode") == "narrative" and slot.get(tid) != "headline":
            log("兜底：非头条不叙事，改为解释型", tid)
            p = {**p, "mode": "explain", "guard": "非头条叙事 → 解释型"}
            plans[tid] = p
        if CLAIM_GATE and slot.get(tid) == "headline":
            n_main = len((mains.get(tid) or {}).get("items") or [])
            p = {**p, "drop_check": drop_check(p, n_main)}
            plans[tid] = p
            log("删减体检", tid, p["drop_check"])
        if ISSUE_WIDE and p.get("mode") == "narrative" and int(p.get("length") or 0) < 1500:
            log("兜底：叙事头条不少于 1500 字", tid, p.get("length"))
            p = {**p, "length": 1500, "guard": f"叙事头条篇幅 {p.get('length')} → 1500"}
            plans[tid] = p
        if tid in res:
            res[tid]["plan"] = p

    with ThreadPoolExecutor(a.workers) as ex:
        futs = {ex.submit(step_write_feature, r, fts.get(r["topic"]["id"], {}),
                          plans.get(r["topic"]["id"]), mains.get(r["topic"]["id"]),
                          think_pre=thinks.get(r["topic"]["id"]), **kw): r
                for r in feats}
        for r in classics:
            futs[ex.submit(step_write_classic, r, fts.get(r["topic"]["id"], {}),
                           mains.get(r["topic"]["id"]), think_pre=thinks.get(r["topic"]["id"]), **kw)] = r
        for f, r in futs.items():
            tid = r["topic"]["id"]
            try:
                res[tid]["write"] = f.result()
                log("撰写", tid, res[tid]["write"]["mode"], res[tid]["write"]["usage"].get("elapsed_s"))
            except Exception as e:  # noqa: BLE001
                log("撰写失败", tid, e); res[tid]["write_error"] = str(e)

    if not a.no_audit:
        with ThreadPoolExecutor(a.workers) as ex:
            futs = {}
            for r in feats + classics:
                w = res[r["topic"]["id"]].get("write") or {}
                if w.get("mode") in ("narrative", "classic"):
                    futs[ex.submit(step_audit, r, fts.get(r["topic"]["id"], {}),
                                   mains.get(r["topic"]["id"]), w["out"].get("body_md", ""),
                                   tpl="audit_story" if w.get("mode") == "classic" else a.narrative_audit, **kw)] = r
            for f, r in futs.items():
                tid = r["topic"]["id"]
                try:
                    res[tid]["audit"] = f.result()
                    log("核稿", tid, res[tid]["audit"]["out"].get("summary"))
                except Exception as e:  # noqa: BLE001
                    log("核稿失败", tid, e)

    if a.dehedge is not None:
        sys.path.insert(0, str(TRIALS / "tools"))
        from defense_lint import CATS
        import re as _re
        hedge_cats = {k: v for k, v in CATS.items() if k != "来源限定"}

        def lint(body):
            n = max(len(body), 1)
            cnt = {k: len(_re.findall(p_, body)) for k, p_ in hedge_cats.items()}
            return round(sum(cnt.values()) * 1000 / n, 2), cnt

        def flagged(body):
            sents = [x for x in _re.split(r"(?<=[。！？])|\n", body) if x.strip()]
            return [x.strip() for x in sents if any(_re.search(p_, x) for p_ in hedge_cats.values())]

        def do_dehedge(tid, body):
            fl = flagged(body)
            prompt = render("dehedge", flagged="\n".join(f"- {x}" for x in fl), body_md=body)
            out, usage = call_json(prompt, **kw)
            return {"flagged": fl, "out": out, "usage": usage}

        with ThreadPoolExecutor(a.workers) as ex:
            futs = {}
            for r in recs:
                x = res[r["topic"]["id"]]
                w = x.get("write") or {}
                body = ((x.get("audit") or {}).get("out") or {}).get("revised_body_md") \
                    or (w.get("out") or {}).get("body_md") or ""
                if not body:
                    continue
                score, cnt = lint(body)
                x["lint_before"] = {"score": score, **cnt}
                if score > a.dehedge or cnt.get("声明句") or cnt.get("待定收尾"):
                    futs[ex.submit(do_dehedge, r["topic"]["id"], body)] = r
                else:
                    x["final_body"] = body
            for f, r in futs.items():
                x = res[r["topic"]["id"]]
                try:
                    d = f.result()
                    x["dehedge"] = d
                    x["final_body"] = d["out"].get("revised_body_md") or ""
                    log("去防御", r["topic"]["id"], len(d["flagged"]), "句")
                except Exception as e:  # noqa: BLE001
                    log("去防御失败", r["topic"]["id"], e)
        for r in recs:
            x = res[r["topic"]["id"]]
            if x.get("final_body"):
                sc, cnt = lint(x["final_body"])
                x["lint_after"] = {"score": sc, **cnt}

    rows = []
    for r in recs:
        tid = r["topic"]["id"]
        x = res[tid]
        (out_dir / f"{tid}.json").write_text(json.dumps(x, ensure_ascii=False, indent=1), encoding="utf-8")
        (out_dir / f"{tid}.md").write_text(render_md(r, x), encoding="utf-8")
        w = x.get("write") or {}
        body = (w.get("out") or {}).get("body_md") or ""
        old = (r.get("article") or {}).get("body_md") or ""
        aud = (x.get("audit") or {}).get("out") or {}
        bad = sum(1 for c in aud.get("checks") or [] if c.get("verdict") != "有据")
        rows.append(f"| {tid} | {r['topic']['board']} | {r['topic']['title'][:18]} | "
                    f"{'头条' if r['topic']['slot']=='headline' else r['topic']['decision']} | "
                    f"{w.get('mode') or w.get('kind') or '—'} | {(x.get('plan') or {}).get('arc','')[:12]} | "
                    f"{len(old)} → {len(body)} | {(w.get('usage') or {}).get('elapsed_s','')} | "
                    f"{(w.get('usage') or {}).get('output_tokens','')} | {bad if aud else ''} | "
                    f"{(x.get('lint_before') or {}).get('score','')} → {(x.get('lint_after') or {}).get('score','')} |")
    (out_dir / "summary.md").write_text(
        f"# 试写 {a.run}（模型 {a.model}，effort {a.effort or '默认'}）\n\n"
        "| id | 板块 | 标题 | 原定 | 新体裁 | 弧线 | 字数 旧→新 | 撰写耗时 s | 输出 token | 核稿拦下 | 防御分 前→后 |\n"
        "|---|---|---|---|---|---|---|---|---|---|---|\n" + "\n".join(rows) + "\n", encoding="utf-8")
    log("完成，输出在", out_dir)


def render_md(rec, x) -> str:
    t = rec["topic"]
    w = x.get("write") or {}
    o = w.get("out") or {}
    parts = [f"# {t['title']}", "",
             f"- 板块 {t['board']} · 原定 {'头条' if t['slot']=='headline' else t['decision']} · "
             f"新体裁 **{w.get('mode') or w.get('kind')}** · 模型 {x.get('model')}",
             f"- 撰写用量：{json.dumps(w.get('usage') or {}, ensure_ascii=False)}", ""]
    if x.get("plan"):
        parts += ["## 版面编辑的计划", plan_text(x["plan"]), ""]
    if x.get("research"):
        ro = x["research"]["out"]
        parts += ["## 故事主料（背调）", f"- 评估：{ro.get('assessment')}", f"- 缺：{ro.get('gaps')}",
                  *[f"- 【{i.get('element')}·{i.get('reliability')}】{i.get('content')}（{i.get('source')}）"
                    for i in ro.get("items") or []], ""]
    if w.get("think"):
        parts += ["## 主笔思考", fmt_think(w["think"]), ""]
    parts += ["## 新稿", f"**卡片**：{o.get('card_summary')}", ""]
    if o.get("point"):
        parts += [f"*（挑的点：{o.get('point')}）*", ""]
    parts += [o.get("body_md") or "（无）", ""]
    if x.get("audit"):
        ao = x["audit"]["out"]
        parts += ["## 核稿", f"- {ao.get('summary')}",
                  *[f"- [{c.get('verdict')}·{c.get('type')}] {c.get('text')} → {c.get('fix') or ''}"
                    for c in ao.get("checks") or [] if c.get("verdict") != "有据"], ""]
        if ao.get("revised_body_md") and ao.get("revised_body_md") != o.get("body_md"):
            parts += ["### 核稿后的全文", ao["revised_body_md"], ""]
    if x.get("dehedge"):
        parts += ["## 去防御", *[f"- {c.get('before')} → {c.get('after') or '（删）'}" for c in x["dehedge"]["out"].get("changes") or []], ""]
    if x.get("final_body"):
        parts += ["## 最终稿", x["final_body"], ""]
    a = rec.get("article") or {}
    parts += ["---", "## 线上旧稿（对照）", f"**卡片**：{a.get('card_summary')}", "", a.get("body_md") or "（无）"]
    return "\n".join(parts) + "\n"


if __name__ == "__main__":
    main()
