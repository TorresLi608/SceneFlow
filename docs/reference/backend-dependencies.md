# Backend dependency maintenance

Updated **2026-12-08**. Python 3.11 remains the supported runtime. [requirements.txt](../../backend/requirements.txt) declares direct dependencies and includes [constraints.txt](../../backend/constraints.txt), which pins 102 runtime packages plus pip/setuptools. Local setup, the root install command, and Docker use the same snapshot.

## Batches and selected versions

| Batch | Updated packages | Verification |
|---|---|---|
| Security and file/network libraries | pypdf 6.21.4, Pillow 13.0.0, reportlab 5.1.3, PyJWT 2.15.1, cryptography 51.0.0, certifi 2026.11.20, aiohttp 3.14.5, urllib3 2.8.0, anyio 4.16.0, Mako 1.4.3, multidict 7.2.1, pyasn1 0.6.5; pip 26.3 and setuptools 84.2.1 | 13 scoped backend self-check modules passed |
| Web framework and database | FastAPI 0.165.0, Starlette 1.10.0, uvicorn 0.55.0, Pydantic 2.14.4, SQLModel 0.0.50, SQLAlchemy 2.1.9, Alembic 1.20.1, bcrypt 5.1.0, HTTPX 0.29.0, python-dotenv 1.2.4, edge-tts 7.4.2 | 14 scoped modules passed; fresh temporary Alembic upgrade/check passed |
| Provider SDKs and agent packages | OpenAI 3.62.2, Anthropic 2.16.0, DashScope 2.1.3, Ark Runtime 5.0.61, LangChain 1.5.2, core 1.8.5, OpenAI integration 1.8.5, Anthropic integration 1.7.13, LangGraph 1.2.25, SDK 0.4.14, LangSmith 0.16.4; compatible Google versions below | Final candidate suite: 49 of 50 modules passed; the same legacy migration module failed before and after updates |

All selected runtime versions and other transitive dependencies are in `constraints.txt`. The snapshot excludes unrelated local tools such as git-filter-repo and Textual. It constrains resolved versions; it is not a hash-verified artifact lock.

## Compatibility decisions

- **Gemini video & GenAI 3.x (2026-12-08):** upgraded to `google-genai==3.8.0` and `langchain-google-genai==4.5.4`. Because `google-genai` 3.x restricts `models.generate_videos` to Vertex/Enterprise mode, `_generate_gemini_video` now calls the Gemini Developer API `v1beta` REST endpoints (`:predictLongRunning` → operation polling → origin-checked file download) directly, matching `_generate_omni_video`. Because `google-genai` 3.x also changed the Developer API default from `v1beta` to `v1`, `_generate_gemini_image` and `_gemini_native_options` explicitly request `v1beta` when no version is pinned in the URL (while `langchain-google-genai` 4.5.4 already defaults Developer API chat to `v1beta`).
- **PDF parsing:** keep pypdf in the 6.x line at 6.21.4, which has no matches in this OSV query. A 7.x API migration is not required for this security batch.
- **HTTPX2:** OpenAI, Anthropic, and Google GenAI 3.x all use HTTPX2; the application's own HTTP calls still use HTTPX. SDK transport tests use HTTPX2 clients uniformly. The shared error parser recognizes both exception families; see [the error-log recurrence](../bugs/2026-10-22-chat-error-log-summary.md). Docker explicitly installs system CA certificates because HTTPX2 uses the OS trust store.
- **Anthropic metering:** the application still preserves `message_start` input/cache usage and avoids counting cumulative deltas twice. Native sync/async, incomplete streams, concurrent calls, agent fallback usage, and final-answer regressions passed with the new SDK/integration. The SDK still omits start-event usage, so the application adapter remains necessary. See [usage history](../bugs/2026-10-16-chat-fallback-usage-unmetered.md).
- **Reserved model prefixes:** the new native Anthropic integration rejects a deliberately fictitious `claude-fable-50` model through its broader reserved-prefix validator. The test checks the application's narrower model-name boundary at construction and checks outgoing JSON for actual model IDs and OpenAI-compatible aliases. It does not bypass SDK configuration validation.
- **Ark packaging:** replace `volcengine-python-sdk[ark]` with the official `volcengine-ark-runtime`. The import remains `from volcenginesdkarkruntime import Ark`; the replacement pulls only Ark/core service packages rather than the entire service catalogue.

## Install and update

Fresh and existing environments use:

```bash
cd backend
.venv/bin/python -m pip install --upgrade -c constraints.txt pip setuptools
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m pip check
```

For an environment still containing the pre-update aggregate Ark package, remove it **before** installing the new requirements:

```bash
cd backend
.venv/bin/python -m pip uninstall volcengine-python-sdk
.venv/bin/python -m pip install -r requirements.txt
```

The old and new packages share files. If the old package was removed after the new one was installed, reinstall `volcengine-ark-runtime`, `volcenginesdk-ark`, and `volcenginesdk-core` at their constrained versions before importing Ark.

