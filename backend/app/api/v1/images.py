from __future__ import annotations

import asyncio
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query

from app.core.database import db
from app.api.deps import current_user_id
from app.llms.registry import models
from app.llms.router import GEMINI_IMAGE_ASPECT_RATIOS, is_nano_banana_3_model, supports_gemini_512_image_size, supports_image_gif
from app.schemas.serializers import generation_record_json
from app.services.artifact_service import MAX_UPLOAD_IMAGE_BYTES, decode_image_data_url
from app.services.config_service import active_model_config, official_model_config_any, user_model_config_any
from app.services.generation_record_service import delete_generation_record, list_image_history_page, save_generation_record
from app.services.image_thumbnail_service import create_image_thumbnail
from app.services.media_service import MAX_COMPRESSIBLE_IMAGE_BYTES, compress_image_preserving_clarity
from app.services.system_setting_service import retention_days
from app.services.usage_service import record_usage, require_model_balance


router = APIRouter(prefix="/api/images", tags=["images"])

QUALITY = {"1K": "low", "2K": "medium", "4K": "high"}
RATIOS = {"auto", "1:1", "2:3", "3:2", "3:4", "4:3", "16:9", "9:16", "21:9", "9:21"}
VALID_BACKGROUNDS = {"auto", "transparent", "opaque"}
VALID_IMAGE_TASKS = {"", "generate", "upscale", "svg_layering"}


def parse_reference(value: dict[str, Any], index: int) -> tuple[str, bytes, str]:
    try:
        data, mime_type, ext = decode_image_data_url(
            str(value.get("data", "")),
            maximum=MAX_COMPRESSIBLE_IMAGE_BYTES,
        )
        # 前端已优先完成压缩；若直调接口传入超过 10MB 的图片，后端同样按保清晰度策略兜底压缩。
        if len(data) > MAX_UPLOAD_IMAGE_BYTES:
            data, mime_type, ext = compress_image_preserving_clarity(
                data,
                mime_type,
                limit=MAX_UPLOAD_IMAGE_BYTES,
            )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    name = str(value.get("name") or f"reference-{index}.{ext}")[:120]
    return name, data, mime_type


def persist_image(
    user_id: int,
    config: dict[str, Any],
    data: bytes,
    ext: str,
    *,
    prompt: str,
    source: str,
    options: dict[str, Any],
    preview_data: bytes | None = None,
) -> dict[str, Any]:
    """Store the result on the account's history and return its wire shape (with a signed URL)."""
    ext = "jpg" if ext.lower() in {"jpg", "jpeg"} else ext.lower()
    ext = ext if ext in {"png", "jpg", "webp", "gif", "svg"} else "png"
    media_type = "image/jpeg" if ext == "jpg" else "image/svg+xml" if ext == "svg" else f"image/{ext}"
    thumbnail = create_image_thumbnail(preview_data or data) if (preview_data or ext != "svg") else None
    with db() as session:
        record = save_generation_record(
            session, user_id, "image", data, f"generated-image.{ext}", media_type, prompt=prompt, config=config, source=source, options=options, thumbnail=thumbnail
        )
        return generation_record_json(record)


@router.get("/history")
def list_image_history(
    user_id: int = Depends(current_user_id),
    limit: int = Query(20, ge=1, le=50),
    cursor: str | None = Query(None, min_length=1, max_length=512),
) -> dict[str, Any]:
    """The account's image results plus the admin retention window for images (0 = kept forever).

    The window rides along so the panel can warn that rows expire, without a separate
    request or exposing the admin endpoint to members. Each item has an original `url`
    and a `thumbnailUrl` for its stored 128px WebP derivative (null for older results or
    failed derivatives). Listing never creates thumbnails. Pages default to 20 items
    (maximum 50); pass `nextCursor` as `cursor` to continue. A null `nextCursor` ends the list.
    """
    with db() as session:
        items, next_cursor = list_image_history_page(session, user_id, limit, cursor)
        return {
            "items": [generation_record_json(item) for item in items],
            "retentionDays": retention_days(session, "image"),
            "nextCursor": next_cursor,
        }


@router.delete("/history/{record_id}", status_code=204)
def delete_image_history(record_id: str, user_id: int = Depends(current_user_id)) -> None:
    with db() as session:
        delete_generation_record(session, user_id, "image", record_id)


