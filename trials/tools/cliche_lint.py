"""视角套话计数：重轻式视角最容易被模型写成的套话（见 vault 提炼《核心价值观与思考锚点》第四节第 2 条）。
用法：python cliche_lint.py <run 目录> [...]   不计入防御分。"""
import json, re, sys, glob, os

CATS = {
    "机制套话": r"不是[^。；]{0,10}(道德|个人|人品|态度)[^。；]{0,4}问题|(机制|结构性|系统性|制度性)问题",
    "时代套话": r"反映了?[^。；]{0,14}(焦虑|处境|心态|时代)|时代的(症状|缩影|注脚)|这个时代|当代人",
    "端水": r"两边都(有|没)|各有各的|各有道理",
    "纠正句式": r"不是[^。，；！？]{1,30}，?而是|而不是",
    "诛心": r"其实想要|真正想要|醉翁之意|打的算盘|真实意图",
    "自我标榜": r"我们认为|本刊认为|在我们看来|我们看这",
}

def bodies(path):
    for f in sorted(glob.glob(os.path.join(path, "1*.json"))):
        d = json.load(open(f))
        b = d.get("final_body") or ((d.get("write") or {}).get("out") or {}).get("body_md") or ""
        if b:
            yield os.path.basename(f)[:5], b

def main():
    show = "--show" in sys.argv
    print(f"{'来源':<34}{'字数':>7}" + "".join(f"{k:>8}" for k in CATS) + "   每千字")
    for path in [a for a in sys.argv[1:] if not a.startswith("--")]:
        n = 0; cnt = {k: 0 for k in CATS}; hits = []
        for tid, b in bodies(path):
            n += len(b)
            for k, rx in CATS.items():
                for m in re.finditer(rx, b):
                    cnt[k] += 1; hits.append((tid, k, b[max(0, m.start()-12):m.end()+12].replace("\n", " ")))
        tot = sum(cnt.values())
        print(f"{path:<34}{n:>7}" + "".join(f"{cnt[k]:>8}" for k in CATS) + f"   {tot*1000/max(n,1):.2f}")
        if show:
            for h in hits: print("   ", *h)

if __name__ == "__main__":
    main()
