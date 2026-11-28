import re

import httpx2
from pydantic import SecretStr, ValidationError

from app.schemas.llm import (
    FinishReason,
    LLMRequest,
    LLMResponse,
    ProviderName,
    TokenUsage,
)

_CHAT_COMPLETIONS_URL = "https://api.groq.com/openai/v1/chat/completions"
_FINISH_REASONS = {
    "stop": FinishReason.COMPLETED,
    "length": FinishReason.MAX_TOKENS,
    "content_filter": FinishReason.CONTENT_FILTER,
}


class GroqProvider:
    """Generate text through Groq's Chat Completions API."""

    def __init__(self, client: httpx2.AsyncClient, api_key: SecretStr) -> None:
        # A malformed header can cause the HTTP transport to echo its value.
        if not re.fullmatch(r"[!-~]+", api_key.get_secret_value()):
            raise ValueError("Groq API key must contain only visible ASCII characters")
        self._client = client
        self._api_key = api_key

    async def generate(self, request: LLMRequest) -> LLMResponse:
        response = await self._client.post(
            _CHAT_COMPLETIONS_URL,
            headers={"Authorization": f"Bearer {self._api_key.get_secret_value()}"},
            json=_build_payload(request),
            follow_redirects=False,
        )
        if not response.is_success:
            raise httpx2.HTTPStatusError(
                f"Groq chat completion failed with HTTP {response.status_code}",
                request=response.request,
                response=response,
            )
        return _parse_response(response.json())


def _build_payload(request: LLMRequest) -> dict[str, object]:
    messages = []
    if request.system_instruction is not None:
        messages.append({"role": "system", "content": request.system_instruction})
    messages.extend(
        {"role": message.role.value, "content": message.content}
        for message in request.messages
    )
    payload: dict[str, object] = {"model": request.model, "messages": messages}
    if request.temperature is not None:
        payload["temperature"] = request.temperature
    if request.max_output_tokens is not None:
        payload["max_completion_tokens"] = request.max_output_tokens
    return payload


def _parse_response(data: object) -> LLMResponse:
    if not isinstance(data, dict):
        raise ValueError("Groq response must be a JSON object")
    match data:
        case {
            "model": str() as model,
            "choices": [{"message": {"content": str() as content}} as choice, *_],
        }:
            reason = choice.get("finish_reason")
        case _:
            raise ValueError("Groq response requires a model and a text completion")

    if reason is not None and not isinstance(reason, str):
        raise ValueError("Invalid Groq finish reason")
    finish_reason = (
        None if reason is None else _FINISH_REASONS.get(reason, FinishReason.OTHER)
    )
    try:
        return LLMResponse(
            provider=ProviderName.GROQ,
            model=model,
            content=content,
            usage=_parse_usage(data.get("usage")),
            finish_reason=finish_reason,
            raw_finish_reason=reason if finish_reason == FinishReason.OTHER else None,
        )
    except ValidationError:
        raise ValueError("Invalid metadata in Groq chat completion") from None


def _parse_usage(usage: object) -> TokenUsage | None:
    if usage is None:
        return None
    if not isinstance(usage, dict):
        raise ValueError("Invalid Groq usage object")
    input_tokens = usage.get("prompt_tokens")
    output_tokens = usage.get("completion_tokens")
    if input_tokens is None and output_tokens is None:
        return None
    return TokenUsage.model_validate(
        {"input_tokens": input_tokens, "output_tokens": output_tokens}, strict=True
    )
