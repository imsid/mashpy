# LLM

`src/mash/core/llm` contains the provider-neutral LLM contract used by Mash plus the concrete provider adapters currently shipped with the project.

## What This Package Exposes
- `LLMProvider`: abstract provider protocol used by the rest of the runtime
- `BaseLLMProvider`: shared logging/trace plumbing for concrete adapters
- `LLMRequest`, `LLMResponse`: normalized request/response models
- `LLMMessage`, `LLMContentBlock`: normalized conversation content types
- `LLMToolDefinition`: normalized tool schema passed to providers
- `LLMTokenUsage`: normalized usage accounting
- `LLMCapabilities`: optional provider capability flags
- `AnthropicProvider`
- `GeminiProvider`
- `OpenAIProvider`
- `decisions` (`mash.core.llm.decisions`): decision models, which take typed
  questions and return probabilities with no text. See Decision Models below.

## Providers Available

### `AnthropicProvider`
- Provider name: `anthropic`
- Default model: `DEFAULT_ANTHROPIC_MODEL`
- Default env source: `ANTHROPIC_MODEL`, fallback `claude-haiku-4-5-20251001`
- API key source:
  - explicit `api_key`
  - otherwise `ANTHROPIC_API_KEY`

Behavior:
- Uses the Anthropic Messages API.
- Requires a Claude model name.
- With `request.use_prompt_caching`, marks `cache_control` on the last system block, the last tool and the last block of the last message, so each step of a tool loop reads the conversation so far from the cache. The message marker is left off when the request already has Anthropic's limit of 4 breakpoints, or when the last block is empty text (it goes on the block before).
- Supports provider beta flags via `request.provider_options["betas"]`.
- Translates `request.provider_options["structured_output"]` into the
  Messages API `output_config` json_schema format.
- When `request.streaming` is set, uses the Messages streaming helper
  (`messages.stream()` / `beta.messages.stream()`), emits coalesced
  `chat.delta` events as text arrives, then returns the fully
  accumulated message via `get_final_message()` (response shape and final
  `usage` unchanged).
- Returns capability flags:
  - `beta_flags=True`
  - `server_tools=True`
  - `streaming=True`

### `GeminiProvider`
- Provider name: `gemini`
- Default model: `DEFAULT_GEMINI_MODEL`
- Default env source: `GEMINI_MODEL`, fallback `gemini-3.5-flash`
- API key source:
  - explicit `api_key`
  - otherwise `GEMINI_API_KEY` or `GOOGLE_API_KEY`

Behavior:
- Uses the Google GenAI Interactions API (`client.aio.interactions.create`).
- Rejects deprecated legacy models (`gemini-2.0-*`, `gemini-1.5-*`).
- Encodes the conversation as Interactions steps (`user_input`, `model_output`, `thought`, `function_call`, `function_result`). Thought signatures are replayed ahead of the calls they belong to, because the backend rejects a replayed tool exchange without them.
- Automatically coerces lowercase JSON-schema types to uppercase strings (e.g. `type: "object"` -> `type: "OBJECT"`) as required by the Gemini API.
- Stateless by default: every request carries the full history. `stateful=True` chains the model calls of one request with `previous_interaction_id` and sends only the new steps. A chain is keyed by the request and trace in the caller's context, so concurrent requests never chain onto each other; a call outside a request or trace, or one whose messages don't extend the chain's, goes out whole.
- `web_search=True` adds Gemini's native `google_search` grounding tool to every request and drops any registered `web_search` / `web_fetch` tool in favor of it.
- Disables the SDK's internal retry loop (`HttpRetryOptions(attempts=1)`) so retry decisions go through `retry_transient`, where they are logged.
- Honors `request.streaming`, emitting coalesced `chat.delta` events and assembling the stream into the same response shape as a non-streamed call.
- Translates structured output into the Interactions `response_format` parameter.
- Reads thinking controls from `provider_options["thinking_level"]` and `provider_options["thinking_summaries"]`; thought tokens land in `usage.reasoning_tokens`, which a turn records as `mash.usage.reasoning_tokens` on its `chat.end`.
- Returns capability flags:
  - `structured_output=True`
  - `streaming=True`
  - `reasoning_content=True`
  - `reasoning_controls=True`

