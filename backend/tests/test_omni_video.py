from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
import tempfile
from unittest.mock import AsyncMock, patch

import httpx
from sqlmodel import select

from app.api.v1.videos import generate_video_route
from app.api.v1.settings import discover_models, video_model_catalog
from app.schemas.serializers import config_json
from app.core.security import encrypt
from app.core import database
from app.models import ModelConfig, UsageLog, User
from app.services import artifact_service
from app.services.config_service import config_create_fields, default_video_capabilities, normalize_config_payload, _model_config
from app.services.generation_record_service import list_generation_records
from app.services.video_service import VideoSettings, generate_video, resolve_video_settings


REFERENCE = {"data": "data:image/png;base64," + base64.b64encode(b"image").decode()}


def generate(base="https://generativelanguage.googleapis.com/v1beta", **kwargs):
    return generate_video(
        "gemini", "test-key", kwargs.pop("model", "gemini-omni-1.1-flash"), "camera move",
        "9:16", None, 5, quality="1080p", base_url=base, **kwargs,
    )


def test_omni_configs_catalog_and_model_discovery() -> None:
    capabilities = default_video_capabilities("gemini", "gemini-omni-1.1-flash")
    assert capabilities["qualities"] == ["720p", "1080p", "4K"]
    assert capabilities["fps"] == []
    assert (capabilities["minDuration"], capabilities["maxDuration"]) == (3, 10)
    assert capabilities["maxReferenceImages"] == 1
    assert capabilities["supportsFirstFrame"] and not capabilities["supportsLastFrame"]
    for model, base in (("gemini-omni-1.1-flash", "https://generativelanguage.googleapis.com/v1beta"), ("omni1.1-flash", "https://relay.example.com/v1")):
        config = normalize_config_payload({
            "provider": "Gemini", "purpose": "video", "modelSeries": model,
            "baseUrl": base, "apiKey": "test-key",
        })
        assert (config["provider"], config["model"], config["base_url"]) == ("gemini", model, base)
        assert config["video_capabilities"] == capabilities
    catalog = video_model_catalog(1)["models"]
    assert any(item["provider"] == "gemini" and item["model"] == "gemini-omni-1.1-flash" for item in catalog)
    assert any(item["provider"] == "gemini" and item["model"].startswith("veo-") for item in catalog)
    with patch("app.api.v1.settings.models.list_models", new=AsyncMock(return_value=["omni1.1-flash"])) as discover:
        relay = asyncio.run(discover_models({"provider": "gemini", "baseUrl": "https://relay.example.com/v1", "apiKey": "test-key"}, 1))
        assert relay["models"] == ["omni1.1-flash"]
        discover.assert_awaited_once_with("gemini", "test-key", "https://relay.example.com/v1")
    # Previously saved Google configs still serialize and execute as Gemini.
    assert not any(item["provider"] == "google" for item in catalog)
    legacy = ModelConfig(provider="google", purpose="video", model_name="gemini-omni-1.1-flash", encrypted_key=encrypt("test-key"))
    assert config_json(legacy)["provider"] == "gemini"
    resolved = _model_config(legacy, "video", "video", "user")
    assert resolved["provider"] == "gemini"
    assert resolved["model"] == "gemini-omni-1.1-flash"
    assert resolved["videoCapabilities"] == capabilities
    assert normalize_config_payload({}, legacy)["provider"] == "gemini"
    assert resolve_video_settings("gemini", "9:16", "1080p") == VideoSettings("1080p", "9:16")
    try:
        resolve_video_settings("gemini", "1:1")
    except ValueError:
        pass
    else:
        raise AssertionError("Omni does not support square video")


