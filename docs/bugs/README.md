# Bug 历史索引

这是 Bug 排查和修复记录的统一入口。**AI 接到 Bug 修复任务时先读本索引，按现象、错误码或模块查找，再打开匹配的详情；每次修复交付前，必须同时更新详情和本索引。** 不在仓库根目录新建 `BUGFIX_*.md`、修复报告或总结文档。

当前迁入了原 `known-errors.md` 的条目和 Git 中可追溯的根目录 Bug 报告。历史记录不是当前版本已经通过验证的证明；详情会区分源码核对、实际测试和待验证事项。

## 问题列表

按最近更新日期倒序维护；同一天按首次记录日期倒序。每个详情文档只保留一行索引。

| 问题 ID | 检索词 / 模块 | 摘要 | 状态 | 最近更新 | 详情 |
|---|---|---|---|---|---|
| BUG-20261210-video-panel-missing-gemini | 视频生成、omni1.2-flash、Veo、gemini、模型看不到、用不了、isVideoConfig、acceptsUploadedReferences、video-generation-panel | 独立视频生成页硬编码供应商白名单遗漏 `gemini`，且未对 `gemini` 开放本地参考素材上传；现改为直接复用 `providerOptions.video` 并将 `gemini` 加入本地上传支持 | 已修复，前端检查与 33 项单测通过；页面待刷新确认 | 2026-12-10 | [独立视频生成页遗漏 Gemini 模型](2026-12-10-video-panel-missing-gemini.md) |
| BUG-20261210-relay-internal-image-url | 图片生成、Errno 8、nodename nor servname provided、host.docker.internal、image download failed、_openai_image_result、text/html、b64_json、图片加载失败、中转站、Nano Banana 3 | 中转站返回的图片链接含 `host.docker.internal` 或命中 SPA 返回 200 HTML；现对非 GPT-Image 兼容中转默认请求 `b64_json` 并按字节头识别格式，同时保留 URL 内网改写与非图片正文拦截 | 已修复，本地回归通过；真实中转站待重试 | 2026-12-10 | [中转站图片链接返回内网域名](2026-12-10-relay-internal-image-url.md) |
| BUG-20261210-model-name-lowercased | 模型管理、模型系列、modelSeries、normalize_model、pick_model、大小写、小写、Nano Banana 3、中转站 | `normalize_model` 与 `pick_model` 强制把模型 ID 转为小写，导致区分大小写的中转站（如 `Nano Banana 3`）调用失败；现保留原始大小写并兼容空格别名 | 已修复，本地回归通过；真实中转站待重新保存后验证 | 2026-12-10 | [模型名称保存后被强制转小写](2026-12-10-model-name-lowercased.md) |
| BUG-20261022-chat-error-log-summary | 错误摘要、错误日志、failed to chat、CHAT_STREAM_FAILED、temperature、HTTPX2、TimeoutException、error_logs | 原先缺少安全诊断；SDK 更新后 HTTPX2 超时/连接类型再次漏识别，现共享 parser 同时支持两套传输 | 已修复，候选全量仅既有迁移失败；本地 13 组回归通过 | 2026-12-02 | [聊天错误日志丢失原因](2026-10-22-chat-error-log-summary.md) |
| BUG-20261022-claude-fable-temperature | claude-fable-5、temperature、non-default values、Sonnet 5.5、中转站 | 公共文本路由把非默认温度传给 Fable 5 导致拒绝；现省略该模型的显式温度，覆盖原生/兼容中转与补救调用 | 新 SDK/mock 回归通过；保留前缀限制见详情，真实中转站待验证 | 2026-12-02 | [Fable 温度限制](2026-10-22-claude-fable-temperature.md) |
| BUG-20261016-chat-fallback-usage-unmetered | 智能问答、输入 0、输出 0、花费为 0、Claude、message_start、message_delta、message_stop、stream_usage、纯文本补救、中转平台 | 应用漏计纯文本补救且 Claude 适配器丢弃 `message_start` 输入用量；现保留并合并已收到的 usage，缺少结束事件时记 warning。当前中转站仍未透传最终输出用量，需其修复协议或更换端点 | 应用侧已修复；新 SDK/mock 计费回归通过，中转站协议仍待实测 | 2026-12-02 | [智能问答补救流用量未计量](2026-10-16-chat-fallback-usage-unmetered.md) |
| BUG-20260920-episode-migration-test-scenes | test_episode_migration、NoSuchTableError、scenes、a1b2c3d4e5f6、LEGACY_SCHEMA、alembic、旧库升级 | 旧 fixture 的迁移链查询 scenes 表失败；2026-12-02 依赖更新前后全量均仅此模块失败，空白库迁移检查通过 | 已再次复现，未修复；旧库根因待定位 | 2026-12-02 | [test_episode_migration 旧库升级失败](2026-09-20-episode-migration-test-scenes.md) |
| BUG-20261119-chat-artifact-link-loopback-origin | 智能问答、generate_pdf、generate_docx、PDF、Word、下载链接、127.0.0.1:8080、SCENEFLOW_PUBLIC_BASE_URL、/api/chat/artifacts、artifactBffUrl、rewriteArtifactLinks、线上部署 | 线上未配置 SCENEFLOW_PUBLIC_BASE_URL 时签名链接指向回环地址，聊天正文的文档链接和图片未走同源代理而无法下载；现渲染与复制前改写为当前站点的 BFF 地址，历史消息同样生效 | 已修改待验证：单测、类型检查、lint 与浏览器实测均未执行 | 2026-11-19 | [问答文档链接指向回环地址](2026-11-19-chat-artifact-link-loopback-origin.md) |
| BUG-20261116-production-prompt-coherence | AI 生剧、漫剧、分镜拆解、BREAKDOWN_SYSTEM、shot_prompt、参考图依次是、连续性约束、承接块、转场、硬切、台词时长、cinematic anime、optimize_script、画面质量 | 成图模板描述了未发送的参考图、连续性约束引用上一镜的序号与承接块、硬切被发给视频模型、片段短于台词、剧本提示词写死 anime；现按实际参考图描述，重写拆解导演提示词并补充时长下限、表演与完成度要求 | 已修改，离线自检通过；真实模型成片效果未验证 | 2026-11-16 | [生剧提示词与衔接逻辑](2026-11-16-production-prompt-coherence.md) |
| BUG-20261116-skills-contract-defects | app/skills、SkillResult、extra_forbidden、INVALID_INPUT、to_tool、adapter、ModelSettings、baseUrl、lastFrame、existingShots、SkillExecutionError、SkillUnavailableError | 技能骨架评审：裸 SkillResult 装不了输出、协议比现有业务严、adapter 泄露原始校验错误并把模型配置暴露给 Agent、baseUrl 可带凭据等；现新增结果构造方法、脱敏错误明细、宿主绑定的工具 schema 并放宽 / 补齐校验 | 已修复，离线自检通过；尚无真实 runner 验证 | 2026-11-16 | [技能骨架协议缺陷](2026-11-16-skills-contract-defects.md) |
| BUG-20261106-image-history-preview-stale | 图片生成、历史记录、旧图残留、A 切 B、文图错位、next/image、onLoad、key、乱序响应 | 历史切换复用图片节点，新图加载前继续显示旧图；现原图预览按 URL 重建并显示加载/失败状态，全屏共用 | 前端检查、25 项测试及隔离浏览器回归通过 | 2026-11-06 | [历史切换旧图残留](2026-11-06-image-history-preview-stale.md) |
| BUG-20261106-image-relay-auto-size | 图片生成、GIF、GPT Image 2.6、New API、new_api_error、invalid_request、size must use the exact widthxheight format、auto、1024x1024、编辑图片、自动比例、比例变成正方形 | 兼容中转拒绝 GIF 的 auto 尺寸；2026-12-09 回归：兜底误覆盖静态图导致编辑自动比例变正方形，现收窄为仅中转 GIF 转 1024x1024 | 本地回归通过；真实中转待重试 | 2026-12-09 | [图片中转自动尺寸](2026-11-06-image-relay-auto-size.md) |
| BUG-20261104-image-history-loading | 图片历史、页面缓存、接口变慢、缩略图、thumbnailUrl、IntersectionObserver、分页、nextCursor | 历史小图使用高清原图且一次返回 50 条；新图增加私有 WebP 缩略图，列表按可视区域加载并按 20 条游标分页，旧图不补齐 | 已验证：后端五组自检、前端检查及 25 项测试、隔离浏览器回归通过；真实接口竞争瓶颈未实测 | 2026-11-04 | [图片历史加载压力](2026-11-04-image-history-loading.md) |
| BUG-20261104-relay-empty-gpt-response | gpt-6.1-sol-g、gpt-6.1-sol、gpt-5.6-sol、empty final content from agent、CHAT_STREAM_FAILED、Responses、estimated | 中转两个原始接口均返回成功但正文/输出 token 为 0，响应模型名与请求不同；绕过前端和 agent 仍可复现 | 实网确认中转响应为空；中转内部原因待排查，未修复 | 2026-11-04 | [GPT 中转空成功响应](2026-11-04-relay-empty-gpt-response.md) |
| BUG-20261103-assistant-ui-runtime-snapshot | getSnapshot、infinite loop、Maximum update depth、AssistantRuntimeProvider、ThreadListRuntimeImpl、LazyMemoizeSubject | 仅升级 tap 后暴露旧 core 线程列表快照每次新建对象的缺陷；更新官方配套依赖并新增快照/草稿回归测试 | 已验证：前端检查、25 项测试及实际 Next 菜单切换通过 | 2026-11-03 | [assistant-ui 快照循环](2026-11-03-assistant-ui-runtime-snapshot.md) |
| BUG-20261103-assistant-ui-activity-lifecycle | already unmounted、fiber、AssistantRuntimeProvider、tap、useResources、Activity | tap 0.9.3 在资源 hook 替换后隐藏/恢复会重复清理；更新官方配套版本，保留 Activity | 已验证：旧版最小复现、新版对照及实际 Next 菜单切换通过 | 2026-11-03 | [assistant-ui Activity 生命周期](2026-11-03-assistant-ui-activity-lifecycle.md) |
| BUG-20261103-video-generation-timer-label | 视频生成、计时、i18n、videos.generatingVideoWithSeconds | 视频面板引用不存在的翻译键导致计时显示键名；现改用 zh/en 已有的 videos.generatingWithSeconds | 前端检查及隔离浏览器模拟通过 | 2026-11-03 | [视频生成计时文案](2026-11-03-video-generation-timer-label.md) |
| BUG-20261103-chat-session-switch-blocked | 智能问答、切换会话、新建对话、回答生成中、isBusy、useChat、chat-session-registry、chat-runtime-store | 单个 useChat 实例随会话重建且 isSending/agentSteps 全局共享，回答中无法新建、其他会话被禁用、切回丢失进行中的回答；现每个会话一个 Chat 实例，忙碌状态按会话隔离，运行中会话有标记且暂不可删；兼容 Activity 及历史 URL | 前端检查及隔离浏览器模拟通过；真实模型未调用 | 2026-11-03 | [问答进行中无法切换或新建会话](2026-11-03-chat-session-switch-blocked.md) |
| BUG-20261103-workspace-page-state-reset | 菜单切换、页面缓存、生成中、视频生成、图片生成、音色设计、keep-alive、KeepAlivePages、Activity、MutationObserver、Portal | 路由切换卸载页面导致生成状态丢失；现由 shell 常驻请求控制器，官方 Activity 保留视图状态并清理隐藏 UI，浮层/媒体随切页收起 | 前端检查、隔离模拟及实际 Next 菜单切换通过；真实生成未调用 | 2026-11-03 | [切换菜单后生成页面状态丢失](2026-11-03-workspace-page-state-reset.md) |
| BUG-20261022-chat-final-text-stream | 工具后停止、content_delta、on_chat_model_end、assistantMessage、最终正文 | 过程说明已流式输出时，结束事件中的最终正文未补发；现按末次模型调用核对增量并补齐正文/提示 | 已修复，模拟流及相关回归通过；浏览器待验证 | 2026-10-22 | [最终正文实时增量遗漏](2026-10-22-chat-final-text-stream.md) |
| BUG-20260921-chat-repeat-previous-answer | 智能问答、旧回复、工具前过程说明、thinking-only、Sonnet 5.5、中转站、_final_answer | 历史边界修复后仍可能在本轮跳过空最终响应，误用工具前文字；现仅取末条响应，工具后空正文保留证据补救一次 | 已修复，八组后端及前端检查通过；真实中转站待验证 | 2026-10-22 | [问答误用旧内容与正文缺失](2026-09-21-chat-repeat-previous-answer.md) |
| BUG-20261022-chat-agent-tool-budget | 智能问答、GRAPH_RECURSION_LIMIT、Recursion limit of 12、重复工具、ChatToolBudget | 固定 12 步无收尾导致工具循环报错；新增每轮工具预算、并发重复复用、连续失败/超额后无工具回答，并保留结果及用量 | 已修复，八组后台自检和前端检查通过；真实模型待验证 | 2026-10-22 | [问答工具循环预算](2026-10-22-chat-agent-tool-budget.md) |
| BUG-20261022-docker-corepack-registry-timeout | Docker、Corepack、pnpm-10.28.1.tgz、registry.npmjs.org、ETIMEDOUT、ENETUNREACH、SCENEFLOW_NPM_REGISTRY | 官方 npm 源超时导致 pnpm 引导失败；支持切换源并复用缓存。再次反馈确认直接 build 仍选中默认官方源，补充显式 build-arg 命令 | Compose 配置及镜像源引导验证通过，完整构建待服务器验证 | 2026-10-22 | [Docker 下载 pnpm 超时](2026-10-22-docker-corepack-registry-timeout.md) |
| BUG-20260907-video-unsupported-fps | Seedance 2.0、Gemini、Veo、Developer API、fps=24、videos/generate | 表单省略不支持的 FPS；2026-10-21 新增 Gemini 接入时同步修正默认能力及 SDK 参数，旧配置中的 24 也不再传给 Developer API | 已修复，专项回归与前端检查通过；未调用付费模型 | 2026-10-21 | [不支持的 FPS 参数](2026-09-07-video-unsupported-fps.md) |
| BUG-20261012-config-test-frame-flags | test_config_service、test_video_capabilities_are_normalized_and_stored、supportsFirstFrame、supportsLastFrame、supportsStartEndFrames、normalize_video_capabilities、AssertionError | 首尾帧能力标志加入 normalize_video_capabilities 后测试期望字典未同步，配置测试自 2026-08-31 起在第 202 行失败并挡住其后用例；现补齐三个 False 标志，仅改测试 | 已验证，全量后端套件除既有 test_episode_migration 外通过 | 2026-10-12 | [配置测试首尾帧标志断言](2026-10-12-config-test-frame-flags.md) |
| BUG-20260922-chat-fetch-web-content-ssrf | 智能问答、fetch_web_content、SSRF、内网探测、follow_redirects、nip.io、0177.0.0.1、assert_public_url、MAX_RESPONSE_BYTES、CRAWL_TOTAL_TIMEOUT_SECONDS、crawl_service | 网页正文提取跟随重定向且不解析 DNS，公网地址跳转或指向回环的域名可读取内网页面，响应无大小/类型限制、无总时长上限；现解析地址逐跳校验、限制 2 MB 文本、整体 30 秒并脱敏日志 | 已修复，单测与本机 DNS 实测通过；DNS 重绑定与 Crawl4AI 远端抓取为已知限制 | 2026-09-22 | [网页正文提取 SSRF 与资源上限](2026-09-22-chat-fetch-web-content-ssrf.md) |
| BUG-20260922-chat-web-search-turn-cache | 智能问答、联网搜索、web_search、SearXNG、searched_cache、对比类问题、MAX_WEB_SEARCHES_PER_TURN、agent_service | 同一轮第二次不同关键词的搜索静默返回第一次的结果导致答非所问；现按关键词缓存、每轮最多 3 次不同搜索，超限返回说明文本；附带精简 SearXNG token 参数并停止记录搜索词 | 已修复，单测回归通过 | 2026-09-22 | [同轮搜索缓存串味](2026-09-22-chat-web-search-turn-cache.md) |
| BUG-20260922-chat-crawl4ai-markdown-shape | 智能问答、fetch_web_content、Crawl4AI、raw_markdown、fit_markdown、字典 repr、crawl_service、priority | Crawl4AI 0.5+ 的 /crawl 把 markdown 序列化为对象，代码按字符串处理把字典 repr 喂给模型；现兼容对象/字符串两种形态并安全读取标题，去掉无效 priority 字段 | 已修复，单测回归通过；真实 Crawl4AI 服务待验证 | 2026-09-22 | [Crawl4AI markdown 对象解析](2026-09-22-chat-crawl4ai-markdown-shape.md) |
| BUG-20260922-chat-web-search-prompt-unconfigured | 智能问答、web_search、SearXNG 未配置、系统提示词、_agent_system_prompt、is_searxng_configured | 未配置 SearXNG 时提示词仍宣称有 web_search 工具，模型会调用不存在的工具或编造搜索；现提示词按配置分支 | 已修复，单测回归通过 | 2026-09-22 | [未配置搜索时的提示词](2026-09-22-chat-web-search-prompt-unconfigured.md) |
| BUG-20260922-chat-search-step-display | 智能问答、执行流程、agent_step、共精选 N 条、检索到 N 条、formatStepDetail、英文界面、extract_crawl_step_summary、chat-message-list | 搜索结果头部计数在截断前生成、抓取完成 detail 是整段 Markdown、英文界面正则与后端文案不匹配；现先裁剪再计数、新增抓取摘要、前端按真实文案翻译 | 已修复，后端单测与前端类型检查/Lint 通过；浏览器未实测 | 2026-09-22 | [搜索步骤计数与文案](2026-09-22-chat-search-step-display.md) |
| BUG-20260921-chat-stream-busy-timeout-lag | 智能问答、延迟结束、悬挂、持续几秒钟才结束、busy_timeout、database is locked、SQLite 写锁死锁、persist_assistant_message、record_usage | 智能问答流式输出完毕后持久化层在未提交的 SQLite 写事务内嵌套调用 record_usage 触发单写锁死锁，阻塞重试直至 30s busy_timeout 超时才结束；现将计费日志解耦移至独立事务，回复结束时延从 31s 骤降至 0.01s | 已修复，真实端到端时序测量与全套单测通过 | 2026-09-21 | [智能问答回复完毕后延迟关闭](2026-09-21-chat-stream-busy-timeout-lag.md) |
| BUG-20260920-unauthorized-projects-redirect | 未登录、跳转登录、AuthGuard、projects、workbench、redirect、401、路由守卫 | 未登录访问 projects 菜单未重定向并导致 401 报错；现引入统一 AuthGuard 覆盖全站页面并支持登录后平滑回跳 | 已修复，类型检查、Lint 与单测通过 | 2026-09-20 | [未登录访问 projects 重定向](2026-09-20-unauthorized-projects-redirect.md) |
| BUG-20260920-mention-escape-cursor-position | MentionTextarea、PromptArea、Combobox、Escape、Esc、光标位置、cursorPosition、finalFocus | 输入框键入 @ 弹出素材引用浮层后按 Esc 键关闭，光标默认被重置到输入框开头；现引入 PromptArea Handle 并在关闭浮层后精准还原字符偏移量与选区 | 已修复，类型检查、Lint 与单测通过 | 2026-09-20 | [MentionTextarea Esc 光标还原](2026-09-20-mention-escape-cursor-position.md) |
| BUG-20260918-chat-image-tool-result-display | 智能问答、生成图片、generate_image、执行流程、agent_step、工具失败、Streamdown img、全屏预览、本地下载 | 图片工具结果只在流程框显示且模型手抄长 URL 导致坏链报错与重复；现升级为精致图片卡片、点击全屏 Lightbox 预览、BFF 本地下载、后端智能替换纠错 | 已修复，前后端回归与浏览器实测通过 | 2026-09-18 | [聊天图片工具结果展示](2026-09-18-chat-image-tool-result-display.md) |
| BUG-20260908-qwen-voice-design-target-model | Qwen、DashScope、qwen-voice-design、target_model、音色设计、qwen_voice_service | 任务模型被误作合成目标；共享适配器增加目标模型回退，账号音色 targetModel 元数据仍待对齐（2026-09-18 起项目任务不再写入账号音色库，仅剩独立音色页一处） | 本地回归通过，实网待验证 | 2026-09-18 | [Qwen 音色目标模型](2026-09-08-qwen-voice-design-target-model.md) |
| BUG-20260914-request-unit-metering | 视频、按次、按秒、unitName、quantity、record_usage | 按次配置仍按视频时长乘价；共享计费入口统一按次数量为 1，视频表单支持两种单位并保留保存值 | 本地专项回归通过，完整配置套件有既有失败 | 2026-09-14 | [按次计费量](2026-09-14-request-unit-metering.md) |
| BUG-20260910-chat-composer-draft-focus | 智能问答、输入框、焦点、草稿、isSendDisabled、isSending | 发送时整体禁用输入且等待回复结束才恢复焦点；现改为立即聚焦、持续编辑并单独限制发送 | 本地检查和模拟流浏览器验证通过 | 2026-09-10 | [聊天输入框焦点与草稿](2026-09-10-chat-composer-draft-focus.md) |
| BUG-20260910-chat-error-thinking-state | 智能问答、报错、思考框、执行流程、agentSteps、reasoning、onError | 错误回调未清理临时步骤及本轮思考；现统一清理并保留历史、正文和草稿 | 前端回归和模拟流浏览器验证通过 | 2026-09-10 | [聊天报错后思考区域残留](2026-09-10-chat-error-thinking-state.md) |
| BUG-20260910-mobile-responsive-layout | 移动端、响应式、320px、侧栏、分镜详情、素材弹窗、英文按钮、dvh、iOS | 补齐手机导航、纵向滚动、弹窗约束和按钮换行，调整平板表单列宽；折叠导航保留可访问名称 | 浏览器视口回归及前端检查通过，真机待验证 | 2026-09-10 | [移动端布局适配](2026-09-10-mobile-responsive-layout.md) |
| BUG-20260909-video-first-frame-default | 首帧、分镜图、视频提示词、videoFirstFrame、shot-row | 生成分镜图后视频编辑器自动填充首帧；已移除自动推导，手动选择仍保留 | 类型检查和现有回归通过，浏览器未验证 | 2026-09-09 | [视频首帧默认填充](2026-09-09-video-first-frame-default.md) |
| BUG-20260908-export-video-audio-missing | 视频导出、合并导出、音频丢失、concat_videos、export_service、无声音、FFmpeg、a=0 | concat 的 a=0 丢弃音轨；已增加探测、补齐与映射，但探测失败仍按无音频处理 | 正常路径已验证，探测失败待完善 | 2026-09-08 | [合并导出视频丢失音频](2026-09-08-export-video-audio-missing.md) |
| BUG-20260908-docker-pnpm-ignored-builds | ERR_PNPM_IGNORED_BUILDS、docker:build、Dockerfile、pnpm-workspace.yaml、allowBuilds、onlyBuiltDependencies、Corepack、pnpm 10 | Docker 构建前端镜像时因缺少 pnpm-workspace.yaml 拷贝及 packageManager 锁定导致 ERR_PNPM_IGNORED_BUILDS；已补充拷贝与版本锁定 | 已验证 | 2026-09-08 | [Docker 前端构建 pnpm 报错](2026-09-08-docker-pnpm-ignored-builds.md) |
| BUG-20260907-admin-tables-double-border | 管理后台、Table、border、border-radius、admin/users、admin/usage-logs、admin/error-logs、admin/invitation-codes、admin/redemption-codes、双边框 | 管理后台 5 个页面外层冗余包装 div 导致与 Table 组件内置容器叠加产生双重边框与圆角不一致；已移除冗余包装 | 已验证 | 2026-09-07 | [后台表格双边框](2026-09-07-admin-tables-double-border.md) |
| BUG-20260907-sqlite-persistence | SQLite、Docker、DATABASE_URL、SCENEFLOW_DB_PATH、本地迁移、数据丢失、WAL、挂载权限 | 移除旧变量，统一 DATABASE_URL；本地旧库已迁至 data/app.db，逐表/哈希校验和三项后端回归通过 | 本地已验证，容器待验证 | 2026-09-07 | [SQLite 部署持久化](2026-09-07-sqlite-persistence.md) |
| BUG-20260907-generation-editor-reset | 重置、历史记录、图片、视频、音色 | 历史回填后缺少新建编辑入口；三个面板支持重置并保留历史 | 已修复，验证范围见详情 | 2026-09-07 | [生成编辑器重置](2026-09-07-generation-editor-reset.md) |
| BUG-20260904-video-reference-save | 视频提示词、@素材、videoReferences、validate_video_reference_counts | 保存视频引用时调用参数不匹配；历史修复后仍有配置解析和校验缺口 | 部分修复，待验证 | 2026-09-07 | [视频参考素材保存](2026-09-04-video-reference-save.md) |
| BUG-20260901-breakdown-invalid-json | BREAKDOWN_INVALID_JSON、502、分镜拆解、JSON、转义、截断 | 模型响应格式差异导致拆解失败；兼容解析和回归样例已存在 | 历史修复，未复跑 | 2026-09-07 | [分镜拆解 JSON 兼容](2026-09-01-breakdown-invalid-json.md) |

