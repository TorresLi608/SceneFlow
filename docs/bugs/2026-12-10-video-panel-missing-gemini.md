# BUG-20261210-video-panel-missing-gemini：独立视频生成页下拉列表遗漏 Gemini 视频模型（含 omni1.2-flash / Veo）

- 首次记录：2026-12-10
- 最近更新：2026-12-10
- 状态：已修复，前端静态检查与单测通过；页面交互待用户刷新确认
- 检索词：视频生成、omni1.2-flash、Veo、gemini、模型看不到、用不了、isVideoConfig、acceptsUploadedReferences、video-generation-panel

## 现象与复现
1. 在「模型管理」中新增并启用用途为 `video`、供应商为 `gemini` 的配置（例如 `omni1.2-flash` 或 `veo-3.1-lite-generate-preview`）。
2. 进入独立「视频生成」页面（`/videos`）。
3. 预期：模型下拉列表中可选择该 `gemini` 视频模型，并支持本地上传参考图/参考视频。
4. 实际：该配置完全不出现在下拉列表中，导致无法选用。

## 根因与定位
已确认根因位于 [video-generation-panel.tsx](../../frontend/src/app/(workspace)/videos/_components/video-generation-panel.tsx)：
1. `isVideoConfig` 内部硬编码了旧的供应商白名单 `["doubao", "qwen", "grok", "sand"]`，遗漏了 `gemini`（以及历史兼容值 `google`），与 [model-providers.ts](../../frontend/src/lib/model-providers.ts) 和后端 [config_service.py](../../backend/app/services/config_service.py) 中允许的 `video` 供应商集合脱节。
2. 同文件 `acceptsUploadedReferences` 也硬编码为 `["qwen", "grok", "sand"]`，同样遗漏 `gemini`，即使模型显示出来也会隐藏本地上传参考图/参考视频入口（实际上 Gemini 原生接口及 `chat_completions`/`openai_videos` 中转均支持 base64 data URI）。

只读核对本地数据库 `model_configs` 确认，用户新建的 `omni1.2-flash` 配置（`provider='gemini'`、`purpose='video'`、`api_protocol='chat_completions'`、`is_enabled=1`）已正确入库，唯一阻断为上述前端过滤逻辑。

## 修复与影响
- [model-providers.ts](../../frontend/src/lib/model-providers.ts)：新增 `isSupportedVideoConfig`（直接从 `providerOptions.video` 派生支持的供应商集合，并兼容历史 `google`）和 `acceptsUploadedVideoReferences`（包含 `qwen`、`gemini`、`grok`、`sand`）。
- [video-generation-panel.tsx](../../frontend/src/app/(workspace)/videos/_components/video-generation-panel.tsx)：改为复用上述两个公共判断函数，不再维护易漂移的局部硬编码白名单。
- [model-providers.test.mts](../../frontend/src/lib/model-providers.test.mts)：新增单测覆盖 `gemini`（`omni1.2-flash`、`veo-*`）、`google` 及其他全部视频供应商的可选性与本地上传权限。
- 影响范围：仅影响独立「视频生成」页的模型过滤与参考素材上传开关；其余页面（AI 生剧项目设置等）经检索无同类硬编码过滤。

## 验证
- 执行：
  ```bash
  cd frontend
  pnpm exec tsc --noEmit
  pnpm lint
  node --no-warnings --experimental-strip-types --test src/lib/*.test.mts 'src/app/(workspace)/admin/users/_components/user-list.test.mts'
  ```
- 结果：TypeScript 类型检查通过，ESLint 通过，33/33 项单测通过（含新增 2 项 `model-providers.test.mts`）。
- 未执行项：未启动浏览器实测 `/videos` 页面与真实中转站视频生成请求，需用户刷新页面确认。

## 历史与关联
- 2026-12-10：用户反馈新配置的 `omni1.2-flash` 在视频生成页不可用；定位并修复两处硬编码白名单。
