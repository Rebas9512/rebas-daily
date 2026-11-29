"""出刊管线各阶段的实现（编排见 rebas.pipeline）。

每个阶段幂等：已处理的对象自动跳过，失败后重跑从断点继续。
"""

from __future__ import annotations

import json
import re
import time
import urllib.parse
from datetime import datetime, timedelta, timezone

from rebas import db
from rebas.agents.prompts import (
    background_block, check_block, images_block, materials_block, profile_block,
    reader_block, render_prompt, signals_str,
)
from rebas.collect.base import (
    all_images, canonicalize_url, content_hash, first_image, is_junk_image, make_client,
    strip_html, utcnow_iso,
)
from rebas.config import AppConfig, Profile, load_secrets, load_sources, pooled_source_groups
from rebas.llm import LLMBackend, LLMError, complete_json
from rebas.models import RawItem

_THREAD_KEY_RE = re.compile(r"[^a-z0-9-]+")
FETCH_TEXT_CAP = 20_000
THIN_MATERIAL_CHARS = 500     # 材料总量低于此 → 篇幅封顶
THIN_LENGTH_CAP = 600
PAPER_FACTS_THIN_CHARS = 2000  # 论文调查门槛：原文拿不到且材料不足摘要级厚度才联网补

_OG_IMAGE_RE = re.compile(r'<meta[^>]+property="og:image"[^>]+content="([^"]+)"', re.I)

# ---- 论文原文精读（2026-07-05；2026-07-06 扩到速览）----
# 论文类选题在取材期抓 arXiv HTML 全文给 writer：专题精读（大上限、篇幅放宽），
# 速览也精读（小上限、篇幅仍短——摘要太薄读不出信息增量）。缓存按较大上限抓一次两用。
# 原文只落 data/paper_cache/ 文件（writer 写完即删，prune 兜底清扫），DB 不存全文。
# 注意：enrich 阶段另有一个窄版 _ARXIV_ID_RE（新式 id、OpenAlex 反查用），勿混用
_FULLTEXT_ARXIV_ID_RE = re.compile(
    r"arxiv\.org/(?:abs|html|pdf)/([0-9]{4}\.[0-9]{4,5}|[a-z-]+(?:\.[A-Z]{2})?/[0-9]{7})",
    re.I)
_REFS_TAIL_RE = re.compile(r"\n(?:References|REFERENCES|Bibliography)\s*\n")


def _arxiv_id(*urls) -> str | None:
    for u in urls:
        m = _FULLTEXT_ARXIV_ID_RE.search(u or "")
        if m:
            return m.group(1)
    return None


def _first_arxiv_item(rows):
    """选题里首个带 arXiv id 的论文条目 →(row, id)。期刊条目可能是抓不到原文的 DOI
    链接，同选题里的 arXiv 版不该被它挡住，故取首个"带 id"的。"""
    for r in rows:
        if r["kind"] == "paper":
            a = _arxiv_id(r["url"], r["url_canonical"])
            if a:
                return r, a
    return None, None


def _paper_cache_item(rows):
    """本选题精读缓存归属的条目（fetch 抓原文、writer 读/写完清缓存都按它，同一口径，
    共享条目不越界读删）：优先选题内自带 arXiv id 的论文条目；否则退到首个论文条目
    （顶刊 DOI，靠同题预印本兜底解析 arXiv id）。返回 row 或 None。"""
    target, _ = _first_arxiv_item(rows)
    if target is not None:
        return target
    return next((r for r in rows if r["kind"] == "paper"), None)


def _resolve_fulltext_arxiv_id(conn, item) -> str | None:
    """条目的 arXiv id：自带则直取；否则按标题在库里找**同题** arXiv 预印本兜底
    （顶刊 Nature/Science/JASA/AoS 是 DOI 论文抓不到原文，但同一篇常有 arXiv 预印本被
    独立采进库——精确同题=同一篇，无误配风险；短标题易撞不兜）。"""
    aid = _arxiv_id(item["url"], item["url_canonical"])
    if aid:
        return aid
    title = (item["title"] or "").strip()
    if len(title) < 12:
        return None
    for row in conn.execute(
            "SELECT url, url_canonical FROM raw_items"
            " WHERE title=? AND id!=? AND kind='paper'", (title, item["id"])):
        a = _arxiv_id(row["url"], row["url_canonical"])
        if a:
            return a
    return None


def _strip_references(text: str) -> str:
    """截掉参考文献尾巴——只认出现在正文后半段的 References 标题，防误伤前文提及。"""
    for m in reversed(list(_REFS_TAIL_RE.finditer(text))):
        if m.start() > len(text) * 0.5:
            return text[:m.start()]
    return text


def _fetch_arxiv_fulltext(client, arxiv_id: str, max_chars: int) -> str | None:
    """arXiv 官方 HTML 优先（2024 起 LaTeX 稿多数有），ar5iv 兜底；都无则放弃降级摘要。"""
    import trafilatura  # 懒加载
    for base in ("https://arxiv.org/html/", "https://ar5iv.labs.arxiv.org/html/"):
        try:
            resp = client.get(base + arxiv_id)
            if resp.status_code != 200:
                continue
            text = (trafilatura.extract(resp.text) or "").strip()
            text = _strip_references(text)[:max_chars]
            if len(text) >= 2000:   # 太短说明只抓到占位页/摘要页，不算成功
                return text
        except Exception:  # noqa: BLE001 —— 单篇抓取失败不阻塞出刊，writer 降级用摘要
            continue
    return None


def load_paper_fulltext(conf: AppConfig, rows) -> dict[int, str]:
    """读取选题条目已缓存的论文原文，{item_id: text}。"""
    out = {}
    for r in rows:
        p = conf.paper_cache_dir / f"{r['id']}.txt"
        if p.exists():
            out[r["id"]] = p.read_text(encoding="utf-8")
    return out


def discard_paper_fulltext(conf: AppConfig, item_ids) -> None:
    for iid in item_ids:
        (conf.paper_cache_dir / f"{iid}.txt").unlink(missing_ok=True)


def sweep_paper_cache(conf: AppConfig, days: int = 3) -> int:
    """prune 兜底：清掉滞留缓存（writer 中途失败的残留），按文件 mtime。"""
    if not conf.paper_cache_dir.is_dir():
        return 0
    cutoff = time.time() - days * 86400
    removed = 0
    for p in conf.paper_cache_dir.glob("*.txt"):
        if p.stat().st_mtime < cutoff:
            p.unlink(missing_ok=True)
            removed += 1
    return removed


# 顶刊池源分组（出刊扩窗/清扫豁免/瘦身豁免共用），实现挪到 config 供采集层复用
_pooled_source_groups = pooled_source_groups


def _window_clause(conf: AppConfig, include_pool: bool = True,
                   pool_groups: dict[int, list[str]] | None = None) -> tuple[str, list]:
    """出刊取窗：window_hours 定下限；kind=paper 另有沉淀期上限（settle=0 时无效果）。

    沉淀期语义：论文发布满 paper_settle_hours 才入刊——等 OpenAlex 收录（实测 ~2 天）
    与社区热度累积。未满沉淀期的论文保持 new，后续期次自然消费。

    顶刊池扩窗（include_pool，2026-07-05）：pool_days>0 源的条目在 N 天池窗内
    始终可入候选，且不受沉淀期约束（期刊见刊即"已沉淀"，收录数据已随采集带入）。
    主编清扫处用 include_pool=False + 源排除，池内落选候选跨期保留。
    """
    now = datetime.now(timezone.utc)
    pub_cutoff = (now - timedelta(hours=conf.window_hours)).isoformat(timespec="seconds")
    settle_cutoff = (now - timedelta(hours=conf.paper_settle_hours)).isoformat(timespec="seconds")
    fetch_cutoff = (now - timedelta(hours=36)).isoformat(timespec="seconds")
    branches = [("((published_at IS NOT NULL AND published_at >= ?"
                 "   AND (kind != 'paper' OR published_at <= ?))"
                 " OR (published_at IS NULL AND fetched_at >= ?))")]
    params: list = [pub_cutoff, settle_cutoff, fetch_cutoff]
    if include_pool:
        groups = _pooled_source_groups() if pool_groups is None else pool_groups
        for days, ids in sorted(groups.items()):
            pool_cutoff = (now - timedelta(days=days)).isoformat(timespec="seconds")
            ph = ",".join("?" * len(ids))
            branches.append(f"(source_id IN ({ph})"
                            f" AND (published_at >= ?"
                            f"      OR (published_at IS NULL AND fetched_at >= ?)))")
            params += [*ids, pool_cutoff, pool_cutoff]
    if len(branches) == 1:
        return branches[0], params
    return "(" + " OR ".join(branches) + ")", params


def _source_content_map() -> dict[str, str]:
    return {s.id: s.content for s in load_sources()}


def _depth(row, content_map: dict[str, str], conn=None) -> str:
    if row["extracted_text"]:
        return "全文"
    if content_map.get(row["source_id"]) == "fulltext":
        return "全文"
    # 论文在取材期会抓 arXiv 原文精读：自带 arXiv id 或库内有同题预印本的，预计能拿到全文
    # ——让主编按"全文档次"给篇幅/立专题，而非被源声明的摘要/标题档次误压（如 JMLR feed
    # 仅标题却必得全文精读）。仅编排期需要（传 conn），采集/粗筛期不判。
    if conn is not None and row["kind"] == "paper" and _resolve_fulltext_arxiv_id(conn, row):
        return "全文·精读"
    if len(row["summary"] or "") >= 400 or content_map.get(row["source_id"]) == "abstract":
        return "摘要"
    return "仅标题"


# ---------- Stage 0 信号增补（代码，非 agent） ----------

_ARXIV_ID_RE = re.compile(r"arxiv\.org/(?:abs|pdf)/(\d{4}\.\d{4,5})")
_OA_BATCH = 50                # OpenAlex OR 筛选一次最多 50 个值
_OA_INST_CAP = 40


def _openalex_get(client, path: str, params: dict, api_key: str) -> dict:
    from urllib.parse import urlencode
    q = dict(params)
    q["api_key"] = api_key
    resp = client.get(f"https://api.openalex.org/{path}?{urlencode(q)}")
    if resp.status_code != 200:
        raise RuntimeError(f"OpenAlex {path} HTTP {resp.status_code}")
    return json.loads(resp.content)


def parse_openalex_works(payload: dict) -> dict[str, dict]:
    """works 响应 → {doi小写: {cites, inst, author_ids}}。

    author_ids 取前两位 + 末位作者（资深作者通常在末位），控制第二轮查询量。
    """
    out: dict[str, dict] = {}
    for w in payload.get("results", []):
        doi = (w.get("doi") or "").lower().removeprefix("https://doi.org/")
        if not doi:
            continue
        auths = w.get("authorships") or []
        picked = auths[:2] + (auths[-1:] if len(auths) > 2 else [])
        author_ids = [aid for a in picked
                      if (aid := ((a.get("author") or {}).get("id") or "").rsplit("/", 1)[-1])]
        insts = (auths[0].get("institutions") if auths else None) or []
        out[doi] = {
            "cites": int(w.get("cited_by_count") or 0),
            "inst": (insts[0].get("display_name") or "")[:_OA_INST_CAP] if insts else "",
            "author_ids": author_ids,
        }
    return out


def parse_openalex_authors(payload: dict) -> dict[str, int]:
    """authors 响应 → {author_id: h_index}。"""
    return {a["id"].rsplit("/", 1)[-1]: int((a.get("summary_stats") or {}).get("h_index") or 0)
            for a in payload.get("results", []) if a.get("id")}


