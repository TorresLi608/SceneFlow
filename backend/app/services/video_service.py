from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
import json
from pathlib import Path
import re
import tempfile
import time
from typing import Any
from urllib.parse import quote, urljoin, urlparse

import httpx
from dashscope.aigc.video_synthesis import VideoSynthesis
from dashscope.utils.oss_utils import OssUtils

from app.llms.router import VIDEO_API_PROTOCOLS, _resolve_relay_image_url, is_native_dashscope_host
from app.services.config_service import is_omni_12_video_model, is_omni_video_model, normalize_provider


DOUBAO_VIDEO_BASE_URL = "https://ark.cn-beijing.volces.com/api/v3"
GEMINI_VIDEO_BASE_URL = "https://generativelanguage.googleapis.com"
QWEN_VIDEO_BASE_URL = "https://dashscope.aliyuncs.com/api/v1"
GROK_VIDEO_BASE_URL = "https://api.x.ai/v1"
SAND_VIDEO_BASE_URL = "https://api.sand.ai"
SAND_POLL_INTERVAL_SECONDS = 10
SAND_MAX_AUDIO_BYTES = 15 * 1024 * 1024
DATA_URL_RE = re.compile(r"^data:([^;,]+);base64,(.+)$", re.DOTALL)
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_MEDIA_BYTES = 50 * 1024 * 1024
POLL_INTERVAL_SECONDS = 5
GENERATION_TIMEOUT_SECONDS = 15 * 60


@dataclass(frozen=True)
class VideoSettings:
    resolution: str
    ratio: str


@dataclass(frozen=True)
class VideoResult:
    data: bytes
    format: str = "mp4"


VIDEO_SETTINGS = {
    "1280x720": VideoSettings("720p", "16:9"),
    "720x1280": VideoSettings("720p", "9:16"),
    "1024x1024": VideoSettings("720p", "1:1"),
    "1920x1080": VideoSettings("1080p", "16:9"),
}
QWEN_VIDEO_QUALITIES = {"480p", "720p", "1080p"}
# xAI documents this ratio set; `adaptive` and the 5:2-style extras the API also lists are
# deliberately not offered, because the editor and the standalone panel only speak these.
GROK_VIDEO_ASPECT_RATIOS = {"21:9", "16:9", "4:3", "1:1", "3:4", "9:16"}


def parse_media(value: dict[str, Any], allowed: set[str], maximum: int) -> tuple[bytes, str, str]:
    match = DATA_URL_RE.match(str(value.get("data") or ""))
    if not match:
        raise ValueError("media must be a base64 data URL")
    mime_type, encoded = match.groups()
    if mime_type not in allowed:
        raise ValueError(f"unsupported media type: {mime_type}")
    try:
        data = base64.b64decode(encoded, validate=True)
    except Exception as exc:
        raise ValueError("invalid reference image data") from exc
    if not data or len(data) > maximum:
        raise ValueError(f"media must be 1 byte to {maximum // (1024 * 1024)}MB")
    return data, "image/jpeg" if mime_type in {"image/jpeg", "image/jpg"} else mime_type, Path(str(value.get("name") or "media")).name


def parse_reference(value: dict[str, Any]) -> tuple[bytes, str]:
    data, mime_type, _ = parse_media(value, {"image/png", "image/jpeg", "image/jpg", "image/webp"}, MAX_IMAGE_BYTES)
    return data, mime_type


def external_media_url(value: dict[str, Any]) -> str | None:
    url = str(value.get("url") or "").strip()
    if not url:
        return None
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.username or parsed.password:
        raise ValueError("media URL must be a valid http(s) URL")
    return url


def media_data_url(value: dict[str, Any], kind: str) -> str:
    url = external_media_url(value)
    if url:
        return url
    if kind == "image":
        data, mime_type = parse_reference(value)
    elif kind == "video":
        data, mime_type, _ = parse_media(value, {"video/mp4", "video/quicktime", "video/webm"}, MAX_MEDIA_BYTES)
    else:
        data, mime_type, _ = parse_media(value, {"audio/mpeg", "audio/wav", "audio/x-wav", "audio/mp4"}, MAX_MEDIA_BYTES)
    return f"data:{mime_type};base64,{base64.b64encode(data).decode('ascii')}"


def validate_video_inputs(
    capabilities: dict[str, Any],
    references: list[dict[str, Any]],
    reference_videos: list[dict[str, Any]],
    reference_audios: list[dict[str, Any]],
) -> None:
    references = references or []
    reference_videos = reference_videos or []
    reference_audios = reference_audios or []
    validate_video_reference_counts(capabilities, len(references), len(reference_videos), len(reference_audios))
    for reference in references:
        media_data_url(reference, "image")
    for reference_video in reference_videos:
        media_data_url(reference_video, "video")
    for reference_audio in reference_audios:
        media_data_url(reference_audio, "audio")


def validate_video_reference_counts(
    capabilities: dict[str, Any],
    image_count: int,
    video_count: int,
    audio_count: int,
) -> None:
    maximum = capabilities["maxReferenceImages"] if capabilities.get("referenceImages", capabilities["maxReferenceImages"] > 0) else 0
    if capabilities["referenceImagesRequired"] and not image_count:
        raise ValueError("selected model requires a reference image")
    if image_count > maximum:
        raise ValueError(f"selected model accepts at most {maximum} reference images")
    if video_count and not capabilities["referenceVideo"]:
        raise ValueError("selected model does not support a reference video")
    if capabilities["referenceVideosRequired"] and not video_count:
        raise ValueError("selected model requires a reference video")
    if video_count > capabilities["maxReferenceVideos"]:
        raise ValueError(f"selected model accepts at most {capabilities['maxReferenceVideos']} reference videos")
    if audio_count and not capabilities["referenceAudio"]:
        raise ValueError("selected model does not support reference audio")
    if capabilities["referenceAudiosRequired"] and not audio_count:
        raise ValueError("selected model requires reference audio")
    if audio_count > capabilities["maxReferenceAudios"]:
        raise ValueError(f"selected model accepts at most {capabilities['maxReferenceAudios']} reference audios")


def resolve_video_settings(provider: str, aspect_ratio: str, quality: str | None = None) -> VideoSettings:
    provider = normalize_provider(provider)
    if provider == "grok":
        # xAI takes the ratio and resolution directly and has no `adaptive`; anything else
        # is a config error rather than something to silently rewrite.
        settings = VIDEO_SETTINGS.get(aspect_ratio)
        if settings is None and aspect_ratio in GROK_VIDEO_ASPECT_RATIOS:
            settings = VideoSettings(quality or "720p", aspect_ratio)
        if settings is None:
            raise ValueError("unsupported video aspect ratio")
        return settings
    if provider == "sand":
        settings = VIDEO_SETTINGS.get(aspect_ratio)
        if settings is None and aspect_ratio in GROK_VIDEO_ASPECT_RATIOS:
            settings = VideoSettings(quality or "1080p", aspect_ratio)
        if settings is None:
            raise ValueError("unsupported video aspect ratio")
        return settings
    if provider not in {"doubao", "gemini"}:
        raise ValueError("aspect ratio is only supported for Doubao, Gemini, Grok, and Sand AI")
    settings = VIDEO_SETTINGS.get(aspect_ratio)
    if settings is None and aspect_ratio in {"21:9", "16:9", "4:3", "1:1", "3:4", "9:16", "adaptive"}:
        settings = VideoSettings(quality or "720p", aspect_ratio)
    if not settings:
        raise ValueError("unsupported video aspect ratio")
    if provider == "gemini" and settings.ratio == "1:1":
        raise ValueError("Gemini video models do not support 1:1 output")
    return settings


def resolve_qwen_video_quality(quality: str) -> str:
    normalized = quality.strip().lower()
    if normalized not in QWEN_VIDEO_QUALITIES | {"2k", "4k"}:
        raise ValueError("Qwen video quality must be 480p, 720p, 1080p, 2K, or 4K")
    return normalized


def qwen_video_family(model: str) -> str:
    """Which DashScope media contract a Qwen video model speaks.

    Kept as a family rather than a per-model table because the wire contract changed
    between generations, not between revisions: Wan 3.0 and HappyWan (`happywan*`) renamed
    the driving track to `reference_audio` and added the `audio` output switch, Wan 2.7
    takes a timbre to imitate under `reference_voice`, and anything older still speaks
    `driving_audio`.
    """
    normalized = model.strip().lower()
    if normalized.startswith(("wan3.0", "happywan")):
        return "wan3"
    if normalized == "wan2.7" or normalized.startswith("wan2.7-r2v"):
        return "wan27"
    return "legacy"


def qwen_media_types(model: str) -> tuple[str, str]:
    """The `(video, audio)` media type names this model's generation expects."""
    family = qwen_video_family(model)
    if family == "wan3":
        return "reference_video", "reference_audio"
    if family == "wan27":
        return "reference_video", "reference_voice"
    return "video", "driving_audio"


