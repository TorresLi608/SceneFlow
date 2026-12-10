# Feature: chat

Verified on **2026-09-07**. The 智能问答 surface at `/chat`. This is the most intricate part of the frontend, and the easiest to break by "modernising" it toward a framework quickstart — read the two-bridge section before changing anything here.

## Two bridges, deliberately separate

```
composer  (assistant-ui: useExternalStoreRuntime + AssistantRuntimeProvider)
    │  onNew(message)
    ▼
use-chat-controller.ts  (AI SDK: useChat over one Chat instance per session, from chat-session-registry.ts)
    │  POST /api/bff/chat/sessions/:id/messages/stream
    ▼
Next route  ──  backend NDJSON  ⟶  AI SDK UI stream
    │
    ▼
backend /api/chat/…  ─▶  graph/context_graph  ─▶  services/agent_service (LangChain create_agent)
```

**The AI SDK owns message and streaming state. assistant-ui owns the composer and attachments only.** That is why the runtime is `useExternalStoreRuntime` and *not* `useChatRuntime` — the latter would make assistant-ui the owner of state the AI SDK already holds, and the two would fight.

Consequences that look like bugs but are not:

- `AssistantRuntimeProvider` is mounted **around the composer** in `assistant-composer.tsx`, not at the app root. `app/layout.tsx` has no assistant runtime, and it should not get one.
- There is **no `<Thread>`**. Message rendering is custom in `chat-message-list.tsx`, using `TextMessagePartProvider` + `StreamdownTextPrimitive` from `@assistant-ui/react-streamdown`.
- There is **no `AssistantModal`** — chat is a full page, not a floating widget.
- The transport's base `api` carries a `_` placeholder that `prepareSendMessagesRequest` rewrites per send from `body.sessionId`, so a brand-new chat can send **before its session id exists**.

Reference material: https://www.assistant-ui.com/llms-full.txt · MCP docs server `npx -y @assistant-ui/mcp-docs-server` · vendored skills under `.agents/skills/` (pinned in `skills-lock.json`). The frontend declares AI SDK 7 / `@ai-sdk/react` 4 and `@assistant-ui/react` 0.15 (`react-streamdown` 0.3.21). Consult the installed version and repository design before applying a newer quickstart.

## Composer and failed turns

Rechecked on **2026-09-10**. Sending focuses the composer immediately. Its `sendDisabled` prop maps to assistant-ui's `isSendDisabled`, so the next draft and attachments remain editable while sending is blocked. The per-session `isSending` flag covers automatic session creation, streaming, and the final query refresh of that session; `isRunning` still controls the stop button. A new draft survives completion, failure, and cancellation of the preceding request.

The AI SDK error callback clears transient execution steps and removes reasoning parts only from the failed turn's last assistant message. Earlier messages and partial answer text remain intact. An error before any assistant message leaves the conversation unchanged. Normal completion keeps completed steps; an explicit stop keeps partial content and marks running steps stopped. The message list does not need its own duplicate error state.

## Session instances and workspace Activity

Added on **2026-11-03**. Two things used to reset a running answer: switching sessions (one `useChat` instance keyed by the viewed session was recreated, and global `isSending`/`agentSteps` leaked into the next session, so the sidebar blocked new sessions and the composer while any answer ran) and switching workspace menus (Next.js unmounted the page). Now:

