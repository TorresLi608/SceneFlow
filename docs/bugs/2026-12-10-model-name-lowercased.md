# BUG-20261210-model-name-lowercased：保存模型配置时强制转小写导致中转站调用失败

- 首次记录：2026-12-10
- 最近更新：2026-12-10
- 状态：已修复，本地回归通过；真实中转站待重新编辑保存后验证
- 检索词：模型管理、模型系列、modelSeries、normalize_model、pick_model、大小写、小写、Nano Banana 3、nano banana 3、中转站

## 现象与复现

用户在模型管理中为第三方中转站配置图片模型 `Nano Banana 3`（含大写字母与空格），点击保存后，表单回显与数据库保存的值被强制变成 `nano banana 3`，导致向区分大小写的中转站发起生成请求时失败。

本地调用 `normalize_config_payload({"purpose": "image", "provider": "gemini", "modelSeries": "Nano Banana 3", ...})` 与 `pick_model("gemini", "Nano Banana 3")` 均稳定复现输出被转为小写 `"nano banana 3"`。

## 根因与定位

- [config_service.py](../../backend/app/services/config_service.py) 的 `normalize_model` 对 `deepseek`、`doubao`、`openai`、`gemini`、`anthropic`、`grok`、`sand` 等供应商的 `modelSeries` 强制执行了 `.lower()`。
- [router.py](../../backend/app/llms/router.py) 的 `pick_model` 在运行时解析模型名时同样对上述供应商执行了 `.lower()`，导致即便数据库保留原始大小写，在对话、图片、视频等调用链中仍会被强制转小写。
- 此外，Nano Banana 3 / 2.1 的能力识别正则（[router.py](../../backend/app/llms/router.py)、[config_service.py](../../backend/app/services/config_service.py)、[model-config-manager.tsx](../../frontend/src/app/(workspace)/admin/models/_components/model-config-manager.tsx)、[image-generation-panel.tsx](../../frontend/src/app/(workspace)/images/_components/image-generation-panel.tsx)）仅匹配连字符形式 `nano-banana-3`，未兼容中转站常见的空格命名 `Nano Banana 3`。
- 共享调用方：`normalize_config_payload`、`active_model_config`、`chat_service._row_chat_config`、`ModelRouter.chat_model` 等全部模型配置保存与解析路径；内部能力表查找（如 `VIDEO_MODEL_CAPABILITIES`、`_gemini_image_size`、`supports_image_gif`）均已自行做 `.lower()`，不依赖存储值为小写。

## 修复与影响

- `normalize_model` 与 `pick_model` 改为仅去除首尾空白（`.strip()`），完整保留用户配置或模型发现返回的原始大小写，透传给上游/中转站。
- Nano Banana 3 / 2.1 的前后端能力识别改为同时兼容连字符与空格分隔（例如 `gemini-nano-banana-3` 与 `Nano Banana 3` 均可正确识别默认 14 张参考图及专属选项）。
- 同步更新了原有依赖强制小写的两处配置单测断言（`Grok-4.7`、`MAGI-2`），并新增中转站大小写保留与空格别名回归用例。无数据库 schema 变更。

## 验证

- 后端：在 `backend/` 使用临时 `SCENEFLOW_PRIVATE_GENERATED_DIR`，执行 `sh scripts/run_tests.sh test_config_service test_images test_chat_balance test_model_protocols test_video_service test_agent_service`：6/6 通过。
- 前端：在 `frontend/` 执行 `pnpm exec tsc --noEmit`、`pnpm lint` 及 `node --no-warnings --experimental-strip-types --test src/lib/*.test.mts 'src/app/(workspace)/admin/users/_components/user-list.test.mts'`：全部通过（31/31）。
- `git diff --check` 通过。
- 剩余限制：已有数据库中被旧逻辑保存为 `nano banana 3` 的历史配置不会自动回写，需用户在模型管理中重新编辑保存为 `Nano Banana 3` 后再测真实中转站；本次未直接请求用户真实中转站。

## 历史与关联

- 2026-12-10：用户在中转站配置 `Nano Banana 3` 时首次报告保存后被转为小写，建立本记录。
