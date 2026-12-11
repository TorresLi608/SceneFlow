# SceneFlow Backend

Verified on **2026-09-07**, with voice-design contracts and export-audio behavior rechecked on **2026-09-08**, voice-workspace isolation plus the history `retentionDays` field updated on **2026-09-18**, and per-menu retention windows (image, video, chat, voice) added on **2026-09-20**. Start with the [documentation index](../docs/README.md), [code map](../docs/architecture/code-map.md), and [data flow](../docs/architecture/data-flow.md). This file owns environment variables, provider notes, and the endpoint inventory.

## Run and check

Python 3.11; the repository's existing virtual environment is `backend/.venv`. For a first setup:

```bash
cd backend
python3.11 -m venv .venv
.venv/bin/python -m pip install --upgrade -c constraints.txt pip setuptools
.venv/bin/pip install -r requirements.txt
# Copy .env.example to .env only if no local configuration exists yet.
.venv/bin/python -m uvicorn app.main:app --host 0.0.0.0 --port 8080
```

From the root, `npm run install:backend` creates/installs the venv and `npm run dev:backend` starts it through `scripts/dev-backend.mjs`. That launcher terminates processes occupying `PORT` before starting; inspect the owner or use direct uvicorn on a free port. It forwards termination signals and cleans up its child. It does not enable uvicorn reload.

The dependency snapshot was updated in three batches on **2026-12-02**, with Google GenAI upgraded to `google-genai 3.8.0` / `langchain-google-genai 4.5.4` on **2026-12-08**. `requirements.txt` declares direct dependencies and loads `constraints.txt`, which pins the tested runtime closure and bootstrap tools for both local installs and Docker. OpenAI, Anthropic, and Google GenAI 3.x all use HTTPX2; the application's own HTTP calls use HTTPX. Docker installs system CA certificates for HTTPX2's trust store. Because `google-genai` 3.x restricts `models.generate_videos` to Vertex/Enterprise mode and defaults Developer API calls to `v1`, native Gemini Veo video uses direct `v1beta` REST (`predictLongRunning` / operations / file download) and Gemini image/discovery clients explicitly request `v1beta` unless a URL pins another version. The official `volcengine-ark-runtime` package supplies the unchanged `volcenginesdkarkruntime` import. See [backend dependency maintenance](../docs/reference/backend-dependencies.md) for versions, replacement steps, and verification limits.

`app/core/config.py` loads `backend/.env`; process environment takes precedence. Startup upgrades Alembic, seeds/enables the configured super admin, clears orphaned project/media busy flags, and starts the in-process job worker. Completed media survives startup cleanup; interrupted work is not resumed.

FFmpeg and ffprobe must be on PATH for auditions, timbre sheets, and exports. Pillow merges images. The Docker image includes FFmpeg; [local setup](../docs/reference/local-setup.md) describes ports, persistent volumes, and backups.

```bash
cd backend
check_dir=$(mktemp -d)
SCENEFLOW_PRIVATE_GENERATED_DIR="$check_dir/media" sh scripts/run_tests.sh $(rg --files tests -g 'test_*.py' | sed 's#^tests/##; s#\.py$##')
DATABASE_URL="sqlite:///$check_dir/schema.db" SCENEFLOW_PRIVATE_GENERATED_DIR="$check_dir/media" .venv/bin/alembic upgrade head
DATABASE_URL="sqlite:///$check_dir/schema.db" SCENEFLOW_PRIVATE_GENERATED_DIR="$check_dir/media" .venv/bin/alembic check
```

