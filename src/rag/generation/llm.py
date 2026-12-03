"""Gọi LLM (OpenAI chat). Đọc cấu hình từ configs/llm.yaml; không in khóa API; ghi usage từng lần gọi.

Giao diện tối giản để test thay bằng LLM giả: `chat(messages) -> LLMResult`.
"""
from __future__ import annotations

import json
import os
import random
import time
from dataclasses import dataclass
from pathlib import Path

from rag.config import ROOT, load_config


@dataclass
class LLMResult:
    text: str
    input_tokens: int
    output_tokens: int
    seconds: float
    finish_reason: str | None = None


def llm_config() -> dict:
    cfg = load_config("llm")
    cfg["usage_log"] = ROOT / cfg["usage_log"]
    if cfg.get("metrics_log"):
        cfg["metrics_log"] = ROOT / cfg["metrics_log"]
    return cfg


def app_v2() -> dict:
    """Cờ v2 mà ỨNG DỤNG dùng (configs/v2.yaml); app_enabled: false -> {} (= v1)."""
    v2 = load_config("v2")
    return v2 if v2.pop("app_enabled", False) else {}


def app_llm_config() -> dict:
    """Cấu hình pipeline của ứng dụng. Đánh giá và script dùng llm_config() (v1) rồi tự truyền cờ v2 khi cần."""
    return {**llm_config(), "v2": app_v2()}


def cost_usd(cfg: dict, input_tokens: int, output_tokens: int) -> float | None:
    p = cfg.get("price_per_1m_tokens") or {}
    if p.get("input") is None or p.get("output") is None:
        return None
    return input_tokens / 1e6 * p["input"] + output_tokens / 1e6 * p["output"]


class QuotaExhausted(RuntimeError):
    """Hết quota/credit: dừng ngay, không retry."""


class OpenAILLM:
    def __init__(self, cfg: dict | None = None, client=None, sleep=time.sleep, max_retries: int = 6) -> None:
        self.cfg = cfg or llm_config()
        self._client, self._sleep, self.max_retries = client, sleep, max_retries

    def _get_client(self):
        if self._client is None:
            from openai import OpenAI
            from rag.ingestion.vlm_ocr import _load_env
            _load_env()
            if not os.environ.get("OPENAI_API_KEY"):
                raise SystemExit("Thiếu OPENAI_API_KEY (đặt trong .env)")
            self._client = OpenAI(max_retries=0)
        return self._client

    def chat(self, messages: list[dict], prompt_version: str | None = None, response_format: dict | None = None,
             max_tokens: int | None = None) -> LLMResult:
        """response_format: vd {"type": "json_schema", ...} (structured output); max_tokens: ghi đè max_output_tokens cho lần gọi này."""
        import openai
        from rag.embedding.openai_embedder import is_quota_error
        c = self.cfg
        for attempt in range(self.max_retries + 1):
            try:
                t0 = time.time()
                kw = {"response_format": response_format} if response_format else {}
                resp = self._get_client().chat.completions.create(
                    model=c["model"], messages=messages, temperature=c.get("temperature", 0),
                    max_completion_tokens=max_tokens or c.get("max_output_tokens", 600), **kw)
                secs = time.time() - t0
                u = resp.usage
                ch = resp.choices[0]
                res = LLMResult((ch.message.content or "").strip(), getattr(u, "prompt_tokens", 0) or 0, getattr(u, "completion_tokens", 0) or 0,
                                secs, ch.finish_reason)
                self._log(res, prompt_version)
                return res
            except openai.RateLimitError as e:
                if is_quota_error(e):
                    raise QuotaExhausted("Hết quota/credit OpenAI") from None
                if attempt == self.max_retries:
                    raise
            except (openai.APIConnectionError, openai.APITimeoutError, openai.InternalServerError):
                if attempt == self.max_retries:
                    raise
            self._sleep(min(30.0, 2.0 ** attempt) * (0.5 + random.random()))
        raise RuntimeError("không tới được đây")

    def _log(self, r: LLMResult, prompt_version: str | None) -> None:
        p = Path(self.cfg["usage_log"])
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "model": self.cfg["model"], "prompt_version": prompt_version,
                                "input_tokens": r.input_tokens, "output_tokens": r.output_tokens, "seconds": round(r.seconds, 2),
                                "finish_reason": r.finish_reason}, ensure_ascii=False) + "\n")