## 排查和归档规则

1. **先检索，再定位。** 先在上表搜索错误码、现象和模块，再读相关详情中的触发条件、根因、代码入口和验证记录。历史方案必须与当前代码核对，不能直接照抄。需要现场信息时再结合请求 ID、错误日志和当前复现结果。
2. **同一问题更新原文档。** 相同根因复发时追加日期、复现和修复/验证记录，并更新索引状态；不要另建一份重复总结。不同根因独立建档，相关问题互相链接。一项任务修复多个独立问题时分别记录。
3. **新问题固定位置。** 详情文件为 `docs/bugs/YYYY-MM-DD-short-topic.md`，日期为首次记录日期，主题使用简短英文 kebab-case。问题 ID 为 `BUG-YYYYMMDD-short-topic`，在索引中唯一；后续更新保留原文件名和 ID。
4. **每次修复都留证据。** 无论改动大小，都在同一次交付中更新详情和索引，记录实际修改位置、根因、验证命令及结果。未复现、未执行、失败或受阻如实标注；有测试文件不等于测试通过，没有提交时不编造 commit。
5. **索引只放摘要。** 具体分析和复现过程放详情；长期规则更新对应架构/约定文档并在详情中链接。不要把待办清单、普通功能开发或每轮聊天都变成 Bug 报告。
6. **保留可追溯性和隐私。** 迁移旧报告注明原路径、来源提交和验证局限；移动文件同步修正索引/引用。只放脱敏的最小复现和诊断信息，不复制密钥、JWT、签名链接、完整脚本、聊天内容或原始模型输出。

