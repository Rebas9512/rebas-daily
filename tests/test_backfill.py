"""本地补刊工具（scripts/backfill_diff.py + backfill_apply.py）往返测试：
快照 → 本地成品（新选题/稿子/经典合成条目/条目状态）→ delta → 写回一份"快照后 VPS 又采集了新条目"
的正本库，结果应与本地成品一致：合成条目重映射 id、item_ids 跟着改、只更新改了的列、issues upsert。"""

import importlib.util
import json
import shutil
import sqlite3
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _snapshot(tmp_path):
    from rebas import db as database
    p = tmp_path / "snap.sqlite"
    conn = database.init_db(p)
    conn.execute("INSERT INTO issues (issue_date, kind, status, updated_at)"
                 " VALUES ('2026-01-02','daily','pending','x')")
    for i in range(3):
        conn.execute("INSERT INTO raw_items (source_id, board, url, url_canonical, title,"
                     " fetched_at, status) VALUES ('s','tech',?,?,?,'x','new')",
                     (f"http://a/{i}", f"http://a/{i}", f"条目{i}"))
    conn.commit()
    conn.close()
    return p


def test_backfill_roundtrip(tmp_path):
    diff_mod, apply_mod = _load("backfill_diff"), _load("backfill_apply")
    snap = _snapshot(tmp_path)
    local = tmp_path / "local.sqlite"
    shutil.copy(snap, local)
    # 本地跑出：条目状态变化、一个经典合成条目、选题+稿子、期次推进
    c = sqlite3.connect(local)
    c.execute("UPDATE raw_items SET status='selected' WHERE id=1")
    c.execute("INSERT INTO raw_items (source_id, board, url, url_canonical, title, fetched_at)"
              " VALUES ('classic-art','art','w','w','经典','x')")
    classic_id = c.execute("SELECT max(id) FROM raw_items").fetchone()[0]
    c.execute("INSERT INTO topics (issue_date, board, title, thread_key, item_ids, decision,"
              " created_at) VALUES ('2026-01-02','art','经典题','classic-x',?,'feature','x')",
              (json.dumps([classic_id]),))
    tid = c.execute("SELECT max(id) FROM topics").fetchone()[0]
    c.execute("INSERT INTO articles (topic_id, card_summary, body_md, created_at)"
              " VALUES (?, '卡', '正文', 'x')", (tid,))
    c.execute("UPDATE issues SET status='written' WHERE issue_date='2026-01-02'")
    c.commit()
    c.close()
    delta = diff_mod.diff(str(snap), str(local))
    assert set(delta) == {"raw_items", "topics", "articles", "issues"}
    assert delta["raw_items"]["update"][0]["set"] == {"status": "selected"}   # 只记改了的列

    # 正本：快照后 VPS 又采集了一条（占掉本地合成条目的 id），并改了别的列
    live = tmp_path / "live.sqlite"
    shutil.copy(snap, live)
    v = sqlite3.connect(live)
    v.execute("INSERT INTO raw_items (id, source_id, board, url, url_canonical, title, fetched_at)"
              " VALUES (?, 's','tech','http://v','http://v','VPS 新采集','x')", (classic_id,))
    v.execute("UPDATE raw_items SET signals='{\"x\":1}' WHERE id=1")
    v.commit()
    v.close()
    out = apply_mod.apply(delta, str(live))
    assert out["idmap"][classic_id] != classic_id and out["conflicts"] == 0

    v = sqlite3.connect(live)
    new_id = out["idmap"][classic_id]
    assert v.execute("SELECT title FROM raw_items WHERE id=?", (new_id,)).fetchone()[0] == "经典"
    assert v.execute("SELECT title FROM raw_items WHERE id=?", (classic_id,)).fetchone()[0] == "VPS 新采集"
    assert json.loads(v.execute("SELECT item_ids FROM topics WHERE id=?", (tid,)).fetchone()[0]) == [new_id]
    assert v.execute("SELECT status, signals FROM raw_items WHERE id=1").fetchone() == ("selected", '{"x":1}')
    assert v.execute("SELECT body_md FROM articles WHERE topic_id=?", (tid,)).fetchone()[0] == "正文"
    assert v.execute("SELECT status FROM issues WHERE issue_date='2026-01-02'").fetchone()[0] == "written"


def test_backfill_apply_refuses_deletes(tmp_path):
    diff_mod, apply_mod = _load("backfill_diff"), _load("backfill_apply")
    snap = _snapshot(tmp_path)
    local = tmp_path / "local.sqlite"
    shutil.copy(snap, local)
    c = sqlite3.connect(local)
    c.execute("DELETE FROM raw_items WHERE id=2")
    c.commit()
    c.close()
    with pytest.raises(SystemExit, match="删除行"):
        apply_mod.apply(diff_mod.diff(str(snap), str(local)), str(snap))
