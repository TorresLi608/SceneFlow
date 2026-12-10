"use client";

import { useInfiniteQuery, useMutation, useQueryClient, type InfiniteData } from "@tanstack/react-query";
import {
  Check,
  Clock,
  Copy,
  Download,
  Eye,
  History,
  ImageIcon,
  Maximize2,
  PanelRightClose,
  PanelRightOpen,
  RotateCcw,
  Square,
  Sparkles,
  Trash2,
  Upload,
  X,
} from "lucide-react";
import Image from "next/image";
import { useEffect, useMemo, useRef, useState } from "react";

import { deleteImageHistoryAction, generateImageAction, listImageHistoryAction } from "@/actions/image-generation-actions";
import { isCancel } from "axios";
import { optimizePromptAction } from "@/actions/prompt-actions";
import { queryKeys } from "@/actions/query-keys";
import { GeneratedModelLine } from "@/components/generated-model-line";
import { ActivityView } from "@/components/ui/activity";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { promptLanguageItems } from "@/components/prompt-field";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Textarea } from "@/components/ui/textarea";
import { artifactBffUrl } from "@/lib/artifact-url";
import { readImageFile } from "@/lib/image-file";
import { configName, generationModelLabel } from "@/lib/config-format";
import { resolveRequestError } from "@/lib/http/errors";
import { useI18n } from "@/lib/i18n";
import { cn } from "@/lib/utils";
import type { UserConfig } from "@/types/auth";
import type { GenerationHistoryItem, ImageHistoryPageResponse } from "@/types/generation-history";
import type {
  GenerateImageInput,
  ImageBackgroundMode,
  ImageReferenceInput,
  ImageResolution,
  ImageTaskMode,
} from "@/types/image-generation";

import { ImageHistoryThumbnail } from "./image-history-thumbnail";
import { ImageResultPreview } from "./image-result-preview";

const standardResolutions: ImageResolution[] = ["1K", "2K", "4K"];
const gemini512Resolutions: ImageResolution[] = ["512", "1K", "2K", "4K"];
const nanoBanana3Resolutions: ImageResolution[] = ["512", "1K", "2K", "4K", "8K"];
const allResolutions: ImageResolution[] = nanoBanana3Resolutions;
const ratios: GenerateImageInput["ratio"][] = [
  "auto",
  "1:1",
  "2:3",
  "3:2",
  "3:4",
  "4:3",
  "16:9",
  "9:16",
  "21:9",
  "9:21",
];

function historyOption(item: GenerationHistoryItem, key: string) {
  const value = item.options[key];
  return typeof value === "string" ? value : value === undefined ? undefined : String(value);
}

function configSelectValue(config: UserConfig) {
  return `${config.source}:${config.id}`;
}

function selectedConfigPayload(config: UserConfig | undefined) {
  if (!config) {
    return {};
  }
  return config.source === "official" ? { officialConfigId: config.id } : { configId: config.id };
}

function isImageConfig(config: UserConfig) {
  return (
    (config.purpose === "image" ||
      (config.purpose === "general" && ["openai", "gemini"].includes(config.provider))) &&
    config.isEnabled &&
    Boolean(config.modelSeries.trim())
  );
}

function imageExtension(blob: Blob, url: string) {
  const fromType = blob.type.split("/")[1]?.split(";")[0]?.toLowerCase();
  if (fromType) {
    if (fromType === "jpeg") return "jpg";
    if (fromType === "svg+xml") return "svg";
    return fromType;
  }
  try {
    return new URL(url, window.location.href).pathname.split(".").pop() || "png";
  } catch {
    return "png";
  }
}

interface ImageGenerationPanelProps {
  active: boolean;
  configs: UserConfig[];
  officialConfigs: UserConfig[];
}

export function ImageGenerationPanel(props: ImageGenerationPanelProps) {
  const [editorKey, setEditorKey] = useState(0);
  return <ImageGenerationEditor key={editorKey} {...props} onReset={() => setEditorKey((key) => key + 1)} />;
}

