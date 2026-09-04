"""RapidOCR 本機文字辨識。

套件是 rapidocr 3.x，用 PP-OCRv5 的 mobile 權重。

模型選擇是量出來的（7 格字幕正解 x 3 種解析度，見 eval_subtitle_ocr.py）：

    模型                    360p   720p   1080p    速度
    PP-OCRv3 mobile（舊）   94.3   93.9    90.6    7.89 秒/張
    PP-OCRv5 mobile        98.7   98.1   100.0    6.83 秒/張   ← 用這個
    PP-OCRv5 server       100.0  100.0   100.0   77.86 秒/張
    PP-OCRv4 server        96.6   97.4    96.8

v5 mobile 比舊的 v3 mobile 又快又準，沒有取捨。server 版雖然滿分但慢 10 倍，
2900 張字幕幀要跑 63 小時，只適合抽查；要用就傳 model_type="server"。
注意 v4 server 輸給 v5 mobile——不是模型越大越好，是 v5 這一代對繁中的改進。

辨識繁中字形沒問題（字形本來就在訓練集裡），
但輸出會被語言模型拉回簡體：「領軍」變「领軍」、「營收」變「营收」、
「漲跌」變「涨跌」。所以一律過 OpenCC s2twp 轉回台灣繁體，
否則後續拿去跟 tickers 表比對會整片對不上。

s2twp 而非 s2t：s2twp 帶台灣慣用詞轉換，跟 tickers 表的來源
（TWSE/TPEx 公開資料）用字一致。
"""

from __future__ import annotations

import functools
from dataclasses import dataclass
from pathlib import Path

# RapidOCR 與 OpenCC 都是重量級初始化（載 ONNX 模型、載轉換字典），
# 全程只該做一次。用 lru_cache 當 lazy singleton，import 這個模組本身不付代價。


# det 前處理會依 limit_side_len 縮放輸入，預設 736，而且 limit_type 是
# **min**（短邊），不是長邊：短邊小於 736 就等比放大到 736，大於就不動。
#
# 兩個推論：
#
# 1. 360p 與 720p 的畫面都會被內插拉到短邊 736 才進模型，兩者到模型眼裡
#    尺寸一樣，差別只剩內插品質——這才是「解析度加倍只換到 4 分」的原因。
#    1080p 短邊 1080 > 736，不會被動，等於原生進模型。
#    實測三種解析度分數幾乎一樣，所以**畫面 OCR 不需要下載高解析度來源**。
# 2. 細長的裁切帶會被暴力放大：1202x60 的字幕條短邊是 60，放大倍率
#    736/60 ≈ 12.3 倍，變成一張 14760x736 的糊圖。偵測在那上面直接失效。
#    這就是 read_band() 存在的理由。
DET_LIMIT_SIDE_LEN = 736


# maxsize 不是 1：掃描參數時會在幾個組合之間來回，快取只留一份會每次重載
# ONNX 模型（server 權重一個就 85MB）。
@functools.lru_cache(maxsize=4)
def _engine(limit_side_len: int = DET_LIMIT_SIDE_LEN, model_type: str = "mobile"):
    from rapidocr import EngineType, ModelType, OCRVersion, RapidOCR

    mt = ModelType.SERVER if model_type == "server" else ModelType.MOBILE
    return RapidOCR(
        params={
            "Det.engine_type": EngineType.ONNXRUNTIME,
            "Det.ocr_version": OCRVersion.PPOCRV5,
            "Det.model_type": mt,
            "Det.limit_side_len": limit_side_len,
            "Rec.engine_type": EngineType.ONNXRUNTIME,
            "Rec.ocr_version": OCRVersion.PPOCRV5,
            "Rec.model_type": mt,
        }
    )


@functools.lru_cache(maxsize=1)
def _converter():
    import opencc

    return opencc.OpenCC("s2twp")


# s2twp 會把「台」正規化成「臺」（臺股、臺積電）。那是公文用字，
# 財經場合與 tickers 表（TWSE/TPEx 來源）一律寫「台」——台積電、台星科、台達電。
# 不改回來的話，OCR 讀到的股名會比對不上字典。
_TW_FIXES = str.maketrans({"臺": "台"})


def to_traditional(text: str) -> str:
    return _converter().convert(text).translate(_TW_FIXES)


