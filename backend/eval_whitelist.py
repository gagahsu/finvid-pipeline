"""量測畫面白名單對候選檢索的影響（不打 API）。

precision 掉在候選檢索這一關：候選空間是整張 1,983 檔的表時，任何發音相近的
一般詞都撈得到某支股票，LLM 再怎麼判斷也只能在錯誤的候選裡挑。
畫面白名單把候選空間縮到幾十檔，誤判就沒有落點。

這支腳本只重跑候選檢索，拿 data/eval/frozen.json 的凍結詞集，
比較「不用白名單」與「用白名單」兩種候選結果：

  - 真陽性（ground_truth.positives）的正解是否還留在候選裡  → recall 上限
  - 已知誤判（從 report_v3.txt 解析）的錯誤目標是否被擠掉    → precision 改善
  - 候選總量的變化                                          → LLM 要判斷的份量

刻意不呼叫 LLM：OpenRouter 免費層一天 50 個 request，而候選檢索是純本機計算，
先在這一關把設計驗完，確定有效再花配額跑完整評測。

    python eval_whitelist.py ef_V8R3Ld8Q
    python eval_whitelist.py ef_V8R3Ld8Q --include-weak
    python eval_whitelist.py ef_V8R3Ld8Q --floor 94
"""

import argparse
import json
import re
import sys
from pathlib import Path

from app import corrector, screenboard

EVAL_DIR = Path(__file__).resolve().parent.parent / "data" / "eval"
FP_LINE = re.compile(r"^\s+(\S+) -> (\S+) \(")


def load_known_fp(report: Path) -> dict[str, str]:
    """從評測報告解析已知誤判：可疑詞 → 被錯誤填上的股名。"""
    if not report.exists():
        return {}
    out, in_fp = {}, False
    for line in report.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.startswith("FP:"):
            in_fp = True
            continue
        if stripped.startswith(("FN:", "TP:", "===")):
            in_fp = False
            continue
        m = FP_LINE.match(line)
        if in_fp and m:
            out[m.group(1)] = m.group(2)
    return out


def candidates_for(terms, tickers, whitelist):
    return {t: corrector.score_candidates(t, tickers, whitelist=whitelist) for t in terms}


def names(cands):
    return {c["name_zh"] for c in cands}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("video_id")
    ap.add_argument("--include-weak", action="store_true",
                    help="把只有股號證據的 code 級納入白名單")
    ap.add_argument("--floor", type=float,
                    help="覆寫 OUTSIDER_FLOOR，用來掃門檻")
    args = ap.parse_args()

    if args.floor is not None:
        corrector.OUTSIDER_FLOOR = args.floor

    frozen = json.loads((EVAL_DIR / "frozen.json").read_text(encoding="utf-8"))
    truth = json.loads((EVAL_DIR / "ground_truth.json").read_text(encoding="utf-8"))
    positives: dict[str, str] = truth["positives"]
    known_fp = load_known_fp(EVAL_DIR / "report_v3.txt")

    whitelist = screenboard.load(args.video_id, include_weak=args.include_weak)
    if not whitelist:
        print(f"no screen_tickers for {args.video_id} — 先跑 app.screenboard --store",
              file=sys.stderr)
        return 1

    tickers = corrector.load_tickers()
    terms = [x["term"] for x in frozen]

    before = candidates_for(terms, tickers, None)
    after = candidates_for(terms, tickers, whitelist)

    n_before = sum(len(v) for v in before.values())
    n_after = sum(len(v) for v in after.values())
    reached_before = sum(1 for v in before.values() if v)
    reached_after = sum(1 for v in after.values() if v)

    print(f"whitelist          {len(whitelist)} symbols "
          f"(OUTSIDER_FLOOR={corrector.OUTSIDER_FLOOR})")
    print(f"frozen terms       {len(terms)}")
    print(f"terms with cands   {reached_before} -> {reached_after}")
    print(f"total candidates   {n_before} -> {n_after}")

    kept, lost = [], []
    for term, answer in positives.items():
        if term not in after:
            continue
        (kept if answer in names(after[term]) else lost).append((term, answer))

    killed, survived = [], []
    for term, wrong in known_fp.items():
        if term not in after:
            continue
        (survived if wrong in names(after[term]) else killed).append((term, wrong))

    n_tp = len(kept) + len(lost)
    n_fp = len(killed) + len(survived)
    print(f"\nTP 正解仍在候選內   {len(kept)}/{n_tp}")
    for term, answer in lost:
        on = names(before.get(term, []))
        print(f"  LOST  {term} -> {answer}   (原候選: {'、'.join(sorted(on)) or '無'})")

    print(f"\n已知 FP 錯誤目標被擠掉 {len(killed)}/{n_fp}")
    for term, wrong in survived:
        c = next(c for c in after[term] if c["name_zh"] == wrong)
        # 沒被擠掉的原因只有兩種：這支股票畫面上真的出現過，
        # 或它壓根沒上畫面但分數高到跨過 OUTSIDER_FLOOR（同音字常見 100 分）
        why = "在白名單內" if c["on_screen"] else f"分數 {c['score']:.0f} 跨過門檻"
        print(f"  SURVIVED  {term} -> {wrong} ({c['symbol']}) {why}")

    if n_tp and n_fp:
        print(f"\nrecall 上限 {len(kept) / n_tp:.1%}   "
              f"已知 FP 消除 {len(killed) / n_fp:.1%}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
