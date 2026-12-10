import type { ConfigPurpose, UserConfig } from "@/types/auth";

export interface ProviderOption {
  value: string;
  label: string;
  modelSeries: string;
  baseUrl?: string;
  docsUrl?: string;
}

export type ConnectionMode = "direct" | "relay";
type Translate = (key: string) => string;

const chatProviderOptions: ProviderOption[] = [
  {
    value: "qwen",
    label: "Qwen",
    modelSeries: "",
    baseUrl: "https://dashscope.aliyuncs.com/compatible-mode/v1",
    docsUrl: "https://help.aliyun.com/zh/model-studio/compatibility-of-openai-with-dashscope",
  },
  {
    value: "doubao",
    label: "Doubao",
    modelSeries: "",
    baseUrl: "https://ark.cn-beijing.volces.com/api/v3",
    docsUrl: "https://www.volcengine.com/docs/82379/1263482",
  },
  {
    value: "deepseek",
    label: "DeepSeek",
    modelSeries: "",
    baseUrl: "https://api.deepseek.com",
    docsUrl: "https://api-docs.deepseek.com/",
  },
  {
    value: "anthropic",
    label: "Claude",
    modelSeries: "",
    baseUrl: "https://api.anthropic.com",
    docsUrl: "https://docs.anthropic.com/en/api/messages",
  },
  {
    value: "openai",
    label: "OpenAI",
    modelSeries: "",
    baseUrl: "https://api.openai.com/v1",
    docsUrl: "https://platform.openai.com/docs/api-reference/chat",
  },
  {
    value: "gemini",
    label: "Gemini",
    modelSeries: "",
    baseUrl: "https://generativelanguage.googleapis.com/v1beta/openai",
    docsUrl: "https://ai.google.dev/gemini-api/docs/openai",
  },
  {
    value: "grok",
    label: "Grok",
    modelSeries: "",
    baseUrl: "https://api.x.ai/v1",
    docsUrl: "https://docs.x.ai/docs/overview",
  },
  {
    value: "custom",
    label: "Other",
    modelSeries: "",
    baseUrl: "",
  },
];

export const providerOptions: Record<ConfigPurpose, ProviderOption[]> = {
  general: chatProviderOptions,
  script: chatProviderOptions,
  image: [
    {
      value: "openai",
      label: "OpenAI",
      modelSeries: "",
      baseUrl: "https://api.openai.com/v1",
      docsUrl: "https://platform.openai.com/docs/api-reference/images",
    },
    {
      value: "gemini",
      label: "Gemini",
      modelSeries: "",
      baseUrl: "https://generativelanguage.googleapis.com/v1beta",
      docsUrl: "https://ai.google.dev/gemini-api/docs/image-generation",
    },
    {
      value: "qwen",
      label: "Qwen",
      modelSeries: "",
      baseUrl: "https://dashscope.aliyuncs.com/api/v1",
      docsUrl: "https://platform.qianwenai.com/docs/developer-guides/image-generation/text-to-image",
    },
    {
      value: "grok",
      label: "Grok",
      modelSeries: "",
      baseUrl: "https://api.x.ai/v1",
      docsUrl: "https://docs.x.ai/developers/model-capabilities/images/generation",
    },
  ],
  video: [
    {
      value: "doubao",
      label: "Doubao",
      modelSeries: "",
      baseUrl: "https://ark.cn-beijing.volces.com/api/v3",
      docsUrl: "https://www.volcengine.com/docs/82379",
    },
    {
      value: "qwen",
      label: "Qwen",
      modelSeries: "",
      baseUrl: "https://dashscope.aliyuncs.com/api/v1",
      docsUrl: "https://platform.qianwenai.com/docs/developer-guides/video-generation/text-to-video",
    },
    {
      value: "gemini",
      label: "Gemini",
      modelSeries: "",
      baseUrl: "https://generativelanguage.googleapis.com/v1beta",
      docsUrl: "https://ai.google.dev/gemini-api/docs/veo",
    },
    {
      value: "grok",
      label: "Grok",
      modelSeries: "",
      baseUrl: "https://api.x.ai/v1",
      docsUrl: "https://docs.x.ai/developers/model-capabilities/video/generation",
    },
    {
      value: "sand",
      label: "Sand AI",
      modelSeries: "magi-2",
      baseUrl: "https://api.sand.ai",
      docsUrl: "https://platform.sand.ai/docs",
    },
  ],
  audio: [
    {
      value: "qwen",
      label: "Qwen Voice Design",
      modelSeries: "qwen3-tts-vd-realtime-2025-12-16",
      baseUrl: "https://dashscope.aliyuncs.com/api/v1",
      docsUrl: "https://help.aliyun.com/zh/model-studio/qwen-voice-design",
    },
  ],
};

