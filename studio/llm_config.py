"""SliceStudio 本地模型配置持久化（OpenAI 兼容云端 API + 本地 Ollama）。

安全铁律：
- 配置仅存本机 data_dir/llm_config.json（绝不入仓）。
- GET 返回接口永远脱敏，不向前端回传明文 API Key。
- 原子写（.tmp + os.replace），防止写入中断损坏配置文件。
"""
from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from typing import Any

_VALID_PROVIDERS = frozenset({"openai_compat", "ollama_local"})
_DEFAULT_BASE_URL = "https://api.openai.com/v1"


def config_path(data_dir: Path) -> Path:
    return Path(data_dir) / "llm_config.json"


def mask_api_key(key: str) -> str:
    k = (key or "").strip()
    if not k:
        return ""
    if len(k) <= 8:
        return "*" * len(k)
    return f"{k[:4]}****{k[-4:]}"


def load_llm_config(data_dir: Path) -> dict[str, Any]:
    path = config_path(data_dir)
    if not path.is_file():
        return {
            "provider": "openai_compat",
            "base_url": _DEFAULT_BASE_URL,
            "model": "",
            "api_key": "",
        }
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("invalid config object")
        return {
            "provider": raw.get("provider") if raw.get("provider") in _VALID_PROVIDERS else "openai_compat",
            "base_url": str(raw.get("base_url") or _DEFAULT_BASE_URL).strip().rstrip("/"),
            "model": str(raw.get("model") or "").strip(),
            "api_key": str(raw.get("api_key") or "").strip(),
        }
    except (OSError, ValueError):
        return {
            "provider": "openai_compat",
            "base_url": _DEFAULT_BASE_URL,
            "model": "",
            "api_key": "",
        }


def save_llm_config(
    data_dir: Path,
    *,
    provider: str,
    model: str,
    base_url: str | None = None,
    api_key: str | None = None,
    clear_api_key: bool = False,
) -> dict[str, Any]:
    prov = (provider or "").strip().lower()
    if prov not in _VALID_PROVIDERS:
        raise ValueError(f"不支持的模型提供方: {provider}（仅支持 openai_compat / ollama_local）")
    existing = load_llm_config(data_dir)
    if clear_api_key:
        final_key = ""
    elif api_key is not None and api_key.strip():
        final_key = api_key.strip()
    else:
        final_key = existing.get("api_key", "")
    final_url = (base_url or existing.get("base_url") or _DEFAULT_BASE_URL).strip().rstrip("/")
    data = {
        "provider": prov,
        "base_url": final_url,
        "model": (model or "").strip(),
        "api_key": final_key,
    }
    path = config_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return public_llm_config(data)


def public_llm_config(cfg: dict[str, Any]) -> dict[str, Any]:
    key = str(cfg.get("api_key") or "").strip()
    return {
        "provider": cfg.get("provider", "openai_compat"),
        "base_url": cfg.get("base_url", _DEFAULT_BASE_URL),
        "model": cfg.get("model", ""),
        "has_api_key": bool(key),
        "api_key_masked": mask_api_key(key),
    }


def apply_llm_config_to_env(data_dir: Path, env: dict[str, str]) -> dict[str, str]:
    """将已保存的本地模型配置合并到 EngineContext.env（就地同步并返回）。"""
    path = config_path(data_dir)
    if not path.is_file():
        return env
    cfg = load_llm_config(data_dir)
    prov = cfg["provider"]
    if prov == "openai_compat":
        env.pop("SLICE_STUDIO_OLLAMA_MODEL", None)
        if cfg["api_key"]:
            env["SLICE_STUDIO_LLM_API_KEY"] = cfg["api_key"]
        else:
            env.pop("SLICE_STUDIO_LLM_API_KEY", None)
        if cfg["model"]:
            env["SLICE_STUDIO_LLM_MODEL"] = cfg["model"]
        else:
            env.pop("SLICE_STUDIO_LLM_MODEL", None)
        if cfg["base_url"]:
            env["SLICE_STUDIO_LLM_BASE_URL"] = cfg["base_url"]
    elif prov == "ollama_local":
        env.pop("SLICE_STUDIO_LLM_API_KEY", None)
        env.pop("SLICE_STUDIO_LLM_MODEL", None)
        env.pop("SLICE_STUDIO_LLM_BASE_URL", None)
        if cfg["model"]:
            env["SLICE_STUDIO_OLLAMA_MODEL"] = cfg["model"]
        else:
            env.pop("SLICE_STUDIO_OLLAMA_MODEL", None)
    return env
