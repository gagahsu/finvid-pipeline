"""股票代號/名稱校正。

流程（retrieve-then-generate，非語意檢索）：
1. 逐字稿分句，抓可疑片段（中文 n-gram、數字代號）
2. rapidfuzz 對 tickers 做 fuzzy match，字面 + 語音（拼音）雙軌取分
3. 有候選才丟 LLM 判斷，沒把握不改
4. 寫入 corrections 表留紀錄

Whisper 對股票名稱的錯誤多半是發音相近造成（緯創→為創），
所以拼音相似度往往比字面相似度更能抓到。
"""

import json
import re
from dataclasses import dataclass, field

from pypinyin import Style, lazy_pinyin
from rapidfuzz import fuzz

from app import lexicon
from app.db import connect

# 股票代號：4 位數字，或 5-6 碼含英文尾碼的 ETF（00981A）
CODE_PATTERN = re.compile(r"\b\d{4,6}[A-Za-z]?\b")
CJK = re.compile(r"[一-鿿]+")

# n-gram 長度：台股簡稱多為 2-4 字
NGRAM_SIZES = (2, 3, 4)

# 分數門檻：低於此值視為無關，高於 EXACT 視為本來就正確、不需校正
#
# 90 是實測調出來的。70 會產生 12k+ 候選（絕大多數是常用詞誤撞股名），
# 90 以上收斂到約 350 個 span、190 個不重複詞，且真陽性（環球晶、長榮航、
# 台達電、鴻海）都還在裡面。剩下的誤判交給 LLM 用上下文濾掉。
SCORE_FLOOR = 90.0
EXACT_SCORE = 100.0

# 白名單外的候選要用的門檻（見 app/screenboard.py）。只有 restrict=True 時才生效。
#
# 預設不啟用，是實測的結論。原本的想法是：節目畫面上印著這一集談到哪些股票，
# 清單外的股票就該封死。用 eval_whitelist.py 掃門檻的結果否定了這個設計：
#
#   floor  92     93     94     95     96     101
#   recall 81.2%  81.2%  68.8%  68.8%  62.5%  6.2%
#   FP消除 38.5%  38.5%  53.8%  76.9%  76.9%  92.3%
#
# 每一格的 recall 都比 v3 的 93.8% 差。原因是真陽性裡有一整批
# （台達電、長榮、長榮航、長榮航太、華星光）是主持人純口頭提到、
# 畫面上從沒出現過的，分數又跟誤判落在同一區間，門檻切不開。
#
# 所以白名單改當「訊號」而不是「過濾器」：候選照原本的 SCORE_FLOOR 撈，
# 但每個候選標記有沒有在畫面上出現過，交給 LLM 權衡。這樣 recall 完全不損失，
# 而 LLM 多了一個它原本沒有的判別依據——13 個已知誤判裡有 10 個的目標
# 從未出現在畫面上。
OUTSIDER_FLOOR = 95.0

# 信心分級門檻。實測第一支影片的 25 個替換建議：conf >= 0.9 的 11 個全對，
# 0.80-0.85 那段 8 個裡有 5 個是誤判（多半是 n-gram 切壞詞界，例如
# 「就是電池」被切出「是電」）。但那段也有真陽性（國巨、光聖），
# 所以不能直接丟掉，改成標記待人工確認。
AUTO_APPLY_CONFIDENCE = 0.90

# 可疑詞本身就是高頻中文詞時，直接否決，不送 LLM。
#
# v3 的 prompt 已經逐字列出「訊息」「黃金」這些不要改的詞，model 照樣改了
# （見 data/eval/report_v3.txt 的 FP 清單）。prompt 是請求不是保證，
# 這種確定性的判斷該用程式做——跟 summarizer 的 verify_symbols 同一個道理。
#
# 門檻取 1000 是拿評測資料掃出來的：
#
#   詞頻>    0   擋掉 FP  6/13   誤擋 TP 2/16
#   詞頻>   50   擋掉 FP  4/13   誤擋 TP 1/16
#   詞頻> 1000   擋掉 FP  2/13   誤擋 TP 0/16
#
# 50 那格擋得多，但會犧牲「聯軍→聯鈞」（詞頻 843，本身是個真的詞，
# 也真的是誤聽）。校正錯字的代價高於漏掉，所以取不傷真陽性的 1000，
# 只擋掉「黃金」（3086）與「驚訝」（1197）這種明顯不是股名的。
# 被擋下的仍然寫進 corrections 表留紀錄，人工審核時看得到也能推翻。
COMMON_WORD_FREQ = 1000


