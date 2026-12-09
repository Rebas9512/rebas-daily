# 运维手册（Operations）

> 面向运营者的完整操作参考。项目介绍与架构见仓库根 [README](../README.md)。

## 日常操作

```bash
source .venv/bin/activate     # 或直接用 .venv/bin/rebas
rebas collect                 # 采集（建议每天早晚各一次；--force 忽略间隔）
rebas enrich                  # 外部指标增补（OpenAlex 作者 h 指数等；publish 也会自动跑）
rebas publish                 # 出刊：增补→粗筛→主编→取材→背景调查→核查→撰写→渲染→瘦身
rebas render                  # 只重渲染（改前端/样式后，零 token；全量重建）
rebas status                  # 池子与配置状态
rebas backfill --date X       # arXiv 按日回填（调画像关键词后的后悔药）
rebas prune --days 7          # 手动瘦身（publish 尾部也会自动跑）
```

本地预览：直接打开 `site/index.html`，或 `cd site && python3 -m http.server 8000`。

## 结构速览

- `config/config.toml` —— 全局配置（llm 后端与角色型号、出刊参数；`boards` = 在出的板块，`retired_boards = { 板块 = "停刊日" }` = 退役板块（停刊日前的往期照常渲染、不进导航；2026-12-08 起数据/量化停刊）；`feature_cap` / `brief_cap` = 每板块专题（含头条）/速览上限，代码兜底，经典栏目不占名额；`site_keep_days=7` 往期完整页面保留一周，更早进归档存目——渲染期策略，调大重渲染可找回；`classic_board="art"` =《经典鉴赏》栏目：该板块每日一件经典作品，周一至五油画/周末自由，classic 角色联网提名 + Wikipedia 直图闸门，拿不到图换作品重提最多 3 次，""=关闭；**防重复（2026-09-02/03 定稿，清单导流+规则保证双层）**：与规则同源同窗的已鉴赏清单喂给提名模板做导流（省盲提撞窗的试错调用）；`classic_dedupe_days`（缺省 180，admin 可调）滑窗内艺术+设计两栏目合并的身份集 × 四条规则——作品名归一键 / thread_key / 原始 wiki URL / 重定向解析后的规范 wiki URL（换译名、别名、条目名都认得出来），命中即退回重提（上限 5 次）；窗口外允许再登；`classic_reset_dates = { 板块 = "日期" }` = 栏目系列重置：该板块早于此日期的栏目选题不计入身份集（历史"清零"允许重做旧选题，数据零改动、删键即恢复；按 topic 板块判定，另一栏目引用过的作品不受影响）；栏目规则文本在 `config/prompts/editor_classic.md` 可编辑；`classic_design_board="design"` = 设计版《经典鉴赏》（2026-08-05）：同款提名与图片闸门，门类按星期轮换（产品/建筑/平面/家具/交通工具、周末自由），规则文本在 `config/prompts/editor_classic_design.md`，""=关闭；两版鉴赏的撰写走导览员专用模板（`writer_classic_art.md` / `writer_classic_design.md`，不注入新闻向 style.md）；`classic_paper_board="academic"` =《经典重读》栏目：淡日供给——收尾批（--refill）该板块零专题时，classic 角色提名一篇突破性经典论文，闸门=arXiv API 题录核对 + 真实抓到全文（落 paper_cache，fetch 不双抓），拿不到换一篇最多 3 次，成题即淡日头条、全文精读，""=关闭；规则文本在 `config/prompts/editor_classic_paper.md`；`editor_sibling_boards = [["tech","finance"],["design","art"]]` = 兄弟版面（2026-11-13）：组内主编选题时互相看到对方本期已定选题，同一事件只上一个版面——后选方（批次顺序：艺术批 1 先于设计，科技同批先于商业）拿到对方清单与重复禁令，先选方拿到对方定位、主线更贴合对方的事件让给对方；代码兜底丢弃 thread_key/标题与对方完全相同的选题（editor stats 记 `sibling_topics`/`sibling_dup_dropped`），[]=关闭）
- `config/sources.toml` —— 信息源定义（enabled 开关随时增删；可选 `fallback_type`/`fallback_endpoint` = 备用通道，主通道抓取出错同轮改走备用端点、解析器可跨类型复用，HN 两源→hnrss.org 是首例）。**报错自修复**（2026-07-09）：错误重试节律梯——首错下一轮 collect 立即重试、连败 2~7 半间隔加密探测、≥8 回正常间隔；`fetch_state.error_streak` 连败计数进 admin 徽章（`error ×N`）；endpoint 被重定向时日志提示更新配置（dieline 301 类）
- `config/profiles/*.toml` —— 板块兴趣画像；`[reader]` 段 = 读者画像与**背调切入角度**（assumed=已掌握 / explain=要铺垫）：技术板块角度=概念解释，商业/艺术=背景故事，调角度直接改画像文本
- `config/prompts/*.md` —— agent 提示词模板（string.Template `$` 占位符，改文风不动代码）；**style.md = 全刊文风单点调节**；researcher*.md = 背景调查（含 30 天往期查阅两轮协议 + **调查补充**：仅标题级的新闻/repo 选题、以及原文精读拿不到的论文（付费墙顶刊无预印本，以取材期缓存为准）标注【需调查补充】，背调联网搜索补事实细节，`research_facts_max=0` 关闭；搜索走 `[llm] search_roles`，须写在 `[llm.roles]` 表头之前）；researcher_story.md = 背调第二条 lane（**故事素材**：经典鉴赏题恒查、新闻专题也查，速览与论文题不查，联网搜轶事/来龙去脉/文化回响，`research_stories_max=0` 关闭）；**相关盘口**（2026-09-02，facts lane 内）= 新闻/时效类选题标注【可配盘口】，agent 从刊内盘口快照池（Polymarket/Kalshi 近 36h 条目按交易量取前 24）挑直接相关的盘当辅助信源——只回池内编号+一句关联，赔率快照由代码逐字回填不过背景审核，`research_odds_max=0` 关闭、`research_odds_boards` 定注入板块；checker_background.md = 背景审核（概念宁删勿留，facts 按新闻口径放宽，stories 做 fact check + 策展——大原则=精彩度，离题但精彩可留，又不相关又平淡才删，**宁留勿删**）
- `src/rebas/collect/` —— 十二类采集器（rss/gnews/arXiv/HF×2/HN/GH/期刊×2/Reddit/X 镜像/Truth 归档；HTTP 用 urllib 封装，**勿换 httpx**——Cloudflare 按 TLS 指纹拦；新源冒烟用生产同款客户端，curl 通过≠urllib 可用）
- `src/rebas/llm/` —— 模型抽象层（codex_cli 主力 / openai_api 预留）
- `src/rebas/agents/` + `pipeline.py` —— 出刊各阶段 + 编排（issues.status 断点续跑）
- `src/rebas/render/export.py` —— SQLite → `web/data/*.json` 数据契约 + 调 Astro 构建；构建期 LaTeX→MathML
- `web/` —— 前端（Astro + TS，零 JS 渲染 + PWA；渐进增强仅 SW 注册与移动端分享键两处）→ `site/`；设计 token 在 `web/src/styles/global.css`；**`build.inlineStylesheets="always"` 必须保留**（否则 file:// 直开与子路径托管全裂）；艺术/设计板块多图排版（`raw_items.image_urls` 图库 ≥2 时导出 `images`，头条/专题卡/报道页多图版式，其余板块单图）；`[publish] image_review_boards` 板块（除学术外全板块；art/design 外按单图口径只挑头图、候选 ≤4 张）的撰写调用附候选图（codex -i 多模态），候选按条目 og:image/feed 单图在前、页面图库在后，writer 审选落 `articles.image_plan`——kept 即展示集（空=无图版式），正文 `![图注](IMG编号)` 令牌在导出期转内联 figure
- `data/rebas.sqlite` —— 原始池 + 管线产物（gitignored）；`data/paper_cache/` = 精读原文临时缓存、`data/image_cache/` = 撰写期审选图临时下载（都是 writer 用完即删，prune 兜底清扫）
- `.codex/`、`.secrets/` —— 凭证（gitignored，chmod 700）