def test_omni_official_inline_output_and_reference_roles() -> None:
    original_client = httpx.AsyncClient
    for frame in (False, True):
        requests = []

        def handle(request):
            requests.append(request)
            assert request.url == "https://generativelanguage.googleapis.com/v1beta/interactions"
            assert request.headers["x-goog-api-key"] == "test-key"
            assert "authorization" not in request.headers
            payload = json.loads(request.content)
            assert payload["model"] == "gemini-omni-1.1-flash"
            assert payload["response_format"] == {"type": "video", "delivery": "uri", "aspect_ratio": "9:16", "resolution": "1080p", "duration": "5s"}
            assert payload["background"] is False and payload["store"] is False and payload["stream"] is False
            image, prompt = payload["input"]
            assert image == {"type": "image", "mime_type": "image/png", "data": base64.b64encode(b"image").decode()}
            assert ("<FIRST_FRAME>" if frame else "<IMAGE_REF_0>") in prompt["text"]
            return httpx.Response(200, json={"status": "completed", "steps": [
                {"type": "user_input", "content": [{"type": "video", "data": "bad"}]},
                {"type": "model_output", "content": [{"type": "video", "mime_type": "video/mp4", "data": base64.b64encode(b"omni-mp4").decode()}]},
            ]})

        with patch("app.services.video_service.httpx.AsyncClient", side_effect=lambda **kwargs: original_client(**kwargs, transport=httpx.MockTransport(handle))):
            result = asyncio.run(generate(**({"first_frame": REFERENCE} if frame else {"references": [REFERENCE]})))
        assert result.data == b"omni-mp4"
        assert len(requests) == 1


def test_omni_official_polls_file_then_downloads() -> None:
    original_client = httpx.AsyncClient
    requests = []
    polls = 0

    def handle(request):
        nonlocal polls
        requests.append(request)
        if request.url.host == "cdn.example.com":
            assert "x-goog-api-key" not in request.headers
            return httpx.Response(200, content=b"downloaded-mp4")
        assert request.headers["x-goog-api-key"] == "test-key"
        if request.method == "POST":
            assert json.loads(request.content)["input"] == "camera move"
            return httpx.Response(200, json={"status": "completed", "steps": [{"type": "model_output", "content": [{"type": "video", "uri": "https://generativelanguage.googleapis.com/v1beta/files/clip:download?alt=media"}]}]})
        if request.url.path.endswith(":download"):
            assert request.url.params["alt"] == "media"
            return httpx.Response(302, headers={"location": "https://cdn.example.com/files/clip.mp4"})
        assert request.url.path == "/v1beta/files/clip"
        polls += 1
        return httpx.Response(200, json={"state": "ACTIVE" if polls == 2 else "PROCESSING"})

    with patch("app.services.video_service.httpx.AsyncClient", side_effect=lambda **kwargs: original_client(**kwargs, transport=httpx.MockTransport(handle))), patch("app.services.video_service.asyncio.sleep", new=AsyncMock()):
        result = asyncio.run(generate())
    assert result.data == b"downloaded-mp4"
    assert len(requests) == 5


def test_omni_relay_preserves_alias_and_uses_video_tasks() -> None:
    original_client = httpx.AsyncClient
    for legacy in (False, True):
        requests = []

        def handle(request):
            requests.append(request)
            if request.url.host == "cdn.example.com":
                assert "authorization" not in request.headers and "x-goog-api-key" not in request.headers
                return httpx.Response(200, content=b"relay-omni-mp4")
            assert request.headers["authorization"] == "Bearer test-key"
            assert "x-goog-api-key" not in request.headers
            if request.method == "POST":
                if legacy and request.url.path == "/v1/videos":
                    return httpx.Response(404)
                payload = json.loads(request.content)
                assert payload["model"] == "omni1.1-flash"
                assert payload["duration"] == 5 and payload["seconds"] == "5"
                assert payload["images"] == [REFERENCE["data"]]
                assert "response_format" not in payload
                return httpx.Response(200, json={"id": "task-1", "status": "queued"})
            assert request.url.path == ("/v1/video/generations/task-1" if legacy else "/v1/videos/task-1")
            return httpx.Response(200, json={"status": "completed", "url": "https://cdn.example.com/omni.mp4"})

        with patch("app.services.video_service.httpx.AsyncClient", side_effect=lambda **kwargs: original_client(**kwargs, transport=httpx.MockTransport(handle))), patch("app.services.video_service.asyncio.sleep", new=AsyncMock()):
            result = asyncio.run(generate("https://relay.example.com/v1", model="omni1.1-flash", references=[REFERENCE]))
        assert result.data == b"relay-omni-mp4"
        assert len(requests) == (4 if legacy else 3)