def stage_enrich(conn, conf: AppConfig, board: str) -> dict:
    """出刊窗口内 arXiv 条目的外部指标增补（OpenAlex 作者 h 指数 / 机构 / 被引）。

    信号只做加分参考不做门槛；查不到（约 1 天收录时滞）就没有信号，不标记、
    下次 enrich 自动重试。无 API key 或单批网络失败都不阻塞出刊。
    """
    api_key = load_secrets().get("OpenAlexAPI")
    if not api_key:
        return {"skipped": "缺 .secrets/.env 的 OpenAlexAPI"}

    clause, params = _window_clause(conf)
    rows = conn.execute(
        f"SELECT id, url, url_canonical, signals FROM raw_items"
        f" WHERE board=? AND status='new' AND {clause}", [board, *params]).fetchall()
    targets = []                                  # (item_id, arxiv_id, signals)
    for r in rows:
        sig = json.loads(r["signals"] or "{}")
        if "oa_at" in sig:                        # 已命中过，不重查
            continue
        # canonical 兜底：HF papers/期刊映射条目的 url 是落地页，arXiv 链接在 canonical
        m = (_ARXIV_ID_RE.search(r["url"] or "")
             or _ARXIV_ID_RE.search(r["url_canonical"] or ""))
        if m:
            targets.append((r["id"], m.group(1), sig))
    if not targets:
        return {"input": 0, "hit": 0, "miss": 0, "errors": 0}

    stats = {"input": len(targets), "hit": 0, "miss": 0, "errors": 0}
    now = utcnow_iso()
    with make_client() as client:
        for i in range(0, len(targets), _OA_BATCH):
            batch = targets[i:i + _OA_BATCH]
            try:
                works = parse_openalex_works(_openalex_get(client, "works", {
                    "filter": "doi:" + "|".join(f"10.48550/arXiv.{ax}" for _, ax, _ in batch),
                    "select": "doi,cited_by_count,authorships",
                    "per-page": str(_OA_BATCH)}, api_key))
                author_ids = sorted({a for w in works.values() for a in w["author_ids"]})
                hindex: dict[str, int] = {}
                for j in range(0, len(author_ids), _OA_BATCH):
                    hindex.update(parse_openalex_authors(_openalex_get(client, "authors", {
                        "filter": "ids.openalex:" + "|".join(author_ids[j:j + _OA_BATCH]),
                        "select": "id,summary_stats",
                        "per-page": str(_OA_BATCH)}, api_key)))
                    time.sleep(0.2)
            except Exception:  # noqa: BLE001 —— 增补失败不阻塞出刊
                stats["errors"] += 1
                continue
            for iid, ax, sig in batch:
                w = works.get(f"10.48550/arxiv.{ax}".lower())
                if not w:
                    stats["miss"] += 1            # 未收录：不写库，下次重试
                    continue
                sig["oa_at"] = now
                hs = [hindex.get(a, 0) for a in w["author_ids"]]
                if hs:
                    sig["oa_hindex"] = max(hs)
                if w["inst"]:
                    sig["oa_inst"] = w["inst"]
                if w["cites"]:
                    sig["oa_paper_cites"] = w["cites"]
                conn.execute("UPDATE raw_items SET signals=? WHERE id=?",
                             (json.dumps(sig, ensure_ascii=False), iid))
                stats["hit"] += 1
            conn.commit()
            time.sleep(0.2)
    return stats


# ---------- Stage 1 粗筛 ----------

def stage_screen(conn, conf: AppConfig, backend: LLMBackend, board: str,
                 profile: Profile, board_name: str) -> dict:
    clause, params = _window_clause(conf)
    rows = conn.execute(
        f"SELECT id, kind, title, summary, source_id, signals FROM raw_items"
        f" WHERE board=? AND status='new' AND {clause}"
        f" ORDER BY fetched_at DESC LIMIT ?",
        [board, *params, conf.screen_cap]).fetchall()
    if not rows:
        return {"input": 0, "screened": 0, "dropped": 0, "unscored": 0}

    pblock = profile_block(profile)
    stats = {"input": len(rows), "screened": 0, "dropped": 0, "unscored": 0}
    for i in range(0, len(rows), conf.screen_batch):
        batch = rows[i:i + conf.screen_batch]
        lines = [
            f'[{r["id"]}] {r["kind"]} | {r["title"][:100]} | '
            f'{(r["summary"] or "")[:150]} | {r["source_id"]} | {signals_str(r["signals"])}'
            for r in batch
        ]
        prompt = render_prompt("screen", board_name=board_name, profile_block=pblock,
                               count=len(batch), items_block="\n".join(lines))
        result = complete_json(backend, prompt, role="screen")
        scores: dict[int, int] = {}
        for s in result.get("scores") or []:   # 字段级容错：单条非法不打穿管线
            try:
                scores[int(s["id"])] = max(0, min(10, int(float(s["score"]))))
            except (KeyError, TypeError, ValueError):
                continue
        for r in batch:
            score = scores.get(r["id"])
            if score is None:
                stats["unscored"] += 1        # 保持 new，下次重筛
                continue
            signals = json.loads(r["signals"] or "{}")
            signals["screen_score"] = score
            status = "screened" if score >= conf.screen_min_score else "dropped"
            conn.execute("UPDATE raw_items SET signals=?, status=? WHERE id=?",
                         (json.dumps(signals, ensure_ascii=False), status, r["id"]))
            stats["screened" if status == "screened" else "dropped"] += 1
        conn.commit()
    return stats


# ---------- Stage 2 主编 ----------

def _normalize_thread_key(key: str) -> str:
    key = (key or "").strip().lower().replace(" ", "-")
    return _THREAD_KEY_RE.sub("", key)[:80] or "untitled"


# ---------- 兄弟版面（2026-11-13）：组内主编互相看到对方本期选题，同一事件只上一个版面 ----------

def _sibling_boards(conf: AppConfig, board: str) -> list[str]:
    out: list[str] = []
    for group in conf.editor_sibling_boards:
        if board in group:
            out += [b for b in group if b != board and b not in out]
    return out


def _sibling_title_key(title: str) -> str:
    """兄弟版面标题比对键：去标点空白、小写，保留中文（注意别和下方经典重读的
    _norm_title 混用——那个只留 ASCII，中文标题会归一成空串、空串彼此"相等"）。"""
    return re.sub(r"\W+", "", title or "").lower()


def _sibling_context(conn, conf: AppConfig, board: str,
                     issue_date: str) -> tuple[str, set[str], set[str], int]:
    """兄弟版面提示块 + 代码兜底用的身份集。

    批次顺序决定谁先选（艺术批 1 先于设计批 4；同批内按 publish_boards 顺序科技先于商业）：
    - 对方本期已有选题 → 列清单，明令同一事件不再选（换角度/换标题也算）；
    - 对方还没选 → 给对方定位（画像名+兴趣项），主线更贴合对方的事件留给对方——
      否则先选的一方会把对方的核心选题全抢走（科技/商业撞题几乎都是营收/IPO/融资类）。
    返回 (提示块, 对方 thread_key 集, 对方归一标题集, 对方选题数)；无兄弟版面返回空块。"""
    from rebas.config import load_profile   # 懒加载：只有配了兄弟版面才读对方画像
    sibs = _sibling_boards(conf, board)
    if not sibs:
        return "", set(), set(), 0
    blocks, keys, titles, seen = [], set(), set(), 0
    for sib in sibs:
        prof = load_profile(sib)
        rows = conn.execute(
            "SELECT thread_key, title, decision FROM topics"
            " WHERE issue_date=? AND board=? ORDER BY id", (issue_date, sib)).fetchall()
        if rows:
            seen += len(rows)
            keys.update(r["thread_key"] for r in rows)
            titles.update(k for k in (_sibling_title_key(r["title"]) for r in rows) if k)
            blocks.append(
                f"## 兄弟版面「{prof.name}」本期已定选题\n"
                "读者会同时读两个版面，同一事件只能出现在一个版面。下列事件对方已经选了——"
                "**不要再选同一事件**（换个角度、换个标题、只取其中一部分材料都算重复）；"
                "同一公司/同一领域里另外的独立事件照常可选。\n"
                + "\n".join(f"- [{r['decision']}] {r['thread_key']}: {r['title']}"
                            for r in rows))
        else:
            focus = "、".join(it.name for it in
                             sorted(prof.interests, key=lambda it: -it.weight))
            blocks.append(
                f"## 兄弟版面「{prof.name}」\n"
                "读者会同时读两个版面，同一事件只能出现在一个版面。对方本期还没选题，"
                "它会在你之后选、并避开你已选的事件——所以分工由你先把关：对方关注"
                f"「{focus}」，一个事件的主线若更贴合对方定位，留给对方、你不要选；"
                "主线落在本版定位上的才选。")
    return "\n\n".join(blocks) + "\n", keys, titles, seen


def stage_editor(conn, conf: AppConfig, backend: LLMBackend, board: str,
                 profile: Profile, board_name: str, issue_date: str,
                 refill: bool = False, allow_empty: bool = False) -> dict:
    """常规选题 + 板块栏目。栏目（经典鉴赏，classic_board 配置）在常规选题之后跑：
    不依赖候选池（淡日也出栏目）、自身幂等（本期已有即跳过）、失败不拖累常规选题
    （partial 批次与补充轮会自然重试）。

    经典论文精读（classic_paper_board 配置）是淡日供给机制，只在收尾批（refill=True）
    且常规选题定局后评估触发条件（零 feature），与每日必出的经典鉴赏节律不同。"""
    stats = _stage_editor_regular(conn, conf, backend, board, profile, board_name,
                                  issue_date, refill=refill, allow_empty=allow_empty)
    if board == conf.classic_board:
        try:
            stats = {**stats, **_nominate_classic(conn, conf, backend, board,
                                                  issue_date)}
        except Exception as e:  # noqa: BLE001 —— 栏目级隔离，常规选题成果不陪葬
            conn.rollback()
            stats = {**stats, "classic": f"失败（下一批自愈重试）: {type(e).__name__}: {e}"}
    if board == conf.classic_design_board:
        try:
            stats = {**stats, **_nominate_classic(
                conn, conf, backend, board, issue_date,
                source_id="classic-design", template="editor_classic_design",
                day_rule=_classic_design_day_rule(issue_date),
                stat_key="classic_design")}
        except Exception as e:  # noqa: BLE001 —— 栏目级隔离，常规选题成果不陪葬
            conn.rollback()
            stats = {**stats,
                     "classic_design": f"失败（下一批自愈重试）: {type(e).__name__}: {e}"}
    if board == conf.classic_paper_board and refill:
        try:
            stats = {**stats, **_nominate_classic_paper(conn, conf, backend, board,
                                                        profile, issue_date)}
        except Exception as e:  # noqa: BLE001 —— 栏目级隔离，常规选题成果不陪葬
            conn.rollback()
            stats = {**stats,
                     "classic_paper": f"失败（下一批自愈重试）: {type(e).__name__}: {e}"}
    return stats