Prompt caching:
- The Interactions API supports implicit caching only. Explicit caching (`client.caches.create` plus a `cached_content` reference) is a `generateContent` feature and has no equivalent field on an interaction, so the adapter creates and manages no cache resource.
- Implicit caching needs no configuration and is always on. Google matches the leading tokens of a request against recent requests and discounts whatever prefix it recognizes. `request.use_prompt_caching` is therefore ignored by this adapter; there is no per-request knob to honor.
- Caching applies to the repeated prefix, which for a Mash agent is the system instruction plus the tool definitions. It is not a property of the session: a first request on a brand new session hits the cache as long as another request shared its prefix recently.
- The prefix must clear a per-model minimum, 4,096 tokens on the Gemini 3.x line and 2,048 on Gemini 2.5. Total request size does not substitute for it. A measured probe sending 46,811 input tokens behind a 1,801-token system prompt cached nothing across three calls, while a 10,971-token request behind a 10.9k-token prompt cached 8,159 tokens per call. An agent with a small system prompt and no tools gets no caching however large its inputs are.
- Matching is block-quantized and rounds down, so the cached count runs below the full stable prefix (roughly 75% to 85% in the runs above). Treat the minimum as the point below which caching is impossible rather than the point where it starts paying.
- Hits arrive as `usage.total_cached_tokens`, mapped to `LLMTokenUsage.cache_read_tokens` and stored as `gen_ai.usage.cache_read.input_tokens` on the request's `chat.end`. A miss reads 0 with no error, and nothing distinguishes a prefix below the minimum from a prefix that failed to match or an entry that expired. `cache_write_tokens` stays unset, since implicit caching has no write step to bill.

### `OpenAIProvider`
- Provider name: `openai`
- Default model: `DEFAULT_OPENAI_MODEL`
- Default env source: `OPENAI_MODEL`, fallback `gpt-5-mini`
- API key source:
  - explicit `api_key`
  - otherwise `OPENAI_API_KEY`

Behavior:
- Uses the OpenAI Responses API.
- Rejects Anthropic/Claude model names.
- Supports reasoning-oriented provider options through `request.provider_options`.
- Supports prompt caching through `prompt_cache_key` / `prompt_cache_retention`.
- Temperature is omitted for `gpt-5*` models.
- Translates `request.provider_options["structured_output"]` into the
  Responses API `text.format` json_schema entry; honors
  `request.provider_options["structured_output_strict"]` (default `True`).
- When `request.streaming` is set, uses the Responses streaming helper
  (`responses.stream()`), emits coalesced `chat.delta` events from
  `response.output_text.delta` chunks, then returns the fully accumulated
  response via `get_final_response()` (response shape and final `usage`
  unchanged).
- Returns capability flags:
  - `reasoning_controls=True`
  - `streaming=True`

### `OSSCompatibleProvider`
- Provider name: `oss` (`gemma`/`qwen`/`deepseek`/`llama` for the presets)
- Default model: empty on the base class; presets set
  `DEFAULT_GEMMA_MODEL`/`DEFAULT_QWEN_MODEL`/`DEFAULT_DEEPSEEK_MODEL`/`DEFAULT_LLAMA_MODEL`
- Default env source: `GEMMA_MODEL`/`QWEN_MODEL`/`DEEPSEEK_MODEL`/`LLAMA_MODEL` for the presets
- Base URL source:
  - explicit `base_url`
  - otherwise `OSS_BASE_URL`, fallback `http://localhost:11434/v1`
- API key source:
  - explicit `api_key`
  - otherwise `OSS_API_KEY`, fallback `"not-needed"` (self-hosted engines that
    require no auth still need a non-empty value for the client)

Adapter for open-source models served over any OpenAI **Chat Completions**
endpoint: self-hosted engines (vLLM, Ollama, llama.cpp's `llama-server`, SGLang,
TGI) and hosted gateways (Together, Fireworks, Groq, OpenRouter). Mash never runs
inference; this is a client pointed at a `base_url`. Reuses the `openai`
`AsyncOpenAI` client against the custom base URL — it does **not** use the
Responses API that `OpenAIProvider` targets.

