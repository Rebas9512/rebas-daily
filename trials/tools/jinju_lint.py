"""金句计数：AI 写作里过密的金句式说法（用户 11-29 提出）。不计入防御分。
用法：python jinju_lint.py [--show] <run 目录> ...
- 问句标题：标题或小标题以问号结尾
- 段尾反问：段落最后一句是问句（开篇立问题那一段除外）
- 拟人警句：让物件开口替作者下结论（说不上来 / 给不出答案 / 说明不了 / 回答不了 / 作证……）
- 至于收尾：段落最后一句以"至于"开头（每篇第一次不计）
- 总结收尾：段落最后一句是"……才是……""……一样实在""……比……多了"一类压缩句
- 宣告判断：我们认为 / 在我们看来 / 本刊认为"""
import json, re, sys, glob, os

PERSON = r"(说不上来|说不清楚?|给不出(答案|回答)?|说明不了|回答不了|答不上来|不会告诉|替[^。，]{1,8}作了?[半个]?证|自己会说话|会说话)"
SUMUP = r"(才是|才算|一样实在|比[^。，]{1,14}多了|终于[^。，]{0,10}了|也就[^。，]{1,10}了|就这样)"

def split_sent(p):
    return [x.strip() for x in re.split(r"(?<=[。！？?])", p) if x.strip()]

def analyze(b):
    lines = b.split("\n")
    heads = [l for l in lines if l.startswith("#")]
    paras = [l.strip() for l in lines if l.strip() and not l.startswith(("#", "|", "```", "$$", "!", "*")) and len(l.strip()) > 15]
    c = {"小标题": sum(1 for h in heads if h.startswith("##")),
         "问句标题": sum(1 for h in heads if h.rstrip().endswith(("？", "?"))),
         "段尾反问": 0, "拟人警句": 0, "至于收尾": 0, "总结收尾": 0,
         "宣告判断": len(re.findall(r"我们认为|在我们看来|本刊认为", b))}
    hits = []
    zhiyu = 0
    for i, p in enumerate(paras):
        ss = split_sent(p)
        if not ss: continue
        last = ss[-1].rstrip("”」’\"")
        if last.endswith(("？", "?")) and i > 0:
            c["段尾反问"] += 1; hits.append(("段尾反问", last))
        if re.search(PERSON, last):
            c["拟人警句"] += 1; hits.append(("拟人警句", last))
        if last.startswith("至于"):
            zhiyu += 1
            if zhiyu > 1:
                c["至于收尾"] += 1; hits.append(("至于收尾", last))
        if re.search(SUMUP, last):
            c["总结收尾"] += 1; hits.append(("总结收尾", last))
    return c, hits, len(paras)

def main():
    show = "--show" in sys.argv
    keys = ["小标题", "问句标题", "段尾反问", "拟人警句", "至于收尾", "总结收尾", "宣告判断"]
    print(f"{'来源':<34}{'字数':>7}{'段':>5}" + "".join(f"{k:>7}" for k in keys) + "  金句/千字")
    for path in [a for a in sys.argv[1:] if not a.startswith("--")]:
        tot = {k: 0 for k in keys}; n = 0; np_ = 0; allhits = []
        for f in sorted(glob.glob(os.path.join(path, "1*.json"))):
            d = json.load(open(f))
            b = d.get("final_body") or ((d.get("write") or {}).get("out") or {}).get("body_md") or ""
            if not b: continue
            c, hits, k = analyze(b); n += len(b); np_ += k
            for kk in keys: tot[kk] += c[kk]
            allhits += [(os.path.basename(f)[:5],) + h for h in hits]
        j = sum(tot[k] for k in ["问句标题", "段尾反问", "拟人警句", "至于收尾", "总结收尾", "宣告判断"])
        print(f"{path:<34}{n:>7}{np_:>5}" + "".join(f"{tot[k]:>7}" for k in keys) + f"  {j*1000/max(n,1):.2f}")
        if show:
            for h in allhits: print("   ", h[0], h[1], h[2][:70])

if __name__ == "__main__":
    main()