def to_pinyin(text: str) -> str:
    """帶聲調的拼音。

    聲調是關鍵：無聲調時常用詞會大量誤撞股名（大家/大甲、話說/華碩、壓力/亞力
    在無聲調下完全相同），加上聲調即可區分，而真正的同音錯字（齊鴻/奇鋐、
    連亞/聯亞）聲調本來就一致，仍然match得到。
    """
    return "".join(lazy_pinyin(text, style=Style.TONE3))


@dataclass
class Ticker:
    symbol: str
    name_zh: str
    pinyin: str


@dataclass
class Suspect:
    text: str
    segment_index: int
    context: str
    candidates: list[dict] = field(default_factory=list)
    segmented: str = ""
    aligned: bool | None = None
    # 該可疑詞在通用中文詞典裡的詞頻，0 代表不成詞
    word_freq: int = 0

    @property
    def is_common_word(self) -> bool:
        return self.word_freq > COMMON_WORD_FREQ


def segment(sentence: str) -> tuple[str, list[tuple[int, int]]]:
    """斷詞一次，回傳顯示用字串與各詞的字元範圍。

    走 lexicon.cut 而不是直接叫 jieba：jieba 的詞典是簡體的，
    直接餵繁體會切得亂七八糟，理由見 app/lexicon.py。
    """
    words = lexicon.cut(sentence)
    spans, pos = [], 0
    for w in words:
        spans.append((pos, pos + len(w)))
        pos += len(w)
    return "/".join(words), spans


def is_aligned(sentence: str, term: str, spans: list[tuple[int, int]]) -> bool | None:
    """可疑詞的起訖是否落在詞界上。找不到該詞時回 None。"""
    idx = sentence.find(term)
    if idx < 0:
        return None
    end = idx + len(term)
    starts_ok = any(s == idx for s, _ in spans)
    ends_ok = any(e == end for _, e in spans)
    return starts_ok and ends_ok


def boundary_info(sentence: str, term: str) -> tuple[str, bool | None]:
    """回傳句子的斷詞結果，以及可疑詞是否對齊詞界。

    這是給 LLM 的「訊號」而非過濾器。實測直接拿斷詞當硬過濾會砍掉真陽性
    （齊鴻被切成「齊鴻鍍/金」、台大電被切成「台大/電影」），因為誤聽形式
    本來就不在詞庫裡，斷詞器必然切壞。

    但反過來，錯誤裡佔比最高的那類正好是跨詞界的殘片
    （「今天是開始大買」切出「是開」、「說實話是繼續」切出「是繼」），
    把斷詞結果附給 LLM，它就有證據可以駁回這類。
    """
    segmented, spans = segment(sentence)
    return segmented, is_aligned(sentence, term, spans)


def load_tickers() -> list[Ticker]:
    with connect() as conn:
        rows = conn.execute("SELECT symbol, name_zh FROM tickers").fetchall()
    return [Ticker(r["symbol"], r["name_zh"], to_pinyin(r["name_zh"])) for r in rows]


def _ngrams(text: str) -> set[str]:
    """抽出中文 n-gram 與數字代號。"""
    out: set[str] = set()
    for run in CJK.findall(text):
        for n in NGRAM_SIZES:
            for i in range(len(run) - n + 1):
                out.add(run[i : i + n])
    out.update(CODE_PATTERN.findall(text))
    return out


