from __future__ import annotations

import asyncio
import base64
from contextlib import contextmanager
from email.parser import BytesParser
from io import BytesIO
import json
from pathlib import Path
import tempfile
from threading import get_ident
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
from openai import AsyncOpenAI, RateLimitError
from PIL import Image

from app.api.v1.images import generate_image, parse_reference
from app.services.chat_service import normalize_chat_attachments
from app.core import database
from app.core.database import db, init_db
from app.llms.router import GENERATION_TIMEOUT_SECONDS, GPT_IMAGE_2_SIZES, ModelRouter, _gemini_image_size, _grok_image_aspect, _grok_image_resolution, _is_native_qwen_image_url, _openai_image_size, _qwen_image_size, _qwen_image_url, image_base_url_for, is_nano_banana_3_model, supports_custom_image_size, supports_image_gif
from app.models import User
from app.utils.common import now


@contextmanager
def _db():
    yield object()


def test_generate_image_records_usage_without_references() -> None:
    config = {"provider": "openai", "apiKey": "test-key", "model": "gpt-image-1"}
    usage = Mock()
    request_thread = get_ident()

    def persist(*args, **kwargs):
        assert get_ident() != request_thread, "image processing/storage must not run on the event loop"
        return {"id": "gen_image_1", "url": "http://example.test/image.png"}

    with (
        patch("app.api.v1.images.db", _db),
        patch("app.api.v1.images.active_model_config", return_value=config),
        patch("app.api.v1.images.models.generate_image", AsyncMock(return_value=SimpleNamespace(data=b"png", format="png"))),
        patch("app.api.v1.images.record_usage", usage),
        patch("app.api.v1.images.persist_image", side_effect=persist),
    ):
        result = asyncio.run(generate_image({"prompt": "a fox"}, 1))

    assert result["image"]["url"] == "http://example.test/image.png"
    assert result["history"]["id"] == "gen_image_1"
    assert usage.call_args.args[:3] == (1, config, "image")
    assert isinstance(usage.call_args.args[3], float)


def test_generate_image_enforces_configured_reference_limit() -> None:
    config = {"provider": "openai", "apiKey": "test-key", "model": "gpt-image-1", "imageMaxReferenceImages": 2}
    with (
        patch("app.api.v1.images.db", _db),
        patch("app.api.v1.images.active_model_config", return_value=config),
        patch("app.api.v1.images.require_model_balance"),
        patch("app.api.v1.images.models.edit_image", AsyncMock()) as edit_image,
    ):
        try:
            asyncio.run(generate_image({"prompt": "a fox", "references": [{}, {}, {}]}, 1))
            raise AssertionError("image generation should reject references above the configured limit")
        except Exception as exc:
            assert getattr(exc, "status_code", None) == 400
        edit_image.assert_not_awaited()


def test_official_image_requires_balance_but_personal_config_does_not() -> None:
    original_path = database.DB_PATH
    with tempfile.TemporaryDirectory() as directory:
        database.DB_PATH = Path(directory) / "images.db"
        try:
            init_db()
            stamp = now()
            with db() as session:
                user = User(created_at=stamp, updated_at=stamp, username="image-user", password="x", role="user", is_disabled=False)
                session.add(user)
                session.flush()
                user_id = int(user.id)
            config = {"source": "official", "provider": "openai", "apiKey": "test-key", "model": "gpt-image-1"}
            generate = AsyncMock(return_value=SimpleNamespace(data=b"png", format="png"))
            with (
                patch("app.api.v1.images.active_model_config", return_value=config),
                patch("app.api.v1.images.models.generate_image", generate),
                patch("app.api.v1.images.record_usage"),
                patch("app.api.v1.images.persist_image", return_value={"id": "gen_image_1", "url": "http://example.test/image.png"}),
            ):
                try:
                    asyncio.run(generate_image({"prompt": "a fox"}, user_id))
                    raise AssertionError("official image generation must be blocked at zero balance")
                except Exception as exc:
                    assert getattr(exc, "status_code", None) == 402
                assert generate.await_count == 0

                with db() as session:
                    session.get(User, user_id).balance_micros = 1
                result = asyncio.run(generate_image({"prompt": "a fox"}, user_id))
                assert result["image"]["url"] == "http://example.test/image.png"
                assert generate.await_count == 1
        finally:
            database.DB_PATH = original_path


def test_gemini_image_uses_generate_content_without_duplicate_api_version() -> None:
    generate = AsyncMock(
        return_value=SimpleNamespace(
            parts=[SimpleNamespace(inline_data=SimpleNamespace(data=b"png", mime_type="image/png"))]
        )
    )
    aio = SimpleNamespace(models=SimpleNamespace(generate_content=generate), aclose=AsyncMock())
    client = Mock(return_value=SimpleNamespace(aio=aio))

    with patch("app.llms.router.genai.Client", client):
        result = asyncio.run(
            ModelRouter()._generate_gemini_image(
                "test-key",
                "gemini-image",
                "draw it",
                [("reference.jpg", b"jpeg", "image/jpeg")],
                "16:9",
                "2K",
                "https://generativelanguage.googleapis.com/v1beta",
            )
        )

    assert result.data == b"png"
    assert client.call_args.kwargs["http_options"] == {
        "base_url": "https://generativelanguage.googleapis.com",
        "api_version": "v1beta",
        "timeout": GENERATION_TIMEOUT_SECONDS * 1000,
    }
    request = generate.call_args.kwargs
    assert request["config"].response_modalities == ["TEXT", "IMAGE"]
    assert request["config"].image_config.aspect_ratio == "16:9"
    assert request["contents"][1].inline_data.data == b"jpeg"