function ImageGenerationEditor({ active, configs, officialConfigs, onReset }: ImageGenerationPanelProps & { onReset: () => void }) {
  const { t, formatDateTime } = useI18n();
  const queryClient = useQueryClient();
  const fileInputRef = useRef<HTMLInputElement>(null);
  const historyScrollRef = useRef<HTMLDivElement>(null);
  const [selectedConfigId, setSelectedConfigId] = useState("");
  const [resolution, setResolution] = useState<GenerateImageInput["resolution"]>("1K");
  const [ratio, setRatio] = useState<GenerateImageInput["ratio"]>("auto");
  const [outputFormat, setOutputFormat] = useState<"png" | "gif">("png");
  const [frameCount, setFrameCount] = useState(9);
  const [frameDurationMs, setFrameDurationMs] = useState(200);
  const [background, setBackground] = useState<ImageBackgroundMode>("auto");
  const [imageTask, setImageTask] = useState<ImageTaskMode>("generate");
  const [promptLanguage, setPromptLanguage] = useState<"auto" | "zh" | "en">("auto");
  const [prompt, setPrompt] = useState("");
  const [references, setReferences] = useState<ImageReferenceInput[]>([]);
  const [isPreparingReferences, setIsPreparingReferences] = useState(false);
  const [imageUrl, setImageUrl] = useState("");
  // Which provider/model produced the image on screen: the last response, or the history
  // row the user reopened. Shown in the lightbox sidebar next to the other specs.
  const [imageProvider, setImageProvider] = useState("");
  const [imageModel, setImageModel] = useState("");
  const [imageFormat, setImageFormat] = useState("");
  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const [elapsedSeconds, setElapsedSeconds] = useState(0);
  const [isDownloading, setIsDownloading] = useState(false);
  const historyQuery = useInfiniteQuery({
    queryKey: queryKeys.generationHistory("image"),
    queryFn: ({ pageParam, signal }) => listImageHistoryAction(pageParam, signal),
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.nextCursor ?? undefined,
    enabled: active,
  });
  const history = useMemo(() => {
    const items = historyQuery.data?.pages.flatMap((page) => page.items) ?? [];
    return Array.from(new Map(items.map((item) => [item.id, item])).values());
  }, [historyQuery.data]);
  // Admin retention window; 0 (or not loaded yet) means nothing expires and no notice is shown.
  const retentionDays = historyQuery.data?.pages[0]?.retentionDays ?? 0;
  const requestController = useRef<AbortController | null>(null);
  const optimizeController = useRef<AbortController | null>(null);

  // 灯箱大图预览 Dialog 状态
  const [lightboxOpen, setLightboxOpen] = useState(false);
  const [showLightboxSidebar, setShowLightboxSidebar] = useState(true);
  const [lightboxItem, setLightboxItem] = useState<{
    url: string;
    prompt: string;
    resolution?: string;
    ratio?: string;
    model?: string;
    format?: string;
  } | null>(null);
  const [copied, setCopied] = useState(false);

  const imageConfigs = useMemo(
    () => [...officialConfigs.filter(isImageConfig), ...configs.filter(isImageConfig)],
    [configs, officialConfigs]
  );
  const defaultConfigId = useMemo(() => {
    const config = imageConfigs.find((item) => item.isActive) ?? imageConfigs[0];
    return config ? configSelectValue(config) : "";
  }, [imageConfigs]);
  const effectiveConfigId = imageConfigs.some(
    (config) => configSelectValue(config) === selectedConfigId
  )
    ? selectedConfigId
    : defaultConfigId;
  const selectedConfig = imageConfigs.find(
    (config) => configSelectValue(config) === effectiveConfigId
  );
  const maxReferenceImages = selectedConfig?.imageMaxReferenceImages ?? 4;
  const isGemini = selectedConfig?.provider === "gemini";
  const selectedModelLower = (selectedConfig?.modelSeries ?? "").trim().toLowerCase();
  const selectedModelSlug = selectedModelLower.replace(/\s+/g, "-");
  const supportsGif = selectedConfig?.provider === "openai"
    && /^gpt-image-2\.6(?:-|$)/.test(selectedModelLower);
  const isNanoBanana3 = isGemini
    && /^(?:gemini-)?nano-banana-3(?:-|$)/.test(selectedModelSlug);
  const isGemini25FlashImage = isGemini && selectedModelSlug.startsWith("gemini-2.5-flash-image");
  const supportsGemini512 = isNanoBanana3 || (
    isGemini
    && /^(?:(?:gemini-)?nano-banana-2\.1|gemini-3\.1-flash(?:-lite)?-image)(?:-|$)/.test(selectedModelSlug)
  );
  const availableResolutions = isNanoBanana3
    ? nanoBanana3Resolutions
    : supportsGemini512
      ? gemini512Resolutions
      : standardResolutions;
  const effectiveResolution: ImageResolution = availableResolutions.includes(resolution) ? resolution : "2K";
  const availableRatios = isGemini ? ratios.filter((item) => item !== "9:21") : ratios;
  const effectiveTask: ImageTaskMode = isNanoBanana3 ? imageTask : "generate";
  const effectiveBackground: ImageBackgroundMode = isNanoBanana3 ? background : "auto";
  const isUpscale = effectiveTask === "upscale";
  const isSvgLayering = effectiveTask === "svg_layering";
  const isGif = supportsGif && outputFormat === "gif";
  const ratioDisabled = isGif || isUpscale;
  const effectiveRatio: GenerateImageInput["ratio"] = ratioDisabled
    ? "auto"
    : availableRatios.includes(ratio)
      ? ratio
      : "auto";
  const invalidAnimation = isGif && (!Number.isInteger(frameCount) || frameCount < 2 || frameCount > 16
    || !Number.isInteger(frameDurationMs) || frameDurationMs < 20 || frameDurationMs > 2000 || frameDurationMs % 10 !== 0);
  const resolvedImageUrl = artifactBffUrl(imageUrl);

  const stopOptimize = () => {
    optimizeController.current?.abort();
    optimizeController.current = null;
    optimizeMutation.reset();
  };

  const startOptimize = () => {
    optimizeController.current = new AbortController();
    optimizeMutation.mutate();
  };

  const generateMutation = useMutation({
    mutationFn: () =>
      generateImageAction(
        {
          prompt: prompt.trim(),
          resolution: effectiveResolution,
          ratio: effectiveRatio,
          outputFormat: isGif ? "gif" : "png",
          ...(isGif ? { frameCount, frameDurationMs } : {}),
          ...(isNanoBanana3 && effectiveBackground !== "auto" ? { background: effectiveBackground } : {}),
          ...(isNanoBanana3 && effectiveTask !== "generate" ? { imageTask: effectiveTask } : {}),
          references,
          ...selectedConfigPayload(selectedConfig),
        },
        requestController.current?.signal
      ),
    onSuccess: async (data) => {
      setImageUrl(data.image.url);
      setImageModel(data.image.model);
      setImageFormat(historyOption(data.history, "outputFormat") ?? "");
      setImageProvider(selectedConfig?.provider ?? "");
      setErrorMessage(null);
      // The backend already stored the row; prepend it so the list updates without a refetch.
      await queryClient.cancelQueries({ queryKey: queryKeys.generationHistory("image") });
      queryClient.setQueryData(
        queryKeys.generationHistory("image"),
        (current: InfiniteData<ImageHistoryPageResponse> | undefined) => current ? ({
          ...current,
          pages: current.pages.map((page, index) => ({
            ...page,
            items: [...(index === 0 ? [data.history] : []), ...page.items.filter((item) => item.id !== data.history.id)],
          })),
        }) : undefined
      );
      if (!queryClient.getQueryData(queryKeys.generationHistory("image"))) {
        void queryClient.invalidateQueries({ queryKey: queryKeys.generationHistory("image") });
      }
    },
    onError: (error) => {
      if (isCancel(error)) return;
      setErrorMessage(resolveRequestError(error, t("images.generateFailed")));
    },
    onSettled: () => { requestController.current = null; },
  });

  const optimizeMutation = useMutation({
    mutationFn: () =>
      optimizePromptAction(
        {
          kind: "image",
          prompt: prompt.trim(),
          context: { outputLanguage: promptLanguage, aspectRatio: ratio, quality: resolution },
        },
        optimizeController.current?.signal
      ),
    onSuccess: (response) => {
      setPrompt(response.prompt);
      setErrorMessage(null);
    },
    onError: (error) => {
      if (isCancel(error)) return;
      setErrorMessage(resolveRequestError(error, t("common.optimizePromptFailed")));
    },
    onSettled: () => {
      optimizeController.current = null;
    },
  });

  useEffect(() => {
    if (!active || !generateMutation.isPending) {
      return;
    }

    const startedAt = generateMutation.submittedAt;
    const updateElapsed = () => setElapsedSeconds(Math.floor((Date.now() - startedAt) / 1000));
    const frame = requestAnimationFrame(updateElapsed);
    const timer = window.setInterval(updateElapsed, 1000);

    return () => {
      cancelAnimationFrame(frame);
      window.clearInterval(timer);
    };
  }, [active, generateMutation.isPending, generateMutation.submittedAt]);

  const addReferences = async (files: FileList | null) => {
    if (!files || isPreparingReferences) {
      return;
    }
    setErrorMessage(null);
    const remaining = Math.max(0, maxReferenceImages - references.length);
    const selected = Array.from(files).slice(0, remaining);
    if (selected.length === 0) {
      return;
    }
    setIsPreparingReferences(true);
    try {
      const added: ImageReferenceInput[] = [];
      for (const file of selected) {
        const result = await readImageFile(file);
        if (!result.ok) {
          setErrorMessage(
            result.reason === "unsupported"
              ? t("images.referenceLimit")
              : t("images.referenceCompressFailed")
          );
          continue;
        }
        added.push({ name: result.name, data: result.dataUrl });
      }
      if (added.length > 0) {
        setReferences((current) => [...current, ...added].slice(0, maxReferenceImages));
      }
    } finally {
      setIsPreparingReferences(false);
    }
  };

  const selectModel = (value: string | null) => {
    const nextValue = value ?? "";
    setSelectedConfigId(nextValue);
    const nextConfig = imageConfigs.find((config) => configSelectValue(config) === nextValue);
    const nextMax = nextConfig?.imageMaxReferenceImages ?? 4;
    setReferences((current) => current.slice(0, nextMax));
  };

  const canGenerate = (isUpscale ? references.length > 0 : Boolean(prompt.trim()))
    && Boolean(selectedConfig)
    && !generateMutation.isPending
    && !invalidAnimation;

  const generate = () => {
    if (!canGenerate) {
      return;
    }
    requestController.current = new AbortController();
    setElapsedSeconds(0);
    generateMutation.mutate();
  };

  const stopGeneration = () => {
    requestController.current?.abort();
    requestController.current = null;
    generateMutation.reset();
  };

  const deleteHistoryMutation = useMutation({
    mutationFn: deleteImageHistoryAction,
    onSuccess: async (_, id) => {
      await queryClient.cancelQueries({ queryKey: queryKeys.generationHistory("image") });
      queryClient.setQueryData(
        queryKeys.generationHistory("image"),
        (current: InfiniteData<ImageHistoryPageResponse> | undefined) => current ? ({
          ...current,
          pages: current.pages.map((page) => ({ ...page, items: page.items.filter((item) => item.id !== id) })),
        }) : undefined
      );
    },
    onError: (error) => {
      setErrorMessage(resolveRequestError(error, t("common.deleteHistoryFailed")));
    },
  });

  const deleteHistory = (id: string) => {
    if (deleteHistoryMutation.isPending) return;
    deleteHistoryMutation.mutate(id);
  };

  const downloadImage = async (urlToDownload?: string) => {
    const targetUrl = urlToDownload || resolvedImageUrl;
    if (!targetUrl || isDownloading) {
      return;
    }

    setIsDownloading(true);
    setErrorMessage(null);

    try {
      const response = await fetch(targetUrl);
      if (!response.ok) {
        throw new Error(`Download failed: ${response.status}`);
      }

      const blob = await response.blob();
      const objectUrl = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = objectUrl;
      link.download = `sceneflow-image-${Date.now()}.${imageExtension(blob, targetUrl)}`;
      document.body.append(link);
      link.click();
      link.remove();
      window.setTimeout(() => URL.revokeObjectURL(objectUrl), 0);
    } catch {
      setErrorMessage(t("images.downloadFailed"));
    } finally {
      setIsDownloading(false);
    }
  };

  const copyPrompt = (textToCopy: string) => {
    if (!textToCopy) return;
    navigator.clipboard.writeText(textToCopy);
    setCopied(true);
    setTimeout(() => setCopied(false), 2000);
  };

  const openLightbox = (url: string, p: string, res?: string, r?: string) => {
    setLightboxItem({
      url,
      prompt: p,
      resolution: res,
      ratio: imageFormat === "gif" ? "auto" : r,
      model: generationModelLabel(imageProvider, imageModel, t),
      format: imageFormat.toUpperCase(),
    });
    setLightboxOpen(true);
  };

  const generatingLabel = t("images.generatingImageWithSeconds", { seconds: elapsedSeconds });

  return (
    <ActivityView active={active} onHide={() => setLightboxOpen(false)} className="flex min-h-0 min-w-0 flex-1 flex-col overflow-y-auto bg-background lg:grid lg:grid-cols-[320px_minmax(0,1fr)] lg:overflow-hidden">
      {/* 左侧控制栏 */}
      <aside className="flex min-h-0 min-w-0 shrink-0 flex-col border-b border-border/70 bg-card/40 p-4 backdrop-blur-xl lg:border-r lg:border-b-0 lg:p-4">
        {/* 头部标题 */}
        <div className="flex items-center justify-between">
          <div className="flex flex-wrap items-center gap-2">
            <div className="flex size-7 items-center justify-center rounded-lg bg-primary/10 text-primary">
              <Sparkles className="size-4" />
            </div>
            <h2 className="text-sm font-bold tracking-tight text-foreground">
              {t("home.images")}
            </h2>
          </div>
          <Badge variant="secondary" className="text-[10px] font-semibold tracking-wide">
            AI IMAGE STUDIO
          </Badge>
        </div>

        {/* 控制项滚动区域 */}
        <div className="mt-4 space-y-4 px-1 lg:min-h-0 lg:flex-1 lg:overflow-y-auto chat-message-list-scrollbar">
          {/* 模型选择 */}
          <div className="space-y-1.5">
            <label className="text-xs font-semibold text-foreground/90">
              {t("images.model")}
            </label>
            <Select value={effectiveConfigId} onValueChange={selectModel}>
              <SelectTrigger className="h-9 w-full text-xs">
                <SelectValue placeholder={t("images.selectModel")}>
                  {selectedConfig ? configName(selectedConfig, t) : undefined}
                </SelectValue>
              </SelectTrigger>
              <SelectContent alignItemWithTrigger={false}>
                {imageConfigs.map((config) => (
                  <SelectItem
                    key={configSelectValue(config)}
                    value={configSelectValue(config)}
                    label={configName(config, t)}
                    className="text-xs"
                  >
                    {configName(config, t)}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
            {imageConfigs.length === 0 ? (
              <p className="text-xs text-amber-500">{t("images.noModel")}</p>
            ) : null}
          </div>

          {/* 分辨率与画面比例 */}
          <div className="grid grid-cols-2 gap-3">
            <div className="space-y-1.5">
              <label className="text-xs font-semibold text-foreground/90">
                {t("images.resolution")}
              </label>
              <Select
                value={effectiveResolution}
                disabled={isGemini25FlashImage}
                onValueChange={(value) =>
                  setResolution(value as GenerateImageInput["resolution"])
                }
              >
                <SelectTrigger className="h-9 w-full text-xs">
                  <SelectValue>{isGemini25FlashImage ? t("images.auto") : effectiveResolution}</SelectValue>
                </SelectTrigger>
                <SelectContent alignItemWithTrigger={false}>
                  {availableResolutions.map((item) => (
                    <SelectItem key={item} value={item} label={item} className="text-xs">
                      {item}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>

            <div className="space-y-1.5">
              <label className="text-xs font-semibold text-foreground/90">
                {t("images.ratio")}
              </label>
              <Select
                value={effectiveRatio}
                disabled={ratioDisabled}
                onValueChange={(value) => setRatio(value as GenerateImageInput["ratio"])}
              >
                <SelectTrigger className="h-9 w-full text-xs">
                  <SelectValue>{effectiveRatio === "auto" ? t("images.auto") : effectiveRatio}</SelectValue>
                </SelectTrigger>
                <SelectContent alignItemWithTrigger={false} className="max-h-60">
                  {availableRatios.map((item) => (
                    <SelectItem
                      key={item}
                      value={item}
                      label={item === "auto" ? t("images.auto") : item}
                      className="text-xs"
                    >
                      {item === "auto" ? t("images.auto") : item}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
          </div>

          {isNanoBanana3 ? (
            <div className="space-y-2.5">
              <div className="grid grid-cols-2 gap-3">
                <div className="space-y-1.5">
                  <label className="text-xs font-semibold text-foreground/90" id="image-task-label">
                    {t("images.task")}
                  </label>
                  <Select
                    value={effectiveTask}
                    onValueChange={(value) => setImageTask((value as ImageTaskMode) || "generate")}
                  >
                    <SelectTrigger className="h-9 w-full text-xs" aria-labelledby="image-task-label">
                      <SelectValue>
                        {t(
                          effectiveTask === "upscale"
                            ? "images.taskUpscale"
                            : effectiveTask === "svg_layering"
                              ? "images.taskSvgLayering"
                              : "images.taskGenerate"
                        )}
                      </SelectValue>
                    </SelectTrigger>
                    <SelectContent alignItemWithTrigger={false}>
                      <SelectItem value="generate" label={t("images.taskGenerate")} className="text-xs">
                        {t("images.taskGenerate")}
                      </SelectItem>
                      <SelectItem value="upscale" label={t("images.taskUpscale")} className="text-xs">
                        {t("images.taskUpscale")}
                      </SelectItem>
                      <SelectItem value="svg_layering" label={t("images.taskSvgLayering")} className="text-xs">
                        {t("images.taskSvgLayering")}
                      </SelectItem>
                    </SelectContent>
                  </Select>
                </div>

                <div className="space-y-1.5">
                  <label className="text-xs font-semibold text-foreground/90" id="image-background-label">
                    {t("images.background")}
                  </label>
                  <Select
                    value={effectiveBackground}
                    onValueChange={(value) => setBackground((value as ImageBackgroundMode) || "auto")}
                  >
                    <SelectTrigger className="h-9 w-full text-xs" aria-labelledby="image-background-label">
                      <SelectValue>
                        {t(
                          effectiveBackground === "transparent"
                            ? "images.backgroundTransparent"
                            : effectiveBackground === "opaque"
                              ? "images.backgroundOpaque"
                              : "images.backgroundAuto"
                        )}
                      </SelectValue>
                    </SelectTrigger>
                    <SelectContent alignItemWithTrigger={false}>
                      <SelectItem value="auto" label={t("images.backgroundAuto")} className="text-xs">
                        {t("images.backgroundAuto")}
                      </SelectItem>
                      <SelectItem value="transparent" label={t("images.backgroundTransparent")} className="text-xs">
                        {t("images.backgroundTransparent")}
                      </SelectItem>
                      <SelectItem value="opaque" label={t("images.backgroundOpaque")} className="text-xs">
                        {t("images.backgroundOpaque")}
                      </SelectItem>
                    </SelectContent>
                  </Select>
                </div>
              </div>
              {isUpscale ? (
                <p className="text-[11px] text-muted-foreground">{t("images.upscaleHint")}</p>
              ) : isSvgLayering ? (
                <p className="text-[11px] text-muted-foreground">{t("images.svgLayeringHint")}</p>
              ) : null}
            </div>
          ) : null}

          {supportsGif ? (
            <div className="space-y-3">
              <div className="space-y-1.5">
                <label className="text-xs font-semibold text-foreground/90" id="image-output-format-label">
                  {t("images.outputFormat")}
                </label>
                <Select value={outputFormat} onValueChange={(value) => setOutputFormat(value === "gif" ? "gif" : "png")}>
                  <SelectTrigger className="h-9 w-full text-xs" aria-labelledby="image-output-format-label">
                    <SelectValue>{t(isGif ? "images.formatGif" : "images.formatPng")}</SelectValue>
                  </SelectTrigger>
                  <SelectContent alignItemWithTrigger={false}>
                    <SelectItem value="png" label={t("images.formatPng")}>{t("images.formatPng")}</SelectItem>
                    <SelectItem value="gif" label={t("images.formatGif")}>{t("images.formatGif")}</SelectItem>
                  </SelectContent>
                </Select>
              </div>
              {isGif ? (
                <>
                  <div className="grid grid-cols-2 gap-3">
                    <div className="space-y-1.5">
                      <label htmlFor="image-frame-count" className="text-xs font-semibold text-foreground/90">{t("images.frameCount")}</label>
                      <Input id="image-frame-count" type="number" min={2} max={16} step={1} value={frameCount} onChange={(event) => setFrameCount(Number(event.target.value))} aria-invalid={frameCount < 2 || frameCount > 16 || !Number.isInteger(frameCount)} className="h-9 text-xs" />
                    </div>
                    <div className="space-y-1.5">
                      <label htmlFor="image-frame-duration" className="text-xs font-semibold text-foreground/90">{t("images.frameDurationMs")}</label>
                      <Input id="image-frame-duration" type="number" min={20} max={2000} step={10} value={frameDurationMs} onChange={(event) => setFrameDurationMs(Number(event.target.value))} aria-invalid={frameDurationMs < 20 || frameDurationMs > 2000 || frameDurationMs % 10 !== 0} className="h-9 text-xs" />
                    </div>
                  </div>
                  <p className="text-[11px] text-muted-foreground">{t("images.gifHint")}</p>
                  {invalidAnimation ? <p role="alert" className="text-[11px] text-destructive">{t("images.invalidAnimation")}</p> : null}
                </>
              ) : null}
            </div>
          ) : null}

          {/* 提示词输入区 */}
          <div className="space-y-2">
            <div className="flex items-center justify-between gap-2">
              <label className="text-xs font-semibold text-foreground/90">
                {t("images.prompt")}
              </label>
              <div className="flex items-center gap-1.5">
                <Select
                  items={promptLanguageItems(t)}
                  value={promptLanguage}
                  onValueChange={(value) =>
                    setPromptLanguage((value ?? "auto") as "auto" | "zh" | "en")
                  }
                >
                  <SelectTrigger
                    className="h-7 w-20 text-[11px]"
                    aria-label={t("common.promptLanguage")}
                  >
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent alignItemWithTrigger={false}>
                    <SelectItem value="auto" label={t("common.promptLanguageAuto")} className="text-xs">
                      {t("common.promptLanguageAuto")}
                    </SelectItem>
                    <SelectItem value="zh" label={t("common.promptLanguageZh")} className="text-xs">
                      {t("common.promptLanguageZh")}
                    </SelectItem>
                    <SelectItem value="en" label={t("common.promptLanguageEn")} className="text-xs">
                      {t("common.promptLanguageEn")}
                    </SelectItem>
                  </SelectContent>
                </Select>
                <Button
                  type="button"
                  variant={optimizeMutation.isPending ? "destructive" : "outline"}
                  size="xs"
                  disabled={!prompt.trim() && !optimizeMutation.isPending}
                  onClick={optimizeMutation.isPending ? stopOptimize : startOptimize}
                  className={cn(
                    "h-7 gap-1 text-[11px] cursor-pointer transition-colors",
                    optimizeMutation.isPending && "animate-pulse font-medium"
                  )}
                  title={
                    optimizeMutation.isPending
                      ? t("common.stopOptimizePrompt")
                      : t("common.optimizePrompt")
                  }
                >
                  {optimizeMutation.isPending ? (
                    <Square className="size-2.5 fill-current" />
                  ) : (
                    <Sparkles className="size-3 text-primary" />
                  )}
                  {optimizeMutation.isPending
                    ? t("common.stopOptimizePrompt")
                    : t("common.optimizePrompt")}
                </Button>
              </div>
            </div>
            <Textarea
              value={prompt}
              onChange={(event) => setPrompt(event.target.value)}
              placeholder={t("images.promptPlaceholder")}
              className="min-h-28 resize-none rounded-xl text-xs"
            />
          </div>

          {/* 参考图垫图卡片 */}
          {maxReferenceImages > 0 ? (
            <div className="space-y-3 rounded-2xl border border-border/70 bg-card/30 p-3.5">
              <div className="flex items-center justify-between gap-2">
                <div className="flex items-center gap-1.5 text-xs font-semibold text-foreground/90">
                  <ImageIcon className="size-3.5 text-primary" />
                  <span>{t("images.references", { max: maxReferenceImages })}</span>
                </div>
                <Badge
                  variant={references.length ? "default" : "secondary"}
                  className="text-[10px]"
                >
                  {references.length ? t("images.imageToImage") : t("images.textToImage")}
                </Badge>
              </div>

              <div className="flex flex-wrap gap-2">
                <Button
                  type="button"
                  variant="secondary"
                  size="sm"
                  className="h-8 gap-1.5 text-xs font-medium cursor-pointer shadow-2xs"
                  onClick={() => fileInputRef.current?.click()}
                  disabled={references.length >= maxReferenceImages || isPreparingReferences}
                >
                  <Upload className="size-3.5" />
                  {isPreparingReferences ? t("images.compressingReferences") : t("images.uploadReference")}
                </Button>
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  className="h-8 text-xs cursor-pointer"
                  onClick={() => setReferences([])}
                  disabled={references.length === 0}
                >
                  {t("images.clearReferences")}
                </Button>
              </div>

              <input
                ref={fileInputRef}
                type="file"
                accept="image/png,image/jpeg,image/webp"
                multiple
                className="hidden"
                onChange={(event) => {
                  addReferences(event.target.files);
                  event.currentTarget.value = "";
                }}
              />

              {references.length > 0 ? (
                <div className="grid grid-cols-2 gap-2 pt-1">
                  {references.map((reference, index) => (
                    <div
                      key={index}
                      className="group relative flex aspect-[2/1] items-center justify-center overflow-hidden rounded-xl border border-border bg-background shadow-xs"
                    >
                      <Image
                        src={reference.data}
                        alt={reference.name}
                        fill
                        unoptimized
                        sizes="180px"
                        className="object-cover"
                      />
                      <button
                        type="button"
                        onClick={() => {
                          setReferences((current) =>
                            current.filter((_, itemIndex) => itemIndex !== index)
                          );
                        }}
                        className="absolute top-1 right-1 inline-flex size-5 items-center justify-center rounded-full bg-background/90 text-foreground shadow-xs hover:bg-destructive hover:text-white cursor-pointer transition-colors"
                        aria-label={t("images.removeReference")}
                      >
                        <X className="size-3" />
                      </button>
                    </div>
                  ))}
                </div>
              ) : null}
            </div>
          ) : null}
        </div>

        {/* 历史生成 */}
        <div className="mt-3 border-t border-border/70 pt-3">
          <div className="mb-2 flex items-center justify-between">
            <div className="flex items-center gap-1.5 text-xs font-semibold text-foreground/90">
              <History className="size-3.5 text-muted-foreground" />
              <span>{t("images.history")}</span>
            </div>
            <Badge variant="outline" className="text-[10px]">
              {history.length}
            </Badge>
          </div>
          {retentionDays > 0 ? (
            <p
              role="note"
              className="mb-2 flex items-start gap-1.5 rounded-lg border border-amber-500/30 bg-amber-500/10 px-2 py-1.5 text-[11px] leading-4 text-amber-600"
            >
              <Clock className="mt-0.5 size-3 shrink-0" aria-hidden="true" />
              <span>{t("common.historyRetentionNotice", { days: retentionDays })}</span>
            </p>
          ) : null}
          {history.length || historyQuery.hasNextPage ? (
            <div
              ref={historyScrollRef}
              className="max-h-40 space-y-1.5 overflow-y-auto pr-1 chat-message-list-scrollbar"
              onScroll={(event) => {
                const list = event.currentTarget;
                if (active && historyQuery.hasNextPage && !historyQuery.isFetching && !historyQuery.isFetchNextPageError
                  && list.scrollHeight - list.scrollTop - list.clientHeight < 80) {
                  void historyQuery.fetchNextPage({ cancelRefetch: false });
                }
              }}
            >
              {history.map((item) => (
                <div key={item.id} className="flex w-full items-center gap-1 rounded-xl border border-border/60 bg-card/60 p-2 transition-all hover:border-primary/40 hover:bg-card">
                  <button
                    type="button"
                    onClick={() => {
                      setImageUrl(item.url ?? "");
                      setPrompt(item.prompt);
                      setImageModel(item.model);
                      setImageProvider(item.provider);
                      const savedFormat = historyOption(item, "outputFormat");
                      setImageFormat(savedFormat ?? "");
                      setOutputFormat(savedFormat === "gif" ? "gif" : "png");
                      const savedFrameCount = Number(historyOption(item, "frameCount"));
                      const savedFrameDuration = Number(historyOption(item, "frameDurationMs"));
                      setFrameCount(savedFrameCount >= 2 && savedFrameCount <= 16 ? savedFrameCount : 9);
                      setFrameDurationMs(savedFrameDuration >= 20 && savedFrameDuration <= 2000 ? savedFrameDuration : 200);
                      const savedResolution = historyOption(item, "resolution");
                      const savedRatio = historyOption(item, "ratio");
                      const savedBackground = historyOption(item, "background");
                      const savedTask = historyOption(item, "imageTask");
                      if (savedResolution && allResolutions.includes(savedResolution as ImageResolution)) {
                        setResolution(savedResolution as ImageResolution);
                      }
                      if (savedRatio && ratios.includes(savedRatio as GenerateImageInput["ratio"])) {
                        setRatio(savedRatio as GenerateImageInput["ratio"]);
                      }
                      setBackground(
                        savedBackground === "transparent" || savedBackground === "opaque" ? savedBackground : "auto"
                      );
                      setImageTask(
                        savedTask === "upscale" || savedTask === "svg_layering" ? savedTask : "generate"
                      );
                    }}
                    className="flex min-w-0 flex-1 gap-2.5 text-left cursor-pointer"
                    aria-label={t("images.viewHistoryItem")}
                  >
                    <ImageHistoryThumbnail
                      url={item.thumbnailUrl ?? (historyOption(item, "outputFormat") === "svg" ? item.url : null)}
                      active={active}
                      scrollRootRef={historyScrollRef}
                    />
                    <span className="min-w-0 flex-1">
                      <span className="block truncate text-xs font-semibold text-foreground">
                        {item.prompt || (historyOption(item, "imageTask") === "upscale" ? t("images.taskUpscale") : "")}
                      </span>
                      <GeneratedModelLine provider={item.provider} model={item.model} className="mt-0.5 text-muted-foreground" />
                      <span className="mt-0.5 block text-[10px] text-muted-foreground">
                        {item.createdAt ? formatDateTime(item.createdAt) : ""}
                      </span>
                    </span>
                  </button>
                  <Button type="button" variant="ghost" size="icon-xs" onClick={() => deleteHistory(item.id)} aria-label={t("images.deleteHistory")} className="shrink-0 text-muted-foreground hover:text-destructive">
                    <Trash2 className="size-3.5" />
                  </Button>
                </div>
              ))}
              {historyQuery.hasNextPage ? (
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  className="w-full text-xs"
                  disabled={historyQuery.isFetching}
                  onClick={() => { void historyQuery.fetchNextPage({ cancelRefetch: false }); }}
                >
                  {t(historyQuery.isFetchingNextPage ? "images.historyLoading" : historyQuery.isFetchNextPageError ? "images.historyRetry" : "images.historyLoadMore")}
                </Button>
              ) : null}
            </div>
          ) : (
            <p className="py-2 text-center text-[11px] text-muted-foreground">
              {historyQuery.isPending ? t("images.historyLoading") : historyQuery.isError ? t("common.historyLoadFailed") : t("images.historyEmpty")}
            </p>
          )}
        </div>

        {/* 立即生成主按钮 */}
        <div className="mt-3 flex gap-2 border-t border-border/70 pt-3">
          <Button
            type="button"
            variant="outline"
            className="h-10"
            onClick={onReset}
            disabled={generateMutation.isPending || optimizeMutation.isPending}
            title={t("common.resetGenerationHint")}
          >
            <RotateCcw data-icon="inline-start" />
            {t("common.resetGeneration")}
          </Button>
          {generateMutation.isPending ? (
            <Button variant="destructive" className="h-10 min-w-0 flex-1 gap-2 rounded-xl font-bold" onClick={stopGeneration}>
              <Square className="size-3.5 fill-current" />
              {t("common.stopGeneration")}
            </Button>
          ) : <Button
            className="h-10 min-w-0 flex-1 gap-2 rounded-xl font-bold shadow-md cursor-pointer transition-all active:scale-[0.99]"
            onClick={generate}
            disabled={!canGenerate}
          >
            <Sparkles className="size-4" />
            {t("images.generateNow")}
          </Button>}
        </div>
      </aside>

      {/* 右侧：专业图片监视视窗 */}
      <section className="flex h-[min(70dvh,36rem)] min-h-80 min-w-0 shrink-0 flex-col p-3 md:p-4 lg:h-auto lg:min-h-0">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex flex-wrap items-center gap-2">
            <h2 className="text-sm font-bold tracking-tight text-foreground">
              {t("images.preview")}
            </h2>
            {imageUrl ? (
              <Badge variant="default" className="text-[10px]">
                {resolution}
              </Badge>
            ) : null}
          </div>
          <div className="flex flex-wrap items-center gap-2">
            {imageUrl ? (
              <Button
                variant="outline"
                size="sm"
                className="h-8 gap-1.5 text-xs cursor-pointer"
                onClick={() => openLightbox(resolvedImageUrl, prompt, resolution, ratio)}
              >
                <Maximize2 className="size-3.5" />
                全屏预览
              </Button>
            ) : null}
            <Button
              variant="outline"
              size="sm"
              className="h-8 gap-1.5 text-xs cursor-pointer"
              onClick={generate}
              disabled={!imageUrl || generateMutation.isPending || invalidAnimation}
            >
              <RotateCcw className="size-3.5" />
              {t("images.regenerate")}
            </Button>
            <Button
              variant="secondary"
              size="sm"
              className="h-8 gap-1.5 text-xs cursor-pointer font-semibold shadow-xs"
              onClick={() => downloadImage()}
              disabled={!imageUrl || isDownloading}
            >
              <Download className="size-3.5" />
              {t("images.download")}
            </Button>
          </div>
        </div>

        {/* 监视器视口 */}
        <div className="relative mt-3 flex min-h-0 flex-1 items-center justify-center overflow-hidden rounded-3xl border border-border/80 bg-card/20 p-2 sm:p-3 shadow-inner backdrop-blur-md dark:bg-black/20">
          <div className="pointer-events-none absolute inset-0 bg-grid-dots opacity-20" />

          {generateMutation.isPending ? (
            <div className="relative z-10 text-center space-y-4">
              <div className="relative mx-auto flex size-16 items-center justify-center rounded-2xl bg-primary/10 text-primary shadow-xs">
                <Sparkles className="size-8 animate-pulse" />
                <span className="absolute inset-0 size-16 animate-ping rounded-2xl bg-primary/20 opacity-40" />
              </div>
              <div>
                <p className="text-sm font-bold text-foreground">{generatingLabel}</p>
                <p className="mt-1 text-xs text-muted-foreground">
                  {t("images.generatingHint")}
                </p>
              </div>
            </div>
          ) : imageUrl ? (
            <div
              className="group relative z-10 flex h-full w-full items-center justify-center animate-in fade-in-0 duration-300 cursor-pointer"
              onClick={() => openLightbox(resolvedImageUrl, prompt, resolution, ratio)}
            >
              {/* Reset the image element and its loading state together on history switches. */}
              <ImageResultPreview
                key={resolvedImageUrl}
                src={resolvedImageUrl}
                alt={t("images.resultAlt")}
                sizes="(min-width: 768px) calc(100vw - 720px), 100vw"
              />
              {/* 悬停快速操作胶囊 */}
              <div className="pointer-events-none absolute bottom-4 opacity-0 transition-opacity duration-200 group-hover:opacity-100">
                <div className="flex items-center gap-2 rounded-full border border-border/80 bg-background/90 px-3.5 py-1.5 shadow-lg backdrop-blur-md text-xs font-semibold text-foreground">
                  <Eye className="size-3.5 text-primary" />
                  <span>{t("images.clickToEnlarge")}</span>
                </div>
              </div>
            </div>
          ) : (
            <div className="relative z-10 text-center space-y-2">
              <div className="mx-auto flex size-14 items-center justify-center rounded-2xl bg-muted/60 text-muted-foreground shadow-xs">
                <ImageIcon className="size-7" />
              </div>
              <p className="text-sm font-semibold text-foreground">{t("images.emptyPreview")}</p>
              <p className="max-w-xs text-xs text-muted-foreground">
                {t("images.emptyPreviewHint")}
              </p>
            </div>
          )}
        </div>

        {errorMessage ? (
          <div className="mt-3 rounded-xl border border-destructive/30 bg-destructive/10 p-3 text-xs text-destructive">
            {errorMessage}
          </div>
        ) : null}
      </section>

      {/* 图片全屏与参数详情 Dialog（大屏沉浸式视窗） */}
      <Dialog open={lightboxOpen} onOpenChange={setLightboxOpen}>
        <DialogContent className="w-[calc(100%-1rem)] max-w-[92rem] h-[94dvh] max-h-[94dvh] sm:w-[88vw] flex flex-col p-0 overflow-hidden gap-0 rounded-2xl border border-border/80 shadow-2xl bg-background">
          <DialogHeader className="p-3 pr-12 border-b border-border/70 flex flex-row flex-wrap items-center justify-between gap-2 bg-card/40 shrink-0">
            <div className="flex items-center gap-3">
              <div className="flex size-7 items-center justify-center rounded-lg bg-primary/10 text-primary">
                <ImageIcon className="size-4" />
              </div>
              <div className="space-y-0.5">
                <DialogTitle className="text-sm font-bold flex items-center gap-2">
                  {t("images.lightboxTitle")}
                </DialogTitle>
                <DialogDescription className="text-xs">
                  {t("images.lightboxDesc")}
                </DialogDescription>
              </div>
            </div>

            <div className="flex items-center gap-2">
              <Button
                variant="outline"
                size="sm"
                className="h-7 gap-1.5 text-xs font-medium cursor-pointer"
                onClick={() => setShowLightboxSidebar((prev) => !prev)}
                title={showLightboxSidebar ? t("images.pureViewTitle") : t("images.showParamsTitle")}
              >
                {showLightboxSidebar ? (
                  <>
                    <PanelRightClose className="size-3.5" />
                    <span>{t("images.pureView")}</span>
                  </>
                ) : (
                  <>
                    <PanelRightOpen className="size-3.5" />
                    <span>{t("images.showParams")}</span>
                  </>
                )}
              </Button>
            </div>
          </DialogHeader>

          {lightboxItem ? (
            <div className="flex flex-col md:flex-row flex-1 min-h-0 bg-background/50 overflow-hidden">
              {/* 大图主视窗：深色暗影影院背景 */}
              <div className="relative flex-1 min-w-0 h-full flex items-center justify-center bg-black/95 dark:bg-black p-1 sm:p-2 overflow-hidden min-h-0">
                <div className="pointer-events-none absolute inset-0 bg-grid-dots opacity-10" />
                <div className="relative h-full w-full flex items-center justify-center">
                  <ImageResultPreview
                    key={lightboxItem.url}
                    src={lightboxItem.url}
                    alt={t("images.resultAlt")}
                    sizes="100vw"
                  />
                </div>
              </div>

              {/* 右侧参数与操作面板 */}
              {showLightboxSidebar ? (
                <div className="w-full max-h-[45%] md:max-h-none md:w-64 lg:w-72 flex flex-col justify-between shrink-0 border-t md:border-t-0 md:border-l border-border/70 bg-card/75 p-3.5 space-y-3 overflow-y-auto chat-message-list-scrollbar animate-in slide-in-from-right-4 duration-200">
                  <div className="space-y-3">
                    <div className="space-y-1.5">
                      <span className="text-[11px] font-semibold text-muted-foreground uppercase tracking-wider block">
                        {t("images.specsTitle")}
                      </span>
                      <div className="flex items-center gap-1.5 flex-wrap">
                        {lightboxItem.resolution ? (
                          <Badge variant="secondary" className="text-[11px] font-semibold px-2 py-0.5">
                            {lightboxItem.resolution}
                          </Badge>
                        ) : null}
                        {lightboxItem.ratio ? (
                          <Badge variant="outline" className="text-[11px] font-medium px-2 py-0.5">
                            {t("images.ratioLabel", { ratio: lightboxItem.ratio })}
                          </Badge>
                        ) : null}
                        {lightboxItem.model ? (
                          <Badge variant="outline" className="max-w-full text-[11px] font-medium px-2 py-0.5" title={lightboxItem.model}>
                            <span className="truncate">{t("common.generatedWith", { model: lightboxItem.model })}</span>
                          </Badge>
                        ) : null}
                        {lightboxItem.format ? <Badge variant="outline" className="text-[11px] font-medium px-2 py-0.5">
                          {lightboxItem.format}
                        </Badge> : null}
                      </div>
                    </div>

                    <div className="space-y-1.5">
                      <label className="text-[11px] font-semibold text-muted-foreground uppercase tracking-wider block">
                        {t("images.promptTitle")}
                      </label>
                      <div className="rounded-xl border border-border/70 bg-muted/40 p-2.5 text-xs leading-relaxed max-h-56 overflow-y-auto text-foreground whitespace-pre-wrap font-mono chat-message-list-scrollbar">
                        {lightboxItem.prompt}
                      </div>
                    </div>
                  </div>

                  <div className="space-y-2 pt-2.5 border-t border-border/70 shrink-0">
                    <Button
                      variant="outline"
                      size="sm"
                      className="h-9 w-full gap-1.5 text-xs font-medium cursor-pointer shadow-2xs"
                      onClick={() => copyPrompt(lightboxItem.prompt)}
                    >
                      {copied ? (
                        <Check className="size-3.5 text-emerald-500" />
                      ) : (
                        <Copy className="size-3.5" />
                      )}
                      {copied ? t("images.copiedPrompt") : t("images.copyPrompt")}
                    </Button>
                    <Button
                      size="sm"
                      className="h-9 w-full gap-1.5 text-xs font-bold cursor-pointer shadow-sm"
                      onClick={() => downloadImage(lightboxItem.url)}
                    >
                      <Download className="size-3.5" />
                      {t("images.downloadFull")}
                    </Button>
                  </div>
                </div>
              ) : null}
            </div>
          ) : null}
        </DialogContent>
      </Dialog>
    </ActivityView>
  );
}
