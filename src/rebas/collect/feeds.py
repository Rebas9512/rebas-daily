"""rss / gnews_rss 采集器（feedparser），含 Google News 真实 URL 解析。"""

from __future__ import annotations

import json
import re
import sqlite3
import urllib.parse

import feedparser

from rebas import db
from rebas.collect.base import (
    HttpClient, all_images, canonicalize_url, content_hash, first_image, is_junk_image,
    parse_date, strip_html,
)
from rebas.config import Source
from rebas.models import RawItem

# 每源每轮最多解析多少个未缓存的 gnews 链接（解析要两次请求，控制节奏，
# 剩余条目下轮继续——feed 里还会在）
GNEWS_RESOLVE_BUDGET = 25

_TS_RE = re.compile(r'data-n-a-ts="([^"]+)"')
_SG_RE = re.compile(r'data-n-a-sg="([^"]+)"')
# batchexecute 响应里内层 JSON 是转义形式（\"garturlres\",\"https://...\"），两种都兼容
_RES_RE = re.compile(r'\\?"garturlres\\?",\\?"(https?://[^"\\]+)')

# Google News 搜索索引会把站点的翻页归档页也收进来（WP 惯例 /page/N，标题是
# 栏目名不是文章题），还原真实 URL 后按路径滤掉
_GNEWS_INDEX_PAGE_RE = re.compile(r"/page/\d+/?$")


def resolve_gnews_url(client: HttpClient, link: str) -> str | None:
    """Google News 跳转 URL → 真实文章 URL（batchexecute 接口，2026-07-03 实测可用）。"""
    m = re.search(r"articles/([^?]+)", link)
    if not m:
        return None
    art_id = m.group(1)
    page = client.get(link)
    ts = _TS_RE.search(page.text)
    sg = _SG_RE.search(page.text)
    if not (ts and sg):
        return None
    inner = (
        '["garturlreq",[["X","X",["X","X"],null,null,1,1,"US:en",null,1,'
        'null,null,null,null,null,0,1],"X","X",1,[1,1,1],1,1,null,0,0,null,0],'
        f'"{art_id}",{ts.group(1)},"{sg.group(1)}"]'
    )
    resp = client.post(
        "https://news.google.com/_/DotsSplashUi/data/batchexecute",
        content=urllib.parse.urlencode({"f.req": json.dumps([[["Fbv4je", inner]]])}),
        headers={"Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"},
    )
    m = _RES_RE.search(resp.text)
    return m.group(1) if m else None


def _entry_image(entry, base_url: str = "") -> str | None:
    """条目配图；相对路径按条目链接补全（Polars 博客等 og/内文图给相对 URL，实际踩坑）。"""
    img = None
    # 两个 media 列表串联遍历（此前 or 短路：media_content 非空但全无 url 时漏 thumbnail）
    for media in [*(entry.get("media_content") or []),
                  *(entry.get("media_thumbnail") or [])]:
        if media.get("url") and not is_junk_image(media["url"]):
            img = media["url"]
            break
    if not img:
        for enc in entry.get("enclosures", []):
            if (str(enc.get("type", "")).startswith("image/") and enc.get("href")
                    and not is_junk_image(enc["href"])):
                img = enc["href"]
                break
    if not img:
        html = ""
        if entry.get("content"):
            html = entry.content[0].get("value", "")
        img = first_image(html or entry.get("summary", ""))
    if img and not img.startswith(("http://", "https://")):
        img = urllib.parse.urljoin(base_url, img) if base_url else None
    return img


