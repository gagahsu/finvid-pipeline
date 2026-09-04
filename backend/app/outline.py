"""從節目畫面組出「這一集的大綱」，餵給摘要階段。

畫面白名單救不了股票代號校正（實測結論見 app/corrector.py 的 OUTSIDER_FLOOR
註解：真陽性有 15/16 根本沒上過表格），但那份資料本身沒有錯，只是用錯地方。

摘要階段才是它該去的地方：

- 底部紅色標題條是節目自己打的段落標題，換段才變。一整集掃下來就是一份
  帶時間軸的章節表，正好對應摘要要寫的「盤勢／總經／族群／個股」分節。
- 棚內大螢幕的個股表格是節目組打的股號與股名，比逐字稿可靠。摘要的
  stocks 清單可以拿它對照，也能避免 model 自己編代號（見 summarizer
  的 verify_symbols）。

跟校正不同的是，這裡不需要它「涵蓋所有提到的股票」——漏掉幾檔口頭帶過的
無所謂，寫進去的每一檔都是對的就有價值。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from rapidfuzz import fuzz

from app import frames, ocr, screenboard
from app.db import connect

# 節目台標與固定字樣，OCR 會把它跟標題連在一起（「人秀大立光領軍…」）。
# 去掉開頭這類殘字，標題才乾淨。
LOGO_PREFIX = re.compile(r"^(理財)?達?人秀|^人秀|^理財")

# 相鄰兩段標題的相似度門檻：超過就視為同一段，只是 OCR 抖了幾個字。
#
# 標題條停留期間畫面會有壓縮雜訊，aHash 去重擋不掉全部，
# 同一句標題可能被切成好幾段。用文字相似度再合併一次。
TOPIC_MERGE_FLOOR = 80.0

# 太短的辨識結果多半是雜訊或殘字，不足以當段落標題
MIN_TOPIC_LEN = 6

# 太短的段落多半是標題條切換途中被取樣到的過渡畫面，或是預告下一段的閃字。
# 真正的段落都以分鐘計，10 秒以下直接丟掉。
MIN_CHAPTER_SECONDS = 10.0


@dataclass
class Chapter:
    start: float
    end: float
    title: str


def _clean(text: str) -> str:
    text = LOGO_PREFIX.sub("", text).strip()
    # OCR 常把全形引號認成別的符號，統一掉免得同一句被當成兩句
    return re.sub(r"[\"'`´゛”“]+", "", text).strip()


def scan_banner(video: Path, work_dir: Path | None = None, progress: bool = True) -> list[Chapter]:
    """掃底部標題條，回傳帶時間軸的章節。"""
    import sys

    work_dir = work_dir or video.parent / f"frames_{video.stem}" / "banner"
    shots = frames.sample(video, "banner", work_dir)
    if progress:
        print(f"banner: {len(shots)} shots to OCR", file=sys.stderr, flush=True)

    chapters: list[Chapter] = []
    for shot in shots:
        title = _clean(ocr.read_text(shot.frame.path, min_score=0.5))
        if len(title) < MIN_TOPIC_LEN:
            continue
        if chapters and fuzz.ratio(title, chapters[-1].title) >= TOPIC_MERGE_FLOOR:
            # 同一段標題，延長區間即可；保留較長的那個寫法，通常字比較全
            chapters[-1].end = shot.end
            if len(title) > len(chapters[-1].title):
                chapters[-1].title = title
            continue
        chapters.append(Chapter(start=shot.start, end=shot.end, title=title))
    return [c for c in chapters if c.end - c.start >= MIN_CHAPTER_SECONDS]


def store_chapters(video_id: str, chapters: list[Chapter]) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM screen_topics WHERE video_id = ?", (video_id,))
        conn.executemany(
            "INSERT INTO screen_topics (video_id, start, end, title) VALUES (?, ?, ?, ?)",
            [(video_id, c.start, c.end, c.title) for c in chapters],
        )
        conn.commit()


def load_chapters(video_id: str) -> list[Chapter]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT start, end, title FROM screen_topics WHERE video_id = ? ORDER BY start",
            (video_id,),
        ).fetchall()
    return [Chapter(r["start"], r["end"], r["title"]) for r in rows]


def _mmss(seconds: float) -> str:
    return f"{int(seconds) // 60}:{int(seconds) % 60:02d}"


def render(video_id: str, min_shots: int = 1) -> str:
    """組成給 LLM 的大綱區塊。沒有掃過畫面的影片回空字串。

    只放 pair 與 name 兩級證據：code 級是單看一串四位數字推出來的，
    表格裡的股價與指數點位同樣是四位數，混進來會讓 model 以為節目談過
    某支根本沒出現的股票（見 app/screenboard.py 的 tier 說明）。
    """
    chapters = load_chapters(video_id)
    with connect() as conn:
        stocks = conn.execute(
            """SELECT symbol, name_zh, first_seen, shots FROM screen_tickers
               WHERE video_id = ? AND tier IN ('pair', 'name') AND shots >= ?
               ORDER BY first_seen""",
            (video_id, min_shots),
        ).fetchall()

    if not chapters and not stocks:
        return ""

    lines = ["以下是從節目畫面 OCR 讀出來的資料，不是逐字稿。兩部分的可信度不同。"]
    if chapters:
        lines += [
            "",
            "## 節目段落（畫面下方的標題條）",
            "**這是 OCR 結果，有錯字**（例如「戴爾」可能變成「戴麗」、"
            "「半導體展」變成「半薄體陰展」）。只拿它當段落切分與主題順序的參考，",
            "不要照抄裡面的字，也不要把讀不通的詞當成公司名或事件名寫進文章。",
        ]
        lines += [f"- {_mmss(c.start)}-{_mmss(c.end)} {c.title}" for c in chapters]
    if stocks:
        lines += [
            "",
            "## 畫面上出現過的個股",
            "**這份是可靠的**：股號從畫面讀出後已經跟股票代號資料庫核對過，"
            "名稱是資料庫裡的正式名稱。文章裡的代號以這份為準。",
            "但節目未必每一檔都口頭講到，逐字稿裡沒談到的不要硬寫。",
        ]
        lines += [
            f"- {r['name_zh']}（{r['symbol']}）首次出現 {_mmss(r['first_seen'])}"
            for r in stocks
        ]
    return "\n".join(lines)


def build(video: Path, video_id: str, progress: bool = True) -> dict:
    """掃描畫面並寫入 DB，回傳統計。screen_tickers 已存在時不重掃。"""
    chapters = scan_banner(video, progress=progress)
    store_chapters(video_id, chapters)

    existing = screenboard.load(video_id)
    if not existing:
        evidence = screenboard.scan_video(video, progress=progress)
        screenboard.store(video_id, evidence)
        existing = screenboard.whitelist(evidence)

    return {"chapters": len(chapters), "stocks": len(existing)}


if __name__ == "__main__":
    import sys

    video = Path(sys.argv[1])
    video_id = sys.argv[2] if len(sys.argv) > 2 else video.stem
    stats = build(video, video_id)
    print(json.dumps(stats, ensure_ascii=False))
    print()
    print(render(video_id))
