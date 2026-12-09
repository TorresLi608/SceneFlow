/**
 * 前端图片读取与高清自动压缩工具。
 *
 * 项目内所有前端上传图片（参考图垫图、智能对话图片附件、项目封面、角色/道具设定图）
 * 均以 data URL 传给后端。10MB 以内的图片原样透传；超过 10MB 时在浏览器端按“保清晰度优先”
 * 策略自动压缩到 10MB 以内：优先保留原始分辨率并二分搜索高质量参数，仅在高质量档位仍超限时
 * 才配合高质量重采样温和缩放，且保留透明通道。
 */

/** 与后端 `artifact_service.decode_image_data_url` 保持一致的 10MB 上限。 */
export const MAX_IMAGE_BYTES = 10 * 1024 * 1024;
export const IMAGE_TYPES = ["image/png", "image/jpeg", "image/webp"];

const HIGH_CLARITY_MAX_QUALITY = 0.95;
const HIGH_CLARITY_RESIZE_MAX_QUALITY = 0.94;
const HIGH_CLARITY_MIN_QUALITY = 0.82;
const FALLBACK_QUALITIES = [0.74, 0.66, 0.58] as const;
const MAX_CANVAS_EDGE = 16_384;
const MIN_RESIZE_EDGE = 320;
const ALPHA_PROBE_MAX_EDGE = 512;

export type ImageReadError = "unsupported" | "too-large" | "unreadable";

export interface ImagePrepareOptions {
  maxBytes?: number;
  /** 为 true 时允许任意 `image/*` 类型（用于智能对话附件）；默认仅限 PNG/JPEG/WebP。 */
  acceptAnyImage?: boolean;
}

export type ImageCompressResult =
  | {
      ok: true;
      file: File;
      compressed: boolean;
      originalBytes: number;
      finalBytes: number;
    }
  | { ok: false; reason: ImageReadError };

export type ImageReadResult =
  | {
      ok: true;
      dataUrl: string;
      file: File;
      name: string;
      compressed: boolean;
      originalBytes: number;
      finalBytes: number;
    }
  | { ok: false; reason: ImageReadError };

export interface EncodedImageCandidate {
  size: number;
  mimeType: string;
}

export interface CompressionSearchParams<T extends EncodedImageCandidate> {
  width: number;
  height: number;
  maxBytes: number;
  preferredMimeTypes: readonly string[];
  encode: (width: number, height: number, mimeType: string, quality: number) => Promise<T | null>;
}

interface DecodedImageSource {
  width: number;
  height: number;
  draw: (ctx: CanvasRenderingContext2D, width: number, height: number) => void;
  dispose: () => void;
}

function readDataURL(blob: Blob) {
  return new Promise<string>((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result));
    reader.onerror = () => reject(reader.error ?? new Error("read failed"));
    reader.readAsDataURL(blob);
  });
}

function isSupportedImageType(mimeType: string, acceptAnyImage: boolean): boolean {
  const normalized = mimeType.trim().toLowerCase();
  if (acceptAnyImage) {
    return normalized.startsWith("image/");
  }
  return IMAGE_TYPES.includes(normalized);
}

/** 根据压缩后的实际 MIME 类型更新文件扩展名，避免扩展名与内容格式不一致。 */
export function replaceFileExtension(name: string, mimeType: string): string {
  const normalized = mimeType.trim().toLowerCase();
  const targetExt =
    normalized === "image/jpeg"
      ? ".jpg"
      : normalized === "image/webp"
        ? ".webp"
        : normalized === "image/png"
          ? ".png"
          : "";
  if (!targetExt) {
    return name;
  }
  const lower = name.toLowerCase();
  if (
    (targetExt === ".jpg" && (lower.endsWith(".jpg") || lower.endsWith(".jpeg"))) ||
    lower.endsWith(targetExt)
  ) {
    return name;
  }
  const dotIndex = name.lastIndexOf(".");
  if (dotIndex > 0) {
    return `${name.slice(0, dotIndex)}${targetExt}`;
  }
  return `${name}${targetExt}`;
}

