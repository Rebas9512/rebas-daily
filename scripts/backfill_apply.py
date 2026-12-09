"""本地补刊工具 2/2：把 backfill_diff.py 出的 delta 定点写回正本库。

用法（VPS，项目根，持 cron.lock）：
  flock -w 120 data/cron.lock .venv/bin/python scripts/backfill_apply.py <delta.json> [库路径]

规则（2026-12-07 实战三次定型）：
- raw_items 新增行（经典栏目的合成条目）不带 id 插入、记 id 映射，再改写新选题的 item_ids——
  快照之后 VPS 照常采集，自增 id 会被新条目占掉；
- 其余表新增行：整数主键显式 id 插入（先断言不冲突），文本主键 INSERT OR IGNORE；issues 行 upsert
  （批次可能已建了空的 pending 行）；
- 修改行只 UPDATE 改了的列，不用 REPLACE（topics 有外键，REPLACE 会连带删掉稿子）；VPS 侧同列
  在快照后也改过的打印出来、以本地为准；
- 出现删除行直接中止（补刊不该删任何东西）。
"""

import json
import sqlite3
import sys


def apply(delta: dict, db_path: str = "data/rebas.sqlite") -> dict:
    c = sqlite3.connect(db_path, timeout=60)
    for t, v in delta.items():
        if v["delete"]:
            raise SystemExit(f"{t} 有删除行，中止")
    idmap: dict[int, int] = {}
    if "raw_items" in delta:
        v = delta["raw_items"]
        cols = v["cols"]
        rest = [x for x in cols if x != "id"]
        for row in v["insert"]:
            r = dict(zip(cols, row))
            hit = c.execute("SELECT id FROM raw_items WHERE url_canonical=? AND board=?",
                            (r["url_canonical"], r["board"])).fetchone()
            if hit:
                idmap[r["id"]] = hit[0]
                continue
            cur = c.execute(f"INSERT INTO raw_items ({','.join(rest)})"
                            f" VALUES ({','.join('?' * len(rest))})", [r[x] for x in rest])
            idmap[r["id"]] = cur.lastrowid

    def remap(js: str) -> str:
        return json.dumps([idmap.get(i, i) for i in json.loads(js)])

    order = ["raw_items", "issues", "topics", "articles"]
    order += [t for t in delta if t not in order]
    conflicts = 0
    for t in order:
        if t not in delta:
            continue
        v = delta[t]
        cols, pk = v["cols"], v["pk"]
        if t != "raw_items":
            for row in v["insert"]:
                r = dict(zip(cols, row))
                if t == "topics":
                    r["item_ids"] = remap(r["item_ids"])
                if t == "issues":
                    c.execute("INSERT OR IGNORE INTO issues (issue_date, kind, status, updated_at)"
                              " VALUES (?,?,?,?)",
                              (r["issue_date"], r["kind"], r["status"], r["updated_at"]))
                    rest = [k for k in cols if k != "issue_date"]
                    c.execute(f"UPDATE issues SET {', '.join(f'{k}=?' for k in rest)}"
                              f" WHERE issue_date=?", [r[k] for k in rest] + [r["issue_date"]])
                    continue
                if pk == ["id"]:
                    if c.execute(f"SELECT 1 FROM {t} WHERE id=?", (r["id"],)).fetchone():
                        raise SystemExit(f"{t} id {r['id']} 已存在，中止")
                    c.execute(f"INSERT INTO {t} ({','.join(cols)})"
                              f" VALUES ({','.join('?' * len(cols))})", [r[k] for k in cols])
                else:
                    c.execute(f"INSERT OR IGNORE INTO {t} ({','.join(cols)})"
                              f" VALUES ({','.join('?' * len(cols))})", [r[k] for k in cols])
        for u in v["update"]:
            where = " AND ".join(f"{k}=?" for k in pk)
            cur = c.execute(f"SELECT {','.join(u['set'])} FROM {t} WHERE {where}",
                            u["key"]).fetchone()
            if cur is None:
                print("  跳过（行已不在）:", t, u["key"])
                continue
            now = dict(zip(u["set"], cur))
            diverged = [k for k in u["set"] if now[k] not in (u["old"][k], u["set"][k])]
            if diverged:
                conflicts += 1
                if conflicts <= 5:
                    print("  VPS 侧也改过（以本地为准）:", t, u["key"], diverged)
            sets = dict(u["set"])
            if t == "topics" and "item_ids" in sets:
                sets["item_ids"] = remap(sets["item_ids"])
            c.execute(f"UPDATE {t} SET {', '.join(f'{k}=?' for k in sets)} WHERE {where}",
                      list(sets.values()) + u["key"])
    c.commit()
    return {"idmap": idmap, "conflicts": conflicts}


if __name__ == "__main__":
    delta = json.load(open(sys.argv[1]))
    out = apply(delta, sys.argv[2] if len(sys.argv) > 2 else "data/rebas.sqlite")
    print("raw_items 新增/映射:", out["idmap"], "| 冲突更新:", out["conflicts"])
    c = sqlite3.connect(sys.argv[2] if len(sys.argv) > 2 else "data/rebas.sqlite")
    for (d,) in c.execute("SELECT issue_date FROM issues ORDER BY issue_date DESC LIMIT 3"):
        st = c.execute("SELECT status FROM issues WHERE issue_date=?", (d,)).fetchone()[0]
        n = c.execute("SELECT t.board, count(*), count(a.id) FROM topics t LEFT JOIN articles a"
                      " ON a.topic_id=t.id WHERE t.issue_date=? GROUP BY t.board", (d,)).fetchall()
        print(d, st, n)