Behavior:
- Uses `chat.completions.create`. No model-name validation (endpoint model names
  are arbitrary, e.g. `Qwen/Qwen3-32B`).
- Translates the normalized transcript into Chat Completions `messages`: system
  prompt, assistant `tool_calls`, and `{"role": "tool", ...}` results.
- Native tool calling: when `capabilities().native_tool_calling` is set and the
  request has tools, passes them as `tools=[{"type": "function", ...}]` and
  parses `message.tool_calls` back into normalized `ToolCall`s. Tool argument
  JSON is parsed tolerantly (malformed args degrade to `{}`).
- When `request.streaming` is set, streams via `chat.completions.create(
  stream=True, stream_options={"include_usage": True})`, emits coalesced
  `chat.delta` events from content deltas, reassembles fragmented
  tool-call deltas by index, and returns a response-shaped object so the parse
  path is identical to the non-streamed call.

Capability flags drive behavior; the adapter branches on `capabilities()`:
- `native_tool_calling` — required for tool use: pass `tools=` and parse
  `message.tool_calls`. The adapter supports only models served with native tool
  calling; a request carrying tools against a provider that declares
  `native_tool_calling=False` raises rather than silently dropping the tools.
- `structured_output` — when set and `provider_options["structured_output"]` is
  a schema, constrain decoding with the standard Chat Completions
  `response_format` json_schema (honors `structured_output_strict`, default
  `True`). When unset, the schema is described in the system prompt instead and
  the result is parsed as plain text.
- `reasoning_content` — when set, `_parse` splits model thinking out of the
  visible answer (a dedicated `reasoning_content` field, else an inline
  `<think>...</think>` block) and stores it under
  `provider_metadata["reasoning"]`.
- `prompt_caching` — the `use_prompt_caching` hint is intentionally ignored:
  OSS engines such as vLLM prefix-cache server-side with no request annotation.

Presets `GemmaProvider`, `QwenProvider`, `DeepSeekProvider`, and `LlamaProvider` subclass it to pin a
default model and capability profile (all enable `streaming`,
`native_tool_calling`, and `structured_output`); the generic
`OSSCompatibleProvider` takes an explicit `base_url`/`model` for any other
endpoint.

Constructor options (also on every preset):
- `default_provider_options: dict | None` — request options merged into every
  request's `provider_options`, with **request-level values winning**. Lets you
  pin gateway settings once at construction without subclassing. The adapter
  stays gateway-neutral: it interprets no provider-specific keys, it just
  forwards them. For example, to make an OpenRouter route reject backends that
  drop your tool schema (so you don't silently fall back to a parser-less
  backend):

  ```python
  OSSCompatibleProvider(
      agent_id="my-agent",
      model="google/gemma-3-27b-it",
      base_url="https://openrouter.ai/api/v1",
      api_key=os.environ["OPENROUTER_API_KEY"],
      default_provider_options={
          "extra_body": {"provider": {"require_parameters": True}},
      },
  )
  ```

- `on_tool_call_leak: "warn" | "raise" | "ignore"` (default `"warn"`) — controls
  the leaked-tool-call check below.

**Leaked tool calls.** A backend without a tool-call parser may emit the model's
native tool-call syntax as plain text in `message.content` (e.g.
`<|tool_call>call:AskUser{...}<tool_call|>`) and return no structured
`tool_calls`. Without detection this looks like an ordinary `end_turn` and the
intended call is silently dropped. When a request carries tools,
`native_tool_calling` is set, and the response has no `tool_calls` but the text
looks like a leaked call (best-effort detection of the `<|tool_call>` /
`<tool_call|>` / `<tool_call>` / `</tool_call>` markers, Mistral's
`[TOOL_CALLS]`, and the pythonic `call:Name{...}` form), the adapter sets
`provider_metadata["tool_call_leak"] = True` and applies `on_tool_call_leak`:
`warn` logs a diagnostic naming the model/endpoint (logger `mash.core.llm.oss`),
`raise` turns it into an error, `ignore` suppresses both (the metadata flag is
still set). Detection only — the adapter never tries to parse or recover the
leaked call.

## `LLMProvider` Protocol

The runtime interacts with providers through the abstract interface in [base.py](/Users/sid/Projects/mashpy/src/mash/core/llm/base.py).

