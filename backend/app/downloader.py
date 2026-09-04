"""YouTube 音訊下載。

用 yt-dlp 並強制 `player_client=mweb`，搭配本機的 bgutil PO token provider。
這兩件事缺一不可，實測（影片 ef_V8R3Ld8Q，2026-09-04）：

    android_vr（yt-dlp 預設）  有 POT 也回 403
    web / web_safari / ios     拿不到 itag 140
    tv                         The page needs to be reloaded
    mweb + POT                 45.16 MiB 完整下載 ✓

先前用 pytubefix：能解到 itag 140 的 URL，但每個 URL 只允許一次 range 請求，
之後一律 403（換分段大小無效）。根因是 SABR 串流要 PO token，不是下載器的問題，
所以換成 yt-dlp 讓 provider plugin 去補 token，而不是繼續繞限流。

前置需求
--------
1. `pip install -r requirements.txt`（含 bgutil-ytdlp-pot-provider plugin）
2. POT server 要在 127.0.0.1:4416 常駐（plugin 只是 client，token 由 server 產）：

       git clone --single-branch --branch 1.3.2 \
           https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git
       cd bgutil-ytdlp-pot-provider/server && npm ci && npx tsc
       node build/main.js

   plugin 與 server 的版本要一致，不然 yt-dlp 會警告且不受支援。
"""

from pathlib import Path

import httpx
from yt_dlp import YoutubeDL

POT_PING_URL = "http://127.0.0.1:4416/ping"

# itag 140 是 m4a 音訊。指定順序而不是只寫 bestaudio，是因為後備格式可能是
# webm/opus，轉錄那端拿到什麼副檔名都能跑，但檔名要能對得上 video_id。
AUDIO_FORMAT = "140/bestaudio[ext=m4a]/bestaudio"


def pot_server_alive(timeout: float = 3.0) -> bool:
    try:
        return httpx.get(POT_PING_URL, timeout=timeout).status_code == 200
    except httpx.HTTPError:
        return False


def download_audio(url: str, out_dir: Path) -> Path:
    """下載影片音訊，回傳存檔路徑。檔名為 video_id.<副檔名>。"""
    out_dir.mkdir(parents=True, exist_ok=True)

    # 沒有 POT server 時 yt-dlp 只會印一行 WARNING，然後照樣跑到 403 才失敗。
    # 那個錯誤看起來像 YouTube 擋人，其實是本機服務沒開，先擋下來講清楚。
    if not pot_server_alive():
        raise RuntimeError(
            f"bgutil POT server 沒有回應（{POT_PING_URL}）。"
            "沒有 PO token 一定會 403，啟動方式見本檔 docstring。"
        )

    opts = {
        "format": AUDIO_FORMAT,
        "outtmpl": str(out_dir / "%(id)s.%(ext)s"),
        "extractor_args": {"youtube": {"player_client": ["mweb"]}},
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
    }
    with YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
        path = Path(ydl.prepare_filename(info))

    # FixupM4a 之類的後處理會換副檔名，prepare_filename 給的是後處理前的名字。
    if not path.exists():
        matches = sorted(out_dir.glob(f"{info['id']}.*"))
        if not matches:
            raise RuntimeError(f"download reported success but no file for {info['id']}")
        path = matches[0]
    return path


if __name__ == "__main__":
    import sys

    path = download_audio(sys.argv[1], Path(sys.argv[2]))
    print(f"Saved: {path} ({path.stat().st_size / 1024 / 1024:.1f} MiB)")