For later updates, select a dependency group, install explicit candidate versions in a disposable environment, and run its relevant tests before updating the manifest and constraints. Generate a new freeze from a clean environment containing only backend dependencies, excluding bootstrap tools from runtime output, and retain the separately constrained pip/setuptools versions. Do not overwrite constraints with a developer environment's unrelated tools. Verify a clean resolver against the resulting files.

## Executed verification on 2026-12-02

- Before changes, the repository runner executed all 50 modules: 49 passed; `test_episode_migration` failed at `a1b2c3d4e5f6` with `NoSuchTableError: scenes`.
- The candidate environment was a copy of the existing venv in a temporary directory. Tests used the repository runner with only its interpreter and log destinations redirected, and always supplied temporary database/media locations. Batch-one scoped modules: `test_media_service`, `test_generation_records`, `test_artifact_service`, `test_images`, `test_admin_users`, `test_database`, `test_artifact_paths`, `test_crawl_service`, `test_searxng_service`, `test_tts_service`, `test_anthropic_usage`, `test_chat_balance`, `test_usage_service` — all passed.
- Batch-two scoped modules: `test_database`, `test_admin_users`, `test_projects_api`, `test_episodes_api`, `test_project_guards`, `test_generation_records`, `test_config_service`, `test_log_time_ranges`, `test_invitation_codes`, `test_chat_error_logs`, `test_websocket`, `test_skills`, `test_tts_service`, `test_gemini_video` — all passed.
- After SDK/mock compatibility changes, the full candidate suite again ran 50 modules: 49 passed; only the same [legacy migration issue](../bugs/2026-09-20-episode-migration-test-scenes.md) failed. No claim of a completely green suite is made.
- Fresh temporary `alembic upgrade head` and `alembic check` passed. Generated OpenAPI dictionaries were identical between the original framework stack and the updated stack. No schema revision or generated API-spec change is required.
- The clean Linux x86_64/Python 3.11 binary-wheel resolver returned exactly the 102 constrained runtime packages and versions. This checks package resolution, not a Docker build or Linux runtime test.
- OSV querybatch matched zero public advisories for the 102 selected runtime packages. Before the update, 15 installed packages had version-range matches. GHSA/PYSEC aliases can duplicate records; a version match is not an application exploitability assessment.
- Frontend `pnpm exec tsc --noEmit` and `pnpm lint` passed.
- The original `.venv` was copied to a temporary rollback directory before synchronization. The old aggregate Ark package was uninstalled first; the constrained bootstrap tools and requirements were then installed into the existing `.venv`. All 104 constrained package versions match the manifest, `pip check` passes, and the replacement `Ark` import succeeds.
- After local installation, the repository runner passed all 13 selected modules: `test_anthropic_usage`, `test_chat_final_answer`, `test_chat_model_temperature`, `test_chat_error_logs`, `test_gemini_video`, `test_video_service`, `test_agent_service`, `test_images`, `test_artifact_service`, `test_generation_records`, `test_database`, `test_chat_balance`, `test_usage_service`. The command supplied a fresh temporary media directory; the runner supplied one temporary database per module.
- `node --check scripts/install-backend.mjs`, `git diff --check`, and local Markdown-link existence checks passed. No paid model request or live provider/relay generation was executed; Docker build and browser end-to-end checks were not run. Running development processes were not restarted; restart the backend to load the updated dependencies.

Version/dependency metadata came from the [official PyPI JSON API](https://docs.pypi.org/api/json/); advisories were queried through the [OSV API](https://google.github.io/osv.dev/api/). HTTPX2 behavior was checked against the [OpenAI migration guide](https://github.com/openai/openai-python/blob/main/httpx2.md) and installed provider source. The Google mode restriction was reproduced using the installed SDK and the existing Gemini video test.

## Executed verification on 2026-12-08 (Google GenAI 3.8.0 / LangChain Google GenAI 4.5.4)

- Upgraded `backend/.venv` to `google-genai==3.8.0` and `langchain-google-genai==4.5.4`, updated `requirements.txt` and `constraints.txt`, and confirmed `pip check` reports no broken requirements and all 104 constrained versions match the installed environment.
- Executed 11 scoped backend test modules with a temporary media directory (`SCENEFLOW_PRIVATE_GENERATED_DIR`): `test_gemini_video`, `test_omni_video`, `test_images`, `test_model_protocols`, `test_agent_service`, `test_config_service`, `test_video_service`, `test_chat_error_logs`, `test_chat_final_answer`, `test_chat_model_temperature`, `test_project_production` — all 11 passed.
- Verified with real `genai.Client` + `httpx2.MockTransport` that Gemini image generation hits `/v1beta/models/...:generateContent` and Gemini Veo REST hits `/v1beta/models/...:predictLongRunning` → operation polling → origin-checked download without leaking `x-goog-api-key` on cross-origin redirects. No live paid Gemini request was executed.
