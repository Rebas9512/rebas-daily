"""防御性写作计量：按类别统计每千字出现次数。用法：
   python defense_lint.py <run目录或snapshot.json> [...]   （json 时统计线上旧稿）
"""
import glob, json, re, sys
CATS = {
    "保险限定": r"可能|或许|也许|在一定程度上|某种程度上|某种意义上|或将|有望|大概率|不排除",
    "否定划界": r"并不意味着|不意味着|不等于|并不等于|不能(据此|简单地?|直接)?(认为|说明|证明|推出|断定|视为|当作|理解为)|不足以|未必|并不能|无法证明|不代表|不必然",
    "待定收尾": r"仍有待|有待观察|有待验证|仍需(时间)?(检验|验证|观察)|尚待|尚不清楚|还不清楚|尚无法|仍不清楚|仍未(查明|确认|知)|还无法|能否.{0,25}(仍|还|尚)",
    "声明句": r"需要(指出|说明|强调|提醒)|值得注意|必须说明|应当指出|需要注意的是|要说明的是",
    "来源限定": r"(自测|自述|自称|单方面|一面之词|尚未经?(独立)?(验证|复现|核实|证实))",
    "端水转折": r"不过|然而|但同时|与此同时，?也",
}
def score(text):
    n = max(len(text), 1)
    return {k: len(re.findall(p, text)) for k, p in CATS.items()}, n
def bodies(src):
    if src.endswith(".json"):
        return {x["topic"]["id"]: (x.get("article") or {}).get("body_md") or "" for x in json.load(open(src))}
    out = {}
    for f in glob.glob(f"{src}/*.json"):
        x = json.load(open(f)); w = x.get("write") or {}
        out[x["topic_id"]] = (w.get("out") or {}).get("body_md") or ""
    return out
if __name__ == "__main__":
    only = None
    args = [a for a in sys.argv[1:] if not a.startswith("--only=")]
    for a in sys.argv[1:]:
        if a.startswith("--only="): only = {int(x) for x in a[7:].split(",")}
    print(f"{'来源':28}{'字数':>7}" + "".join(f"{k:>7}" for k in CATS) + f"{'合计/千字':>9}")
    for src in args:
        b = bodies(src)
        if only: b = {k: v for k, v in b.items() if k in only}
        tot = {k: 0 for k in CATS}; chars = 0
        for t in b.values():
            s, n = score(t); chars += n
            for k in CATS: tot[k] += s[k]
        per = {k: tot[k] * 1000 / max(chars, 1) for k in CATS}
        print(f"{src[-28:]:28}{chars:>7}" + "".join(f"{per[k]:>7.1f}" for k in CATS) + f"{sum(per.values()):>9.1f}")
