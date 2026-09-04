"""字幕 OCR 準確率基準。

要回答的問題是：燒在畫面上的字幕，OCR 出來的品質夠不夠取代 Whisper？

夠的話整條路會好走很多——字幕是節目編輯打字打出來的，股票名稱本來就是對的，
可以直接繞過 Whisper 的同音誤聽（緯創→為創、長榮航→長農航），
校正模組的重要性大幅下降。

判準抓 95%：財經內容錯一個字的代價高，低於這個數字不值得換。

## 實測結論（2026-09-04 更新）：準確率過關了，但覆蓋率還沒驗

    模型                    360p   720p   1080p    速度
    PP-OCRv3 mobile（舊）   94.3   93.9    90.6    7.89 秒/張
    PP-OCRv5 mobile        98.7   98.1   100.0    6.83 秒/張   ← 現在用這個
    PP-OCRv5 server       100.0  100.0   100.0   77.86 秒/張
    PP-OCRv4 server        96.6   97.4    96.8

之前記的「81.3，天花板 92，這條路封掉」是錯的，有兩個獨立的原因：

1. **裁切把偵測器餵壞了。** 舊做法先把字幕帶裁成 1202x60 再送 OCR，而 det 的
   前處理是照短邊放大到 736，那條細長圖會被放大 12 倍變糊，偵測不出文字行，
   RapidOCR 退化成「整張圖當一行」硬讀，連台標與背景投影片都讀進同一行。
   改成整張畫面辨識、再按座標挑框（ocr.read_band）就解決：81.3 → 94.3。
2. **模型太舊。** 剩下的錯誤全是形近字（殺→毅、實→寶、開→關），
   換 PP-OCRv5 mobile 之後全部消失：94.3 → 98.7，而且比舊模型還快。

解析度不影響結果（det 照短邊正規化到 736），**360p 就夠，不必下載 1080p**。

## 還沒驗的：覆蓋率

準確率只回答「有字幕的那幾格讀得準不準」，不回答「字幕有沒有涵蓋所有講出來的話」。
節目字幕是編輯挑重點打的，很可能不是逐句全上。要取代 Whisper 必須先量這個，
量法是拿 Whisper 逐字稿當基準，看字幕 OCR 的結果覆蓋了其中多少比例。
在那之前**不要把 Whisper 拿掉**。

另外 GROUND_TRUTHS 每支影片只有 7 格，樣本很小。要拿這個數字做架構決策
（例如「字幕直接當逐字稿」）之前應該先擴到 30-50 格。

    python eval_subtitle_ocr.py ../test-video.mp4                 # 預設 whole 模式
    python eval_subtitle_ocr.py ../test-video.mp4 --mode crop     # 舊的裁切做法，留著對照
"""

import argparse
import subprocess
import sys
from pathlib import Path

from rapidfuzz import fuzz

from app import frames, ocr

# 各測試影片的字幕正解，人工逐格核對。標點一律不收，因為節目字幕本身沒有標點，
# OCR 讀到的點多半是雜訊。
#
# 注意：`test-video` 跟 `ef_V8R3Ld8Q` **不是同一集**。
# 這件事先前記錯了（HANDOVER 與本檔都寫成同一支），實際比對逐字稿才發現：
# DB 裡 ef_V8R3Ld8Q 的逐字稿含「PSU」「VDC」「伏特」，那是 1080p 下載回來的內容；
# 本機 test-video*.mp4 講的是航運與「中小型船隻」，逐字稿裡完全沒有。
# 校正評測（data/eval）跑的是 ef_V8R3Ld8Q，字幕 OCR 早期的數字跑的是 test-video。
# 兩者版面相同、結論可以互相參考，但**分數不能混著比**。
GROUND_TRUTHS = {
    "test-video": {
        120: "所以不要再重蹈覆轍的話",
        620: "但是萬一你被套牢",
        1180: "通通都來了",
        1500: "這個是大戶已經要千張了",
        2100: "是今天賺了",
        2400: "就是來回操作賺價差為主",
        2700: "所謂的這個中小型船隻",
    },
    # ef_V8R3Ld8Q，1080p（full1080.webm）。@1180 那格字幕壓在
    # 「川普最新301關稅」的圖卡上，是刻意留著的困難案例。
    "ef_V8R3Ld8Q": {
        120: "也殺到一個相對的低位階",
        620: "我回去看一看",
        1180: "是加了2倍是",
        1500: "其實大家早就應該怎麼樣",
        2100: "就反應比較差了一點點是",
        2400: "我們知道P等於I平方R",
        2700: "它比別人更早開始跌對",
    },
}


