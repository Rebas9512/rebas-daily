"""在 VPS 上只读导出试写用的选题快照（选题行、条目行、线上成稿）。用法：
   .venv/bin/python export_snapshot.py <topic_id> ... > snapshot.json
"""
import json, sqlite3, sys
sys.path.insert(0, "/opt/rebas_daily/src")
from rebas.agents.stages import _resolve_fulltext_arxiv_id, _paper_cache_item

c = sqlite3.connect("file:/opt/rebas_daily/data/rebas.sqlite?mode=ro", uri=True)
c.row_factory = sqlite3.Row
out = []
for tid in map(int, sys.argv[1:]):
    t = c.execute("SELECT * FROM topics WHERE id=?", (tid,)).fetchone()
    ids = json.loads(t["item_ids"])
    rows = [c.execute("SELECT * FROM raw_items WHERE id=?", (i,)).fetchone() for i in ids]
    rows = [r for r in rows if r]
    a = c.execute("SELECT card_summary, body_md, model_meta FROM articles WHERE topic_id=?", (tid,)).fetchone()
    own = _paper_cache_item(rows)
    aid = _resolve_fulltext_arxiv_id(c, own) if own is not None else None
    out.append({"topic": dict(t), "items": [dict(r) for r in rows],
                "article": dict(a) if a else None, "arxiv_id": aid,
                "paper_owner_id": own["id"] if own is not None else None})
json.dump(out, sys.stdout, ensure_ascii=False)
