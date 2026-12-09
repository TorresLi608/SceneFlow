import assert from "node:assert/strict";
import test from "node:test";

// @ts-expect-error Node's type stripping executes this TypeScript source directly.
import { MAX_IMAGE_BYTES, compressImageFile, replaceFileExtension, searchHighClarityCompression } from "./image-file.ts";

test("images at or under 10MB pass through untouched without re-encoding", async () => {
  const payload = new Uint8Array(1024);
  const file = new File([payload], "photo.png", { type: "image/png" });
  const result = await compressImageFile(file);

  assert.equal(result.ok, true);
  if (result.ok) {
    assert.equal(result.compressed, false);
    assert.equal(result.file, file);
    assert.equal(result.originalBytes, 1024);
    assert.equal(result.finalBytes, 1024);
  }
});

test("unsupported types are rejected unless acceptAnyImage is enabled", async () => {
  const gif = new File([new Uint8Array(64)], "anim.gif", { type: "image/gif" });
  const strictResult = await compressImageFile(gif);
  assert.deepEqual(strictResult, { ok: false, reason: "unsupported" });

  const chatResult = await compressImageFile(gif, { acceptAnyImage: true });
  assert.equal(chatResult.ok, true);
});

test("clarity-first search keeps full resolution and picks the highest quality under limit", async () => {
  const calls: Array<{ width: number; height: number; mimeType: string; quality: number }> = [];
  const result = await searchHighClarityCompression({
    width: 4000,
    height: 3000,
    maxBytes: MAX_IMAGE_BYTES,
    preferredMimeTypes: ["image/jpeg"],
    encode: async (width, height, mimeType, quality) => {
      calls.push({ width, height, mimeType, quality });
      // 模拟：4000x3000 在 quality=0.90 时恰好等于 10MB，高于 0.90 则超出上限。
      const ratio = (width * height) / (4000 * 3000);
      const size = Math.round(ratio * MAX_IMAGE_BYTES * (quality / 0.9));
      return { width, height, mimeType, quality, size };
    },
  });

  assert.ok(result);
  assert.equal(result.width, 4000);
  assert.equal(result.height, 3000);
  assert.ok(result.size <= MAX_IMAGE_BYTES);
  // 应通过二分搜索停在接近 0.90 的高质量，而不是直接掉到 0.82。
  assert.ok(result.quality >= 0.89 && result.quality <= 0.91, `unexpected quality ${result.quality}`);
  assert.ok(calls.every((call) => call.width === 4000 && call.height === 3000));
});

test("gentle downscaling activates only when floor quality at full resolution still exceeds limit", async () => {
  const result = await searchHighClarityCompression({
    width: 8000,
    height: 6000,
    maxBytes: MAX_IMAGE_BYTES,
    preferredMimeTypes: ["image/jpeg"],
    encode: async (width, height, mimeType, quality) => {
      // 模拟超大图：满分辨率即使 0.82 也有 ~15MB，需温和缩放但保持高质量。
      const areaRatio = (width * height) / (8000 * 6000);
      const size = Math.round(areaRatio * (10_000_000 + quality * 10_000_000));
      return { width, height, mimeType, quality, size };
    },
  });

  assert.ok(result);
  assert.ok(result.size <= MAX_IMAGE_BYTES);
  assert.ok(result.width < 8000 && result.width >= 5000, `unexpected width ${result.width}`);
  // 缩放后依然保持高画质下限以上，避免糊图。
  assert.ok(result.quality >= 0.82, `unexpected quality ${result.quality}`);
});

test("falls back to jpeg when browser cannot lossy-encode webp for transparent images", async () => {
  const result = await searchHighClarityCompression({
    width: 3000,
    height: 3000,
    maxBytes: MAX_IMAGE_BYTES,
    preferredMimeTypes: ["image/webp", "image/jpeg"],
    encode: async (width, height, mimeType, quality) => {
      if (mimeType === "image/webp") {
        // 模拟旧浏览器不支持 WebP 编码，静默返回超大的 PNG。
        return { width, height, mimeType: "image/png", quality, size: 15 * 1024 * 1024 };
      }
      return { width, height, mimeType, quality, size: Math.round(4_000_000 * quality) };
    },
  });

  assert.ok(result);
  assert.equal(result.mimeType, "image/jpeg");
  assert.equal(result.width, 3000);
  assert.equal(result.quality, 0.95);
});

test("replaces file extension cleanly to match compressed mime type", () => {
  assert.equal(replaceFileExtension("poster.png", "image/jpeg"), "poster.jpg");
  assert.equal(replaceFileExtension("avatar.jpeg", "image/jpeg"), "avatar.jpeg");
  assert.equal(replaceFileExtension("cutout.png", "image/webp"), "cutout.webp");
  assert.equal(replaceFileExtension("noext", "image/jpeg"), "noext.jpg");
});