def test_gemini_image_real_sdk_targets_v1beta_over_httpx2() -> None:
    import httpx2
    from google import genai

    seen = []

    def handler(request):
        seen.append(request)
        assert request.url.path == "/v1beta/models/gemini-3.1-flash-image:generateContent"
        return httpx2.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "role": "model",
                            "parts": [
                                {"inlineData": {"mimeType": "image/png", "data": base64.b64encode(b"png-bytes").decode()}}
                            ],
                        }
                    }
                ]
            },
        )

    original_client = genai.Client

    def client_factory(**kwargs):
        kwargs["http_options"]["async_client_args"] = {"transport": httpx2.MockTransport(handler)}
        return original_client(**kwargs)

    with patch("app.llms.router.genai.Client", side_effect=client_factory):
        result = asyncio.run(
            ModelRouter()._generate_gemini_image(
                "test-key", "gemini-3.1-flash-image", "draw it", [], "16:9", "2K",
                "https://generativelanguage.googleapis.com/v1beta",
            )
        )

    assert result.data == b"png-bytes" and result.format == "png"
    assert len(seen) == 1


def test_openai_image_does_not_retry_provider_errors() -> None:
    request = httpx.Request("POST", "https://images.example.test/v1/images/generations")
    error = RateLimitError(
        "No available image quota. Please try again later.",
        response=httpx.Response(429, request=request),
        body={"error": "No available image quota. Please try again later."},
    )
    generate = AsyncMock(side_effect=error)
    client = Mock(return_value=SimpleNamespace(images=SimpleNamespace(generate=generate)))

    with patch("app.llms.router.AsyncOpenAI", client):
        try:
            asyncio.run(ModelRouter().generate_image("test-key", "image-model", "draw it"))
            raise AssertionError("provider error must be returned")
        except ValueError as exc:
            assert "provider status 429" in str(exc)

    assert generate.await_count == 1
    assert client.call_args.kwargs["max_retries"] == 0


def test_openai_compatible_image_downloads_url_response() -> None:
    generate = AsyncMock(
        return_value=SimpleNamespace(data=[SimpleNamespace(b64_json=None, url="https://images.example.test/result.webp")])
    )
    openai_client = Mock(return_value=SimpleNamespace(images=SimpleNamespace(generate=generate)))
    image_response = SimpleNamespace(
        content=b"webp",
        headers={"content-type": "image/webp; charset=binary"},
        raise_for_status=lambda: None,
    )
    http_client = AsyncMock()
    http_client.get.return_value = image_response
    http_context = AsyncMock()
    http_context.__aenter__.return_value = http_client

    with (
        patch("app.llms.router.AsyncOpenAI", openai_client),
        patch("app.llms.router.httpx.AsyncClient", return_value=http_context),
    ):
        result = asyncio.run(
            ModelRouter().generate_image(
                "test-key", "image-model", "draw it", base_url="https://relay.example.test/v1"
            )
        )

    assert result.data == b"webp"
    assert result.format == "webp"
    http_client.get.assert_awaited_once_with("https://images.example.test/result.webp")


def test_openai_compatible_image_rewrites_internal_relay_download_host() -> None:
    response = SimpleNamespace(
        data=[SimpleNamespace(url="http://host.docker.internal:8000/gemini/tmp/sample_1K.jpg")]
    )
    generate = AsyncMock(return_value=response)
    client = Mock(return_value=SimpleNamespace(images=SimpleNamespace(generate=generate)))
    downloaded = Mock(
        content=b"jpeg-bytes",
        headers={"content-type": "image/jpeg"},
        raise_for_status=Mock(),
    )
    http_client = AsyncMock()
    http_client.__aenter__.return_value = http_client
    http_client.get.return_value = downloaded

    with patch("app.llms.router.AsyncOpenAI", client), patch("app.llms.router.httpx.AsyncClient", return_value=http_client):
        result = asyncio.run(
            ModelRouter().generate_image(
                "test-key", "Nano Banana 3", "draw it", base_url="https://relay.example.test/v1", provider="gemini"
            )
        )

    assert result.data == b"jpeg-bytes" and result.format == "jpg"
    assert generate.call_args.kwargs["response_format"] == "b64_json"
    http_client.get.assert_awaited_once_with("https://relay.example.test/gemini/tmp/sample_1K.jpg")

    # 当中转站直接返回 JPEG b64_json 时，按字节头识别为 jpg 而不误标为 png。
    jpeg_bytes = b"\xff\xd8\xff\xe0\x00\x10JFIF"
    b64_response = SimpleNamespace(data=[SimpleNamespace(b64_json=base64.b64encode(jpeg_bytes).decode(), url=None)])
    generate_b64 = AsyncMock(return_value=b64_response)
    client_b64 = Mock(return_value=SimpleNamespace(images=SimpleNamespace(generate=generate_b64)))
    with patch("app.llms.router.AsyncOpenAI", client_b64):
        b64_result = asyncio.run(
            ModelRouter().generate_image(
                "test-key", "Nano Banana 3", "draw it", base_url="https://relay.example.test/v1", provider="gemini"
            )
        )
    assert b64_result.data == jpeg_bytes and b64_result.format == "jpg"
    assert generate_b64.call_args.kwargs["response_format"] == "b64_json"

    # api_protocol="chat_completions" 走 /v1/chat/completions 并从 Markdown 图链提取图片。
    chat_body = {"choices": [{"message": {"content": "![result](https://relay.example.test/out/img.jpg)"}}]}
    chat_post_resp = Mock(status_code=200, json=Mock(return_value=chat_body), text="")
    chat_dl_resp = Mock(content=jpeg_bytes, headers={"content-type": "image/jpeg"}, raise_for_status=Mock())
    chat_http = AsyncMock()
    chat_http.__aenter__.return_value = chat_http
    chat_http.post.return_value = chat_post_resp
    chat_http.get.return_value = chat_dl_resp
    with patch("app.llms.router.httpx.AsyncClient", return_value=chat_http):
        chat_img = asyncio.run(
            ModelRouter().generate_image(
                "test-key", "Nano Banana 3", "draw a koi", base_url="https://relay.example.test/v1", provider="gemini", api_protocol="chat_completions"
            )
        )
    assert chat_img.data == jpeg_bytes and chat_img.format == "jpg"
    assert chat_http.post.call_args.args[0] == "https://relay.example.test/v1/chat/completions"

    # 若中转站图片链接返回 200 HTML（如 SPA 回退页），必须拒绝而不是把 HTML 存成 .png。
    html_response = Mock(
        content=b"<!doctype html><html><body>New API</body></html>",
        headers={"content-type": "text/html; charset=utf-8"},
        raise_for_status=Mock(),
    )
    http_client.get.return_value = html_response
    with patch("app.llms.router.AsyncOpenAI", client), patch("app.llms.router.httpx.AsyncClient", return_value=http_client):
        try:
            asyncio.run(
                ModelRouter().generate_image(
                    "test-key", "Nano Banana 3", "draw it", base_url="https://relay.example.test/v1", provider="gemini"
                )
            )
        except ValueError as exc:
            assert "non-image content (text/html)" in str(exc)
            assert "relay.example.test/gemini/tmp/sample_1K.jpg" in str(exc)
        else:
            raise AssertionError("expected HTML response from image URL to be rejected")


