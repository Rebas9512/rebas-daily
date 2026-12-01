"""codex_cli 后端：经 Codex CLI 无头模式消化 ChatGPT 订阅额度。

调用方式（2026-07-03 实测可用，2026-11-13 提示词改走 stdin）：
  CODEX_HOME=<项目>/.codex codex exec --skip-git-repo-check -s read-only \
      --output-last-message <tmp> -m <model> -   < prompt

提示词经 stdin 传入（PROMPT 参数写 "-"）：原先作为命令行参数，Linux 单个参数上限
128KB（MAX_ARG_STRLEN），11-13 刊财经头条聚合 70 条报道、材料 10 万字，writer 提示词
超限 → OSError: Argument list too long，连挂批 4/批 5/次日批 1 自愈，整期停在 checked。
stdin 无长度上限；顺带堵住"继承父进程 stdin、ssh 下等输入卡死"的老坑。
"""

from __future__ import annotations

import glob
import logging
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from rebas.config import AppConfig
from rebas.llm.base import LLMError

log = logging.getLogger(__name__)

_RATE_LIMIT_MARKERS = ("rate limit", "429", "too many requests", "usage limit")
_RATE_LIMIT_BACKOFF = 300  # 撞限速后等 5 分钟再试一次


def find_codex_bin() -> str:
    path = shutil.which("codex")
    if path:
        return path
    candidates = sorted(glob.glob(
        os.path.expanduser("~/.vscode/extensions/openai.chatgpt-*/bin/linux-x86_64/codex")
    ))
    if candidates:
        return candidates[-1]
    raise LLMError("找不到 codex 二进制（PATH 与 VSCode 扩展目录均无）")


class CodexBackend:
    def __init__(self, conf: AppConfig, roles: dict[str, str], *,
                 call_gap: float = 2.0, timeout: int = 300,
                 search_roles: tuple[str, ...] = (), nosearch_roles: tuple[str, ...] = ()):
        self.codex_home = conf.codex_home
        self.roles = roles
        self.call_gap = call_gap
        self.timeout = timeout
        # 联网搜索角色（背调查新闻用）：-c tools.web_search=true，多轮检索耗时 → 超时放宽 2 倍
        self.search_roles = frozenset(search_roles)
        # 禁搜角色（2026-12-01）：codex 默认对所有角色都开着网页搜索，模型会自发去搜；
        # 只关 web_search 还会借 apps 连接器的 search_service 绕过（实测），两个一起关。
        # 只给真会乱搜的角色用：改了工具清单，codex 公共前缀的跨会话缓存会断，
        # 单轮调用每次反而多 ~3k 未缓存输入
        self.nosearch_roles = frozenset(nosearch_roles) - self.search_roles
        self.bin = find_codex_bin()
        self._last_call = 0.0

    def _throttle(self) -> None:
        wait = self._last_call + self.call_gap - time.monotonic()
        if wait > 0:
            time.sleep(wait)

    def _mark_call_done(self) -> None:
        # gap 从调用返回时刻起算——按开始时刻算的话单次调用普遍超过 gap，节流形同虚设
        self._last_call = time.monotonic()

    def complete(self, prompt: str, *, role: str = "default", images=()) -> str:
        model = self.roles.get(role) or self.roles.get("default")
        search = role in self.search_roles
        nosearch = role in self.nosearch_roles
        timeout = self.timeout * 2 if search else self.timeout
        # 限速与超时各有一次重试额度（互不占用）
        rate_limited = timed_out = False
        while True:
            self._throttle()
            with tempfile.NamedTemporaryFile(
                mode="r", suffix=".txt", prefix="rebas_llm_", delete=False
            ) as tmp:
                out_path = Path(tmp.name)
            try:
                proc = subprocess.run(
                    [self.bin, "exec", "--skip-git-repo-check", "-s", "read-only",
                     *(["-c", "tools.web_search=true"] if search else []),
                     *(["-c", 'web_search="disabled"', "-c", "features.apps=false"]
                       if nosearch else []),
                     # 图片附件（撰写期图片审选）：-i 按顺序附图，与提示词编号对应
                     *(x for p in images for x in ("-i", str(p))),
                     "--output-last-message", str(out_path),
                     # "-"=从 stdin 读提示词（见模块说明）；必须在 -i 之后隔着其它选项，
                     # 否则会被 -i 的多值参数当成图片路径吞掉
                     *(["-m", model] if model else []), "-"],
                    input=prompt,
                    capture_output=True, text=True, timeout=timeout,
                    env={**os.environ, "CODEX_HOME": str(self.codex_home)},
                )
                if proc.returncode == 0:
                    text = out_path.read_text(encoding="utf-8").strip()
                    if text:
                        return text
                    raise LLMError(f"codex 正常退出但无输出（role={role}）")
                stderr = (proc.stderr or "").lower()
                if not rate_limited and any(m in stderr for m in _RATE_LIMIT_MARKERS):
                    rate_limited = True
                    time.sleep(_RATE_LIMIT_BACKOFF)   # 限速 → 长退避重试一次
                    continue
                raise LLMError(
                    f"codex exec 失败（role={role}, rc={proc.returncode}）: "
                    f"{(proc.stderr or '')[-300:]}"
                )
            except subprocess.TimeoutExpired:
                # 上游偶发卡流：首段推理后整段静默、被杀后才吐出合法结果（10-12/10-22
                # rollout 实证，同窗正常调用 ≤135s）——非内容问题，立即重跑一次
                if timed_out:
                    raise LLMError(f"codex exec 超时（>{timeout}s, role={role}，已重试）") from None
                timed_out = True
                log.warning("[llm] codex exec 超时（>%ss, role=%s），立即重试一次", timeout, role)
            finally:
                self._mark_call_done()
                out_path.unlink(missing_ok=True)
