"""繁體中文的斷詞與詞頻查詢。

jieba 內建的詞典是簡體的，對繁體逐字稿等於半殘：

    jieba.dt.FREQ["黄金"]  -> 3086
    jieba.dt.FREQ["黃金"]  -> None

實測 207 個評測句子裡有 200 句的斷詞結果因此不同，而且舊的明顯是壞的
（「像剛/剛講/的/長/榮航/太」）。corrector 把斷詞結果當證據餵給 LLM，
餵的卻是這種東西，那個訊號一直沒發揮作用。

解法是逐字轉簡體再處理。逐「字」而非逐「詞」是關鍵：opencc 的詞組轉換
可能改變長度，字元對映則保證一對一，字元索引不變，才能把斷詞邊界原封不動
搬回繁體原文。

詞頻另有一個用途：判斷可疑詞是不是「本來就是一句常見中文」。
語音辨識把股名聽錯後產生的字串通常不成詞（長農、齊鴻、台大電，詞頻 0），
而「黃金」「驚訝」這種高頻詞出現在逐字稿裡，多半就真的是那個意思，
不是某支股票被聽錯。
"""

from __future__ import annotations

import functools

import jieba
import opencc


@functools.lru_cache(maxsize=1)
def _t2s():
    return opencc.OpenCC("t2s")


@functools.lru_cache(maxsize=65536)
def _char_to_simplified(ch: str) -> str:
    out = _t2s().convert(ch)
    # 極少數字元轉出來不只一個字，那會破壞索引對齊，寧可原樣保留
    return out if len(out) == 1 else ch


def to_simplified(text: str) -> str:
    """逐字轉簡體，長度與字元索引保證不變。"""
    return "".join(_char_to_simplified(c) for c in text)


def cut(text: str) -> list[str]:
    """斷詞，回傳的仍是原文（繁體）的切片。

    在簡體上斷詞取得邊界，再用同一組索引切原文——因為 to_simplified 保證
    長度一致，兩邊的索引可以直接互用。
    """
    simplified = to_simplified(text)
    words, pos = [], 0
    for w in jieba.cut(simplified):
        words.append(text[pos : pos + len(w)])
        pos += len(w)
    return words


def word_freq(term: str) -> int:
    """該詞在 jieba 通用詞典裡的詞頻。不是詞回 0。

    這是「通用中文的常見程度」，跟財經語料無關，正好是這裡要的：
    要問的是「這串字本來就是一個常用詞嗎」。
    """
    return jieba.dt.FREQ.get(to_simplified(term)) or 0