def test_openai_compatible_image_accepts_data_url_response() -> None:
    edit = AsyncMock(
        return_value=SimpleNamespace(data=[SimpleNamespace(b64_json=None, url="data:image/webp;base64,d2VicA==")])
    )
    openai_client = Mock(return_value=SimpleNamespace(images=SimpleNamespace(edit=edit)))

    with patch("app.llms.router.AsyncOpenAI", openai_client):
        result = asyncio.run(
            ModelRouter().edit_image(
                "test-key", "image-model", "edit it", [("reference.png", b"png", "image/png")]
            )
        )

    assert result.data == b"webp"
    assert result.format == "webp"


def test_openai_image_sizes_use_real_sdk_json_and_multipart_contracts() -> None:
    buffer = BytesIO()
    Image.new("RGB", (32, 32), "red").save(buffer, format="GIF", save_all=True,
        append_images=[Image.new("RGB", (32, 32), "blue")], duration=200, loop=0)
    gif = buffer.getvalue()
    buffer = BytesIO()
    Image.new("RGB", (32, 32), "red").save(buffer, format="PNG")
    png = buffer.getvalue()

    async def check() -> None:
        for model, output_format, size, official_size in (
            ("gpt-image-2.6-sunburst", "gif", "1536x1024", "auto"),
            ("gpt-image-2.6-flare", "gif", "1536x1024", "auto"),
            ("gpt-image-2.6-sunburst", "png", "auto", "auto"),
            ("gpt-image-1", "png", "auto", "auto"),
            ("gpt-image-1", "png", "1536x1024", "1536x1024"),
            ("gpt-image-1", "png", "2:3", "1024x1536"),
            # GPT Image 2.x 按真实比例发送；旧模型沿用 3 档尺寸。
            ("gpt-image-2.6-sunburst", "png", "16:9", "1536x864"),
            ("gpt-image-2", "png", "21:9", "1536x656"),
            ("gpt-image-2.6", "png", "3:4", "1152x1536"),
            ("gpt-image-1", "png", "16:9", "1536x1024"),
        ):
            for base in ("https://api.openai.com/v1", "https://relay.example.test/v1"):
                for editing in (False, True):
                    requests = []
                    data = gif if output_format == "gif" else png

                    def respond(request):
                        if editing:
                            message = BytesParser().parsebytes(b"Content-Type: " + request.headers["content-type"].encode() + b"\r\n\r\n" + request.content)
                            fields = {part.get_param("name", header="content-disposition"): part.get_payload(decode=True).decode() for part in message.walk() if part.get_content_disposition() == "form-data"}
                        else:
                            fields = json.loads(request.content)
                        requests.append((request, fields))
                        # 模拟中转只对 GIF 拒绝 auto；静态图接受 auto。
                        if "relay.example.test" in base and fields["size"] == "auto" and fields["output_format"] == "gif":
                            return httpx.Response(400, json={"error": {"message": "size must use the exact widthxheight format", "type": "new_api_error", "code": "invalid_request"}})
                        return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(data).decode()}]})

                    async with AsyncOpenAI(api_key="test-key", base_url=base, http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond))) as client:
                        with patch("app.llms.router.AsyncOpenAI", return_value=client):
                            args = ("test-key", model, "a looping fox")
                            if editing:
                                args += ([("reference.png", b"png", "image/png")],)
                            method = ModelRouter().edit_image if editing else ModelRouter().generate_image
                            result = await method(*args, size=size, output_format=output_format, frame_count=9, frame_duration_ms=200, base_url=base)
                    assert result.data == data and result.format == output_format
                    assert len(requests) == 1
                    request, fields = requests[0]
                    assert str(request.url) == base + ("/images/edits" if editing else "/images/generations")
                    if editing:
                        assert any(name.startswith("image") for name in fields)
                    assert fields["model"] == model and fields["output_format"] == output_format
                    relay_gif = output_format == "gif" and "relay.example.test" in base
                    expected_size = "1024x1024" if official_size == "auto" and relay_gif else official_size
                    assert fields["size"] == expected_size
                    if output_format == "gif":
                        assert str(fields["frame_count"]) == "9" and str(fields["frame_duration_ms"]) == "200"
                    else:
                        assert "frame_count" not in fields and "frame_duration_ms" not in fields

    asyncio.run(check())


