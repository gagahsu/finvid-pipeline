"""OpenRouter client。

把「句子 context + fuzzy match 候選清單」丟給 model，判斷該不該替換、替換成哪個候選。

採批次判斷：一次送多個可疑詞，大幅降低 request 數（187 個詞 → 約 16 個 request），
免費層的 rate limit 也比較不會踩到。
"""

import json
import re
from pathlib import Path

import httpx

from app.config import settings

API_URL = "https://openrouter.ai/api/v1/chat/completions"

BATCH_SIZE = 12

# 正式流程用的校正 prompt。
#
# 這裡刻意讀檔而不是硬寫字串：先前 llm.SYSTEM_PROMPT 與 prompts/ 底下的變體
# 各自演化，結果 eval 量到最好的版本從來沒被接上正式流程（baseline F1 0.467，
# 而當時 prompts/v5.txt 已經是 0.722）。改成單一來源之後，換版本只要改這一行。
ACTIVE_PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "v5.txt"
SYSTEM_PROMPT = ACTIVE_PROMPT_PATH.read_text(encoding="utf-8")


class LLMError(RuntimeError):
    pass


class RateLimitError(LLMError):
    """配額用盡。

    OpenRouter 免費層是每日 50 個 request，重置在 UTC 00:00。
    這跟連線失敗那種暫時性錯誤不同，重試只會更快燒完額度，
    所以要單獨分類：不重試，並且讓整個 run 直接中止。
    """


def _extract_json(content: str) -> dict:
    """從 model 回應抽出 JSON。

    免費 model 常在 JSON 外面包 markdown，或在 reason 欄位塞未跳脫的引號。
    先照正常方式解析，失敗再退回抓最外層大括號。
    """
    content = content.strip()
    if content.startswith("```"):
        content = re.sub(r"^```(?:json)?|```$", "", content, flags=re.MULTILINE).strip()
    try:
        return json.loads(content)
    except json.JSONDecodeError:
        pass
    for candidate in _brace_spans(content):
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            continue
    raise LLMError(f"model did not return parseable JSON: {content[:200]}")


def _brace_spans(content: str) -> list[str]:
    """抽出內容中所有成對的大括號區塊，長的排前面。

    有些 model（例如 nemotron 系列）會先輸出一段推理文字才給 JSON，而那段
    文字本身也可能帶大括號。用 `\\{.*\\}` 貪婪比對會把推理與 JSON 連在一起
    變成無效字串，所以改成掃描配對 —— 字串內的括號與跳脫字元要跳過，
    否則 reason 欄位裡一個 "}" 就會提早收尾。
    """
    spans: list[str] = []
    depth = 0
    start = -1
    in_string = False
    escaped = False
    for i, ch in enumerate(content):
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            if depth > 0:
                depth -= 1
                if depth == 0:
                    spans.append(content[start : i + 1])
    return sorted(spans, key=len, reverse=True)


