"""本地补刊工具 1/2：快照 vs 本地跑完的库，逐表 diff → delta.json。

用法：python scripts/backfill_diff.py <快照.sqlite> <本地成品.sqlite> <delta.json>

周额度用满时的补刊流程（见 docs/OPERATIONS.md「周额度用满后的补刊」）：VPS 用 backup API
快照 → 本机 worktree 用另一份 Codex 凭证跑 `publish --date <日期>`（去掉 render）→ 本脚本出
delta → VPS 持 cron.lock 跑 backfill_apply.py 定点写回 → `publish --date <日期>` 走 render。

delta 结构：每张有变化的表 {pk, cols, insert: [整行], update: [{key, set: {列: 新值}, old: {列: 旧值}}],
delete: [主键]}。修改行只记改了的列（写回时只 UPDATE 这些列，不碰 VPS 侧别的列）。
"""

import json
import sqlite3
import sys


def diff(snap: str, new: str) -> dict:
    a = sqlite3.connect(f"file:{snap}?mode=ro", uri=True)
    b = sqlite3.connect(f"file:{new}?mode=ro", uri=True)
    delta = {}
    for (t,) in b.execute("SELECT name FROM sqlite_master WHERE type='table'"
                          " AND name NOT LIKE 'sqlite_%'"):
        info = list(b.execute(f"PRAGMA table_info({t})"))
        cols = [r[1] for r in info]
        pk = [r[1] for r in sorted(info, key=lambda r: r[5]) if r[5] > 0] or ["rowid"]
        sel = f"SELECT {','.join(pk)}, {','.join(cols)} FROM {t}"
        da = {tuple(r[:len(pk)]): r[len(pk):] for r in a.execute(sel)}
        db_ = {tuple(r[:len(pk)]): r[len(pk):] for r in b.execute(sel)}
        ins = [list(db_[k]) for k in db_ if k not in da]
        upd = [{"key": list(k),
                "set": {c: y for c, x, y in zip(cols, da[k], db_[k]) if x != y},
                "old": {c: x for c, x, y in zip(cols, da[k], db_[k]) if x != y}}
               for k in db_ if k in da and da[k] != db_[k]]
        dele = [list(k) for k in da if k not in db_]
        if ins or upd or dele:
            changed = sorted({c for u in upd for c in u["set"]})
            print(f"{t:20} insert {len(ins):4} update {len(upd):5} delete {len(dele):3}"
                  f"  pk={pk} cols={changed}")
            delta[t] = {"pk": pk, "cols": cols, "insert": ins, "update": upd, "delete": dele}
    return delta


if __name__ == "__main__":
    snap, new, out = sys.argv[1:4]
    json.dump(diff(snap, new), open(out, "w"), ensure_ascii=False)
    print("written", out)