function clampInitialDimensions(width: number, height: number): { width: number; height: number } {
  const maxEdge = Math.max(width, height);
  if (maxEdge <= MAX_CANVAS_EDGE) {
    return { width, height };
  }
  const ratio = MAX_CANVAS_EDGE / maxEdge;
  return {
    width: Math.max(1, Math.round(width * ratio)),
    height: Math.max(1, Math.round(height * ratio)),
  };
}

function nextScaledDimensions(
  width: number,
  height: number,
  scale: number
): { width: number; height: number } | null {
  const minW = Math.min(width, MIN_RESIZE_EDGE);
  const minH = Math.min(height, MIN_RESIZE_EDGE);
  let nextW = Math.max(minW, Math.round(width * scale));
  let nextH = Math.max(minH, Math.round(height * scale));
  // 保证每次缩放至少缩小 1 像素，避免大尺寸四舍五入后原地踏步。
  if (nextW === width && width > minW) {
    nextW = width - 1;
  }
  if (nextH === height && height > minH) {
    nextH = height - 1;
  }
  if (nextW === width && nextH === height) {
    return null;
  }
  return { width: nextW, height: nextH };
}

/**
 * 纯函数压缩搜索算法：优先原分辨率 + 二分查找最高可用质量，尽量保留细节清晰度；
 * 仅当高质量下限仍超限时，按字节比估算温和缩放并继续保持高质量编码。
 */
export async function searchHighClarityCompression<T extends EncodedImageCandidate>({
  width,
  height,
  maxBytes,
  preferredMimeTypes,
  encode,
}: CompressionSearchParams<T>): Promise<T | null> {
  if (width <= 0 || height <= 0 || maxBytes <= 0) {
    return null;
  }

  const initial = clampInitialDimensions(width, height);

  const findAtResolution = async (
    targetW: number,
    targetH: number,
    mimeType: string,
    maxQ: number,
    minQ: number,
    searchSteps: number
  ): Promise<{ hit: T | null; lastSize: number | null; unsupportedMime: boolean }> => {
    const top = await encode(targetW, targetH, mimeType, maxQ);
    if (!top || top.size <= 0) {
      return { hit: null, lastSize: null, unsupportedMime: false };
    }
    if (top.size <= maxBytes) {
      return { hit: top, lastSize: top.size, unsupportedMime: false };
    }
    // 某些浏览器不支持 WebP 编码，会静默回退成无损 PNG；此时跳过质量二分直接切换候选格式。
    if (top.mimeType.toLowerCase() !== mimeType.toLowerCase()) {
      return { hit: null, lastSize: top.size, unsupportedMime: true };
    }

    const floor = await encode(targetW, targetH, mimeType, minQ);
    if (!floor || floor.size <= 0) {
      return { hit: null, lastSize: top.size, unsupportedMime: false };
    }
    if (floor.size > maxBytes) {
      return { hit: null, lastSize: floor.size, unsupportedMime: false };
    }

    let low = minQ;
    let high = maxQ;
    let best = floor;
    for (let step = 0; step < searchSteps; step += 1) {
      const mid = Math.round(((low + high) / 2) * 1000) / 1000;
      if (mid <= low || mid >= high) {
        break;
      }
      const candidate = await encode(targetW, targetH, mimeType, mid);
      if (candidate && candidate.size > 0 && candidate.size <= maxBytes) {
        best = candidate;
        low = mid;
      } else {
        high = mid;
      }
    }
    return { hit: best, lastSize: best.size, unsupportedMime: false };
  };

  for (const mimeType of preferredMimeTypes) {
    // 阶段 1：保留原始分辨率，在 [0.82, 0.95] 区间内寻找可满足上限的最高画质。
    const fullRes = await findAtResolution(
      initial.width,
      initial.height,
      mimeType,
      HIGH_CLARITY_MAX_QUALITY,
      HIGH_CLARITY_MIN_QUALITY,
      4
    );
    if (fullRes.hit) {
      return fullRes.hit;
    }
    if (fullRes.unsupportedMime || fullRes.lastSize === null) {
      continue;
    }

    // 阶段 2：原分辨率在 0.82 质量下仍超限时，按面积比温和缩放并维持高画质，避免低质量块状伪影。
    let currentW = initial.width;
    let currentH = initial.height;
    let lastSize = fullRes.lastSize;
    for (let pass = 0; pass < 6; pass += 1) {
      const estimatedScale = Math.sqrt((maxBytes * 0.92) / lastSize);
      const scale = Math.min(0.9, Math.max(0.45, estimatedScale));
      const next = nextScaledDimensions(currentW, currentH, scale);
      if (!next) {
        break;
      }
      currentW = next.width;
      currentH = next.height;
      const resized = await findAtResolution(
        currentW,
        currentH,
        mimeType,
        HIGH_CLARITY_RESIZE_MAX_QUALITY,
        HIGH_CLARITY_MIN_QUALITY,
        3
      );
      if (resized.hit) {
        return resized.hit;
      }
      if (resized.lastSize !== null) {
        lastSize = resized.lastSize;
      }
    }

    // 阶段 3：极端高熵超大图兜底，逐步放宽质量并继续缩放，确保最终收敛到上限以内。
    for (const quality of FALLBACK_QUALITIES) {
      const candidate = await encode(currentW, currentH, mimeType, quality);
      if (candidate && candidate.size > 0 && candidate.size <= maxBytes) {
        return candidate;
      }
    }
    for (let pass = 0; pass < 4; pass += 1) {
      const next = nextScaledDimensions(currentW, currentH, 0.75);
      if (!next) {
        break;
      }
      currentW = next.width;
      currentH = next.height;
      for (const quality of [FALLBACK_QUALITIES[1], FALLBACK_QUALITIES[2]]) {
        const candidate = await encode(currentW, currentH, mimeType, quality);
        if (candidate && candidate.size > 0 && candidate.size <= maxBytes) {
          return candidate;
        }
      }
    }
  }

  return null;
}

