---
title: Decision Models
description: How Mash supports decision models, which answer typed questions with probabilities instead of text, through one request and response contract, decision agents that run no LLM, and token accounting kept apart from LLM usage.
date: 2026-12-20
author: imsid
tags:
  - internals
  - llm
  - decision-models
---

# Decision Models

Some model calls in a host only ever pick from a fixed set. The companion
picks which agent gets a message. A triage step picks a team and says whether
a request is urgent. On an LLM, the companion's routing call writes its pick
as JSON, pays for those output tokens, and waits for the generation.

A decision model is built for these calls. It takes an input and a set of
questions, each with a fixed set of answers, and returns a probability for
every answer. It writes no text and has no output tokens. Gemini Decision,
OpenAI's Decisions API and TypeSafe's Jev all work this way, with the same
three kinds of question.

Mash supports them as a second provider family next to `LLMProvider`. It has
its own request and response types, and an agent spec can answer with a
decision model in place of an LLM.

## The contract

The types live in `mash.core.llm.decisions`. A request is the input every
question reads, and the questions keyed by name:

```python
# src/mash/core/llm/decisions.py
@dataclass(frozen=True)
class DecisionRequest:
    input: list[Message]
    questions: dict[str, Choice | YesNo | Score]

@dataclass(frozen=True)
class Choice:
    instructions: str
    options: dict[str, str]      # option key -> what it means

@dataclass(frozen=True)
class YesNo:
    instructions: str
    yes: str = ""
    no: str = ""

@dataclass(frozen=True)
class Score:
    instructions: str
    levels: list[str]            # lowest to highest
```

The response holds one answer per question, keyed the same way, and what the
call cost:

```python
@dataclass(frozen=True)
class DecisionResponse:
    model: str
    answers: dict[str, ChoiceAnswer | YesNoAnswer | ScoreAnswer]
    usage: LLMTokenUsage         # input tokens only
```

A `ChoiceAnswer` has the most probable option, the probability of every
option and a confidence. A `YesNoAnswer` has the probability of yes. A
`ScoreAnswer` has the probability-weighted mean of the levels, counted from 0,
so a score can fall between two levels, and each level's probability.

Both types serialize to JSON with `to_dict()` and back with `from_dict()`. The
runtime records a response in the event log as JSON and reads it back on
recovery, the same way it records an LLM call.

A provider maps the types to one vendor's API:

```python
class DecisionProvider(ABC):
    model: str
    provider_name: str
    async def decide(self, request: DecisionRequest) -> DecisionResponse: ...
```

The three question types map onto each vendor's names:

| Mash | Gemini Decision | OpenAI Decisions | Jev |
|---|---|---|---|
| `Choice` | `choice` | `choice` | `choice` |
| `YesNo` | `noul` | `predicate` | `noul` |
| `Score` | `score` | `score` | `score` |
| input | text or content blocks | text or a message array | text, JSON or an array |
| prompt caching | none | on the shared input | not documented |

Mash ships one adapter today, `GeminiDecisionProvider`. The table is the shape
an OpenAI or Jev adapter fills in.

## The Gemini adapter

`GeminiDecisionProvider` calls `POST /v1beta/decisions` over HTTP:

```python
GeminiDecisionProvider(model="gemini-decision-2")
```

The key comes from the `api_key` argument, then `GEMINI_API_KEY`, then
`GOOGLE_API_KEY`, as with `GeminiProvider`. The adapter does four
translations.

The input goes in as one text. Gemini's Decisions API takes no message array,
so `input_text()` joins the messages in order, keeps the board's entry labels
in the user messages, and prefixes each reply with `Reply:`. An adapter for an
API that takes messages would pass them as they are, which is why the request
carries `list[Message]` and not a string.

`YesNo` becomes a `noul` question, and its `yes` and `no` descriptions become
`true_description` and `false_description`.

Score probabilities come back keyed by level index as strings (`"0"`, `"1"`).
The adapter turns them into a list in level order.

A failed call raises `DecisionError` with the HTTP status in its message. The
runtime wraps `decide` in `retry_transient`, which classifies errors from that
message, so a 429 or a 5xx is retried and any other 4xx fails the request.

A live call that routes "can you move my 3pm with Dana to Thursday?" across
three agents and `companion` comes back like this:

```json
{"answers": {"route": {"type": "choice", "choice": "calendar",
  "probabilities": {"calendar": 0.982, "companion": 0.010,
                    "workflow-manager": 0.005, "inbox": 0.003},
  "confidence": 0.982}},
 "usage": {"total_input_tokens": 630, "total_output_tokens": 0}}
```

## Decision agents

An agent spec answers with a decision model by returning a provider from
`build_decider()`. That one method is the switch. `DecisionAgentSpec` is the
base class for such agents. It has no tools, skills, sandbox or MCP servers,
and its `build_llm()` returns a provider that is never called. A subclass
writes its metadata, its decider and the request it sends:

