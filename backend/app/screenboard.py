"""從節目畫面抽出「這一集實際談到哪些股票」。

動機：校正模組原本是拿可疑詞去比對整張 1,983 檔的 tickers 表，候選空間太大，
任何發音相近的一般詞都能撈到某支股票，precision 只有 53.6%
（見 data/eval/report_v3.txt：黃金→皇將、驚訝→晶焱、紅海→鴻海）。

但節目畫面上就印著答案。棚內大螢幕的個股表格有「股號」欄，
K 線圖標題寫著「2454聯發科日K」，這些字是節目組打的，不是聽寫出來的。
把整集畫面掃過一遍，就能得到一份幾十檔的清單；校正時只在這份清單裡找候選，
沒出現在畫面上的股票就沒機會被誤填進去。

證據分三級，因為可信度差很多：

- pair  同一列（或同一個辨識框）同時出現股號與股名，且兩者在 tickers 表對得起來。
        最可信，幾乎不可能是巧合。
- name  畫面上出現的字串比對到股名，但沒有股號佐證。
        OCR 把「今國光」認成「今圆光」這種形近錯誤靠 fuzzy 撈得回來。
- code  只有一串四位數字，剛好是合法股號。最弱：表格裡的股價、成交量、
        指數點位同樣是四位數（7995、2405、1340），會誤判成股號。
        預設不納入白名單，需要時再用 include_weak 打開。
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from rapidfuzz import fuzz

from app import frames, ocr
from app.db import connect

# 股號：純四位數字，或 5-6 碼含英文尾碼的 ETF（00981A）。
# 前後不能黏著小數點，否則會把股價「157.5」的整數部分當成股號。
CODE_PATTERN = re.compile(r"(?<![\d.])(\d{4}|\d{5,6}[A-Za-z])(?![\d.])")
CJK_PATTERN = re.compile(r"[一-鿿]+(?:-KY)?")

# 同一列的判定：兩個框的中心 y 差距在字高的一半以內就算同列。
# 用字高當基準而不是固定像素，放大倍率改變時不必重新調。
ROW_TOLERANCE = 0.6

# 股名 fuzzy 比對門檻。
#
# 85 是為了容納 OCR 的形近錯誤（今國光→今圆光、揚明光→揭明光，
# 三個字錯一個 = 66.7，四個字錯一個 = 75，兩個字錯一個 = 50）……
# 但門檻壓到 75 以下會開始撈到表頭與一般詞，所以三字以上才放寬。
# 實際規則見 _match_name()。
NAME_EXACT = 100.0
NAME_FUZZY_FLOOR = 75.0

# 同一列裡拿股名去佐證股號時用的門檻，比上面鬆。
#
# 鬆的理由是這裡的比對對象只有一個——該股號在 tickers 表登記的名字，
# 不是整張表，撞對的機率極低。而三字股名 OCR 錯一個字只有 66.7 分
# （揚明光→揭明光、今國光→今圆光），照 75 收會把真的表格列全部漏掉。
PAIR_NAME_FLOOR = 60.0

# 股號欄的判定：同一張畫面上，若有數個合法股號的 x 座標接近，代表它們同屬一欄。
#
# 這是用來救「整欄股號都在、但股名 OCR 爛掉」的情況。單看一列會誤判成
# 股價（收盤價欄也是一整排四位數），所以還要求該欄至少有一個股號
# 已經被股名佐證過，才把整欄升級。價格欄湊不出這個條件。
COLUMN_X_TOLERANCE = 0.04
COLUMN_MIN_CODES = 3

# 表格表頭與節目固定字樣，長度短又常出現，很容易誤撞股名
# （「說明」撞「說明」類的短股名、「投信」撞「投信」）。直接排除。
STOPWORDS = {
    "股號", "股名", "今日", "股價", "漲跌", "漲跌幅", "累計", "營收", "年增",
    "說明", "投信", "外資", "自營", "收盤", "成交", "成交量", "均線", "季線",
    "月線", "年線", "半年線", "上半年", "下半年", "策略", "型態", "位置",
    "大戶", "增持", "減持", "張數", "近1年", "近2年", "近3年", "近6月",
    "理財", "達人", "達人秀", "其他", "合計", "小計", "個股", "族群",
}


@dataclass
class Evidence:
    """某支股票在畫面上出現的證據。"""

    symbol: str
    name_zh: str
    tier: str
    first_seen: float
    shots: int = 1
    raw: set[str] = field(default_factory=set)

    # tier 由強到弱，同一支股票取最強的那個
    RANK = {"pair": 3, "name": 2, "code": 1}

    def merge(self, other: "Evidence") -> None:
        if self.RANK[other.tier] > self.RANK[self.tier]:
            self.tier = other.tier
        self.first_seen = min(self.first_seen, other.first_seen)
        self.shots += other.shots
        self.raw |= other.raw


def load_lookup() -> tuple[dict[str, str], list[tuple[str, str]]]:
    """回傳 (股號→股名, [(股號, 股名)])，供代號查名與名稱比對用。"""
    with connect() as conn:
        rows = conn.execute("SELECT symbol, name_zh FROM tickers").fetchall()
    by_symbol = {r["symbol"]: r["name_zh"] for r in rows}
    return by_symbol, [(r["symbol"], r["name_zh"]) for r in rows]


def _match_name(text: str, names: list[tuple[str, str]]) -> tuple[str, str, float] | None:
    """把畫面上的字串比對到股名，回傳 (股號, 股名, 分數)。

    短名（兩字）只接受完全相同：兩字股名的 fuzzy 空間太密，
    錯一個字就等於換一支股票（「中航」與「中鋼」都是兩字）。
    三字以上才容許一個字的 OCR 形近錯誤。
    """
    if text in STOPWORDS or len(text) < 2:
        return None
    best: tuple[str, str, float] | None = None
    for symbol, name in names:
        score = fuzz.ratio(text, name)
        if score < NAME_FUZZY_FLOOR:
            continue
        if score < NAME_EXACT and (len(text) < 3 or len(name) < 3):
            continue
        if best is None or score > best[2]:
            best = (symbol, name, score)
    return best


def _rows(boxes: list[ocr.Box]) -> list[list[ocr.Box]]:
    """把辨識框依 y 座標分成列，列內按 x 排序。"""
    ordered = sorted(boxes, key=lambda b: b.y)
    grouped: list[list[ocr.Box]] = []
    for b in ordered:
        if grouped:
            ref = grouped[-1][0]
            if abs(b.y - ref.y) <= max(ref.height, b.height) * ROW_TOLERANCE:
                grouped[-1].append(b)
                continue
        grouped.append([b])
    return [sorted(g, key=lambda b: b.x) for g in grouped]


def scan_boxes(
    boxes: list[ocr.Box],
    timestamp: float,
    by_symbol: dict[str, str],
    names: list[tuple[str, str]],
) -> list[Evidence]:
    """從單一張畫面的辨識結果抽出證據。"""
    found: list[Evidence] = []
    paired: dict[str, set[str]] = {}
    # 每個合法股號出現的位置，用來找出「整欄都是股號」的版面
    placed: list[tuple[str, float, set[str]]] = []
    width = max((b.x for b in boxes), default=1.0) or 1.0

    for row in _rows(boxes):
        # 同一列裡的股號與中文字串；K 線標題「2454聯發科日K」會落在同一個框裡，
        # 所以是逐框先拆再合併，而不是假設股號與股名一定分屬兩個框。
        cells = [
            (c, b.x)
            for b in row
            if b.is_reliable
            for c in CODE_PATTERN.findall(b.text)
        ]
        texts = {t for b in row if b.is_reliable for t in CJK_PATTERN.findall(b.text)}
        for code, x in cells:
            official = by_symbol.get(code)
            if official is None:
                continue
            placed.append((code, x, texts))
            if any(fuzz.ratio(t, official) >= PAIR_NAME_FLOOR for t in texts):
                paired[code] = texts

    for code in _column_codes(placed, paired, width):
        paired.setdefault(code, set())

    for code, texts in paired.items():
        found.append(Evidence(code, by_symbol[code], "pair", timestamp, raw=set(texts)))

    for b in boxes:
        if not b.is_reliable:
            continue
        for code in CODE_PATTERN.findall(b.text):
            if code in paired or code not in by_symbol:
                continue
            found.append(Evidence(code, by_symbol[code], "code", timestamp, raw={b.text}))
        for text in CJK_PATTERN.findall(b.text):
            hit = _match_name(text, names)
            if hit is None:
                continue
            symbol, official, _ = hit
            if symbol in paired:
                continue
            found.append(Evidence(symbol, official, "name", timestamp, raw={text}))
    return found


def _column_codes(
    placed: list[tuple[str, float, set[str]]],
    paired: dict[str, set[str]],
    width: float,
) -> set[str]:
    """找出構成「股號欄」的那些股號。

    條件是同一欄至少 COLUMN_MIN_CODES 個合法股號，且其中至少一個已被股名佐證。
    收盤價欄同樣會排出一整列四位數（2405、1340），但湊不出被佐證的那一個，
    所以不會被誤認成股號欄。
    """
    if not placed:
        return set()
    tolerance = width * COLUMN_X_TOLERANCE
    columns: list[list[tuple[str, float]]] = []
    for code, x, _ in sorted(placed, key=lambda p: p[1]):
        if columns and abs(columns[-1][-1][1] - x) <= tolerance:
            columns[-1].append((code, x))
        else:
            columns.append([(code, x)])

    promoted: set[str] = set()
    for column in columns:
        codes = {c for c, _ in column}
        if len(codes) >= COLUMN_MIN_CODES and codes & set(paired):
            promoted |= codes
    return promoted


def scan_video(
    video: Path,
    work_dir: Path | None = None,
    limit: int | None = None,
    progress: bool = True,
) -> dict[str, Evidence]:
    """掃描整支影片的螢幕區，回傳 股號 → 證據。"""
    import sys

    work_dir = work_dir or video.parent / f"frames_{video.stem}" / "screen"
    by_symbol, names = load_lookup()

    shots = frames.sample(video, "screen", work_dir)
    if limit:
        shots = shots[:limit]
    if progress:
        print(f"screen: {len(shots)} shots to OCR", file=sys.stderr, flush=True)

    result: dict[str, Evidence] = {}
    for i, shot in enumerate(shots, 1):
        for ev in scan_boxes(ocr.read(shot.frame.path), shot.start, by_symbol, names):
            if ev.symbol in result:
                result[ev.symbol].merge(ev)
            else:
                result[ev.symbol] = ev
        if progress and i % 20 == 0:
            print(
                f"  [{i}/{len(shots)}] {shot.start:.0f}s  found={len(result)}",
                file=sys.stderr,
                flush=True,
            )
    return result


def whitelist(evidence: dict[str, Evidence], include_weak: bool = False) -> set[str]:
    """證據轉成給校正模組用的股號集合。"""
    tiers = {"pair", "name"} | ({"code"} if include_weak else set())
    return {s for s, e in evidence.items() if e.tier in tiers}


def store(video_id: str, evidence: dict[str, Evidence]) -> None:
    """寫入 screen_tickers 表。重跑同一支影片會先清掉舊紀錄。"""
    with connect() as conn:
        conn.execute("DELETE FROM screen_tickers WHERE video_id = ?", (video_id,))
        conn.executemany(
            """INSERT INTO screen_tickers
               (video_id, symbol, name_zh, tier, first_seen, shots, raw)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            [
                (
                    video_id, e.symbol, e.name_zh, e.tier,
                    e.first_seen, e.shots, json.dumps(sorted(e.raw), ensure_ascii=False),
                )
                for e in evidence.values()
            ],
        )
        conn.commit()