def test_omni_official_failure_timeout_and_media_guards() -> None:
    original_client = httpx.AsyncClient
    bodies = [
        {"status": "failed", "error": {"message": "generation failed"}},
        {"status": "completed", "steps": []},
        {"status": "completed", "steps": [{"type": "model_output", "content": [{"type": "video", "data": "invalid!"}]}]},
    ]
    for body in bodies:
        requests = []

        def handle(request):
            requests.append(request)
            return httpx.Response(200, json=body)

        with patch("app.services.video_service.httpx.AsyncClient", side_effect=lambda **kwargs: original_client(**kwargs, transport=httpx.MockTransport(handle))):
            try:
                asyncio.run(generate())
            except ValueError:
                pass
            else:
                raise AssertionError("expected generation failure")
        assert len(requests) == 1

    async def slow_response(request):
        await asyncio.sleep(0.1)
        raise AssertionError("request must time out")

    with patch("app.services.video_service.httpx.AsyncClient", side_effect=lambda **kwargs: original_client(**kwargs, transport=httpx.MockTransport(slow_response))), patch("app.services.video_service.GENERATION_TIMEOUT_SECONDS", 0.01):
        try:
            asyncio.run(generate())
        except TimeoutError:
            pass
        else:
            raise AssertionError("expected generation timeout")
    for media in ({"last_frame": REFERENCE}, {"reference_videos": [REFERENCE]}, {"references": [REFERENCE, REFERENCE]}, {"references": [REFERENCE], "first_frame": REFERENCE}):
        try:
            asyncio.run(generate(**media))
        except ValueError:
            pass
        else:
            raise AssertionError("unsupported media must not be silently ignored")


def test_omni_video_route_resolves_configs_persists_history_and_meters() -> None:
    original_client = httpx.AsyncClient
    with tempfile.TemporaryDirectory() as directory:
        original_db, original_media = database.DB_PATH, artifact_service.PRIVATE_GENERATED_DIR
        database.DB_PATH = str(Path(directory) / "omni.db")
        artifact_service.PRIVATE_GENERATED_DIR = Path(directory) / "media"
        try:
            database.init_db()
            with database.db() as session:
                owner = User(username="omni-video-owner", password="x", balance_micros=1000000)
                session.add(owner)
                session.flush()
                owner_id = int(owner.id)
            for source in ("official", "user"):
                payload = {
                    "purpose": "video", "provider": "gemini", "modelSeries": "gemini-omni-1.1-flash",
                    "baseUrl": "https://generativelanguage.googleapis.com/v1beta", "apiKey": "test-key",
                }
                fields = config_create_fields(payload, normalize_config_payload(payload))
                with database.db() as session:
                    config = ModelConfig(**fields, source=source, user_id=owner_id if source == "user" else None, unit_name="second")
                    session.add(config)
                    session.flush()
                    config_id = config.id

                def handle(request):
                    assert request.url.path == "/v1beta/interactions"
                    return httpx.Response(200, json={"status": "completed", "steps": [{"type": "model_output", "content": [{"type": "video", "data": base64.b64encode(b"route-mp4").decode()}]}]})

                with patch("app.services.video_service.httpx.AsyncClient", side_effect=lambda **kwargs: original_client(**kwargs, transport=httpx.MockTransport(handle))):
                    result = asyncio.run(generate_video_route({
                        "officialConfigId" if source == "official" else "configId": config_id,
                        "prompt": "camera move", "duration": 5, "aspectRatio": "9:16", "quality": "1080p",
                    }, owner_id))
                assert result["video"]["model"] == "gemini-omni-1.1-flash"
                assert "fps" not in result["video"]
                assert result["history"]["provider"] == "gemini"
            with database.db() as session:
                history = list_generation_records(session, owner_id, "video")
                assert len(history) == 2
                assert all(item.provider == "gemini" and not item.path.startswith("http") for item in history)
                logs = session.exec(select(UsageLog).where(UsageLog.user_id == owner_id)).all()
                assert len(logs) == 2
                assert all(item.provider == "gemini" and item.quantity == 5 for item in logs)
        finally:
            database._engines.pop(str(database.DB_PATH), None)
            database.DB_PATH, artifact_service.PRIVATE_GENERATED_DIR = original_db, original_media


