from __future__ import annotations

import asyncio
from contextlib import ExitStack
import json
from unittest.mock import patch

import httpx2 as httpx
import httpx as gemini_httpx
from google import genai
from anthropic import AsyncAnthropic
from openai import AsyncOpenAI
from langchain_core.tools import tool
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_openai import ChatOpenAI

from app.llms.router import ModelRouter, _lc_messages, _reasoning_text
from app.services.agent_service import run_chat_agent, stream_chat_agent


@tool
def protocol_ping() -> str:
    """Return a fixed result for the protocol check."""
    return "tool evidence"


def response_body(protocol: str, model: str, use_tool: bool) -> dict:
    if protocol == "chat_completions":
        message = {"role": "assistant", "content": None, "tool_calls": [{"id": "call_test", "type": "function", "function": {"name": "protocol_ping", "arguments": "{}"}}]} if use_tool else {"role": "assistant", "content": "OK"}
        return {"id": "chat_test", "object": "chat.completion", "created": 1, "model": model, "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls" if use_tool else "stop"}], "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3}}
    if protocol == "responses":
        output = [{"type": "function_call", "id": "fc_test", "call_id": "call_test", "name": "protocol_ping", "arguments": "{}", "status": "completed"}] if use_tool else [{"type": "message", "id": "msg_test", "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": "OK", "annotations": []}]}]
        return {"id": "resp_test", "object": "response", "created_at": 1, "model": model, "status": "completed", "output": output, "usage": {"input_tokens": 2, "output_tokens": 1, "total_tokens": 3, "input_tokens_details": {"cached_tokens": 0}, "output_tokens_details": {"reasoning_tokens": 0}}}
    if protocol == "anthropic":
        content = [{"type": "tool_use", "id": "call_test", "name": "protocol_ping", "input": {}}] if use_tool else [{"type": "text", "text": "OK"}]
        return {"id": "msg_test", "type": "message", "role": "assistant", "model": model, "content": content, "stop_reason": "tool_use" if use_tool else "end_turn", "usage": {"input_tokens": 2, "output_tokens": 1}}
    parts = [{"functionCall": {"name": "protocol_ping", "args": {}}}] if use_tool else [{"text": "OK"}]
    return {"candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": "STOP"}], "usageMetadata": {"promptTokenCount": 2, "candidatesTokenCount": 1, "totalTokenCount": 3}, "modelVersion": model}


def test_agent_protocols_on_the_wire() -> None:
    async def check(protocol: str, model_name: str, path: str):
        requests = []

        def handler(request):
            assert request.url.path == path, request.url
            body = json.loads(request.content)
            requests.append(body)
            assert body["tools"], body
            if len(requests) == 2:
                assert "tool evidence" in json.dumps(body), body
            response_type = gemini_httpx.Response if protocol == "gemini" else httpx.Response
            return response_type(200, json=response_body(protocol, model_name, len(requests) == 1))

        transport_type = gemini_httpx.MockTransport if protocol == "gemini" else httpx.MockTransport
        transport = transport_type(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            with ExitStack() as stack:
                stack.enter_context(patch("app.llms.router.ChatOpenAI", side_effect=lambda **kwargs: ChatOpenAI(**kwargs, http_async_client=client)))
                stack.enter_context(patch("langchain_anthropic.chat_models._get_default_async_httpx_client", return_value=client))
                stack.enter_context(patch("app.llms.router.ChatGoogleGenerativeAI", side_effect=lambda **kwargs: ChatGoogleGenerativeAI(**kwargs, client_args={"transport": transport})))
                stack.enter_context(patch("app.services.agent_service.create_chat_tools", return_value=[protocol_ping]))
                result = await run_chat_agent(
                    {"provider": "custom", "model": model_name, "apiKey": "test-secret", "baseUrl": "https://relay.test/v1", "apiProtocol": protocol},
                    "protocol_check", [{"role": "user", "content": "Use protocol_ping, then answer OK."}], None,
                )
        assert result.content == "OK", result
        assert len(requests) == 2, requests
        assert result.usage["inputTokens"] == 4 and result.usage["outputTokens"] == 2, result.usage

    for protocol, model, path in (
        ("chat_completions", "gpt-6-astra", "/v1/chat/completions"),
        ("responses", "test-model", "/v1/responses"),
        ("anthropic", "claude-sonnet-5.5", "/v1/messages"),
        ("gemini", "gemini-3.6-flash", "/v1/models/gemini-3.6-flash:generateContent"),
    ):
        asyncio.run(check(protocol, model, path))


def test_responses_stream_and_plain_fallback() -> None:
    async def check():
        requests = []

        def handler(request):
            assert request.url.path == "/v1/responses", request.url
            body = json.loads(request.content)
            requests.append(body)
            assert body["stream"] is True
            response = response_body("responses", "test-model", False)
            if len(requests) == 1:
                response["output"] = []
                events = [{"type": "response.completed", "response": response}]
            else:
                output = response["output"][0]
                events = [
                    {"type": "response.output_item.added", "output_index": 0, "item": {"type": "reasoning", "id": "rs_test", "summary": []}},
                    {"type": "response.reasoning_summary_part.added", "output_index": 0, "summary_index": 0, "item_id": "rs_test", "part": {"type": "summary_text", "text": ""}},
                    {"type": "response.reasoning_summary_text.delta", "output_index": 0, "summary_index": 0, "item_id": "rs_test", "delta": "plan"},
                    {"type": "response.output_item.added", "output_index": 1, "item": {**output, "status": "in_progress", "content": []}},
                    {"type": "response.content_part.added", "output_index": 1, "content_index": 0, "item_id": "msg_test", "part": {"type": "output_text", "text": "", "annotations": []}},
                    {"type": "response.output_text.delta", "output_index": 1, "content_index": 0, "item_id": "msg_test", "delta": "OK"},
                    {"type": "response.completed", "response": response},
                ]
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, text="".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events))

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with patch("app.llms.router.ChatOpenAI", side_effect=lambda **kwargs: ChatOpenAI(**kwargs, http_async_client=client)):
                events = [event async for event in stream_chat_agent(
                    {"provider": "custom", "model": "test-model", "apiKey": "test-secret", "baseUrl": "https://relay.test/v1", "apiProtocol": "responses"},
                    "protocol_stream", [{"role": "user", "content": "test"}], None,
                )]
        assert len(requests) == 2
        assert requests[0]["tools"] and "tools" not in requests[1]
        assert events[-1]["content"] == "OK", events
        assert any(event.get("type") == "reasoning_delta" and "plan" in event["content"] for event in events), events
        assert any(event.get("type") == "content_delta" and "OK" in event["content"] for event in events)
        assert events[-1]["usage"]["inputTokens"] == 4, events[-1]
        assert _reasoning_text([{"type": "reasoning", "summary": [{"type": "summary_text", "text": "step"}]}]) == "step"

    asyncio.run(check())


