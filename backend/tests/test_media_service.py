"""Contact sheets: the size and layout guarantees the reference pipeline depends on."""

from __future__ import annotations

from io import BytesIO

from PIL import Image

from app.services.media_service import (
    DEFAULT_CELL_WIDTH,
    LABEL_HEIGHT,
    SheetCell,
    compress_image_preserving_clarity,
    compress_under,
    grid_columns,
    merge_images,
)


def _png(width: int, height: int, color: tuple[int, int, int] = (200, 30, 30)) -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (width, height), color).save(buffer, format="PNG")
    return buffer.getvalue()


def _noisy_jpeg(width: int, height: int) -> bytes:
    """Incompressible content, so a size test exercises the real shrink path."""
    image = Image.frombytes("RGB", (width, height), bytes((index * 7919) % 256 for index in range(width * height * 3)))
    buffer = BytesIO()
    image.save(buffer, format="JPEG", quality=100, subsampling=0)
    return buffer.getvalue()


def test_sources_are_scaled_to_one_width_before_tiling() -> None:
    """The whole point of pre-scaling: a 4K source must not enter the sheet at 4K."""
    sheet = merge_images(
        [SheetCell(_png(3840, 2160), "青年"), SheetCell(_png(512, 512), "幼年")],
        columns=2,
    )

    image = Image.open(BytesIO(sheet))
    assert image.width == 2 * DEFAULT_CELL_WIDTH


def test_a_smaller_source_is_not_upscaled() -> None:
    """Enlarging buys bytes, not detail, so the cell keeps its source's height."""
    sheet = Image.open(BytesIO(merge_images([SheetCell(_png(320, 240), "道具")], columns=1)))

    assert sheet.width == DEFAULT_CELL_WIDTH
    # Row height follows the tallest source. Had the 240px image been stretched to the
    # 1080px cell width, this would be 810 + the label band instead.
    assert sheet.height == 240 + LABEL_HEIGHT


def test_the_grid_stays_roughly_square() -> None:
    assert grid_columns(0) == 1
    assert grid_columns(1) == 1
    assert grid_columns(4) == 2
    assert grid_columns(9) == 3
    assert grid_columns(10) == 4


def test_rows_wrap_when_no_column_count_is_given() -> None:
    cells = [SheetCell(_png(400, 400), f"角色{index}") for index in range(4)]

    sheet = Image.open(BytesIO(merge_images(cells)))

    # Four cells fall into 2x2, so the sheet is two cells wide rather than one long strip.
    assert sheet.width == 2 * DEFAULT_CELL_WIDTH


def test_an_oversized_sheet_is_compressed_under_the_ceiling() -> None:
    limit = 200 * 1024
    cells = [SheetCell(_noisy_jpeg(1600, 1600), f"角色{index}") for index in range(4)]

    sheet = merge_images(cells, columns=2, limit=limit)

    assert len(sheet) <= limit
    # Still a valid image after the shrink, not a truncated buffer.
    assert Image.open(BytesIO(sheet)).width > 0


def test_content_already_under_the_ceiling_is_returned_untouched() -> None:
    data = _png(64, 64)

    assert compress_under(data, limit=10 * 1024 * 1024) is data


def test_an_undecodable_cell_is_skipped_rather_than_failing_the_batch() -> None:
    """One broken portrait must not cost the user every other reference in the sheet."""
    sheet = merge_images(
        [SheetCell(b"not-an-image", "坏图"), SheetCell(_png(400, 400), "好图")],
        columns=1,
    )

    assert Image.open(BytesIO(sheet)).width == DEFAULT_CELL_WIDTH


def test_merging_nothing_readable_is_an_error() -> None:
    try:
        merge_images([SheetCell(b"not-an-image", "坏图")])
    except ValueError as exc:
        assert "no readable images" in str(exc)
    else:
        raise AssertionError("expected a sheet of only-broken images to fail")


