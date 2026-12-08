from __future__ import annotations

import base64
import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from app.services.generation_service import _generate_scene_video
from app.services.video_service import GENERATION_TIMEOUT_SECONDS, VideoResult, VideoSettings, _generate_doubao_video_sdk, _generate_grok_video, _generate_qwen_video, _generate_sand_video, build_doubao_payload, gemini_video_base_url, grok_video_base_url, is_native_qwen_video_url, qwen_media_policy_model, resolve_qwen_video_quality, resolve_video_options, resolve_video_settings, sand_video_origin, supported_video_defaults, validate_video_inputs


REFERENCE = {"name": "first.png", "data": "data:image/png;base64," + base64.b64encode(b"image").decode("ascii")}


def assert_raises(message: str, callback) -> None:
    try:
        callback()
    except ValueError as exc:
        assert message in str(exc)
    else:
        raise AssertionError(f"expected ValueError containing {message!r}")


def test_aspect_ratio_mapping_and_provider_limits() -> None:
    assert resolve_video_settings("doubao", "1280x720") == VideoSettings("720p", "16:9")
    assert resolve_video_settings("doubao", "720x1280") == VideoSettings("720p", "9:16")
    assert resolve_video_settings("doubao", "1920x1080") == VideoSettings("1080p", "16:9")
    assert_raises("only supported for Doubao, Gemini, Grok, and Sand AI", lambda: resolve_video_settings("qwen", "1280x720"))
    assert_raises("1:1", lambda: resolve_video_settings("gemini", "1024x1024"))
    assert resolve_video_settings("grok", "16:9", "1080p") == VideoSettings("1080p", "16:9")
    assert resolve_video_settings("grok", "1280x720") == VideoSettings("720p", "16:9")
    assert_raises("unsupported video aspect ratio", lambda: resolve_video_settings("grok", "adaptive"))
    assert resolve_video_settings("sand", "16:9", "1080p") == VideoSettings("1080p", "16:9")
    assert_raises("unsupported video aspect ratio", lambda: resolve_video_settings("sand", "adaptive"))
    assert resolve_qwen_video_quality("480P") == "480p"
    assert resolve_qwen_video_quality("1080p") == "1080p"
    assert resolve_qwen_video_quality("4k") == "4k"
    assert_raises("480p, 720p, 1080p, 2K, or 4K", lambda: resolve_qwen_video_quality("8k"))


