"""配置加载：config.toml / sources.toml / profiles/*.toml。"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

# 项目根：默认按源码位置推断（editable 安装），可用 REBAS_ROOT 覆盖
PROJECT_ROOT = Path(os.environ.get("REBAS_ROOT", Path(__file__).resolve().parents[2]))
CONFIG_DIR = PROJECT_ROOT / "config"
SECRETS_ENV = PROJECT_ROOT / ".secrets" / ".env"


def load_secrets(path: Path | None = None) -> dict[str, str]:
    """读 .secrets/.env（每行 KEY=VALUE，# 注释）。文件不存在返回空 dict。"""
    env = path or SECRETS_ENV
    secrets: dict[str, str] = {}
    if not env.exists():
        return secrets
    for line in env.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        secrets[k.strip()] = v.strip().strip('"').strip("'")
    return secrets


@dataclass(frozen=True)
class Source:
    id: str
    board: str
    name: str
    type: str                # rss | gnews_rss | hf_papers | hf_models | hn_algolia | gh_trending | reddit_oauth
    endpoint: str
    content: str             # fulltext | abstract | headline
    fetch_interval_hours: int
    enabled: bool = False
    prefilter: bool = False
    paywall: bool = False
    kind: str = "article"     # 条目类型覆盖：期刊 TOC 源设 "paper"（PAPER 标签+沉淀期口径）
    pool_days: int = 0        # 顶刊池：>0 时该源候选在出刊窗保留 N 天（落选不清扫，见 stages._window_clause）
    pace_seconds: int = 0     # 慢车道：>0 = 该源限速严（Reddit ~1请求/分钟/IP），常规 collect 跳过，
                              # 由 collect --paced（专用 cron）串行慢抓、源间隔此秒数
    fallback_type: str = ""       # 备用通道（2026-07-09 自修复兜底）：主通道抓取出错时
    fallback_endpoint: str = ""   # 同轮改走备用端点（解析器按 fallback_type，缺省同主通道）；
                                  # 供给不断、主通道病历（error_streak）照记。""=无备用
    user_agent: str = ""          # 抓 feed 的 UA 覆盖（2026-08-26）：非空时替代全局浏览器 UA。
                                  # xcancel 的 RSS 按阅读器 UA 白名单放行（浏览器 UA 反而拿占位 feed）


@dataclass(frozen=True)
class Interest:
    name: str
    weight: int
    keywords: tuple[str, ...]


@dataclass(frozen=True)
class Profile:
    board: str
    name: str
    interests: tuple[Interest, ...]
    low_priority: tuple[str, ...] = ()
    blocklist: tuple[str, ...] = ()
    # [reader] 读者画像（背景调查阶段用）：assumed=已掌握不解释，explain=需要铺垫的方向。
    # 两者都空 = 该板块读者不需要背景调查（商业/艺术），research 阶段整体跳过。
    reader_assumed: str = ""
    reader_explain: str = ""

    def all_keywords(self) -> tuple[str, ...]:
        """预筛关键词全集（所有 interest 的并集）。"""
        return tuple(kw for it in self.interests for kw in it.keywords)


@dataclass(frozen=True)
class AppConfig:
    timezone: str
    data_dir: Path
    site_dir: Path
    llm_backend: str
    codex_home: Path
    llm_roles: dict
    llm_call_gap: float
    llm_timeout: int
    llm_search_roles: tuple[str, ...]
    llm_nosearch_roles: tuple[str, ...]
    publish_boards: tuple[str, ...]
    retired_boards: dict
    window_hours: int
    paper_settle_hours: int
    screen_batch: int
    screen_min_score: int
    screen_cap: int
    editor_top: int
    feature_cap: int
    brief_cap: int
    brief_length: int
    site_keep_days: int
    paper_fulltext_max_chars: int
    paper_deepread_length: int
    paper_brief_fulltext_max_chars: int
    refill_min_topics: int
    research_facts_max: int
    research_stories_max: int
    research_odds_max: int
    research_odds_boards: tuple[str, ...]
    image_review_boards: tuple[str, ...]
    editor_sibling_boards: tuple[tuple[str, ...], ...]
    classic_board: str
    classic_design_board: str
    classic_paper_board: str
    classic_dedupe_days: int
    classic_reset_dates: dict

    @property
    def db_path(self) -> Path:
        return self.data_dir / "rebas.sqlite"

    @property
    def paper_cache_dir(self) -> Path:
        """专题级论文原文的临时缓存（writer 精读用，用完即删，不进 DB）。"""
        return self.data_dir / "paper_cache"

    @property
    def image_cache_dir(self) -> Path:
        """撰写期图片审选的临时下载目录（附给 codex -i，用完即删，不进 DB）。"""
        return self.data_dir / "image_cache"