Required members:

`model -> str`
- Returns the provider-owned model identifier actually used by the adapter.

`send(request: LLMRequest) -> LLMResponse`
- Accepts a normalized request.
- Returns a normalized response regardless of provider-specific wire format.
- Remains the single generation entry point even when streaming: if
  `request.streaming` is set and the adapter supports it, the provider streams
  internally (emitting `chat.delta` events) but still returns the fully
  accumulated `LLMResponse`. The return contract is identical whether or not
  streaming is used.

`set_event_logger(logger, agent_id) -> None`
- Gives the provider the event logger its streamed `chat.delta` chunks go to.
- The runtime calls it once, when the agent process starts.

One provider instance serves every request of the agent process at the same
time, so a provider keeps no per-request state. A chunk takes its session and
trace from the request's context (`mash.logging.get_session_id()` and
`get_trace_id()`), which the runtime binds for each request.

Optional members:

`close() -> None`
- Releases provider resources (e.g. cached content).
- Default implementation is a no-op.
- Called by the runtime during shutdown.

`capabilities() -> LLMCapabilities`
- Returns optional feature flags beyond the core contract.
- Default implementation returns all-false capabilities.

## Normalized Request Contract

The runtime sends providers an `LLMRequest` with these fields:

```python
LLMRequest(
    model: str,
    system: SystemPrompt,
    messages: list[LLMMessage],
    tools: list[LLMToolDefinition],
    max_tokens: int,
    temperature: float = 1.0,
    use_prompt_caching: bool = True,
    streaming: bool = False,
    provider_options: dict[str, Any] = {},
)
```

Field notes:
- `model`: requested model identifier
- `system`: system prompt in the runtime’s normalized `SystemPrompt` form
- `messages`: normalized transcript
- `tools`: normalized callable tool definitions
- `max_tokens`: requested output cap
- `temperature`: provider sampling control when supported
- `use_prompt_caching`: hint for providers that support caching
- `streaming`: hint to stream the response and emit incremental
  `chat.delta` events; adapters that don't support streaming ignore it
  and the response is identical. Set by the agent loop from
  `AgentConfig.streaming_enabled` (default `True`); the structured-output
  finalizer and compaction leave it `False`.
- `provider_options`: adapter-specific escape hatch for provider-native options

## Normalized Message And Content Shapes

`LLMMessage`
- `role`
- `content`
- `tool_call_id`
- `metadata`

`LLMContentBlock`
- `type`
- `data`

Supported normalized block constructors:
- `LLMContentBlock.text(...)`
- `LLMContentBlock.tool_call(...)`
- `LLMContentBlock.tool_result(...)`

Important block types used by the runtime:
- `text`
- `tool_call`
- `tool_result`

`coerce_content_blocks(...)`
- Converts stored/raw block payloads into normalized runtime blocks.
- Normalizes legacy/provider-native forms such as:
  - `tool_use` -> `tool_call`
  - provider tool-result variants -> `tool_result`

## Tool Definition Contract

Providers receive tools as `LLMToolDefinition`:

```python
LLMToolDefinition(
    name: str,
    description: str,
    parameters_json_schema: dict[str, Any],
    metadata: dict[str, Any] = {},
)
```

Notes:
- `parameters_json_schema` is the provider-neutral tool input schema.
- `metadata` is passed through to the concrete adapter and may contain provider-specific hints.
- `to_debug_dict()` returns a flattened debug-friendly representation used elsewhere in the runtime.

## Normalized Response Contract

Providers must return `LLMResponse`:

```python
LLMResponse(
    thought_summary="",
    text: str,
    tool_calls: list[Any],
    content_blocks: list[LLMContentBlock],
    stop_reason: str | None = None,
    usage: LLMTokenUsage | None = None,
    provider_response: Any = None,
    provider_metadata: dict[str, Any] = {},
)
```