def test_doubao_payload_with_and_without_reference() -> None:
    settings = VideoSettings("720p", "16:9")
    text_payload = build_doubao_payload("seedance", "camera move", settings, None, 24, 5)
    assert text_payload["content"] == [{"type": "text", "text": "camera move"}]
    assert text_payload["resolution"] == "720p"
    assert text_payload["ratio"] == "16:9"
    assert text_payload["duration"] == 5
    assert text_payload["fps"] == 24

    image_payload = build_doubao_payload("seedance", "camera move", settings, "1080p", 24, 5, REFERENCE)
    assert len(image_payload["content"]) == 2
    assert image_payload["content"][1]["role"] == "reference_image"
    assert image_payload["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert image_payload["resolution"] == "1080p"


def test_gemini_video_base_url_does_not_duplicate_api_version() -> None:
    assert gemini_video_base_url("https://generativelanguage.googleapis.com/v1beta") == "https://generativelanguage.googleapis.com"
    assert gemini_video_base_url("https://generativelanguage.googleapis.com/v1beta/openai") == "https://generativelanguage.googleapis.com"


def test_doubao_sdk_uses_configured_relay() -> None:
    created = SimpleNamespace(id="task-1")
    completed = SimpleNamespace(status="succeeded", content=SimpleNamespace(video_url="https://video.test/result.mp4"))

    class Tasks:
        def create(self, **kwargs):
            self.request = kwargs
            return created

        def get(self, **kwargs):
            assert kwargs == {"task_id": "task-1"}
            return completed

    class Client:
        instances = []

        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.content_generation = SimpleNamespace(tasks=Tasks())
            self.instances.append(self)

    video = SimpleNamespace(content=b"mp4", raise_for_status=lambda: None)
    client = AsyncMock()
    client.get.return_value = video
    context = AsyncMock()
    context.__aenter__.return_value = client
    with (
        patch.dict(sys.modules, {"volcenginesdkarkruntime": SimpleNamespace(Ark=Client)}),
        patch("app.services.video_service.httpx.AsyncClient", return_value=context),
        patch("app.services.video_service.asyncio.sleep", new=AsyncMock()),
    ):
        result = asyncio.run(_generate_doubao_video_sdk("key", "doubao-seedance-2.0", "move", VideoSettings("720p", "16:9"), None, 24, 5, None, "https://relay.example.com/api/v3"))

    assert result.data == b"mp4"
    assert Client.instances[0].kwargs["base_url"] == "https://relay.example.com/api/v3"
    assert Client.instances[0].content_generation.tasks.request["model"] == "doubao-seedance-2.0"
    assert "fps" not in Client.instances[0].content_generation.tasks.request


def test_qwen_video_uses_additional_reference_images_and_async_task() -> None:
    response = SimpleNamespace(json=lambda: {"output": {"task_id": "task-1"}}, raise_for_status=lambda: None)
    task = SimpleNamespace(json=lambda: {"output": {"task_status": "SUCCEEDED", "video_url": "https://video.test/result.mp4"}}, raise_for_status=lambda: None)
    video = SimpleNamespace(content=b"mp4", raise_for_status=lambda: None)
    client = AsyncMock()
    client.post.return_value = response
    client.get.side_effect = [task, video]
    context = AsyncMock()
    context.__aenter__.return_value = client
    with patch("app.services.video_service.httpx.AsyncClient", return_value=context), patch("app.services.video_service.asyncio.sleep", new=AsyncMock()):
        result = asyncio.run(_generate_qwen_video("test-key", "wan2.7-i2v", "camera move", "480p", 5, False, [REFERENCE], None, None, "https://relay.example.com/api/v1", "9:16"))

    assert result.data == b"mp4"
    request = client.post.call_args.kwargs
    assert request["json"]["input"]["media"][0]["type"] == "reference_image"
    assert request["json"]["input"]["media"][0]["url"].startswith("data:image/png;base64,")
    assert request["json"]["parameters"]["resolution"] == "480P"
    assert request["json"]["parameters"]["ratio"] == "9:16"
    assert request["json"]["parameters"]["prompt_extend"] is False
    assert "fps" not in request["json"]["parameters"]


def test_qwen_video_model_matches_input_type() -> None:
    for model, references, message in (
        ("wan2.7-i2v", [], "requires a reference image"),
        ("wan2.7-t2v", [REFERENCE], "does not accept a reference image"),
    ):
        try:
            asyncio.run(_generate_qwen_video("test-key", model, "camera move", "720p", 5, True, references, None, None, ""))
        except ValueError as exc:
            assert message in str(exc)
        else:
            raise AssertionError(f"expected {model} input validation to fail")


def test_qwen_native_video_uploads_media_to_temporary_oss() -> None:
    created = SimpleNamespace(output={"task_id": "task-1"})
    task = SimpleNamespace(output={"task_status": "SUCCEEDED", "video_url": "https://video.test/result.mp4"})
    video = SimpleNamespace(content=b"mp4", raise_for_status=lambda: None)
    client = AsyncMock()
    client.get.return_value = video
    context = AsyncMock()
    context.__aenter__.return_value = client
    submit = MagicMock(return_value=created)
    wait = MagicMock(return_value=task)
    upload = MagicMock(return_value=("oss://temp/frame.png", {}))
    with (
        patch("app.services.video_service.OssUtils.upload", upload),
        patch("app.services.video_service.VideoSynthesis.async_call", new=submit),
        patch("app.services.video_service.VideoSynthesis.wait", new=wait),
        patch("app.services.video_service.httpx.AsyncClient", return_value=context),
    ):
        result = asyncio.run(_generate_qwen_video("test-key", "wan2.7-i2v", "camera move", "720p", 5, True, [REFERENCE], None, None, "https://dashscope.aliyuncs.com/api/v1", "16:9"))

    assert result.data == b"mp4"
    assert upload.call_args.kwargs["model"] == "wan2.6-i2v"
    request = submit.call_args.kwargs
    assert request["base_address"] == "https://dashscope.aliyuncs.com/api/v1"
    assert request["ratio"] == "16:9"
    assert request["extra_input"]["media"] == [{"type": "reference_image", "url": "oss://temp/frame.png"}]
    wait.assert_called_once_with(created, api_key="test-key", wait_timeout=GENERATION_TIMEOUT_SECONDS, base_address="https://dashscope.aliyuncs.com/api/v1")


def test_qwen_media_policy_uses_supported_upload_model() -> None:
    assert qwen_media_policy_model("wan2.5-i2v") == "wan2.6-i2v"
    assert qwen_media_policy_model("wan2.7-i2v") == "wan2.6-i2v"
    assert qwen_media_policy_model("wan2.7-r2v") == "wan2.6-r2v"
    assert qwen_media_policy_model("wan2.7-t2v") == "wan2.7-t2v"


def test_video_options_follow_model_capabilities() -> None:
    capabilities = {
        "qualities": ["480p", "720p"],
        "fps": [],
        "aspectRatios": ["16:9", "adaptive"],
        "promptExtend": True,
        "minDuration": 3,
        "maxDuration": 10,
    }
    options = resolve_video_options({"quality": "720p", "aspectRatio": "adaptive", "duration": 3, "promptExtend": True}, capabilities)
    assert options == (
        "720p", "adaptive", None, 3, True
    )
    quality, ratio, fps, duration, _ = options
    payload = build_doubao_payload(
        "doubao-seedance-2.0", "A camera move", resolve_video_settings("doubao", ratio, quality), quality, fps, duration
    )
    assert "fps" not in payload
    assert_raises("between 3 and 10", lambda: resolve_video_options({"duration": 11}, capabilities))
    assert_raises("does not support fps", lambda: resolve_video_options({"fps": 24}, capabilities))


def test_saved_video_defaults_drop_options_unsupported_by_a_new_model() -> None:
    capabilities = {
        "qualities": ["720p"],
        "fps": [],
        "aspectRatios": [],
        "promptExtend": False,
        "minDuration": 3,
        "maxDuration": 5,
    }
    saved = {
        "quality": "1080p",
        "aspectRatio": "9:16",
        "fps": 30,
        "duration": 10,
        "promptExtend": True,
    }

    assert supported_video_defaults(saved, capabilities) == {}
    assert resolve_video_options(supported_video_defaults(saved, capabilities), capabilities) == ("720p", None, None, 3, False)


def test_video_media_capabilities_are_enforced() -> None:
    capabilities = {
        "referenceImages": True,
        "referenceImagesRequired": True,
        "maxReferenceImages": 1,
        "referenceVideo": False,
        "maxReferenceVideos": 0,
        "referenceVideosRequired": False,
        "referenceAudio": False,
        "maxReferenceAudios": 0,
        "referenceAudiosRequired": False,
    }
    assert_raises("requires a reference image", lambda: validate_video_inputs(capabilities, [], None, None))
    assert_raises("at most 1", lambda: validate_video_inputs(capabilities, [REFERENCE, REFERENCE], None, None))
    validate_video_inputs(capabilities, [REFERENCE], None, None)


def test_qwen_native_url_detection_keeps_relays_configurable() -> None:
    assert is_native_qwen_video_url("https://dashscope.aliyuncs.com/api/v1")
    assert is_native_qwen_video_url("https://ws-123.cn-beijing.maas.aliyuncs.com/api/v1")
    assert is_native_qwen_video_url("https://dashscope-intl.aliyuncs.com/api/v1")
    assert not is_native_qwen_video_url("https://relay.example.com/api/v1")


def test_qwen_happywan_prime_uses_wan3_omni_contract_and_audio_switch() -> None:
    response = SimpleNamespace(json=lambda: {"output": {"task_id": "hw-1"}}, raise_for_status=lambda: None)
    task = SimpleNamespace(json=lambda: {"output": {"task_status": "SUCCEEDED", "video_url": "https://video.test/hw.mp4"}}, raise_for_status=lambda: None)
    video = SimpleNamespace(content=b"hw-mp4", raise_for_status=lambda: None)
    client = AsyncMock()
    client.post.return_value = response
    client.get.side_effect = [task, video]
    context = AsyncMock()
    context.__aenter__.return_value = client
    with patch("app.services.video_service.httpx.AsyncClient", return_value=context), patch("app.services.video_service.asyncio.sleep", new=AsyncMock()):
        result = asyncio.run(
            _generate_qwen_video(
                "test-key",
                "happywan-prime",
                "图1 walks with 视频1 motion and 音频1 sound",
                "1080p",
                30,
                True,
                [REFERENCE],
                [{"url": "https://cdn.example.com/ref.mp4"}],
                [{"url": "https://cdn.example.com/ref.mp3"}],
                "https://relay.example.com/api/v1",
                "adaptive",
                output_audio=True,
                first_frame=REFERENCE,
                last_frame=REFERENCE,
            )
        )

    assert result.data == b"hw-mp4"
    body = client.post.call_args.kwargs["json"]
    assert body["model"] == "happywan-prime"
    assert body["parameters"] == {
        "duration": 30,
        "prompt_extend": True,
        "watermark": False,
        "resolution": "1080P",
        "ratio": "adaptive",
        "audio": True,
    }
    assert [item["type"] for item in body["input"]["media"]] == [
        "first_frame",
        "last_frame",
        "reference_image",
        "reference_video",
        "reference_audio",
    ]


def test_grok_video_base_url_normalizes_only_the_official_host() -> None:
    assert grok_video_base_url("") == "https://api.x.ai/v1"
    assert grok_video_base_url("https://api.x.ai") == "https://api.x.ai/v1"
    assert grok_video_base_url("https://api.x.ai/v1/") == "https://api.x.ai/v1"
    assert grok_video_base_url("https://relay.example.com/v1") == "https://relay.example.com/v1"


def test_grok_video_submits_xai_task_and_downloads_result() -> None:
    created = SimpleNamespace(json=lambda: {"request_id": "req-1"}, raise_for_status=lambda: None)
    done = SimpleNamespace(json=lambda: {"status": "done", "video": {"url": "https://vidgen.x.ai/result.mp4"}}, raise_for_status=lambda: None)
    video = SimpleNamespace(content=b"mp4", raise_for_status=lambda: None)
    client = AsyncMock()
    client.post.return_value = created
    client.get.side_effect = [done, video]
    context = AsyncMock()
    context.__aenter__.return_value = client
    with patch("app.services.video_service.httpx.AsyncClient", return_value=context), patch("app.services.video_service.asyncio.sleep", new=AsyncMock()):
        result = asyncio.run(
            _generate_grok_video(
                "test-key", "grok-imagine-video-1.5", "camera move", VideoSettings("1080p", "16:9"), "1080p", 8,
                [REFERENCE], "", True, REFERENCE, None,
            )
        )

    assert result.data == b"mp4"
    assert client.post.call_args.args[0] == "https://api.x.ai/v1/videos/generations"
    assert client.post.call_args.kwargs["headers"] == {"Authorization": "Bearer test-key"}
    request = client.post.call_args.kwargs["json"]
    assert (request["model"], request["duration"], request["aspect_ratio"], request["resolution"]) == ("grok-imagine-video-1.5", 8, "16:9", "1080p")
    assert request["generate_audio"] is True
    assert request["image"].startswith("data:image/png;base64,")
    assert request["reference_images"] == [request["image"]]
    assert "last_frame" not in request and "fps" not in request
    assert client.get.call_args_list[0].args[0] == "https://api.x.ai/v1/videos/req-1"
    assert client.get.call_args_list[1].args[0] == "https://vidgen.x.ai/result.mp4"


def test_grok_video_reports_provider_failure_and_keeps_relay_base() -> None:
    created = SimpleNamespace(json=lambda: {"request_id": "req-2"}, raise_for_status=lambda: None)
    failed = SimpleNamespace(
        json=lambda: {"status": "failed", "error": {"code": "invalid_argument", "message": "prompt rejected"}},
        raise_for_status=lambda: None,
    )
    client = AsyncMock()
    client.post.return_value = created
    client.get.side_effect = [failed]
    context = AsyncMock()
    context.__aenter__.return_value = client
    with patch("app.services.video_service.httpx.AsyncClient", return_value=context), patch("app.services.video_service.asyncio.sleep", new=AsyncMock()):
        try:
            asyncio.run(_generate_grok_video("test-key", "grok-imagine-video", "camera move", None, None, 5, [], "https://relay.example.com/v1", None))
        except ValueError as exc:
            assert "prompt rejected" in str(exc)
        else:
            raise AssertionError("a failed xAI task must surface the provider message")

    # Relays keep their own base; optional fields stay out of the body when the caller has no value.
    assert client.post.call_args.args[0] == "https://relay.example.com/v1/videos/generations"
    assert client.post.call_args.kwargs["json"] == {"model": "grok-imagine-video", "prompt": "camera move", "duration": 5}


def test_sand_magi2_native_v2_uploads_assets_and_polls_result() -> None:
    assert sand_video_origin("") == "https://api.sand.ai"
    assert sand_video_origin("https://api.sand.ai/v2") == "https://api.sand.ai"
    assert sand_video_origin("https://api.sand.ai/compatible/ark/api/v3/") == "https://api.sand.ai"

    uploaded_img = SimpleNamespace(text='{"id": 9007199254740993}', json=lambda: {"id": 9007199254740993}, raise_for_status=lambda: None)
    created = SimpleNamespace(json=lambda: {"id": "gen-42"}, raise_for_status=lambda: None)
    queued = SimpleNamespace(json=lambda: {"id": "gen-42", "status": "processing"}, raise_for_status=lambda: None)
    succeeded = SimpleNamespace(
        json=lambda: {"id": "gen-42", "status": "succeeded", "output": {"videoUrl": "https://files.sand.ai/out.mp4"}},
        raise_for_status=lambda: None,
    )
    video = SimpleNamespace(content=b"magi-mp4", raise_for_status=lambda: None)
    client = AsyncMock()
    client.post.side_effect = [uploaded_img, created]
    client.get.side_effect = [queued, succeeded, video]
    context = AsyncMock()
    context.__aenter__.return_value = client
    with patch("app.services.video_service.httpx.AsyncClient", return_value=context), patch("app.services.video_service.asyncio.sleep", new=AsyncMock()):
        result = asyncio.run(
            _generate_sand_video(
                "sand-key",
                "magi-2",
                "@Image1 walks forward",
                VideoSettings("1080p", "16:9"),
                "1080p",
                6,
                True,
                [REFERENCE],
                [{"url": "https://cdn.example.com/ref.mp4"}],
                [],
                "",
                True,
                None,
                None,
            )
        )

    assert result.data == b"magi-mp4"
    assert client.post.call_args_list[0].args[0] == "https://api.sand.ai/v1/assets"
    assert client.post.call_args_list[1].args[0] == "https://api.sand.ai/v2/generations"
    payload = client.post.call_args_list[1].kwargs["json"]
    assert payload == {
        "model": "magi-2",
        "parts": [
            {"type": "text", "text": "@Image1 walks forward"},
            {"type": "reference_image", "image": {"assetId": "9007199254740993"}},
            {"type": "reference_video", "video": {"url": "https://cdn.example.com/ref.mp4"}},
        ],
        "duration": 6,
        "aspectRatio": "16:9",
        "resolution": "1080p",
        "generateAudio": True,
        "enhancePrompt": True,
    }
    assert client.get.call_args_list[0].args[0] == "https://api.sand.ai/v2/generations/gen-42"
    # External CDN downloads must not leak the Sand API Bearer header.
    assert client.get.call_args_list[2].kwargs["headers"] == {}


def test_sand_magi2_frames_use_ark_compatible_endpoint_without_watermark() -> None:
    first_upload = SimpleNamespace(text='{"id": 101}', json=lambda: {"id": 101}, raise_for_status=lambda: None)
    last_upload = SimpleNamespace(text='{"id": 102}', json=lambda: {"id": 102}, raise_for_status=lambda: None)
    created = SimpleNamespace(json=lambda: {"id": "ark-99"}, raise_for_status=lambda: None)
    succeeded = SimpleNamespace(
        json=lambda: {"id": "ark-99", "status": "succeeded", "content": {"video_url": "https://files.sand.ai/ark.mp4"}},
        raise_for_status=lambda: None,
    )
    video = SimpleNamespace(content=b"ark-mp4", raise_for_status=lambda: None)
    client = AsyncMock()
    client.post.side_effect = [first_upload, last_upload, created]
    client.get.side_effect = [succeeded, video]
    context = AsyncMock()
    context.__aenter__.return_value = client
    with patch("app.services.video_service.httpx.AsyncClient", return_value=context), patch("app.services.video_service.asyncio.sleep", new=AsyncMock()):
        result = asyncio.run(
            _generate_sand_video(
                "sand-key",
                "magi-2",
                "smooth camera push",
                VideoSettings("1080p", "9:16"),
                "1080p",
                5,
                False,
                [],
                [],
                [],
                "https://api.sand.ai",
                False,
                REFERENCE,
                REFERENCE,
            )
        )

    assert result.data == b"ark-mp4"
    assert client.post.call_args_list[2].args[0] == "https://api.sand.ai/compatible/ark/api/v3/contents/generations/tasks"
    payload = client.post.call_args_list[2].kwargs["json"]
    assert "watermark" not in payload
    assert payload == {
        "model": "magi-2",
        "content": [
            {"type": "text", "text": "smooth camera push"},
            {"type": "image_url", "role": "first_frame", "image_url": {"url": "asset://101"}},
            {"type": "image_url", "role": "last_frame", "image_url": {"url": "asset://102"}},
        ],
        "duration": 5,
        "ratio": "9:16",
        "resolution": "1080p",
        "generate_audio": False,
    }

    assert_raises(
        "requires a first frame when a last frame is set",
        lambda: asyncio.run(
            _generate_sand_video("k", "magi-2", "p", VideoSettings("1080p", "16:9"), "1080p", 5, False, [], [], [], "", None, None, REFERENCE)
        ),
    )
    assert_raises(
        "does not mix start/end frames with general",
        lambda: asyncio.run(
            _generate_sand_video("k", "magi-2", "p", VideoSettings("1080p", "16:9"), "1080p", 5, False, [REFERENCE], [], [], "", None, REFERENCE, None)
        ),
    )


def _render_scene_video(options: dict, media: list[dict], max_images: int = 1, *, style_prompt: str = ""):
    """Drive one scene render with the providers stubbed, and hand back the request made."""
    config = {
        "provider": "qwen", "apiKey": "secret", "model": "wan2.7-i2v", "baseUrl": "https://relay.example.com/api/v1",
        "videoCapabilities": {
            "referenceImages": True,
            "maxReferenceImages": max_images,
            "referenceImagesRequired": True,
            "referenceAudio": True,
            "aspectRatios": ["adaptive", "16:9"],
        },
    }
    scene = {"id": "scene-1", "order_num": 1, "visual_prompt": "camera move", "image_path": "frame.png", "characters": []}
    scene["style_prompt"] = style_prompt
    if options.get("explicitVideoReferences") or options.get("explicitReferences"):
        scene["explicitVideoReferences"] = True
        scene["referenceImagePaths"] = list(options.get("referenceImagePaths") or ["frame.png"])
    generate = AsyncMock(return_value=VideoResult(b"mp4"))
    media_by_path = {"frame.png": media[0]}
    if len(media) > 1: media_by_path.update({"props/p.png": media[1], "voices/voices.mp3": media[1], "voices/p/voices.mp3": media[1]})
    if len(media) > 2: media_by_path["videos/v.mp4"] = media[2]
    if len(media) > 3: media_by_path["voices/a.mp3"] = media[3]
    with (
        patch("app.services.generation_service._stored_media", side_effect=lambda path: media_by_path[path]),
        patch("app.services.generation_service.generate_video", new=generate),
        patch("app.services.generation_service.db", return_value=MagicMock()),
        patch("app.services.generation_service.require_model_balance"),
        patch("app.services.generation_service.record_usage"),
        patch("app.services.generation_service.store_artifact", return_value="projects/p/scene-1.mp4"),
        patch("app.services.generation_service.signed_url_for_stored", return_value="/api/files/video"),
        patch("app.services.generation_service.update_scene_row"),
        patch("app.services.generation_service.scene_event", new=AsyncMock()),
    ):
        succeeded = asyncio.run(_generate_scene_video("p", scene, config, 1, options))
    return succeeded, generate.call_args.kwargs


def test_storyboard_video_passes_scene_media_and_capabilities() -> None:
    image = {"name": "frame.png", "data": "data:image/png;base64,aW1hZ2U="}
    voices = {"name": "voices.mp3", "data": "data:audio/mpeg;base64,YXVkaW8="}

    succeeded, request = _render_scene_video(
        {"quality": "720p", "aspectRatio": None, "fps": None, "duration": 5, "promptExtend": True,
         "voiceSheetPath": "voices/p/voices.mp3", "explicitVideoReferences": True},
        [image, voices],
    )

    assert succeeded
    assert request["references"] == [image]
    assert request["reference_audios"] == [voices]
    assert request["quality"] == "720p"
    assert request["prompt_extend"] is True


def test_a_render_without_audio_sends_none() -> None:
    image = {"name": "frame.png", "data": "data:image/png;base64,aW1hZ2U="}

    succeeded, request = _render_scene_video(
        {"quality": "720p", "aspectRatio": None, "fps": None, "duration": 5, "promptExtend": False,
         "voiceSheetPath": None, "explicitVideoReferences": True},
        [image],
    )

    assert succeeded
    assert request["reference_audios"] == []


def test_selected_video_references_replace_automatic_character_media() -> None:
    frame = {"name": "frame.png", "data": "data:image/png;base64,ZnJhbWU="}
    image = {"name": "prop.png", "data": "data:image/png;base64,cHJvcA=="}
    video = {"name": "clip.mp4", "data": "data:video/mp4;base64,dmlkZW8="}
    audio = {"name": "voice.mp3", "data": "data:audio/mpeg;base64,YXVkaW8="}

    succeeded, request = _render_scene_video(
        {
            "quality": "720p", "aspectRatio": None, "fps": None, "duration": 5, "promptExtend": False,
            "voiceSheetPath": None, "explicitReferences": True,
            "referenceImagePaths": ["props/p.png"], "referenceVideoPaths": ["videos/v.mp4"],
            "referenceAudioPaths": ["voices/a.mp3"],
        },
        [frame, image, video, audio],
        max_images=2,
    )

    assert succeeded
    assert request["references"] == [image]
    assert request["reference_videos"] == [video]
    assert request["reference_audios"] == [audio]


if __name__ == "__main__":
    test_aspect_ratio_mapping_and_provider_limits()
    test_doubao_payload_with_and_without_reference()
    test_gemini_video_base_url_does_not_duplicate_api_version()
    test_qwen_video_uses_additional_reference_images_and_async_task()
    test_qwen_video_model_matches_input_type()
    test_qwen_native_video_uploads_media_to_temporary_oss()
    test_qwen_media_policy_uses_supported_upload_model()
    test_video_options_follow_model_capabilities()
    test_saved_video_defaults_drop_options_unsupported_by_a_new_model()
    test_video_media_capabilities_are_enforced()
    test_qwen_native_url_detection_keeps_relays_configurable()
    test_qwen_happywan_prime_uses_wan3_omni_contract_and_audio_switch()
    test_grok_video_base_url_normalizes_only_the_official_host()
    test_grok_video_submits_xai_task_and_downloads_result()
    test_grok_video_reports_provider_failure_and_keeps_relay_base()
    test_sand_magi2_native_v2_uploads_assets_and_polls_result()
    test_sand_magi2_frames_use_ark_compatible_endpoint_without_watermark()
    test_storyboard_video_passes_scene_media_and_capabilities()
    test_a_render_without_audio_sends_none()
    test_selected_video_references_replace_automatic_character_media()