def parse_feed(source: Source, data: bytes, *, conn: sqlite3.Connection,
               client: HttpClient, matcher=None, **_) -> tuple[list[RawItem], int]:
    """解析 RSS/Atom feed。返回 (items, 跳过+预筛数)。gnews 源顺带解析真实 URL。

    prefilter 支持（2026-07-09）：全类目源走 RSS 备用通道时按画像关键词预筛
    （hn-frontpage → hnrss.org 场景）。注意 gnews 标题此处尚未去媒体名后缀，
    gnews+prefilter 组合（目前不存在）会拿后缀参与匹配。"""
    parsed = feedparser.parse(data)
    # 0 条目 = feed 已失效的典型形态：端点被 302 到 HTML 页仍回 200（pfn-tech 2026-08
    # 起静默断供两个月才被发现）。抛错进 error 路径，日志 ✗ 可见。gnews 搜索窄查询
    # 偶有合法空结果，豁免。
    if not parsed.entries and source.type != "gnews_rss":
        raise RuntimeError("feed 解析出 0 条（疑似失效：端点被跳转到 HTML 页或改版）")
    items: list[RawItem] = []
    skipped = 0
    budget = GNEWS_RESOLVE_BUDGET
    for entry in parsed.entries:
        link = (entry.get("link") or "").strip()
        title = strip_html(entry.get("title", "")).strip()
        if not link or not title:
            continue
        if source.prefilter and matcher is not None and not matcher.matches(title):
            skipped += 1
            continue
        author = entry.get("author")

        if source.type == "gnews_rss":
            # 标题常带 " - 媒体名" 后缀，去掉；发布方放 author
            publisher = (entry.get("source") or {}).get("title")
            if publisher and title.endswith(f" - {publisher}"):
                title = title[: -len(publisher) - 3].strip()
            author = author or publisher
            real = db.gnews_cache_get(conn, link)
            if real == "":           # 负缓存：解析失败过，不再耗预算（缓存清理后有远期重试）
                skipped += 1
                continue
            if real is None:
                if budget <= 0:
                    skipped += 1     # 本轮预算用完，下轮再解析
                    continue
                budget -= 1
                try:
                    real = resolve_gnews_url(client, link)
                except OSError:      # 网络/HTTP 错误（URLError 含在内）
                    real = None
                if real is None:
                    db.gnews_cache_put(conn, link, "")   # 负缓存，防预算被永久失败链接饿死
                    skipped += 1     # 解析失败不入库，避免污染去重
                    continue
                db.gnews_cache_put(conn, link, real)
            if _GNEWS_INDEX_PAGE_RE.search(urllib.parse.urlsplit(real).path):
                skipped += 1
                continue
            link = real

        content_html = ""
        if entry.get("content"):
            content_html = entry.content[0].get("value", "")
        summary = strip_html(entry.get("summary", ""), limit=2000) or None
        fulltext = None
        if source.content == "fulltext" and content_html:
            fulltext = strip_html(content_html)

        # 正文图库（多图排版）：媒体字段主图作种子拼进正文一起提取，
        # 统一走噪声过滤与同图多尺寸去重（缩略图与原图不重复计）
        image_url = _entry_image(entry, base_url=link)
        gallery_html = content_html or entry.get("summary", "") or ""
        if image_url:
            gallery_html = f'<img src="{image_url}"/>' + gallery_html
        image_urls = all_images(gallery_html, base_url=link)

        items.append(RawItem(
            source_id=source.id,
            board=source.board,
            kind=source.kind,
            url=link,
            url_canonical=canonicalize_url(link),
            title=title,
            author=author,
            published_at=parse_date(
                entry.get("published_parsed") or entry.get("updated_parsed")
            ),
            summary=summary,
            extracted_text=fulltext,
            content_hash=content_hash(title),
            image_url=image_url,
            image_urls=image_urls,
        ))
    return items, skipped


# ---- nitter_rss：X 时间线的 Nitter 类镜像（2026-07-06，慢车道源）----
# 镜像实例易死易换（nitter.net RSS 2026-08-21 起 410 下线，切 rss.xcancel.com）：
# 时间线 feed 里条目 URL 全在镜像域上（/<user>/status/<id>），按主机整体改写回
# x.com——刊物外链与去重键不依赖具体镜像；配图是实例代理 URL 同样不可靠，直接丢弃。
_MIRROR_HOST_RE = re.compile(r"^https?://[^/]+", re.I)
_XCANCEL_BLOCKED_RE = re.compile(r"not yet whitelisted", re.I)