## 云端部署（四主批 + 兜底批备刊模型）

**架构**：站点 = Cloudflare Pages 免费层（wrangler 直传）；管线 = $5-7/月 VPS（**零入站端口**——只出站抓源/调 LLM/推 Pages）。

刊物日历按达拉斯（`timezone=America/Chicago`）。白天四批备**明日刊**（每批 ≈20-30 次 LLM 调用，各占订阅的一个 5h 额度窗口），达拉斯 00:00 零 token render 翻牌上线：

| 达拉斯时刻 | 批次 | 内容 |
|---|---|---|
| 00:01 | 批1 | 翻牌今日刊 + 自愈补齐 + 部署 + 备明日（学术+艺术，慢内容） |
| 05:00 | 批2 | 备明日（开源；`--boards` 累积带上批1板块=顺延其未完成的） |
| 10:00 | 批3 | 备明日（设计；累积带上批1-2板块） |
| 15:00 | 批4 | 备明日（科技+商业=美股收盘后最鲜）+ 全板块收尾扫尾 + **补充轮**（--refill：前三批备的板块若选题 < refill_min_topics，用白天新采集的候选补选不重复的新选题；选题够则不动） |
| 20:00 | 批5 | **兜底收尾**=批4的重试：批4因额度耗尽/中途失败没做完时，从状态断点补完剩余并推进状态；一切正常时零 token 空转（实测 0.7 秒） |

