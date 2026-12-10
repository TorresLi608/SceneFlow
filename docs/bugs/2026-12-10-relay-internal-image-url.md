# BUG-20261210-relay-internal-image-url：中转站图片响应返回内网域名 host.docker.internal 导致下载失败

- 首次记录：2026-12-10
- 最近更新：2026-12-10
- 状态：已修复，本地回归通过；真实中转站待重试
- 检索词：图片生成、Errno 8、nodename nor servname provided、host.docker.internal、image download failed、_openai_image_result、中转站、Nano Banana 3

## 现象与复现

用户通过第三方兼容中转站调用 `Nano Banana 3` 生成图片时失败，初始报错仅显示 `AI 图片生成失败：[Errno 8] nodename nor servname provided, or not known`。补充失败阶段与主机名诊断后，确认报错为 `image download failed (host=host.docker.internal)`：中转站生成接口本身返回 200，但响应体 `data[0].url` 中的主机名是容器内网地址 `host.docker.internal`（而非中转站公网域名），导致宿主机下载图片时 DNS 解析失败。

## 根因与定位

- [router.py](../../backend/app/llms/router.py) 的 `_openai_image_result` 原先直接请求上游返回的 `data[0].url`，且未记录失败阶段与目标域名，难以区分“中转连接失败”与“返回图片链接不可达”。
- 部分 Docker 部署的中转站或上游节点未正确透传外部 `Host`，导致临时图片地址拼接出 `host.docker.internal` / `localhost` / `127.0.0.1` 等不可路由主机，而实际图片路径在中转站公网域名下可访问。

## 修复与影响

- 在 [router.py](../../backend/app/llms/router.py) 新增 `_resolve_relay_image_url`：当 `data[0].url` 的主机名属于 `host.docker.internal`、`localhost`、`127.0.0.1`、`0.0.0.0`、`::1` 且本次请求配置了公网 `base_url` 时，安全改写 `scheme` 与 `netloc` 为该中转站已校验的公网源（保留原路径与查询参数）；正常公网图片链接保持不变。
- `generate_image`、`edit_image` 与 `_generate_grok_image` 调用 `_openai_image_result` 时传入 `fallback_base_url`，同时对连接/下载异常补充脱敏的 `host=...` 诊断信息（不暴露密钥或签名参数）。

## 验证

- 在 `backend/` 使用临时 `SCENEFLOW_PRIVATE_GENERATED_DIR` 执行 `sh scripts/run_tests.sh test_images`：通过（含新增的 `test_openai_compatible_image_rewrites_internal_relay_download_host` 用例）。
- `git diff --check` 通过。
- 剩余限制：若中转站公网域名并未反向代理该临时路径（如返回 404），改写后会报 `image download status 404`，需中转站修复其图片地址生成配置；本次未直接调用真实中转站。

## 历史与关联

- 2026-12-10：与 [BUG-20261210-model-name-lowercased](2026-12-10-model-name-lowercased.md) 同日排查同一中转站接入问题时发现并修复。
- 2026-12-10（追加修复）：用户重试后改写为中转站公网域名，下载返回 HTTP 200 但响应体实际是中转站前端 SPA 的 `<!doctype html>` 页面（1020 字节）；`_openai_image_result` 原先未校验 `Content-Type` 或正文特征，把 HTML 误保存为 `.png` 并扣费，导致缩略图与预览均显示“图片加载失败”。现增加非图片响应拦截（拒绝非 `image/*` 响应与 HTML/JSON 正文，并在报错中附带 `host + path` 以便确认缺失路径前缀）。验证：临时媒体目录下 `sh scripts/run_tests.sh test_images` 通过。
- 2026-12-10（根治绕过）：用户实测 `curl` 传入 `response_format="b64_json"` 后，中转站直接返回完整 JPEG `b64_json`，彻底绕过坏掉的 `host.docker.internal/tmp/openai-image-*.png` 临时链接。现对非 `gpt-image*` 的兼容中转静态图请求默认附带 `response_format="b64_json"`，并在 `_openai_image_result` 中根据解码字节头识别真实格式（如 JPEG 返回 `jpg` 而不误标 `png`）。验证：临时媒体目录下 `sh scripts/run_tests.sh test_images test_config_service test_generation_records test_storyboard_api test_project_cover` 通过。