def _stage_editor_regular(conn, conf: AppConfig, backend: LLMBackend, board: str,
                          profile: Profile, board_name: str, issue_date: str,
                          refill: bool = False, allow_empty: bool = False) -> dict:
    """常规轮：板块无选题时做当日选题。补充轮（refill=True，收尾批用）：
    板块已有选题但少于 refill_min_topics 时，用白天新采集的候选补选不重复的新选题——
    给凌晨备刊时候选太薄的板块一个当日翻盘机会；选题已足则不动。
    allow_empty（收尾批=非部分模式）：主编明确全拒候选时接受板块轮空，不抛错。"""
    existing = conn.execute(
        "SELECT thread_key, title, decision, slot FROM topics"
        " WHERE issue_date=? AND board=? ORDER BY id", (issue_date, board)).fetchall()
    if existing:
        if not refill:
            return {"skipped": "topics 已存在"}
        if not conf.refill_min_topics or len(existing) >= conf.refill_min_topics:
            return {"skipped": f"补充轮：已有 {len(existing)} 题，选题充足不补"}
    supplement = bool(existing)

    clause, params = _window_clause(conf)
    rows = conn.execute(
        f"SELECT id, kind, title, summary, source_id, signals, extracted_text,"
        f" url, url_canonical"
        f" FROM raw_items WHERE board=? AND status='screened' AND {clause}"
        f" ORDER BY CAST(json_extract(signals,'$.screen_score') AS INTEGER) DESC,"
        f"          fetched_at DESC"    # 同分新鲜优先：防顶刊池陈货挤占 editor_top 坑位
        f" LIMIT ?", [board, *params, conf.editor_top]).fetchall()
    if not rows:
        return {"skipped": "无入围候选"}

    content_map = _source_content_map()
    candidate_ids = {r["id"] for r in rows}
    lines = []
    for r in rows:
        score = json.loads(r["signals"] or "{}").get("screen_score", "?")
        lines.append(
            f'[{r["id"]}] 粗筛{score}分 {_depth(r, content_map, conn)} {r["kind"]} | '
            f'{r["title"][:110]} | {(r["summary"] or "")[:200]} | '
            f'{r["source_id"]} | {signals_str(r["signals"])}')

    recent = conn.execute(
        "SELECT DISTINCT thread_key, title FROM topics"
        " WHERE board=? AND issue_date >= date(?, '-7 day') AND issue_date < ?",
        (board, issue_date, issue_date)).fetchall()
    recent_block = "\n".join(f"- {r['thread_key']}: {r['title']}" for r in recent) \
        or "（空——近 7 天无出刊记录）"

    if supplement:
        existing_block = (
            "本轮是【补充轮】：本期该板块已定稿下列选题（可能已成文），白天新采集的候选"
            "补进来了。你只负责挑出与已有事件线**不重复**的新增选题；饱和度自己判断——"
            "没有值得补的就返回空 topics，绝不为凑数硬选。已有头条时不要再给 headline。\n"
            + "\n".join(f"- [{r['decision']}] {r['thread_key']}: {r['title']}"
                        for r in existing))
    else:
        existing_block = "（本期该板块尚无选题——常规选题轮）"

    sibling_block, sib_keys, sib_titles, sib_seen = _sibling_context(
        conn, conf, board, issue_date)
    prompt = render_prompt(
        "editor", board_name=board_name, issue_date=issue_date, count=len(lines),
        profile_block=profile_block(profile), feature_cap=conf.feature_cap,
        existing_block=existing_block, sibling_block=sibling_block,
        recent_threads_block=recent_block, items_block="\n".join(lines))
    result = complete_json(backend, prompt, role="editor")

    now = utcnow_iso()
    feat_total = sum(1 for r in existing if r["decision"] == "feature")
    has_headline = any(r["slot"] == "headline" for r in existing)
    new_feat = new_brief = sib_dropped = 0
    selected_ids: set[int] = set()
    for t in result.get("topics") or []:
        if not isinstance(t, dict):        # 字段级容错：单条非法跳过
            continue
        item_ids = [i for i in (t.get("item_ids") or []) if i in candidate_ids]
        if not item_ids:
            continue
        decision = t.get("decision")
        if decision not in ("feature", "brief"):
            continue
        # 兄弟版面代码兜底：与对方本期选题 thread_key 或标题完全相同 → 丢（提示词管近似，
        # 这里只拦确定的重复，防误杀；流水别墅/LVMH 教训：去重不能只有提示词一层）
        if (_normalize_thread_key(t.get("thread_key") or "") in sib_keys
                or _sibling_title_key(t.get("title") or "") in sib_titles):
            sib_dropped += 1
            continue
        if decision == "feature":
            if feat_total >= conf.feature_cap:
                decision = "brief"      # 超配额的降为速览（补充轮连同已有专题一起计数）
            else:
                feat_total += 1
        slot = t.get("slot") if decision == "feature" else None
        if slot == "headline" and has_headline:
            slot = "regular"            # 补充轮不夺已有头条
        cur = conn.execute(
            "INSERT OR IGNORE INTO topics (issue_date, board, title, thread_key,"
            " item_ids, decision, slot, target_length, update_of_thread,"
            " reason, score, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (issue_date, board, (t.get("title") or "")[:200],
             _normalize_thread_key(t.get("thread_key") or ""),
             json.dumps(item_ids), decision, slot,
             t.get("target_length") if decision == "feature" else None,
             t.get("update_of_thread"), (t.get("reason") or "")[:300], None, now))
        if cur.rowcount == 0:              # 撞 (issue_date,board,thread_key) 唯一索引
            if decision == "feature":
                feat_total -= 1
            continue
        if decision == "feature":
            new_feat += 1
            if slot == "headline":
                has_headline = True
        else:
            new_brief += 1
        selected_ids.update(item_ids)

    features, briefs = new_feat, new_brief
    if features + briefs == 0:
        conn.rollback()
        if supplement:
            # 补充轮零新增是合法结论（没有值得补的）：不消费候选（screened 留给明天），
            # 不算失败
            return {"refill": "无值得补充的新选题",
                    "notes": (result.get("notes") or "")[:120]}
        # 常规轮空产出（合法 JSON 但零有效选题）：不消费候选、不推进状态。
        # 收尾批（allow_empty）里模型**明确**判定无可成题（topics 为空，或全被兄弟版面
        # 兜底丢掉）= 当期板块轮空，与"无入围候选"同口径，不拖住整期——2026-11-29 感恩节
        # 周末量化仅 3 条候选（链接汇编+产品行情页）被主编全拒，按旧逻辑整期卡 pending。
        # 部分批（批 1~3）仍抛错让后续批次带着新候选重试；条目非法被滤空属模型故障，
        # 任何批次都抛错（防静默空板+毁池）。
        returned = sum(1 for t in result.get("topics") or [] if isinstance(t, dict))
        if allow_empty and returned == sib_dropped:
            return {"empty": "主编判定本期无可成题候选，板块轮空",
                    "candidates": len(rows),
                    "notes": (result.get("notes") or "")[:120]}
        raise RuntimeError(
            f"editor 零有效选题（notes: {(result.get('notes') or '')[:80]}）")

    conn.execute(
        f"UPDATE raw_items SET status='selected'"
        f" WHERE id IN ({','.join('?' * len(selected_ids))})", list(selected_ids))
    # 落选清扫：顶刊池源豁免（池内候选跨期保留，随池窗自然过期）
    clause2, params2 = _window_clause(conf, include_pool=False)
    pooled_ids = [sid for ids in _pooled_source_groups().values() for sid in ids]
    pool_excl = (f" AND source_id NOT IN ({','.join('?' * len(pooled_ids))})"
                 if pooled_ids else "")
    conn.execute(
        f"UPDATE raw_items SET status='dropped'"
        f" WHERE board=? AND status='screened' AND {clause2}{pool_excl}",
        [board, *params2, *pooled_ids])
    # layout 按板块合并（此前整体覆写，只有最后一个板块的 notes 存活）
    row = conn.execute("SELECT layout FROM issues WHERE issue_date=?",
                       (issue_date,)).fetchone()
    layout = json.loads(row["layout"] or "{}") if row else {}
    layout.setdefault("notes", {})
    if not isinstance(layout["notes"], dict):   # 兼容旧格式（字符串）
        layout["notes"] = {"_legacy": layout["notes"]}
    note = result.get("notes") or ""
    if supplement and layout["notes"].get(board):
        note = f"{layout['notes'][board]} ｜ 补充轮：{note}"
    layout["notes"][board] = note
    conn.execute(
        "UPDATE issues SET layout=?, updated_at=? WHERE issue_date=?",
        (json.dumps(layout, ensure_ascii=False), now, issue_date))
    conn.commit()
    stats = {"features": features, "briefs": briefs,
             "notes": (result.get("notes") or "")[:120]}
    if supplement:
        stats["refill"] = f"补充 {features} 专题 {briefs} 速览"
    if sibling_block:
        stats["sibling_topics"] = sib_seen          # 选题时看到的兄弟版面选题数（0=先选方）
        if sib_dropped:
            stats["sibling_dup_dropped"] = sib_dropped
    return stats


# ---------- Stage 2.5 经典鉴赏栏目（2026-07-07，主编提名 + 图片闸门） ----------

CLASSIC_ATTEMPTS = 5             # 提名重试上限：每次退回（30 天内重复/拿不到图）换一件。
                                 # 纯规则防重复后提名是"盲提"（提示词不喂已登清单，
                                 # 2026-09-02 二轮用户定），撞窗概率升高，上限给足
# 栏目合成条目的虚拟源（不是采集候选）：force-stage 回拨/重置时不放回正常选题流
CLASSIC_SOURCE_IDS = ("classic-art", "classic-design", "classic-paper")
CLASSIC_GALLERY_SOURCE_IDS = ("classic-art", "classic-design")  # 鉴赏两栏目共享作品池：
                                 # 建筑/标志性设计物两边都可能提名，防重复跨栏目合并计算
# 防重复滑窗天数走配置 classic_dedupe_days（2026-09-02 配置化：纯规则比对无提示词
# 成本，窗口可放长；admin 可调）——窗口内规则硬挡，更早允许再登
CLASSIC_IMG_MIN_BYTES = 10_000   # 名作配图最低体量（过滤图标/占位图）
CLASSIC_TARGET_LENGTH = 1800    # 导览员语域要展开讲艺术史与文化脉络（2026-08-05）
_WEEKDAY_CN = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def _classic_day_rule(issue_date: str) -> str:
    from datetime import date as date_cls
    y, m, d = map(int, issue_date.split("-"))
    wd = date_cls(y, m, d).weekday()
    mode = "油画日（必须是油画作品）" if wd < 5 else "自由日（任何门类）"
    return f"今天是 {issue_date}（{_WEEKDAY_CN[wd]}）→ **{mode}**"


# 设计版经典鉴赏的门类轮换（2026-08-05）：防选品扎堆单一门类，周末自由
_CLASSIC_DESIGN_ROTATION = (
    "产品与工业设计日（器物、家电、电子产品、工具）",
    "建筑与空间日（建筑、室内、景观）",
    "平面设计日（海报、标志、字体、版式、信息设计）",
    "家具与灯具日",
    "交通工具与装备日（汽车、飞机、船、相机、器械）",
    "自由日（任何设计门类：时装、包装、交互、游戏、展陈……前五日门类也行）",
    "自由日（任何设计门类：时装、包装、交互、游戏、展陈……前五日门类也行）",
)


def _classic_design_day_rule(issue_date: str) -> str:
    from datetime import date as date_cls
    y, m, d = map(int, issue_date.split("-"))
    wd = date_cls(y, m, d).weekday()
    return (f"今天是 {issue_date}（{_WEEKDAY_CN[wd]}）→ "
            f"**{_CLASSIC_DESIGN_ROTATION[wd]}**")


def _validate_classic_image(client, url: str) -> bool:
    """图片闸门：真实下载验证（Content-Type 是图、体量在栏目要求区间）。"""
    if not (url or "").startswith(("http://", "https://")):
        return False
    try:
        resp = client.get(url)
        ctype = (resp.headers.get("Content-Type")
                 or resp.headers.get("content-type") or "")
        return (resp.status_code == 200
                and ctype.split(";")[0].strip().lower() in _IMAGE_EXT
                and CLASSIC_IMG_MIN_BYTES <= len(resp.content) <= IMAGE_MAX_BYTES)
    except Exception:  # noqa: BLE001 —— 验证失败按"拿不到图"处理
        return False


def _wiki_resolve(client, wiki_title: str) -> tuple[str | None, str | None]:
    """一次 Wikipedia API 调用拿两样：重定向解析后的**规范条目名** + 主图直链
    （1600px 缩略，upload.wikimedia.org 可外链）。

    规范名是防重复的身份锚点：同一件作品换别名/重定向名提名（"Fallingwater
    (Kaufmann Residence)" → "Fallingwater"），解析后现原形——这是清单/字符串
    比对时代的头号漏判来源。API 失败时规范名退回原名（raw URL 比对仍然生效）。"""
    if not wiki_title:
        return None, None
    try:
        api = ("https://en.wikipedia.org/w/api.php?action=query&format=json"
               "&prop=pageimages&piprop=thumbnail&pithumbsize=1600&redirects=1"
               "&titles=" + urllib.parse.quote(wiki_title))
        data = json.loads(client.get(api).content)
        for page in (data.get("query") or {}).get("pages", {}).values():
            return (page.get("title") or wiki_title,
                    (page.get("thumbnail") or {}).get("source"))
    except Exception:  # noqa: BLE001 —— API 失败：图走主编直链兜底
        pass
    return wiki_title, None


_CLASSIC_NAME_STRIP_RE = re.compile(
    r"[\s《》〈〉“”\"'’‘·•\-—–_:：,，.。!！?？()（）\[\]]+")


def _classic_name_key(s: str) -> str:
    """作品名归一键：去空白/书名号/引号/连字符等再小写——身份比对用**精确相等**
    （不做包含匹配，防"大卫"误伤"大卫之星"这类短名撞长名）。"""
    return _CLASSIC_NAME_STRIP_RE.sub("", s or "").lower()