def parse_nitter_rss(source: Source, data: bytes, *, conn=None, client=None,
                     **kw) -> tuple[list[RawItem], int]:
    items, extra = parse_feed(source, data, conn=conn, client=client, **kw)
    # xcancel 拒答形态是 200 占位 feed（"RSS reader not yet whitelisted!"）而非 4xx——
    # 若日后 UA 被移出白名单，不抛错就是纯静默断供。主动抛让它进 error 路径 admin 可见。
    if any(_XCANCEL_BLOCKED_RE.search(it.title or "") for it in items):
        raise RuntimeError("xcancel 占位 feed：RSS 阅读器 UA 不在白名单，源已静默断供")
    for it in items:
        it.url = _MIRROR_HOST_RE.sub("https://x.com", it.url).removesuffix("#m")
        it.url_canonical = canonicalize_url(it.url)
        it.image_url = None
        it.image_urls = []
    return items, extra


# ---- truth_rss：Truth Social 归档站（trumpstruth.org，2026-07-06）----
# feed 标题是占位符（"[No Title] - Post from …"），真实内容在 description。
# 标题换成正文头部，粗筛/主编的候选行才有信息量；纯转发无正文的保持原样
# （粗筛自然低分淘汰）。
def parse_truth_rss(source: Source, data: bytes, *, conn=None, client=None,
                    **kw) -> tuple[list[RawItem], int]:
    items, extra = parse_feed(source, data, conn=conn, client=client, **kw)
    for it in items:
        if it.title.startswith("[No Title]") and it.summary:
            it.title = it.summary[:120]
            it.content_hash = content_hash(it.title)
    return items, extra


# ---- wp_json：WordPress REST API（2026-10-22，printmag）----
# 站点在 nginx 层把整站与 /feed/ 都 403（换 UA 无效，双端同），但 /wp-json/wp/v2/posts
# 照常 200 且带全文——feed 被封的 WP 站的兜底通道。gnews 救不了这类站：只给标题，
# 管线 lazy fetch 原文同样 403。endpoint 写完整 posts URL（带 per_page/_fields）。
def parse_wp_json(source: Source, data: bytes, **_) -> tuple[list[RawItem], int]:
    posts = json.loads(data)
    if not isinstance(posts, list):
        raise RuntimeError(f"wp-json 返回非列表：{str(posts)[:120]}")
    if not posts:
        raise RuntimeError("wp-json 返回 0 篇（疑似失效）")
    items: list[RawItem] = []
    for p in posts:
        link = (p.get("link") or "").strip()
        title = strip_html((p.get("title") or {}).get("rendered", "")).strip()
        if not link or not title:
            continue
        content_html = (p.get("content") or {}).get("rendered", "") or ""
        excerpt = (p.get("excerpt") or {}).get("rendered", "") or ""
        yoast = p.get("yoast_head_json") or {}
        image_url = p.get("jetpack_featured_media_url") or next(
            (img.get("url") for img in yoast.get("og_image") or [] if img.get("url")), None)
        gallery_html = (f'<img src="{image_url}"/>' if image_url else "") + content_html
        date_gmt = p.get("date_gmt")
        items.append(RawItem(
            source_id=source.id,
            board=source.board,
            kind=source.kind,
            url=link,
            url_canonical=canonicalize_url(link),
            title=title,
            author=yoast.get("author"),
            published_at=parse_date(f"{date_gmt}+00:00" if date_gmt else p.get("date")),
            summary=strip_html(excerpt, limit=2000) or None,
            extracted_text=strip_html(content_html) if source.content == "fulltext" and content_html else None,
            content_hash=content_hash(title),
            image_url=image_url,
            image_urls=all_images(gallery_html, base_url=link),
        ))
    return items, 0