@dataclass
class Box:
    """一個辨識框。

    x/y 是框中心，用來做同列分群（表格的股號與股名在同一列）。
    height 用來排除雜訊小框。
    """

    text: str
    score: float
    x: float
    y: float
    height: float

    @property
    def is_reliable(self) -> bool:
        """實測 0.5 以下幾乎都是背景雜訊誤判（棚內裝飾、圖表格線）。"""
        return self.score >= 0.5


def read(
    image_path: Path,
    min_score: float = 0.0,
    limit_side_len: int = DET_LIMIT_SIDE_LEN,
    model_type: str = "mobile",
) -> list[Box]:
    """辨識單張圖，回傳繁體化的辨識框。

    rapidocr 3.x 回傳一個結果物件，boxes / txts / scores 三個平行陣列；
    整張圖沒有文字時三個都是 None，不是空陣列。
    """
    res = _engine(limit_side_len, model_type)(str(image_path))
    boxes: list[Box] = []
    if res.boxes is None:
        return boxes
    for points, text, score in zip(res.boxes, res.txts, res.scores):
        score = float(score)
        if score < min_score:
            continue
        ys = [p[1] for p in points]
        xs = [p[0] for p in points]
        boxes.append(
            Box(
                text=to_traditional(text).strip(),
                score=score,
                x=(min(xs) + max(xs)) / 2,
                y=(min(ys) + max(ys)) / 2,
                height=max(ys) - min(ys),
            )
        )
    return boxes


def read_text(image_path: Path, min_score: float = 0.0) -> str:
    """只要文字、不要座標時用這個。依閱讀順序（上到下、左到右）串接。"""
    boxes = sorted(read(image_path, min_score), key=lambda b: (round(b.y / 10), b.x))
    return " ".join(b.text for b in boxes if b.text)


def read_band(
    image_path: Path,
    band: tuple[float, float, float, float],
    min_score: float = 0.0,
    min_height: float = 0.0,
    max_center_offset: float | None = None,
    limit_side_len: int = DET_LIMIT_SIDE_LEN,
    model_type: str = "mobile",
) -> str:
    """辨識整張圖，只取落在指定比例區域內的辨識框，串成一行文字。

    刻意不先裁切再辨識。裁成一條細長的字幕帶（例如 1202x60）會讓 det 模型
    整個失效：前處理照短邊放大（見 DET_LIMIT_SIDE_LEN），60px 高的條會被
    內插放大 12 倍變成 14760x736 的糊圖，偵測不出任何文字行，RapidOCR 就
    退化成「整張圖當成一行」硬讀。那一行同時含台標、背景投影片與字幕，
    又被壓成 20:1 塞進 rec 的 48x320 輸入，筆畫糊掉——實測「來」讀成「萊」、
    「為」讀成「羞」。同一格餵整張畫面則是 100 分。

    餵整張畫面時 det 會把字幕、台標、棚內螢幕、標題條各自切成獨立的框，
    再用座標與框高挑出要的那些即可（字幕框高約 42-53px，螢幕表格只有 23-26px，
    差一倍，很好分）。

    band 是 (x, y, w, h) 比例，與 frames.REGIONS 同一套座標。
    min_height 也是比例（相對於畫面高度），用來濾掉同一帶裡的小字。

    max_center_offset 是「框中心離畫面水平中線的最大距離」，同樣是比例。
    燒死的口說字幕一律置中（實測 7 格都落在中線 ±20px），而同一條帶裡的
    干擾——棚內螢幕的走勢圖標註、投影片文字——是靠左或靠右的
    （x=105、x=329 對比字幕的 x=623-634）。用置中當判準比用框高可靠：
    @1180 那格的投影片文字框高 51px，比字幕的 42px 還高，靠高度會挑錯。
    這條假設只對「字幕置中」的版面成立，跟 REGIONS 一樣是每個來源各自的設定。
    """
    import cv2

    image = cv2.imread(str(image_path))
    if image is None:
        raise RuntimeError(f"cannot read image: {image_path}")
    height, width = image.shape[:2]
    bx, by, bw, bh = band
    x0, x1 = bx * width, (bx + bw) * width
    y0, y1 = by * height, (by + bh) * height
    floor = min_height * height

    center = width / 2
    picked = [
        b
        for b in read(image_path, min_score, limit_side_len, model_type)
        if x0 <= b.x <= x1
        and y0 <= b.y <= y1
        and b.height >= floor
        and (max_center_offset is None or abs(b.x - center) <= max_center_offset * width)
    ]
    return " ".join(b.text for b in sorted(picked, key=lambda b: b.x) if b.text)