def _classic_recent_identity(conn, issue_date: str, days: int,
                             reset_dates: dict | None = None) -> dict:
    """近 days 天（conf.classic_dedupe_days）两鉴赏栏目登刊作品的身份集
    （防重复规则的比对基准）。

    reset_dates（conf.classic_reset_dates，{board: date}）=栏目系列重置：该板块
    早于重置日的栏目选题不计入身份集——已鉴赏历史"清零"、允许重做旧选题（2026-09-03
    艺术版首用：新故事化写法重做旧内容）。按 topic 的 board 判定，所以另一栏目
    引用过同一作品的近期选题（设计版的流水别墅）不受重置影响照常挡。

    display 键=同源的展示清单 [(条目标题, 最近登刊日)]（2026-09-03 回归，用户定）：
    喂给提名模板做**导流**——盲提撞窗每次退回都烧一次带搜索的调用，清单省掉试错；
    规则仍是唯一保证层。同一份过滤结果出两样产物，清单与规则永不脱节（含重置语义）。

    以 topics 为准（登过刊才算）、跨栏目合并、无上界日期（同日跨栏目：艺术批次
    先于设计批次跑，当期艺术提名也要挡）——2026-08 Fallingwater 实况教训：旧清单
    按 source_id 分栏目查，url_canonical 合并让条目归属首提栏目，另一栏目永远
    看不见，遂每逢建筑日重登。三路身份：
    - urls：条目 url_canonical（首提时已存规范维基名构成的 URL）；
    - names：条目标题"作品 — 作者（年代）"的作品段按括号拆片归一（中英名都收）；
    - threads：栏目选题的 thread_key（同一作品的 slug 高度稳定——五次重登的
      thread_key 一字不差）。"""
    urls: set[str] = set()
    names: set[str] = set()
    threads: set[str] = set()
    reset_dates = reset_dates or {}
    date_rows = conn.execute(
        "SELECT board, issue_date, thread_key, item_ids FROM topics"
        " WHERE thread_key LIKE 'classic-%' AND issue_date >= date(?, ?)",
        (issue_date, f"-{days} day")).fetchall()
    date_by_iid: dict[int, str] = {}
    for t in date_rows:
        if t["issue_date"] < reset_dates.get(t["board"], ""):
            continue               # 重置日前的本板块栏目历史不计入
        threads.add(t["thread_key"])
        try:
            for i in json.loads(t["item_ids"] or "[]"):
                if isinstance(i, int):
                    date_by_iid[i] = max(t["issue_date"], date_by_iid.get(i, ""))
        except ValueError:
            continue
    display: list[tuple[str, str]] = []
    if date_by_iid:
        for r in conn.execute(
                f"SELECT id, title, url_canonical FROM raw_items"
                f" WHERE id IN ({','.join('?' * len(date_by_iid))}) AND source_id IN"
                f" ({','.join('?' * len(CLASSIC_GALLERY_SOURCE_IDS))})",
                (*date_by_iid, *CLASSIC_GALLERY_SOURCE_IDS)):
            urls.add(r["url_canonical"])
            display.append((r["title"], date_by_iid[r["id"]]))
            artwork_part = r["title"].split(" — ")[0]
            for frag in re.split(r"[（）()《》]", artwork_part):
                key = _classic_name_key(frag)
                if len(key) >= 2:
                    names.add(key)
    display.sort(key=lambda x: x[1], reverse=True)
    return {"urls": urls, "names": names, "threads": threads, "display": display}


def _classic_wiki_url(title: str) -> str:
    return ("https://en.wikipedia.org/wiki/"
            + urllib.parse.quote(title.replace(" ", "_")))


def _nominate_classic(conn, conf: AppConfig, backend: LLMBackend, board: str,
                      issue_date: str, *, source_id: str = "classic-art",
                      template: str = "editor_classic",
                      day_rule: str | None = None,
                      stat_key: str = "classic") -> dict:
    """《经典鉴赏》：策展主编（联网）提名一件经典作品。缺省=艺术版（周一至五
    油画/周末自由）；设计版（2026-08-05）复用同一闸门与建题机制，仅换提名模板
    （editor_classic_design，门类按星期轮换）、虚拟源（classic-design）与统计键。

    图片闸门：直图通道（Wikipedia 主图 API）→ 主编自带直链兜底，两条都验证
    真实可下载；拿不到图 = 换一件重提（最多 CLASSIC_ATTEMPTS 次），与经典论文
    "代码验证可抓才成题"同构。成题产物 = 合成条目（url 指向 Wikipedia 条目，
    取材阶段自然抓正文当供稿材料、收页内图库；图直链进 image_urls 供撰写期审选）
    + feature 选题（thread_key 前缀 classic-，前端识别为栏目）。

    防重复（2026-09-02 二轮，用户定：不喂清单，纯规则严格化）：滑窗身份集
    （_classic_recent_identity，窗长 conf.classic_dedupe_days 缺省 180 天——纯规则
    比对无提示词成本，窗口放长到半年级；两栏目合并）× 四条规则顺序比对——①作品名归一键
    ②thread_key ③原始 wiki URL ④重定向解析后的规范 wiki URL（_wiki_resolve，
    堵"换条目名/别名提同一作品"的漏判）。命中即退回重提（retry_block 括注原因），
    窗口外允许再登。清单与规则双层分工（2026-09-03 定稿）：**清单=导流层**（与
    身份集同源同窗含重置语义，喂给模板省掉盲提撞窗的试错调用）、**规则=保证层**
    （Fallingwater 五连登证明约束必须在代码层——清单只省 token 不当约束用）。

    幂等：本期该板块已有 classic- 选题即跳过；背调照常补作品来历与细节
    （艺术板块=纯背景故事模式），材料薄时自动触发联网调查。"""
    if conn.execute(
            "SELECT 1 FROM topics WHERE issue_date=? AND board=?"
            " AND thread_key LIKE 'classic-%'", (issue_date, board)).fetchone():
        return {stat_key: "已有栏目选题"}
    ident = _classic_recent_identity(conn, issue_date, conf.classic_dedupe_days,
                                     conf.classic_reset_dates)
    dup_msg = f"（近 {conf.classic_dedupe_days} 天内已鉴赏过，含另一栏目）"
    # 清单回归（2026-09-03，用户定）：与规则同源同窗（含重置语义）的展示清单喂给
    # 主编做导流——省掉盲提撞窗的试错调用；规则仍是唯一保证层，清单只是省 token
    done_block = "\n".join(f"- {t}（{d}）" for t, d in ident["display"]) \
        or "（滑窗内无已鉴赏作品）"

    rejected: list[str] = []
    with make_client() as client:
        for _ in range(CLASSIC_ATTEMPTS):
            retry_block = ""
            if rejected:
                retry_block = ("**注意：下列作品本轮提名已被退回（原因见括注），"
                               "请换别的作品**（换作品，不是换图链、换译名或换"
                               "维基条目名——同一件作品怎么提都会被认出来退回）："
                               + "、".join(rejected))
            prompt = render_prompt(
                template, day_rule=day_rule or _classic_day_rule(issue_date),
                done_block=done_block, retry_block=retry_block)
            result = complete_json(backend, prompt, role="classic")
            artwork = str(result.get("artwork") or "").strip()
            artist = str(result.get("artist") or "").strip()
            wiki_title = str(result.get("wiki_title") or "").strip()
            own_img = str(result.get("image_url") or "").strip()
            if not artwork or not (wiki_title or own_img):
                rejected.append(artwork or "（字段不全的提名）")
                continue
            key = _normalize_thread_key(
                str(result.get("thread_key") or f"classic-{wiki_title or artwork}"))
            if not key.startswith("classic-"):
                key = ("classic-" + key)[:80]

            # ——30 天防重复规则（2026-09-02 二轮）。免网络的三条先比：
            # ①作品名归一键（中英名都在身份集里）②thread_key（同一作品的 slug
            # 高度稳定）③原始 wiki URL——命中即退回，连图都不用抓
            if (_classic_name_key(artwork) in ident["names"]
                    or _classic_name_key(wiki_title) in ident["names"]
                    or key in ident["threads"]
                    or (wiki_title and canonicalize_url(
                        _classic_wiki_url(wiki_title)) in ident["urls"])):
                rejected.append(f"{artwork}{dup_msg}")
                continue

            # ④规范名比对：redirects=1 解析出规范条目名（顺带拿主图，一次调用）
            # ——换别名/重定向名提同一件作品在这里现原形
            canonical, wiki_img = (_wiki_resolve(client, wiki_title)
                                   if wiki_title else (None, None))
            page_url = _classic_wiki_url(canonical or wiki_title) if wiki_title else ""
            if page_url and (canonicalize_url(page_url) in ident["urls"]
                             or _classic_name_key(canonical or "") in ident["names"]):
                rejected.append(f"{artwork}{dup_msg}")
                continue

            images: list[str] = []
            for cand in (wiki_img, own_img):
                if cand and cand not in images \
                        and _validate_classic_image(client, cand):
                    images.append(cand)
            if not images:
                rejected.append(f"{artwork}（{artist}）（拿不到可用图）")
                continue

            page_url = page_url or images[0]
            item = RawItem(
                source_id=source_id, board=board, kind="article",
                url=page_url, url_canonical=canonicalize_url(page_url),
                title=f"{artwork} — {artist}（{result.get('year') or '年代不详'}）",
                summary=str(result.get("reason") or "")[:500] or None,
                content_hash=content_hash(f"{artwork}{artist}"),
                image_url=images[0], image_urls=images)
            db.insert_item(conn, item)
            row = conn.execute("SELECT id FROM raw_items WHERE url_canonical=?",
                               (item.url_canonical,)).fetchone()
            conn.execute("UPDATE raw_items SET status='selected' WHERE id=?",
                         (row["id"],))
            cur = conn.execute(
                "INSERT OR IGNORE INTO topics (issue_date, board, title, thread_key,"
                " item_ids, decision, slot, target_length,"
                " update_of_thread, reason, score, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (issue_date, board, (str(result.get("title") or "").strip()
                                     or artwork)[:200], key,
                 json.dumps([row["id"]]), "feature", "regular",
                 CLASSIC_TARGET_LENGTH, None,
                 ("【经典鉴赏栏目】" + str(result.get("reason") or ""))[:300],
                 None, utcnow_iso()))
            conn.commit()
            if cur.rowcount == 0:
                return {stat_key: f"撞事件线唯一索引，本期跳过（{key}）"}
            return {stat_key: f"{artwork}（{artist}），图 {len(images)} 张"}
    return {stat_key: f"放弃：{CLASSIC_ATTEMPTS} 次提名均拿不到可用图"
                      f"（{'、'.join(rejected)}）"}


# ---------- Stage 2.6 经典论文精读栏目（2026-07-09，淡日供给：提名 + 原文闸门） ----------
# 与经典鉴赏同构：主编（classic 角色，联网）从自身知识提名 → 代码闸门验证 → 换一篇重试。
# 闸门是双重的：arXiv API 题录核对（防"ID 合法但指向别的论文"——比抓不到更危险，writer
# 会精读错误原文）+ 真实抓到全文（走 _fetch_arxiv_fulltext，成功即落 paper_cache，
# fetch 阶段按缓存存在自动跳过，不双抓）。writer 防幻觉铁律不动：成题前提是原文到手。

CLASSIC_PAPER_ATTEMPTS = 3
CLASSIC_PAPER_TARGET_LENGTH = 1800
_BARE_ARXIV_ID_RE = re.compile(
    r"^([0-9]{4}\.[0-9]{4,5}|[a-z-]+(?:\.[A-Z]{2})?/[0-9]{7})(v[0-9]+)?$")


def _norm_title(t: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (t or "").lower())


def _titles_match(a: str, b: str) -> bool:
    """提名题名 vs arXiv 官方题名：归一化后互为子串即认（容副题/标点差异）。"""
    na, nb = _norm_title(a), _norm_title(b)
    return bool(na) and bool(nb) and (na in nb or nb in na)


def _arxiv_api_meta(client, arxiv_id: str) -> dict | None:
    """arXiv 官方 API 取题录（题名/作者/摘要/日期）——提名核对与合成条目的权威元数据。"""
    import feedparser  # 懒加载（collect 层同款依赖）
    try:
        payload = client.get(
            "https://export.arxiv.org/api/query?id_list=" + arxiv_id).content
        entries = feedparser.parse(payload).entries
        if not entries:
            return None
        e = entries[0]
        title = re.sub(r"\s+", " ", e.get("title") or "").strip()
        # 无效 ID 时 API 返回题为 Error 的占位条目
        if not title or title.lower() == "error":
            return None
        return {
            "title": title,
            "authors": ", ".join(a.get("name", "")
                                 for a in (e.get("authors") or [])[:3]),
            "summary": re.sub(r"\s+", " ",
                              strip_html(e.get("summary") or "")).strip(),
            "published": (e.get("published") or "")[:10],
        }
    except Exception:  # noqa: BLE001 —— API 失败按"核对不上"处理，换一篇
        return None