The test runner requires module names, overrides `DATABASE_URL` with a temporary database, runs each module in a separate interpreter, and reports all failures. `tests/run_all.py` is not isolated. See [testing](../docs/conventions/testing.md) for targeted checks and [OpenAPI regeneration](../docs/conventions/README.md#keeping-generated-docs-current) for the existing script. Do not test against `data/app.db` or `backend/private_generated/`.

## Environment

The new [production skills architecture](../docs/architecture/production-skills.md) under `app/skills/` is currently a **phase-one skeleton**: five input/output contracts, a pure base/registry, and optional LangChain adapters. Importing the core requires only Pydantic, without database or application startup. Run `test_skills` through the isolated test runner to verify it. Real provider execution, API/Agent migration, independent SDK packaging and MCP Stdio are subsequent phases; no new skills environment variables or runnable MCP command exist yet.

| Variable | Default / effect |
|---|---|
| `PORT` | `8080`; read by the development launcher (direct uvicorn uses its CLI `--port`) |
| `DATABASE_URL` | The only database setting for local development and deployment. SQLite URL; defaults to repository-root `data/app.db` when unset/empty, or `sqlite:////app/data/app.db` in the Docker image. Explicit relative URLs follow the working directory. |
| `SCENEFLOW_PRIVATE_GENERATED_DIR` | `./private_generated`; created/chmodded at app import |
| `SCENEFLOW_ENV` | `development`; production rejects development security secrets |
| `SCENEFLOW_JWT_SECRET` | Development default; signs sessions and derives the artifact-signing key |
| `SCENEFLOW_AES_KEY` | Development default, SHA-256-derived AES-256 key for provider secrets |
| `SCENEFLOW_SUPER_ADMIN_USERNAME` | `superAdmin`; trimmed login name, 3–64 characters. Renames the legacy default admin in place; occupied names fail startup. |
| `SCENEFLOW_SUPER_ADMIN_PASSWORD` | `superAdmin@123`; applied when creating the account, not a password reset on every startup |
| `SCENEFLOW_PUBLIC_BASE_URL` | `http://127.0.0.1:8080`; absolute signed artifact URL origin |
| `SCENEFLOW_CORS_ORIGINS` | `http://localhost:4000,http://127.0.0.1:4000`; comma separated |
| `SCENEFLOW_MAX_CONTEXT_TOKENS` | `100000`, minimum configured budget 10000 |
| `SCENEFLOW_LOG_LEVEL` | `INFO` |
| `SCENEFLOW_WORKER_ENABLED` | Enabled; `0`, `false`, or `no` disables queue consumption for manual test draining |
| `SCENEFLOW_CJK_FONT_PATH` | Optional PDF font override; common local fonts are auto-detected |
| `SCENEFLOW_CJK_FONT_NAME` | `Arial Unicode MS`; generated Word document font |
| `SCENEFLOW_SEARXNG_BASE_URL` | Empty; self-hosted SearXNG origin. When set, chat registers the `web_search` tool. The instance must list `json` under `search.formats` in its `settings.yml` (the default is HTML only, so JSON requests get HTTP 403) and its bot limiter must allow API clients. |
| `SCENEFLOW_SEARXNG_ENGINE_TOKEN` | Empty; sent as the SearXNG `tokens` parameter for private engines and as a bearer header for a reverse proxy |
| `SCENEFLOW_SEARXNG_ENGINES` | Empty; comma-separated engine names (`wechat`/`weixin`/`wx` alias to `sogou wechat`). Empty uses the built-in engine list; a configured list whose engines are all unresponsive falls back to it. |
| `SCENEFLOW_SEARXNG_RESULT_COUNT` | `4`, clamped 1–10; results handed to the model per search |
| `SCENEFLOW_SEARXNG_MAX_SNIPPET_CHARS` | `180`, clamped 50–1000; characters per result snippet |
| `SCENEFLOW_SEARXNG_MAX_TOTAL_CHARS` | `900`, clamped 200–5000; total search text per call |
| `SCENEFLOW_CRAWL4AI_BASE_URL` | Empty; Crawl4AI REST service used first by `fetch_web_content`. Without it the built-in HTML extractor runs. |
| `SCENEFLOW_CRAWL4AI_API_TOKEN` | Empty; bearer token for that service |
| `SCENEFLOW_CRAWL4AI_MAX_CHARS` | `2000`, clamped 500–10000; extracted page text handed to the model |
| `SCENEFLOW_SMTP_HOST` | Empty; SMTP server |
| `SCENEFLOW_SMTP_USER` | Empty; SMTP login and default sender |
| `SCENEFLOW_SMTP_PASSWORD` | Empty |
| `SCENEFLOW_SMTP_FROM` | SMTP user, otherwise the built-in SceneFlow sender |
| `SCENEFLOW_SMTP_PORT` | `465` with SSL, otherwise `587` |
| `SCENEFLOW_SMTP_SSL` | `true`; otherwise STARTTLS (port 465 also selects SSL) |

When SMTP host/user are absent, `email_service` logs the registration code instead of sending email; this fallback currently has no production guard. Email is optional at registration; if supplied it requires a verification code. Codes expire after 300 seconds, with a 60-second sending cooldown.

Chat web tools (`services/searxng_service.py`, `services/crawl_service.py`): `web_search` exists only when SearXNG is configured and runs at most 3 distinct queries per turn (identical queries reuse the turn's result; beyond the budget the tool returns a notice instead of a result). `fetch_web_content` is always registered for every chat user, so it is guarded before any request: HTTP(S) only, no URL credentials, no local names or numeric pseudo-hosts, and every address the host resolves to must be public. The built-in fetcher follows redirects manually with the same check per hop (5 hops max), accepts only textual content types, reads at most 2 MB, and the whole call is bounded to 30 seconds across every extraction stage. A configured Crawl4AI service fetches on its own, so only the initial URL is checked there. Search queries and fetched URLs are conversation content and are not logged.

The engine creates the database parent directory before opening SQLite; both startup and Alembic use the same configuration. `sqlite://` and `sqlite:///:memory:` retain a shared in-memory database for tests. SQLite URI filenames (`uri=true`) and non-SQLite backends are not supported. Local development reads `DATABASE_URL` from `backend/.env`; leave it unset to use the repository-root default. See [migration instructions](../docs/reference/local-setup.md#migrating-existing-data) for moving an existing database.

Compose binds `${SCENEFLOW_DATA_DIR:-./data}` to `/app/data`, with the default database at `/app/data/app.db`. `SCENEFLOW_DATA_DIR` and Compose URL overrides belong in the shell or repository-root `.env`; `backend/.env` holds backend settings such as the admin name/password. The image entrypoint fixes `/app/data` ownership and then drops to UID 10001. Media remains in `sceneflow_media`; database and media backups are both still needed.

Startup keeps the configured admin enabled. A legacy `superAdmin` row is renamed without changing its ID or password; a non-admin username is never promoted. After that initial rename, a different configured name must already match an admin, otherwise startup fails instead of creating another admin. See [authentication](../docs/design/feature-auth.md#super-admin). Disabled ordinary users cannot log in or authenticate new HTTP requests. JWTs expire after 24 hours. Provider secrets are revealed only through authorized `POST .../secret` endpoints; metadata GETs omit them.

## Providers and model configuration

- `llms/router.py` owns text/image adapters; `video_service.py`, `qwen_voice_service.py`, and `tts_service.py` own their media adapters. Services own workflows, configuration resolution, and billing.
- Script/chat providers: `qwen`, `doubao`, `deepseek`, `openai`, `gemini`, `anthropic`, `grok`, `custom`. Chat uses LangChain adapters, with `ChatOpenAI(base_url=...)` for compatible endpoints and `MeteredChatAnthropic` (`llms/anthropic.py`) for Anthropic so streamed `message_start` usage is retained.
- Text configuration protocol (**2026-12-03**): personal and official general/script configs accept `apiProtocol` (`auto`, `chat_completions`, `responses`, `anthropic`, `gemini`) on create/update and return it in config responses. New and migrated rows default to `auto`, preserving existing routing. Explicit choices select the corresponding adapter independently of the provider label and require a compatible base URL. This applies to agent/tool calls, streaming and fallback, context summarization, model discovery, and project text operations; media configs reject non-auto protocols. Omitted/null PATCH values preserve the protocol; `auto` restores automatic routing. Migration `f4c8a1b7d203` adds only the defaulted column and runs on normal backend startup. See [chat protocol behavior](../docs/design/feature-chat.md#backend).
- `claude-fable-5` (including version suffixes) omits explicit `temperature` in the shared chat router because the reported upstream contract only accepts the default. This applies to native Anthropic and OpenAI-compatible relay calls, including the agent's plain-text fallback; Sonnet and other models keep their existing temperature settings. See [the compatibility regression](../docs/bugs/2026-10-22-claude-fable-temperature.md).
- Image providers: OpenAI, Gemini, Qwen/Wan, Grok (xAI Imagine). `imageMaxReferenceImages` is configurable (default 4, non-negative), not a global provider cap.
- Video providers: Doubao, Gemini (Veo and Omni), Qwen/Wan, Grok, Sand AI (MAGI-2). Both Veo and Omni use the `gemini` provider; model IDs select the native video adapter. Capabilities come from `config_service.py` and the saved configuration: media limits, first/last frames, ratios, quality, duration, prompt extension, and audio switch. Both standalone and project video paths use `video_service`; the project endpoint additionally requires storyboard images.
- Gemini video (Veo): model management offers Gemini under video with direct/relay connection modes and editable Veo model suggestions. Direct defaults to `https://generativelanguage.googleapis.com/v1beta`, uses direct REST against `POST /models/{model}:predictLongRunning` → `GET /{operation}` → file download (rechecking origin per redirect hop so `x-goog-api-key` never leaks cross-origin) because `google-genai` 3.x restricts `models.generate_videos` to Vertex/Enterprise mode, and omits FPS (including for older saved configurations declaring 24). Sub API / New API relays use a base such as `https://gateway.example/v1` (a bare origin gets `/v1`), Bearer authentication, JSON `POST /videos` → `GET /videos/{id}` → `/videos/{id}/content` or a returned video URL. Only a submit-route 404/405 falls back to `/video/generations` and its matching polling route; failed, timed-out or accepted tasks are never resubmitted. Nested New API task envelopes and external result URLs are supported; the gateway key is sent only to its own origin. A relay base explicitly ending in `/v1beta` or `/v1beta/openai` selects the native Gemini `v1beta` protocol instead.
- The shared Veo defaults deliberately use 8 seconds, 16:9/9:16, 720p/1080p (Veo 2: 720p only), no configurable FPS/audio switch, and one input image used as the first frame. Project first-frame slots are forwarded; combining that slot with another image, or supplying unsupported last frames/video/audio references, is rejected instead of silently discarded. Admins can edit capabilities for relay aliases, but this adapter still accepts only one image. Reference-image sets and Veo extension are outside this adapter. Model availability depends on Google/the relay; Google's [Veo guide](https://ai.google.dev/gemini-api/docs/veo) on 2026-10-21 marks Veo 3.1 preview shutdown for 2026-10-22, so catalog suggestions are not an availability guarantee.
- Gemini video (Omni): choose **Gemini** in model management for `gemini-omni-1.1-flash`, or enter the relay's model ID (for example `omni1.1-flash`). Official defaults to `https://generativelanguage.googleapis.com/v1beta` and sends `POST /interactions` with `x-goog-api-key`, synchronous `background: false`, `store: false`, `stream: false`, and `response_format: {type: "video", delivery: "uri", duration: "<seconds>s", aspect_ratio, resolution}`. REST is used because the installed SDK's video response format omits the documented resolution field. The adapter extracts video only from `model_output` steps (also accepts the SDK convenience `output_video`), decodes inline base64 or polls Google Files until `ACTIVE` before downloading. Failed/missing/invalid output and total timeouts fail without another generation request. See the [Omni guide](https://ai.google.dev/gemini-api/docs/omni), [model limits](https://ai.google.dev/gemini-api/docs/models/gemini-omni-flash), and [Interactions reference](https://ai.google.dev/api/interactions-api).
- Gemini / Omni relays use the `/v1/videos` / `/v1/video/generations` task adapter by default (`openai_videos`), or `POST /v1/chat/completions` (`stream: true`, `generationConfig.videoConfig`) when `apiProtocol` is set to `chat_completions` (for example New API `omni1.2-flash`), with Bearer authentication and the exact saved model alias; a relay base ending in `/v1beta` opts into native Omni Interactions (`gemini_interactions`). `gemini-omni-1.1-flash` exposes 3–10 seconds, 16:9/9:16, 720p/1080p/4K, no FPS/audio switch, and 1 reference image or 1 first frame. `gemini-omni-1.2-flash` / `omni1.2-flash` aligns with official Gemini Omni 1.2 Flash limits: 3–15 seconds, up to 6 reference images, up to 3 reference videos (capped at 1 when generating 11–15 s), first + last frame interpolation (3–10 s), and 0 reference audio files (audio is generated natively). In native Interactions calls (and Omni `chat_completions` calls with frame/video slots), `[# Sources ...]` and `[# References ...]` role tags map `<FIRST_FRAME>`, `<LAST_FRAME>`, `<IMAGE_REF_n>`, and `<VIDEO_REF_n>` to `@ImageN` / `@VideoN`. Conversational multi-turn editing/extension and Omni's 360p draft mode remain outside this integration. The Gemini video catalog offers both Omni and Veo suggestions; model discovery uses the configured endpoint's model list. Model IDs beginning with `gemini-omni` or `omni` select Omni capabilities and native Interactions; other Gemini video IDs retain the Veo adapter. Existing `google` configurations serialize and resolve as `gemini` without rewriting stored data; historical provider labels also display as Gemini.
- An empty FPS capability list means callers omit `fps`; it is not an instruction to send 24. Explicit unsupported FPS values remain validation errors. The standalone form follows this contract; see the [FPS fix record](../docs/bugs/2026-09-07-video-unsupported-fps.md).
- Doubao uses `volcengine-python-sdk[ark]` and the configured `baseUrl`. The current catalog declares Seedance 2.0 variants and 2.5; its capability defaults are application declarations, with provider discrepancies still recorded as field reports in the backlog.
- Qwen chat defaults to `https://dashscope.aliyuncs.com/compatible-mode/v1` (with `qwen4-plus` as the default fallback model and full support for the `qwen4-*` family across OpenAI Chat Completions, Responses, Anthropic Messages, and regional workspace `*.maas.aliyuncs.com` / `dashscope-intl.aliyuncs.com` gateways); image/video use DashScope media APIs. Wan media keys and audio switches differ by family (`wan3.0*` and `happywan` / `happywan-prime` use `reference_audio` / `audio` up to 30 s and 45 s respectively, `wan2.7*` uses `reference_voice`, and older models use `video` / `driving_audio`). The model catalog is served by `/api/settings/video-models` and allows custom relay IDs.
- Grok (xAI) defaults to `https://api.x.ai/v1` for every purpose and accepts `xai` as a provider alias; model ids are lowercased like the other vendor-named providers. Chat and model discovery use the OpenAI-compatible endpoints. On the official host, image generation sends xAI's `aspect_ratio` / `resolution` fields (`4K` requests are capped at `2k`), image editing posts JSON to `/images/edits` with the first reference as the single source image, and video uses the asynchronous `POST /videos/generations` → `GET /videos/{request_id}` task API with `image` (first frame), `last_frame`, `reference_images`, and `generate_audio`. Any other base URL (new-api style relays) is treated as an OpenAI-compatible gateway for chat and images, while video keeps the xAI task contract relative to that base. The `grok-imagine-video*` catalog declares 1–15 s, 480p–1080p, six fixed ratios, no FPS, and a conservative five-image reference cap that admins can override; reference videos and audios are not part of the xAI contract.
- Sand AI (`sand`, aliases `sandai`/`sand-ai`/`sand.ai`/`magi`) is video-only and defaults to the official `https://api.sand.ai` host with catalog model `magi-2` (4–30 s, fixed `1080p`, six fixed ratios, no FPS parameter, native synchronized audio `generateAudio`/`generate_audio` defaulting on, and `enhancePrompt`/`enhance_prompt`). Uploaded media posts multipart to `POST /v1/assets` (preserving the 64-bit decimal asset ID) while public HTTP(S) URLs pass through. Text and omni-reference tasks (up to 10 images, 5 videos, 5 audios, 20 total; `@ImageN` / `@VideoN` / `@AudioN` handles in `prompt_compiler`) use `POST /v2/generations` → `GET /v2/generations/{id}` (10 s polling). Explicit `first_frame` / `last_frame` slots use Sand AI's official Ark-compatible `POST /compatible/ark/api/v3/contents/generations/tasks` endpoint with `asset://<id>` URIs and omit `watermark`; mixing rigid start/end frames with general references or setting a last frame without a first frame is rejected per Sand AI's contract.
- Qwen Voice Design uses the fixed task model `qwen-voice-design`. The configured `modelSeries` supplies the separate synthesis `target_model`; if empty or equal to the task model, the shared adapter uses `qwen3-tts-vd-realtime-2025-12-16`. Other explicit target models are preserved. This applies to standalone and queued project design; see the [target-model fix record](../docs/bugs/2026-09-08-qwen-voice-design-target-model.md) for verification and remaining metadata limits.
- Standalone `/api/voices/design` creates a draft preview and `/api/voices/:id/save` promotes it to the saved account library. Project design creates or replaces a project profile's timbre and writes nothing to that library; there is no import from the library into a project. The two voice workspaces are isolated. Project preview jobs use local Edge/system TTS.
- Most frontend provider presets leave `modelSeries` empty; the Qwen audio preset supplies `qwen3-tts-vd-realtime-2025-12-16` and the same input hint. Discovery uses the submitted provider/base URL/key when supported; saving validates fields without a remote connectivity test. Official and personal configs share `model_configs`, with account official defaults in `user_official_config_defaults`.
- Generation resolves the project's model pick first, then account/system fallback. Four project config IDs and generation defaults are updated through `modelSettings`; `0` clears a pick and `null` means leave alone. Unsupported saved defaults can be omitted for a changed model; explicit unsupported options fail validation.
- Prompt optimization uses the configured text model and returns editable text. Prefix presets and compilation do not start generation. See [prompt/reference flow](../docs/architecture/data-flow.md#4-references-prefix-prompts-and-asset-library).

Gemini/Omni validation on **2026-10-22**: `SCENEFLOW_PRIVATE_GENERATED_DIR=<temporary-media-dir> sh scripts/run_tests.sh test_omni_video test_gemini_video test_config_service test_video_service test_project_production` from `backend/` passed, as did frontend `pnpm exec tsc --noEmit` and `pnpm lint`. HTTP MockTransport checks cover native request/response/file handling, cross-origin downloads/redirects without leaking credentials, and both relay task routes; a temporary database check resolves official and personal Gemini/Omni configs (including legacy Google normalization), saves relative-path history and records video duration for metering. No paid Google/Sub API/New API account or browser interaction was tested.

Chat context is SQLite history → token budget → older-context summary. LangChain `create_agent` has image/PDF/Word tools and an extra read-only error-log tool for super admins. There is no configured durable production checkpointer or approval workflow. [Chat design](../docs/design/feature-chat.md) documents the frontend/backend stream split.

Chat tool loops use request-local `chat_agent_middleware.ChatToolBudget`: up to six tool rounds and eight actual tool executions per turn, with identical concurrent requests sharing one result. Repeated calls, two consecutive tool failures, or budget exhaustion switch to one final model call without tools, retaining existing evidence, generated artifacts and usage. The graph's 32-step recursion guard is a backstop. The SearXNG-specific limit of three distinct searches still applies. Cancellation propagates to in-flight tool tasks. No model request is added to an ordinary answer that finishes within budget. See [the tool-budget fix record](../docs/bugs/2026-10-22-chat-agent-tool-budget.md) for validation and limits.

An empty/thinking-only final response after tools gets one recovery model call without tools, retaining the evidence and counting both calls' usage. Explicit `max_tokens`/`length` truncation allows that single retry to double the output allowance up to 8192; other empty replies keep the original allowance. A second unusable response produces an explicit missing-body notice; tools are never repeated by this recovery. Final-answer selection uses only the last model response in the current turn, and the stream emits final text even when the adapter supplies only an end event. See [the final-answer recurrence](../docs/bugs/2026-09-21-chat-repeat-previous-answer.md) and [stream delivery](../docs/bugs/2026-10-22-chat-final-text-stream.md).

## HTTP endpoints

Project visual style (**2026-11-10**): `productionSettings.visualStyle` accepts `cinematic`, `anime`, `realistic`, `3d`, or an empty legacy/custom-only value. New projects default to `cinematic`; existing rows retain their custom `stylePrompt`. Both project PATCH (nested `productionSettings`) and the production-settings PATCH save the configuration. `POST /api/projects/cover/generate` also accepts `visualStyle` for draft/project-less covers. The resolved style is passed to project script, reference-image, storyboard and video model calls; `stylePrompt` supplements the preset. See [behavior and validation](../docs/design/feature-visual-style.md). Migration `a8d5c2e7f901` is applied by the next normal backend startup.

Inventory checked against the router decorators on **2026-09-07**. Paths below use the actual FastAPI parameter names. [OpenAPI](../docs/reference/api-spec.yaml) is the generated HTTP/schema reference; behavior and background execution are described in [data flow](../docs/architecture/data-flow.md).

Except for auth, health, static prompt presets, and token-signed artifact downloads, endpoints require JWT authentication. `/api/admin/*` requires super-admin access. Public layout/navigation is not authorization.

| Method | Path | Purpose |
|---|---|---|
| GET | `/healthz` | Process liveness only |

### auth — app/api/v1/auth.py

| Methods | Path |
|---|---|
| POST | `/api/auth/send-verification-code` |
| POST | `/api/auth/register` |
| POST | `/api/auth/login` |

### users — app/api/v1/users.py

| Methods | Path |
|---|---|
| GET, PATCH, DELETE | `/api/users/me` |
| POST | `/api/users/redeem` |
| GET | `/api/users/redemptions` |

`GET /api/users/redemptions` returns only the authenticated user's successful redemptions, newest first (redemption time, then ID). Query parameters: `page` ≥ 1 (default 1), `pageSize` 1–100 (default 10). The response contains `redemptions` with `id`, `code`, string `amountMicros`, and `redeemedAt`, plus `pagination` (`total`, `page`, `pageSize`, `pageCount`). Redeemed codes stay visible after expiry; no user ID parameter is accepted to select another account. See [billing](../docs/design/feature-billing.md#topping-up).

### settings — app/api/v1/settings.py

| Methods | Path |
|---|---|
| GET | `/api/settings/video-models` |
| GET, POST | `/api/settings/keys` |
| POST | `/api/settings/models` |
| GET, PATCH, DELETE | `/api/settings/keys/{config_id}` |
| POST | `/api/settings/keys/{config_id}/secret` |
| POST, DELETE | `/api/settings/official/{config_id}/activate` |

### admin — app/api/v1/admin.py

| Methods | Path |
|---|---|
| GET, POST | `/api/admin/users` |
| GET | `/api/admin/usage-logs` |
| GET | `/api/admin/error-logs` |
| GET, PATCH | `/api/admin/generation-retention` |
| POST | `/api/admin/generation-retention/sweep` |

`GET /api/admin/generation-retention` returns `{policies: {image, video, chat, voice: {retentionDays, updatedAt, expiredCount}}, maxDays}`, one window per standalone menu. `PATCH` takes `{policies: {<category>: {retentionDays}}}` and leaves categories that are absent untouched; an unknown category or an out-of-range value is 400 and writes nothing. `POST .../sweep` applies every window at once and adds `removedCount` per policy and in total. The windows never cover project media; see `retention_service.py`.
| PATCH, POST, DELETE | `/api/admin/users/{target_user_id}` |
| GET, POST | `/api/admin/invitation-codes` |
| GET, POST | `/api/admin/redemption-codes` |
| GET, POST | `/api/admin/default-models` |
| POST | `/api/admin/model-configs/{config_id}/secret` |
| PATCH | `/api/admin/model-configs/{config_id}` |
| PATCH, DELETE | `/api/admin/default-models/{config_id}` |

Both log-list endpoints accept paired `startTime`/`endTime` ISO timestamps with a time zone. Bounds are inclusive to the second and normalized to UTC; missing partners, invalid/naive timestamps, and reversed ranges return 422. The range filters both total counts and paginated rows. Omit both to search all history. See [log time ranges](../docs/design/feature-search.md#log-time-ranges).

### projects — app/api/v1/projects.py

| Methods | Path |
|---|---|
| GET, POST | `/api/projects` |
| PATCH, DELETE | `/api/projects/{project_id}` |
| PATCH | `/api/projects/{project_id}/production-settings` |
| POST | `/api/projects/cover/generate` |
| PUT, DELETE | `/api/projects/{project_id}/cover` |
| GET | `/api/projects/{project_id}/jobs` |
| GET | `/api/projects/{project_id}/models` |
| POST | `/api/projects/{project_id}/cancel` |
| PATCH | `/api/projects/{project_id}/scenes/reorder` |
| PATCH, DELETE | `/api/projects/{project_id}/scenes/{scene_id}` |
| POST | `/api/projects/{project_id}/scenes` |
| DELETE | `/api/projects/{project_id}/references/{kind}/{asset_id}` |
| POST | `/api/projects/{project_id}/parse` |
| POST | `/api/projects/{project_id}/optimize` |
| POST | `/api/projects/{project_id}/generate` |
| POST | `/api/projects/{project_id}/generate-video` |

### episodes — app/api/v1/episodes.py

| Methods | Path |
|---|---|
| GET, POST | `/api/projects/{project_id}/episodes` |
| GET, PATCH, DELETE | `/api/projects/{project_id}/episodes/{episode_id}` |
| POST | `/api/projects/{project_id}/episodes/{episode_id}/breakdown` |
| POST | `/api/projects/{project_id}/episodes/{episode_id}/tone-sheet` |
| POST | `/api/projects/{project_id}/episodes/{episode_id}/storyboard` |

### characters — app/api/v1/characters.py

| Methods | Path |
|---|---|
| GET, POST | `/api/projects/{project_id}/characters` |
| PATCH, DELETE | `/api/projects/{project_id}/characters/{character_id}` |
| POST | `/api/projects/{project_id}/characters/{character_id}/states` |
| PATCH, DELETE | `/api/projects/{project_id}/characters/{character_id}/states/{state_id}` |
| POST | `/api/projects/{project_id}/characters/{character_id}/states/{state_id}/prompt` |
| POST, PUT | `/api/projects/{project_id}/characters/{character_id}/states/{state_id}/image` |
| POST | `/api/projects/{project_id}/characters/{character_id}/sheet` |
| POST | `/api/projects/{project_id}/characters/sheet` |
| PUT | `/api/projects/{project_id}/scenes/{scene_id}/characters` |

### props — app/api/v1/props.py

| Methods | Path |
|---|---|
| GET, POST | `/api/projects/{project_id}/props` |
| PATCH, DELETE | `/api/projects/{project_id}/props/{prop_id}` |
| POST | `/api/projects/{project_id}/props/{prop_id}/prompt` |
| POST, PUT | `/api/projects/{project_id}/props/{prop_id}/image` |
| POST | `/api/projects/{project_id}/props/sheet` |

### voices — app/api/v1/voices.py

| Methods | Path |
|---|---|
| GET, POST | `/api/projects/{project_id}/voices` |
| POST | `/api/projects/{project_id}/voices/design` |
| PATCH, DELETE | `/api/projects/{project_id}/voices/{voice_id}` |
| POST | `/api/projects/{project_id}/voices/{voice_id}/preview` |
| POST | `/api/projects/{project_id}/voices/merge` |

`POST .../voices/design` returns `202 {job}`. `name` is 1–80 characters and `voicePrompt` is 1–4000. Optional `voiceId` (up to 64 characters) identifies an existing live profile in this project; an unknown/foreign ID is 404. Omitting it, passing `null`, or passing `""` creates a profile. A redesign preserves the profile ID and order and updates its metadata/audio. Neither path writes to `user_voices`; the former `POST .../voices/import` route was removed on 2026-09-18 when the two voice workspaces were isolated.

`previewText` and `sampleText` are optional strings up to 1000 characters, defaulting to `""`. The effective sample is trimmed `sampleText`, then trimmed `previewText`, then `我是{name}。需要{name}配音的时候，请使用我这种声音。` with the trimmed name. The effective preview is trimmed `previewText` or that sample. `note` is up to 4000 characters and defaults to `voicePrompt` when empty. Unfinished design jobs deduplicate by `voiceId`, or by trimmed name when creating, within the project.

Saving with PATCH does not regenerate audio; redesign and local preview are separate jobs. Rebuild the merged voice sheet explicitly after changing audio. See [project voice editing](../docs/architecture/data-flow.md#project-voice-design-and-editing) for the UI branches and cancellation behavior.

### user_voices — app/api/v1/user_voices.py

| Methods | Path |
|---|---|
| GET | `/api/voices` |
| POST | `/api/voices/design` |
| POST | `/api/voices/{voice_id}/save` |
| DELETE | `/api/voices/{voice_id}` |

Standalone `/api/voices/design` remains request-scoped and requires nonempty `voicePrompt` and `previewText`, each up to 1000 characters. The optional preview/default sample and `voiceId` replacement contract above apply only to project voice design. `user_voices` belongs to the standalone voice workspace alone: project design never saves here, and nothing here can be bound to a project. `GET /api/voices` returns `{voices, retentionDays}`; `retentionDays` is the voice menu's retention window (`generation_retention_voice_days`, 0 = keep forever), under which drafts and saved voices older than the window are removed with their audition audio.

### assets — app/api/v1/assets.py

| Methods | Path |
|---|---|
| GET, POST | `/api/projects/{project_id}/assets` |
| GET | `/api/projects/{project_id}/assets/catalog` |
| PATCH, DELETE | `/api/projects/{project_id}/assets/{asset_id}` |
| POST | `/api/projects/{project_id}/assets/merge` |

The catalogue returns `{resources: [...]}` across all live episodes and project-shared imports/character/state/prop/voice references. Each entry has stable `kind`/`id`, media, label/aliases, description, source episode ID/number/title, shot order, updated timestamp and a signed URL (external imports retain their URL). It excludes soft-deleted episodes and their shots and enforces project ownership. Search/filtering currently happens in the frontend; catalogue metadata is not paginated. Generated media stays on its source row. Image merge supports canonical reference IDs and legacy `scene:` IDs, with episode-qualified labels.

### prompts — app/api/v1/prompts.py

| Methods | Path |
|---|---|
| POST | `/api/prompts/compile` |
| GET | `/api/prompts/presets` |
| GET | `/api/prompts/prefix-presets` |
| POST | `/api/prompts/optimize` |

### jobs — app/api/v1/jobs.py

| Methods | Path |
|---|---|
| GET | `/api/jobs/{job_id}` |
| POST | `/api/jobs/{job_id}/cancel` |
| POST | `/api/jobs/{job_id}/retry` |

### exports — app/api/v1/exports.py

| Methods | Path |
|---|---|
| GET, POST | `/api/projects/{project_id}/exports` |
| POST | `/api/projects/{project_id}/episodes/{episode_id}/video` |
| GET, DELETE | `/api/projects/{project_id}/exports/{export_id}` |

Episode composition accepts `{sceneIds}` (1–60 unique, completed shots belonging to that episode) in caller order. It returns `{export}` with `targetEpisodeId`, and publishes the output to `Episode.video_path` only on success. A second unfinished composition for the same episode is 409. Episode summaries now expose `videoUrl` for final delivery selection. Composition does not reuse the episode's video-generation status fields; `export_jobs` owns its state.

Final exports accept `{episodeIds, rangeLabel?}` in caller order; each episode must belong to the project and already have a composed video. Legacy `{sceneIds}` remains supported, but both/neither source fields are rejected. Export responses include `episodeIds` and `targetEpisodeId` alongside the old fields. Migration `b7e2a91c6d04` adds their storage without modifying existing records. Startup marks interrupted queued/running exports failed, without discarding the previous episode video. Deleting running exports is rejected. Existing FFmpeg normalization/audio behavior is shared by both stages.


### images — app/api/v1/images.py

OpenAI image model IDs are configurable, so `gpt-image-2.6-sunburst` and `gpt-image-2.6-flare` use the existing Images generation/edit adapter for still images. The standalone panel additionally offers PNG/GIF for OpenAI IDs beginning with `gpt-image-2.6` (including that exact alias). A relay must expose the corresponding Images API and accept the animation fields; its model access is not inferred from local configuration. Project and chat image requests continue to request PNG.

OpenAI-compatible ratio mapping (shared router, `_openai_image_size`; callers pass the ratio vocabulary): GPT Image 2.x IDs (`gpt-image-2`, `gpt-image-2.5*`, `gpt-image-2.6*`) receive exact-ratio custom sizes with a 1536 px long edge — `1:1` 1024x1024, `3:2`/`2:3` 1536x1024/1024x1536, `4:3`/`3:4` 1536x1152/1152x1536, `16:9`/`9:16` 1536x864/864x1536, `21:9`/`9:21` 1536x656/656x1536. All satisfy the documented 16 px multiples, ≤3840 px edge, 655,360–8,294,400 pixel and ≤3:1 limits, and keep the previous pixel budget. Older IDs (e.g. `gpt-image-1`) keep the three fixed sizes 1024x1024 / 1536x1024 / 1024x1536. `resolution` still maps only to `quality` (1K/2K/4K → low/medium/high), not to pixel dimensions. A relay that only accepts the three fixed sizes will reject the exact-ratio sizes.

`POST /api/images/generate` accepts optional `outputFormat` (`png`, the default, or `gif`). GIF requires an OpenAI GPT Image 2.6 ID. GIF-only `frameCount` is an integer from 2–16 (default 9); `frameDurationMs` is 20–2000 in increments of 10 ms (default 200). Invalid animation options return 400 before a provider call. GIF records the automatic ratio choice (`ratio=auto`): direct `api.openai.com` requests use `size=auto`; other OpenAI-compatible hosts use `1024x1024` because New API relays can reject `auto`. Since 2026-12-09 this fallback is GIF-only: still images (generation and edits) keep `size=auto` on relays too, so editing a non-square image is not forced to a square; explicit still-image dimensions are preserved. The adapter sends one request without an error-triggered retry. Animation pixel-budget limits still belong to the provider. See the [relay size issue](../docs/bugs/2026-11-06-image-relay-auto-size.md). The installed SDK receives animation parameters through `extra_body` for both JSON generation and multipart edits. No SDK upgrade is needed. Model configurations carry `apiProtocol` across every purpose (`auto` by default, preserving existing provider/URL routing): text (`script`) supports `auto`, `chat_completions`, `responses`, `anthropic`, `gemini`; image supports `auto`, `openai_images`, `chat_completions`, `gemini`, `dashscope`, `xai`; video supports `auto`, `chat_completions` (streaming `POST /v1/chat/completions` with `stream: true` and `generationConfig.videoConfig`, e.g. for relay `omni1.2-flash`), `openai_videos`, `gemini_interactions`, `gemini_veo`, `ark`, `dashscope`, `xai`, `sand`; audio supports `auto`, `dashscope`.

Still PNG/JPEG/WebP images remain the accepted reference inputs; images over 10 MB are automatically compressed under 10 MB client-side (with a server-side clarity-preserving fallback up to 50 MB raw in `images.py` and `chat_service.py`), while images ≤ 10 MB pass through untouched. The UI renders exactly the uploaded references, with no empty slots.

Google Gemini image models (`provider="gemini"`): **Nano Banana 3** (`gemini-nano-banana-3`) unlocks `resolution` `512` and `8K` (alongside `1K`/`2K`/`4K`), `background` (`auto` / `transparent` / `opaque` → Gemini `ImageConfig.background`), and `imageTask` (`generate` / `upscale` / `svg_layering` → Gemini `ImageConfig.task`). `upscale` requires at least one reference image, allows an empty prompt, and omits `aspect_ratio` to preserve original framing; `svg_layering` stores the returned `image/svg+xml` artifact (served with `Content-Security-Policy: sandbox`) and derives its history thumbnail from any accompanying PNG preview. `gemini-nano-banana-2.1`, `gemini-3.1-flash-image`, and `gemini-3.1-flash-lite-image` support `512`/`1K`/`2K`/`4K` and default to 14 reference images (like `gemini-3-pro-image` and `gemini-nano-banana-3`); `gemini-2.5-flash-image` omits `image_size` (aspect ratio only) and defaults to 3 reference images. Unsupported Gemini aspect ratios (such as `9:21`) are omitted by the router and hidden for Gemini in the standalone panel. Official `gemini-nano-banana-3` `ImageConfig` does not support native GIF animation parameters; GIF remains OpenAI GPT Image 2.6 only.

GIF originals are saved unchanged with `.gif` and served as `image/gif`. History retains `outputFormat` and the animation options, and the panel restores them when reopening a result. Preview/lightbox use `next/image` with `unoptimized`, and download saves the original bytes with the response's MIME-derived extension. Only the history thumbnail is a static first-frame WebP; deleting or expiring the history row removes both files. The feature adds no schema or retention-policy changes. API behavior is based on the [official OpenAI image guide](https://developers.openai.com/api/docs/guides/image-generation#generate-animated-gif-output), checked 2026-11-06. Local SDK/mock-transport and two-frame GIF persistence checks pass; no paid generation or live relay call was made.

| Methods | Path |
|---|---|
| POST | `/api/images/generate` |
| GET | `/api/images/history` |
| DELETE | `/api/images/history/{record_id}` |

### videos — app/api/v1/videos.py

| Methods | Path |
|---|---|
| POST | `/api/videos/generate` |
| GET | `/api/videos/history` |
| DELETE | `/api/videos/history/{record_id}` |

Both `GET .../history` responses are `{items, retentionDays}`. `retentionDays` is that menu's super-admin retention window from `system_settings` (`generation_retention_image_days` / `generation_retention_video_days`, 0 = keep forever), included so the image/video panels can show a cleanup notice without members reading the admin endpoint.

Image history additionally returns `nextCursor` (null at the end). `GET /api/images/history?limit=20&cursor=...` defaults to 20 items, accepts 1–50, and orders by creation time then ID descending; pass the opaque `nextCursor` back unchanged. A malformed cursor is 400; invalid limits are 422. Video history retains its newest-50 response without pagination.

History items include `thumbnailUrl`: new standalone images have a private, signed 128×128 WebP derivative (quality 75), while videos, older images, and failed derivatives return null. Encoding and image persistence run in a worker thread, with encoding before the database transaction. Listing only signs existing thumbnails and never generates them. The image panel loads these thumbnails near the history scroll viewport and loads originals only on selection; missing thumbnails show a placeholder. No old-history backfill is performed. Manual deletion and retention remove both files; project images are unchanged.

### chat — app/api/v1/chat.py

| Methods | Path |
|---|---|
| GET | `/api/chat/artifacts/{token}` |
| GET, POST | `/api/chat/sessions` |
| DELETE | `/api/chat/sessions/{session_id}` |
| GET, POST | `/api/chat/sessions/{session_id}/messages` |
| POST | `/api/chat/sessions/{session_id}/messages/stream` |

`GET /api/chat/sessions` returns `{sessions, retentionDays}`. `retentionDays` is the chat retention window (`generation_retention_chat_days`, 0 = keep forever): a session whose last activity (`updated_at`) is older than the window is hard-deleted with its messages and the `chat/<session id>/` directory holding its tool-generated images and documents.

### usage — app/api/v1/usage.py

| Methods | Path |
|---|---|
| GET | `/api/usage/logs` |

Accepts `feature`, `source`, and paired `startTime`/`endTime` with the same second-inclusive semantics as admin logs. Explicit ranges apply to both the summary and the latest 500 rows, overriding the legacy `days` cutoff. With no range, `days` defaults to 30 (1–365). The three log pages send the browser's local day, `00:00:00`–`23:59:59`, by default.

## Execution contracts

| Flow | Current execution / response |
|---|---|
| Character-state/prop prompt or image, project voice design/audition | `202 {job}` → `generation_jobs` → `job_worker` / `job_handlers` |
| Tone sheet, storyboard, legacy `/generate`, `/generate-video` | `202` → attached asyncio task in the API process |
| Export | `202 {export}` → separate `export_jobs` row + asyncio task; not the generation worker |
| Breakdown, optimize, cover, standalone media | Request-scoped provider call; browser abort alone does not guarantee server cancellation |
| Chat | Request/NDJSON stream, translated by the frontend's real BFF stream route |

The worker uses three lanes, 60-second leases, and 20-second heartbeats. Paid jobs have `max_attempts=1`; an expired lease is `WORKER_LOST`, not an automatic paid retry. Manual `/retry` also enforces the attempt cap and returns 409 for an exhausted paid job; a user-requested fresh enqueue is a separate attempt. Clients poll the job or observe its events. Project job-history UI remains absent.

Project cancellation sets an event **and cancels the attached task**. Task cleanup releases the project and resets unfinished media markers; successful files remain. A provider can still bill a request already submitted. Startup clears abandoned project/media state without resuming calls; exports have no equivalent recovery. These mechanisms assume one backend process.

## Data model and behavior notes

- `Project` is a series; `Episode` owns ordered shots. Project serialization includes one episode's scenes and `currentEpisodeId`, not every shot in the series. Resolve an episode before rendering/reordering; an omitted ID selects the highest-numbered live episode.
- `Scene` keeps frame fields separate from motion fields. `target: "video"` breakdown annotates existing shots; `shots`/`both` requires confirmation before replacing any existing rows, including their references/prefixes. `discardsScenes` and `discardsGeneratedScenes` describe the impact.
- `CharacterState` represents parallel or episode-ranged looks; `Prop` records objects/ownership; project `VoiceProfile` and account `UserVoice` have different lifetimes. There is no per-shot TTS pipeline. Setting sheets intentionally contain labels; rendered shot prompts forbid those labels in the finished frame.
- `Asset` is project-owned imported image/video/audio media. Its path may intentionally be an external HTTP(S) URL. Generated/uploaded artifacts use relative local paths and 30-day signed URLs, stable within a UTC day. JWT rotation invalidates old links, not the stored paths.
- Image/video prompt prefixes are ordered, separate columns with a shared deduplicated reference budget. First/last video frames are separate from additional references. Newly generated tone sheets write prefixes to every shot; frames use saved per-shot references, not hidden automatic anchors. Remaining preview/budget/snapshot inconsistencies are explicit in the backlog.
- Render selection skips locked shots by default; explicitly selected locked shots are rejected. `pendingOnly` excludes successes. One run claims the project across episodes; exports read finished clips without this lock. Export selection order is output order, with a 60-clip cap and FFmpeg normalization to the project canvas/FPS. Exports retain detected source audio and fill silent segments; see [export audio and probe limits](../docs/architecture/data-flow.md#7-clips--export).
- SQLModel is the schema source; Alembic owns history/backfills. Some ID columns are deliberately plain, requiring service cleanup/fallback. Typed workbench requests extend `CamelModel`; older dict-body endpoints still perform manual validation. Responses use camelCase, storage/Python snake_case, and timestamps remain ISO strings.
- Money is integer micros internally and strings on the wire, with Decimal arithmetic and immutable pricing snapshots. Personal configs are metered but not charged to account balance; super admins are exempt from official balance gates/deductions.
- Video model pricing accepts `unitName: "request"` (one successful generation) or `"second"` (the resolved duration sent to the provider). Standalone and project video calls use the same metering service; usage rows preserve the billed quantity, unit and price snapshot. Existing records are not repriced when a configuration changes.

See [the model map](../docs/architecture/code-map.md#data-model-map), [data flow](../docs/architecture/data-flow.md), and [backlog](../docs/plans/backlog.md) for detail. Preserve existing local data; migration checks belong in temporary databases.

## Realtime and errors

`/ws/projects/{project_id}` authenticates via `sceneflow-auth.<JWT>` in `Sec-WebSocket-Protocol` and provides heartbeat/project broadcasts. Events include project/scene/video/episode, character/prop/voice, job, and deletion updates; the complete current list is in [data flow](../docs/architecture/data-flow.md#realtime-events). The legacy workbench consumes this socket; the episode editor uses 3-second query polling.

Request middleware creates `req_*` IDs and adds `X-Request-Id` to responses passing through it. HTTP 5xx handlers attempt to persist redacted `error_logs`; super admins can search them in the UI or through chat. Chat stream failures explicitly write `CHAT_STREAM_FAILED` after the HTTP stream has begun. The summary keeps the operation plus safe parameter restrictions, step limits, timeout/connection facts, upstream status, or exception type extracted from the cause chain; it never copies arbitrary provider detail. Historical generic summaries cannot be recovered. Other streams/background failures use their own error/status channels. See [error inventory](../docs/reference/error-codes.md), [Bug history index](../docs/bugs/README.md), and [logging](../docs/conventions/logging.md).