def pick_truth(video: Path, override: str | None) -> dict[int, str]:
    """依檔名挑正解。正解跟影片綁死，挑錯了測出來的數字沒有意義。"""
    key = override or next(
        (k for k in GROUND_TRUTHS if k in video.stem), None
    )
    if key not in GROUND_TRUTHS:
        raise SystemExit(
            f"{video.name} 沒有對應的正解。已有：{'、'.join(GROUND_TRUTHS)}，"
            "換影片要先人工建一份，用 --truth 指定。"
        )
    return GROUND_TRUTHS[key]


TARGET = 95.0

# 字幕框的最小高度，佔畫面高度的比例。字幕約 0.06（720p 下 42-53px），
# 棚內螢幕表格約 0.035（23-26px），取中間。
MIN_BOX_HEIGHT = 0.045

# 字幕框中心離畫面中線的容許距離（比例）。實測 7 格都在 ±20px 內（720p 下
# 是 0.016），放寬到 0.05 仍然擋得掉 x=105 與 x=329 那兩個干擾框。
MAX_CENTER_OFFSET = 0.05


def bench(video: Path, out_dir: Path, upscale: int, min_score: float,
          mode: str, limit_side_len: int, truth_map: dict[int, str]) -> float:
    """跑 GROUND_TRUTH 那幾格，回傳平均字元相似度。

    mode="crop"：舊做法，先把字幕帶裁出來再 OCR（見下方 whole 的說明為何不好）。
    mode="whole"：整張畫面丟 OCR，再用座標挑出字幕框。
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    scores = []
    for ts, truth in truth_map.items():
        path = out_dir / f"{video.stem}_{mode}_{upscale}x_{ts}.png"
        cmd = ["ffmpeg", "-v", "error", "-ss", str(ts), "-i", str(video), "-frames:v", "1"]
        if mode == "crop":
            cmd += ["-vf", frames._crop_filter("subtitle", upscale)]
        subprocess.run(cmd + ["-y", str(path)], check=True)

        if mode == "crop":
            got = ocr.read_text(path, min_score=min_score).replace(" ", "")
        else:
            # 字幕框比棚內表格的字大一倍（42-53px vs 23-26px @720p），
            # 用框高擋掉落在同一條帶裡的表格文字。
            got = ocr.read_band(
                path,
                frames.REGIONS["subtitle"],
                min_score=min_score,
                min_height=MIN_BOX_HEIGHT,
                max_center_offset=MAX_CENTER_OFFSET,
                limit_side_len=limit_side_len,
            ).replace(" ", "")
        score = fuzz.ratio(got, truth)
        scores.append(score)
        print(f"  {score:5.1f}  @{ts:>4}s  OCR  {got}")
        print(f"                正解  {truth}")
    return sum(scores) / len(scores)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("video")
    ap.add_argument("--upscale", type=int, default=None,
                    help="覆寫 frames.SAMPLING 的放大倍率；來源解析度變高時應該調降")
    ap.add_argument("--min-score", type=float, default=0.4)
    ap.add_argument("--work", default=None)
    ap.add_argument("--truth", choices=sorted(GROUND_TRUTHS), default=None,
                    help="指定要用哪一份正解；省略則依檔名判斷")
    ap.add_argument("--mode", choices=["whole", "crop"], default="whole",
                    help="whole=整張畫面 OCR 後挑框（預設）；crop=舊的先裁切做法")
    ap.add_argument("--limit-side-len", type=int, default=ocr.DET_LIMIT_SIDE_LEN,
                    help="det 前處理的短邊下限，只在 whole 模式有意義")
    args = ap.parse_args()

    video = Path(args.video)
    if not video.exists():
        print(f"找不到 {video}", file=sys.stderr)
        return 1

    upscale = args.upscale or frames.SAMPLING["subtitle"][1]
    work = Path(args.work) if args.work else video.parent / f"frames_{video.stem}" / "bench"

    truth_map = pick_truth(video, args.truth)
    avg = bench(video, work, upscale, args.min_score, args.mode, args.limit_side_len, truth_map)
    verdict = "可以考慮取代 Whisper" if avg >= TARGET else "不足以取代 Whisper"
    print(
        f"\n{video.name}  {args.mode}  短邊下限 {args.limit_side_len}  "
        f"平均字元相似度 {avg:.1f}  → {verdict}（門檻 {TARGET}）"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