批4/批5 收尾后各做一次 `render` + 部署（零 token，内容受发布闸门保护与当日一致）——**白天同步的前端改动当天上线**，不用等次日批1翻牌；批1 的部署职责不变（翻牌=内容更新）。

机制：`publish --boards a,b` = 部分模式（只跑指定板块、不推进状态不渲染）；收尾批幂等扫尾 + `--refill` 补充轮兜底薄板块；导出层发布闸门只出 `issue_date ≤ 达拉斯今天` 的期次。**顺延/兜底不做显式额度检测**：靠 issue 状态检查点 + 板块级幂等守卫——做过的零 token 跳过，没做完的自动重试。

**额度**：Plus 订阅有两道额度——5 小时窗（`rate_limits.primary`）和**周窗**（`secondary`，10080 分钟，重置时刻按账号固定）。五批节律只照顾 5h 窗；周窗用满后所有批次都会挂，报错 `try again at <日期>` 能看出是哪一道。额度按 Codex 官方 token 计价消耗（输入 / 缓存 / 输出分别计价，各模型单价差几倍到几十倍），所以控额度靠三件事：角色分档（`[llm.roles]`：判断与长文 6.2-sol、执行层 6.1-terra、粗筛 6-luna）、篇数上限（`feature_cap` / `brief_cap`）、联网检索预算（`search_rules.md`）。查去向：VPS `.codex/sessions/**/*.jsonl` 每轮 `token_count` 事件带 primary / secondary 的 `used_percent` 与 token 明细，逐次差分即可归因到角色和批次。

**周额度用满后的补刊**：批1 只自愈"今天"、批2~5 只备"明天"，重置前后的期次不会自动补，要手动。做法：VPS 用 backup API 快照 → 本机另一份 Codex 凭证在 worktree 里跑 `publish --date <日期>`（去掉 render）→ `scripts/backfill_diff.py` 逐表 diff 出 delta → VPS 持 `cron.lock` 跑 `scripts/backfill_apply.py` 定点写回（新增的合成条目重映射 id、只更新改了的列、有删除行即中止）→ `publish --date <日期>` 走 render 并部署。只缺少量稿子时，定点插入 articles + `rebas render` 即可，`render` 不拿锁。

**慢车道采集**（每小时 :25，独立 cron）：`rebas collect --paced` 只跑 `pace_seconds > 0` 的源，串行抓取、源间隔 pace 秒——Reddit 等按 IP 严格限速的源（实测 ~1 请求/分钟，连发即 429）绝不能进批次采集的 8 线程并发池。到期判定与常规源共用 fetch_interval（Reddit 源 6h → 每天 4 次滴灌）；独立 `data/paced.lock`（批次的 cron.lock 会被 LLM 长任务占数小时，慢车道不等它）；日志 `data/logs/paced.log`。候选照常入池，出刊管线零感知。新增慢车道源只需在 sources.toml 配 `pace_seconds`。

**部署三步**（脚本在 `scripts/`，Ubuntu 24.04）：
1. 本机首次搬家：`scripts/vps_sync.sh --with-secrets root@<ip>`（之后日常推代码不带 `--with-secrets`——VPS 是数据与凭证唯一正本）
2. VPS 一键就绪：`bash /opt/rebas_daily/scripts/vps_bootstrap.sh`（时区/Node 22/codex+wrangler/venv/冒烟/装 crontab，幂等）
3. Cloudflare API Token（Pages:Edit）+ Account ID 追加进 `.secrets/.env`；跑 `bash scripts/cron_batch.sh 4` 验证全链路

监控：healthchecks.io 建 4 个 check（`rebas-batch-1..4`，Period 1d / Grace 1h），crontab 设 `HEALTHCHECK_URL=https://hc-ping.com/<ping-key>/rebas-batch-`（末尾连字符；勿用单 check UUID 直拼——批号会被判成失败退出码）。批 5 是批 4 的兜底重试，脚本让它共用 `rebas-batch-4`：批 4 失败告警后批 5 兜底成功即把该 check 打回 UP，不需要第 5 个 check。

## 接 cron / 运维须知