async function decodeBrowserImage(file: File): Promise<DecodedImageSource> {
  if (typeof createImageBitmap === "function") {
    try {
      const bitmap = await createImageBitmap(file);
      return {
        width: bitmap.width,
        height: bitmap.height,
        draw: (ctx, width, height) => ctx.drawImage(bitmap, 0, 0, width, height),
        dispose: () => bitmap.close(),
      };
    } catch {
      // 回退到 HTMLImageElement（兼容部分浏览器对特定格式的解码差异）。
    }
  }

  const objectUrl = URL.createObjectURL(file);
  try {
    const img = await new Promise<HTMLImageElement>((resolve, reject) => {
      const element = new Image();
      element.onload = () => resolve(element);
      element.onerror = () => reject(new Error("image decode failed"));
      element.src = objectUrl;
    });
    return {
      width: img.naturalWidth || img.width,
      height: img.naturalHeight || img.height,
      draw: (ctx, width, height) => ctx.drawImage(img, 0, 0, width, height),
      dispose: () => URL.revokeObjectURL(objectUrl),
    };
  } catch (error) {
    URL.revokeObjectURL(objectUrl);
    throw error;
  }
}

/** 通过小画布快速探测是否存在透明像素，决定是否优先保留透明通道。 */
function detectTransparency(source: DecodedImageSource, mimeType: string): boolean {
  const normalized = mimeType.trim().toLowerCase();
  if (normalized === "image/jpeg" || normalized === "image/jpg") {
    return false;
  }
  const maxEdge = Math.max(source.width, source.height);
  const scale = maxEdge > ALPHA_PROBE_MAX_EDGE ? ALPHA_PROBE_MAX_EDGE / maxEdge : 1;
  const probeW = Math.max(1, Math.round(source.width * scale));
  const probeH = Math.max(1, Math.round(source.height * scale));
  const canvas = document.createElement("canvas");
  canvas.width = probeW;
  canvas.height = probeH;
  try {
    const ctx = canvas.getContext("2d", { willReadFrequently: true });
    if (!ctx) {
      return false;
    }
    ctx.clearRect(0, 0, probeW, probeH);
    source.draw(ctx, probeW, probeH);
    const { data } = ctx.getImageData(0, 0, probeW, probeH);
    for (let i = 3; i < data.length; i += 4) {
      if (data[i] < 255) {
        return true;
      }
    }
    return false;
  } catch {
    return false;
  } finally {
    canvas.width = 0;
    canvas.height = 0;
  }
}

