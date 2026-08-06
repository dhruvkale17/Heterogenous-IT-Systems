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
        choices = data.get("choices") or []
        if not choices:
            raise LLMError(f"LLM response had no choices: {data}")
        return choices[0]["message"]