def _openalex_classic_cites(client, title: str) -> int | None:
    """经典论文被引数（锦上添花，拿不到不阻塞）：合成条目在 enrich 之后才出生，
    错过批量通道，这里单查一次。按题名检索、被引降序取首条——经典论文的正主
    就是同题最高被引；arXiv DataCite DOI 不可靠（OpenAlex 未索引，实测 404）。
    题名核对不上（同名歧义）宁可不显示。"""
    api_key = load_secrets().get("OpenAlexAPI")
    if not api_key:
        return None
    try:
        data = _openalex_get(client, "works", {
            "filter": f"title.search:{title}", "sort": "cited_by_count:desc",
            "per-page": "1", "select": "title,cited_by_count"}, api_key)
        top = (data.get("results") or [{}])[0]
        if not _titles_match(title, top.get("title") or ""):
            return None
        return int(top.get("cited_by_count") or 0) or None
    except Exception:  # noqa: BLE001
        return None


def _nominate_classic_paper(conn, conf: AppConfig, backend: LLMBackend, board: str,
                            profile: Profile, issue_date: str) -> dict:
    """《经典重读》：淡日（收尾批常规选题定局后该板块零 feature）提名一篇突破性
    经典论文做全文精读。成题产物 = 合成条目（source_id=classic-paper，题录取自
    arXiv API，摘要当供稿材料，全文直接落 paper_cache）+ feature 选题
    （thread_key=classic-{arxiv_id}，无头条时即当日头条——淡日头条即经典重读）。

    幂等：本期该板块已有 classic- 选题即跳过。跨期去重双保险：已精读清单注入
    提示词 + thread_key 全库硬查（撞上按无效提名换一篇）。背调/核查照常跑
    （概念解释 + 背景审核），writer 走论文精读线。"""
    if conn.execute(
            "SELECT 1 FROM topics WHERE issue_date=? AND board=?"
            " AND thread_key LIKE 'classic-%'", (issue_date, board)).fetchone():
        return {"classic_paper": "已有栏目选题"}
    if conn.execute(
            "SELECT 1 FROM topics WHERE issue_date=? AND board=?"
            " AND decision='feature' LIMIT 1", (issue_date, board)).fetchone():
        return {"classic_paper": "非淡日（已有专题）——栏目不触发"}

    done = [r["title"] for r in conn.execute(
        "SELECT title FROM raw_items WHERE source_id='classic-paper'"
        " ORDER BY id DESC LIMIT 300")]
    done_block = "\n".join(f"- {t}" for t in done) or "（栏目首期，还没有已精读论文）"
    fetch_cap = max(conf.paper_fulltext_max_chars, conf.paper_brief_fulltext_max_chars)

    rejected: list[str] = []
    with make_client() as client:
        for _ in range(CLASSIC_PAPER_ATTEMPTS):
            retry_block = ""
            if rejected:
                retry_block = ("**注意：下列论文刚提名过但不可用（ID 核对不上/arXiv"
                               " 拿不到全文/已精读过），请换一篇论文**："
                               + "、".join(rejected))
            prompt = render_prompt(
                "editor_classic_paper", profile_block=profile_block(profile),
                done_block=done_block, retry_block=retry_block)
            result = complete_json(backend, prompt, role="classic")
            paper = str(result.get("paper") or "").strip()
            raw_id = (str(result.get("arxiv_id") or "").strip()
                      .removeprefix("arXiv:").removeprefix("arxiv:"))
            m = _BARE_ARXIV_ID_RE.match(raw_id)
            if not paper or not m:
                rejected.append(paper or "（字段不全的提名）")
                continue
            aid = m.group(1)                       # 去版本号：缓存与 URL 都按裸 id
            key = _normalize_thread_key("classic-" + aid.replace(".", "-")
                                        .replace("/", "-"))
            if conn.execute("SELECT 1 FROM topics WHERE thread_key=? LIMIT 1",
                            (key,)).fetchone():
                rejected.append(f"{paper}（已精读过）")
                continue
            meta = _arxiv_api_meta(client, aid)
            if not meta or not _titles_match(paper, meta["title"]):
                rejected.append(f"{paper}（arXiv:{aid} 题录核对不上）")
                continue
            text = _fetch_arxiv_fulltext(client, aid, fetch_cap)
            if not text:
                rejected.append(f"{paper}（arXiv:{aid} 拿不到全文）")
                continue

            url = f"https://arxiv.org/abs/{aid}"
            cites = _openalex_classic_cites(client, meta["title"])
            item = RawItem(
                source_id="classic-paper", board=board, kind="paper",
                url=url, url_canonical=canonicalize_url(url),
                title=meta["title"], author=meta["authors"] or None,
                published_at=meta["published"] or None,
                summary=meta["summary"][:2000] or None,
                content_hash=content_hash(meta["title"]),
                signals={"oa_paper_cites": cites} if cites else None)
            db.insert_item(conn, item)
            row = conn.execute("SELECT id FROM raw_items WHERE url_canonical=?",
                               (item.url_canonical,)).fetchone()
            conn.execute("UPDATE raw_items SET status='selected' WHERE id=?",
                         (row["id"],))
            conf.paper_cache_dir.mkdir(parents=True, exist_ok=True)
            (conf.paper_cache_dir / f"{row['id']}.txt").write_text(
                text, encoding="utf-8")

            has_headline = conn.execute(
                "SELECT 1 FROM topics WHERE issue_date=? AND board=?"
                " AND slot='headline' LIMIT 1", (issue_date, board)).fetchone()
            cur = conn.execute(
                "INSERT OR IGNORE INTO topics (issue_date, board, title, thread_key,"
                " item_ids, decision, slot, target_length,"
                " update_of_thread, reason, score, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (issue_date, board, (str(result.get("title") or "").strip()
                                     or meta["title"])[:200], key,
                 json.dumps([row["id"]]), "feature",
                 "regular" if has_headline else "headline",
                 CLASSIC_PAPER_TARGET_LENGTH, None,
                 ("【经典重读栏目】" + str(result.get("reason") or ""))[:300],
                 None, utcnow_iso()))
            conn.commit()
            if cur.rowcount == 0:
                return {"classic_paper": f"撞事件线唯一索引，本期跳过（{key}）"}
            return {"classic_paper": f"{meta['title'][:60]}（arXiv:{aid}）"
                                     + (f"，被引 {cites:,}" if cites else "")}
    return {"classic_paper": f"放弃：{CLASSIC_PAPER_ATTEMPTS} 次提名均不可用"
                             f"（{'、'.join(rejected)}）"}


# ---------- Stage 3 取材（代码，非 agent） ----------

def stage_fetch(conn, conf: AppConfig, board: str, issue_date: str) -> dict:
    # 全部入选选题（专题+速览）都取材：材料已足够的条目会被跳过，速览基本零成本
    topics = conn.execute(
        "SELECT id, item_ids FROM topics WHERE issue_date=? AND board=?",
        (issue_date, board)).fetchall()
    item_ids = sorted({i for t in topics for i in json.loads(t["item_ids"])})
    if not item_ids:
        return {"fetched": 0, "skipped": 0, "failed": 0}

    import trafilatura  # 懒加载，启动快

    stats = {"fetched": 0, "skipped": 0, "failed": 0}
    with make_client() as client:
        for iid in item_ids:
            r = conn.execute(
                "SELECT id, url, summary, extracted_text, image_url, image_urls"
                " FROM raw_items WHERE id=?",
                (iid,)).fetchone()
            if r["extracted_text"] or len(r["summary"] or "") >= THIN_MATERIAL_CHARS:
                stats["skipped"] += 1
                continue
            try:
                resp = client.get(r["url"])
                html = resp.text
                text = trafilatura.extract(html) or ""
                text = text.strip()[:FETCH_TEXT_CAP]
                image = r["image_url"]
                if not image or is_junk_image(image):   # 历史数据里的占位图当没有
                    m = _OG_IMAGE_RE.search(html)
                    og = m.group(1) if m else None
                    image = (og if og and not is_junk_image(og)
                             else first_image(html) or None)
                if image and not image.startswith(("http://", "https://")):
                    # og:image/内文图可能是相对路径，按页面 URL 补全
                    image = urllib.parse.urljoin(r["url"], image)
                # 正文图库（多图排版）：feed 级图库优先（已过滤），页面内文图补位
                gallery = json.loads(r["image_urls"] or "[]")
                for u in all_images(html, base_url=r["url"]):
                    if u not in gallery:
                        gallery.append(u)
                gallery = gallery[:6]
                if text:
                    conn.execute(
                        "UPDATE raw_items SET extracted_text=?, image_url=?,"
                        " image_urls=? WHERE id=?",
                        (text, image,
                         json.dumps(gallery) if gallery else None, iid))
                    stats["fetched"] += 1
                else:
                    stats["failed"] += 1
            except Exception:  # noqa: BLE001 —— 单条取材失败不阻塞出刊
                stats["failed"] += 1
            conn.commit()
            time.sleep(1.0)   # 取材礼貌间隔

        # 图库补抓（2026-07-07，图片审选板块）：材料够厚的条目上面的主路径不下载页面，
        # 而 gnews 等标题源的正文图库只在原文页上——图库为空的条目单独抓一次页面收图，
        # 只补 image_urls/image_url，不动 extracted_text。失败静默（审选自然回退单图/无图）。
        if board in conf.image_review_boards:
            for iid in item_ids:
                r = conn.execute(
                    "SELECT id, url, extracted_text, image_url, image_urls"
                    " FROM raw_items WHERE id=?", (iid,)).fetchone()
                if not r["extracted_text"]:
                    continue     # 薄材料条目已走主路径
                if any(not is_junk_image(u) for u in json.loads(r["image_urls"] or "[]")):
                    continue     # 已有可用图库的不重抓（只剩占位图/站标的历史数据照抓）
                try:
                    html = client.get(r["url"]).text
                    # og:image 排最前（发布方自选代表图，11-07 单图优先口径）；拼成 <img> 让
                    # all_images 一并过噪声、补相对路径、按多尺寸归一去重（og 常带 ?w= 参数）
                    m = _OG_IMAGE_RE.search(html)
                    og_tag = f'<img src="{m.group(1)}"/>' if m else ""
                    gallery = all_images(og_tag + html, base_url=r["url"])
                    own_ok = bool(r["image_url"]) and not is_junk_image(r["image_url"])
                    if own_ok and r["image_url"] not in gallery:
                        gallery.insert(0, r["image_url"])
                    if gallery:
                        conn.execute(
                            "UPDATE raw_items SET image_urls=?, image_url=? WHERE id=?",
                            (json.dumps(gallery[:6]),
                             r["image_url"] if own_ok else gallery[0], iid))
                        stats["gallery"] = stats.get("gallery", 0) + 1
                except Exception:  # noqa: BLE001 —— 单条补抓失败不阻塞出刊
                    pass
                conn.commit()
                time.sleep(1.0)

        # 论文精读：feature（专题精读）与 brief（速览精读，2026-07-06）选题的首个论文
        # 条目抓 arXiv 原文进文件缓存。缓存按两者较大上限抓一次，写作时速览再裁到小上限。
        # 已成稿的选题跳过——否则 writer 删缓存后，之后每轮自愈 publish 都会白抓一遍
        decisions = []
        if conf.paper_fulltext_max_chars > 0:
            decisions.append("feature")
        if conf.paper_brief_fulltext_max_chars > 0:
            decisions.append("brief")
        if decisions:
            fetch_cap = max(conf.paper_fulltext_max_chars,
                            conf.paper_brief_fulltext_max_chars)
            feats = conn.execute(
                f"SELECT id, item_ids FROM topics WHERE issue_date=? AND board=?"
                f" AND decision IN ({','.join('?' * len(decisions))}) AND NOT EXISTS"
                f" (SELECT 1 FROM articles a WHERE a.topic_id = topics.id)",
                (issue_date, board, *decisions)).fetchall()
            for t in feats:
                rows = _topic_items(conn, t)
                owner = _paper_cache_item(rows)
                aid = _resolve_fulltext_arxiv_id(conn, owner) if owner else None
                if not aid:
                    continue
                conf.paper_cache_dir.mkdir(parents=True, exist_ok=True)
                path = conf.paper_cache_dir / f"{owner['id']}.txt"
                if path.exists():
                    stats["paper_skipped"] = stats.get("paper_skipped", 0) + 1
                    continue
                text = _fetch_arxiv_fulltext(client, aid, fetch_cap)
                if text:
                    path.write_text(text, encoding="utf-8")
                    stats["paper_fulltext"] = stats.get("paper_fulltext", 0) + 1
                else:
                    stats["paper_failed"] = stats.get("paper_failed", 0) + 1
                time.sleep(1.0)
    return stats