Field notes:
- `text`: plain assistant text extracted from the provider response
- `tool_calls`: parsed tool-call objects for the agent loop
- `content_blocks`: normalized content blocks preserving richer structure
- `stop_reason`: normalized stop reason such as `end_turn`, `tool_call`, `max_tokens`, or `error`
- `usage`: normalized token accounting if the provider returns it
- `provider_response`: raw provider SDK response for debugging/introspection
- `provider_metadata`: extra normalized provider metadata not modeled elsewhere.
  Every adapter sets `finish_status`, how the provider said the call ended in
  its own words: Gemini's interaction status, OpenAI's response status, a Chat
  Completions `finish_reason`, Anthropic's `stop_reason`. The loop records it
  on `chat.end` beside the normalized `stop_reason`.

## Token Usage Contract

`LLMTokenUsage`
- `input_tokens`
- `output_tokens`
- `total_tokens`
- `cache_read_tokens`
- `cache_write_tokens`
- `metadata`

Providers should map their native token accounting into these fields when available.

## Capability Flags

`LLMCapabilities` currently exposes:
- `beta_flags`
- `reasoning_controls`
- `server_tools`
- `streaming`
- `native_tool_calling` (defaults to `True`)
- `structured_output`
- `prompt_caching`
- `reasoning_content`

Current provider capability summary:
- `AnthropicProvider`: beta flags, server tools, streaming
- `GeminiProvider`: structured output, streaming, reasoning content, reasoning controls
- `OpenAIProvider`: reasoning controls, streaming

## Provider Option Notes

`provider_options` is intentionally adapter-specific.

Current known usage:
- Anthropic:
  - `betas`: list of Anthropic beta flags
  - `structured_output`: JSON-schema dict (see Structured Output below)
- Gemini:
  - `thinking_level`: thinking budget passed through to the generation config
  - `thinking_summaries`: whether the model returns thought summaries
  - `structured_output`: JSON-schema dict (see Structured Output below)
- OpenAI:
  - `prompt_cache_key`
  - `prompt_cache_retention`
  - `structured_output`: JSON-schema dict (see Structured Output below)
  - `structured_output_strict`: bool, defaults to `True`
  - any additional Responses API params not filtered out by the adapter

Callers should treat `provider_options` as an escape hatch, not a stable cross-provider contract.

## Structured Output

The runtime drives structured output by passing a JSON schema through
`LLMRequest.provider_options["structured_output"]`. Both shipped adapters
detect this key and translate it into their provider-native schema-format
argument, then strip it (and `structured_output_strict` on OpenAI) from the
generic `provider_options` passthrough so it does not appear twice. The
literal user/assistant instruction that asks the model to produce the
structured payload is added by the runtime
([`finalize_structured_output`](../../runtime/engine/steps.py)), not by the
providers.

### `AnthropicProvider`

When `provider_options["structured_output"]` is a dict, the adapter sets the
Messages API `output_config`:

```python
{
    "format": {
        "type": "json_schema",
        "schema": <user-provided schema dict>,
    }
}
```

No additional flags are required.

### `GeminiProvider`

When `provider_options["structured_output"]` is a dict, the adapter sets
`response_format` on the interaction:

```python
response_format = {
    "type": "text",
    "mime_type": "application/json",
    "schema": <user-provided schema dict>,
}
```

Tool parameter schemas are coerced to uppercase types (e.g. `"object"` becomes
`"OBJECT"`) as required by the Gemini API.

### `OpenAIProvider`

When `provider_options["structured_output"]` is a dict, the adapter sets the
Responses API `text` field:

```python
{
    "format": {
        "type": "json_schema",
        "name": <derived>,
        "schema": <user-provided schema dict>,
        "strict": <bool>,
    }
}
```

- `name` is derived from the schema's `title` field by sanitizing
  non-alphanumeric characters (fallback: `StructuredOutput`).
- `strict` defaults to `True` and can be overridden by
  `provider_options["structured_output_strict"]`.

For the developer-facing entry point (Pydantic models, request submission,
response shape, HTTP API), see
[`src/mash/runtime/README.md`](../../runtime/README.md) (Structured Output).

## Decision Models

`mash.core.llm.decisions` is a second provider family, next to `LLMProvider`.
A decision model takes an input and typed questions, and returns a
probability for each possible answer. It writes no text and has no output
tokens.

- Questions: `Choice(instructions, options)` (option key to description),
  `YesNo(instructions, yes="", no="")`, `Score(instructions, levels)` (lowest
  first).
- `DecisionRequest(input, questions)`: `input` is a list of `Message`,
  `questions` maps a name to a question.