def test_transparency_is_flattened_instead_of_turning_black() -> None:
    buffer = BytesIO()
    Image.new("RGBA", (200, 200), (255, 0, 0, 0)).save(buffer, format="PNG")

    sheet = Image.open(BytesIO(merge_images([SheetCell(buffer.getvalue(), "透明")], columns=1)))

    # The fully transparent source composites onto the white sheet, not onto black.
    pixel = sheet.convert("RGB").getpixel((DEFAULT_CELL_WIDTH // 2, 100))
    assert all(channel > 200 for channel in pixel), pixel


def test_clarity_compression_preserves_resolution_and_transparency() -> None:
    # 未超限的图片原样返回，不做重编码。
    small = _png(64, 64)
    same_data, same_mime, same_ext = compress_image_preserving_clarity(small, "image/png", limit=10 * 1024 * 1024)
    assert same_data is small and same_mime == "image/png" and same_ext == "png"

    # 超限的常规细节 PNG 优先保留原分辨率并转为高清晰度 JPEG。
    photo = Image.new("RGB", (900, 700))
    photo_pixels = photo.load()
    assert photo_pixels is not None
    for y in range(700):
        for x in range(900):
            photo_pixels[x, y] = ((x * 255) // 900, (y * 255) // 700, ((x + y) * 3) % 256)
    png_buf = BytesIO()
    photo.save(png_buf, format="PNG", compress_level=0)
    big_png = png_buf.getvalue()
    # 设定上限小于无损 PNG 体积、大于高质量 JPEG 体积，验证保留 900x700 原尺寸。
    limit = len(big_png) // 3
    compressed, mime, ext = compress_image_preserving_clarity(big_png, "image/png", limit=limit)
    assert len(compressed) <= limit
    assert mime == "image/jpeg" and ext == "jpg"
    decoded = Image.open(BytesIO(compressed))
    assert decoded.size == (900, 700)

    # 含透明通道的超限 PNG 优先保留为 WebP 透明图。
    alpha_img = Image.new("RGBA", (600, 600), (0, 0, 0, 0))
    for x in range(100, 500):
        for y in range(100, 500):
            alpha_img.putpixel((x, y), ((x * 7) % 256, (y * 13) % 256, ((x + y) * 5) % 256, 200))
    alpha_buf = BytesIO()
    alpha_img.save(alpha_buf, format="PNG", compress_level=0)
    big_alpha = alpha_buf.getvalue()
    alpha_limit = len(big_alpha) // 3
    alpha_compressed, alpha_mime, alpha_ext = compress_image_preserving_clarity(big_alpha, "image/png", limit=alpha_limit)
    assert len(alpha_compressed) <= alpha_limit
    assert alpha_mime == "image/webp" and alpha_ext == "webp"
    alpha_decoded = Image.open(BytesIO(alpha_compressed))
    assert alpha_decoded.mode == "RGBA"

    # 极紧上限（高熵噪点图）触发温和缩放后仍能收敛到上限以内。
    noisy_buf = BytesIO()
    Image.open(BytesIO(_noisy_jpeg(900, 700))).save(noisy_buf, format="PNG")
    tight_compressed, _, _ = compress_image_preserving_clarity(noisy_buf.getvalue(), "image/png", limit=40_000)
    assert len(tight_compressed) <= 40_000
    tight_decoded = Image.open(BytesIO(tight_compressed))
    assert tight_decoded.width > 0 and tight_decoded.width < 900


if __name__ == "__main__":
    test_sources_are_scaled_to_one_width_before_tiling()
    test_a_smaller_source_is_not_upscaled()
    test_the_grid_stays_roughly_square()
    test_rows_wrap_when_no_column_count_is_given()
    test_an_oversized_sheet_is_compressed_under_the_ceiling()
    test_content_already_under_the_ceiling_is_returned_untouched()
    test_an_undecodable_cell_is_skipped_rather_than_failing_the_batch()
    test_merging_nothing_readable_is_an_error()
    test_transparency_is_flattened_instead_of_turning_black()
    test_clarity_compression_preserves_resolution_and_transparency()
    print("test_media_service ok")