def test_gpt_image_2_sizes_follow_ratio_and_provider_limits() -> None:
    for ratio, size in GPT_IMAGE_2_SIZES.items():
        width, height = (int(part) for part in size.split("x"))
        expected_w, expected_h = (int(part) for part in ratio.split(":"))
        # 官方约束：16 的倍数、最长边 ≤ 3840、总像素 655,360–8,294,400、长宽比 ≤ 3:1。
        assert width % 16 == 0 and height % 16 == 0
        assert max(width, height) <= 3840
        assert 655_360 <= width * height <= 8_294_400
        assert max(width, height) / min(width, height) <= 3
        # 对齐 16 后与目标比例的偏差小于 1%。
        assert abs(width / height - expected_w / expected_h) / (expected_w / expected_h) < 0.01
    assert supports_custom_image_size("gpt-image-2") and supports_custom_image_size("gpt-image-2.6-flare")
    assert not supports_custom_image_size("gpt-image-1") and not supports_custom_image_size("gpt-image-20")
    assert _openai_image_size("16:9", model="gpt-image-2.6") == "1536x864"
    assert _openai_image_size("16:9", model="gpt-image-1") == "1536x1024"
    assert _openai_image_size("auto", model="gpt-image-2.6") == "auto"
    assert _openai_image_size("2048x1152", model="gpt-image-2.6") == "2048x1152"


def test_gif_api_validates_model_and_animation_before_calling_provider() -> None:
    assert supports_image_gif("openai", "GPT-IMAGE-2.6-FLARE")
    assert not supports_image_gif("openai", "gpt-image-2.5-flare")
    assert not supports_image_gif("gemini", "gpt-image-2.6-flare")
    config = {"provider": "openai", "apiKey": "test-key", "model": "gpt-image-2.6-flare"}
    generate = AsyncMock(return_value=SimpleNamespace(data=b"GIF89a", format="gif"))
    edit = AsyncMock(return_value=SimpleNamespace(data=b"GIF89a", format="gif"))
    persist = Mock(return_value={"id": "gif-1", "url": "https://example.test/animation.gif"})
    with (
        patch("app.api.v1.images.db", _db),
        patch("app.api.v1.images.active_model_config", return_value=config),
        patch("app.api.v1.images.require_model_balance"),
        patch("app.api.v1.images.record_usage"),
        patch("app.api.v1.images.models.generate_image", generate),
        patch("app.api.v1.images.models.edit_image", edit),
        patch("app.api.v1.images.persist_image", persist),
    ):
        for invalid in ({"outputFormat": "svg"}, {"outputFormat": []}, {"frameCount": 9},
            *({"outputFormat": "gif", "frameCount": value} for value in (True, None, "9", 9.5, 1, 17)),
            *({"outputFormat": "gif", "frameDurationMs": value} for value in (False, None, "200", 20.5, 10, 25, 2010))):
            try:
                asyncio.run(generate_image({"prompt": "loop", **invalid}, 1))
                raise AssertionError(f"invalid animation accepted: {invalid}")
            except Exception as exc:
                assert getattr(exc, "status_code", None) == 400
        for provider, model in (("openai", "gpt-image-1"), ("gemini", "gemini-image")):
            config.update(provider=provider, model=model)
            try:
                asyncio.run(generate_image({"prompt": "loop", "outputFormat": "gif"}, 1))
                raise AssertionError("unsupported model accepted GIF")
            except Exception as exc:
                assert getattr(exc, "status_code", None) == 400
        generate.assert_not_awaited()
        edit.assert_not_awaited()
        persist.assert_not_called()

        config.update(provider="openai", model="gpt-image-2.6-flare")
        asyncio.run(generate_image({"prompt": "loop", "outputFormat": "gif", "ratio": "16:9"}, 1))
        assert generate.call_args.kwargs == {"output_format": "gif", "frame_count": 9, "frame_duration_ms": 200}
        assert persist.call_args.args[3] == "gif"
        assert persist.call_args.kwargs["options"] == {"ratio": "auto", "resolution": "2K", "outputFormat": "gif", "frameCount": 9, "frameDurationMs": 200}
        asyncio.run(generate_image({"prompt": "loop", "outputFormat": "gif", "frameCount": 2, "frameDurationMs": 20,
            "references": [{"name": "reference.png", "data": "data:image/png;base64,cG5n"}]}, 1))
        assert edit.call_args.kwargs == {"output_format": "gif", "frame_count": 2, "frame_duration_ms": 20}
        assert edit.call_args.args[3] == [("reference.png", b"png", "image/png")]


def test_gif_url_and_data_url_responses_keep_the_format() -> None:
    from app.llms.router import _openai_image_result

    result = asyncio.run(_openai_image_result(SimpleNamespace(data=[{"url": "data:image/gif;base64,R0lGODlh"}])))
    assert result.format == "gif" and result.data == b"GIF89a"
    client = AsyncMock()
    client.get.return_value = httpx.Response(200, content=b"GIF89a", headers={"content-type": "image/gif"}, request=httpx.Request("GET", "https://example.test/animation.gif"))
    context = AsyncMock()
    context.__aenter__.return_value = client
    with patch("app.llms.router.httpx.AsyncClient", return_value=context):
        result = asyncio.run(_openai_image_result(SimpleNamespace(data=[{"url": "https://example.test/animation.gif"}])))
    assert result.format == "gif" and result.data == b"GIF89a"


