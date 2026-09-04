"""影片畫面取樣與去重。

財經節目的資訊密度不在聲音，在畫面：主持人念「三零一九亞光」時，
螢幕上同時印著「3019 亞光」。畫面上的股號是節目組打的，不是語音辨識猜的，
所以拿它當校正的候選來源，比從整張 1,983 檔的字典裡撈可靠得多。

取樣策略是「先切後認」：ffmpeg 一次把整段影片按固定間隔切成裁切過的小圖，
再用 average hash 把連續相同的畫面收斂成一張代表圖，只有代表圖才進 OCR。
節目的表格通常會停在畫面上十幾秒到一分鐘，去重後張數會掉一個量級，
而 OCR 才是整條流程的瓶頸（螢幕區約 2.3 秒/張）。
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

# 各區域的裁切範圍，以畫面寬高的比例表示（x, y, w, h）。
#
# 刻意不寫死像素：目前手上的來源是 640x360，日後換 720p/1080p 重抓時
# 同一組比例仍然成立，不必重新量。
#
# 這組數值是「理財達人秀」的版面，其他頻道版面不同，之後應該搬到
# sources 表變成每個來源各自的設定。
REGIONS = {
    # 燒死在畫面上的口說字幕。
    #
    # 左邊界從 0 改成 0.06，是為了切掉左下角台標的黃色三角形——OCR 每一格
    # 都把它讀成一個「人」字黏在句首。實測 7 格字幕的平均字元相似度：
    #
    #   左邊界   0.00   0.06   0.10   0.14   0.18   0.22
    #   相似度   72.8   77.3   76.5   79.2   81.5   81.6
    #
    # 分數還會繼續往上，但 0.18 以後開始切掉長字幕的開頭（實測 @1296s 的
    # 「有售額載2024年成接25%」與 @1981s 的「NEXTON我們搭一下散裝船」
    # 都被砍頭）。字幕漏字比多一個「人」嚴重，所以停在 0.06。
    "subtitle": (0.060, 0.694, 0.940, 0.084),
    # 棚內大螢幕：個股表格、K 線、法人籌碼都在這裡
    "screen": (0.266, 0.017, 0.734, 0.728),
    # 底部紅色標題條：該段落的主題，換段才變
    "banner": (0.125, 0.789, 0.875, 0.133),
}

# 各區域的取樣間隔（秒）與放大倍率。
#
# 間隔：字幕每 2-3 秒換一句，取樣過疏會整句漏掉，所以 1 秒；
# 螢幕表格與標題條停留久，3 秒與 5 秒就夠，可省下大量 OCR。
#
# 放大倍率：360p 下字幕字高只有約 16px，放大後辨識率確實比較好
# （實測 3x=61.8、5x=74.0），但 5x 之後就飽和，8x 一分都不多。
# 放大是內插，不會生出原本沒有的資訊。
#
# 來源解析度變高時要把倍率調回來：720p 實測 1x=81.3 最好，
# 3x 反而掉到 79.6。倍率開太大只是浪費 OCR 時間又傷準確率。
# 量測工具是 eval_subtitle_ocr.py。
SAMPLING = {
    "subtitle": (1.0, 5),
    "screen": (3.0, 3),
    "banner": (5.0, 3),
}

# average hash 的漢明距離門檻：低於此值視為同一個畫面。
#
# 8 是實測值。字幕區換句時整條文字都變，距離遠大於 8；
# 而主播講話時背景會有輕微晃動與壓縮雜訊，距離通常在 3 以內。
HASH_DISTANCE = 8


@dataclass
class Frame:
    path: Path
    timestamp: float


def _crop_filter(region: str, upscale: int) -> str:
    x, y, w, h = REGIONS[region]
    # ffmpeg 的 crop 接受運算式，直接用 in_w/in_h 讓它自己算，
    # 這樣同一條 filter 不必知道來源解析度。
    return (
        f"crop=in_w*{w}:in_h*{h}:in_w*{x}:in_h*{y},"
        f"scale=iw*{upscale}:ih*{upscale}:flags=lanczos"
    )


def extract(
    video: Path,
    region: str,
    out_dir: Path,
    start: float | None = None,
    end: float | None = None,
) -> list[Frame]:
    """把指定區域按取樣間隔切成圖檔，回傳含時間軸的清單（尚未去重）。"""
    interval, upscale = SAMPLING[region]
    out_dir.mkdir(parents=True, exist_ok=True)
    for stale in out_dir.glob(f"{region}_*.png"):
        stale.unlink()

    cmd = ["ffmpeg", "-v", "error"]
    if start is not None:
        cmd += ["-ss", str(start)]
    cmd += ["-i", str(video)]
    if end is not None:
        cmd += ["-to", str(end - (start or 0))]
    cmd += [
        "-vf", f"fps=1/{interval},{_crop_filter(region, upscale)}",
        "-y", str(out_dir / f"{region}_%05d.png"),
    ]
    subprocess.run(cmd, check=True)

    offset = start or 0.0
    frames = []
    for path in sorted(out_dir.glob(f"{region}_*.png")):
        # ffmpeg 的輸出編號從 1 開始，第 n 張對應第 (n-1) 個取樣點
        n = int(path.stem.rsplit("_", 1)[1])
        frames.append(Frame(path=path, timestamp=offset + (n - 1) * interval))
    return frames


def _ahash(path: Path) -> np.ndarray:
    """average hash：縮成 8x8 灰階，與平均值比大小得 64 bit。

    對壓縮雜訊與細微亮度變化不敏感，正好是這裡要的：
    只想知道「畫面上的字換了沒」，不在乎背景有沒有抖。
    """
    img = cv2.imdecode(np.fromfile(str(path), dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
    if img is None:
        return np.zeros(64, dtype=bool)
    small = cv2.resize(img, (8, 8), interpolation=cv2.INTER_AREA)
    return (small > small.mean()).flatten()


@dataclass
class Shot:
    """一段畫面內容不變的區間，以代表圖與起訖時間表示。"""

    frame: Frame
    start: float
    end: float
    count: int


def dedupe(frames: list[Frame], distance: int = HASH_DISTANCE) -> list[Shot]:
    """把連續相同的取樣圖收斂成 shot，只保留每段的第一張當代表。

    保留起訖時間是為了讓 OCR 結果能對回時間軸：知道「3019 亞光」這張表
    出現在 14:50-15:40，就能把它跟同時段的逐字稿綁在一起。
    """
    shots: list[Shot] = []
    prev_hash: np.ndarray | None = None
    for f in frames:
        h = _ahash(f.path)
        if prev_hash is not None and int(np.count_nonzero(h != prev_hash)) <= distance:
            shots[-1].end = f.timestamp
            shots[-1].count += 1
            continue
        shots.append(Shot(frame=f, start=f.timestamp, end=f.timestamp, count=1))
        prev_hash = h
    return shots


def sample(
    video: Path,
    region: str,
    work_dir: Path,
    start: float | None = None,
    end: float | None = None,
) -> list[Shot]:
    """extract + dedupe 的組合，一般直接用這個。"""
    return dedupe(extract(video, region, work_dir, start=start, end=end))


if __name__ == "__main__":
    import sys

    video = Path(sys.argv[1])
    region = sys.argv[2] if len(sys.argv) > 2 else "screen"
    work = video.parent / f"frames_{video.stem}" / region
    raw = extract(video, region, work)
    shots = dedupe(raw)
    print(f"{region}: {len(raw)} sampled -> {len(shots)} shots")