def test_breakdown_script_protocol_routing() -> None:
    async def check():
        router = ModelRouter()
        calls: list[dict] = []
        shots_json = json.dumps({"shots": [{"narration": "n", "visualPrompt": "v"}]})

        class FakeLLM:
            def __init__(self, *, content: str, additional_kwargs: dict | None = None):
                self._content = content
                self._additional_kwargs = additional_kwargs or {}

            async def ainvoke(self, messages):
                return type("Resp", (), {"content": self._content, "additional_kwargs": self._additional_kwargs, "usage_metadata": None})()

        def fake_chat_model(provider, api_key, model, base_url="", *, api_protocol="auto", **kwargs):
            calls.append({"provider": provider, "api_protocol": api_protocol, "kwargs": kwargs})
            if api_protocol == "chat_completions":
                return FakeLLM(content="", additional_kwargs={"reasoning_content": shots_json})
            return FakeLLM(content=shots_json)

        with patch.object(router, "chat_model", side_effect=fake_chat_model):
            custom_anthropic = await router.breakdown_script(
                "custom", "test-secret", "claude-sonnet-5.5", "sys", "script", "https://relay.test/v1", api_protocol="anthropic"
            )
            anthropic_openai = await router.breakdown_script(
                "anthropic", "test-secret", "claude-sonnet-5.5", "sys", "script", "https://relay.test/v1", api_protocol="chat_completions"
            )
        assert len(custom_anthropic.shots) == 1
        assert len(anthropic_openai.shots) == 1
        assert "stream_usage" not in calls[0]["kwargs"], calls[0]
        assert calls[1]["kwargs"].get("stream_usage") is False, calls[1]

    asyncio.run(check())


def test_auto_routing_and_attachment_encoding() -> None:
    router = ModelRouter()
    compatible = router.chat_model("custom", "test", "test-model", "https://relay.test/v1")
    assert compatible.use_responses_api is None
    assert type(router.chat_model("anthropic", "test", "claude-sonnet-5.5")).__name__ == "MeteredChatAnthropic"
    assert isinstance(router.chat_model("gemini", "test", "gemini-3.6-flash"), ChatGoogleGenerativeAI)
    attachment = [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}]}]
    assert _lc_messages(attachment, "custom", "anthropic")[0].content[0]["type"] == "image"
    assert _lc_messages(attachment, "anthropic", "responses")[0].content[0]["type"] == "image_url"


def test_model_discovery_protocols() -> None:
    async def check(protocol: str):
        requests = []

        def handler(request):
            assert request.method == "GET" and request.url.path == "/v1/models", request.url
            requests.append(request)
            if protocol == "gemini":
                return gemini_httpx.Response(200, json={"models": [{"name": "models/test-model"}]})
            return httpx.Response(200, json={"data": [{"id": "test-model", "object": "model", "created": 1}], "has_more": False})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client, gemini_httpx.AsyncClient(transport=gemini_httpx.MockTransport(handler)) as native_client:
            native_factory = genai.Client
            with ExitStack() as stack:
                stack.enter_context(patch("app.llms.router.AsyncOpenAI", side_effect=lambda **kwargs: AsyncOpenAI(**kwargs, http_client=client)))
                stack.enter_context(patch("app.llms.router.AsyncAnthropic", side_effect=lambda **kwargs: AsyncAnthropic(**kwargs, http_client=client)))
                stack.enter_context(patch("app.llms.router.genai.Client", side_effect=lambda **kwargs: native_factory(api_key=kwargs["api_key"], http_options=kwargs["http_options"].model_copy(update={"httpx_async_client": native_client}))))
                result = await ModelRouter().list_models("custom", "test-secret", "https://relay.test/v1", api_protocol=protocol)
        assert result == ["test-model"] and len(requests) == 1, result

    for protocol in ("chat_completions", "responses", "anthropic", "gemini"):
        asyncio.run(check(protocol))


if __name__ == "__main__":
    test_auto_routing_and_attachment_encoding()
    test_agent_protocols_on_the_wire()
    test_responses_stream_and_plain_fallback()
    test_breakdown_script_protocol_routing()
    test_model_discovery_protocols()