def load_config() -> AppConfig:
    raw = tomllib.loads((CONFIG_DIR / "config.toml").read_text(encoding="utf-8"))
    general, llm, publish = raw["general"], raw["llm"], raw["publish"]
    return AppConfig(
        timezone=general["timezone"],
        data_dir=PROJECT_ROOT / general["data_dir"],
        site_dir=PROJECT_ROOT / general["site_dir"],
        llm_backend=llm["backend"],
        codex_home=PROJECT_ROOT / llm["codex_home"],
        llm_roles=dict(llm.get("roles", {})),
        llm_call_gap=float(llm.get("call_gap_seconds", 2.0)),
        llm_timeout=int(llm.get("timeout_seconds", 300)),
        llm_search_roles=tuple(llm.get("search_roles", [])),
        llm_nosearch_roles=tuple(llm.get("nosearch_roles", [])),
        publish_boards=tuple(publish["boards"]),
        retired_boards=dict(publish.get("retired_boards", {})),
        window_hours=int(publish.get("window_hours", 48)),
        paper_settle_hours=int(publish.get("paper_settle_hours", 0)),
        screen_batch=int(publish.get("screen_batch", 50)),
        screen_min_score=int(publish.get("screen_min_score", 3)),
        screen_cap=int(publish.get("screen_cap", 400)),
        editor_top=int(publish.get("editor_top", 80)),
        feature_cap=int(publish.get("feature_cap", 4)),
        brief_cap=int(publish.get("brief_cap", 10)),
        brief_length=int(publish.get("brief_length", 300)),
        site_keep_days=int(publish.get("site_keep_days", 7)),
        paper_fulltext_max_chars=int(publish.get("paper_fulltext_max_chars", 40_000)),
        paper_deepread_length=int(publish.get("paper_deepread_length", 1800)),
        paper_brief_fulltext_max_chars=int(
            publish.get("paper_brief_fulltext_max_chars", 12_000)),
        refill_min_topics=int(publish.get("refill_min_topics", 6)),
        research_facts_max=int(publish.get("research_facts_max", 0)),
        research_stories_max=int(publish.get("research_stories_max", 0)),
        research_odds_max=int(publish.get("research_odds_max", 0)),
        research_odds_boards=tuple(publish.get("research_odds_boards",
                                               ["finance", "tech"])),
        image_review_boards=tuple(publish.get("image_review_boards",
                                              ["art", "design"])),
        editor_sibling_boards=tuple(tuple(str(b) for b in group) for group in
                                    publish.get("editor_sibling_boards", [])),
        classic_board=str(publish.get("classic_board", "")),
        classic_design_board=str(publish.get("classic_design_board", "")),
        classic_paper_board=str(publish.get("classic_paper_board", "")),
        classic_dedupe_days=int(publish.get("classic_dedupe_days", 180)),
        classic_reset_dates={str(k): str(v) for k, v in
                             dict(publish.get("classic_reset_dates", {})).items()},
    )


def pooled_source_groups() -> dict[int, list[str]]:
    """顶刊池源（pool_days > 0）按天数分组——出刊扩窗、清扫豁免、瘦身豁免共用一个口径。"""
    groups: dict[int, list[str]] = {}
    for s in load_sources():
        if s.enabled and s.pool_days > 0:
            groups.setdefault(s.pool_days, []).append(s.id)
    return groups


def load_sources(enabled_only: bool = False) -> list[Source]:
    raw = tomllib.loads((CONFIG_DIR / "sources.toml").read_text(encoding="utf-8"))
    sources = [Source(**entry) for entry in raw["source"]]
    if enabled_only:
        sources = [s for s in sources if s.enabled]
    return sources


def load_profile(board: str) -> Profile:
    raw = tomllib.loads((CONFIG_DIR / "profiles" / f"{board}.toml").read_text(encoding="utf-8"))
    interests = tuple(
        Interest(name=i["name"], weight=i["weight"], keywords=tuple(i["keywords"]))
        for i in raw.get("interest", [])
    )
    reader = raw.get("reader", {})
    return Profile(
        board=raw["board"]["id"],
        name=raw["board"]["name"],
        interests=interests,
        low_priority=tuple(raw.get("low_priority", {}).get("keywords", [])),
        blocklist=tuple(raw.get("blocklist", {}).get("keywords", [])),
        reader_assumed=reader.get("assumed", "").strip(),
        reader_explain=reader.get("explain", "").strip(),
    )