def validate_qwen_video_input(model: str, references: list[dict[str, Any]], reference_videos: list[dict[str, Any]]) -> None:
    normalized = model.strip().lower()
    family = qwen_video_family(model)
    # Wan 2.7-r2v and the whole Wan 3.0 line take references by name rather than by an
    # `-i2v`-style suffix, so the suffix sniffing below only decides for older models.
    accepts_images = family in {"wan3", "wan27"} or any(part in normalized for part in ("-i2v", "-r2v", "videoedit"))
    accepts_videos = family in {"wan3", "wan27"} or "videoedit" in normalized
    if "-i2v" in normalized and not references:
        raise ValueError(f"Qwen image-to-video model {model} requires a reference image")
    if references and not accepts_images:
        raise ValueError(f"Qwen text-to-video model {model} does not accept a reference image; use wan2.7-i2v")
    if reference_videos and not accepts_videos:
        raise ValueError(f"Qwen model {model} does not accept a reference video")


def resolve_video_options(payload: dict[str, Any], capabilities: dict[str, Any]) -> tuple[str | None, str | None, int | None, int, bool]:
    raw_duration = payload.get("duration", capabilities["minDuration"])
    duration = int(raw_duration)
    if isinstance(raw_duration, bool) or str(duration) != str(raw_duration):
        raise ValueError("duration must be an integer")
    if not capabilities["minDuration"] <= duration <= capabilities["maxDuration"]:
        raise ValueError(f"duration must be between {capabilities['minDuration']} and {capabilities['maxDuration']} seconds")

    def selected(name: str, allowed: list[Any]) -> Any:
        value = payload.get(name)
        if not allowed:
            if value is not None:
                raise ValueError(f"selected model does not support {name}")
            return None
        value = allowed[0] if value is None else value
        if value not in allowed:
            raise ValueError(f"selected model does not support {name}={value}")
        return value

    quality = selected("quality", capabilities["qualities"])
    aspect_ratio = selected("aspectRatio", capabilities["aspectRatios"])
    fps_value = payload.get("fps")
    fps = capabilities["fps"][0] if capabilities["fps"] else None
    if fps_value is not None:
        fps = int(fps_value)
        if fps not in capabilities["fps"]:
            raise ValueError(f"selected model does not support fps={fps}")
    prompt_extend = payload.get("promptExtend", False)
    if not isinstance(prompt_extend, bool):
        raise ValueError("promptExtend must be boolean")
    if prompt_extend and not capabilities["promptExtend"]:
        raise ValueError("selected model does not support promptExtend")
    return quality, aspect_ratio, fps, duration, prompt_extend


def supported_video_defaults(payload: dict[str, Any], capabilities: dict[str, Any]) -> dict[str, Any]:
    """Drop saved project defaults that the currently selected model cannot accept."""
    defaults = {
        name: payload[name]
        for name, capability in (("quality", "qualities"), ("aspectRatio", "aspectRatios"), ("fps", "fps"))
        if payload.get(name) in capabilities[capability]
    }
    duration = payload.get("duration")
    if isinstance(duration, int) and not isinstance(duration, bool) and capabilities["minDuration"] <= duration <= capabilities["maxDuration"]:
        defaults["duration"] = duration
    if payload.get("promptExtend") and capabilities["promptExtend"]:
        defaults["promptExtend"] = True
    return defaults


def build_doubao_payload(
    model: str,
    prompt: str,
    settings: VideoSettings | None,
    quality: str | None,
    fps: int | None,
    duration: int,
    reference: dict[str, Any] | None = None,
    output_audio: bool | None = None,
    additional_references: list[dict[str, Any]] | None = None,
    reference_videos: list[dict[str, Any]] | None = None,
    reference_audios: list[dict[str, Any]] | None = None,
    first_frame: dict[str, Any] | None = None,
    last_frame: dict[str, Any] | None = None,
) -> dict[str, Any]:
    content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
    images = ([reference] if reference else []) + (additional_references or [])
    for image in images:
        content.append(
            {
                "type": "image_url",
                "image_url": {"url": media_data_url(image, "image")},
                "role": "reference_image",
            }
        )
    if first_frame:
        content.append({"type": "image_url", "image_url": {"url": media_data_url(first_frame, "image")}, "role": "first_frame"})
    if last_frame:
        content.append({"type": "image_url", "image_url": {"url": media_data_url(last_frame, "image")}, "role": "last_frame"})
    for video in reference_videos or []:
        content.append({"type": "video_url", "video_url": {"url": media_data_url(video, "video")}, "role": "reference_video"})
    for audio in reference_audios or []:
        content.append({"type": "audio_url", "audio_url": {"url": media_data_url(audio, "audio")}, "role": "reference_audio"})
    payload: dict[str, Any] = {
        "model": model,
        "content": content,
        "duration": duration,
        "watermark": False,
    }
    # Omitted rather than defaulted: a caller with no audio switch (the standalone video
    # page) must keep getting the provider's own default, not a silent opt-in to a
    # costlier render.
    if output_audio is not None:
        payload["generate_audio"] = output_audio
    if settings:
        payload["ratio"] = settings.ratio
    if quality or settings:
        payload["resolution"] = quality or settings.resolution
    if fps is not None:
        payload["fps"] = fps
    return payload


def _provider_error(payload: Any) -> str:
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict):
            return str(error.get("message") or error.get("code") or error)
        return str(error or payload.get("message") or payload)
    return str(payload)


