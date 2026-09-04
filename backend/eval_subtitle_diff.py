"""字幕 OCR vs Whisper 逐字稿的比較分析。

三個問題，重要性由高到低：

1. Whisper 聽錯股票名稱的地方，字幕有沒有打對？（本專案的核心問題）
2. 字幕涵蓋了多少比例的口說內容？
3. 兩邊不一致時，通常是誰錯？

第 2 個數字要小心解讀：低分不代表字幕缺席，也可能是 Whisper 自己糊掉。
"""
import json
import sqlite3
import sys
from pathlib import Path

from rapidfuzz import fuzz

ROOT = Path(__file__).resolve().parent.parent
WORK = ROOT / "data" / "subtitles"
VIDEO_ID = "ef_V8R3Ld8Q"

sub = {int(k): v for k, v in json.loads((WORK / f"{VIDEO_ID}.json").read_text(encoding="utf-8")).items()}
done = max(sub)
c = sqlite3.connect(ROOT / "backend" / "finvid.db")
segs = json.loads(c.execute("select segments from transcripts where video_id=?", (VIDEO_ID,)).fetchone()[0])
segs = [s for s in segs if s["end"] <= done]
truth = json.loads((ROOT / "data" / "eval" / "ground_truth.json").read_text(encoding="utf-8"))


def window(a: int, b: int) -> str:
    """取這段秒數內的字幕，去掉連續重複。"""
    seen, out = set(), []
    for t in range(a, b + 1):
        v = sub.get(t, "")
        if v and v not in seen:
            seen.add(v)
            out.append(v)
    return "".join(out)


print(f"素材 {VIDEO_ID}，分析範圍 0-{done} 秒（全長 2926），Whisper 切片 {len(segs)} 句\n")

print("=" * 72)
print("1. Whisper 誤聽的股票名稱，字幕打對了嗎")
print("=" * 72)
rows, na = [], []
for term, correct in sorted(truth["positives"].items()):
    times = [int(s["start"]) for s in segs if term in s["text"]]
    if not times:
        na.append(term)
        continue
    w = window(times[0] - 12, times[0] + 12)
    if correct in w:
        rows.append((term, correct, times[0], "字幕正確", ""))
    elif term in w:
        rows.append((term, correct, times[0], "字幕也錯", w[:60]))
    else:
        rows.append((term, correct, times[0], "字幕沒提到", w[:60]))
for term, correct, t, tag, extra in rows:
    mark = "OK " if tag == "字幕正確" else "   "
    print(f"  {mark} {term} → {correct:8} @{t:>5}s  {tag}")
    if extra:
        print(f"          字幕: {extra}")
ok = sum(1 for r in rows if r[3] == "字幕正確")
print(f"\n  可比對 {len(rows)} 個：字幕正確 {ok}（{ok/len(rows):.0%}）")
if na:
    print(f"  逐字稿裡找不到的詞 {len(na)} 個：{'、'.join(na)}")

print()
print("=" * 72)
print("2. 覆蓋率（字幕能不能對上每一句口說）")
print("=" * 72)
print("  視窗     >=90     >=80     >=70   平均分")
for pad in (1, 3, 8):
    b = [0, 0, 0]
    acc = []
    for s in segs:
        w = window(int(s["start"]) - pad, int(s["end"]) + pad)
        sc = fuzz.partial_ratio(s["text"], w) if w else 0
        acc.append(sc)
        b[0] += sc >= 90
        b[1] += sc >= 80
        b[2] += sc >= 70
    n = len(segs)
    print(f"   ±{pad:<3d} {b[0]/n:7.1%} {b[1]/n:8.1%} {b[2]/n:8.1%} {sum(acc)/n:8.1f}")

secs_with_sub = sum(1 for v in sub.values() if v)
print(f"\n  有偵測到字幕的秒數：{secs_with_sub}/{len(sub)} = {secs_with_sub/len(sub):.1%}")

print()
print("=" * 72)
print("3. 不一致的區段（人工判斷誰對；隨機取樣）")
print("=" * 72)
bad = []
for s in segs:
    w = window(int(s["start"]) - 3, int(s["end"]) + 3)
    sc = fuzz.partial_ratio(s["text"], w) if w else 0
    if sc < 70:
        bad.append((s, w))
step = max(1, len(bad) // 8)
for s, w in bad[::step][:8]:
    print(f"  @{s['start']:7.1f}s")
    print(f"    Whisper: {s['text'][:50]}")
    print(f"    字幕   : {w[:70]}")