# ---------- Stage 4 核查 ----------

def _topic_items(conn, topic_row):
    ids = json.loads(topic_row["item_ids"])
    rows = conn.execute(
        f"SELECT id, title, summary, extracted_text, url, url_canonical, kind,"
        f" source_id, author, image_url, image_urls"
        f" FROM raw_items WHERE id IN ({','.join('?' * len(ids))})", ids).fetchall()
    rows.sort(key=lambda r: ids.index(r["id"]))   # 保持主编排序（首条为主材料）
    return rows


def stage_checker(conn, conf: AppConfig, backend: LLMBackend, board: str,
                  issue_date: str) -> dict:
    topics = conn.execute(
        "SELECT * FROM topics WHERE issue_date=? AND board=? AND decision='feature'"
        " AND check_notes IS NULL", (issue_date, board)).fetchall()
    done = 0
    for t in topics:
        rows = _topic_items(conn, t)
        prompt = render_prompt("checker", topic_title=t["title"],
                               materials_block=materials_block(rows))
        result = complete_json(backend, prompt, role="checker")
        conn.execute("UPDATE topics SET check_notes=? WHERE id=?",
                     (json.dumps(result, ensure_ascii=False), t["id"]))
        conn.commit()
        done += 1
    stats = {"checked": done}
    stats.update(_review_backgrounds(conn, backend, board, issue_date))
    return stats


def _review_backgrounds(conn, backend: LLMBackend, board: str, issue_date: str) -> dict:
    """背景审核：背调产物（概念解释 + 调查补充 facts + 故事素材 stories）批量审校
    （全板块一次调用）。

    verdict 三档：ok 保留 / fix 换成修正文本 / drop 删除。三类条目门槛各不相同：
    概念条目宁删勿留（讲错比不讲更糟）；facts 按新闻口径放宽（带来源的单方说法
    可保留，撰写会归因）；stories 是 fact check + 策展双职责，策展大原则=精彩度：
    离题但精彩的留（取舍归撰稿人），又不相关又平淡的才删，**宁留勿删**——
    故事性是这条流水线的产出目标。
    审校只裁决不新增（新增内容又成了未核查的知识）；漏裁决的条目保守保留。
    幂等：reviewed 标记；follow_up 出自本刊往期原文，不在审核范围；odds（相关盘口）
    同样豁免——快照行是刊内采集数据的逐字回填，无事实风险，相关性归撰稿人取舍。
    """
    pending = []
    for r in conn.execute(
            "SELECT id, title, background FROM topics WHERE issue_date=? AND board=?"
            " AND background IS NOT NULL", (issue_date, board)).fetchall():
        bg = json.loads(r["background"])
        if ((bg.get("concepts") or bg.get("facts") or bg.get("stories"))
                and not bg.get("reviewed")):
            pending.append((r["id"], r["title"], bg))
    if not pending:
        return {}

    def _entry_lines(bg: dict) -> str:
        lines = [f"- {c['term']}：{c['note']}" for c in bg.get("concepts") or []]
        lines += [f"- [F{i}] {f['fact']}（来源：{f.get('source') or '未注明'}）"
                  for i, f in enumerate(bg.get("facts") or [], 1)]
        lines += [f"- [S{i}] {s['story']}（来源：{s.get('source') or '未注明'}）"
                  for i, s in enumerate(bg.get("stories") or [], 1)]
        return "\n".join(lines)

    items_block = "\n\n".join(
        f"[T{tid}] {title}\n{_entry_lines(bg)}" for tid, title, bg in pending)
    review = complete_json(
        backend, render_prompt("checker_background", items_block=items_block),
        role="checker")
    verdicts = {}
    fact_verdicts = {}
    story_verdicts = {}
    for entry in review.get("topics", []):
        if not isinstance(entry, dict):
            continue
        for c in entry.get("concepts") or []:
            if isinstance(c, dict) and c.get("term"):
                verdicts[(entry.get("id"), str(c["term"]).strip())] = (
                    str(c.get("verdict") or "").strip(),
                    str(c.get("note") or "").strip())
        for key, sink in (("facts", fact_verdicts), ("stories", story_verdicts)):
            for e in entry.get(key) or []:   # 序号制条目（[F#]/[S#]）同一套解析
                if not isinstance(e, dict):
                    continue
                try:
                    idx = int(e.get("i"))
                except (TypeError, ValueError):
                    continue
                sink[(entry.get("id"), idx)] = (
                    str(e.get("verdict") or "").strip(),
                    str(e.get("note") or "").strip())

    fixed = dropped = f_fixed = f_dropped = s_fixed = s_dropped = 0
    for tid, _title, bg in pending:
        kept = []
        for c in bg.get("concepts") or []:
            verdict, note = verdicts.get((tid, c["term"]), ("", ""))
            if verdict == "drop":
                dropped += 1
                continue
            if verdict == "fix" and note:
                c = {"term": c["term"], "note": note}
                fixed += 1
            kept.append(c)
        bg["concepts"] = kept
        kept_f = []
        for i, f in enumerate(bg.get("facts") or [], 1):
            verdict, note = fact_verdicts.get((tid, i), ("", ""))
            if verdict == "drop":
                f_dropped += 1
                continue
            if verdict == "fix" and note:
                f = {"fact": note, "source": f.get("source") or ""}
                f_fixed += 1
            kept_f.append(f)
        bg["facts"] = kept_f
        if "stories" in bg:   # 无 stories 键的题（story lane 未覆盖）不凭空造键
            kept_s = []
            for i, s in enumerate(bg.get("stories") or [], 1):
                verdict, note = story_verdicts.get((tid, i), ("", ""))
                if verdict == "drop":
                    s_dropped += 1
                    continue
                if verdict == "fix" and note:
                    s = {"story": note, "source": s.get("source") or ""}
                    s_fixed += 1
                kept_s.append(s)
            bg["stories"] = kept_s
        bg["reviewed"] = True
        conn.execute("UPDATE topics SET background=? WHERE id=?",
                     (json.dumps(bg, ensure_ascii=False), tid))
    conn.commit()
    return {"bg_reviewed": len(pending), "bg_fixed": fixed, "bg_dropped": dropped,
            "bg_facts_fixed": f_fixed, "bg_facts_dropped": f_dropped,
            "bg_stories_fixed": s_fixed, "bg_stories_dropped": s_dropped}


# ---------- Stage 3.5 背景调查 ----------

RESEARCH_EXCERPT_CHARS = 600   # 背景调查只需识别载重概念，材料节选即可
RESEARCH_EXCERPT_ITEMS = 3
ARCHIVE_DAYS = 30              # 往期报道查阅窗口
ARCHIVE_INDEX_CAP = 200        # 索引条数上限（标题级）
ARCHIVE_READ_CAP = 5           # 单次可索取全文的篇数上限
ARCHIVE_BODY_CHARS = 3000
FACTS_MARK = "【需调查补充】"   # 薄材料新闻选题在背调清单里的标注
ODDS_MARK = "【可配盘口】"      # 可从盘口池挑相关盘当辅助信源的选题标注（2026-09-02）
ODDS_POOL_FRESH_HOURS = 36     # 盘口快照的保鲜窗：超龄赔率比没有更糟
ODDS_POOL_CAP = 24             # 注入提示词的盘口池行数上限（按 24h 交易量降序截取）
PREDICTION_SOURCE_TYPES = ("polymarket_events", "kalshi_events")
STORY_SOURCE_IDS = ("classic-art", "classic-design")  # 鉴赏两栏目；classic-paper 走论文精读线不在此列
# story lane 的选题类型标注（2026-08-30）：两类选题检索取向差别大，在清单里点名
STORY_CLASSIC_MARK = "【经典鉴赏】"
STORY_NEWS_MARK = "【新闻专题】"


def _facts_eligible(conf: AppConfig, rows) -> bool:
    """调查补充的资格（2026-07-06 新闻/repo；2026-07-07 扩展到拿不到原文的论文）。

    - 非论文选题：供稿材料仅标题级时按新闻口径调查（repo 补 README/发布说明/社区讨论）；
    - 论文选题：原文精读**实在拿不到**时才放行——以取材期缓存文件为准（无 arXiv id、
      同题预印本兜底落空、抓取失败三种情况都表现为缓存缺失），此时联网检索期刊新闻稿/
      出版方页面/可靠媒体报道补信息量（付费墙顶刊常只有 ~50 字纯标题）。原文到手的
      论文材料已厚，维持不调查（严谨性走精读/核查线）。门槛比新闻宽（摘要级也算薄）。
    """
    total = sum(len(r["extracted_text"] or r["summary"] or "") for r in rows)
    if any(r["kind"] == "paper" for r in rows):
        owner = _paper_cache_item(rows)
        if owner is not None and (conf.paper_cache_dir / f"{owner['id']}.txt").exists():
            return False
        return total < PAPER_FACTS_THIN_CHARS
    return total < THIN_MATERIAL_CHARS


def _story_eligible(conf: AppConfig, topic_row, rows) -> bool:
    """故事素材（story lane）的资格（2026-08-30）。

    - 经典鉴赏选题（STORY_SOURCE_IDS）恒查：材料是百科正文，厚而无故事，
      栏目本身以叙事为主体，轶事就是主料；
    - 常规新闻专题（decision=feature）也查：故事只当佐料，但一两条往事/先例
      够撑起开篇或收尾（提示词侧另有更收敛的口径）；
    - 速览不查（三百字篇幅无处安放）；论文选题整体不查（kind=paper，含
      classic-paper 精读线）——论文报道要的是方法与结果，不是轶事。
    """
    if conf.research_stories_max <= 0:
        return False
    if any(r["kind"] == "paper" for r in rows):
        return False
    if any(r["source_id"] in STORY_SOURCE_IDS for r in rows):
        return True
    return topic_row["decision"] == "feature"


def _odds_eligible(topic_row, rows) -> bool:
    """相关盘口（2026-09-02）的资格：新闻/时效类选题（feature 与 brief 都算——
    盘口只是一行辅助信源，速览也放得下）；论文与经典栏目题无盘口语义，排除。"""
    if any(r["kind"] == "paper" for r in rows):
        return False
    return not any(r["source_id"] in CLASSIC_SOURCE_IDS for r in rows)


def _odds_pool(conn, conf: AppConfig) -> list[dict]:
    """盘口快照池：预测市场源（Polymarket/Kalshi）在库的新鲜条目。

    facts lane 从中为新闻选题挑"相关盘口"当辅助信源——agent 只做选择与一句关联，
    快照行（summary，自带截至时间戳与赔率）由代码逐字回填进 background，LLM 不
    转录数字。池按 24h 交易量降序截 ODDS_POOL_CAP；REFRESH_SUMMARY 机制保证
    summary 是最近一次 merge 时的新盘口，再用保鲜窗挡住停更源的陈旧快照。"""
    pm_ids = [s.id for s in load_sources() if s.type in PREDICTION_SOURCE_TYPES]
    if not pm_ids:
        return []
    cutoff = (datetime.now(timezone.utc)
              - timedelta(hours=ODDS_POOL_FRESH_HOURS)).isoformat(timespec="seconds")
    rows = conn.execute(
        f"SELECT id, source_id, title, summary, url, signals FROM raw_items"
        f" WHERE source_id IN ({','.join('?' * len(pm_ids))})"
        f" AND COALESCE(last_seen_at, fetched_at) >= ?", (*pm_ids, cutoff)).fetchall()
    pool = []
    for r in rows:
        sig = json.loads(r["signals"] or "{}")
        pool.append({
            "platform": "Kalshi" if r["source_id"].startswith("kalshi") else "Polymarket",
            "title": r["title"], "line": r["summary"] or "", "url": r["url"],
            "vol": sig.get("pm_vol24_k") or 0,
        })
    pool.sort(key=lambda p: p["vol"], reverse=True)
    return pool[:ODDS_POOL_CAP]