- `chat-session-registry.ts` keeps one AI SDK `Chat` instance per session id in a module-level map with a shared `DefaultChatTransport` whose headers resolve the token per request. `useChatController` hands `useChat` the viewed session's instance (`useChat({ chat })`), so switching sessions swaps the subscription while the other instance keeps streaming; coming back shows the live or finished answer, and the normal post-stream invalidation reconciles it with the persisted messages.
- `store/chat-runtime-store.ts` holds per-session `agentSteps`, `error`, `isSending`, and `stopped`. `isBusy` is therefore scoped to the viewed session; the sidebar's new-session button only waits for session creation itself, running sessions show a pulsing marker, and a running session cannot be deleted until it finishes.
- The new-chat flow creates the session, selects it, and streams into that session's own instance, so the optimistic user message is never left in a discarded placeholder runtime.
- The `/chat` page renders nothing; `(workspace)/_components/keep-alive-pages.tsx` mounts `chat-surface.tsx` inside the persistent workspace layout. The controller remains above the panel's React `Activity` view boundary, so its query/mutation subscriptions and the independent AI SDK instances keep running. Hidden composer/message-list effects disconnect and the mobile history dialog closes. The controller only writes `?chat=` while `/chat` is active, reads explicit session parameters on history/deep-link navigation, and restores the last session when the bare menu URL is used. The message list's follow-to-bottom logic still applies on return.
- Activity compatibility depends on the complete assistant-ui dependency set: `react` 0.15.32, `core` 0.3.32, `store` 0.3.22, `tap` 0.9.24, and `react-streamdown` 0.3.21 are locked together. The old tap could clean up a replaced resource twice on reveal; updating tap alone exposed an uncached thread-list snapshot in core 0.2.19. Keep the official fixes instead of suppressing cleanup errors or wrapping unstable snapshots in application code. See [resource lifecycle](../bugs/2026-11-03-assistant-ui-activity-lifecycle.md) and [runtime snapshots](../bugs/2026-11-03-assistant-ui-runtime-snapshot.md). `lib/assistant-runtime.test.mts` checks snapshot identity and drafts across unsubscribe/resubscribe.
- Both the registry and the store are cleared when the auth token changes, so a new login never sees or keeps streaming into the previous account's sessions.
- Leaving the workspace layout unmounts its controllers and local drafts. The module-level chat registry remains until session deletion or an auth-token change; this is not persistent recovery after a browser refresh.

See [BUG-20261103-chat-session-switch-blocked](../bugs/2026-11-03-chat-session-switch-blocked.md) and [BUG-20261103-workspace-page-state-reset](../bugs/2026-11-03-workspace-page-state-reset.md).

## The BFF route is where the halves meet

`src/app/api/bff/chat/sessions/[id]/messages/stream/route.ts` is the **only** real route under `app/api/bff/**`; everything else is the fallback proxy. It reads the backend's NDJSON and writes an AI SDK UI stream. Backend event types:

| Event | Becomes |
|---|---|
| `userMessage` | the persisted user message |
| `agent_step` | a transient `data-agent_step` part → the "执行流程" panel, consumed in `useChat`'s `onData` — **not** message content |
| `reasoning_delta` | a reasoning part |
| `content_delta` | assistant text |
| `assistantMessage` | the final persisted message |
| `error` | a stream error |

Adding an event type means touching three places: the backend emitter, this route, and the controller.

## Backend