def test_qwen_image_uses_async_task_with_reference_images() -> None:
    assert _qwen_image_size("2:3", "2K", False) == "1360*2048"
    assert _qwen_image_size("16:9", "4K", True, "wan2.7-image-pro") == "2048*1152"
    assert _qwen_image_size("16:9", "4K", False, "wan2.7-image") == "2048*1152"
    assert _qwen_image_size("auto", "1K", False, "wan2.7-image") == "1024*1024"
    assert _qwen_image_size("auto", "2K", True, "wan2.7-image-pro") == "2048*2048"
    response = SimpleNamespace(output={"task_id": "task-1"})
    task = SimpleNamespace(output={"task_status": "SUCCEEDED", "choices": [{"message": {"content": [{"type": "image", "image": "https://image.test/result.png"}]}}]})
    image = SimpleNamespace(content=b"png", headers={"content-type": "image/png"}, raise_for_status=lambda: None)
    client = AsyncMock()
    client.get.return_value = image
    context = AsyncMock()
    context.__aenter__.return_value = client
    submit = Mock(return_value=response)
    wait = Mock(return_value=task)
    with (
        patch("app.llms.router.ImageGeneration.async_call", new=submit),
        patch("app.llms.router.ImageGeneration.wait", new=wait),
        patch("app.llms.router.httpx.AsyncClient", return_value=context),
    ):
        result = asyncio.run(
            ModelRouter()._generate_qwen_image(
                "test-key", "wan2.7-image", "draw it", [("face.png", b"png", "image/png")], "16:9", "2K"
            )
        )

    assert result.data == b"png"
    request = submit.call_args.kwargs
    assert request["base_address"] == "https://dashscope.aliyuncs.com/api/v1"
    assert request["messages"][0]["content"][0]["image"].startswith("data:image/png;base64,")
    assert request["messages"][0]["content"][-1] == {"text": "draw it"}
    assert request["size"] == "2048*1152"
    wait.assert_called_once_with(response, api_key="test-key", wait_timeout=GENERATION_TIMEOUT_SECONDS, base_address="https://dashscope.aliyuncs.com/api/v1")


def test_qwen_image_reads_wan27_choice_result() -> None:
    assert _qwen_image_url(
        {"choices": [{"message": {"content": [{"type": "text", "text": "done"}, {"type": "image", "image": "https://image.test/wan27.png"}]}}]}
    ) == "https://image.test/wan27.png"


def test_qwen_image_relay_uses_openai_compatibility() -> None:
    generate = AsyncMock(
        return_value=SimpleNamespace(data=[SimpleNamespace(b64_json="cG5n")])
    )
    client = Mock(return_value=SimpleNamespace(images=SimpleNamespace(generate=generate)))
    with patch("app.llms.router.AsyncOpenAI", client):
        result = asyncio.run(
            ModelRouter().generate_image(
                "test-key", "wan2.7-image", "draw it", "1:1", "1K", "https://relay.example.com/v1", "qwen"
            )
        )

    assert result.data == b"png"
    assert client.call_args.kwargs["base_url"] == "https://relay.example.com/v1"
    assert generate.call_args.kwargs["size"] == "1024x1024"
    assert generate.call_args.kwargs["quality"] == "low"


def test_qwen_image_normalizes_only_the_official_dashscope_url() -> None:
    assert _is_native_qwen_image_url("https://dashscope.aliyuncs.com/compatible-mode/v1")
    assert not _is_native_qwen_image_url("https://relay.example.com/v1")
    assert image_base_url_for("qwen", "https://dashscope.aliyuncs.com/compatible-mode/v1") == "https://dashscope.aliyuncs.com/api/v1"
    assert image_base_url_for("qwen", "https://relay.example.com/compatible-mode/v1") == "https://relay.example.com/compatible-mode/v1"


def test_grok_image_maps_app_vocabulary_to_xai_fields() -> None:
    assert _grok_image_aspect("16:9") == "16:9"
    assert _grok_image_aspect("9:21") == "9:16"
    assert _grok_image_aspect("1536x1024") == "16:9"
    assert _grok_image_aspect("1024x1024") == "1:1"
    assert _grok_image_aspect("auto") == "auto"
    assert _grok_image_resolution("1K") == "1k"
    assert _grok_image_resolution("medium") == "2k"
    assert _grok_image_resolution("4K") == "2k"


def test_grok_native_image_sends_xai_fields_instead_of_openai_size() -> None:
    generate = AsyncMock(return_value=SimpleNamespace(data=[SimpleNamespace(b64_json="cG5n", url=None)]))
    client = Mock(return_value=SimpleNamespace(images=SimpleNamespace(generate=generate)))
    with patch("app.llms.router.AsyncOpenAI", client):
        result = asyncio.run(
            ModelRouter().generate_image("test-key", "grok-imagine-image-2.0", "draw it", "16:9", "2K", "", "grok")
        )

    assert result.data == b"png"
    assert client.call_args.kwargs["base_url"] == "https://api.x.ai/v1"
    request = generate.call_args.kwargs
    assert request["extra_body"] == {"aspect_ratio": "16:9", "resolution": "2k", "response_format": "url"}
    assert request["n"] == 1
    assert not {"size", "quality", "output_format"} & set(request)


def test_grok_native_edit_posts_json_and_downloads_the_result() -> None:
    edited = SimpleNamespace(json=lambda: {"url": "https://images.x.ai/edited.jpg"}, raise_for_status=lambda: None)
    image = SimpleNamespace(content=b"jpeg", headers={"content-type": "image/jpeg"}, raise_for_status=lambda: None)
    client = AsyncMock()
    client.post.return_value = edited
    client.get.return_value = image
    context = AsyncMock()
    context.__aenter__.return_value = client
    with patch("app.llms.router.httpx.AsyncClient", return_value=context):
        result = asyncio.run(
            ModelRouter().edit_image(
                "test-key",
                "grok-imagine-image-2.0",
                "make it a sketch",
                [("face.png", b"png", "image/png"), ("extra.png", b"png", "image/png")],
                "auto",
                "2K",
                "",
                "grok",
            )
        )

    assert (result.data, result.format) == (b"jpeg", "jpg")
    assert client.post.call_args.args[0] == "https://api.x.ai/v1/images/edits"
    request = client.post.call_args.kwargs["json"]
    assert request["model"] == "grok-imagine-image-2.0"
    # The xAI edit contract takes one source image, so only the first reference is sent.
    assert request["image"] == {"url": "data:image/png;base64,cG5n", "type": "image_url"}
    client.get.assert_awaited_once_with("https://images.x.ai/edited.jpg")