def _odds_block(pool: list[dict]) -> str:
    return "\n".join(f"[P{n}]（{p['platform']}）{p['title']} ｜ {p['line']}"
                     for n, p in enumerate(pool, 1))


def _research_excerpts(rows) -> str:
    """背调清单里的材料节选块（两条 lane 共用同一份节选）。"""
    return "\n".join(
        f"  - {r['title']}："
        f"{(r['extracted_text'] or r['summary'] or '（仅标题）')[:RESEARCH_EXCERPT_CHARS]}"
        for r in rows[:RESEARCH_EXCERPT_ITEMS])


def _archive_index(conn, board: str, issue_date: str):
    """往期报道索引（同板块、30 天窗口、已有成文的）——背调 agent 的书架。"""
    return conn.execute(
        "SELECT t.id, t.issue_date, t.title, t.thread_key, t.decision"
        " FROM topics t JOIN articles a ON a.topic_id = t.id"
        " WHERE t.board=? AND t.issue_date < ? AND t.issue_date >= date(?, ?)"
        " ORDER BY t.issue_date DESC, t.id LIMIT ?",
        (board, issue_date, issue_date, f"-{ARCHIVE_DAYS} day",
         ARCHIVE_INDEX_CAP)).fetchall()


def _archive_block(rows) -> str:
    if not rows:
        return f"（{ARCHIVE_DAYS} 天内无往期报道）"
    return "\n".join(
        f"[A{r['id']}] {r['issue_date']} {'专题' if r['decision'] == 'feature' else '速览'}"
        f" | {r['title']}（线索 {r['thread_key'] or '-'}）" for r in rows)


def _parse_research(result: dict, facts_max: int = 0) -> dict:
    """researcher 产物 → {topic_id: background}，字段级容错。"""
    by_id = {}
    for entry in result.get("topics", []):
        if not isinstance(entry, dict):       # 单条非法跳过
            continue
        concepts = [
            {"term": str(c["term"]).strip(), "note": str(c["note"]).strip()}
            for c in entry.get("concepts") or []
            if isinstance(c, dict) and c.get("term") and c.get("note")
        ]
        facts = [
            {"fact": str(f["fact"]).strip(),
             "source": str(f.get("source") or "").strip()}
            for f in entry.get("facts") or []
            if isinstance(f, dict) and f.get("fact")
        ]
        by_id[entry.get("id")] = {
            "context": str(entry.get("context") or "").strip(),
            "concepts": concepts[:4],
            "facts": facts[:facts_max],
            "follow_up": str(entry.get("follow_up") or "").strip(),
        }
    return by_id


def _parse_stories(result: dict, stories_max: int) -> dict:
    """researcher_story 产物 → {topic_id: [{story, source}]}，字段级容错。"""
    by_id = {}
    for entry in result.get("topics", []):
        if not isinstance(entry, dict):
            continue
        stories = [
            {"story": str(s["story"]).strip(),
             "source": str(s.get("source") or "").strip()}
            for s in entry.get("stories") or []
            if isinstance(s, dict) and s.get("story")
        ]
        by_id[entry.get("id")] = stories[:stories_max]
    return by_id


def stage_research(conn, conf: AppConfig, backend: LLMBackend, board: str,
                   profile: Profile, board_name: str, issue_date: str) -> dict:
    """为选题准备背景材料：概念解释 + 往期衔接 + 事实/故事两路联网补充。
    产物随后与供稿论断一并进核查（stage_checker 的背景审核），再交撰写。

    双 lane（2026-08-30 拆分）：两次批量调用，职责各管一摊——
    - **facts lane**（researcher.md）：针对选题本身，教科书级概念解释 + 往期衔接
      （follow_up）+ 薄材料选题的事实调查补充；
    - **story lane**（researcher_story.md）：围绕选题周边搜轶事与故事素材，
      给撰稿人当叙事料（拆开是因为两件事的检索取向与取舍标准南辕北辙——
      一个求准求全，一个求奇求趣，混在一个 agent 里两头都做不好）。

    - 板块级开关：profile 无 [reader] 段 = 该板块读者不需要（商业/艺术），整体跳过；
    - 全板块一次批量调用（screen 同款），agent 对不需要背景的选题自甄别返回空列表；
    - 往期查阅两轮协议（facts lane 内）：第一轮给 30 天标题索引，agent 需要读全文时
      返回 need_articles，第二轮附全文再产出最终背景（连续报道不凭标题猜）；
    - 调查补充（2026-07-06 新闻/repo，2026-07-07 扩展论文）：材料薄的选题标注
      【需调查补充】，agent 联网检索补充事实细节（facts，带来源），经背景审核后
      进撰写。新闻按事件口径；论文仅在原文精读实在拿不到时放行（见 _facts_eligible），
      检索期刊新闻稿/出版方页面/媒体报道；research_facts_max=0 整体关闭；
    - 故事素材（2026-08-30）：经典鉴赏题恒查、新闻专题也查（见 _story_eligible），
      research_stories_max=0 时整条 lane 不跑；
    - 相关盘口（2026-09-02，facts lane 内）：新闻/时效类选题（_odds_eligible）可从
      盘口快照池（_odds_pool，Polymarket/Kalshi 近 36h 条目）挑相关盘当辅助信源
      ——agent 只回池内编号+一句关联，快照行由代码逐字回填，不过背景审核；
      research_odds_max=0 或板块不在 research_odds_boards 时整体关闭；
    - 落库在两条 lane 都返回之后统一做——任一调用抛错即该板块 background 全未写，
      板块级重跑两条 lane 都重来，幂等语义与单 lane 时代一致；
    - 幂等：background 非 NULL 或已有报道的选题跳过；空产物也落库标记已处理。
    """
    if not profile.reader_assumed and not profile.reader_explain:
        return {"skipped": "板块未配置 [reader] 读者画像"}
    topics = conn.execute(
        "SELECT t.* FROM topics t LEFT JOIN articles a ON a.topic_id = t.id"
        " WHERE t.issue_date=? AND t.board=? AND t.background IS NULL AND a.id IS NULL",
        (issue_date, board)).fetchall()
    if not topics:
        return {"skipped": "无待调查选题"}

    odds_pool = (_odds_pool(conn, conf)
                 if conf.research_odds_max > 0 and board in conf.research_odds_boards
                 else [])
    rows_by_id = {t["id"]: _topic_items(conn, t) for t in topics}
    investigate: set[int] = set()
    story: set[int] = set()
    odds_ok: set[int] = set()
    blocks = []
    for t in topics:
        rows = rows_by_id[t["id"]]
        if conf.research_facts_max > 0 and _facts_eligible(conf, rows):
            investigate.add(t["id"])
        if _story_eligible(conf, t, rows):
            story.add(t["id"])
        if odds_pool and _odds_eligible(t, rows):
            odds_ok.add(t["id"])
        mark = ((FACTS_MARK if t["id"] in investigate else "")
                + (ODDS_MARK if t["id"] in odds_ok else ""))
        blocks.append(f"[T{t['id']}] {t['title']}{mark}\n"
                      f"入选理由: {t['reason'] or '（无）'}\n材料节选:\n"
                      f"{_research_excerpts(rows)}")
    topics_block = "\n\n".join(blocks)
    archive = _archive_index(conn, board, issue_date)
    odds_block = (_odds_block(odds_pool) if odds_pool
                  else "（本期无盘口快照——odds 一律给空列表）")

    prompt = render_prompt(
        "researcher", board_name=board_name, reader_block=reader_block(profile),
        archive_days=ARCHIVE_DAYS, archive_block=_archive_block(archive),
        facts_max=conf.research_facts_max, topics_block=topics_block,
        odds_block=odds_block, odds_max=conf.research_odds_max)
    result = complete_json(backend, prompt, role="researcher")

    # 第二轮：agent 索取往期全文（只认索引里出现过的 id，封顶 ARCHIVE_READ_CAP）
    valid_ids = {r["id"] for r in archive}
    need = [i for i in result.get("need_articles") or []
            if isinstance(i, int) and i in valid_ids][:ARCHIVE_READ_CAP]
    read = 0
    if need:
        art_rows = conn.execute(
            f"SELECT t.id, t.issue_date, t.title, a.card_summary, a.body_md"
            f" FROM topics t JOIN articles a ON a.topic_id = t.id"
            f" WHERE t.id IN ({','.join('?' * len(need))})", need).fetchall()
        articles_block = "\n\n".join(
            f"[A{r['id']}] {r['issue_date']} | {r['title']}\n"
            f"卡片：{r['card_summary']}\n正文：\n{r['body_md'][:ARCHIVE_BODY_CHARS]}"
            for r in art_rows)
        read = len(art_rows)
        prompt2 = render_prompt(
            "researcher_articles", board_name=board_name,
            reader_block=reader_block(profile), archive_articles_block=articles_block,
            facts_max=conf.research_facts_max, topics_block=topics_block,
            odds_block=odds_block, odds_max=conf.research_odds_max)
        result = complete_json(backend, prompt2, role="researcher")

    # story lane：只把有资格的选题送进清单（无资格的题连提都不提，省 token 也省误伤）
    stories_by_id: dict = {}
    if story:
        story_blocks = []
        for t in topics:
            if t["id"] not in story:
                continue
            rows = rows_by_id[t["id"]]
            mark = (STORY_CLASSIC_MARK
                    if any(r["source_id"] in STORY_SOURCE_IDS for r in rows)
                    else STORY_NEWS_MARK)
            story_blocks.append(
                f"[T{t['id']}] {mark}{t['title']}\n"
                f"入选理由: {t['reason'] or '（无）'}\n材料节选:\n"
                f"{_research_excerpts(rows)}")
        story_result = complete_json(backend, render_prompt(
            "researcher_story", board_name=board_name,
            reader_block=reader_block(profile),
            stories_max=conf.research_stories_max,
            topics_block="\n\n".join(story_blocks)), role="researcher")
        stories_by_id = _parse_stories(story_result, conf.research_stories_max)

    # 相关盘口：agent 只回 {p: 池内编号, note: 一句关联}，快照行由代码从池里
    # 逐字回填（LLM 不转录数字，抄错盘口这个风险在结构上不存在）；不过背景审核
    # ——数据是刊内采集的快照原文，唯一余下的风险"相关性"由撰稿人取舍
    odds_by_id: dict = {}
    if odds_ok:
        for entry in result.get("topics", []):
            if not isinstance(entry, dict):
                continue
            picks, seen = [], set()
            for o in entry.get("odds") or []:
                if not isinstance(o, dict):
                    continue
                try:
                    ref = int(o.get("p"))
                except (TypeError, ValueError):
                    continue
                if ref in seen or not 1 <= ref <= len(odds_pool):
                    continue
                seen.add(ref)
                p = odds_pool[ref - 1]
                picks.append({"market": p["title"], "line": p["line"],
                              "url": p["url"], "source": p["platform"],
                              "note": str(o.get("note") or "").strip()})
            odds_by_id[entry.get("id")] = picks[:conf.research_odds_max]

    by_id = _parse_research(result, conf.research_facts_max)
    with_bg = with_facts = with_stories = with_odds = 0
    for t in topics:  # 未覆盖的选题也落空产物，幂等守卫才认账
        bg = by_id.get(t["id"], {"context": "", "concepts": [], "facts": [],
                                 "follow_up": ""})
        if t["id"] not in investigate:
            bg["facts"] = []       # 未标注的选题不吃 facts——铁律在代码层兜底
        if bg["facts"]:
            with_facts += 1
        if t["id"] in story:       # 有资格的题一律落 stories 键（空列表也落）
            bg["stories"] = stories_by_id.get(t["id"], [])
            if bg["stories"]:
                with_stories += 1
        if t["id"] in odds_ok:     # 未标注的选题不吃 odds——同 facts 的代码层兜底
            bg["odds"] = odds_by_id.get(t["id"], [])
            if bg["odds"]:
                with_odds += 1
        if (bg["context"] or bg["concepts"] or bg["facts"] or bg["follow_up"]
                or bg.get("stories") or bg.get("odds")):
            with_bg += 1
        conn.execute("UPDATE topics SET background=? WHERE id=?",
                     (json.dumps(bg, ensure_ascii=False), t["id"]))
    conn.commit()
    return {"researched": len(topics), "with_background": with_bg,
            "investigated": len(investigate), "with_facts": with_facts,
            "story_topics": len(story), "with_stories": with_stories,
            "odds_topics": len(odds_ok), "with_odds": with_odds,
            "archive_read": read}