def score_candidates(
    term: str,
    tickers: list[Ticker],
    top_k: int = 5,
    whitelist: set[str] | None = None,
    restrict: bool = False,
) -> list[dict]:
    """字面 + 拼音雙軌比對，回傳 top-k 候選。

    whitelist 是該集節目畫面上出現過的股號（app/screenboard.py 掃出來的）。
    傳入時每個候選會多帶 on_screen 欄位給 LLM 當判別依據，同分則清單內排前面。

    restrict=True 才會拿它當過濾器，把清單外的候選提高到 OUTSIDER_FLOOR。
    預設關閉，理由見 OUTSIDER_FLOOR 上方的實測數字。
    """
    term_py = to_pinyin(term)
    scored: list[tuple[float, bool, Ticker]] = []
    for t in tickers:
        literal = fuzz.ratio(term, t.name_zh)
        phonetic = fuzz.ratio(term_py, t.pinyin)
        score = max(literal, phonetic)
        on_screen = whitelist is not None and t.symbol in whitelist
        floor = OUTSIDER_FLOOR if (restrict and whitelist and not on_screen) else SCORE_FLOOR
        if score >= floor:
            scored.append((score, on_screen, t))
    scored.sort(key=lambda x: (-x[0], not x[1]))
    return [
        {"symbol": t.symbol, "name_zh": t.name_zh, "score": s, "on_screen": seen}
        for s, seen, t in scored[:top_k]
    ]


def detect(
    segments: list[dict],
    tickers: list[Ticker],
    whitelist: set[str] | None = None,
    restrict: bool = False,
) -> list[Suspect]:
    """找出所有有候選、且非完全正確的可疑片段。"""
    suspects: list[Suspect] = []
    for idx, seg in enumerate(segments):
        text = seg["text"].strip()
        segmented: str | None = None
        spans: list[tuple[int, int]] = []
        for term in _ngrams(text):
            candidates = score_candidates(
                term, tickers, whitelist=whitelist, restrict=restrict
            )
            if not candidates:
                continue
            # 已經完全命中某支股票 → 本來就對，不需校正
            if candidates[0]["score"] >= EXACT_SCORE and term == candidates[0]["name_zh"]:
                continue
            # 同一句只斷詞一次，且只在真的有候選時才斷
            if segmented is None:
                segmented, spans = segment(text)
            aligned = is_aligned(text, term, spans)
            suspects.append(
                Suspect(
                    text=term,
                    segment_index=idx,
                    context=text,
                    candidates=candidates,
                    segmented=segmented,
                    aligned=aligned,
                    word_freq=lexicon.word_freq(term),
                )
            )
    return suspects


