"""DeepSeek 客户端（OpenAI 兼容接口），支持图片输入与 JSON 输出。"""
import base64
import json
import mimetypes
import random
import re
import threading
import time
from contextlib import contextmanager

import requests

from . import config

# 单进程内并发限流（当前 start.sh 单进程部署；若未来改为多进程 worker，总并发 = 进程数 × LLM_MAX_CONCURRENCY）。
# 采用双层无死锁信号量：
# - _GLOBAL_SEM 上限为 LLM_MAX_CONCURRENCY（默认 8），兜底全进程总并发；
# - _RANK_SEM 上限为 max(1, LLM_MAX_CONCURRENCY - 2)（默认 6），供批量打分使用，固定为识图/拆词预留 2 槽；
# - 批量打分始终按 _RANK_SEM → _GLOBAL_SEM 顺序获取，识图/拆词仅获取 _GLOBAL_SEM，不存在环路死锁。
_GLOBAL_SEM = threading.Semaphore(config.LLM_MAX_CONCURRENCY)
_RANK_SEM = threading.Semaphore(max(1, config.LLM_MAX_CONCURRENCY - 2))


def configure_concurrency(max_concurrency: int) -> None:
    """调整并发上限（主要用于单元测试或运行时重配）。"""
    global _GLOBAL_SEM, _RANK_SEM
    n = max(1, int(max_concurrency))
    _GLOBAL_SEM = threading.Semaphore(n)
    _RANK_SEM = threading.Semaphore(max(1, n - 2))


@contextmanager
def _llm_slot(pool: str):
    if pool == "rank":
        with _RANK_SEM:
            with _GLOBAL_SEM:
                yield
    else:
        with _GLOBAL_SEM:
            yield


class LLMError(RuntimeError):
    pass


def _image_part(image_path: str) -> dict:
    mime = mimetypes.guess_type(image_path)[0] or "image/jpeg"
    with open(image_path, "rb") as f:
        b64 = base64.b64encode(f.read()).decode()
    return {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}}


def parse_json(text: str):
    """容错解析：去掉 ```json 围栏，截取第一个完整 JSON 对象。"""
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end > start:
            return json.loads(text[start : end + 1])
        raise


def chat_json(system: str, user: str, image_path: str | None = None,
              model: str | None = None, max_tokens: int = 8000, retries: int = 2,
              pool: str = "default") -> dict:
    if not config.DEEPSEEK_API_KEY:
        raise LLMError("缺少 DEEPSEEK_API_KEY，请在 .env 中配置")
    content = [{"type": "text", "text": user}]
    if image_path:
        content.append(_image_part(image_path))
    body = {
        "model": model or (config.VISION_MODEL if image_path else config.TEXT_MODEL),
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": content if image_path else user},
        ],
        "response_format": {"type": "json_object"},
        "max_tokens": max_tokens,
    }
    last_err = None
    for attempt in range(retries + 1):
        try:
            with _llm_slot(pool):
                r = requests.post(
                    f"{config.DEEPSEEK_BASE_URL}/chat/completions",
                    headers={"Authorization": f"Bearer {config.DEEPSEEK_API_KEY}"},
                    json=body,
                    timeout=(10, 180),
                )
            if r.status_code in (429, 500, 502, 503, 504):
                raise LLMError(f"HTTP {r.status_code}: {r.text[:200]}")
            if r.status_code != 200:
                # 非重试类错误直接抛出
                raise LLMError(f"HTTP {r.status_code}: {r.text[:300]}")
            msg = r.json()["choices"][0]["message"]["content"] or ""
            return parse_json(msg)
        except (requests.RequestException, LLMError, json.JSONDecodeError, KeyError) as e:
            last_err = e
            if isinstance(e, LLMError) and "HTTP 4" in str(e) and "HTTP 429" not in str(e):
                break
            if attempt < retries:
                time.sleep(2 * (attempt + 1) + random.uniform(0, 0.5))
    raise LLMError(f"DeepSeek 调用失败：{last_err}")
