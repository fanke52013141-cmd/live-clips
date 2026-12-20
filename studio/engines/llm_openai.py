"""OpenAI-compatible Chat API LLM client for SliceStudio.

Supports any provider exposing the standard OpenAI Chat Completions API:
OpenAI, DeepSeek, Qwen DashScope (compatible-mode), Gemini OpenAI endpoint,
88API / OneAPI / vLLM / LM Studio / Ollama `/v1`.

Configuration via EngineContext.env or process environment:
- SLICE_STUDIO_LLM_API_KEY (or OPENAI_API_KEY)
- SLICE_STUDIO_LLM_MODEL (required, e.g. qwen-plus / deepseek-chat / gpt-4o-mini)
- SLICE_STUDIO_LLM_BASE_URL (optional, default https://api.openai.com/v1)
"""
from __future__ import annotations

import json
import os
import re
from typing import Any, Callable

import jsonschema

from studio.engines.base import EngineContext

_DEFAULT_BASE_URL = "https://api.openai.com/v1"
_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)
_NON_RETRYABLE_STATUS = {400, 401, 402, 403, 404, 422}


def _env_first(env: dict[str, str], *keys: str) -> str:
    for k in keys:
        val = (env.get(k) or os.environ.get(k, "")).strip()
        if val:
            return val
    return ""


def _parse_json_object(raw: str) -> dict[str, Any]:
    text = _CODE_FENCE_RE.sub("", (raw or "").strip()).strip()
    if not text:
        raise ValueError("LLM 返回空内容")
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        # Try extracting outermost JSON object or repairing with json_repair
        start = text.find("{")
        end = text.rfind("}")
        candidate = text[start : end + 1] if start >= 0 and end > start else text
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            try:
                from json_repair import repair_json

                parsed = json.loads(repair_json(candidate))
            except Exception as err:
                raise ValueError(f"LLM 返回无法解析的 JSON: {err}") from err
    if not isinstance(parsed, dict):
        raise ValueError("LLM 返回的 JSON 必须是对象")
    return parsed


def _default_client_factory(api_key: str, base_url: str, timeout: float) -> Any:
    from openai import OpenAI

    return OpenAI(api_key=api_key, base_url=base_url, timeout=timeout, max_retries=0)


class OpenAICompatibleLLM:
    """Standard OpenAI Chat Completions JSON engine with repair + schema validation."""

    name = "openai_compat"

    def __init__(
        self,
        client_factory: Callable[[str, str, float], Any] | None = None,
        timeout: float = 120.0,
    ) -> None:
        self._client_factory = client_factory or _default_client_factory
        self._timeout = timeout
        self.model = ""
        self.base_url = _DEFAULT_BASE_URL
        self._api_key = ""

    def available(self, ctx: EngineContext) -> tuple[bool, str]:
        try:
            import openai  # noqa: F401
        except ImportError:
            return False, "未安装 openai 库（pip install openai）"
        api_key = _env_first(ctx.env, "SLICE_STUDIO_LLM_API_KEY", "OPENAI_API_KEY")
        model = _env_first(ctx.env, "SLICE_STUDIO_LLM_MODEL", "OPENAI_MODEL")
        base_url = (
            _env_first(ctx.env, "SLICE_STUDIO_LLM_BASE_URL", "OPENAI_BASE_URL")
            or _DEFAULT_BASE_URL
        )
        if not api_key:
            self.model = ""
            return False, "未配置 SLICE_STUDIO_LLM_API_KEY / OPENAI_API_KEY"
        if not model:
            self.model = ""
            return False, "未配置 SLICE_STUDIO_LLM_MODEL"
        self._api_key = api_key
        self.model = model
        self.base_url = base_url.rstrip("/")
        return True, ""

    def chat_json(self, system: str, user: str, schema: dict) -> dict:
        if not self.model or not self._api_key:
            raise RuntimeError("请先通过 available() 确认云端 OpenAI 兼容模型已配置")
        client = self._client_factory(self._api_key, self.base_url, self._timeout)
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
        last_err: Exception | None = None
        for attempt in range(2):
            kwargs: dict[str, Any] = {
                "model": self.model,
                "messages": messages,
                "temperature": 0.1,
            }
            if attempt == 0:
                kwargs["response_format"] = {"type": "json_object"}
            try:
                resp = client.chat.completions.create(**kwargs)
            except Exception as err:
                status = getattr(err, "status_code", None)
                if status in _NON_RETRYABLE_STATUS:
                    raise RuntimeError(f"云端 LLM 不可重试错误 (HTTP {status}): {err}") from err
                last_err = err
                if attempt == 0:
                    continue
                raise
            choices = getattr(resp, "choices", None) or []
            if not choices:
                last_err = ValueError("LLM 响应缺少 choices")
                continue
            content = getattr(choices[0].message, "content", None) or ""
            try:
                result = _parse_json_object(content)
                if schema:
                    jsonschema.validate(result, schema)
                return result
            except (ValueError, jsonschema.ValidationError) as err:
                last_err = err
                if attempt == 0:
                    messages = [
                        {"role": "system", "content": system + "\n严格只输出合法 JSON 对象，不要包含 Markdown 或多余解释。"},
                        {"role": "user", "content": user},
                    ]
                    continue
                raise
        raise RuntimeError(f"云端 LLM 调用失败: {last_err}")