- **Context assembly** — `app/graph/graphs/context_graph.py`: load history after `chat_sessions.context_summary_until` → estimate tokens → if over `SCENEFLOW_MAX_CONTEXT_TOKENS` (default 100000) **and** more than `RECENT_MESSAGES_TO_KEEP` (20) messages, summarise everything older into `context_summary` and keep the last 20 verbatim. The summary is injected as a system message explicitly framed as *prior context, not a new user request*.
- **The agent** — `app/services/agent_service.py` uses LangChain `create_agent` with `generate_image`, `generate_pdf`, `generate_word_document`, and `fetch_web_content`. When `SCENEFLOW_SEARXNG_BASE_URL` is configured, it dynamically registers `web_search` backed by SearXNG (with optional `SCENEFLOW_SEARXNG_ENGINE_TOKEN`) and the system prompt describes the search workflow; without it the prompt says there is no search tool, so the model never calls a tool that is not registered. It adds read-only `search_error_logs` when the user is a super admin and checks that role again on tool execution. Generated artifacts use signed 30-day links and server-controlled paths. Context assembly is plain Python functions; no durable LangGraph checkpointer or production approval graph is configured.
- **Tool budget (2026-10-22)** — `services/chat_agent_middleware.py::ChatToolBudget` is instantiated with each request-local agent, shared by streaming and non-streaming chat. It permits at most six tool rounds and eight actual tool executions, counting a parallel batch before awaiting results. Identical tool name/JSON arguments share one in-flight result (including failures); each requested tool-call ID still gets its own response. A repeated call, two consecutive tool failures, or an exhausted budget disables tools for one final model call with all results retained and an instruction to answer honestly from the available evidence. If a gateway still returns tool calls or empty content, a bounded notice ends the graph; artifact/failure reconciliation preserves and deduplicates outcomes. Model and final-answer usage remain in the existing callback scope. The graph recursion limit is 32 as a backstop, rather than the former 12-step application budget. Do not reuse an agent/middleware instance across turns: its counters/cache belong to one request. See [the regression record](../bugs/2026-10-22-chat-agent-tool-budget.md).
- **Final response (2026-10-22)** — only the last AIMessage in the current turn may supply final text; an empty/thinking-only response or a tool-call preamble cannot fall back to an earlier message. If the model returns no text after tools, `ChatToolBudget` retries once without tools, keeping the same tool evidence inside the usage callback scope. If the provider explicitly reports `max_tokens`/`length` truncation, that one retry may double the output allowance up to 8192; otherwise the allowance stays unchanged. A second unusable response becomes an explicit missing-body notice; it cannot restart tools. This adds no model call to a normal completed answer and does not enlarge the tool budget. No-tool streaming chat keeps its existing plain-model fallback. Streaming tracks text per model call and emits any final text supplied only through end events/middleware, even after an earlier preamble was streamed. See [final-answer selection and recovery](../bugs/2026-09-21-chat-repeat-previous-answer.md) and [final-text delivery](../bugs/2026-10-22-chat-final-text-stream.md).
- **Web tools (rechecked 2026-09-22)** — `services/searxng_service.py` formats at most `SCENEFLOW_SEARXNG_MAX_TOTAL_CHARS` of results and the header count matches the entries actually listed. `web_search` runs up to 3 distinct queries per turn; identical queries reuse the turn cache and the budget overflow returns a notice text, never a stale result for a different query. `services/crawl_service.py` owns `fetch_web_content`: Crawl4AI REST first (its `markdown` field is an object in current releases), then the built-in extractor, under one 30-second budget. The built-in fetcher validates the URL string and every resolved address, follows redirects manually with that check per hop, caps bodies at 2 MB, and accepts only textual content types. Queries and URLs are not logged. See [BUG-20260922-chat-web-search-turn-cache](../bugs/2026-09-22-chat-web-search-turn-cache.md) and [BUG-20260922-chat-fetch-web-content-ssrf](../bugs/2026-09-22-chat-fetch-web-content-ssrf.md).
- **Tool outcomes are part of the reply, not the trace.** Tools set `handle_tool_error=True`, so a failure arrives as a `ToolMessage` with `status="error"` on `on_tool_end` (there is no `on_tool_error`). `stream_chat_agent` marks that step `error`, shows the artifact filename (never the signed URL) for successes, and appends any artifact Markdown or `> ⚠️ …失败：` notice the model did not echo into the answer text as a final `content_delta`. The message list renders `![title](url)` through a custom Streamdown `img` component with a link-bearing fallback when the signed image cannot load. See [BUG-20260918](../bugs/2026-09-18-chat-image-tool-result-display.md).
- **Persistence** — `chat_sessions` (with `context_summary`, `context_summary_until`) and `chat_messages`. The first question sets the session title. Deleting a session from the UI only soft-deletes it. The super-admin chat retention window (`system_settings.generation_retention_chat_days`, 0 = keep forever) hard-deletes sessions whose last activity is older than the window, together with their messages and the `chat/<session id>/` artifact directory; `GET /api/chat/sessions` carries it as `retentionDays` and the sidebar shows a notice when it is nonzero. See `app/services/retention_service.py`.
- **Balance** — chat runs the standard gate: `require_model_balance` before, `record_usage` after. Both entry points meter the plain-text fallback stream as well (it is a second billed call, so both usages are summed). Anthropic uses `llms/anthropic.py::MeteredChatAnthropic` so `message_start` input/cache usage is retained when a relay omits the final event; a turn that finishes with no provider usage records 0 tokens and logs a warning — "provider reports nothing" must stay distinguishable from a metering bug in this app. Covered by `tests/test_chat_balance.py` and `tests/test_anthropic_usage.py`. See `feature-billing.md` and [BUG-20261016](../bugs/2026-10-16-chat-fallback-usage-unmetered.md).
- **Model selection** — a chat needs a usable default model; with none configured the request fails with a Chinese, user-facing `400` telling the user to add or activate a configuration.
- **API protocol (2026-12-10)** — model configurations across all purposes (`script`, `image`, `video`, `audio`) carry `apiProtocol` (default `auto`, preserving existing provider/base-URL routing). For text/script configs, choices are `auto`, `chat_completions`, `responses`, `anthropic`, or `gemini`, selecting OpenAI Chat Completions, OpenAI Responses, Anthropic Messages, or native Gemini generateContent independently of the provider label; the configured base URL must support that protocol. Chat Completions explicitly disables SDK switching to Responses, and Responses explicitly enables it. The selection is used by the agent, its plain-model fallback, context summarization, and project text workflows. Attachment conversion follows the chosen protocol, and native Anthropic keeps its usage adapter. For image, video, and audio configs, `apiProtocol` offers purpose-specific protocols (for example `chat_completions` for chat-proxied image/video relays such as `omni1.2-flash`, `openai_images`, `openai_videos`, `gemini_interactions`, `gemini_veo`, `ark`, `dashscope`, `xai`, `sand`) and is exposed in model create/edit/detail views for every purpose. Omitted/null protocol on PATCH leaves it unchanged; `auto` resets it. Explicit Anthropic removes a terminal `/v1` before its SDK appends that version. Native Gemini strips a terminal `/openai` and separates a terminal API version from the base URL so the SDK adds the version once. Model discovery uses the selected protocol as well. `test_model_protocols` intercepts provider requests and verifies endpoints, tool results, usage and Responses streaming without paid provider calls.
- **Sampling compatibility (2026-10-22)** — `llms/router.py::chat_model` omits explicit `temperature` for `claude-fable-5` and its version suffixes. This covers native Anthropic and OpenAI-compatible relays, including the main agent, plain-text fallback, and other callers of the shared router. Other models retain their existing settings. See [the temperature regression](../bugs/2026-10-22-claude-fable-temperature.md).
- **Failure diagnosis (2026-10-22)** — the stream catch sends the original exception to `error_log_service` so `CHAT_STREAM_FAILED` retains safe concrete facts such as the parameter restriction. The non-stream HTTP wrapper preserves its cause for the same extraction. The log summary excludes raw provider responses, keys, signed URLs, and chat text; unsupported errors fall back to status/type facts. See [the log-summary regression](../bugs/2026-10-22-chat-error-log-summary.md).