@router.post("/generate")
async def generate_image(payload: dict[str, Any], user_id: int = Depends(current_user_id)) -> dict[str, Any]:
    """Generate a PNG/SVG image, or a GPT Image 2.6 GIF using outputFormat="gif".

    GIF-only frameCount defaults to 9 (2–16); frameDurationMs defaults to 200
    (20–2000, in steps of 10 ms). GIF uses auto size on OpenAI, 1024x1024 on relays.
    Gemini Nano Banana 3 additionally supports resolution 512/8K, background
    (auto/transparent/opaque), and imageTask (upscale/svg_layering).
    """
    prompt = str(payload.get("prompt") or "").strip()
    references = payload.get("references") if isinstance(payload.get("references"), list) else []

    raw_task = str(payload.get("imageTask") or "").strip().lower()
    if raw_task not in VALID_IMAGE_TASKS:
        raise HTTPException(400, "imageTask must be generate, upscale, or svg_layering")
    image_task = raw_task if raw_task in {"upscale", "svg_layering"} else None

    if image_task == "upscale":
        if not references:
            raise HTTPException(400, "upscale task requires at least one reference image")
    elif not prompt:
        raise HTTPException(400, "prompt is required")

    config_id = payload.get("configId")
    official_config_id = payload.get("officialConfigId")
    with db() as session:
        if official_config_id:
            config = official_model_config_any(session, int(official_config_id), ("image", "general"), "图片生成")
        elif config_id:
            config = user_model_config_any(session, user_id, int(config_id), ("image", "general"), "图片生成")
        else:
            config = active_model_config(session, user_id, "image", "图片生成")
        require_model_balance(session, user_id, config)

    maximum = int(config.get("imageMaxReferenceImages", 4))
    if len(references) > maximum:
        raise HTTPException(400, f"selected model accepts at most {maximum} reference images")

    if config["provider"] not in {"openai", "gemini", "qwen", "grok"}:
        raise HTTPException(400, "image generation currently only supports provider openai/gemini/qwen/grok")

    is_nb3 = is_nano_banana_3_model(config["provider"], config["model"])

    raw_background = str(payload.get("background") or "auto").strip().lower()
    if raw_background not in VALID_BACKGROUNDS:
        raise HTTPException(400, "background must be auto, transparent, or opaque")
    if (raw_background != "auto" or image_task) and not is_nb3:
        raise HTTPException(400, "background and imageTask options require a Gemini Nano Banana 3 model")

    output_format = payload.get("outputFormat", "png")
    if output_format not in ("png", "gif"):
        raise HTTPException(400, "outputFormat must be png or gif")
    animation: dict[str, Any] = {}
    if output_format == "gif":
        if not supports_image_gif(config["provider"], config["model"]):
            raise HTTPException(400, "GIF output requires an OpenAI GPT Image 2.6 model")
        frame_count = payload.get("frameCount", 9)
        frame_duration = payload.get("frameDurationMs", 200)
        if type(frame_count) is not int or not 2 <= frame_count <= 16:
            raise HTTPException(400, "frameCount must be an integer between 2 and 16")
        if type(frame_duration) is not int or not 20 <= frame_duration <= 2000 or frame_duration % 10:
            raise HTTPException(400, "frameDurationMs must be 20–2000 in steps of 10 ms")
        animation = {"output_format": "gif", "frame_count": frame_count, "frame_duration_ms": frame_duration}
    elif "frameCount" in payload or "frameDurationMs" in payload:
        raise HTTPException(400, "animation fields require outputFormat=gif")

    ratio = str(payload.get("ratio") or "auto")
    if output_format == "gif" or image_task == "upscale":
        ratio = "auto"
    elif config["provider"] == "gemini" and ratio != "auto" and ratio not in GEMINI_IMAGE_ASPECT_RATIOS:
        ratio = "auto"
    resolution = str(payload.get("resolution") or "2K").strip()
    if resolution.upper() in {"1K", "2K", "4K", "8K"}:
        resolution = resolution.upper()
    if resolution == "8K" and not is_nano_banana_3_model(config["provider"], config["model"]):
        raise HTTPException(400, "8K resolution requires a Gemini Nano Banana 3 model")
    if resolution == "512" and not supports_gemini_512_image_size(config["provider"], config["model"]):
        raise HTTPException(400, "512 resolution requires a compatible Gemini image model")
    # 比例词汇原样交给 router，由它按供应商和模型映射：xAI 的 aspect_ratio、Gemini 的 image config、
    # Wan 的像素尺寸，以及 OpenAI（GPT Image 2.x 按真实比例，旧模型沿用 3 档尺寸）。
    size = ratio if config["provider"] in {"gemini", "qwen", "grok"} or ratio in RATIOS else "auto"
    quality = resolution if config["provider"] in {"gemini", "qwen", "grok"} else QUALITY.get(resolution, "medium")
    extra_options: dict[str, Any] = {**animation}
    api_protocol = str(config.get("apiProtocol") or "auto")
    if api_protocol != "auto":
        extra_options["api_protocol"] = api_protocol
    if raw_background != "auto":
        extra_options["background"] = raw_background
    if image_task:
        extra_options["image_task"] = image_task
    started_at = time.monotonic()
    try:
        if references:
            images = await asyncio.to_thread(
                lambda: [parse_reference(item, index + 1) for index, item in enumerate(references)]
            )
            result = await models.edit_image(config["apiKey"], config["model"], prompt, images, size, quality, config.get("baseUrl", ""), config["provider"], **extra_options)
        else:
            result = await models.generate_image(config["apiKey"], config["model"], prompt, size, quality, config.get("baseUrl", ""), config["provider"], **extra_options)
    except Exception as exc:
        raise HTTPException(502, "AI 图片生成失败：" + str(exc)[:220]) from exc
    record_usage(user_id, config, "image", started_at, quantity=1)

    source = "image-to-image" if references else "text-to-image"
    options: dict[str, Any] = {"resolution": resolution, "ratio": ratio, "outputFormat": result.format}
    if animation:
        options.update(frameCount=frame_count, frameDurationMs=frame_duration)
    if raw_background != "auto":
        options["background"] = raw_background
    if image_task:
        options["imageTask"] = image_task
    record = await asyncio.to_thread(
        persist_image,
        user_id,
        config,
        result.data,
        result.format,
        prompt=prompt,
        source=source,
        options=options,
        preview_data=getattr(result, "preview_data", None),
    )
    return {
        "image": {
            "url": record["url"],
            "model": config["model"],
            "source": source,
        },
        "history": record,
    }