这些是仓库内的工作约定，由 [AGENTS.md](../../AGENTS.md#bug-fix-workflow) 和导入它的 CLAUDE.md 约束后续 AI 工作；不是后台自动生成报告的程序。旧 [known-errors.md](../reference/known-errors.md) 仅保留跳转，不再维护第二份历史列表。

## 详情最小模板

新建记录时使用以下结构，填写真实信息；已有文档补充相应字段即可，不为排版重写历史。

```markdown
# BUG-YYYYMMDD-short-topic：问题标题

- 首次记录：YYYY-MM-DD
- 最近更新：YYYY-MM-DD
- 状态：待定位 / 已修改待验证 / 已验证 / 历史记录待复核
- 检索词：错误码、用户现象、模块、关键函数

## 现象与复现
影响的页面/API、触发条件、预期和实际表现、最小复现步骤。

## 根因与定位
共享问题入口和代码链接；区分已确认原因与待验证假设。

## 修复与影响
改了什么、涉及哪些调用方、仍有什么限制；关联长期规则文档。

## 验证
实际执行的命令/手工步骤、结果、未执行项及原因；不要把建议步骤写成通过。

## 历史与关联
按日期追加复发/修复记录，附已有 commit/PR/旧报告出处及相关问题链接。
```

执行验证遵循 [测试约定](../conventions/testing.md)；HTTP 错误消息查 [错误清单](../reference/error-codes.md)，代码入口查 [代码地图](../architecture/code-map.md)。