def test_omni_chat_completions_streaming_video_protocol() -> None:
    """api_protocol='chat_completions' 走 POST /v1/chat/completions (stream: true) 并从 SSE 提取下载视频。"""
    original_client = httpx.AsyncClient
    seen_requests: list[tuple[str, str, dict | None]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            body = json.loads(request.content)
            seen_requests.append((request.method, str(request.url), body))
            sse = (
                'data: {"choices":[{"delta":{"content":"正在生成视频..."}}]}\n\n'
                'data: {"choices":[{"delta":{"content":"\\n<video src=\\"http://host.docker.internal:8000/videos/omni.mp4\\"></video>"}}]}\n\n'
                "data: [DONE]\n\n"
            )
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse.encode())
        seen_requests.append((request.method, str(request.url), None))
        return httpx.Response(200, headers={"content-type": "video/mp4"}, content=b"ftyp-omni-mp4")

    with patch("app.services.video_service.httpx.AsyncClient", side_effect=lambda **kwargs: original_client(**kwargs, transport=httpx.MockTransport(handle))):
        result = asyncio.run(
            generate_video(
                provider="gemini",
                api_key="test-key",
                model="omni1.2-flash",
                prompt="A koi pond at sunset",
                aspect_ratio="16:9",
                fps=None,
                duration=8,
                quality="1080p",
                base_url="https://relay.example.test/v1",
                api_protocol="chat_completions",
            )
        )

    assert result.data == b"ftyp-omni-mp4" and result.format == "mp4"
    assert seen_requests[0][0] == "POST"
    assert seen_requests[0][1] == "https://relay.example.test/v1/chat/completions"
    sent = seen_requests[0][2]
    assert sent is not None
    assert sent["model"] == "omni1.2-flash" and sent["stream"] is True
    assert sent["generationConfig"]["videoConfig"]["durationSeconds"] == 8
    # 容器内网域名被安全改写为中转站公网源
    assert seen_requests[1] == ("GET", "https://relay.example.test/videos/omni.mp4", None)