def test_grok_relay_image_uses_openai_compatibility() -> None:
    generate = AsyncMock(return_value=SimpleNamespace(data=[SimpleNamespace(b64_json="cG5n")]))
    client = Mock(return_value=SimpleNamespace(images=SimpleNamespace(generate=generate)))
    with patch("app.llms.router.AsyncOpenAI", client):
        result = asyncio.run(
            ModelRouter().generate_image(
                "test-key", "grok-imagine-image-2.0", "draw it", "16:9", "2K", "https://relay.example.com/v1", "grok"
            )
        )

    assert result.data == b"png"
    assert client.call_args.kwargs["base_url"] == "https://relay.example.com/v1"
    assert generate.call_args.kwargs["size"] == "1536x1024"
    assert generate.call_args.kwargs["quality"] == "medium"
    assert "extra_body" not in generate.call_args.kwargs


def test_oversized_reference_and_chat_images_are_auto_compressed_under_limit() -> None:
    import random
    from fastapi import HTTPException

    # 生成一张高熵无损 PNG，确保体积大于测试阈值，用于验证后端兜底压缩路径。
    rng = random.Random(7)
    pixels = bytes(rng.getrandbits(8) for _ in range(512 * 512 * 3))
    png_buf = BytesIO()
    Image.frombytes("RGB", (512, 512), pixels).save(png_buf, format="PNG")
    raw_png = png_buf.getvalue()
    data_url = "data:image/png;base64," + base64.b64encode(raw_png).decode("ascii")
    test_limit = len(raw_png) // 2

    with patch("app.api.v1.images.MAX_UPLOAD_IMAGE_BYTES", test_limit):
        name, compressed_bytes, mime_type = parse_reference({"name": "big.png", "data": data_url}, 1)
    assert name == "big.png"
    assert len(compressed_bytes) <= test_limit
    assert mime_type == "image/jpeg"

    with patch("app.services.chat_service.MAX_UPLOAD_IMAGE_BYTES", test_limit):
        attachments = normalize_chat_attachments(
            [
                {
                    "id": "att-1",
                    "type": "image",
                    "name": "big.png",
                    "contentType": "image/png",
                    "content": [{"type": "image", "image": data_url, "filename": "big.png"}],
                }
            ]
        )
    part = attachments[0]["content"][0]
    assert part["image"].startswith("data:image/jpeg;base64,")
    decoded = base64.b64decode(part["image"].split(",", 1)[1])
    assert len(decoded) <= test_limit

    # 单张接近 10MB（base64 > 8M 字符）的对话图片不应触发旧的 8M 总字符限制，但超大纯文本附件仍受限。
    large_fake_b64 = base64.b64encode(b"\x89PNG" + b"\x00" * (7 * 1024 * 1024)).decode("ascii")
    large_image_attachments = normalize_chat_attachments(
        [{"type": "image", "name": "7mb.png", "content": [{"type": "image", "image": f"data:image/png;base64,{large_fake_b64}"}]}]
    )
    assert len(large_image_attachments) == 1

    try:
        normalize_chat_attachments([{"type": "file", "name": "huge.txt", "content": [{"type": "text", "text": "x" * 8_000_001}]}])
    except HTTPException as exc:
        assert exc.status_code == 400
    else:
        raise AssertionError("expected oversized text attachment to fail")