- `DecisionResponse(model, answers, usage)`: `answers` is keyed like the
  questions, each a `ChoiceAnswer` (`choice`, `probabilities`, `confidence`),
  `YesNoAnswer` (`probability` of yes, `confidence`) or `ScoreAnswer`
  (`score`, the probability-weighted mean of the 0-based levels,
  `probabilities` per level, `confidence`). `usage` counts input tokens only.
- Both serialize with `to_dict()` and `from_dict()`.
- `DecisionProvider.decide(request) -> DecisionResponse`, with `model`,
  `provider_name` and `close()`.
- `render_answers(request, response)`: a Markdown list, one item per
  question, such as `- team: billing (0.92)`, `- urgent: yes (0.97)`,
  `- frustration: 1.48 of 2`.

`GeminiDecisionProvider(model="gemini-decision-2", api_key=None)` calls
Gemini's Decisions API (`POST /v1beta/decisions`) over HTTP with httpx. The
key is `api_key`, then `GEMINI_API_KEY`, then `GOOGLE_API_KEY`. The API takes
no message array, so the input goes in as one text (`input_text`): each
message's text in order, a reply prefixed with `Reply:`. `YesNo` maps to
Gemini's `noul` question. A failed call raises `DecisionError` with the HTTP
status in its message, so the runtime retries 429 and 5xx and fails on other
4xx. Gemini's Decisions API has no prompt caching: every call pays for its
whole input.

An agent spec uses one through `build_decider()`; see the runtime README.

## Logging Behavior

Concrete providers built on `BaseLLMProvider` emit one event: `chat.delta`,
only on streaming requests (see below). A failed call is logged as a warning.

The model call itself is recorded by the durable runtime, not the provider:
`chat.start` and `chat.end` bound its span, and `chat.end` carries the provider
name, model, token counts and finish reason under `attributes`, with their GenAI
convention names (`gen_ai.provider.name`, `gen_ai.request.model`,
`gen_ai.usage.input_tokens`, and so on).

### Streaming deltas (`chat.delta`)

When a request streams, the provider emits incremental `chat.delta` events
while the call runs. Inside a request each one is keyed by the bound loop step
and its index (`chat.delta.{loop_index}.{index}`), so a replayed call keeps the
first attempt's chunks. Helpers on
`BaseLLMProvider` standardize this so every adapter behaves the same:
- `_emit_response_delta(request, *, text, index)` emits one delta `LLMEvent`
  (chunk text + ordinal in `payload`), correlated via the provider's bound
  trace/session/app ids.
- `_delta_stream(request)` returns a `_DeltaStream` coalescer; adapters
  `push()` raw chunks and `flush()` the remainder. Chunks are coalesced (flush
  at `DEFAULT_DELTA_MAX_CHARS` chars or `DEFAULT_DELTA_MAX_INTERVAL` seconds) so
  event volume stays bounded (~tens per turn) while the visible stream stays
  responsive.

`chat.end` carries the final token counts. Deltas are a live-progress
channel, not the source of truth for usage.

## Source Of Truth
- Provider contract: [base.py](/Users/sid/Projects/mashpy/src/mash/core/llm/base.py)
- Normalized models: [types.py](/Users/sid/Projects/mashpy/src/mash/core/llm/types.py)
- Anthropic adapter: [anthropic.py](/Users/sid/Projects/mashpy/src/mash/core/llm/anthropic.py)
- Gemini adapter: [gemini.py](/Users/sid/Projects/mashpy/src/mash/core/llm/gemini.py)
- OpenAI adapter: [openai.py](/Users/sid/Projects/mashpy/src/mash/core/llm/openai.py)

### Mushy thought summaries

`LLMResponse.thought_summary` is a required string containing exposed textual
thought summaries; adapters and custom providers must supply `""` when absent.
Opaque signatures, encrypted reasoning, and ordinary answer text are excluded.
`LLMProvider.enable_thought_summaries()` explicitly requests summary capture
and is a no-op for unsupported adapters. Gemini implements this through
`thinking_summaries="auto"`, for both streamed and non-streamed responses.
Runtime composition always enables it, including on request-scoped providers.
No personality inference happens in the LLM adapter.
