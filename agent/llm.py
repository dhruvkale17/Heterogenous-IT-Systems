"""Thin client for an OpenAI-compatible chat-completions endpoint.

LM Studio exposes exactly this API, so this client works unchanged against
LM Studio, OpenAI, or any other OpenAI-compatible provider - switching is a
base URL + key + model name change in .env, nothing here.
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional

import httpx


class LLMError(Exception):
    pass


def _normalize_usage(raw: Any) -> Optional[Dict[str, Any]]:
    """Flatten one provider's usage block into the few fields we care about.

    Providers agree on prompt/completion/total and disagree on everything
    else, so the interesting extras are dug out by hand rather than passed
    through: `reasoning` is nested under completion_tokens_details and is the
    figure that actually explains a reasoning model's bill - measured at ~900
    tokens per call on nvidia/nemotron even for a trivial tool call, which is
    most of its output and none of it visible to the user.

    Returns None when a provider reports nothing, so a missing usage block
    stays distinguishable from a genuine zero.
    """
    if not isinstance(raw, dict):
        return None
    details = raw.get("completion_tokens_details") or {}
    usage: Dict[str, Any] = {
        "prompt": raw.get("prompt_tokens") or 0,
        "completion": raw.get("completion_tokens") or 0,
        "total": raw.get("total_tokens") or 0,
    }
    if not usage["total"]:
        usage["total"] = usage["prompt"] + usage["completion"]
    reasoning = details.get("reasoning_tokens") if isinstance(details, dict) else None
    if reasoning:
        usage["reasoning"] = reasoning
    if raw.get("cost"):
        usage["cost"] = raw["cost"]
    return usage


class LLMClient:
    def __init__(
        self,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
        temperature: Optional[float] = None,
        timeout: float = 120.0,
    ):
        self.base_url = (base_url or os.getenv("LLM_BASE_URL", "http://localhost:1234/v1")).rstrip("/")
        self.api_key = api_key or os.getenv("LLM_API_KEY", "lm-studio")
        self.model = model or os.getenv("LLM_MODEL", "qwen2.5-7b-instruct-1m")
        self.temperature = (
            temperature if temperature is not None else float(os.getenv("LLM_TEMPERATURE", "0.1"))
        )
        self._client = httpx.AsyncClient(timeout=timeout)
        # The token cost of the most recent turn. Kept on the client rather
        # than returned alongside the message so that every existing caller
        # (and every test's stand-in LLM) keeps working unchanged - readers
        # opt in via getattr.
        self.last_usage: Optional[Dict[str, Any]] = None

    async def aclose(self) -> None:
        await self._client.aclose()

    async def chat(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Send one chat-completions turn, return the assistant message dict."""
        payload: Dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        headers = {"Authorization": f"Bearer {self.api_key}"}

        try:
            resp = await self._client.post(
                f"{self.base_url}/chat/completions", json=payload, headers=headers
            )
        except httpx.ConnectError as e:
            raise LLMError(
                f"Could not reach the LLM at {self.base_url}. Is LM Studio's server running "
                f"(Developer -> Start Server) with a model loaded? ({e})"
            ) from e
        except httpx.TimeoutException as e:
            raise LLMError(f"LLM request to {self.base_url} timed out.") from e

        if resp.status_code != 200:
            raise LLMError(f"LLM returned HTTP {resp.status_code}: {resp.text[:500]}")

        data = resp.json()
        self.last_usage = _normalize_usage(data.get("usage"))
        choices = data.get("choices") or []
        if not choices:
            raise LLMError(f"LLM response had no choices: {data}")
        return choices[0]["message"]