def _post_once(
    messages: list[dict], json_mode: bool = True, max_tokens: int | None = None
) -> str:
    if not settings.openrouter_api_key:
        raise LLMError("OPENROUTER_API_KEY not set in backend/.env")

    body: dict = {
        "model": settings.openrouter_model,
        "messages": messages,
        "temperature": 0,
    }
    # 摘要要產出上千字的正文加 IG 文案，不指定上限時各家 model 的預設值差很多，
    # 被截斷的 JSON 連解析都過不了。判斷題輸出短，維持不指定。
    if max_tokens:
        body["max_tokens"] = max_tokens
    if json_mode:
        body["response_format"] = {"type": "json_object"}

    try:
        response = httpx.post(
            API_URL,
            headers={
                "Authorization": f"Bearer {settings.openrouter_api_key}",
                "Content-Type": "application/json",
            },
            json=body,
            timeout=180,
        )
    except httpx.HTTPError as exc:
        raise LLMError(f"request failed: {exc}") from exc

    if response.status_code == 429:
        raise RateLimitError(f"OpenRouter 429: {response.text[:300]}")
    if response.status_code != 200:
        raise LLMError(f"OpenRouter {response.status_code}: {response.text[:300]}")

    # 免費層偶爾在 200 之下回非 JSON 的 body（錯誤頁、SSE 片段）。
    # 這裡一律轉成 LLMError，讓呼叫端能跳過該批而不是整個 run 掛掉。
    try:
        payload = response.json()
    except ValueError as exc:
        raise LLMError(f"non-JSON response body: {response.text[:300]}") from exc

    try:
        return payload["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise LLMError(f"unexpected response shape: {str(payload)[:300]}") from exc


def complete(
    system: str, user: str, json_mode: bool = True, max_tokens: int | None = None
) -> str:
    """單次自由生成。摘要與文案用這支，判斷題走 judge_batch。"""
    return _post(
        [{"role": "system", "content": system}, {"role": "user", "content": user}],
        json_mode=json_mode,
        max_tokens=max_tokens,
    )


def complete_json(
    system: str, user: str, max_tokens: int | None = None, attempts: int = 3
) -> dict:
    """自由生成並解析成 JSON，解析失敗就重試。

    _post 只在 HTTP 層失敗時重試，但免費 model 還有另一種失敗：連線正常、
    回應是 200，內容卻是一段推理文字或被截斷的 JSON。這種情況換一次就好了，
    沒必要讓整個階段掛掉重跑（下載與轉錄都得重來）。

    RateLimitError 不重試 —— 配額問題重試只會燒更快。
    """
    last: LLMError | None = None
    for _ in range(attempts):
        raw = complete(system, user, max_tokens=max_tokens)
        try:
            return _extract_json(raw)
        except LLMError as exc:
            last = exc
    raise last  # type: ignore[misc]


def _post(
    messages: list[dict],
    attempts: int = 3,
    json_mode: bool = True,
    max_tokens: int | None = None,
) -> str:
    """帶退避重試。免費層的暫時性失敗很常見，重試一次通常就過。"""
    import time

    last: LLMError | None = None
    for i in range(attempts):
        try:
            return _post_once(messages, json_mode=json_mode, max_tokens=max_tokens)
        except RateLimitError:
            raise  # 配額問題，重試只會燒更快
        except LLMError as exc:
            last = exc
            if i < attempts - 1:
                time.sleep(2 ** i)
    raise last  # type: ignore[misc]


def judge_batch(items: list[dict], system_prompt: str | None = None) -> dict[int, dict]:
    """批次判斷。

    items 每筆需有 sentence / suspect / candidates。
    回傳 {輸入索引: 判斷結果}；model 漏掉的項目不會出現在結果中。

    system_prompt 可覆寫，供 eval_prompt.py 做 A/B 比較用。
    """
    blocks = []
    for i, item in enumerate(items):
        # 候選若帶 on_screen（app/screenboard.py 掃出來的畫面白名單），
        # 就在名稱後面標出來——這是 LLM 判斷該不該替換最強的旁證。
        # 沒掃過畫面的影片不會有這個欄位，格式就退回原樣。
        cands = "、".join(
            f"{c['symbol']} {c['name_zh']}({c['score']:.0f}"
            + (f"，畫面{'有' if c['on_screen'] else '無'}" if "on_screen" in c else "")
            + ")"
            for c in item["candidates"]
        )
        aligned = item.get("aligned")
        aligned_text = {True: "是", False: "否", None: "無法判定"}[aligned]
        # 詞頻是「這串字本身是不是一個常用中文詞」。成詞的要更小心，
        # 說話者多半就是在講那個意思。
        #
        # 不成詞（0）則是含混訊號：真的誤聽是 0，滑動視窗切壞的殘片也是 0。
        # 試過把「不成詞」明講成不構成替換理由（prompts/v7.txt），殘片誤判
        # （是疊／是開／是電）確實全消失，但 model 整體變保守，連聯軍→聯鈞、
        # 重達→眾達這種真陽性也一起否掉：P 65.0%→73.3%，R 81.2%→68.8%。
        # 漏掉是永久漏掉，所以正式流程留 v5。殘片要在候選生成階段用程式砍。
        freq = item.get("word_freq")
        freq_text = ""
        if freq is not None:
            freq_text = f"，通用詞頻：{freq}" + ("（不成詞）" if freq == 0 else "")
        blocks.append(
            f"[{i}] 句子：{item['sentence']}\n"
            f"    斷詞：{item.get('segmented', '')}\n"
            f"    可疑詞：{item['suspect']}（對齊詞界：{aligned_text}{freq_text}）\n"
            f"    候選：{cands}"
        )

    content = _post(
        [
            {"role": "system", "content": system_prompt or SYSTEM_PROMPT},
            {"role": "user", "content": "\n\n".join(blocks)},
        ]
    )
    payload = _extract_json(content)
    results = payload.get("results", [])
    if not isinstance(results, list):
        raise LLMError(f"unexpected results shape: {str(results)[:200]}")

    out: dict[int, dict] = {}
    for r in results:
        try:
            idx = int(r["index"])
        except (KeyError, TypeError, ValueError):
            continue
        if not 0 <= idx < len(items):
            continue
        # 核對回傳的 term 與該 index 的可疑詞是否相符。
        #
        # 實測 model 會漏掉一筆之後把後續項目重新編號，造成整批位移一格：
        # 「電量」拿到「飛鴻」的判斷、「驚訝」拿到「高就」的判斷。這種錯誤
        # 不會拋例外、結果看起來完全正常，但套回逐字稿就是把字改到別的位置。
        # 只信 index 無法察覺，所以要求 model 回傳原詞當校驗碼。
        term = r.get("term")
        if term is not None and term != items[idx]["suspect"]:
            continue
        out[idx] = r
    return out