function encodeCanvasBlob(canvas: HTMLCanvasElement, mimeType: string, quality: number): Promise<Blob | null> {
  return new Promise((resolve) => {
    canvas.toBlob((blob) => resolve(blob), mimeType, quality);
  });
}

/**
 * 校验并在超限时自动高清压缩图片到 `maxBytes`（默认 10MB）以内。
 * 未超限的图片原样返回，不做二次重编码。
 */
export async function compressImageFile(
  file: File,
  options: ImagePrepareOptions = {}
): Promise<ImageCompressResult> {
  const maxBytes = options.maxBytes ?? MAX_IMAGE_BYTES;
  const acceptAnyImage = options.acceptAnyImage ?? false;

  if (!isSupportedImageType(file.type, acceptAnyImage)) {
    return { ok: false, reason: "unsupported" };
  }
  if (file.size <= maxBytes) {
    return {
      ok: true,
      file,
      compressed: false,
      originalBytes: file.size,
      finalBytes: file.size,
    };
  }
  if (typeof document === "undefined") {
    return { ok: false, reason: "too-large" };
  }

  let source: DecodedImageSource;
  try {
    source = await decodeBrowserImage(file);
  } catch {
    return { ok: false, reason: "unreadable" };
  }

  const canvas = document.createElement("canvas");
  try {
    const hasAlpha = detectTransparency(source, file.type);
    // 含透明通道的 PNG/WebP 优先使用 WebP 保透明；不透明图片优先使用兼容性最好的 JPEG。
    const preferredMimeTypes = hasAlpha
      ? ["image/webp", "image/jpeg"]
      : file.type.toLowerCase() === "image/webp"
        ? ["image/webp", "image/jpeg"]
        : ["image/jpeg"];

    const result = await searchHighClarityCompression({
      width: source.width,
      height: source.height,
      maxBytes,
      preferredMimeTypes,
      encode: async (targetW, targetH, mimeType, quality) => {
        canvas.width = targetW;
        canvas.height = targetH;
        const ctx = canvas.getContext("2d");
        if (!ctx) {
          return null;
        }
        ctx.imageSmoothingEnabled = true;
        ctx.imageSmoothingQuality = "high";
        if (mimeType === "image/jpeg") {
          ctx.fillStyle = "#ffffff";
          ctx.fillRect(0, 0, targetW, targetH);
        } else {
          ctx.clearRect(0, 0, targetW, targetH);
        }
        source.draw(ctx, targetW, targetH);
        const blob = await encodeCanvasBlob(canvas, mimeType, quality);
        if (!blob || blob.size <= 0) {
          return null;
        }
        return {
          blob,
          size: blob.size,
          mimeType: blob.type || mimeType,
        };
      },
    });

    if (!result || result.size > maxBytes) {
      return { ok: false, reason: "too-large" };
    }

    const nextName = replaceFileExtension(file.name, result.mimeType);
    const compressedFile = new File([result.blob], nextName, {
      type: result.mimeType,
      lastModified: file.lastModified,
    });
    return {
      ok: true,
      file: compressedFile,
      compressed: true,
      originalBytes: file.size,
      finalBytes: compressedFile.size,
    };
  } catch {
    return { ok: false, reason: "unreadable" };
  } finally {
    canvas.width = 0;
    canvas.height = 0;
    source.dispose();
  }
}

/** 读取图片为 data URL；超过上限时先自动高清压缩再编码。永远不抛异常。 */
export async function readImageFile(
  file: File,
  options: ImagePrepareOptions = {}
): Promise<ImageReadResult> {
  const prepared = await compressImageFile(file, options);
  if (!prepared.ok) {
    return prepared;
  }
  try {
    return {
      ok: true,
      dataUrl: await readDataURL(prepared.file),
      file: prepared.file,
      name: prepared.file.name,
      compressed: prepared.compressed,
      originalBytes: prepared.originalBytes,
      finalBytes: prepared.finalBytes,
    };
  } catch {
    return { ok: false, reason: "unreadable" };
  }
}