def load(video_id: str, include_weak: bool = False) -> set[str]:
    """讀回既有的白名單。沒掃過的影片回空集合，呼叫端要當作「不限制」處理。"""
    tiers = ["pair", "name"] + (["code"] if include_weak else [])
    placeholders = ",".join("?" * len(tiers))
    with connect() as conn:
        rows = conn.execute(
            f"SELECT symbol FROM screen_tickers WHERE video_id = ? "
            f"AND tier IN ({placeholders})",
            (video_id, *tiers),
        ).fetchall()
    return {r["symbol"] for r in rows}


if __name__ == "__main__":
    import sys

    video = Path(sys.argv[1])
    video_id = sys.argv[2] if len(sys.argv) > 2 and not sys.argv[2].startswith("-") else video.stem
    limit = None
    if "--limit" in sys.argv:
        limit = int(sys.argv[sys.argv.index("--limit") + 1])

    evidence = scan_video(video, limit=limit)
    for e in sorted(evidence.values(), key=lambda e: (e.RANK[e.tier], e.shots), reverse=True):
        print(f"{e.tier:5} {e.symbol:7} {e.name_zh:8} shots={e.shots:3} @{e.first_seen:.0f}s")
    print(f"\ntotal={len(evidence)}  whitelist={len(whitelist(evidence))}")

    if "--store" in sys.argv:
        store(video_id, evidence)
        print(f"stored to screen_tickers (video_id={video_id})")