```python
class TriageAgent(DecisionAgentSpec):
    def get_agent_id(self) -> str:
        return "triage"

    def build_metadata(self) -> AgentMetadata:
        return AgentMetadata(
            display_name="Triage",
            description="Sorts a request in the thread by area and urgency.",
            examples=["triage this: signups dropped 30% since Friday"],
        )

    def build_decider(self) -> DecisionProvider:
        return GeminiDecisionProvider(model="gemini-decision-2")

    def decision_board_messages(self) -> int:
        return 4

    def build_decision_request(self, message: str, board: list[Message]) -> DecisionRequest:
        return DecisionRequest(
            input=[*board, Message(role=MessageRole.USER, content=message)],
            questions={
                "area": Choice(
                    "Which area does the last message ask about?",
                    {"signups": "acquisition, activation", "churn": "cancellations, retention",
                     "revenue": "billing, plans, MRR", "other": ""},
                ),
                "urgent": YesNo("Does the thread need an answer today?"),
            },
        )
```

`build_decision_request()` is plain code. It gets the user's message and the
board as messages, and decides what goes in the input and which questions to
ask. A decision model can't turn free text into a typed question, so the
questions come from the spec. The user's message is only ever the input.

The agent is a member like any other. The companion lists it from its
metadata and routes to it, and `@triage` in the CLI reaches it directly.

A request to it runs no agent loop. `RequestRun` checks for a decider and runs
the decision path in `engine/decision.py`:

```mermaid
sequenceDiagram
    participant R as RequestRun
    participant B as Board
    participant S as Spec
    participant D as Decider
    R->>B: read the board, record the position (context.loaded)
    R->>S: build_decision_request(message, last N entries)
    S-->>R: DecisionRequest
    R->>D: decide(request)
    D-->>R: DecisionResponse
    R->>R: chat.end decision.completed (response + rendered text)
    R->>B: the turn's entry
    R->>R: request.completed, structured_output = response
```

The response is the request's `structured_output`, so an API client or a
workflow reads the probabilities directly. The text reply is rendered from the
answers as a Markdown list, one item per question:

```
- area: churn (0.91)
- urgent: yes (0.84)
```

That text is the reply on the board and in the CLI. Other agents in the
conversation read it like any other entry.

The response is recorded on `chat.end` with the dedupe key
`decision.completed`. A recovered request reads it back and makes no second
call. A request that asks for its own structured output, as a workflow agent
step can, fails: a decision agent's structured output is always its decision.
`HostBuilder.agent()` refuses a spec that implements `build_decider()` and
also has tools, runtime tools, a sandbox or MCP servers.

## The board a decision reads

Gemini's Decisions API has no prompt caching, so each call pays for its whole
input. A routed request reads the conversation's board, and a long board makes
every decision cost more. `decision_board_messages()` bounds that: the request
reads the board's latest summary, when there is one, and the last N entries.
`None`, the default, reads the whole board.

The route question shows the scale. The companion's instructions and three
agents' descriptions come to about 620 input tokens before any board entry. At
$0.10 per million input tokens that is a small number, and it repeats on every
message.

## The companion

The companion uses the same contract. A `CompanionSpec` subclass that returns
a provider from `build_decider()` routes with it. The runtime builds the
request: one `Choice` named `route` over the visible agents and `companion`,
each option described by the agent's block from the system prompt, over the
last `decision_board_messages()` entries and the new message. An agent route
hands the message off with no LLM call. When `companion` wins, the reply is a
fixed one that lists the agents and how to name one. The decision records
every route's probability. The companion's LLM still writes the board's
summaries, outside any request.

## Usage, apart from LLM tokens

Every decision call carries `mash.model.kind = "decision"` on its `chat.start`
and `chat.end`, next to the GenAI provider, model and token attributes every
model call has. `semconv.decision_tokens()` reads a call's input tokens when
the attribute is set and 0 otherwise.

`runtime_request` keeps a `decision_tokens` column that adds them up per
request, next to `input_tokens` and `output_tokens`. The totals still include
decision tokens, and `decision_tokens` says how much of them came from
decision models. Trace analysis, the trace and session listings, session usage
and the usage buckets all report it.

The admin reads those fields:

- The Agents page labels each agent "Decision model · gemini-decision-2" or
  "LLM · <model>".
- The trace view shows each decision call as its own message, with its
  answers, model and input tokens.
- Logs adds a Decision column to the session and trace tables.
- The Overview chart splits LLM tokens from decision model tokens.
- The board marks entries a decision agent wrote.

The next post goes back to the LLM contract and its fourth adapter:
open-source models served over Chat Completions.

*Next: [Open-Source Models over Chat Completions](oss-models.md).*
