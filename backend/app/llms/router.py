from __future__ import annotations

import base64
from io import BytesIO
import json
import asyncio
import re
from dataclasses import dataclass, field
import time
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlparse

from anthropic import AsyncAnthropic
from google import genai
from google.genai import types
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_core.callbacks import get_usage_metadata_callback
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI
from openai import APIConnectionError, APIStatusError, AsyncOpenAI
import httpx
import httpx2
from dashscope.aigc.image_generation import ImageGeneration

from app.services.prompt_service import (
    SCRIPT_PARSE_INSTRUCTION,
    SCRIPT_PARSE_SYSTEM,
    SCRIPT_POLISH_SYSTEM,
    fallback_frame_prompt,
)
from app.services.usage_service import aggregate_token_usage
from app.llms.anthropic import MeteredChatAnthropic


CHAT_BASE_URLS = {
    "openai": "https://api.openai.com/v1",
    "deepseek": "https://api.deepseek.com",
    "qwen": "https://dashscope.aliyuncs.com/compatible-mode/v1",
    "doubao": "https://ark.cn-beijing.volces.com/api/v3",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
    "anthropic": "https://api.anthropic.com",
    "grok": "https://api.x.ai/v1",
}
TEXT_API_PROTOCOLS = frozenset({"auto", "chat_completions", "responses", "anthropic", "gemini"})
IMAGE_API_PROTOCOLS = frozenset({"auto", "openai_images", "chat_completions", "gemini", "dashscope", "xai"})
VIDEO_API_PROTOCOLS = frozenset({
    "auto",
    "chat_completions",
    "openai_videos",
    "gemini_interactions",
    "gemini_veo",
    "ark",
    "dashscope",
    "xai",
    "sand",
})
AUDIO_API_PROTOCOLS = frozenset({"auto", "dashscope"})
API_PROTOCOLS_BY_PURPOSE = {
    "general": TEXT_API_PROTOCOLS,
    "script": TEXT_API_PROTOCOLS,
    "image": IMAGE_API_PROTOCOLS,
    "video": VIDEO_API_PROTOCOLS,
    "audio": AUDIO_API_PROTOCOLS,
}
API_PROTOCOLS = frozenset().union(*API_PROTOCOLS_BY_PURPOSE.values())
GEMINI_IMAGE_BASE_URL = "https://generativelanguage.googleapis.com"
QWEN_MEDIA_BASE_URL = "https://dashscope.aliyuncs.com/api/v1"
GROK_BASE_URL = "https://api.x.ai/v1"
IMAGE_PROVIDERS = {"openai", "gemini", "qwen", "grok"}
GENERATION_TIMEOUT_SECONDS = 15 * 60
POLL_INTERVAL_SECONDS = 5


@dataclass
class SceneDraft:
    narration: str
    visualPrompt: str


@dataclass
class ShotDraft:
    """One shot as the breakdown produces it: a frame, a performance, and a duration.

    Wider than `SceneDraft`, which only ever carried a line and a picture prompt — enough
    for a comic panel, but silent on how the camera moves, how the cut is made, and how
    long the shot runs, all of which a generated clip needs.
    """

    narration: str
    visualPrompt: str
    dialogue: str = ""
    speaker: str = ""
    shotType: str = ""
    cameraMove: str = ""
    transition: str = ""
    durationSeconds: int = 0
    videoPrompt: str = ""


@dataclass
class BreakdownResult:
    shots: list[ShotDraft]
    source: str = "llm"
    warning: str = ""
    usage: dict[str, int] = field(default_factory=dict)


@dataclass
class ParseResult:
    scenes: list[SceneDraft]
    source: str = "llm"
    warning: str = ""
    usage: dict[str, int] = field(default_factory=dict)


@dataclass
class OptimizeResult:
    optimizedScript: str
    tips: list[str]
    source: str = "llm"
    warning: str = ""
    usage: dict[str, int] = field(default_factory=dict)


@dataclass
class TextResult:
    text: str
    usage: dict[str, int] = field(default_factory=dict)


@dataclass
class ImageResult:
    data: bytes
    format: str = "png"
    preview_data: bytes | None = None


def is_native_dashscope_host(hostname: str | None) -> bool:
    """Recognize DashScope shared, international, and workspace MaaS hosts (`*.maas.aliyuncs.com`)."""
    host = (hostname or "").lower()
    return (
        host in {"dashscope.aliyuncs.com", "dashscope-intl.aliyuncs.com"}
        or host.endswith(".dashscope.aliyuncs.com")
        or host.endswith(".maas.aliyuncs.com")
    )


def pick_model(provider: str, requested: str = "") -> str:
    requested = requested.strip()
    if requested:
        # 保留配置中的原始大小写，确保区分大小写的中转模型 ID 原样透传。
        return requested
    return {
        "openai": "gpt-4o-mini",
        "deepseek": "deepseek-chat",
        "qwen": "qwen4-plus",
        "doubao": "doubao-seed-1-6-250615",
        "gemini": "gemini-3.6-flash",
        "anthropic": "claude-3-5-sonnet-20240620",
        "grok": "grok-4.7",
    }.get(provider, "gpt-4o-mini")


def base_url_for(provider: str, base_url: str = "") -> str:
    base_url = base_url.strip().rstrip("/")
    if base_url:
        return base_url
    if provider in CHAT_BASE_URLS:
        return CHAT_BASE_URLS[provider]
    raise ValueError(f"unsupported provider: {provider}")


def gemini_openai_base_url(base_url: str = "") -> str:
    """Use Google's OpenAI-compatible suffix only for Google's own endpoint."""
    base = base_url_for("gemini", base_url)
    parsed = urlparse(base)
    if (parsed.hostname or "").lower() != "generativelanguage.googleapis.com":
        return base
    path = parsed.path.rstrip("/")
    if path.endswith("/openai"):
        return base
    if path.endswith("/v1beta"):
        return f"{base.rstrip('/')}/openai"
    if not path:
        return "https://generativelanguage.googleapis.com/v1beta/openai"
    return base


def image_base_url_for(provider: str, base_url: str = "") -> str:
    provider = provider.strip().lower()
    if provider == "openai":
        return base_url_for("openai", base_url)
    if provider == "gemini":
        base = base_url.strip().rstrip("/") if base_url else GEMINI_IMAGE_BASE_URL
        return base.removesuffix("/openai").removesuffix("/v1beta")
    if provider == "qwen":
        base = (base_url or QWEN_MEDIA_BASE_URL).strip().rstrip("/")
        parsed = urlparse(base)
        if is_native_dashscope_host(parsed.hostname):
            return f"{parsed.scheme or 'https'}://{parsed.netloc}/api/v1"
        return base
    if provider == "grok":
        base = (base_url or GROK_BASE_URL).strip().rstrip("/")
        parsed = urlparse(base)
        if (parsed.hostname or "").lower() == "api.x.ai" and parsed.path.rstrip("/") in {"", "/v1"}:
            return f"{parsed.scheme or 'https'}://{parsed.netloc}/v1"
        return base
    raise ValueError(f"unsupported image provider: {provider}")


def _is_native_gemini_url(base_url: str = "") -> bool:
    if not base_url or not base_url.strip():
        return True
    parsed = urlparse(base_url.strip())
    return (parsed.hostname or "").lower() in {"generativelanguage.googleapis.com", "ai.google.dev"}


def _gemini_native_options(base_url: str) -> dict[str, Any]:
    base = (base_url.strip().rstrip("/") or GEMINI_IMAGE_BASE_URL).removesuffix("/openai")
    version = urlparse(base).path.rsplit("/", 1)[-1]
    if version in {"v1", "v1beta", "v1beta1"}:
        return {"base_url": base.rsplit("/", 1)[0], "api_version": version}
    # google-genai 3.x changed the Gemini Developer API default from v1beta to v1, which
    # omits preview models and beta capabilities unless v1beta is requested explicitly.
    return {"base_url": base, "api_version": "v1beta"}