def _response_payload(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return response.text or f"HTTP {response.status_code}"


def gemini_video_base_url(base_url: str = "") -> str:
    return (base_url or GEMINI_VIDEO_BASE_URL).strip().rstrip("/").removesuffix("/openai").removesuffix("/v1beta")


def is_native_gemini_video_url(base_url: str = "") -> bool:
    base = (base_url or GEMINI_VIDEO_BASE_URL).strip().rstrip("/")
    # Explicit /v1beta also lets a relay opt into the native Gemini protocol.
    return (urlparse(base).hostname or "").lower() == "generativelanguage.googleapis.com" or base.endswith(("/v1beta", "/v1beta/openai"))


async def _generate_relay_video(
    api_key: str,
    model: str,
    prompt: str,
    settings: VideoSettings | None,
    quality: str | None,
    duration: int,
    reference: dict[str, Any] | None,
    base_url: str,
    provider_label: str = "Gemini",
    *,
    references: list[dict[str, Any]] | None = None,
    reference_videos: list[dict[str, Any]] | None = None,
    first_frame: dict[str, Any] | None = None,
    last_frame: dict[str, Any] | None = None,
) -> VideoResult:
    """Sub API / New API video tasks, including the older unified task route."""
    base = base_url.strip().rstrip("/")
    if not urlparse(base).path.rstrip("/"):
        base += "/v1"
    headers = {"Authorization": f"Bearer {api_key.strip()}"}
    metadata: dict[str, Any] = {}
    if quality:
        metadata["resolution"] = quality.lower()
    if settings:
        metadata["aspectRatio"] = settings.ratio
    payload: dict[str, Any] = {
        "model": model, "prompt": prompt, "seconds": str(duration),
        "duration": duration, "metadata": metadata,
    }
    if quality:
        payload["resolution"] = quality.lower()
    if settings:
        height = {"480p": 480, "720p": 720, "1080p": 1080, "4k": 2160}.get((quality or settings.resolution).lower())
        if height:
            width = height * 16 // 9
            payload["size"] = f"{height}x{width}" if settings.ratio == "9:16" else f"{width}x{height}"
    all_images: list[dict[str, Any]] = []
    if first_frame:
        all_images.append(first_frame)
    if references:
        all_images.extend(references)
    elif reference and not first_frame:
        all_images.append(reference)
    if last_frame:
        all_images.append(last_frame)
    async with httpx.AsyncClient(timeout=GENERATION_TIMEOUT_SECONDS, follow_redirects=True) as client:
        encoded_images: list[str] = []
        for item in all_images:
            url = external_media_url(item)
            if url:
                image_response = await client.get(url)
                image_response.raise_for_status()
                item = {"data": "data:" + image_response.headers.get("content-type", "image/jpeg").split(";", 1)[0] + ";base64," + base64.b64encode(image_response.content).decode("ascii")}
            data, mime_type = parse_reference(item)
            encoded_images.append(f"data:{mime_type};base64,{base64.b64encode(data).decode('ascii')}")
        if encoded_images:
            # New API consumes `images`; compatible gateways also accept `image` / `input_reference`.
            payload["images"] = encoded_images
            payload["image"] = encoded_images[0]
            payload["input_reference"] = encoded_images[0]
        if reference_videos:
            payload["videos"] = [media_data_url(video, "video") for video in reference_videos]

        endpoint = f"{base}/videos"
        response = await client.post(endpoint, headers=headers, json=payload)
        # Only a missing route permits resubmission. Never retry an accepted task or
        # provider failure: doing so could create a second billable generation.
        if response.status_code in {404, 405}:
            endpoint = f"{base}/video/generations"
            response = await client.post(endpoint, headers=headers, json=payload)
        response.raise_for_status()

        def task_body(response: httpx.Response) -> dict[str, Any]:
            body = response.json()
            if not isinstance(body, dict):
                raise ValueError(f"{provider_label} relay returned an invalid video task")
            if isinstance(body.get("data"), dict):
                body = body["data"]
            return body

        task = task_body(response)
        task_id = str(task.get("task_id") or task.get("id") or "").strip()
        if not task_id:
            raise ValueError(f"{provider_label} relay task creation returned no task id")
        deadline = time.monotonic() + GENERATION_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            status = str(task.get("status") or "").lower()
            if status in {"completed", "succeeded", "success"}:
                video = task.get("video") or {}
                video_url = task.get("url") or task.get("video_url") or task.get("result_url") or (video.get("url") if isinstance(video, dict) else None)
                # OpenAI-format task responses expose the clip at /content instead.
                download_url = urljoin(base + "/", str(video_url)) if video_url else f"{base}/videos/{quote(task_id, safe='')}/content"
                # Keep the gateway token on its own origin; CDN URLs need no token.
                download_headers = headers if urlparse(download_url)[:2] == urlparse(base)[:2] else {}
                video_response = await client.get(download_url, headers=download_headers)
                video_response.raise_for_status()
                if not video_response.content:
                    raise ValueError(f"{provider_label} relay returned an empty video")
                return VideoResult(video_response.content)
            if status in {"failed", "failure", "error", "canceled", "cancelled", "expired"}:
                raise ValueError(f"{provider_label} relay video task {status}: {_provider_error(task.get('error') or task.get('fail_reason') or status)[:220]}")
            await asyncio.sleep(POLL_INTERVAL_SECONDS)
            response = await client.get(f"{endpoint}/{quote(task_id, safe='')}", headers=headers)
            response.raise_for_status()
            task = task_body(response)
        raise TimeoutError(f"{provider_label} relay video generation timed out")


def grok_video_base_url(base_url: str = "") -> str:
    """The xAI video base: normalize only the official host, keep relays untouched."""
    base = (base_url or GROK_VIDEO_BASE_URL).strip().rstrip("/")
    parsed = urlparse(base)
    if (parsed.hostname or "").lower() == "api.x.ai" and not parsed.path.rstrip("/").endswith("/v1"):
        return f"{base}/v1"
    return base


def sand_video_origin(base_url: str = "") -> str:
    """Normalize Sand AI's official base URL to its API root while preserving custom gateways."""
    base = (base_url or SAND_VIDEO_BASE_URL).strip().rstrip("/")
    for suffix in ("/compatible/ark/api/v3", "/v2/generations", "/v2", "/v1"):
        if base.endswith(suffix):
            base = base[: -len(suffix)].rstrip("/")
            break
    return base or SAND_VIDEO_BASE_URL


def is_native_qwen_video_url(base_url: str) -> bool:
    return is_native_dashscope_host(urlparse(base_url or QWEN_VIDEO_BASE_URL).hostname)


def qwen_media_policy_model(model: str) -> str:
    return {"wan2.5-i2v": "wan2.6-i2v", "wan2.7-i2v": "wan2.6-i2v", "wan2.7-r2v": "wan2.6-r2v"}.get(
        model.strip().lower(), model.strip()
    )


def _sdk_value(value: Any, *names: str) -> Any:
    for name in names:
        if isinstance(value, dict) and name in value:
            return value[name]
        result = getattr(value, name, None)
        if result is not None:
            return result
    return None


def _sdk_error(value: Any) -> str:
    return str(_sdk_value(value, "message", "code", "error") or value)


async def _generate_doubao_video_sdk(
    api_key: str,
    model: str,
    prompt: str,
    settings: VideoSettings | None,
    quality: str | None,
    fps: int | None,
    duration: int,
    reference: dict[str, Any] | None,
    base_url: str,
    output_audio: bool | None = None,
    additional_references: list[dict[str, Any]] | None = None,
    reference_videos: list[dict[str, Any]] | None = None,
    reference_audios: list[dict[str, Any]] | None = None,
    first_frame: dict[str, Any] | None = None,
    last_frame: dict[str, Any] | None = None,
) -> VideoResult:
    try:
        from volcenginesdkarkruntime import Ark
    except ImportError as exc:
        raise RuntimeError("volcengine-python-sdk[ark] is required for Doubao video generation") from exc

    payload = build_doubao_payload(
        model, prompt, settings, quality, fps, duration, reference, output_audio,
        additional_references, reference_videos, reference_audios, first_frame, last_frame,
    )
    # Ark's official task schema has no fps field; the model uses its service default.
    payload.pop("fps", None)
    client = Ark(api_key=api_key.strip(), base_url=(base_url or DOUBAO_VIDEO_BASE_URL).rstrip("/"))
    create = await asyncio.to_thread(client.content_generation.tasks.create, **payload)
    task_id = str(_sdk_value(create, "id", "task_id") or "").strip()
    if not task_id:
        raise ValueError(f"Doubao task creation returned no task id: {_sdk_error(create)[:180]}")

    deadline = time.monotonic() + GENERATION_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        await asyncio.sleep(POLL_INTERVAL_SECONDS)
        task = await asyncio.to_thread(client.content_generation.tasks.get, task_id=task_id)
        status = str(_sdk_value(task, "status", "task_status") or "").lower()
        if status in {"succeeded", "success", "completed"}:
            content = _sdk_value(task, "content") or {}
            video_url = str(_sdk_value(content, "video_url", "videoUrl", "url") or "").strip()
            if not video_url:
                raise ValueError("Doubao task succeeded without a video URL")
            async with httpx.AsyncClient(timeout=GENERATION_TIMEOUT_SECONDS, follow_redirects=True) as http:
                response = await http.get(video_url)
                response.raise_for_status()
                if not response.content:
                    raise ValueError("Doubao returned an empty video")
                return VideoResult(response.content)
        if status in {"failed", "expired", "canceled", "cancelled"}:
            raise ValueError(f"Doubao video task {status}: {_sdk_error(task)[:220]}")
    raise TimeoutError("Doubao video generation timed out")


async def _generate_doubao_video(
    api_key: str,
    model: str,
    prompt: str,
    settings: VideoSettings | None,
    quality: str | None,
    fps: int | None,
    duration: int,
    reference: dict[str, Any] | None,
    base_url: str,
    output_audio: bool | None = None,
    additional_references: list[dict[str, Any]] | None = None,
    reference_videos: list[dict[str, Any]] | None = None,
    reference_audios: list[dict[str, Any]] | None = None,
    first_frame: dict[str, Any] | None = None,
    last_frame: dict[str, Any] | None = None,
) -> VideoResult:
    return await _generate_doubao_video_sdk(
        api_key, model, prompt, settings, quality, fps, duration, reference, base_url, output_audio,
        additional_references, reference_videos, reference_audios, first_frame, last_frame,
    )


async def _generate_gemini_video(
    api_key: str,
    model: str,
    prompt: str,
    settings: VideoSettings | None,
    quality: str | None,
    fps: int | None,
    duration: int,
    reference: dict[str, Any] | None,
    base_url: str,
    *,
    force_native: bool = False,
) -> VideoResult:
    """Veo on Gemini Developer API (`v1beta` predictLongRunning + operations + file download).

    Uses direct REST instead of `google-genai`'s `models.generate_videos` because
    `google-genai` 3.x restricts that SDK helper to Vertex / Enterprise mode and
    rejects Gemini Developer API clients before any network request.
    """
    if not force_native and not is_native_gemini_video_url(base_url):
        return await _generate_relay_video(api_key, model, prompt, settings, quality, duration, reference, base_url)
    base = gemini_video_base_url(base_url) + "/v1beta"
    headers = {"x-goog-api-key": api_key.strip()}
    model_id = model.strip().removeprefix("models/")
    instance: dict[str, Any] = {"prompt": prompt}
    parameters: dict[str, Any] = {
        "sampleCount": 1,
        "durationSeconds": duration,
        # Gemini Developer API rejects fps even when it is 24. Older saved
        # configurations may still declare it; leave the provider default.
    }
    if settings:
        parameters["aspectRatio"] = settings.ratio
    resolution = quality or (settings.resolution if settings else None)
    if resolution:
        parameters["resolution"] = resolution

    try:
        async with asyncio.timeout(GENERATION_TIMEOUT_SECONDS), httpx.AsyncClient(
            timeout=GENERATION_TIMEOUT_SECONDS, follow_redirects=False
        ) as client:
            if reference:
                reference_url = external_media_url(reference)
                if reference_url:
                    image_response = await client.get(reference_url, follow_redirects=True)
                    image_response.raise_for_status()
                    data = image_response.content
                    mime_type = image_response.headers.get("content-type", "image/jpeg").split(";", 1)[0]
                    if mime_type not in {"image/png", "image/jpeg", "image/webp"} or not data or len(data) > MAX_IMAGE_BYTES:
                        raise ValueError("reference image URL must point to a PNG, JPEG, or WebP image under 10MB")
                else:
                    data, mime_type = parse_reference(reference)
                instance["image"] = {
                    "bytesBase64Encoded": base64.b64encode(data).decode("ascii"),
                    "mimeType": mime_type,
                }

            submit_response = await client.post(
                f"{base}/models/{quote(model_id, safe='')}:predictLongRunning",
                headers=headers,
                json={"instances": [instance], "parameters": parameters},
            )
            try:
                submit_response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                raise ValueError(
                    f"Gemini video task creation status {exc.response.status_code}: {_provider_error(_response_payload(exc.response))[:220]}"
                ) from exc
            operation = submit_response.json()
            if not isinstance(operation, dict):
                raise ValueError("Gemini video task creation returned an invalid operation")
            operation_name = str(operation.get("name") or "").strip().lstrip("/")
            if not operation_name:
                raise ValueError("Gemini video task creation returned no operation name")

            while not operation.get("done"):
                await asyncio.sleep(POLL_INTERVAL_SECONDS)
                poll_response = await client.get(f"{base}/{operation_name}", headers=headers)
                poll_response.raise_for_status()
                operation = poll_response.json()
                if not isinstance(operation, dict):
                    raise ValueError("Gemini video polling returned an invalid operation")

            if operation.get("error"):
                raise ValueError(f"Gemini video task failed: {_provider_error(operation['error'])[:220]}")

            result = operation.get("response") or operation.get("result") or {}
            video_response_obj = result.get("generateVideoResponse") if isinstance(result, dict) else None
            samples = (
                (video_response_obj.get("generatedSamples") if isinstance(video_response_obj, dict) else None)
                or (result.get("generatedVideos") if isinstance(result, dict) else None)
                or []
            )
            video = (samples[0].get("video") if samples and isinstance(samples[0], dict) else None) or {}
            if not isinstance(video, dict) or not (video.get("bytesBase64Encoded") or video.get("uri")):
                raise ValueError("Gemini task completed without a video")

            if video.get("bytesBase64Encoded"):
                try:
                    data = base64.b64decode(video["bytesBase64Encoded"], validate=True)
                except (ValueError, TypeError) as exc:
                    raise ValueError("Gemini returned invalid video data") from exc
            else:
                uri = urljoin(base + "/", str(video["uri"]))
                # Re-check origin on every redirect hop so x-goog-api-key never leaks cross-origin.
                for _ in range(6):
                    download_headers = headers if urlparse(uri)[:2] == urlparse(base)[:2] else {}
                    video_response = await client.get(uri, headers=download_headers)
                    if video_response.is_redirect and video_response.headers.get("location"):
                        uri = urljoin(uri, video_response.headers["location"])
                        continue
                    video_response.raise_for_status()
                    data = video_response.content
                    break
                else:
                    raise ValueError("Gemini video download has too many redirects")
            if not data:
                raise ValueError("Gemini returned an empty video")
            return VideoResult(data)
    except TimeoutError as exc:
        raise TimeoutError("Gemini video generation timed out") from exc


def _validate_omni_media_rules(
    model: str,
    duration: int,
    references: list[dict[str, Any]],
    reference_videos: list[dict[str, Any]],
    reference_audios: list[dict[str, Any]],
    first_frame: dict[str, Any] | None,
    last_frame: dict[str, Any] | None,
) -> None:
    """按 Gemini Omni 1.1 / 1.2 官方媒体上限校验输入，避免无效请求浪费配额。"""
    if reference_audios:
        raise ValueError("Gemini Omni video does not support reference audio files")
    if is_omni_12_video_model(model):
        if not 3 <= duration <= 15:
            raise ValueError("Gemini Omni 1.2 video duration must be between 3 and 15 seconds")
        if len(references) > 6:
            raise ValueError("Gemini Omni 1.2 accepts at most 6 reference images")
        if first_frame and last_frame and duration > 10:
            raise ValueError("Gemini Omni 1.2 first/last frame interpolation supports 3–10 seconds")
        max_videos = 1 if duration > 10 else 3
        if len(reference_videos) > max_videos:
            raise ValueError(
                f"Gemini Omni 1.2 accepts at most {max_videos} reference video(s) for {duration}s generation"
            )
        return
    # Omni 1.1 保持单图/单首帧且不支持尾帧与参考视频
    if not 3 <= duration <= 10:
        raise ValueError("Gemini Omni 1.1 video duration must be between 3 and 10 seconds")
    if len(references) > 1 or (first_frame and references):
        raise ValueError("Gemini video accepts one reference image or one first frame")
    if last_frame or reference_videos:
        raise ValueError("Gemini video task adapter does not support last frames, reference videos, or reference audio")


async def _load_inline_media(client: httpx.AsyncClient, item: dict[str, Any], kind: str) -> tuple[bytes, str]:
    """将参考图或参考视频（支持外部 URL 或 data URL）加载为内联二进制与 MIME 类型。"""
    url = external_media_url(item)
    if url:
        response = await client.get(url, follow_redirects=True)
        response.raise_for_status()
        default_mime = "image/jpeg" if kind == "image" else "video/mp4"
        mime = response.headers.get("content-type", default_mime).split(";", 1)[0].strip().lower() or default_mime
        item = {"data": f"data:{mime};base64,{base64.b64encode(response.content).decode('ascii')}"}
    if kind == "image":
        return parse_reference(item)
    data, mime_type, _ = parse_media(item, {"video/mp4", "video/quicktime", "video/webm"}, MAX_MEDIA_BYTES)
    return data, mime_type


def _build_omni_role_headers(
    first_frame: dict[str, Any] | None,
    last_frame: dict[str, Any] | None,
    references: list[dict[str, Any]],
    reference_videos: list[dict[str, Any]],
) -> list[str]:
    """按输入顺序生成 Gemini Omni Interactions 的 [# Sources ...] 与 [# References ...] 角色标记。"""
    sources: list[str] = []
    refs: list[str] = []
    image_idx = 0
    if first_frame:
        image_idx += 1
        sources.append(f"<FIRST_FRAME>@Image{image_idx}")
    if last_frame:
        image_idx += 1
        sources.append(f"<LAST_FRAME>@Image{image_idx}")
    for ref_idx in range(len(references)):
        image_idx += 1
        refs.append(f"<IMAGE_REF_{ref_idx}>@Image{image_idx}")
    for vid_idx in range(len(reference_videos)):
        refs.append(f"<VIDEO_REF_{vid_idx}>@Video{vid_idx + 1}")
    headers: list[str] = []
    if sources:
        headers.append(f"[# Sources {' '.join(sources)}]")
    if refs:
        headers.append(f"[# References {' '.join(refs)}]")
    return headers


async def _generate_omni_video(
    api_key: str,
    model: str,
    prompt: str,
    settings: VideoSettings | None,
    quality: str | None,
    duration: int,
    references: list[dict[str, Any]] | None,
    base_url: str,
    *,
    reference_videos: list[dict[str, Any]] | None = None,
    reference_audios: list[dict[str, Any]] | None = None,
    first_frame: dict[str, Any] | None = None,
    last_frame: dict[str, Any] | None = None,
    force_native: bool = False,
) -> VideoResult:
    """Omni uses Interactions on Google and video tasks on compatible gateways."""
    references = references or []
    reference_videos = reference_videos or []
    reference_audios = reference_audios or []
    _validate_omni_media_rules(model, duration, references, reference_videos, reference_audios, first_frame, last_frame)
    if not force_native and not is_native_gemini_video_url(base_url):
        return await _generate_relay_video(
            api_key, model, prompt, settings, quality, duration, None, base_url, "Gemini Omni",
            references=references, reference_videos=reference_videos, first_frame=first_frame, last_frame=last_frame,
        )
    if quality and quality.lower() not in {"720p", "1080p", "4k"}:
        raise ValueError("Gemini Omni video quality must be 720p, 1080p, or 4K")
    base = gemini_video_base_url(base_url) + "/v1beta"
    headers = {"x-goog-api-key": api_key.strip()}
    response_format: dict[str, Any] = {"type": "video", "delivery": "uri", "duration": f"{duration}s"}
    if settings:
        response_format["aspect_ratio"] = settings.ratio
    if quality:
        response_format["resolution"] = quality.lower()
    try:
        async with asyncio.timeout(GENERATION_TIMEOUT_SECONDS), httpx.AsyncClient(timeout=GENERATION_TIMEOUT_SECONDS, follow_redirects=False) as client:
            media_parts: list[dict[str, Any]] = []
            for img_item in ([first_frame] if first_frame else []) + ([last_frame] if last_frame else []) + references:
                data, mime_type = await _load_inline_media(client, img_item, "image")
                media_parts.append({"type": "image", "mime_type": mime_type, "data": base64.b64encode(data).decode("ascii")})
            for vid_item in reference_videos:
                data, mime_type = await _load_inline_media(client, vid_item, "video")
                media_parts.append({"type": "video", "mime_type": mime_type, "data": base64.b64encode(data).decode("ascii")})
            if media_parts:
                role_headers = _build_omni_role_headers(first_frame, last_frame, references, reference_videos)
                inputs: str | list[dict[str, Any]] = media_parts + [
                    {"type": "text", "text": "\n".join([*role_headers, prompt])},
                ]
            else:
                inputs = prompt
            # Use REST: the installed Gen AI SDK's VideoResponseFormat lacks the
            # documented resolution field and can discard it during serialization.
            response = await client.post(f"{base}/interactions", headers=headers, json={
                "model": model, "input": inputs, "response_format": response_format,
                "background": False, "store": False, "stream": False,
            })
            response.raise_for_status()
            interaction = response.json()
            if not isinstance(interaction, dict):
                raise ValueError("Gemini Omni returned an invalid interaction")
            status = str(interaction.get("status") or "").lower()
            if status != "completed" or interaction.get("error"):
                raise ValueError(f"Gemini Omni interaction {status or 'incomplete'}: {_provider_error(interaction.get('error') or status)[:220]}")
            video = next((
                content for step in interaction.get("steps", []) if step.get("type") == "model_output"
                for content in step.get("content", []) if content.get("type") == "video"
            ), interaction.get("output_video") or {})
            if video.get("data"):
                try:
                    data = base64.b64decode(video["data"], validate=True)
                except (ValueError, TypeError) as exc:
                    raise ValueError("Gemini Omni returned invalid video data") from exc
            elif video.get("uri"):
                uri = str(video["uri"])
                file_match = re.search(r"(?:^|/)files/([^/:?]+)", urlparse(uri).path)
                is_google_file = not urlparse(uri).netloc or urlparse(uri).netloc in {
                    urlparse(base).netloc, "generativelanguage.googleapis.com",
                }
                if file_match and is_google_file:
                    file_path = f"{base}/files/{quote(file_match.group(1), safe='')}"
                    while True:
                        file_response = await client.get(file_path, headers=headers)
                        file_response.raise_for_status()
                        file = file_response.json()
                        state = str(file.get("state") or "").upper()
                        if state == "ACTIVE":
                            break
                        if state == "FAILED":
                            raise ValueError("Gemini Omni generated video processing failed")
                        await asyncio.sleep(POLL_INTERVAL_SECONDS)
                    uri = f"{file_path}:download?alt=media"
                else:
                    uri = urljoin(base + "/", uri)
                # httpx strips Authorization on cross-origin redirects, but does
                # not strip x-goog-api-key. Recheck the origin on every hop.
                for _ in range(6):
                    download_headers = headers if urlparse(uri)[:2] == urlparse(base)[:2] else {}
                    video_response = await client.get(uri, headers=download_headers)
                    if video_response.is_redirect and video_response.headers.get("location"):
                        uri = urljoin(uri, video_response.headers["location"])
                        continue
                    video_response.raise_for_status()
                    data = video_response.content
                    break
                else:
                    raise ValueError("Gemini Omni video download has too many redirects")
            else:
                raise ValueError("Gemini Omni interaction completed without a video")
            if not data:
                raise ValueError("Gemini Omni returned an empty video")
            return VideoResult(data)
    except TimeoutError as exc:
        raise TimeoutError("Gemini Omni video generation timed out") from exc


async def _generate_qwen_video(
    api_key: str,
    model: str,
    prompt: str,
    quality: str,
    duration: int,
    prompt_extend: bool,
    references: list[dict[str, Any]],
    reference_videos: list[dict[str, Any]],
    reference_audios: list[dict[str, Any]],
    base_url: str,
    aspect_ratio: str | None = None,
    output_audio: bool | None = None,
    first_frame: dict[str, Any] | None = None,
    last_frame: dict[str, Any] | None = None,
) -> VideoResult:
    references = references or []
    reference_videos = reference_videos or []
    reference_audios = reference_audios or []
    model = model.strip()
    validate_qwen_video_input(model, references, reference_videos)
    payload: dict[str, Any] = {
        "model": model,
        "input": {"prompt": prompt},
        "parameters": {
            "duration": duration,
            "prompt_extend": prompt_extend,
            "watermark": False,
        },
    }
    if quality:
        payload["parameters"]["resolution"] = resolve_qwen_video_quality(quality).upper()
    if aspect_ratio:
        payload["parameters"]["ratio"] = aspect_ratio
    base = (base_url or QWEN_VIDEO_BASE_URL).strip().rstrip("/")
    headers = {"Authorization": f"Bearer {api_key.strip()}", "X-DashScope-Async": "enable"}
    if is_native_qwen_video_url(base):
        return await _generate_qwen_video_sdk(
            api_key, model, prompt, quality, duration, prompt_extend,
            references, reference_videos, reference_audios, base, aspect_ratio, output_audio, first_frame, last_frame,
        )
    async with httpx.AsyncClient(timeout=GENERATION_TIMEOUT_SECONDS, follow_redirects=True) as client:
        media: list[dict[str, str]] = []
        normalized_model = model.lower()
        video_type, audio_type = qwen_media_types(model)
        if "-r2v" in normalized_model and qwen_video_family(model) == "legacy":
            payload["input"]["reference_image_urls"] = [media_data_url(item, "image") for item in references]
        else:
            if first_frame:
                media.append({"type": "first_frame", "url": media_data_url(first_frame, "image")})
            if last_frame:
                media.append({"type": "last_frame", "url": media_data_url(last_frame, "image")})
            if references:
                for item in references:
                    media.append({"type": "reference_image", "url": media_data_url(item, "image")})
            for reference_video in reference_videos:
                media.append({"type": video_type, "url": media_data_url(reference_video, "video")})
            for reference_audio in reference_audios:
                media.append({"type": audio_type, "url": media_data_url(reference_audio, "audio")})
            if media:
                payload["input"]["media"] = media
        # Only Wan 3.0 generates its own track; the older families are fed one instead, so
        # there is no switch to send them.
        if output_audio is not None and qwen_video_family(model) == "wan3":
            payload["parameters"]["audio"] = output_audio
        response = await client.post(f"{base}/services/aigc/video-generation/video-synthesis", headers=headers, json=payload)
        response.raise_for_status()
        task_id = str(response.json().get("output", {}).get("task_id") or "")
        if not task_id:
            raise ValueError("Qwen video task creation returned no task id")
        deadline = time.monotonic() + GENERATION_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            await asyncio.sleep(POLL_INTERVAL_SECONDS)
            task_response = await client.get(f"{base}/tasks/{task_id}", headers={"Authorization": headers["Authorization"]})
            task_response.raise_for_status()
            output = task_response.json().get("output", {})
            status = str(output.get("task_status") or "").upper()
            if status == "SUCCEEDED":
                video_url = str(output.get("video_url") or "")
                if not video_url:
                    raise ValueError("Qwen video task succeeded without a video URL")
                video_response = await client.get(video_url)
                video_response.raise_for_status()
                return VideoResult(video_response.content)
            if status in {"FAILED", "CANCELED", "UNKNOWN"}:
                raise ValueError(f"Qwen video task {status.lower()}: {output.get('message') or output.get('code') or ''}")
        raise TimeoutError("Qwen video generation timed out")


async def _generate_qwen_video_sdk(
    api_key: str,
    model: str,
    prompt: str,
    quality: str,
    duration: int,
    prompt_extend: bool,
    references: list[dict[str, Any]],
    reference_videos: list[dict[str, Any]],
    reference_audios: list[dict[str, Any]],
    base: str,
    aspect_ratio: str | None = None,
    output_audio: bool | None = None,
    first_frame: dict[str, Any] | None = None,
    last_frame: dict[str, Any] | None = None,
) -> VideoResult:
    references = references or []
    reference_videos = reference_videos or []
    reference_audios = reference_audios or []
    temp_files: list[str] = []
    media: list[dict[str, str]] = []

    async def upload(value: dict[str, Any], kind: str) -> str:
        url = external_media_url(value)
        if url:
            return url
        if kind == "image":
            data, mime_type = parse_reference(value)
            filename = Path(str(value.get("name") or "reference.png")).name
        elif kind == "video":
            data, mime_type, filename = parse_media(value, {"video/mp4", "video/quicktime", "video/webm"}, MAX_MEDIA_BYTES)
        else:
            data, mime_type, filename = parse_media(value, {"audio/mpeg", "audio/wav", "audio/x-wav", "audio/mp4"}, MAX_MEDIA_BYTES)
        suffix = Path(filename).suffix or "." + mime_type.split("/", 1)[-1].replace("jpeg", "jpg")
        temp = tempfile.NamedTemporaryFile(prefix="sceneflow-qwen-", suffix=suffix, delete=False)
        temp.write(data)
        temp.close()
        temp_files.append(temp.name)
        result = await asyncio.to_thread(
            OssUtils.upload,
            model=qwen_media_policy_model(model),
            file_path=temp.name,
            api_key=api_key.strip(),
            base_address=base,
        )
        return result[0]

    try:
        video_type, audio_type = qwen_media_types(model)
        if "-r2v" in model.lower() and qwen_video_family(model) == "legacy":
            input_data: dict[str, Any] = {"reference_image_urls": [await upload(item, "image") for item in references]}
        else:
            if first_frame:
                media.append({"type": "first_frame", "url": await upload(first_frame, "image")})
            if last_frame:
                media.append({"type": "last_frame", "url": await upload(last_frame, "image")})
            for item in references:
                media.append({"type": "reference_image", "url": await upload(item, "image")})
            for reference_video in reference_videos:
                media.append({"type": video_type, "url": await upload(reference_video, "video")})
            for reference_audio in reference_audios:
                media.append({"type": audio_type, "url": await upload(reference_audio, "audio")})
            input_data = {"media": media} if media else {}
        # See the HTTP branch: only Wan 3.0 has an output-audio switch to pass through.
        extra = {"audio": output_audio} if output_audio is not None and qwen_video_family(model) == "wan3" else {}
        task = await asyncio.to_thread(
            VideoSynthesis.async_call,
            model=model, prompt=prompt, extra_input=input_data, api_key=api_key.strip(), duration=duration,
            prompt_extend=prompt_extend, watermark=False, resolution=quality.upper() if quality else None,
            ratio=aspect_ratio, **extra,
            headers={"X-DashScope-OssResourceResolve": "enable"} if media or "reference_image_urls" in input_data else {}, base_address=base,
        )
        if getattr(task, "status_code", 200) != 200:
            raise ValueError(f"Qwen video task creation failed: {getattr(task, 'message', '') or getattr(task, 'code', '')}")
        result = await asyncio.to_thread(
            VideoSynthesis.wait, task, api_key=api_key.strip(), wait_timeout=GENERATION_TIMEOUT_SECONDS, base_address=base
        )
        if getattr(result, "status_code", 200) != 200:
            raise ValueError(f"Qwen video task failed: {getattr(result, 'message', '') or getattr(result, 'code', '')}")
        output = getattr(result, "output", None) or {}
        status = str(_sdk_value(output, "task_status", "status") or "").upper()
        if status and status != "SUCCEEDED":
            raise ValueError(
                f"Qwen video task {status.lower()}: "
                f"{_sdk_value(output, 'message', 'code') or ''}"
            )
        video_url = str(_sdk_value(output, "video_url", "videoUrl", "url") or "")
        if not video_url:
            raise ValueError("Qwen video task succeeded without a video URL")
        async with httpx.AsyncClient(timeout=GENERATION_TIMEOUT_SECONDS, follow_redirects=True) as client:
            video_response = await client.get(video_url)
            video_response.raise_for_status()
            return VideoResult(video_response.content)
    finally:
        for path in temp_files:
            Path(path).unlink(missing_ok=True)


async def _generate_grok_video(
    api_key: str,
    model: str,
    prompt: str,
    settings: VideoSettings | None,
    quality: str | None,
    duration: int,
    references: list[dict[str, Any]],
    base_url: str,
    output_audio: bool | None = None,
    first_frame: dict[str, Any] | None = None,
    last_frame: dict[str, Any] | None = None,
) -> VideoResult:
    """xAI's asynchronous video API: submit a task, poll the request id, download the clip.

    `image` pins the first frame; additional stills ride as `reference_images`, which is
    the reference-to-video input. Reference videos and audios are not part of this
    contract, and the capability defaults declare them unsupported.
    """
    payload: dict[str, Any] = {"model": model.strip(), "prompt": prompt, "duration": duration}
    if settings:
        payload["aspect_ratio"] = settings.ratio
    if quality:
        payload["resolution"] = quality
    if output_audio is not None:
        payload["generate_audio"] = output_audio
    if first_frame:
        payload["image"] = media_data_url(first_frame, "image")
    if last_frame:
        payload["last_frame"] = media_data_url(last_frame, "image")
    if references:
        payload["reference_images"] = [media_data_url(item, "image") for item in references]

    base = grok_video_base_url(base_url)
    headers = {"Authorization": f"Bearer {api_key.strip()}"}
    async with httpx.AsyncClient(timeout=GENERATION_TIMEOUT_SECONDS, follow_redirects=True) as client:
        response = await client.post(f"{base}/videos/generations", headers=headers, json=payload)
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise ValueError(f"provider status {exc.response.status_code}: {exc.response.text.strip()[:220]}") from exc
        request_id = str(response.json().get("request_id") or "").strip()
        if not request_id:
            raise ValueError("Grok video task creation returned no request id")
        deadline = time.monotonic() + GENERATION_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            await asyncio.sleep(POLL_INTERVAL_SECONDS)
            task_response = await client.get(f"{base}/videos/{request_id}", headers=headers)
            task_response.raise_for_status()
            task = task_response.json()
            status = str(task.get("status") or "").lower()
            if status in {"done", "completed", "succeeded"}:
                video_url = str((task.get("video") or {}).get("url") or "").strip()
                if not video_url:
                    raise ValueError("Grok video task succeeded without a video URL")
                video_response = await client.get(video_url)
                video_response.raise_for_status()
                if not video_response.content:
                    raise ValueError("Grok returned an empty video")
                return VideoResult(video_response.content)
            if status in {"failed", "error", "canceled", "cancelled", "expired"}:
                raise ValueError(f"Grok video task {status}: {_provider_error(task.get('error') or task)[:220]}")
        raise TimeoutError("Grok video generation timed out")


def _extract_sand_asset_id(response: httpx.Response) -> str:
    """Extract the int64 asset ID losslessly from raw JSON text before falling back to json()."""
    match = re.search(r'"id"\s*:\s*"?(\d+)"?', response.text)
    if match:
        return match.group(1)
    body = _response_payload(response)
    if isinstance(body, dict) and body.get("id") is not None:
        asset_id = str(body["id"]).strip()
        if asset_id.isdigit():
            return asset_id
    raise ValueError("Sand AI asset upload returned no asset id")


async def _upload_sand_asset(
    client: httpx.AsyncClient,
    origin: str,
    headers: dict[str, str],
    value: dict[str, Any],
    kind: str,
) -> tuple[str, str]:
    """Resolve an input media dict to `(asset_id | '', url_or_asset_uri)`.

    External http(s) links pass straight through without an upload; base64 inputs upload
    via `POST /v1/assets` so large video/audio files never hit inline payload restrictions
    and work identically across the native `/v2/generations` and Ark-compatible routes.
    """
    url = external_media_url(value)
    if url:
        return "", url
    if kind == "image":
        data, mime_type = parse_reference(value)
        filename = Path(str(value.get("name") or "reference.png")).name
    elif kind == "video":
        data, mime_type, filename = parse_media(value, {"video/mp4", "video/quicktime"}, MAX_MEDIA_BYTES)
    else:
        data, mime_type, filename = parse_media(value, {"audio/mpeg", "audio/wav", "audio/x-wav"}, SAND_MAX_AUDIO_BYTES)
    ext = Path(filename).suffix or ("." + mime_type.split("/", 1)[-1].replace("jpeg", "jpg").replace("quicktime", "mov").replace("x-wav", "wav").replace("mpeg", "mp3"))
    stem = Path(filename).stem or kind
    response = await client.post(
        f"{origin}/v1/assets",
        headers=headers,
        files={"file": (f"{stem}{ext}", data, mime_type)},
    )
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise ValueError(f"Sand AI asset upload status {exc.response.status_code}: {_provider_error(_response_payload(exc.response))[:220]}") from exc
    asset_id = _extract_sand_asset_id(response)
    return asset_id, f"asset://{asset_id}"


async def _generate_sand_video(
    api_key: str,
    model: str,
    prompt: str,
    settings: VideoSettings | None,
    quality: str | None,
    duration: int,
    prompt_extend: bool,
    references: list[dict[str, Any]],
    reference_videos: list[dict[str, Any]],
    reference_audios: list[dict[str, Any]],
    base_url: str,
    output_audio: bool | None = None,
    first_frame: dict[str, Any] | None = None,
    last_frame: dict[str, Any] | None = None,
) -> VideoResult:
    """Sand AI official MAGI-2 video adapter.

    Uses the native `POST /v2/generations` contract for text and omni-reference tasks
    (up to 10 images, 5 videos, 5 audios, 20 total), and Sand AI's official Ark-compatible
    `POST /compatible/ark/api/v3/contents/generations/tasks` endpoint when explicit
    `first_frame` / `last_frame` slots are specified.
    """
    references = references or []
    reference_videos = reference_videos or []
    reference_audios = reference_audios or []
    has_frames = bool(first_frame or last_frame)
    if last_frame and not first_frame:
        raise ValueError("MAGI-2 requires a first frame when a last frame is set")
    if has_frames and (references or reference_videos or reference_audios):
        raise ValueError("MAGI-2 does not mix start/end frames with general image, video, or audio references")
    if len(references) + len(reference_videos) + len(reference_audios) > 20:
        raise ValueError("MAGI-2 accepts at most 20 total reference assets per request")
    resolution = (quality or (settings.resolution if settings else "1080p")).lower()
    if resolution != "1080p":
        raise ValueError("MAGI-2 only supports 1080p output")
    ratio = settings.ratio if settings else "16:9"

    origin = sand_video_origin(base_url)
    headers = {"Authorization": f"Bearer {api_key.strip()}"}

    async with httpx.AsyncClient(timeout=GENERATION_TIMEOUT_SECONDS, follow_redirects=True) as client:
        if has_frames:
            content: list[dict[str, Any]] = []
            if prompt.strip():
                content.append({"type": "text", "text": prompt})
            assert first_frame is not None
            _, first_uri = await _upload_sand_asset(client, origin, headers, first_frame, "image")
            content.append({"type": "image_url", "role": "first_frame", "image_url": {"url": first_uri}})
            if last_frame:
                _, last_uri = await _upload_sand_asset(client, origin, headers, last_frame, "image")
                content.append({"type": "image_url", "role": "last_frame", "image_url": {"url": last_uri}})
            ark_payload: dict[str, Any] = {
                "model": model.strip(),
                "content": content,
                "duration": duration,
                "ratio": ratio,
                "resolution": "1080p",
            }
            if output_audio is not None:
                ark_payload["generate_audio"] = output_audio
            if prompt_extend:
                ark_payload["enhance_prompt"] = True
            # Note: `watermark` is intentionally omitted; Sand AI's Ark endpoint rejects it with HTTP 400.
            submit_url = f"{origin}/compatible/ark/api/v3/contents/generations/tasks"
            response = await client.post(submit_url, headers=headers, json=ark_payload)
            try:
                response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                raise ValueError(f"provider status {exc.response.status_code}: {_provider_error(_response_payload(exc.response))[:220]}") from exc
            created = response.json()
            task_id = str(created.get("id") or created.get("task_id") or "").strip()
            if not task_id:
                raise ValueError("MAGI-2 task creation returned no task id")
            poll_url = f"{submit_url}/{quote(task_id, safe='')}"
        else:
            parts: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
            for item in references:
                asset_id, media_url = await _upload_sand_asset(client, origin, headers, item, "image")
                parts.append({"type": "reference_image", "image": {"assetId": asset_id} if asset_id else {"url": media_url}})
            for item in reference_videos:
                asset_id, media_url = await _upload_sand_asset(client, origin, headers, item, "video")
                parts.append({"type": "reference_video", "video": {"assetId": asset_id} if asset_id else {"url": media_url}})
            for item in reference_audios:
                asset_id, media_url = await _upload_sand_asset(client, origin, headers, item, "audio")
                parts.append({"type": "reference_audio", "audio": {"assetId": asset_id} if asset_id else {"url": media_url}})
            v2_payload: dict[str, Any] = {
                "model": model.strip(),
                "parts": parts,
                "duration": duration,
                "aspectRatio": ratio,
                "resolution": "1080p",
            }
            if output_audio is not None:
                v2_payload["generateAudio"] = output_audio
            if prompt_extend:
                v2_payload["enhancePrompt"] = True
            submit_url = f"{origin}/v2/generations"
            response = await client.post(submit_url, headers=headers, json=v2_payload)
            try:
                response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                raise ValueError(f"provider status {exc.response.status_code}: {_provider_error(_response_payload(exc.response))[:220]}") from exc
            created = response.json()
            task_id = str(created.get("id") or "").strip()
            if not task_id:
                raise ValueError("MAGI-2 generation returned no task id")
            poll_url = f"{submit_url}/{quote(task_id, safe='')}"

        deadline = time.monotonic() + GENERATION_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            await asyncio.sleep(SAND_POLL_INTERVAL_SECONDS)
            task_response = await client.get(poll_url, headers=headers)
            task_response.raise_for_status()
            task = task_response.json()
            status = str(task.get("status") or "").lower()
            if status in {"succeeded", "completed", "success", "done"}:
                output = task.get("output") if isinstance(task.get("output"), dict) else {}
                content_obj = task.get("content") if isinstance(task.get("content"), dict) else {}
                video_url = str(
                    output.get("videoUrl")
                    or output.get("video_url")
                    or content_obj.get("video_url")
                    or content_obj.get("videoUrl")
                    or task.get("videoUrl")
                    or task.get("video_url")
                    or ""
                ).strip()
                if not video_url:
                    raise ValueError("MAGI-2 task succeeded without a video URL")
                download_headers = headers if urlparse(video_url)[:2] == urlparse(origin)[:2] else {}
                video_response = await client.get(video_url, headers=download_headers)
                video_response.raise_for_status()
                if not video_response.content:
                    raise ValueError("MAGI-2 returned an empty video")
                return VideoResult(video_response.content)
            if status in {"failed", "error", "canceled", "cancelled", "expired"}:
                raise ValueError(f"MAGI-2 video task {status}: {_provider_error(task.get('error') or task)[:220]}")
        raise TimeoutError("MAGI-2 video generation timed out")


def _extract_video_from_chat_text(text: str) -> tuple[str | None, str | None]:
    """从 Chat Completions 流式/非流式正文中提取视频 data URL 或下载链接。"""
    data_match = re.search(r"data:(video/[a-zA-Z0-9.+-]+);base64,([A-Za-z0-9+/=\s]+)", text)
    if data_match:
        return data_match.group(1).lower(), re.sub(r"\s+", "", data_match.group(2))

    # 优先匹配 <video>/<source> 标签与 Markdown 链接中的 HTTP(S) 视频地址。
    tag_match = re.search(r"<(?:video|source)\b[^>]*\bsrc=[\"'](https?://[^\"'\s>]+)[\"']", text, re.IGNORECASE)
    if tag_match:
        return None, tag_match.group(1)

    md_links = re.findall(r"\[[^\]]*\]\((https?://[^)\s]+)\)", text)
    bare_links = re.findall(r"https?://[^\s\"'<>)\]]+", text)
    candidates = md_links + [link for link in bare_links if link not in md_links]
    if not candidates:
        return None, None
    for candidate in candidates:
        lower = candidate.lower()
        if any(ext in lower for ext in (".mp4", ".webm", ".mov", "video", "/tmp/")):
            return None, candidate
    return None, candidates[0]


async def _generate_chat_completions_video(
    api_key: str,
    model: str,
    prompt: str,
    settings: VideoSettings | None,
    quality: str | None,
    duration: int,
    references: list[dict[str, Any]] | None,
    base_url: str,
    *,
    reference_videos: list[dict[str, Any]] | None = None,
    reference_audios: list[dict[str, Any]] | None = None,
    first_frame: dict[str, Any] | None = None,
    last_frame: dict[str, Any] | None = None,
) -> VideoResult:
    """通过 OpenAI Chat Completions 流式接口（POST /v1/chat/completions, stream: true）生成视频。

    兼容如 New API 的 omni1.2-flash 渠道：使用 generationConfig.videoConfig.durationSeconds 传时长，
    透传多张参考图、首尾帧及参考视频，并通过 SSE 持续接收进度并在结束时提取生成的视频链接或 base64 数据。
    """
    references = references or []
    reference_videos = reference_videos or []
    reference_audios = reference_audios or []
    if is_omni_video_model(model):
        _validate_omni_media_rules(model, duration, references, reference_videos, reference_audios, first_frame, last_frame)

    base = base_url.strip().rstrip("/")
    if not base:
        raise ValueError("chat_completions video protocol requires baseUrl")
    endpoint = base if base.endswith("/chat/completions") else f"{base}/chat/completions"

    ordered_images = ([first_frame] if first_frame else []) + ([last_frame] if last_frame else []) + references
    if ordered_images or reference_videos:
        # 对 Omni 模型附带角色标记，让中转上游能区分首尾帧、参考图与参考视频。
        prompt_text = prompt
        if is_omni_video_model(model) and (first_frame or last_frame or reference_videos):
            role_headers = _build_omni_role_headers(first_frame, last_frame, references, reference_videos)
            if role_headers:
                prompt_text = "\n".join([*role_headers, prompt])
        parts: list[dict[str, Any]] = [{"type": "text", "text": prompt_text}]
        for item in ordered_images:
            parts.append({"type": "image_url", "image_url": {"url": media_data_url(item, "image")}})
        for video_item in reference_videos:
            parts.append({"type": "video_url", "video_url": {"url": media_data_url(video_item, "video")}})
        user_content: Any = parts
    else:
        user_content = prompt

    video_cfg: dict[str, Any] = {"durationSeconds": int(duration)}
    if settings and settings.ratio:
        video_cfg["aspectRatio"] = settings.ratio
    if quality:
        video_cfg["resolution"] = str(quality)

    payload: dict[str, Any] = {
        "model": model.strip(),
        "stream": True,
        "messages": [{"role": "user", "content": user_content}],
        "generationConfig": {"videoConfig": video_cfg},
    }
    headers = {"Authorization": f"Bearer {api_key.strip()}", "Content-Type": "application/json"}

    chunks: list[str] = []
    try:
        async with asyncio.timeout(GENERATION_TIMEOUT_SECONDS), httpx.AsyncClient(
            timeout=GENERATION_TIMEOUT_SECONDS, follow_redirects=True
        ) as client:
            async with client.stream("POST", endpoint, headers=headers, json=payload) as response:
                if response.status_code >= 400:
                    body_bytes = await response.aread()
                    raise ValueError(f"provider status {response.status_code}: {body_bytes.decode('utf-8', errors='replace').strip()[:220]}")
                content_type = response.headers.get("content-type", "").lower()
                if "text/event-stream" in content_type:
                    async for line in response.aiter_lines():
                        stripped = line.strip()
                        if not stripped.startswith("data:"):
                            continue
                        data_str = stripped[5:].strip()
                        if not data_str or data_str == "[DONE]":
                            continue
                        try:
                            event = json.loads(data_str)
                        except json.JSONDecodeError:
                            continue
                        if isinstance(event, dict) and event.get("error"):
                            err = event["error"]
                            detail = err.get("message") if isinstance(err, dict) else str(err)
                            raise ValueError(f"video stream error: {str(detail)[:220]}")
                        for choice in (event.get("choices") or []) if isinstance(event, dict) else []:
                            if not isinstance(choice, dict):
                                continue
                            delta = choice.get("delta") or choice.get("message") or {}
                            if isinstance(delta, dict):
                                part = delta.get("content")
                                if isinstance(part, str) and part:
                                    chunks.append(part)
                                elif isinstance(part, list):
                                    for item in part:
                                        if isinstance(item, dict) and item.get("text"):
                                            chunks.append(str(item["text"]))
                else:
                    body = json.loads((await response.aread()).decode("utf-8", errors="replace"))
                    for choice in (body.get("choices") or []) if isinstance(body, dict) else []:
                        if not isinstance(choice, dict):
                            continue
                        message = choice.get("message") or {}
                        if isinstance(message, dict) and isinstance(message.get("content"), str):
                            chunks.append(message["content"])

            full_text = "".join(chunks)
            mime_from_data, video_target = _extract_video_from_chat_text(full_text)
            if mime_from_data and video_target:
                video_bytes = base64.b64decode(video_target)
                ext = "webm" if "webm" in mime_from_data else "mov" if "quicktime" in mime_from_data else "mp4"
                return VideoResult(data=video_bytes, format=ext)
            if not video_target:
                raise ValueError(f"chat completions video response contained no video URL: {full_text.strip()[:160]}")

            download_url, parsed = _resolve_relay_image_url(video_target, base)
            video_response = await client.get(download_url)
            video_response.raise_for_status()
            if not video_response.content:
                raise ValueError("video URL returned an empty body")
            dl_mime = video_response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            head = video_response.content[:64].lstrip().lower()
            if (dl_mime and dl_mime.startswith("text/")) or head.startswith((b"<!doctype html", b"<html", b"{")):
                raise ValueError(
                    f"video download returned non-video content ({dl_mime or 'unknown'}) from {parsed.hostname}{parsed.path}"
                )
            ext = "webm" if "webm" in dl_mime else "mov" if "quicktime" in dl_mime else "mp4"
            return VideoResult(data=video_response.content, format=ext)
    except TimeoutError as exc:
        raise ValueError("video generation timed out") from exc
    except httpx.HTTPStatusError as exc:
        raise ValueError(f"video download status {exc.response.status_code}") from exc
    except httpx.HTTPError as exc:
        raise ValueError(f"provider connection failed (host={urlparse(endpoint).hostname}): {exc}") from exc


async def generate_video(
    provider: str,
    api_key: str,
    model: str,
    prompt: str,
    aspect_ratio: str | None,
    fps: int | None,
    duration: int,
    quality: str | None = None,
    prompt_extend: bool = False,
    references: list[dict[str, Any]] | None = None,
    reference_video: dict[str, Any] | None = None,
    driving_audio: dict[str, Any] | None = None,
    reference_videos: list[dict[str, Any]] | None = None,
    reference_audios: list[dict[str, Any]] | None = None,
    base_url: str = "",
    output_audio: bool | None = None,
    first_frame: dict[str, Any] | None = None,
    last_frame: dict[str, Any] | None = None,
    api_protocol: str = "auto",
) -> VideoResult:
    provider = normalize_provider(provider)
    if api_protocol not in VIDEO_API_PROTOCOLS:
        raise ValueError(f"unsupported video api_protocol: {api_protocol}")
    references = references or []
    reference_videos = reference_videos or ([reference_video] if reference_video else [])
    reference_audios = reference_audios or ([driving_audio] if driving_audio else [])
    reference = references[0] if references else None

    # 显式指定视频调用协议时优先按协议分发，不再依赖供应商与 Base URL 推断。
    if api_protocol == "chat_completions":
        settings = resolve_video_settings(provider, aspect_ratio, quality) if aspect_ratio else None
        return await _generate_chat_completions_video(
            api_key, model, prompt, settings, quality, duration, references, base_url,
            reference_videos=reference_videos, reference_audios=reference_audios,
            first_frame=first_frame, last_frame=last_frame,
        )
    if api_protocol == "openai_videos":
        settings = resolve_video_settings(provider, aspect_ratio, quality) if aspect_ratio else None
        return await _generate_relay_video(
            api_key, model, prompt, settings, quality, duration, None, base_url,
            references=references, reference_videos=reference_videos,
            first_frame=first_frame, last_frame=last_frame,
        )
    if api_protocol == "dashscope":
        return await _generate_qwen_video(
            api_key, model, prompt, quality or "", duration, prompt_extend, references, reference_videos, reference_audios, base_url,
            aspect_ratio, output_audio, first_frame, last_frame,
        )
    if api_protocol == "xai":
        settings = resolve_video_settings(provider, aspect_ratio, quality) if aspect_ratio else None
        return await _generate_grok_video(
            api_key, model, prompt, settings, quality, duration, references, base_url, output_audio, first_frame, last_frame,
        )
    if api_protocol == "sand":
        settings = resolve_video_settings(provider, aspect_ratio, quality) if aspect_ratio else None
        return await _generate_sand_video(
            api_key, model, prompt, settings, quality, duration, prompt_extend, references, reference_videos, reference_audios,
            base_url, output_audio, first_frame, last_frame,
        )
    if api_protocol == "ark":
        settings = resolve_video_settings(provider, aspect_ratio, quality) if aspect_ratio else None
        return await _generate_doubao_video(
            api_key, model, prompt, settings, quality, fps, duration, reference, base_url, output_audio,
            references[1:], reference_videos, reference_audios, first_frame, last_frame,
        )
    if api_protocol == "gemini_interactions":
        settings = resolve_video_settings(provider, aspect_ratio, quality) if aspect_ratio else None
        return await _generate_omni_video(
            api_key, model, prompt, settings, quality, duration, references, base_url,
            reference_videos=reference_videos, reference_audios=reference_audios,
            first_frame=first_frame, last_frame=last_frame, force_native=True,
        )
    if api_protocol == "gemini_veo":
        settings = resolve_video_settings(provider, aspect_ratio, quality) if aspect_ratio else None
        return await _generate_gemini_video(
            api_key, model, prompt, settings, quality, fps, duration, first_frame or reference,
            base_url, force_native=True,
        )

    if provider == "qwen":
        return await _generate_qwen_video(
            api_key, model, prompt, quality or "", duration, prompt_extend, references, reference_videos, reference_audios, base_url,
            aspect_ratio, output_audio, first_frame, last_frame,
        )
    if provider == "grok":
        settings = resolve_video_settings(provider, aspect_ratio, quality) if aspect_ratio else None
        return await _generate_grok_video(
            api_key, model, prompt, settings, quality, duration, references, base_url, output_audio, first_frame, last_frame,
        )
    if provider == "sand":
        settings = resolve_video_settings(provider, aspect_ratio, quality) if aspect_ratio else None
        return await _generate_sand_video(
            api_key, model, prompt, settings, quality, duration, prompt_extend, references, reference_videos, reference_audios,
            base_url, output_audio, first_frame, last_frame,
        )
    settings = resolve_video_settings(provider, aspect_ratio, quality) if aspect_ratio else None
    if provider == "doubao":
        return await _generate_doubao_video(
            api_key, model, prompt, settings, quality, fps, duration, reference, base_url, output_audio,
            references[1:], reference_videos, reference_audios, first_frame, last_frame,
        )
    if provider == "gemini":
        if is_omni_video_model(model):
            if settings and settings.ratio not in {"16:9", "9:16"}:
                raise ValueError("Gemini Omni video only supports 16:9 or 9:16 output")
            return await _generate_omni_video(
                api_key, model, prompt, settings, quality, duration, references, base_url,
                reference_videos=reference_videos, reference_audios=reference_audios,
                first_frame=first_frame, last_frame=last_frame,
            )
        if len(references) > 1 or (first_frame and references):
            raise ValueError("Gemini video accepts one reference image or one first frame")
        if last_frame or reference_videos or reference_audios:
            raise ValueError("Gemini video task adapter does not support last frames, reference videos, or reference audio")
        return await _generate_gemini_video(api_key, model, prompt, settings, quality, fps, duration, first_frame or reference, base_url)
    raise ValueError(f"unsupported video provider: {provider}")
