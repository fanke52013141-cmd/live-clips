"""显式启用的本机 Ollama JSON 选段。不会拉模型、追随重定向或调用云端地址。"""
from __future__ import annotations

import http.client
import json
import os
from typing import Callable

import jsonschema

from studio.engines.base import EngineContext

_MAX_BYTES = 8 * 1024 * 1024


def _post(path: str, payload: dict, timeout: int) -> dict:
    # 直连固定回环，不委托环境代理，也不跟随 30x。探测只发模型名，不发素材。
    conn = http.client.HTTPConnection("127.0.0.1", 11434, timeout=timeout)
    try:
        conn.request("POST", path, json.dumps(payload).encode(), {"Content-Type": "application/json"})
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError(f"Ollama HTTP {response.status}")
        raw = response.read(_MAX_BYTES + 1)
        if len(raw) > _MAX_BYTES:
            raise ValueError("Ollama 响应过大")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("Ollama 返回非对象响应")
        return data
    finally:
        conn.close()


class OllamaLocalLLM:
    name = "ollama_local"

    def __init__(self, post: Callable = _post) -> None:
        self.model = ""
        self._post = post

    def available(self, ctx: EngineContext) -> tuple[bool, str]:
        model = (ctx.env.get("SLICE_STUDIO_OLLAMA_MODEL")
                 or os.environ.get("SLICE_STUDIO_OLLAMA_MODEL", "")).strip()
        if not model:
            self.model = ""
            return False, "未配置 SLICE_STUDIO_OLLAMA_MODEL；请指定已安装的本地模型"
        if model.lower().endswith((":cloud", "-cloud")):
            self.model = ""
            return False, "本地推理不接受云模型"
        try:
            meta = self._post("/api/show", {"model": model}, 5)
        except (OSError, http.client.HTTPException, ValueError) as e:
            self.model = ""
            return False, f"本地 Ollama 模型不可用：{type(e).__name__}（请确认服务与模型已安装）"
        details = meta.get("details")
        if (meta.get("remote_model") or meta.get("remote_host") or
                not isinstance(details, dict) or details.get("format") != "gguf"):
            self.model = ""
            return False, "未确认本地 GGUF 模型，拒绝向远程模型发送素材"
        if meta.get("capabilities") and "completion" not in meta["capabilities"]:
            self.model = ""
            return False, "该本地模型不支持文本生成"
        self.model = model
        return True, ""

    def chat_json(self, system: str, user: str, schema: dict) -> dict:
        model = self.model
        if not model:
            raise RuntimeError("请先确认本地 Ollama 模型可用")
        envelope = self._post("/api/chat", {
            "model": model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "format": schema or "json", "stream": False, "options": {"temperature": 0},
        }, 120)
        message = envelope.get("message")
        if (envelope.get("done") is not True or envelope.get("done_reason") == "length"
                or envelope.get("remote_host") or envelope.get("remote_model")
                or not isinstance(message, dict) or message.get("role") != "assistant"
                or not isinstance(message.get("content"), str)):
            raise ValueError("Ollama 没有返回完整的本地回复")
        result = json.loads(message["content"])
        if not isinstance(result, dict):
            raise ValueError("Ollama 返回的 JSON 必须是对象")
        if schema:
            jsonschema.validate(result, schema)
        return result