def judge_and_store(video_id: str, suspects: list[Suspect], sleep: float = 1.0) -> dict:
    """批次判斷所有不重複的可疑詞，結果寫入 corrections 表。

    同一個詞在整份逐字稿可能出現多次，只判斷一次以節省 request 並保持一致性。
    """
    import time

    from app import llm

    by_term: dict[str, list[Suspect]] = {}
    for s in suspects:
        by_term.setdefault(s.text, []).append(s)

    stats = {
        "judged": 0,
        "replaced": 0,
        "kept": 0,
        "auto": 0,
        "needs_review": 0,
        "missing": 0,
        "errors": 0,
        "common_word": 0,
    }

    # 高頻中文詞在送出前先擋掉：省配額，也避免 model 幫它編一個產業理由。
    # 仍然寫進 corrections 表，人工審核時看得到被擋了什麼。
    common = [t for t, group in by_term.items() if group[0].is_common_word]
    terms = [t for t in by_term if t not in set(common)]

    items = []
    for t in terms:
        # 每個詞挑最長的 context，資訊量最足
        rep = max(by_term[t], key=lambda s: len(s.context))
        items.append(
            {
                "sentence": rep.context,
                "suspect": t,
                "candidates": rep.candidates,
                "segmented": rep.segmented,
                "aligned": rep.aligned,
                "word_freq": rep.word_freq,
            }
        )

    with connect() as conn:
        for term in common:
            for s in by_term[term]:
                conn.execute(
                    """INSERT INTO corrections
                       (video_id, segment_index, context, original, corrected,
                        confidence, candidates, reason, status)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'rejected')""",
                    (
                        video_id, s.segment_index, s.context, term, None, 0.0,
                        json.dumps(s.candidates, ensure_ascii=False),
                        f"常見中文詞（詞頻 {s.word_freq}），未送判斷",
                    ),
                )
            stats["common_word"] += 1
        conn.commit()

    with connect() as conn:
        for start in range(0, len(items), llm.BATCH_SIZE):
            batch = items[start : start + llm.BATCH_SIZE]
            batch_terms = terms[start : start + llm.BATCH_SIZE]
            n = start // llm.BATCH_SIZE + 1
            total = (len(items) + llm.BATCH_SIZE - 1) // llm.BATCH_SIZE

            try:
                verdicts = llm.judge_batch(batch)
            except llm.RateLimitError as exc:
                # 配額用盡，剩下的批次照樣會失敗，直接中止並保留已判斷的結果
                print(f"  batch {n}/{total}: 配額用盡，中止。{exc}", flush=True)
                stats["aborted_at_batch"] = n
                stats["unjudged"] = len(items) - start
                return stats
            except llm.LLMError as exc:
                print(f"  batch {n}/{total}: ERROR {exc}", flush=True)
                stats["errors"] += len(batch)
                continue

            for i, term in enumerate(batch_terms):
                verdict = verdicts.get(i)
                if verdict is None:
                    stats["missing"] += 1
                    continue

                stats["judged"] += 1
                replaced = bool(verdict.get("replace"))
                stats["replaced" if replaced else "kept"] += 1

                try:
                    confidence = float(verdict.get("confidence") or 0.0)
                except (TypeError, ValueError):
                    confidence = 0.0

                if not replaced:
                    status = "rejected"
                elif confidence >= AUTO_APPLY_CONFIDENCE:
                    status = "auto"
                    stats["auto"] += 1
                else:
                    status = "needs_review"
                    stats["needs_review"] += 1

                for s in by_term[term]:
                    conn.execute(
                        """INSERT INTO corrections
                           (video_id, segment_index, context, original, corrected,
                            confidence, candidates, reason, status)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            video_id,
                            s.segment_index,
                            s.context,
                            term,
                            verdict.get("name") if replaced else None,
                            confidence,
                            json.dumps(s.candidates, ensure_ascii=False),
                            verdict.get("reason"),
                            status,
                        ),
                    )
            conn.commit()
            print(
                f"  batch {n}/{total}: judged={stats['judged']} "
                f"replaced={stats['replaced']}",
                flush=True,
            )
            time.sleep(sleep)
    return stats


if __name__ == "__main__":
    import sys
    from pathlib import Path

    path = Path(sys.argv[1])
    video_id = path.stem
    transcript = json.loads(path.read_text(encoding="utf-8"))
    tickers = load_tickers()

    # --no-whitelist 保留舊行為，方便跟畫面白名單的結果對照
    whitelist: set[str] | None = None
    if "--no-whitelist" not in sys.argv:
        from app import screenboard

        whitelist = screenboard.load(video_id) or None
        print(f"whitelist:     {len(whitelist) if whitelist else 0} symbols")

    suspects = detect(transcript["segments"], tickers, whitelist=whitelist)

    unique_terms = {s.text for s in suspects}
    print(f"segments:      {len(transcript['segments'])}")
    print(f"suspect spans: {len(suspects)}")
    print(f"unique terms:  {len(unique_terms)}")

    out = path.with_name("suspects.json")
    out.write_text(
        json.dumps(
            [
                {
                    "term": s.text,
                    "segment_index": s.segment_index,
                    "context": s.context,
                    "candidates": s.candidates,
                }
                for s in suspects
            ],
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"Saved: {out}")

    if "--judge" in sys.argv:
        print("\nJudging with LLM...")
        stats = judge_and_store(video_id, suspects)
        print(f"\n{stats}")
