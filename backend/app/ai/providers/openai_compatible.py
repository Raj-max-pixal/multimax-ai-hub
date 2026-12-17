"""
OpenAI-Compatible Provider — for any API that implements the OpenAI Chat
Completions wire format (POST /chat/completions, choices[].message.content,
SSE "data: {...}" streaming).

Groq and DeepSeek both speak this format, so one implementation serves both
providers — only the base URL, API key, and model list differ, and are
supplied per-instance via ProviderConfig.
"""

from __future__ import annotations

import json
import time
from typing import Any, AsyncGenerator, Dict, List, Optional

import httpx

from app.ai.base import (
    BaseProvider,
    GenerationRequest,
    GenerationResponse,
    HealthStatus,
    ModelInfo,
    ProviderConfig,
)
from app.ai.exceptions import (
    InvalidApiKeyError,
    InvalidModelError,
    ProviderUnavailableError,
    RateLimitError,
)


class OpenAICompatibleProvider(BaseProvider):
    """Provider for any OpenAI-Chat-Completions-compatible API (Groq, DeepSeek, ...)."""

    def __init__(self, config: ProviderConfig):
        super().__init__(config)
        self._base_url = (config.base_url or "").rstrip("/")
        self._http_client: Optional[httpx.AsyncClient] = None
        self._models: List[ModelInfo] = [
            ModelInfo(id=model_id, name=model_id, max_tokens=8192)
            for model_id in config.models
        ]

    def _get_client(self) -> httpx.AsyncClient:
        if self._http_client is None or self._http_client.is_closed:
            key = (self._config.api_key or "").strip()
            if not key:
                raise InvalidApiKeyError(provider_name=self._name)
            self._http_client = httpx.AsyncClient(
                base_url=self._base_url,
                timeout=httpx.Timeout(self._config.timeout or 60.0, connect=10.0),
                headers={"Authorization": f"Bearer {key}"},
            )
        return self._http_client

    def _payload(self, request: GenerationRequest, stream: bool) -> Dict[str, Any]:
        messages: List[Dict[str, str]] = []
        if request.system_prompt and request.system_prompt.strip():
            messages.append({"role": "system", "content": request.system_prompt.strip()})
        messages.extend(
            {"role": str(m.get("role", "user")), "content": str(m.get("content", ""))}
            for m in request.messages
            if str(m.get("content", "")).strip()
        )
        payload: Dict[str, Any] = {
            "model": request.model or self._config.default_model,
            "messages": messages,
            "temperature": request.temperature,
            "top_p": request.top_p,
            "stream": stream,
        }
        if request.max_tokens:
            payload["max_tokens"] = request.max_tokens
        if request.stop_sequences:
            payload["stop"] = request.stop_sequences
        return payload

    def _map_http_error(self, error: httpx.HTTPStatusError, model: str) -> None:
        status = error.response.status_code
        if status in (401, 403):
            raise InvalidApiKeyError(
                provider_name=self._name,
                message=f"{self._config.display_name or self._name} rejected the configured API key",
            ) from error
        if status == 404:
            raise InvalidModelError(model=model, provider_name=self._name) from error
        if status == 429:
            raise RateLimitError(provider_name=self._name) from error
        raise ProviderUnavailableError(
            provider_name=self._name,
            message=f"{self._config.display_name or self._name} API returned HTTP {status}",
        ) from error

    async def generate(self, request: GenerationRequest) -> GenerationResponse:
        model = request.model or self._config.default_model
        start = time.monotonic()
        try:
            response = await self._get_client().post(
                "/chat/completions", json=self._payload(request, stream=False)
            )
            response.raise_for_status()
            result = response.json()
        except httpx.HTTPStatusError as error:
            self._map_http_error(error, model)
            raise
        except httpx.RequestError as error:
            raise ProviderUnavailableError(
                provider_name=self._name,
                message=f"Cannot connect to {self._config.display_name or self._name}: {error}",
            ) from error

        choices = result.get("choices", [])
        content = choices[0].get("message", {}).get("content", "") if choices else ""
        finish_reason = choices[0].get("finish_reason", "stop") if choices else "stop"
        usage = result.get("usage", {})
        return GenerationResponse(
            content=content,
            model=result.get("model", model),
            provider=self._name,
            finish_reason=finish_reason or "stop",
            tokens_prompt=usage.get("prompt_tokens"),
            tokens_completion=usage.get("completion_tokens"),
            tokens_total=usage.get("total_tokens"),
            latency_ms=round((time.monotonic() - start) * 1000, 2),
        )

    async def stream(self, request: GenerationRequest) -> AsyncGenerator[str, None]:
        model = request.model or self._config.default_model
        try:
            async with self._get_client().stream(
                "POST", "/chat/completions", json=self._payload(request, stream=True)
            ) as response:
                response.raise_for_status()
                async for line in response.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    payload = line.removeprefix("data:").strip()
                    if not payload or payload == "[DONE]":
                        continue
                    try:
                        chunk = json.loads(payload)
                    except json.JSONDecodeError:
                        continue
                    choices = chunk.get("choices", [])
                    if not choices:
                        continue
                    token = choices[0].get("delta", {}).get("content")
                    if token:
                        yield token
        except httpx.HTTPStatusError as error:
            self._map_http_error(error, model)
        except httpx.RequestError as error:
            raise ProviderUnavailableError(
                provider_name=self._name,
                message=f"Cannot connect to {self._config.display_name or self._name}: {error}",
            ) from error

    async def health_check(self) -> HealthStatus:
        start = time.monotonic()
        if not (self._config.api_key or "").strip():
            return HealthStatus(available=False, provider=self._name, error="No API key configured")
        try:
            response = await self._get_client().get("/models", timeout=10.0)
            response.raise_for_status()
            models_available = len(response.json().get("data", [])) or len(self._models)
            return HealthStatus(
                available=True,
                provider=self._name,
                latency_ms=round((time.monotonic() - start) * 1000, 2),
                models_available=models_available,
            )
        except Exception as error:  # noqa: BLE001
            return HealthStatus(
                available=False,
                provider=self._name,
                latency_ms=round((time.monotonic() - start) * 1000, 2),
                error=str(error),
            )

    async def list_models(self) -> List[ModelInfo]:
        return self._models

    async def close(self) -> None:
        if self._http_client and not self._http_client.is_closed:
            await self._http_client.aclose()
            self._http_client = None
