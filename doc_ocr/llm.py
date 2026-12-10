"""Small async client for an OpenAI-compatible chat API (vLLM)."""
from __future__ import annotations

import asyncio
import base64
import json
import re
from typing import Any

import httpx

from doc_ocr.reasoning import ThinkingStatus, reasoning_field, strip_reasoning


class LLMError(RuntimeError):
    pass


def parse_json(text: str) -> dict[str, Any] | None:
    text, _ = strip_reasoning(text)
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except ValueError:
        pass
    start, end = text.find("{"), text.rfind("}")
    if start >= 0 and end > start:
        try:
            obj = json.loads(text[start:end + 1])
            return obj if isinstance(obj, dict) else None
        except ValueError:
            return None
    return None


class ChatClient:
    def __init__(self, base_url: str, api_key: str, model: str, *, timeout: float = 180.0,
                 disable_thinking: bool = True, max_parallel: int = 16):
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        self.model = model
        self.disable_thinking = disable_thinking
        self.thinking = ThinkingStatus("Q&A")
        self._json_mode = True
        self._sem = asyncio.Semaphore(max_parallel)
        self._client = httpx.AsyncClient(base_url=base_url.rstrip("/"), headers=headers,
                                         timeout=httpx.Timeout(timeout, connect=10.0))

    async def aclose(self) -> None:
        await self._client.aclose()

    async def chat(self, system: str, user: str, *, max_tokens: int = 2048, temperature: float = 0.0,
                   json_mode: bool = False, images: list[bytes] | None = None) -> str:
        content: Any = user
        if images:
            content = [{"type": "image_url",
                        "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(i).decode("ascii")}}
                       for i in images] + [{"type": "text", "text": user}]
        payload: dict[str, Any] = {
            "model": self.model, "temperature": temperature, "max_tokens": max_tokens,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": content}],
        }
        if json_mode and self._json_mode:
            payload["response_format"] = {"type": "json_object"}
        if self.disable_thinking:
            payload["chat_template_kwargs"] = {"enable_thinking": False}
        last = ""
        async with self._sem:
            for attempt in range(3):
                try:
                    resp = await self._client.post("/chat/completions", json=payload)
                except httpx.TimeoutException as exc:
                    # A model that did not answer within the timeout will not do better on a second try:
                    # fail now instead of multiplying the wait.
                    raise LLMError(f"the model did not answer within {self._client.timeout.read:.0f}s") from exc
                except httpx.HTTPError as exc:  # connection refused / reset: retry briefly
                    last = f"{type(exc).__name__}: {exc}"
                    await asyncio.sleep(1.0 * (attempt + 1))
                    continue
                if resp.status_code == 400:
                    body = resp.text
                    if "chat_template_kwargs" in payload and ("chat_template_kwargs" in body or "enable_thinking" in body):
                        payload.pop("chat_template_kwargs")
                        self.disable_thinking = False
                        self.thinking.rejected(body)
                        continue
                    if "response_format" in payload:
                        payload.pop("response_format")
                        self._json_mode = False
                        continue
                if resp.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                    last = f"HTTP {resp.status_code}: {resp.text[:200]}"
                    await asyncio.sleep(1.0 * (attempt + 1))
                    continue
                if resp.status_code >= 400:
                    raise LLMError(f"HTTP {resp.status_code}: {resp.text[:300]}")
                try:
                    msg = resp.json()["choices"][0]["message"]
                    content = msg.get("content") or ""
                except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
                    raise LLMError(f"unexpected response: {resp.text[:200]}") from exc
                if "chat_template_kwargs" in payload:
                    self.thinking.accepted()
                text, had = strip_reasoning(content if isinstance(content, str) else "")
                if had or reasoning_field(msg):
                    self.thinking.saw_reasoning()
                    if not text:
                        raise LLMError("the model used its whole reply for reasoning (thinking is on: serve the "
                                       "non-thinking model, see /health)")
                return text
        raise LLMError(last or "LLM request failed")

    async def chat_json(self, system: str, user: str, **kw) -> dict[str, Any]:
        for _ in range(2):
            text = await self.chat(system, user, json_mode=True, **kw)
            obj = parse_json(text)
            if obj is not None:
                return obj
        raise LLMError("the model did not return valid JSON")
