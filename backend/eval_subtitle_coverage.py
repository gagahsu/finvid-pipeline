"""對整支影片跑字幕 OCR，存成 {秒: 字幕} 供覆蓋率分析。

省時間的兩招：
1. 縮到 640x360 再抽幀。實測解析度不影響 OCR 準確率（det 照短邊正規化），
   而 1080p 進模型是原生 2MP，360p 只有 0.23MP。
2. 先用字幕帶的 average hash 去重。字幕每 2-3 秒才換一句，1 秒取樣有大量重複，
   同一個 hash 直接沿用上一次的辨識結果，不重跑 OCR。
"""
import json
import subprocess
import sys
import time
from pathlib import Path


import cv2
import numpy as np

from app import frames, ocr
import eval_subtitle_ocr as E

ROOT = Path(__file__).resolve().parent.parent
WORK = ROOT / "data" / "subtitles"
SRC = ROOT / "test-video.mp4"        # 換影片時改這兩行
VIDEO_ID = "ef_V8R3Ld8Q"
FRAMES = WORK / "frames"
OUT = WORK / f"{VIDEO_ID}.json"
LIMIT = 480          # 掃過的甜蜜點：準確率 97.9、2.52 秒/張
HASH_DIST = 4        # 字幕帶的 aHash 漢明距離門檻，比整張畫面嚴（只有文字在動）


def extract():
    FRAMES.mkdir(exist_ok=True)
    if any(FRAMES.iterdir()):
        return
    subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(SRC),
         "-vf", "fps=1,scale=640:360", "-q:v", "3", str(FRAMES / "%05d.jpg")],
        check=True,
    )


def band_hash(path: Path) -> np.ndarray:
    img = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
    h, w = img.shape
    bx, by, bw, bh = frames.REGIONS["subtitle"]
    crop = img[int(by * h):int((by + bh) * h), int(bx * w):int((bx + bw) * w)]
    small = cv2.resize(crop, (16, 4), interpolation=cv2.INTER_AREA)
    return small > small.mean()


def main():
    extract()
    files = sorted(FRAMES.glob("*.jpg"))
    print(f"frames: {len(files)}", flush=True)
    ocr._engine(LIMIT, "mobile")(str(files[0]))

    out, prev_hash, prev_text, hits = {}, None, "", 0
    t0 = time.time()
    for i, f in enumerate(files):
        ts = int(f.stem)  # fps=1，第 n 張 = 第 n 秒
        h = band_hash(f)
        if prev_hash is not None and int(np.count_nonzero(h != prev_hash)) <= HASH_DIST:
            out[ts] = prev_text
            hits += 1
            continue
        text = ocr.read_band(
            f, frames.REGIONS["subtitle"], min_height=E.MIN_BOX_HEIGHT,
            max_center_offset=E.MAX_CENTER_OFFSET, limit_side_len=LIMIT,
        ).replace(" ", "")
        out[ts] = text
        prev_hash, prev_text = h, text
        if i % 100 == 0:
            done = i + 1
            rate = (time.time() - t0) / done
            print(f"  {done}/{len(files)}  去重命中 {hits}  "
                  f"剩約 {rate * (len(files) - done) / 60:.0f} 分", flush=True)
            OUT.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    OUT.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    print(f"done. OCR {len(files) - hits} 張，去重省下 {hits} 張，"
          f"共 {(time.time() - t0) / 60:.1f} 分", flush=True)


if __name__ == "__main__":
    main()