## Scrolling is deliberate

`chat-message-list.tsx` follows the stream only while the user is pinned to the bottom, cancels following on manual scroll-up (showing a jump-to-bottom control), and force-scrolls when `autoScrollKey` changes — session switch or history load. The extra delayed scroll passes exist because Streamdown code blocks, Shiki highlighting, and ordered lists grow the content **asynchronously after mount**. A `ResizeObserver` re-scrolls only while still following, so a user who scrolled up is never yanked back.

Replacing this with a `scrollIntoView` on every message regresses all of it.

## Attachments

The composer accepts any file. Non-image files are capped at `MAX_ATTACHMENT_BYTES` (5 MB) each; image files up to 10 MB pass through untouched, and images over 10 MB are automatically compressed client-side (with a server-side fallback up to 50 MB raw in `chat_service.py`) under 10 MB while prioritizing original resolution, high quality, and alpha preservation:

| Kind | Handling |
|---|---|
| Images | image part |
| Text and code files | read client-side with `readAsText` |
| PDF | backend, via `pypdf` |
| `.docx` / `.xlsx` / `.pptx` | backend, OpenXML parsed with the standard library |
| Legacy binary Office (`.doc`/`.xls`/`.ppt`) | explicit refusal asking the user to convert |
| Anything else unparseable | an explicit "cannot parse this file" note, **not** a failed send |

`app/utils/attachment_parser.py` owns the server side.

## Rules when extending

1. **Do not port this to `useChatRuntime` or `<Thread>`.** If a change seems to require it, the change is fighting the external-store split — raise it.
2. **Execution-trace events stay transient.** They describe the run, not the conversation; persisting them into message content would poison the context window.
3. **New tools go through `create_chat_tools`** and must return artifacts through the artifact service, so links stay signed and paths stay server-controlled.
4. **Respect the token budget.** Anything that adds to the prompt (a new system preamble, tool descriptions) eats into `MAX_CONTEXT_TOKENS` before compression triggers.
5. **Never log message content** — session and message IDs only. See `../conventions/logging.md`.

## Known gaps

- Compression is one-shot summarisation; a very long session accumulates summary-of-summary drift with no re-anchoring.
- No message editing, branching, or regeneration.
- Attachment parsing is synchronous inside the request.
- Tool availability is fixed except for the super-admin diagnostic tool and the SearXNG-dependent `web_search`; there is no user-managed tool configuration.
- `fetch_web_content` checks resolved addresses before connecting but does not pin the connection to them, so a DNS rebinding between the check and the request is not prevented. A configured Crawl4AI service follows redirects itself without the per-hop check.
- The "重新生成" action in the message list re-sends the last user message as a new turn rather than regenerating the assistant reply in place.
- After the HTTP stream starts, an error is an NDJSON/UI-stream event, not a new HTTP 5xx. The error-log table does not automatically capture every stream/tool failure.