def test_nano_banana_3_wire_contract_and_endpoint_validation() -> None:
    import httpx2
    from fastapi import HTTPException
    from google import genai
    from app.services.config_service import normalize_config_payload

    assert is_nano_banana_3_model("gemini", "gemini-nano-banana-3")
    assert is_nano_banana_3_model("gemini", "nano-banana-3")
    assert is_nano_banana_3_model("gemini", "Nano Banana 3")
    assert not is_nano_banana_3_model("gemini", "gemini-3-pro-image")
    assert not is_nano_banana_3_model("openai", "gemini-nano-banana-3")

    assert _gemini_image_size("512", "gemini-nano-banana-3") == "512"
    assert _gemini_image_size("8K", "Nano Banana 3") == "8K"
    assert _gemini_image_size("512", "gemini-nano-banana-2.1") == "512"
    assert _gemini_image_size("512", "gemini-3.1-flash-image") == "512"
    assert _gemini_image_size("512", "gemini-3.1-flash-lite-image") == "512"
    assert _gemini_image_size("8K", "gemini-3-pro-image") == "2K"
    assert _gemini_image_size("2K", "gemini-2.5-flash-image") is None

    # 新增配置时按模型能力自动填充默认参考图数量。
    nb3_normalized = normalize_config_payload(
        {"purpose": "image", "provider": "gemini", "modelSeries": "gemini-nano-banana-3", "apiKey": "AIza-test-key"}
    )
    assert nb3_normalized["image_max_reference_images"] == 14
    nb21_normalized = normalize_config_payload(
        {"purpose": "image", "provider": "gemini", "modelSeries": "gemini-nano-banana-2.1", "apiKey": "AIza-test-key"}
    )
    assert nb21_normalized["image_max_reference_images"] == 14
    g25_normalized = normalize_config_payload(
        {"purpose": "image", "provider": "gemini", "modelSeries": "gemini-2.5-flash-image", "apiKey": "AIza-test-key"}
    )
    assert g25_normalized["image_max_reference_images"] == 3

    seen_bodies: list[dict] = []
    svg_bytes = b'<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64"><g id="bg"/></svg>'
    png_buf = BytesIO()
    Image.new("RGB", (64, 64), (10, 20, 30)).save(png_buf, format="PNG")
    png_bytes = png_buf.getvalue()

    def make_client(parts_payload: list[dict]):
        def handler(request: httpx2.Request) -> httpx2.Response:
            seen_bodies.append(json.loads(request.content))
            return httpx2.Response(
                200,
                json={"candidates": [{"content": {"role": "model", "parts": parts_payload}}]},
            )

        real_client = genai.Client

        def build_client(*, api_key: str, http_options: dict):
            http_options = dict(http_options)
            http_options["async_client_args"] = {"transport": httpx2.MockTransport(handler)}
            return real_client(api_key=api_key, http_options=http_options)

        return build_client

    # 1) 8K + transparent background
    png_part = [{"inlineData": {"mimeType": "image/png", "data": base64.b64encode(png_bytes).decode()}}]
    with patch("app.llms.router.genai.Client", side_effect=make_client(png_part)):
        res = asyncio.run(
            ModelRouter().generate_image(
                "AIza-key",
                "gemini-nano-banana-3",
                "a floating banana icon",
                "16:9",
                "8K",
                "",
                "gemini",
                background="transparent",
            )
        )
    assert res.format == "png" and res.data == png_bytes
    img_cfg = seen_bodies[-1]["generationConfig"]["imageConfig"]
    assert img_cfg == {"imageSize": "8K", "aspectRatio": "16:9", "background": "TRANSPARENT"}

    # 2) UPSCALE task omits aspectRatio and accepts empty prompt with reference
    with patch("app.llms.router.genai.Client", side_effect=make_client(png_part)):
        res = asyncio.run(
            ModelRouter().edit_image(
                "AIza-key",
                "gemini-nano-banana-3",
                "",
                [("ref.png", png_bytes, "image/png")],
                "16:9",
                "8K",
                "",
                "gemini",
                image_task="upscale",
            )
        )
    assert res.format == "png"
    img_cfg = seen_bodies[-1]["generationConfig"]["imageConfig"]
    assert img_cfg == {"imageSize": "8K", "task": "UPSCALE"}
    assert "aspectRatio" not in img_cfg

    # 3) SVG_LAYERING prefers image/svg+xml and keeps raster preview_data
    svg_parts = [
        {"inlineData": {"mimeType": "image/png", "data": base64.b64encode(png_bytes).decode()}},
        {"inlineData": {"mimeType": "image/svg+xml", "data": base64.b64encode(svg_bytes).decode()}},
    ]
    with patch("app.llms.router.genai.Client", side_effect=make_client(svg_parts)):
        res = asyncio.run(
            ModelRouter().generate_image(
                "AIza-key",
                "gemini-nano-banana-3",
                "minimalist vector badge",
                "1:1",
                "2K",
                "",
                "gemini",
                image_task="svg_layering",
            )
        )
    assert res.format == "svg" and res.data == svg_bytes and res.preview_data == png_bytes
    img_cfg = seen_bodies[-1]["generationConfig"]["imageConfig"]
    assert img_cfg == {"imageSize": "2K", "aspectRatio": "1:1", "task": "SVG_LAYERING"}

    # 3b) gemini-2.5-flash-image 省略 imageSize；不支持的比例 9:21 也会被省略
    with patch("app.llms.router.genai.Client", side_effect=make_client(png_part)):
        asyncio.run(
            ModelRouter().generate_image(
                "AIza-key", "gemini-2.5-flash-image", "a studio lamp", "16:9", "2K", "", "gemini"
            )
        )
    assert seen_bodies[-1]["generationConfig"]["imageConfig"] == {"aspectRatio": "16:9"}

    with patch("app.llms.router.genai.Client", side_effect=make_client(png_part)):
        asyncio.run(
            ModelRouter().generate_image(
                "AIza-key", "gemini-2.5-flash-image", "a studio lamp", "auto", "2K", "", "gemini"
            )
        )
    assert "imageConfig" not in seen_bodies[-1]["generationConfig"]

    with patch("app.llms.router.genai.Client", side_effect=make_client(png_part)):
        asyncio.run(
            ModelRouter().generate_image(
                "AIza-key", "gemini-nano-banana-2.1", "tall poster", "9:21", "512", "", "gemini"
            )
        )
    assert seen_bodies[-1]["generationConfig"]["imageConfig"] == {"imageSize": "512"}

    # 4) Endpoint validation: non-NB3 rejects 8K/background/task; upscale requires reference and allows empty prompt
    nb3_cfg = {"provider": "gemini", "model": "gemini-nano-banana-3", "apiKey": "AIza-key", "baseUrl": "", "imageMaxReferenceImages": 14, "source": "user", "configId": 1, "officialConfigId": None}
    nb21_cfg = {"provider": "gemini", "model": "gemini-nano-banana-2.1", "apiKey": "AIza-key", "baseUrl": "", "imageMaxReferenceImages": 14, "source": "user", "configId": 3, "officialConfigId": None}
    old_cfg = {"provider": "gemini", "model": "gemini-3-pro-image", "apiKey": "AIza-key", "baseUrl": "", "imageMaxReferenceImages": 4, "source": "user", "configId": 2, "officialConfigId": None}
    ref_data_url = "data:image/png;base64," + base64.b64encode(png_bytes).decode()

    with patch("app.api.v1.images.active_model_config", return_value=old_cfg), patch("app.api.v1.images.require_model_balance"):
        for bad_payload in (
            {"prompt": "hi", "resolution": "512"},
            {"prompt": "hi", "resolution": "8K"},
            {"prompt": "hi", "background": "transparent"},
            {"prompt": "hi", "imageTask": "svg_layering"},
        ):
            try:
                asyncio.run(generate_image(bad_payload, user_id=1))
            except HTTPException as exc:
                assert exc.status_code == 400
            else:
                raise AssertionError(f"expected 400 for {bad_payload}")

    # gemini-nano-banana-2.1 允许 512 清晰度，且 9:21 比例会被规范化为 auto
    gen_mock = AsyncMock(return_value=SimpleNamespace(data=png_bytes, format="png", preview_data=None))
    persist_nb21 = Mock(return_value={"id": "rec-21", "url": "/signed/rec-21", "options": {}})
    with (
        patch("app.api.v1.images.active_model_config", return_value=nb21_cfg),
        patch("app.api.v1.images.require_model_balance"),
        patch("app.api.v1.images.record_usage"),
        patch("app.api.v1.images.models.generate_image", gen_mock),
        patch("app.api.v1.images.persist_image", persist_nb21),
    ):
        asyncio.run(generate_image({"prompt": "hi", "resolution": "512", "ratio": "9:21"}, user_id=1))
    assert persist_nb21.call_args.kwargs["options"] == {"resolution": "512", "ratio": "auto", "outputFormat": "png"}

    with patch("app.api.v1.images.active_model_config", return_value=nb3_cfg), patch("app.api.v1.images.require_model_balance"):
        try:
            asyncio.run(generate_image({"prompt": "", "imageTask": "upscale", "resolution": "4K"}, user_id=1))
        except HTTPException as exc:
            assert exc.status_code == 400
        else:
            raise AssertionError("expected upscale without reference to return 400")

    edit_mock = AsyncMock(return_value=SimpleNamespace(data=png_bytes, format="png", preview_data=None))
    persist_mock = Mock(return_value={"id": "rec-1", "url": "/signed/rec-1", "options": {}})
    with (
        patch("app.api.v1.images.active_model_config", return_value=nb3_cfg),
        patch("app.api.v1.images.require_model_balance"),
        patch("app.api.v1.images.record_usage"),
        patch("app.api.v1.images.models.edit_image", edit_mock),
        patch("app.api.v1.images.persist_image", persist_mock),
    ):
        asyncio.run(
            generate_image(
                {
                    "prompt": "",
                    "imageTask": "upscale",
                    "resolution": "8K",
                    "ratio": "16:9",
                    "references": [{"name": "ref.png", "data": ref_data_url}],
                },
                user_id=1,
            )
        )
    assert edit_mock.call_args.kwargs["image_task"] == "upscale"
    assert persist_mock.call_args.kwargs["options"] == {
        "resolution": "8K",
        "ratio": "auto",
        "outputFormat": "png",
        "imageTask": "upscale",
    }


