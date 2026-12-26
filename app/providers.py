import asyncio
import math
from dataclasses import dataclass
from decimal import Decimal

import httpx

from .config import Model, Settings
from .schemas import CompletionRequest, Usage


class ProviderError(Exception):
    def __init__(self, code: str, retryable: bool = False):
        super().__init__(code)
        self.code = code
        self.retryable = retryable


@dataclass(frozen=True)
class Result:
    text: str
    usage: Usage | None
    finish_reason: str


def estimate(model: Model, usage: Usage | None) -> Decimal | None:
    if usage is None or model.input_price is None or model.output_price is None:
        return None
    return (
        (usage.prompt_tokens * model.input_price + usage.completion_tokens * model.output_price)
        / Decimal(1_000_000)
    ).quantize(Decimal("0.000000000001"))


def parse_openai(data: dict) -> Result:
    choice = data["choices"][0]
    message = choice["message"]
    if message.get("refusal") or choice["finish_reason"] == "content_filter":
        raise ProviderError("content_blocked")
    usage = data.get("usage")
    return Result(
        message["content"] or "",
        Usage.model_validate(usage) if usage else None,
        "length" if choice["finish_reason"] == "length" else "stop",
    )


def parse_gemini(data: dict) -> Result:
    if data.get("promptFeedback", {}).get("blockReason"):
        raise ProviderError("content_blocked")
    choice = data["candidates"][0]
    reason = choice.get("finishReason", "STOP")
    if reason not in {"STOP", "MAX_TOKENS"}:
        raise ProviderError("content_blocked")
    text = "".join(
        part.get("text", "") for part in choice.get("content", {}).get("parts", [])
        if not part.get("thought")
    )
    metadata = data.get("usageMetadata")
    usage = None
    if metadata and "promptTokenCount" in metadata and "totalTokenCount" in metadata:
        usage = Usage(
            prompt_tokens=metadata["promptTokenCount"],
            completion_tokens=metadata.get("candidatesTokenCount", 0) + metadata.get("thoughtsTokenCount", 0),
            total_tokens=metadata["totalTokenCount"],
        )
    return Result(text, usage, "length" if reason == "MAX_TOKENS" else "stop")


async def mock_completion(model: Model, request: CompletionRequest, primary: bool) -> Result:
    await asyncio.sleep(0.12 if model.provider == "openai" else 0.19)
    if request.simulate == "outage":
        raise ProviderError("provider_unavailable", retryable=True)
    if primary and request.simulate:
        code = {
            "timeout": "provider_timeout",
            "rate_limit": "provider_rate_limited",
            "unavailable": "provider_unavailable",
            "bad_request": "provider_rejected_request",
        }[request.simulate]
        raise ProviderError(code, retryable=request.simulate != "bad_request")
    prompt_tokens = math.ceil(sum(len(message.content) for message in request.messages) / 4)
    words = (
        f"Mock response from {model.provider.title()}. The gateway routed your request successfully. "
        f"Your latest message: {request.messages[-1].content}"
    ).split()
    output = " ".join(words[:request.max_tokens])
    completion_tokens = min(request.max_tokens, math.ceil(len(output) / 4))
    return Result(
        output,
        Usage(prompt_tokens=prompt_tokens, completion_tokens=completion_tokens, total_tokens=prompt_tokens + completion_tokens),
        "length" if len(words) > request.max_tokens else "stop",
    )


async def complete(
    client: httpx.AsyncClient, settings: Settings, model: Model,
    request: CompletionRequest, primary: bool,
) -> Result:
    if settings.mode == "mock":
        return await mock_completion(model, request, primary)

    key = settings.provider_keys[model.provider]
    if model.provider == "openai":
        url = "https://api.openai.com/v1/chat/completions"
        headers = {"Authorization": f"Bearer {key}"}
        payload = {
            "model": model.name,
            "messages": [message.model_dump() for message in request.messages],
            "max_completion_tokens": request.max_tokens,
        }
        parse = parse_openai
    else:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model.name}:generateContent"
        headers = {"x-goog-api-key": key}
        payload = {
            "contents": [
                {"role": "model" if message.role == "assistant" else "user", "parts": [{"text": message.content}]}
                for message in request.messages if message.role != "system"
            ],
            "generationConfig": {"maxOutputTokens": request.max_tokens},
        }
        instructions = [{"text": message.content} for message in request.messages if message.role == "system"]
        if instructions:
            payload["systemInstruction"] = {"parts": instructions}
        parse = parse_gemini

    try:
        async with asyncio.timeout(settings.timeout):
            response = await client.post(url, headers=headers, json=payload)
    except (TimeoutError, httpx.TimeoutException):
        raise ProviderError("provider_timeout", retryable=True) from None
    except httpx.RequestError:
        raise ProviderError("provider_unavailable", retryable=True) from None

    status = response.status_code
    if status == 429:
        raise ProviderError("provider_rate_limited", retryable=True)
    if status in {408, 504}:
        raise ProviderError("provider_timeout", retryable=True)
    if 500 <= status < 600:
        raise ProviderError("provider_unavailable", retryable=True)
    if status in {401, 403, 404}:
        raise ProviderError("provider_configuration_error")
    if not response.is_success:
        raise ProviderError("provider_rejected_request")
    try:
        result = parse(response.json())
        if not isinstance(result.text, str):
            raise ValueError("Invalid completion text")
        return result
    except (ValueError, TypeError, KeyError, IndexError, AttributeError):
        raise ProviderError("provider_invalid_response", retryable=True) from None