# ---------- Stage 5 撰写 ----------

# 撰写期图片审选（2026-07-07）：候选图下载后附给 writer（codex -i 多模态）实际查看
_IMAGE_EXT = {"image/jpeg": ".jpg", "image/png": ".png",
              "image/webp": ".webp", "image/gif": ".gif"}
_CARD_IMG_TOKEN_RE = re.compile(r"!\[[^\]\n]*\]\(\s*IMG\d+\s*\)")
IMAGE_REVIEW_CAP = 6            # 每篇最多附几张候选图（多图版式板块）
IMAGE_REVIEW_CAP_SINGLE = 4     # 单图版式板块只需挑一张头图（真图 og:image 已排最前），少附省额度
IMAGE_MAX_BYTES = 8_000_000     # 单图字节上限（防超大原图浪费附件与 token）
IMAGE_MIN_BYTES = 2_000         # 单图字节下限（躲过 URL 过滤的小图标/跟踪像素）


class _PreparedImages(list):
    """_prepare_topic_images 的返回：列表本体 = [(编号, URL, Path)]；
    all_junk=True 表示候选非空且**全部成功下载但判为垃圾**（非图片类型/小于字节下限）——
    与网络失败（读者浏览器可能照常加载）区分开，前者是确定裁决，不该回退展示。"""
    all_junk = False


def _prepare_topic_images(conf: AppConfig, topic_id: int, rows,
                          cap: int = IMAGE_REVIEW_CAP) -> list:
    """图片审选的候选准备：与导出层同口径收集候选 → 下载到临时缓存。

    返回 [(编号, 原始URL, 本地Path)]，编号=附件顺序（1 起，与提示词对应）。
    下载失败/非图片/超限的候选直接剔除（对读者大概率也加载不出来）；
    全失败或无候选返回空列表 = 本篇不审选（image_plan 留 NULL 回退旧行为）——
    例外：候选全是确定的垃圾（all_junk，见 _PreparedImages）时 writer 记"全弃"，
    2026-11-29 修 ARTnews 占位 gif：审选已判出局，回退逻辑又把它原样展示成灰点。"""
    from rebas.render.export import _topic_images  # 懒加载：渲染依赖不拖进常规路径
    candidates = _topic_images(None, rows, cap=cap)
    out = _PreparedImages()
    junk = 0
    with make_client() as client:
        for url in candidates:
            try:
                resp = client.get(url)
                ctype = (resp.headers.get("Content-Type")
                         or resp.headers.get("content-type") or "")
                ctype = ctype.split(";")[0].strip().lower()
                ext = _IMAGE_EXT.get(ctype)
                if resp.status_code == 200 and (
                        not ext or len(resp.content) < IMAGE_MIN_BYTES):
                    junk += 1          # 确定的垃圾：拿到了内容，但不是图/是像素级小图
                    continue
                if resp.status_code != 200 or len(resp.content) > IMAGE_MAX_BYTES:
                    continue
                conf.image_cache_dir.mkdir(parents=True, exist_ok=True)
                path = conf.image_cache_dir / f"t{topic_id}-{len(out) + 1}{ext}"
                path.write_bytes(resp.content)
                out.append((len(out) + 1, url, path))
            except Exception:  # noqa: BLE001 —— 单图失败不阻塞撰写
                continue
    out.all_junk = bool(candidates) and junk == len(candidates)
    return out


def sweep_image_cache(conf: AppConfig, days: int = 3) -> int:
    """prune 兜底：清掉审选图残留（writer 中途失败时留下的），按文件 mtime。"""
    if not conf.image_cache_dir.is_dir():
        return 0
    cutoff = time.time() - days * 86400
    removed = 0
    for p in conf.image_cache_dir.iterdir():
        if p.is_file() and p.stat().st_mtime < cutoff:
            p.unlink(missing_ok=True)
            removed += 1
    return removed


def _parse_image_plan(result: dict, numbered: list) -> str | None:
    """writer 的 images_keep（编号列表，展示顺序）→ image_plan JSON。
    只认本次附过的编号、去重；numbered 为空 = 未审选，返回 None（NULL）。"""
    if not numbered:
        return None
    by_n = dict((n, u) for n, u, *_ in numbered)
    kept, seen = [], set()
    for n in result.get("images_keep") or []:
        if isinstance(n, int) and n in by_n and n not in seen:
            seen.add(n)
            kept.append([n, by_n[n]])
    return json.dumps({"kept": kept}, ensure_ascii=False)

def stage_writer(conn, conf: AppConfig, backend: LLMBackend, board: str,
                 board_name: str, issue_date: str) -> dict:
    """每篇入选选题（专题+速览）都产出报道：专题长写，速览按 brief_length 短写。"""
    topics = conn.execute(
        "SELECT t.* FROM topics t"
        " LEFT JOIN articles a ON a.topic_id = t.id"
        " WHERE t.issue_date=? AND t.board=? AND a.id IS NULL",
        (issue_date, board)).fetchall()
    written = 0
    # 精读缓存按"主论文条目"归属，但主编偶发把同一论文选进多个选题（无跨选题条目去重）。
    # 引用计数：同一缓存条目被几个待写选题当作主论文，写完最后一个才清——先写的选题不能
    # 删掉后写选题仍需要的原文（否则那篇被静默降级为摘要版，白费 fetch 抓的原文）。
    topic_rows = {t["id"]: _topic_items(conn, t) for t in topics}
    ft_refs: dict[int, int] = {}
    for t in topics:
        own = _paper_cache_item(topic_rows[t["id"]])
        if own:
            ft_refs[own["id"]] = ft_refs.get(own["id"], 0) + 1
    review_images = board in conf.image_review_boards
    # 单图版式板块（2026-11-07 审选扩到全板块）：只展示头图，候选少附、提示词按单图口径
    from rebas.render.export import _MULTI_IMAGE_BOARDS  # 懒加载同 _prepare_topic_images
    multi_image = board in _MULTI_IMAGE_BOARDS
    review_cap = IMAGE_REVIEW_CAP if multi_image else IMAGE_REVIEW_CAP_SINGLE
    for t in topics:
        rows = topic_rows[t["id"]]
        is_brief = t["decision"] == "brief"
        # 论文原文精读材料（fetch 阶段缓存）：专题用完整上限，速览裁到较小上限——
        # 速览仍是速览，够抓到方法要点与关键数字即可（2026-07-06 论文类速览也精读）。
        # 只认本选题"自己的"主论文条目的缓存（与 fetch 同口径），共享条目不越界读/删。
        ft_cap = (conf.paper_brief_fulltext_max_chars if is_brief
                  else conf.paper_fulltext_max_chars)
        own = _paper_cache_item(rows)
        fulltext = load_paper_fulltext(conf, [own]) if (ft_cap > 0 and own) else {}
        if fulltext:
            fulltext = {k: v[:ft_cap] for k, v in fulltext.items()}
        material_total = sum(
            len(fulltext.get(r["id"]) or r["extracted_text"] or r["summary"] or "")
            for r in rows)
        # 调查补充的 facts 与故事素材 stories 也是可用材料——计入总量，防薄材料封顶误伤
        # （2026-08-30 拆 lane 后 stories 单独成键，一并计入，口径与拆分前一致）
        if t["background"]:
            bg_json = json.loads(t["background"])
            material_total += sum(len(f.get("fact") or "")
                                  for f in bg_json.get("facts") or [])
            material_total += sum(len(s.get("story") or "")
                                  for s in bg_json.get("stories") or [])
        # 图片审选（2026-07-07）：候选图下载附给 writer 实际查看——留哪些（可全弃）、
        # 正文何处插图由它定；下载全失败则本篇不审选（image_plan=NULL 回退旧行为）
        numbered = (_prepare_topic_images(conf, t["id"], rows, review_cap)
                    if review_images else [])
        # 候选全是确定垃圾（占位 gif/站标等）→ 记"全弃"走无图版式，不回退展示（见 _PreparedImages）
        all_junk = getattr(numbered, "all_junk", False)
        img_paths = [p for _, _, p in numbered]

        def _build_prompt(img_block: str) -> str:
            if is_brief:
                return render_prompt(
                    "writer_brief", board_name=board_name, topic_title=t["title"],
                    reason=t["reason"] or "（主编未附理由）",
                    target_length=conf.brief_length,
                    background_block=background_block(t["background"]),
                    images_block=img_block,
                    materials_block=materials_block(rows, per_item_limit=4000,
                                                    fulltext=fulltext))
            target = t["target_length"] or 1000
            if material_total < THIN_MATERIAL_CHARS:
                target = min(target, THIN_LENGTH_CAP)
            if fulltext and conf.paper_deepread_length:
                # 精读专题：篇幅放宽，目标是把论文讲明白（材料有原文撑得起）
                target = max(target, conf.paper_deepread_length)
            # 经典鉴赏走导览员模板（自带栏目语域，不注入新闻向 style.md）：
            # 艺术=美术馆导览员，设计=设计博物馆导览员；经典重读在
            # classic_paper_board，不在此列，仍走论文精读线
            tpl = "writer"
            if (t["thread_key"] or "").startswith("classic-"):
                if board == conf.classic_board:
                    tpl = "writer_classic_art"
                elif board == conf.classic_design_board:
                    tpl = "writer_classic_design"
            return render_prompt(
                tpl, board_name=board_name, topic_title=t["title"],
                reason=t["reason"] or "（主编未附理由）", target_length=target,
                check_block=check_block(t["check_notes"]),
                background_block=background_block(t["background"]),
                images_block=img_block,
                materials_block=materials_block(rows, per_item_limit=6000,
                                                fulltext=fulltext))

        t0 = time.time()
        try:
            prompt = _build_prompt(images_block(numbered, is_brief=is_brief,
                                                multi=multi_image))
            try:
                result = complete_json(backend, prompt, role="writer",
                                       images=img_paths)
            except LLMError:
                if not img_paths:
                    raise
                # 带图调用失败（附件/多模态偶发问题）→ 摘图重试一次，本篇降级不审选
                numbered = []
                result = complete_json(
                    backend, _build_prompt(images_block([])), role="writer")
        finally:
            for p in img_paths:
                p.unlink(missing_ok=True)
        # 防御性清洗：文末孤立的空标题标记（模型输出截断残渣，避免渲染出空标题）
        body_md = re.sub(r"(?:\n#{1,6}[ \t]*)+\s*$", "", (result.get("body_md") or "")).rstrip()
        # 卡片摘要防漏插图令牌（令牌只在正文里有意义，导出期才解析）
        card = _CARD_IMG_TOKEN_RE.sub("", result.get("card_summary", ""))
        conn.execute(
            "INSERT INTO articles (topic_id, card_summary, body_md, credibility_notes,"
            " image_refs, image_plan, model_meta, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (t["id"], strip_html(card)[:200],
             body_md, t["check_notes"],
             json.dumps([r["image_url"] for r in rows if r["image_url"]][:3]),
             (json.dumps({"kept": []}) if all_junk and not numbered
              else _parse_image_plan(result, numbered)),
             json.dumps({"role": "writer", "elapsed_s": round(time.time() - t0, 1),
                         "material_chars": material_total,
                         **({"images_reviewed": len(numbered)} if numbered else {}),
                         **({"images_all_junk": True} if all_junk else {})}),
             utcnow_iso()))
        conn.commit()
        if own:
            ft_refs[own["id"]] -= 1
        # 原文用完即删（省磁盘；断点续跑安全——写失败时文件保留供重试）；
        # 但仅当没有其它待写选题还把它当主论文时才删（引用计数归零）
        if fulltext and own and ft_refs.get(own["id"], 0) <= 0:
            discard_paper_fulltext(conf, fulltext.keys())
        written += 1
    return {"written": written}