def test_omni_12_capabilities_and_multimodal_limits() -> None:
    """Omni 1.2 默认能力对齐官方上限：3–15s、最多 6 图、3 视频（11–15s 限 1 段）、首尾帧（3–10s）、无参考音频。"""
    cap_official = default_video_capabilities("gemini", "gemini-omni-1.2-flash")
    cap_relay = default_video_capabilities("gemini", "omni1.2-flash")
    assert cap_official == cap_relay
    assert (cap_official["minDuration"], cap_official["maxDuration"]) == (3, 15)
    assert cap_official["maxReferenceImages"] == 6 and cap_official["referenceImages"] is True
    assert cap_official["maxReferenceVideos"] == 3 and cap_official["referenceVideo"] is True
    assert cap_official["maxReferenceAudios"] == 0 and cap_official["referenceAudio"] is False
    assert cap_official["supportsFirstFrame"] and cap_official["supportsLastFrame"] and cap_official["supportsStartEndFrames"]

    video_ref = {"data": "data:video/mp4;base64," + base64.b64encode(b"clip").decode()}
    audio_ref = {"data": "data:audio/mpeg;base64," + base64.b64encode(b"audio").decode()}

    # 1) 官方 Interactions API：首尾帧 + 多参考图 + 参考视频
    original_client = httpx.AsyncClient
    captured_native: list[dict] = []

    def handle_native(request: httpx.Request) -> httpx.Response:
        captured_native.append(json.loads(request.content))
        return httpx.Response(200, json={
            "status": "completed",
            "steps": [{"type": "model_output", "content": [{"type": "video", "mime_type": "video/mp4", "data": base64.b64encode(b"omni12-mp4").decode()}]}],
        })

    with patch("app.services.video_service.httpx.AsyncClient", side_effect=lambda **kwargs: original_client(**kwargs, transport=httpx.MockTransport(handle_native))):
        result = asyncio.run(
            generate_video(
                provider="gemini",
                api_key="test-key",
                model="gemini-omni-1.2-flash",
                prompt="hero walks across bridge",
                aspect_ratio="16:9",
                fps=None,
                duration=8,
                quality="1080p",
                references=[REFERENCE, REFERENCE],
                reference_videos=[video_ref, video_ref],
                first_frame=REFERENCE,
                last_frame=REFERENCE,
                base_url="https://generativelanguage.googleapis.com/v1beta",
            )
        )
    assert result.data == b"omni12-mp4"
    native_input = captured_native[0]["input"]
    # 2 个首尾帧 + 2 张参考图 + 2 段参考视频 + 1 个文本提示词
    assert [part["type"] for part in native_input] == ["image", "image", "image", "image", "video", "video", "text"]
    prompt_text = native_input[-1]["text"]
    assert "[# Sources <FIRST_FRAME>@Image1 <LAST_FRAME>@Image2]" in prompt_text
    assert "[# References <IMAGE_REF_0>@Image3 <IMAGE_REF_1>@Image4 <VIDEO_REF_0>@Video1 <VIDEO_REF_1>@Video2]" in prompt_text

    # 2) 中转 Chat Completions 协议：多参考图 + 首尾帧 + 参考视频透传
    captured_chat: list[dict] = []

    def handle_chat(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            captured_chat.append(json.loads(request.content))
            sse = 'data: {"choices":[{"delta":{"content":"https://relay.example.test/v.mp4"}}]}\n\ndata: [DONE]\n\n'
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse.encode())
        return httpx.Response(200, headers={"content-type": "video/mp4"}, content=b"chat-omni12-mp4")

    with patch("app.services.video_service.httpx.AsyncClient", side_effect=lambda **kwargs: original_client(**kwargs, transport=httpx.MockTransport(handle_chat))):
        chat_res = asyncio.run(
            generate_video(
                provider="gemini",
                api_key="test-key",
                model="omni1.2-flash",
                prompt="cinematic pan",
                aspect_ratio="16:9",
                fps=None,
                duration=10,
                quality="1080p",
                references=[REFERENCE, REFERENCE, REFERENCE],
                reference_videos=[video_ref],
                first_frame=REFERENCE,
                last_frame=REFERENCE,
                base_url="https://relay.example.test/v1",
                api_protocol="chat_completions",
            )
        )
    assert chat_res.data == b"chat-omni12-mp4"
    msg_content = captured_chat[0]["messages"][0]["content"]
    assert [part["type"] for part in msg_content] == ["text", "image_url", "image_url", "image_url", "image_url", "image_url", "video_url"]
    assert "<FIRST_FRAME>@Image1 <LAST_FRAME>@Image2" in msg_content[0]["text"]
    assert "<VIDEO_REF_0>@Video1" in msg_content[0]["text"]

    # 3) 官方约束守卫：超 6 图、3–10s 超 3 视频、11–15s 超 1 视频、首尾帧超 10s、音频输入均应拒绝
    invalid_cases = [
        {"duration": 8, "references": [REFERENCE] * 7},
        {"duration": 8, "reference_videos": [video_ref] * 4},
        {"duration": 12, "reference_videos": [video_ref] * 2},
        {"duration": 12, "first_frame": REFERENCE, "last_frame": REFERENCE},
        {"duration": 8, "reference_audios": [audio_ref]},
    ]
    for case in invalid_cases:
        for proto in ("auto", "chat_completions"):
            try:
                asyncio.run(
                    generate_video(
                        provider="gemini",
                        api_key="test-key",
                        model="omni1.2-flash",
                        prompt="guard check",
                        aspect_ratio="16:9",
                        fps=None,
                        quality="1080p",
                        base_url="https://relay.example.test/v1",
                        api_protocol=proto,
                        **case,
                    )
                )
            except ValueError:
                pass
            else:
                raise AssertionError(f"expected ValueError for {proto} case={case}")


if __name__ == "__main__":
    test_omni_configs_catalog_and_model_discovery()
    test_omni_official_inline_output_and_reference_roles()
    test_omni_official_polls_file_then_downloads()
    test_omni_relay_preserves_alias_and_uses_video_tasks()
    test_omni_official_failure_timeout_and_media_guards()
    test_omni_video_route_resolves_configs_persists_history_and_meters()
    test_omni_chat_completions_streaming_video_protocol()
    test_omni_12_capabilities_and_multimodal_limits()