def test_image_api_protocol_explicit_routing() -> None:
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"0" * 16
    png_b64 = base64.b64encode(png_bytes).decode()
    cfg = {
        "id": 22,
        "provider": "gemini",
        "model": "Nano Banana 3",
        "apiKey": "relay-key",
        "baseUrl": "https://relay.example.com/v1",
        "apiProtocol": "chat_completions",
    }
    gen_mock = AsyncMock(return_value=SimpleNamespace(data=png_bytes, format="png", preview_data=None))
    persist_mock = Mock(return_value={"id": "rec-proto", "url": "/signed/rec-proto", "options": {}})
    with (
        patch("app.api.v1.images.active_model_config", return_value=cfg),
        patch("app.api.v1.images.require_model_balance"),
        patch("app.api.v1.images.record_usage"),
        patch("app.api.v1.images.models.generate_image", gen_mock),
        patch("app.api.v1.images.persist_image", persist_mock),
    ):
        asyncio.run(generate_image({"prompt": "draw a cat", "resolution": "1K"}, user_id=1))
    assert gen_mock.call_args.kwargs["api_protocol"] == "chat_completions"

    captured: list[tuple[str, dict[str, Any]]] = []

    class FakeResponse:
        status_code = 200
        text = ""

        def json(self) -> dict[str, Any]:
            return {
                "choices": [
                    {
                        "message": {
                            "content": f"![result](data:image/png;base64,{png_b64})",
                        }
                    }
                ]
            }

    class FakeAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> "FakeAsyncClient":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def post(self, url: str, headers: dict[str, str], json: dict[str, Any]) -> FakeResponse:
            captured.append((url, json))
            return FakeResponse()

    router = ModelRouter()
    with patch("app.llms.router.httpx.AsyncClient", FakeAsyncClient):
        result = asyncio.run(
            router.generate_image(
                "relay-key",
                "Nano Banana 3",
                "draw a cat",
                "16:9",
                "1K",
                "https://relay.example.com/v1",
                "gemini",
                api_protocol="chat_completions",
            )
        )
    assert captured and captured[0][0] == "https://relay.example.com/v1/chat/completions"
    assert captured[0][1]["model"] == "Nano Banana 3"
    assert result.format == "png"
    assert result.data == png_bytes


if __name__ == "__main__":
    test_generate_image_records_usage_without_references()
    test_generate_image_enforces_configured_reference_limit()
    test_official_image_requires_balance_but_personal_config_does_not()
    test_gemini_image_uses_generate_content_without_duplicate_api_version()
    test_gemini_image_real_sdk_targets_v1beta_over_httpx2()
    test_openai_image_does_not_retry_provider_errors()
    test_openai_compatible_image_downloads_url_response()
    test_openai_compatible_image_rewrites_internal_relay_download_host()
    test_openai_compatible_image_accepts_data_url_response()
    test_openai_image_sizes_use_real_sdk_json_and_multipart_contracts()
    test_gpt_image_2_sizes_follow_ratio_and_provider_limits()
    test_gif_api_validates_model_and_animation_before_calling_provider()
    test_gif_url_and_data_url_responses_keep_the_format()
    test_qwen_image_uses_async_task_with_reference_images()
    test_qwen_image_reads_wan27_choice_result()
    test_qwen_image_relay_uses_openai_compatibility()
    test_qwen_image_normalizes_only_the_official_dashscope_url()
    test_grok_image_maps_app_vocabulary_to_xai_fields()
    test_grok_native_image_sends_xai_fields_instead_of_openai_size()
    test_grok_native_edit_posts_json_and_downloads_the_result()
    test_grok_relay_image_uses_openai_compatibility()
    test_oversized_reference_and_chat_images_are_auto_compressed_under_limit()
    test_nano_banana_3_wire_contract_and_endpoint_validation()
    test_image_api_protocol_explicit_routing()
