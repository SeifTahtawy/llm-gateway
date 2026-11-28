import json

import anyio
import httpx2
import pytest
from pydantic import SecretStr

from app.providers.groq import GroqProvider
from app.schemas.llm import (
    FinishReason,
    LLMRequest,
    LLMResponse,
    ProviderName,
    TokenUsage,
)

pytestmark = pytest.mark.anyio

API_KEY = SecretStr("test-only-groq-key")
BASE_REQUEST = {
    "provider": "groq",
    "model": "requested-model",
    "messages": [{"role": "user", "content": "Explain tides."}],
}
CHOICE = {"message": {"role": "assistant", "content": "The Moon pulls on the oceans."}}
COMPLETION = {"model": "reported-model", "choices": [CHOICE]}


async def generate_with_response(response: httpx2.Response) -> LLMResponse:
    transport = httpx2.MockTransport(lambda _: response)
    async with httpx2.AsyncClient(transport=transport) as client:
        provider = GroqProvider(client, API_KEY)
        return await provider.generate(LLMRequest.model_validate(BASE_REQUEST))


async def test_generate_sends_chat_request_and_normalizes_completion() -> None:
    requests: list[httpx2.Request] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(
            200,
            json=COMPLETION
            | {
                "choices": [CHOICE | {"finish_reason": "stop"}],
                "usage": {
                    "prompt_tokens": 12,
                    "completion_tokens": 5,
                    "total_tokens": 17,
                },
            },
        )

    messages = [
        {"role": "user", "content": " First question\n"},
        {"role": "assistant", "content": "\tFirst answer"},
        {"role": "user", "content": "Follow-up?  "},
    ]
    instruction = "\n  Answer in verse.  "
    request = LLMRequest.model_validate(
        BASE_REQUEST
        | {
            "messages": messages,
            "system_instruction": instruction,
            "temperature": 0.0,
            "max_output_tokens": 42,
        }
    )
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as client:
        provider = GroqProvider(client, API_KEY)
        result = await provider.generate(request)
        await provider.generate(LLMRequest.model_validate(BASE_REQUEST))

    configured, minimal = requests
    assert configured.method == "POST"
    assert str(configured.url) == "https://api.groq.com/openai/v1/chat/completions"
    assert configured.headers["Authorization"] == "Bearer test-only-groq-key"
    assert json.loads(configured.content) == {
        "model": "requested-model",
        "messages": [{"role": "system", "content": instruction}, *messages],
        "temperature": 0.0,
        "max_completion_tokens": 42,
    }
    assert json.loads(minimal.content) == {
        "model": "requested-model",
        "messages": BASE_REQUEST["messages"],
    }
    assert result == LLMResponse(
        provider=ProviderName.GROQ,
        model="reported-model",
        content="The Moon pulls on the oceans.",
        usage=TokenUsage(input_tokens=12, output_tokens=5),
        finish_reason=FinishReason.COMPLETED,
    )


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        (None, None),
        ({"total_tokens": 7}, None),
        ({"prompt_tokens": 0}, TokenUsage(input_tokens=0)),
        ({"completion_tokens": 0}, TokenUsage(output_tokens=0)),
    ],
)
async def test_usage_preserves_only_reported_counts(
    usage: dict[str, int] | None, expected: TokenUsage | None
) -> None:
    result = await generate_with_response(
        httpx2.Response(200, json=COMPLETION | {"usage": usage})
    )
    assert result.usage == expected


@pytest.mark.parametrize(
    "usage",
    [
        [],
        {"completion_tokens": -1},
        {"prompt_tokens": "3"},
        {"prompt_tokens": 1, "completion_tokens": True},
    ],
)
async def test_malformed_usage_is_rejected(usage: object) -> None:
    with pytest.raises(ValueError):
        await generate_with_response(
            httpx2.Response(200, json=COMPLETION | {"usage": usage})
        )


@pytest.mark.parametrize(
    ("reason", "expected", "raw"),
    [
        ("length", FinishReason.MAX_TOKENS, None),
        ("content_filter", FinishReason.CONTENT_FILTER, None),
        ("  provider_limit\t", FinishReason.OTHER, "  provider_limit\t"),
    ],
)
async def test_finish_reason_mapping(
    reason: str, expected: FinishReason, raw: str | None
) -> None:
    body = COMPLETION | {"choices": [CHOICE | {"finish_reason": reason}]}
    result = await generate_with_response(httpx2.Response(200, json=body))
    assert result.finish_reason is expected
    assert result.raw_finish_reason == raw