def _is_native_gemini_image_url(base_url: str = "") -> bool:
    return urlparse(image_base_url_for("gemini", base_url)).netloc == "generativelanguage.googleapis.com"


def _is_native_qwen_image_url(base_url: str = "") -> bool:
    return is_native_dashscope_host(urlparse(base_url or QWEN_MEDIA_BASE_URL).hostname)


def _is_native_grok_image_url(base_url: str = "") -> bool:
    return (urlparse(image_base_url_for("grok", base_url)).hostname or "").lower() == "api.x.ai"


def _grok_image_aspect(value: str) -> str:
    """xAI takes ratios directly; pixel sizes arrive from callers using the OpenAI vocabulary."""
    value = value.strip()
    if ":" in value:
        # 9:21 is an app ratio xAI does not document; the nearest portrait ratio keeps the crop.
        return "9:16" if value == "9:21" else value
    return {"1024x1024": "1:1", "1536x1024": "16:9", "1024x1536": "9:16"}.get(value, "auto")


def _grok_image_resolution(value: str) -> str:
    # xAI caps at 2k, so every higher request lands there rather than failing.
    return {"low": "1k", "1K": "1k", "medium": "2k", "2K": "2k", "high": "2k", "4K": "2k"}.get(value.strip(), "2k")


def _grok_image_item(payload: Any) -> dict[str, Any]:
    """xAI edit responses are documented loosely: accept a top-level url or the OpenAI data list."""
    if isinstance(payload, dict):
        data = payload.get("data")
        if isinstance(data, list) and data and isinstance(data[0], dict):
            return data[0]
        if payload.get("url") or payload.get("b64_json"):
            return {"url": payload.get("url"), "b64_json": payload.get("b64_json")}
    raise ValueError("empty image response (expected a url or data[0])")


def _qwen_image_url(output: dict[str, Any]) -> str:
    results = output.get("results") or []
    if results and isinstance(results[0], dict) and results[0].get("url"):
        return str(results[0]["url"])
    for choice in output.get("choices") or []:
        content = (choice.get("message") or {}).get("content") or []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "image" and item.get("image"):
                return str(item["image"])
    return ""


def _json_object(text: str) -> dict[str, Any]:
    """Extract the first complete JSON object from permissive model output.

    Models occasionally wrap JSON in Markdown or append an explanation/second JSON
    object. ``json.loads`` rejects that with ``Extra data``; ``raw_decode`` stops at
    the first complete value while still respecting braces inside JSON strings.
    """
    decoder = json.JSONDecoder()
    for candidate in _json_text_candidates(text):
        for index, character in enumerate(candidate):
            if character != "{":
                continue
            try:
                parsed, _ = decoder.raw_decode(candidate[index:])
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                return parsed
    raise ValueError("response did not contain a JSON object")


def _json_text_candidates(text: str) -> list[str]:
    candidates = [text.strip()]
    # Some OpenAI-compatible relays serialize the whole JSON payload as text once or
    # twice. Decode that layer as JSON rather than replacing backslashes, which would
    # corrupt legitimate escaped quotes inside a dialogue field.
    for _ in range(2):
        escaped = candidates[-1].replace("\n", "\\n").replace("\r", "\\r")
        try:
            unescaped = json.loads(f'"{escaped}"')
        except json.JSONDecodeError:
            break
        if not isinstance(unescaped, str) or unescaped in candidates:
            break
        candidates.append(unescaped)
    return candidates


def _json_breakdown_payload(text: str) -> dict[str, Any]:
    """Accept either the documented object or a bare shot array."""
    decoder = json.JSONDecoder()
    candidates = _json_text_candidates(text)
    for candidate in candidates:
        for index, character in enumerate(candidate):
            if character not in "[{":
                continue
            try:
                parsed, _ = decoder.raw_decode(candidate[index:])
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict) and ("shots" in parsed or "scenes" in parsed):
                return parsed
            if isinstance(parsed, list):
                return {"shots": parsed}
    # Some gateways truncate a long array after one or more complete shot objects. Keep
    # the complete objects instead of failing the whole breakdown; the editor can still
    # regenerate or adjust the resulting shots.
    recovered: list[dict[str, Any]] = []
    for candidate in candidates:
        for index, character in enumerate(candidate):
            if character != "{":
                continue
            try:
                parsed, _ = decoder.raw_decode(candidate[index:])
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict) and ("narration" in parsed or "visualPrompt" in parsed) and parsed not in recovered:
                recovered.append(parsed)
    if recovered:
        return {"shots": recovered}
    raise ValueError("response did not contain a JSON object")


def _json_model(llm: Any, provider: str) -> Any:
    # JSON mode is not portable: several OpenAI-compatible deployments accept the
    # parameter but return a response shape LangChain's parser cannot handle (notably
    # ``None.tool_calls``/``None.get``).  The prompt plus the tolerant parser below is
    # enough, and keeps every provider on the same code path.
    return llm


def _trim_prompt(value: str) -> str:
    value = value.strip()
    return value[:100] if len(value) > 100 else value