export const providerLabelMap = Object.fromEntries(
  Object.values(providerOptions)
    .flat()
    .map((option) => [option.value, option.label])
) as Record<string, string>;

const providerLabelKeyMap: Record<string, string> = {
  anthropic: "provider.anthropic",
  custom: "provider.custom",
  deepseek: "provider.deepseek",
  doubao: "provider.doubao",
  gemini: "provider.gemini",
  grok: "provider.grok",
  openai: "provider.openai",
  qwen: "provider.qwen",
  sand: "provider.sand",
  system: "provider.system",
  edge: "provider.edge",
};

export function providerLabel(provider: string, t?: Translate) {
  provider = provider === "google" ? "gemini" : provider;
  const key = providerLabelKeyMap[provider];
  return key && t ? t(key) : providerLabelMap[provider] ?? provider;
}

export function defaultProviderOption(purpose: ConfigPurpose = "script") {
  return providerOptions[purpose][0] ?? chatProviderOptions[0]!;
}

export function providerOption(purpose: ConfigPurpose, provider: string) {
  return providerOptions[purpose].find((option) => option.value === provider);
}

export function isRelayConnection(provider: string, mode: ConnectionMode) {
  return provider === "custom" || mode === "relay";
}

export function providerBaseUrl(purpose: ConfigPurpose, provider: string) {
  return providerOption(purpose, provider)?.baseUrl ?? "";
}

export function connectionModeFromConfig(config: UserConfig): ConnectionMode {
  if (config.provider === "custom") {
    return "relay";
  }
  return config.baseUrl && config.baseUrl !== providerBaseUrl(config.purpose, config.provider) ? "relay" : "direct";
}

export function baseUrlForConnection(purpose: ConfigPurpose, provider: string, mode: ConnectionMode) {
  return isRelayConnection(provider, mode) ? "" : providerBaseUrl(purpose, provider);
}

export function configsByPurpose(
  configs: readonly UserConfig[],
  isMatch: (config: UserConfig) => boolean
) {
  return configs.reduce<Partial<Record<ConfigPurpose, UserConfig>>>((acc, config) => {
    if (isMatch(config) && !acc[config.purpose]) {
      acc[config.purpose] = config;
    }
    return acc;
  }, {});
}

const SUPPORTED_VIDEO_PROVIDERS = new Set(
  providerOptions.video.map((option) => option.value)
);

/** 判断模型配置是否可在独立「视频生成」页面选用，统一复用视频供应商目录，避免新增供应商被遗漏。 */
export function isSupportedVideoConfig(
  config: Pick<UserConfig, "purpose" | "provider" | "isEnabled" | "modelSeries">
): boolean {
  const provider = config.provider === "google" ? "gemini" : config.provider;
  return (
    config.purpose === "video" &&
    SUPPORTED_VIDEO_PROVIDERS.has(provider) &&
    config.isEnabled &&
    Boolean(config.modelSeries.trim())
  );
}

/** 判断视频供应商是否支持在独立视频生成页直接上传本地参考素材（base64 data URI 或服务端中转上传）。 */
export function acceptsUploadedVideoReferences(provider?: string): boolean {
  const normalized = provider === "google" ? "gemini" : (provider ?? "");
  return ["qwen", "gemini", "grok", "sand"].includes(normalized);
}