@pytest.mark.parametrize("content", ["", " \t\n"])
async def test_blank_content_and_absent_metadata_are_preserved(content: str) -> None:
    body = COMPLETION | {"choices": [{"message": {"content": content}}]}
    result = await generate_with_response(httpx2.Response(200, json=body))
    assert result.content == content
    assert result.usage is None
    assert result.finish_reason is None
    assert result.raw_finish_reason is None


@pytest.mark.parametrize(
    "body",
    [
        [],
        {"choices": [CHOICE]},
        COMPLETION | {"model": " "},
        COMPLETION | {"choices": []},
        COMPLETION | {"choices": [{"message": {}}]},
        COMPLETION | {"choices": [{"message": {"content": None}}]},
        COMPLETION | {"choices": [CHOICE | {"finish_reason": 7}]},
        COMPLETION | {"choices": [CHOICE | {"finish_reason": " "}]},
    ],
)
async def test_malformed_completions_are_rejected(body: object) -> None:
    with pytest.raises(ValueError):
        await generate_with_response(httpx2.Response(200, json=body))


async def test_invalid_json_is_rejected() -> None:
    with pytest.raises(ValueError):
        await generate_with_response(httpx2.Response(200, content=b'{"choices":'))


@pytest.mark.parametrize("status", [401, 429, 503])
async def test_http_error_preserves_status_and_client_usability(status: int) -> None:
    def respond(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/probe":
            return httpx2.Response(204)
        return httpx2.Response(status, text="rejected test-only-groq-key")

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as client:
        provider = GroqProvider(client, API_KEY)
        with pytest.raises(httpx2.HTTPStatusError) as exc:
            await provider.generate(LLMRequest.model_validate(BASE_REQUEST))
        assert exc.value.response.status_code == status
        assert API_KEY.get_secret_value() not in str(exc.value)
        assert (await client.get("https://example.test/probe")).status_code == 204


@pytest.mark.parametrize("error_type", [httpx2.ReadTimeout, httpx2.ConnectError])
async def test_transport_error_propagates(
    error_type: type[httpx2.TransportError],
) -> None:
    def fail(request: httpx2.Request) -> httpx2.Response:
        raise error_type("simulated transport failure", request=request)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(fail)) as client:
        provider = GroqProvider(client, API_KEY)
        with pytest.raises(error_type, match="simulated transport failure"):
            await provider.generate(LLMRequest.model_validate(BASE_REQUEST))


async def test_concurrent_generations_keep_requests_and_responses_paired() -> None:
    first_arrived = anyio.Event()
    release_first = anyio.Event()

    async def respond(request: httpx2.Request) -> httpx2.Response:
        payload = json.loads(request.content)
        if payload["model"] == "first-model":
            first_arrived.set()
            await release_first.wait()
        return httpx2.Response(
            200,
            json={
                "model": payload["model"],
                "choices": [
                    {"message": {"content": payload["messages"][0]["content"]}}
                ],
            },
        )

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as client:
        provider = GroqProvider(client, API_KEY)
        results: dict[str, LLMResponse] = {}

        async def generate(model: str, prompt: str) -> None:
            request = LLMRequest.model_validate(
                BASE_REQUEST
                | {
                    "model": model,
                    "messages": [{"role": "user", "content": prompt}],
                }
            )
            results[model] = await provider.generate(request)

        with anyio.fail_after(5):
            async with anyio.create_task_group() as group:
                group.start_soon(generate, "first-model", "First prompt")
                await first_arrived.wait()
                await generate("second-model", "Second prompt")
                release_first.set()

    first, second = results["first-model"], results["second-model"]
    assert (first.model, first.content) == ("first-model", "First prompt")
    assert (second.model, second.content) == ("second-model", "Second prompt")


@pytest.mark.parametrize(
    "key", ["", "fake-secret space", "fake-secret\r\n", "fake-secreté"]
)
async def test_malformed_key_is_rejected_without_disclosure(
    key: str, caplog: pytest.LogCaptureFixture
) -> None:
    def unexpected_request(_: httpx2.Request) -> httpx2.Response:
        pytest.fail("Malformed credentials reached the transport")

    caplog.set_level("DEBUG")
    async with httpx2.AsyncClient(
        transport=httpx2.MockTransport(unexpected_request)
    ) as client:
        with pytest.raises(ValueError) as exc:
            GroqProvider(client, SecretStr(key))
    assert "fake-secret" not in str(exc.value)
    assert "fake-secret" not in caplog.text