def _anthropic_image_part(url: str) -> dict[str, Any]:
    if url.startswith("data:") and ";base64," in url:
        header, data = url.split(",", 1)
        media_type = header.removeprefix("data:").split(";", 1)[0] or "image/png"
        return {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": data}}
    return {"type": "text", "text": f"[Image attachment: {url}]"}


def _lc_content(content: Any, provider: str) -> Any:
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return str(content or "").strip()

    parts = []
    for item in content:
        if isinstance(item, str):
            if item.strip():
                parts.append({"type": "text", "text": item.strip()})
            continue
        if not isinstance(item, dict):
            continue
        if item.get("type") == "text":
            text = str(item.get("text") or "").strip()
            if text:
                parts.append({"type": "text", "text": text})
        elif item.get("type") in {"image", "image_url"}:
            image_url = item.get("image_url")
            url = str(
                item.get("image")
                or (image_url.get("url") if isinstance(image_url, dict) else image_url)
                or ""
            )
            if not url:
                continue
            if provider == "anthropic":
                parts.append(_anthropic_image_part(url))
            else:
                parts.append({"type": "image_url", "image_url": {"url": url}})
    return parts


def _lc_messages(messages: list[dict[str, Any]], provider: str = "", api_protocol: str = "auto") -> list[BaseMessage]:
    result: list[BaseMessage] = []
    provider = provider.strip().lower()
    if api_protocol != "auto":
        provider = "anthropic" if api_protocol == "anthropic" else ""
    for message in messages:
        role = (message.get("role") or "user").strip().lower()
        content = _lc_content(message.get("content"), provider)
        if not content:
            continue
        if role == "system":
            result.append(SystemMessage(content=content))
        elif role == "assistant":
            result.append(AIMessage(content=content))
        else:
            result.append(HumanMessage(content=content))
    if not result:
        raise ValueError("message is empty")
    return result


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                if item.get("type") not in {"reasoning", "reasoning_content", "thinking"}:
                    parts.append(str(item.get("text") or ""))
        return "".join(parts)
    return str(content or "")


def _completion_text(response: Any) -> str:
    """Read compatible chat responses without LangChain's message conversion."""
    payload = response.model_dump() if hasattr(response, "model_dump") else response
    if not isinstance(payload, dict):
        return ""
    choices = payload.get("choices")
    if isinstance(choices, list) and choices:
        choice = choices[0] if isinstance(choices[0], dict) else {}
        message = choice.get("message") or {}
        if isinstance(message, dict):
            text = _content_text(message.get("content"))
            if text:
                return text
        return str(choice.get("text") or "").strip()
    return str(payload.get("output_text") or "").strip()


def _reasoning_text(content: Any, additional_kwargs: dict[str, Any] | None = None) -> str:
    parts = [str((additional_kwargs or {}).get("reasoning_content") or (additional_kwargs or {}).get("reasoning") or "")]
    if isinstance(content, list):
        for item in content:
            if not isinstance(item, dict) or item.get("type") not in {"reasoning", "reasoning_content", "thinking"}:
                continue
            direct = item.get("thinking") or item.get("reasoning") or item.get("text") or item.get("content")
            if direct:
                parts.append(str(direct))
                continue
            # OpenAI Responses API reasoning blocks carry summary entries with {type: "summary_text", text: "..."}.
            summary = item.get("summary")
            if isinstance(summary, list):
                parts.extend(str(entry.get("text") or "") for entry in summary if isinstance(entry, dict))
    return "".join(parts)


def _image_format_from_mime(mime_type: str) -> str:
    return {
        "image/jpeg": "jpg",
        "image/jpg": "jpg",
        "image/png": "png",
        "image/webp": "webp",
        "image/gif": "gif",
        "image/svg+xml": "svg",
    }.get(mime_type.strip().lower(), "png")


def supports_image_gif(provider: str, model: str) -> bool:
    return provider.strip().lower() == "openai" and bool(re.match(r"^gpt-image-2\.6(?:-|$)", model.strip().lower()))


GEMINI_IMAGE_ASPECT_RATIOS = frozenset({
    "1:1",
    "2:3",
    "3:2",
    "3:4",
    "4:3",
    "4:5",
    "5:4",
    "9:16",
    "16:9",
    "21:9",
    "1:4",
    "4:1",
    "1:8",
    "8:1",
})


def is_nano_banana_3_model(provider: str, model: str) -> bool:
    """判断是否为 Google Nano Banana 3 图片模型（兼容连字符与中转站空格命名，如 Nano Banana 3）。"""
    return provider.strip().lower() == "gemini" and bool(
        re.match(r"^(?:gemini[\s-]+)?nano[\s-]+banana[\s-]+3(?:[\s-]|$)", model.strip().lower())
    )


def gemini_image_supported_sizes(model: str) -> tuple[str, ...]:
    """返回各 Gemini 图片模型官方支持的 image_size 列表；空元组表示不支持传 image_size。"""
    normalized = re.sub(r"\s+", "-", model.strip().lower())
    if normalized.startswith("gemini-2.5-flash-image"):
        return ()
    if is_nano_banana_3_model("gemini", normalized):
        return ("512", "1K", "2K", "4K", "8K")
    if re.match(r"^(?:(?:gemini-)?nano-banana-2\.1|gemini-3\.1-flash(?:-lite)?-image)(?:-|$)", normalized):
        return ("512", "1K", "2K", "4K")
    return ("1K", "2K", "4K")


def supports_gemini_512_image_size(provider: str, model: str) -> bool:
    return provider.strip().lower() == "gemini" and "512" in gemini_image_supported_sizes(model)


def _image_response_field(image: Any, name: str) -> Any:
    return image.get(name) if isinstance(image, dict) else getattr(image, name, None)


_INTERNAL_RELAY_IMAGE_HOSTS = frozenset({"host.docker.internal", "localhost", "127.0.0.1", "0.0.0.0", "::1"})


def _resolve_relay_image_url(url: str, fallback_base_url: str = "") -> tuple[str, Any]:
    """修正中转站误返回容器内网主机（如 host.docker.internal）的图片下载链接，改写回中转站自身域名。"""
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("image response contained an unsupported URL")
    hostname = (parsed.hostname or "").lower()
    if hostname in _INTERNAL_RELAY_IMAGE_HOSTS and fallback_base_url:
        base = urlparse(fallback_base_url)
        if base.scheme in {"http", "https"} and base.netloc and (base.hostname or "").lower() not in _INTERNAL_RELAY_IMAGE_HOSTS:
            rewritten = parsed._replace(scheme=base.scheme, netloc=base.netloc).geturl()
            return rewritten, urlparse(rewritten)
    return url, parsed


def _detect_image_format(data: bytes, fallback: str = "png") -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return fallback


def _should_request_b64_json(base_url: str, model: str, output_format: str) -> bool:
    """对非 GPT-Image 的兼容中转静态图显式请求 b64_json，绕过中转站临时图片链接失效或返回内网域名的问题。

    OpenAI GPT-Image 系列默认返回 b64_json 且部分接口拒绝 response_format 参数，因此不加该字段。
    """
    if output_format == "gif":
        return False
    if (urlparse(base_url).hostname or "").lower() == "api.openai.com":
        return False
    return not model.strip().lower().startswith("gpt-image")


async def _openai_image_result(response: Any, output_format: str = "png", *, fallback_base_url: str = "") -> ImageResult:
    """Accept both base64 and URL responses from OpenAI-compatible image gateways."""
    items = getattr(response, "data", None) or []
    image = items[0] if items else None
    b64_json = _image_response_field(image, "b64_json") if image else ""
    if b64_json:
        decoded = base64.b64decode(str(b64_json))
        return ImageResult(data=decoded, format=_detect_image_format(decoded, output_format))

    url = str(_image_response_field(image, "url") or "").strip() if image else ""
    if url.startswith("data:image/") and ";base64," in url:
        header, encoded = url.split(",", 1)
        mime_type = header.removeprefix("data:").split(";", 1)[0].lower()
        return ImageResult(data=base64.b64decode(encoded), format=_image_format_from_mime(mime_type))
    if not url:
        raise ValueError("empty image response (expected data[0].b64_json or data[0].url)")

    download_url, parsed = _resolve_relay_image_url(url, fallback_base_url)
    try:
        async with httpx.AsyncClient(timeout=GENERATION_TIMEOUT_SECONDS, follow_redirects=True) as client:
            image_response = await client.get(download_url)
            image_response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise ValueError(f"image download status {exc.response.status_code}") from exc
    except httpx.HTTPError as exc:
        # 仅暴露失败域名，不泄露签名参数，便于区分中转接口失败与返回图片地址不可达。
        raise ValueError(f"image download failed (host={parsed.hostname}): {exc}") from exc
    if not image_response.content:
        raise ValueError("image URL returned an empty body")
    mime_type = image_response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    head = image_response.content[:64].lstrip().lower()
    is_non_image_mime = bool(mime_type) and not mime_type.startswith("image/") and mime_type != "application/octet-stream"
    is_html_or_json = head.startswith((b"<!doctype html", b"<html", b"{")) and mime_type != "image/svg+xml"
    if is_non_image_mime or is_html_or_json:
        raise ValueError(
            f"image download returned non-image content ({mime_type or 'unknown'}) from {parsed.hostname}{parsed.path}"
        )
    return ImageResult(data=image_response.content, format=_image_format_from_mime(mime_type or "image/png"))


def _gemini_image_size(value: str, model: str = "") -> str | None:
    allowed = gemini_image_supported_sizes(model)
    if not allowed:
        return None
    normalized = value.strip()
    upper = normalized.upper()
    mapped = {"low": "1K", "medium": "2K", "high": "4K"}.get(normalized.lower(), upper)
    return mapped if mapped in allowed else "2K"


# GPT Image 2.x 接受自定义 WIDTHxHEIGHT（边长为 16 的倍数、最长边 ≤ 3840、
# 总像素 655,360–8,294,400、长宽比 ≤ 3:1）。这里按真实比例给出尺寸，
# 长边沿用旧映射的 1536，使像素量与旧版 3 档尺寸同级，不额外增加费用和耗时。
GPT_IMAGE_2_SIZES = {
    "1:1": "1024x1024",
    "2:3": "1024x1536",
    "3:2": "1536x1024",
    "3:4": "1152x1536",
    "4:3": "1536x1152",
    "16:9": "1536x864",
    "9:16": "864x1536",
    "21:9": "1536x656",
    "9:21": "656x1536",
}


def supports_custom_image_size(model: str) -> bool:
    """GPT Image 2 系列（含 2.5/2.6 的各别名）支持任意合法 WIDTHxHEIGHT；旧模型只认固定 3 档。"""
    return bool(re.match(r"^gpt-image-2(?:[.-]|$)", model.strip().lower()))


def _openai_image_size(value: str, base_url: str = "", output_format: str = "png", model: str = "") -> str:
    if supports_custom_image_size(model) and value in GPT_IMAGE_2_SIZES:
        return GPT_IMAGE_2_SIZES[value]
    size = {
        "1:1": "1024x1024",
        "2:3": "1024x1536",
        "3:2": "1536x1024",
        "3:4": "1024x1536",
        "4:3": "1536x1024",
        "16:9": "1536x1024",
        "9:16": "1024x1536",
        "21:9": "1536x1024",
        "9:21": "1024x1536",
    }.get(value, value)
    # 仅 GIF 在 New API 中转上被拒绝 size=auto；静态图保留 auto，避免编辑时被强制成正方形。
    if output_format == "gif" and size == "auto" and urlparse(image_base_url_for("openai", base_url)).hostname != "api.openai.com":
        return "1024x1024"
    return size


def _openai_image_quality(value: str) -> str:
    return {"1K": "low", "2K": "medium", "4K": "high"}.get(value, value)


def _qwen_image_size(aspect_ratio: str, resolution: str, has_images: bool, model: str = "") -> str:
    resolution = {"low": "1K", "medium": "2K", "high": "4K"}.get(resolution, resolution.upper())
    if resolution == "4K" and (has_images or model.strip().lower() == "wan2.7-image"):
        resolution = "2K"
    scale = 1024 if resolution == "1K" else 4096 if resolution == "4K" else 2048
    aligned = lambda value: max(16, value // 16 * 16)
    if ":" not in aspect_ratio:
        return f"{scale}*{scale}"
    return {
        "1:1": f"{scale}*{scale}",
        "2:3": f"{aligned(scale * 2 // 3)}*{scale}",
        "3:2": f"{scale}*{aligned(scale * 2 // 3)}",
        "3:4": f"{aligned(scale * 3 // 4)}*{scale}",
        "4:3": f"{scale}*{aligned(scale * 3 // 4)}",
        "16:9": f"{scale}*{aligned(scale * 9 // 16)}",
        "9:16": f"{aligned(scale * 9 // 16)}*{scale}",
        "21:9": f"{scale}*{aligned(scale * 9 // 21)}",
        "9:21": f"{aligned(scale * 9 // 21)}*{scale}",
    }.get(aspect_ratio, resolution if resolution in {"1K", "2K", "4K"} else "2K")


class ModelRouter:
    def chat_model(self, provider: str, api_key: str, model: str, base_url: str = "", *, api_protocol: str = "auto", **kwargs: Any) -> Any:
        provider = provider.strip().lower()
        if api_protocol not in TEXT_API_PROTOCOLS:
            raise ValueError("invalid apiProtocol")
        model = pick_model(provider, model)
        # Fable 5 endpoints can reject non-default sampling temperatures.
        # Omit it for both native Anthropic and OpenAI-compatible relay calls.
        if re.fullmatch(r"claude-fable-5(?:[-.][a-z0-9.-]+)?", model.lower()):
            kwargs.pop("temperature", None)
        if api_protocol == "anthropic" or (api_protocol == "auto" and provider == "anthropic"):
            if api_protocol == "anthropic":
                base_url = base_url.strip().rstrip("/").removesuffix("/v1")
            if "max_tokens" in kwargs:
                kwargs["max_tokens_to_sample"] = kwargs.pop("max_tokens")
            return MeteredChatAnthropic(
                model_name=model,
                api_key=api_key.strip(),
                base_url=base_url_for("anthropic", base_url) if base_url.strip() else None,
                timeout=GENERATION_TIMEOUT_SECONDS,
                max_retries=1,
                **kwargs,
            )
        if api_protocol == "gemini" or (api_protocol == "auto" and provider == "gemini" and _is_native_gemini_url(base_url)):
            native_kwargs = dict(kwargs) if api_protocol == "gemini" else {}
            native_kwargs.pop("temperature", None)
            native_kwargs.pop("stream_usage", None)
            return ChatGoogleGenerativeAI(
                model=model,
                google_api_key=api_key.strip(),
                temperature=kwargs.get("temperature", 0.3),
                max_retries=2,
                timeout=GENERATION_TIMEOUT_SECONDS,
                **(_gemini_native_options(base_url) if api_protocol == "gemini" else {}),
                **native_kwargs,
            )
        if api_protocol in {"chat_completions", "responses"}:
            kwargs["use_responses_api"] = api_protocol == "responses"
        compatible_base_url = gemini_openai_base_url(base_url) if provider == "gemini" else base_url_for(provider, base_url)
        stream_usage = kwargs.pop("stream_usage", True)
        return ChatOpenAI(
            model=model,
            api_key=api_key.strip(),
            base_url=compatible_base_url,
            # Explicit base URLs disable langchain-openai's automatic stream usage.
            stream_usage=stream_usage,
            timeout=GENERATION_TIMEOUT_SECONDS,
            max_retries=1,
            **kwargs,
        )

    async def list_models(self, provider: str, api_key: str, base_url: str = "", *, api_protocol: str = "auto") -> list[str]:
        provider = provider.strip().lower()
        if api_protocol not in API_PROTOCOLS:
            raise ValueError("invalid apiProtocol")
        discovery_protocol = (
            "gemini"
            if api_protocol in {"gemini_interactions", "gemini_veo"}
            else api_protocol
            if api_protocol in TEXT_API_PROTOCOLS
            else "auto"
        )
        if discovery_protocol == "gemini":
            async with genai.Client(api_key=api_key.strip(), http_options=types.HttpOptions(timeout=20_000, **_gemini_native_options(base_url))).aio as client:
                response = await client.models.list()
                return sorted({str(item.name).removeprefix("models/") async for item in response if item.name})
        if discovery_protocol == "anthropic" or (discovery_protocol == "auto" and provider == "anthropic"):
            if discovery_protocol == "anthropic":
                base_url = base_url.strip().rstrip("/").removesuffix("/v1")
            async with AsyncAnthropic(
                api_key=api_key.strip(),
                base_url=base_url_for("anthropic", base_url) if base_url.strip() else None,
                timeout=20,
                max_retries=1,
            ) as client:
                response = await client.models.list(limit=100)
        else:
            async with AsyncOpenAI(
                api_key=api_key.strip(),
                base_url=gemini_openai_base_url(base_url) if provider == "gemini" else base_url_for(provider, base_url),
                timeout=20,
                max_retries=1,
            ) as client:
                response = await client.models.list()
        return sorted({str(item.id).strip() for item in response.data if str(item.id).strip()})

    async def validate_chat_model(self, provider: str, api_key: str, model: str, base_url: str = "", *, api_protocol: str = "auto") -> None:
        response = await self.chat(provider, api_key, model, [{"role": "user", "content": "reply with ok"}], base_url, api_protocol=api_protocol)
        if not response:
            raise ValueError("empty content from provider")

    async def parse_script(self, provider: str, api_key: str, model: str, script: str, base_url: str = "", *, api_protocol: str = "auto") -> ParseResult:
        script = script.strip()
        if not script:
            raise ValueError("script is empty")

        llm = self.chat_model(provider, api_key, model, base_url, temperature=0.2, api_protocol=api_protocol)
        llm = _json_model(llm, provider)
        with get_usage_metadata_callback() as usage_callback:
            response = await llm.ainvoke(
                _lc_messages(
                    [
                        {"role": "system", "content": SCRIPT_PARSE_SYSTEM},
                        {"role": "user", "content": SCRIPT_PARSE_INSTRUCTION + script},
                    ],
                    api_protocol=api_protocol, provider=provider,
                )
            )

        scenes = []
        for item in _json_object(_content_text(response.content)).get("scenes", [])[:20]:
            narration = str(item.get("narration", "")).strip()
            visual = str(item.get("visualPrompt", "")).strip()
            if not narration:
                continue
            scenes.append(
                SceneDraft(
                    narration=narration,
                    visualPrompt=visual or fallback_frame_prompt(_trim_prompt(narration)),
                )
            )
        if not scenes:
            raise ValueError("no scenes in parsed output")
        usage = aggregate_token_usage(usage_callback.usage_metadata)
        if not any(usage.values()):
            usage = aggregate_token_usage(response.usage_metadata)
        return ParseResult(scenes=scenes, usage=usage)

    async def breakdown_script(
        self,
        provider: str,
        api_key: str,
        model: str,
        system: str,
        user: str,
        base_url: str = "",
        limit: int = 40,
        *,
        api_protocol: str = "auto",
    ) -> BreakdownResult:
        """Split a script into shots carrying both the frame and the motion.

        Kept apart from `complete_text` because it binds a JSON response format, and apart
        from `parse_script` because the two schemas are not compatible — `parse_script`
        still serves the legacy single-screen editor, which knows nothing about camera
        moves or transitions and would break on the wider shape.
        """
        user = user.strip()
        if not user:
            raise ValueError("script is empty")

        provider_name = provider.strip().lower()
        usage: dict[str, int] = {}
        if api_protocol == "anthropic" or (api_protocol == "auto" and provider_name == "anthropic"):
            llm = self.chat_model(provider, api_key, model, base_url, temperature=0.3, max_tokens=8192, api_protocol=api_protocol)
            with get_usage_metadata_callback() as usage_callback:
                response = await llm.ainvoke(
                    _lc_messages([{"role": "system", "content": system}, {"role": "user", "content": user}], api_protocol=api_protocol, provider=provider)
                )
                usage = aggregate_token_usage(usage_callback.usage_metadata)
            text = _content_text(response.content)
            if not any(usage.values()):
                usage = aggregate_token_usage(getattr(response, "usage_metadata", None))
        else:
            # Use the same LangChain path as chat. JSON mode is deliberately not bound:
            # Gemini's OpenAI compatibility layer streams normal text correctly, while its
            # structured-response adapter may manufacture a null tool/message object.
            llm = self.chat_model(
                provider, api_key, model, base_url, temperature=0.3, max_tokens=8192, stream_usage=False,
                api_protocol=api_protocol,
            )
            with get_usage_metadata_callback() as usage_callback:
                response = await llm.ainvoke(
                    _lc_messages([{"role": "system", "content": system}, {"role": "user", "content": user}], provider, api_protocol=api_protocol)
                )
                usage = aggregate_token_usage(usage_callback.usage_metadata)
            text = _content_text(getattr(response, "content", response))
            if not text.strip():
                extras = getattr(response, "additional_kwargs", {}) or {}
                text = str(extras.get("reasoning_content") or extras.get("reasoning") or "")
            if not any(usage.values()):
                usage = aggregate_token_usage(getattr(response, "usage_metadata", None))

        try:
            payload = _json_breakdown_payload(text)
        except ValueError as exc:
            raise ValueError("response did not contain a JSON object") from exc
        if not isinstance(payload, dict):
            raise ValueError("breakdown response must be a JSON object")
        raw = payload.get("shots")
        if not isinstance(raw, list):
            # Some models answer under the key the schema example used rather than the one
            # it asked for; accepting both is cheaper than a retry.
            raw = payload.get("scenes") if isinstance(payload.get("scenes"), list) else []

        shots: list[ShotDraft] = []
        for item in raw[:limit]:
            if not isinstance(item, dict):
                continue
            narration = str(item.get("narration", "")).strip()
            visual = str(item.get("visualPrompt", "")).strip()
            if not narration and not visual:
                continue
            try:
                duration = int(float(item.get("durationSeconds") or 0))
            except (TypeError, ValueError):
                duration = 0
            shots.append(
                ShotDraft(
                    narration=narration or _trim_prompt(visual),
                    visualPrompt=visual or fallback_frame_prompt(_trim_prompt(narration)),
                    dialogue=str(item.get("dialogue", "")).strip(),
                    speaker=str(item.get("speaker", "")).strip(),
                    shotType=str(item.get("shotType", "")).strip()[:80],
                    cameraMove=str(item.get("cameraMove", "")).strip()[:80],
                    transition=str(item.get("transition", "")).strip()[:80],
                    # Clamped rather than rejected: an out-of-range estimate is a bad guess,
                    # not a failed breakdown, and the user can edit it afterwards.
                    durationSeconds=min(max(duration, 0), 60),
                    videoPrompt=str(item.get("videoPrompt", "")).strip(),
                )
            )
        if not shots:
            raise ValueError("no shots in breakdown output")
        return BreakdownResult(shots=shots, usage=usage)

    async def optimize_script(self, provider: str, api_key: str, model: str, script: str, base_url: str = "", *, api_protocol: str = "auto") -> OptimizeResult:
        script = script.strip()
        if not script:
            raise ValueError("script is empty")

        llm = self.chat_model(provider, api_key, model, base_url, temperature=0.3, api_protocol=api_protocol)
        llm = _json_model(llm, provider)
        with get_usage_metadata_callback() as usage_callback:
            response = await llm.ainvoke(
                _lc_messages(
                    [
                        {"role": "system", "content": SCRIPT_POLISH_SYSTEM},
                        {"role": "user", "content": "请打磨下面的剧本：\n" + script},
                    ],
                    api_protocol=api_protocol, provider=provider,
                )
            )
        payload = _json_object(_content_text(response.content))
        optimized = str(payload.get("optimizedScript", "")).strip()
        if not optimized:
            raise ValueError("optimizedScript is empty")
        tips = [str(tip).strip() for tip in payload.get("tips", []) if str(tip).strip()]
        usage = aggregate_token_usage(usage_callback.usage_metadata)
        if not any(usage.values()):
            usage = aggregate_token_usage(response.usage_metadata)
        return OptimizeResult(
            optimizedScript=optimized,
            tips=tips or ["补充镜头情绪变化", "每段保持单一动作焦点", "减少重复描述，增加视觉细节"],
            usage=usage,
        )

    async def complete_text(
        self,
        provider: str,
        api_key: str,
        model: str,
        system: str,
        user: str,
        base_url: str = "",
        temperature: float = 0.4,
        max_tokens: int = 2048,
        *,
        api_protocol: str = "auto",
    ) -> TextResult:
        """One system+user turn in, plain prose out.

        The prompt-shaped features (synopsis polish, a character state's final image
        prompt) differ only in wording, so they share this instead of each growing its own
        near-identical method. Anything needing a fixed schema stays on its own method —
        `parse_script` binds a JSON response format this deliberately does not.
        """
        user = user.strip()
        if not user:
            raise ValueError("prompt is empty")
        llm = self.chat_model(provider, api_key, model, base_url, temperature=temperature, max_tokens=max_tokens, api_protocol=api_protocol)
        with get_usage_metadata_callback() as usage_callback:
            response = await llm.ainvoke(
                _lc_messages([{"role": "system", "content": system}, {"role": "user", "content": user}], api_protocol=api_protocol, provider=provider)
            )
        text = _content_text(response.content).strip()
        if not text:
            raise ValueError("empty content from provider")
        usage = aggregate_token_usage(usage_callback.usage_metadata)
        if not any(usage.values()):
            usage = aggregate_token_usage(response.usage_metadata)
        return TextResult(text=text, usage=usage)

    async def chat(self, provider: str, api_key: str, model: str, messages: list[dict[str, Any]], base_url: str = "", *, api_protocol: str = "auto") -> str:
        content = ""
        async for chunk in self.chat_stream(provider, api_key, model, messages, base_url, api_protocol=api_protocol):
            if chunk["type"] == "content_delta":
                content += chunk["content"]
        content = content.strip()
        if not content:
            raise ValueError("empty content from provider")
        return content

    async def chat_stream(self, provider: str, api_key: str, model: str, messages: list[dict[str, Any]], base_url: str = "", *, api_protocol: str = "auto"):
        llm = self.chat_model(provider, api_key, model, base_url, temperature=0.4, max_tokens=2048, api_protocol=api_protocol)
        async for chunk in llm.astream(_lc_messages(messages, provider, api_protocol=api_protocol)):
            reasoning = _reasoning_text(chunk.content, chunk.additional_kwargs)
            content = _content_text(chunk.content)
            if reasoning:
                yield {"type": "reasoning_delta", "content": reasoning}
            if content:
                yield {"type": "content_delta", "content": content}

    async def summarize_context(self, provider: str, api_key: str, model: str, context: str, base_url: str = "", *, api_protocol: str = "auto") -> str:
        llm = self.chat_model(provider, api_key, model, base_url, temperature=0.1, max_tokens=4096, api_protocol=api_protocol)
        response = await llm.ainvoke(
            _lc_messages(
                [
                    {
                        "role": "system",
                        "content": "Compress the conversation into a durable memory summary. Preserve user goals, decisions, constraints, unresolved tasks, and important facts. Do not answer the user.",
                    },
                    {"role": "user", "content": context},
                ],
                api_protocol=api_protocol, provider=provider,
            )
        )
        summary = _content_text(response.content).strip()
        if not summary:
            raise ValueError("empty context summary")
        return summary

    async def validate_image_model(self, provider: str, api_key: str, model: str, base_url: str = "") -> None:
        if provider.strip().lower() not in IMAGE_PROVIDERS:
            raise ValueError("image generation currently only supports provider openai/gemini/qwen/grok")
        if not model.strip():
            raise ValueError("image purpose requires modelSeries")
        await self.generate_image(api_key, model, "Generate a simple gray square with soft light.", "1:1", "1K", base_url, provider)

    async def generate_image(
        self,
        api_key: str,
        model: str,
        prompt: str,
        size: str = "1536x1024",
        quality: str = "medium",
        base_url: str = "",
        provider: str = "openai",
        *,
        output_format: str = "png",
        frame_count: int = 9,
        frame_duration_ms: int = 200,
        background: str | None = None,
        image_task: str | None = None,
        api_protocol: str = "auto",
    ) -> ImageResult:
        provider = provider.strip().lower()
        if api_protocol not in IMAGE_API_PROTOCOLS:
            raise ValueError(f"unsupported image api_protocol: {api_protocol}")
        if output_format == "gif" and not supports_image_gif(provider, model):
            raise ValueError("GIF output requires an OpenAI GPT Image 2.6 model")
        if (background and background != "auto") or image_task:
            if not is_nano_banana_3_model(provider, model):
                raise ValueError("background and imageTask options require a Gemini Nano Banana 3 model")
        if api_protocol == "dashscope" or (api_protocol == "auto" and provider == "qwen" and _is_native_qwen_image_url(base_url)):
            return await self._generate_qwen_image(api_key, model, prompt, [], size, quality, base_url)
        if api_protocol == "gemini" or (api_protocol == "auto" and provider == "gemini" and _is_native_gemini_image_url(base_url)):
            return await self._generate_gemini_image(
                api_key, model, prompt, [], size, quality, base_url, background=background, image_task=image_task
            )
        if api_protocol == "xai" or (api_protocol == "auto" and provider == "grok" and _is_native_grok_image_url(base_url)):
            return await self._generate_grok_image(api_key, model, prompt, [], size, quality, base_url)
        if image_task:
            raise ValueError("upscale and svg_layering tasks require the native Gemini API endpoint")
        if api_protocol == "chat_completions":
            return await self._generate_chat_completions_image(api_key, model, prompt, [], base_url, provider)

        extra_body: dict[str, Any] = {}
        if output_format == "gif":
            extra_body.update(frame_count=frame_count, frame_duration_ms=frame_duration_ms)
        if background in {"transparent", "opaque"}:
            extra_body["background"] = background

        target_base = image_base_url_for("openai", base_url)
        client = AsyncOpenAI(
            api_key=api_key.strip(),
            base_url=target_base,
            timeout=GENERATION_TIMEOUT_SECONDS,
            max_retries=0,
        )
        request_kwargs: dict[str, Any] = {}
        if _should_request_b64_json(target_base, model, output_format):
            request_kwargs["response_format"] = "b64_json"
        if extra_body:
            request_kwargs["extra_body"] = extra_body
        try:
            response = await client.images.generate(
                model=model.strip(),
                prompt=prompt.strip(),
                size=_openai_image_size("auto" if output_format == "gif" else size, base_url, output_format, model),
                quality=_openai_image_quality(quality),
                output_format=output_format,
                # Installed SDK predates animation fields; extra_body also works for multipart edits.
                **request_kwargs,
            )
        except APIStatusError as exc:
            raise ValueError(f"provider status {exc.status_code}: {exc.response.text.strip()[:220]}") from exc
        except APIConnectionError as exc:
            cause = exc.__cause__ or exc
            raise ValueError(f"provider connection failed (host={urlparse(target_base).hostname}): {cause}") from exc

        return await _openai_image_result(response, output_format, fallback_base_url=target_base)

    async def edit_image(
        self,
        api_key: str,
        model: str,
        prompt: str,
        images: list[tuple[str, bytes, str]],
        size: str = "auto",
        quality: str = "medium",
        base_url: str = "",
        provider: str = "openai",
        *,
        output_format: str = "png",
        frame_count: int = 9,
        frame_duration_ms: int = 200,
        background: str | None = None,
        image_task: str | None = None,
        api_protocol: str = "auto",
    ) -> ImageResult:
        provider = provider.strip().lower()
        if api_protocol not in IMAGE_API_PROTOCOLS:
            raise ValueError(f"unsupported image api_protocol: {api_protocol}")
        if output_format == "gif" and not supports_image_gif(provider, model):
            raise ValueError("GIF output requires an OpenAI GPT Image 2.6 model")
        if (background and background != "auto") or image_task:
            if not is_nano_banana_3_model(provider, model):
                raise ValueError("background and imageTask options require a Gemini Nano Banana 3 model")
        if api_protocol == "dashscope" or (api_protocol == "auto" and provider == "qwen" and _is_native_qwen_image_url(base_url)):
            return await self._generate_qwen_image(api_key, model, prompt, images, size, quality, base_url)
        if api_protocol == "gemini" or (api_protocol == "auto" and provider == "gemini" and _is_native_gemini_image_url(base_url)):
            return await self._generate_gemini_image(
                api_key, model, prompt, images, size, quality, base_url, background=background, image_task=image_task
            )
        if api_protocol == "xai" or (api_protocol == "auto" and provider == "grok" and _is_native_grok_image_url(base_url)):
            return await self._generate_grok_image(api_key, model, prompt, images, size, quality, base_url)
        if image_task:
            raise ValueError("upscale and svg_layering tasks require the native Gemini API endpoint")
        if api_protocol == "chat_completions":
            return await self._generate_chat_completions_image(api_key, model, prompt, images, base_url, provider)

        extra_body: dict[str, Any] = {}
        if output_format == "gif":
            extra_body.update(frame_count=frame_count, frame_duration_ms=frame_duration_ms)
        if background in {"transparent", "opaque"}:
            extra_body["background"] = background

        target_base = image_base_url_for("openai", base_url)
        client = AsyncOpenAI(
            api_key=api_key.strip(),
            base_url=target_base,
            timeout=GENERATION_TIMEOUT_SECONDS,
            max_retries=0,
        )
        files = []
        for name, data, mime_type in images:
            file = BytesIO(data)
            file.name = name
            files.append((name, file, mime_type))
        request_kwargs: dict[str, Any] = {}
        if _should_request_b64_json(target_base, model, output_format):
            request_kwargs["response_format"] = "b64_json"
        if extra_body:
            request_kwargs["extra_body"] = extra_body
        try:
            response = await client.images.edit(
                model=model.strip(),
                image=files,
                prompt=prompt.strip(),
                size=_openai_image_size("auto" if output_format == "gif" else size, base_url, output_format, model),
                quality=_openai_image_quality(quality),
                output_format=output_format,
                **request_kwargs,
            )
        except APIStatusError as exc:
            raise ValueError(f"provider status {exc.status_code}: {exc.response.text.strip()[:220]}") from exc
        except APIConnectionError as exc:
            cause = exc.__cause__ or exc
            raise ValueError(f"provider connection failed (host={urlparse(target_base).hostname}): {cause}") from exc

        return await _openai_image_result(response, output_format, fallback_base_url=target_base)

    async def _generate_chat_completions_image(
        self,
        api_key: str,
        model: str,
        prompt: str,
        images: list[tuple[str, bytes, str]],
        base_url: str = "",
        provider: str = "openai",
    ) -> ImageResult:
        """通过 OpenAI Chat Completions (/v1/chat/completions) 生图/垫图，兼容返回 images 数组、Markdown 图链或 base64 的中转站。"""
        target_base = base_url_for(provider if provider in CHAT_BASE_URLS else "openai", base_url)
        if images:
            user_content: Any = [{"type": "text", "text": prompt.strip()}]
            for _, data, mime_type in images:
                user_content.append({
                    "type": "image_url",
                    "image_url": {"url": f"data:{mime_type};base64,{base64.b64encode(data).decode('ascii')}"},
                })
        else:
            user_content = prompt.strip()
        payload = {"model": model.strip(), "messages": [{"role": "user", "content": user_content}]}
        headers = {"Authorization": f"Bearer {api_key.strip()}", "Content-Type": "application/json"}
        try:
            async with httpx.AsyncClient(timeout=GENERATION_TIMEOUT_SECONDS, follow_redirects=True) as client:
                response = await client.post(f"{target_base}/chat/completions", headers=headers, json=payload)
                if response.status_code >= 400:
                    raise ValueError(f"provider status {response.status_code}: {response.text.strip()[:220]}")
                body = response.json()
        except httpx.HTTPError as exc:
            raise ValueError(f"provider connection failed (host={urlparse(target_base).hostname}): {exc}") from exc

        choices = body.get("choices") or []
        message = choices[0].get("message") if choices and isinstance(choices[0], dict) else {}
        if not isinstance(message, dict):
            raise ValueError("empty chat completions image response")

        # 1) 优先读取结构化 message.images（OpenRouter / 新版中转格式）
        for item in message.get("images") or []:
            if isinstance(item, dict):
                url = str((item.get("image_url") or {}).get("url") or item.get("url") or "").strip()
                if url:
                    return await _openai_image_result(SimpleNamespace(data=[SimpleNamespace(b64_json=None, url=url)]), fallback_base_url=target_base)

        # 2) 解析 message.content 中的结构化 image_url / data URL / Markdown 图片链接
        content = message.get("content")
        text_parts: list[str] = []
        if isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "image_url":
                    url = str((part.get("image_url") or {}).get("url") or "").strip()
                    if url:
                        return await _openai_image_result(SimpleNamespace(data=[SimpleNamespace(b64_json=None, url=url)]), fallback_base_url=target_base)
                elif part.get("type") == "text" and part.get("text"):
                    text_parts.append(str(part["text"]))
        elif isinstance(content, str):
            text_parts.append(content)
        text = "\n".join(text_parts)

        data_match = re.search(r"data:image/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/=\s]+", text)
        if data_match:
            compact = re.sub(r"\s+", "", data_match.group(0))
            return await _openai_image_result(SimpleNamespace(data=[SimpleNamespace(b64_json=None, url=compact)]), fallback_base_url=target_base)

        md_match = re.search(r"!\[[^\]]*\]\((https?://[^)\s]+)\)", text)
        url_match = md_match or re.search(r"(https?://[^\s\"'<>)\]]+)", text)
        if url_match:
            return await _openai_image_result(SimpleNamespace(data=[SimpleNamespace(b64_json=None, url=url_match.group(1))]), fallback_base_url=target_base)

        raise ValueError("chat completions response contained no image URL or data")

    async def _generate_grok_image(
        self,
        api_key: str,
        model: str,
        prompt: str,
        images: list[tuple[str, bytes, str]],
        size: str,
        quality: str,
        base_url: str = "",
    ) -> ImageResult:
        """xAI's Imagine image API: OpenAI-shaped generation plus a JSON-only edit contract.

        Editing deliberately bypasses the OpenAI SDK — xAI documents that `images.edit()`
        is unsupported because the SDK sends multipart while the API expects JSON. The
        edit contract carries one source image, so only the first reference is sent;
        generation keeps the ratio/resolution vocabulary instead of OpenAI's size/quality.
        """
        base = image_base_url_for("grok", base_url)
        if images:
            _, data, mime_type = images[0]
            image_url = f"data:{mime_type};base64,{base64.b64encode(data).decode('ascii')}"
            async with httpx.AsyncClient(timeout=GENERATION_TIMEOUT_SECONDS, follow_redirects=True) as client:
                response = await client.post(
                    f"{base}/images/edits",
                    headers={"Authorization": f"Bearer {api_key.strip()}"},
                    json={
                        "model": model.strip(),
                        "prompt": prompt.strip(),
                        "image": {"url": image_url, "type": "image_url"},
                    },
                )
                try:
                    response.raise_for_status()
                except httpx.HTTPStatusError as exc:
                    raise ValueError(f"provider status {exc.response.status_code}: {exc.response.text.strip()[:220]}") from exc
                return await _openai_image_result(SimpleNamespace(data=[_grok_image_item(response.json())]))

        client = AsyncOpenAI(
            api_key=api_key.strip(),
            base_url=base,
            timeout=GENERATION_TIMEOUT_SECONDS,
            max_retries=0,
        )
        try:
            response = await client.images.generate(
                model=model.strip(),
                prompt=prompt.strip(),
                n=1,
                extra_body={
                    "aspect_ratio": _grok_image_aspect(size),
                    "resolution": _grok_image_resolution(quality),
                    "response_format": "url",
                },
            )
        except APIStatusError as exc:
            raise ValueError(f"provider status {exc.status_code}: {exc.response.text.strip()[:220]}") from exc
        return await _openai_image_result(response, fallback_base_url=base)

    async def _generate_gemini_image(
        self,
        api_key: str,
        model: str,
        prompt: str,
        images: list[tuple[str, bytes, str]],
        aspect_ratio: str,
        image_size: str,
        base_url: str = "",
        *,
        background: str | None = None,
        image_task: str | None = None,
    ) -> ImageResult:
        cleaned_prompt = prompt.strip()
        input_parts: list[Any] = []
        if cleaned_prompt or not images:
            input_parts.append(types.Part.from_text(text=cleaned_prompt or "Upscale this image"))
        input_parts.extend(
            types.Part.from_bytes(data=data, mime_type=mime_type)
            for _, data, mime_type in images
        )
        image_config: dict[str, Any] = {}
        resolved_size = _gemini_image_size(image_size, model)
        if resolved_size:
            image_config["image_size"] = resolved_size
        # UPSCALE 任务需省略 aspect_ratio 以保持原图比例；同时过滤 Gemini 不支持的比例（如 9:21）。
        if image_task != "upscale" and aspect_ratio in GEMINI_IMAGE_ASPECT_RATIOS:
            image_config["aspect_ratio"] = aspect_ratio
        if background in {"transparent", "opaque"}:
            image_config["background"] = background.upper()
        if image_task == "upscale":
            image_config["task"] = "UPSCALE"
        elif image_task == "svg_layering":
            image_config["task"] = "SVG_LAYERING"

        target_base = image_base_url_for("gemini", base_url)
        client = genai.Client(
            api_key=api_key.strip(),
            http_options={
                "base_url": target_base,
                # google-genai 3.x defaults Developer API calls to v1; image generation models
                # and imageConfig/responseModalities require v1beta.
                "api_version": "v1beta",
                "timeout": GENERATION_TIMEOUT_SECONDS * 1000,
            },
        )
        config_kwargs: dict[str, Any] = {"response_modalities": ["TEXT", "IMAGE"]}
        if image_config:
            config_kwargs["image_config"] = types.ImageConfig(**image_config)
        try:
            response = await client.aio.models.generate_content(
                model=model.strip(),
                contents=input_parts,
                config=types.GenerateContentConfig(**config_kwargs),
            )
        except (httpx.HTTPError, httpx2.HTTPError) as exc:
            raise ValueError(f"provider connection failed (host={urlparse(target_base).hostname}): {exc}") from exc
        finally:
            await client.aio.aclose()

        svg_bytes: bytes | None = None
        first_raster: tuple[bytes, str] | None = None
        text_chunks: list[str] = []
        for part in response.parts or []:
            image = getattr(part, "inline_data", None)
            if image and image.data:
                data = base64.b64decode(image.data) if isinstance(image.data, str) else image.data
                mime_type = str(image.mime_type or "image/png").split(";", 1)[0].strip().lower()
                if mime_type == "image/svg+xml":
                    if svg_bytes is None:
                        svg_bytes = data
                elif first_raster is None:
                    first_raster = (data, mime_type)
            elif getattr(part, "text", None):
                text_chunks.append(str(part.text))

        if image_task == "svg_layering":
            if svg_bytes is not None:
                return ImageResult(
                    data=svg_bytes,
                    format="svg",
                    preview_data=first_raster[0] if first_raster else None,
                )
            combined_text = "\n".join(text_chunks)
            svg_match = re.search(r"<svg\b[^>]*>.*?</svg>", combined_text, re.DOTALL | re.IGNORECASE)
            if svg_match:
                return ImageResult(
                    data=svg_match.group(0).encode("utf-8"),
                    format="svg",
                    preview_data=first_raster[0] if first_raster else None,
                )

        if first_raster is not None:
            return ImageResult(data=first_raster[0], format=_image_format_from_mime(first_raster[1]))
        if svg_bytes is not None:
            return ImageResult(data=svg_bytes, format="svg")
        raise ValueError("empty image response")

    async def _generate_qwen_image(
        self,
        api_key: str,
        model: str,
        prompt: str,
        images: list[tuple[str, bytes, str]],
        aspect_ratio: str,
        resolution: str,
        base_url: str = "",
    ) -> ImageResult:
        content = [
            {"image": f"data:{mime_type};base64,{base64.b64encode(data).decode('ascii')}"}
            for _, data, mime_type in images
        ]
        content.append({"text": prompt.strip()})
        payload = {
            "model": model.strip(),
            "input": {"messages": [{"role": "user", "content": content}]},
            "parameters": {"n": 1, "size": _qwen_image_size(aspect_ratio, resolution, bool(images), model), "watermark": False},
        }
        headers = {"Authorization": f"Bearer {api_key.strip()}", "X-DashScope-Async": "enable"}
        base = image_base_url_for("qwen", base_url)
        if is_native_dashscope_host(urlparse(base).hostname):
            response = await asyncio.to_thread(
                ImageGeneration.async_call,
                model=model.strip(), api_key=api_key.strip(), messages=payload["input"]["messages"],
                n=1, size=payload["parameters"]["size"], watermark=False, base_address=base,
            )
            if getattr(response, "status_code", 200) != 200:
                raise ValueError(f"Qwen image task creation failed: {getattr(response, 'message', '') or getattr(response, 'code', '')}")
            response = await asyncio.to_thread(
                ImageGeneration.wait, response, api_key=api_key.strip(), wait_timeout=GENERATION_TIMEOUT_SECONDS, base_address=base
            )
            if getattr(response, "status_code", 200) != 200:
                raise ValueError(f"Qwen image task failed: {getattr(response, 'message', '') or getattr(response, 'code', '')}")
            output = getattr(response, "output", None) or {}
            status = str(output.get("task_status") or "").upper()
            if status and status != "SUCCEEDED":
                raise ValueError(f"Qwen image task {status.lower()}: {output.get('message') or output.get('code') or ''}")
            url = _qwen_image_url(output)
            if not url:
                raise ValueError("Qwen image task succeeded without an image URL")
            async with httpx.AsyncClient(timeout=GENERATION_TIMEOUT_SECONDS, follow_redirects=True) as client:
                image_response = await client.get(url)
                image_response.raise_for_status()
                return ImageResult(image_response.content, _image_format_from_mime(image_response.headers.get("content-type", "image/png").split(";", 1)[0]))
        async with httpx.AsyncClient(timeout=GENERATION_TIMEOUT_SECONDS, follow_redirects=True) as client:
            response = await client.post(f"{base}/services/aigc/image-generation/generation", headers=headers, json=payload)
            response.raise_for_status()
            task_id = str(response.json().get("output", {}).get("task_id") or "")
            if not task_id:
                raise ValueError("Qwen image task creation returned no task id")
            deadline = time.monotonic() + GENERATION_TIMEOUT_SECONDS
            while time.monotonic() < deadline:
                await asyncio.sleep(POLL_INTERVAL_SECONDS)
                task_response = await client.get(f"{base}/tasks/{task_id}", headers={"Authorization": headers["Authorization"]})
                task_response.raise_for_status()
                output = task_response.json().get("output", {})
                status = str(output.get("task_status") or "").upper()
                if status == "SUCCEEDED":
                    url = _qwen_image_url(output)
                    if not url:
                        raise ValueError("Qwen image task succeeded without an image URL")
                    image_response = await client.get(url)
                    image_response.raise_for_status()
                    return ImageResult(image_response.content, _image_format_from_mime(image_response.headers.get("content-type", "image/png").split(";", 1)[0]))
                if status in {"FAILED", "CANCELED", "UNKNOWN"}:
                    raise ValueError(f"Qwen image task {status.lower()}: {output.get('message') or output.get('code') or ''}")
            raise TimeoutError("Qwen image generation timed out")
