import type { GenerationHistoryItem } from "./generation-history";

export interface ImageReferenceInput {
  data: string;
  name: string;
}

export type ImageResolution = "512" | "1K" | "2K" | "4K" | "8K";
export type ImageBackgroundMode = "auto" | "transparent" | "opaque";
export type ImageTaskMode = "generate" | "upscale" | "svg_layering";

export interface GenerateImageInput {
  prompt: string;
  resolution: ImageResolution;
  ratio: "auto" | "1:1" | "2:3" | "3:2" | "3:4" | "4:3" | "16:9" | "9:16" | "21:9" | "9:21";
  configId?: number;
  officialConfigId?: number;
  references?: ImageReferenceInput[];
  outputFormat?: "png" | "gif";
  frameCount?: number;
  frameDurationMs?: number;
  background?: ImageBackgroundMode;
  imageTask?: ImageTaskMode;
}

export interface GenerateImageResponse {
  image: {
    url: string;
    model: string;
    source: "text-to-image" | "image-to-image";
  };
  /** The history row the backend stored for this result. */
  history: GenerationHistoryItem;
}