- **时钟**：发布闸门与 issue_date 都按达拉斯；闸门放行条件 `status∈(written,rendered) 且 date≤今天`——提前翻牌需临时把渲染时钟拨到更早的时区跑一次 build_site
- **环境**：cron 精简 PATH → crontab 导出 PATH 或设 `REBAS_NPM`；`PYTHONUTF8=1` 防中文日志编码崩；`PROJECT_ROOT` 按包路径推断，仅对 editable 安装成立
- **自愈**：publish 有进程锁；date 缺省自动续跑最近未完成期次；`--force-stage X` 级联清理该阶段及下游产物后重跑；**force-stage 与 --boards 互斥**（清理级联按整期生效）
- **已知限制（Phase 2）**：跨板块去重（url_canonical 全局唯一，正解 item↔board 关联表）；content_hash 已入库未启用

## 待办 / 观察

- [ ] M5 试运行：连跑一周观察（文风稳定性、聚类、跨日去重、订阅额度）
- [ ] 背景调查观察：概念/故事挑选准度、织入自然度、审核 fix/drop 率、follow_up 连续报道实战
- [ ] 周榜生成：设计已定（thread_key 事件线，周日出），攒一周数据后实现
- [ ] enrich 二期：HN 反查 + HF 论文↔仓库联动；alphaXiv upvotes
- [ ] 旧 Jinja 渲染层（`render/site.py` + templates）已停用，可删

测试：`.venv/bin/pytest -q tests/`（200 项）。

## 管理后台（2026-07-05 上线）

VPS 上的编辑部控制台：备稿状态监控、板块画像（关键词/权重/读者画像）与出刊参数在线编辑、报道点赞点踩（反馈池，供后续选题加权算法）。

- 服务：`systemd` 单元 `rebas-admin`（`scripts/rebas-admin.service`），只听 `127.0.0.1:8787`，零入站端口原则不破。
- **常驻服务与代码版本错位**：admin 进程不像管线每次冷启动，代码/配置同步后必须重启——`vps_sync.sh` 尾部已自动 `systemctl try-restart rebas-admin`（2026-07-05 踩坑：旧进程的 `Source` 类读不了带新字段的 `sources.toml`，后台整体 500）。
- 访问（备用，SSH 隧道）：`ssh -L 8787:127.0.0.1:8787 <user>@<vps>`，浏览器开 `http://localhost:8787`。
- 账号：`rebas admin-seed --email <邮箱>`（交互式输密码，scrypt 入库不存明文）；JWT 有效期 180 天，密钥在 `.secrets/admin_jwt.secret`（换密钥即吊销所有已发 token）。
- 正式入口（2026-07-05 已挂通）：**https://admin.rebasdaily.com** —— Cloudflare Tunnel（VPS systemd 服务 `cloudflared`，dash 里 tunnel 名 rebas-admin，Public hostname → `http://localhost:8787`，出站连接不开端口）。可选加固：Zero Trust → Access 给该域套邮箱 OTP 策略做边缘拦截。
- **画像/参数编辑写的是 VPS 上的 config 文件**：改完记得本机跑 `scripts/vps_pull_config.sh <user>@<vps>` 拉回入 git，否则下次 `vps_sync.sh` 会用本地旧版覆盖线上改动。
- 反馈数据在 `feedback` 表（topic_id/vote/updated_at），选题加权算法未实现——先攒信号。

## 流量监控（2026-07-23 上线）

admin「流量」页的双层数据（设计与口径见 `src/rebas/admin/traffic.py` 模块注释）：

- **信标层（真实用户）**：主站 Layout 内联 `sendBeacon` → `https://t.rebasdaily.com/t`
  （Tunnel 第二条 Public hostname，同指 `localhost:8787`）→ `page_views` 表。
  只有执行 JS 的浏览器会发信标 = 真人/爬虫分界线；无 cookie，visitor 为日盐哈希不落原始 IP。
  原始行保留 90 天（`rebas prune` 时聚成 `traffic_daily` 永久留）。
- **zone 对照层（含爬虫）**：`rebas traffic-pull`（cron 批 1 顺带，T+1 数据）→
  `traffic_zone_daily`。需 `.secrets/.env` 配 `CLOUDFLARE_ANALYTICS_TOKEN`
  （自定义 token：Zone.Analytics:Read + Zone.Zone:Read，只圈 rebasdaily.com；
  部署用的 Pages:Edit token 权限不够）。没配则命令静默跳过，监控页少一条对照线。
  **`.secrets/` 不随 vps_sync 同步**——token 要在 VPS 的 `.secrets/.env` 里单独放一份。
- 监控页「真实占比」= 信标 UV ÷ zone UV（按昨日，zone 数据 T+1；zone 日界是 UTC、
  信标日界是刊历时区，两者差几小时属已知口径差，看趋势不看绝对值）。
