"""Decision models: typed questions in, probabilities out, no text.

A decision model takes an input and a set of questions, each with a fixed set
of answers, and returns a probability for each answer. ``DecisionRequest`` and
``DecisionResponse`` are the provider-neutral shapes; both serialize to and
from JSON with ``to_dict()`` and ``from_dict()``. A ``DecisionProvider`` maps
them to one vendor's API. ``GeminiDecisionProvider`` calls Gemini's Decisions
API.

Question types:

- ``Choice``: one option from a fixed set; each option has a description.
- ``YesNo``: the probability that a statement holds.
- ``Score``: a level on an ordered rubric, lowest first.
"""

from __future__ import annotations

import os
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Union

import httpx

from .types import LLMTokenUsage

if TYPE_CHECKING:
    from ..context import Message


@dataclass(frozen=True)
class Choice:
    """Pick one of ``options``: option key -> what it means ("" when the key says it)."""

    instructions: str
    options: dict[str, str]

    def to_dict(self) -> dict[str, Any]:
        return {"type": "choice", "instructions": self.instructions, "options": dict(self.options)}


@dataclass(frozen=True)
class YesNo:
    """Whether the statement in ``instructions`` holds; ``yes`` and ``no`` say
    what each answer means, optionally."""

    instructions: str
    yes: str = ""
    no: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"type": "yes_no", "instructions": self.instructions, "yes": self.yes, "no": self.no}


@dataclass(frozen=True)
class Score:
    """A level of ``levels``, described from lowest to highest."""

    instructions: str
    levels: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {"type": "score", "instructions": self.instructions, "levels": list(self.levels)}


Question = Union[Choice, YesNo, Score]


def question_from_dict(data: dict[str, Any]) -> Question:
    kind = data.get("type")
    if kind == "choice":
        return Choice(str(data["instructions"]), {str(k): str(v) for k, v in data["options"].items()})
    if kind == "yes_no":
        return YesNo(str(data["instructions"]), str(data.get("yes") or ""), str(data.get("no") or ""))
    if kind == "score":
        return Score(str(data["instructions"]), [str(level) for level in data["levels"]])
    raise ValueError(f"unknown question type {kind!r}")


@dataclass(frozen=True)
class ChoiceAnswer:
    """The most probable option, every option's probability, and the winner's."""

    choice: str
    probabilities: dict[str, float]
    confidence: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": "choice",
            "choice": self.choice,
            "probabilities": dict(self.probabilities),
            "confidence": self.confidence,
        }


@dataclass(frozen=True)
class YesNoAnswer:
    """The probability of yes."""

    probability: float
    confidence: float

    def to_dict(self) -> dict[str, Any]:
        return {"type": "yes_no", "probability": self.probability, "confidence": self.confidence}


@dataclass(frozen=True)
class ScoreAnswer:
    """The probability-weighted mean level (0-based, can fall between levels),
    and each level's probability."""

    score: float
    probabilities: list[float]
    confidence: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": "score",
            "score": self.score,
            "probabilities": list(self.probabilities),
            "confidence": self.confidence,
        }


DecisionAnswer = Union[ChoiceAnswer, YesNoAnswer, ScoreAnswer]


def answer_from_dict(data: dict[str, Any]) -> DecisionAnswer:
    kind = data.get("type")
    if kind == "choice":
        return ChoiceAnswer(
            str(data["choice"]),
            {str(k): float(v) for k, v in data["probabilities"].items()},
            float(data["confidence"]),
        )
    if kind == "yes_no":
        return YesNoAnswer(float(data["probability"]), float(data["confidence"]))
    if kind == "score":
        return ScoreAnswer(
            float(data["score"]),
            [float(p) for p in data["probabilities"]],
            float(data["confidence"]),
        )
    raise ValueError(f"unknown answer type {kind!r}")


def _usage_to_dict(usage: LLMTokenUsage) -> dict[str, Any]:
    return {"input_tokens": usage.input_tokens, "output_tokens": usage.output_tokens}


def _usage_from_dict(data: dict[str, Any] | None) -> LLMTokenUsage:
    data = data or {}
    input_tokens = data.get("input_tokens")
    output_tokens = data.get("output_tokens")
    return LLMTokenUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=(input_tokens or 0) + (output_tokens or 0) if input_tokens is not None else None,
        context_tokens=input_tokens,
    )


@dataclass(frozen=True)
class DecisionRequest:
    """The input every question reads, and the questions keyed by name."""

    input: list["Message"]
    questions: dict[str, Question]

    def to_dict(self) -> dict[str, Any]:
        return {
            "input": [message.to_dict() for message in self.input],
            "questions": {name: question.to_dict() for name, question in self.questions.items()},
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "DecisionRequest":
        from ..context import Message, MessageRole

        return cls(
            input=[
                Message(role=MessageRole(m["role"]), content=m["content"])
                for m in data.get("input") or []
            ],
            questions={
                str(name): question_from_dict(q) for name, q in (data.get("questions") or {}).items()
            },
        )


@dataclass(frozen=True)
class DecisionResponse:
    """The answers, keyed like the request's questions, and what the call cost."""

    model: str
    answers: dict[str, DecisionAnswer]
    usage: LLMTokenUsage = field(default_factory=LLMTokenUsage)

    def to_dict(self) -> dict[str, Any]:
        return {
            "model": self.model,
            "answers": {name: answer.to_dict() for name, answer in self.answers.items()},
            "usage": _usage_to_dict(self.usage),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "DecisionResponse":
        return cls(
            model=str(data.get("model") or ""),
            answers={str(k): answer_from_dict(v) for k, v in (data.get("answers") or {}).items()},
            usage=_usage_from_dict(data.get("usage")),
        )


class DecisionProvider(ABC):
    """One decision model behind one vendor's API."""

    @property
    @abstractmethod
    def model(self) -> str:
        """The model the provider calls."""

    @property
    @abstractmethod
    def provider_name(self) -> str:
        """The vendor, as the LLM providers name it (``gemini``, ``openai``)."""

    @abstractmethod
    async def decide(self, request: DecisionRequest) -> DecisionResponse:
        """Answer every question in ``request``."""

    async def close(self) -> None:
        """Release the provider's connections."""


class DecisionError(RuntimeError):
    """The decision API refused or failed the call.

    The message carries the HTTP status, so the runtime's retry treats 429 and
    5xx as transient and 4xx as final.
    """


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for block in content or []:
        if isinstance(block, dict) and block.get("type") == "text":
            parts.append(str(block.get("text") or ""))
    return "".join(parts)


def input_text(messages: list["Message"]) -> str:
    """Messages as one text input, for an API that takes no message array.

    Each message's text in order, blank-line separated; a reply is prefixed
    with ``Reply:``. Board labels stay in the user messages' text.
    """
    blocks: list[str] = []
    for message in messages:
        role = getattr(message.role, "value", message.role)
        text = _text_of(message.content).strip()
        if not text:
            continue
        blocks.append(f"Reply: {text}" if role == "assistant" else text)
    return "\n\n".join(blocks)


GEMINI_DECISIONS_URL = "https://generativelanguage.googleapis.com/v1beta/decisions"


class GeminiDecisionProvider(DecisionProvider):
    """Gemini's Decisions API (``POST /v1beta/decisions``) over HTTP.

    The key is ``api_key``, then ``GEMINI_API_KEY``, then ``GOOGLE_API_KEY``.
    Messages go in as one text input (``input_text``): the API takes no
    message array. ``YesNo`` maps to Gemini's ``noul`` question.
    """

    def __init__(
        self,
        model: str = "gemini-decision-2",
        *,
        api_key: str | None = None,
        url: str = GEMINI_DECISIONS_URL,
        timeout: float = 30.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        key = (
            api_key
            or os.getenv("GEMINI_API_KEY", "").strip()
            or os.getenv("GOOGLE_API_KEY", "").strip()
        )
        if not key:
            raise ValueError("GeminiDecisionProvider needs GEMINI_API_KEY or GOOGLE_API_KEY")
        self._model = model
        self._key = key
        self._url = url
        self._client = client or httpx.AsyncClient(timeout=timeout)

    @property
    def model(self) -> str:
        return self._model

    @property
    def provider_name(self) -> str:
        return "gemini"

    def request_body(self, request: DecisionRequest) -> dict[str, Any]:
        return {
            "model": self._model,
            "input": input_text(request.input),
            "questions": {name: _gemini_question(q) for name, q in request.questions.items()},
        }

    async def decide(self, request: DecisionRequest) -> DecisionResponse:
        try:
            response = await self._client.post(
                self._url,
                json=self.request_body(request),
                headers={"x-goog-api-key": self._key},
            )
        except httpx.TimeoutException as exc:
            raise DecisionError(f"gemini decisions: timeout: {exc}") from exc
        except httpx.TransportError as exc:
            raise DecisionError(f"gemini decisions: connection error: {exc}") from exc
        if response.status_code != 200:
            raise DecisionError(
                f"gemini decisions: HTTP {response.status_code}: {response.text[:500]}"
            )
        return self.parse_response(request, response.json())

    def parse_response(self, request: DecisionRequest, body: dict[str, Any]) -> DecisionResponse:
        raw = body.get("answers") or {}
        answers: dict[str, DecisionAnswer] = {}
        for name, question in request.questions.items():
            if name not in raw:
                raise DecisionError(f"gemini decisions: no answer for question '{name}'")
            answers[name] = _gemini_answer(question, raw[name])
        usage = body.get("usage") or {}
        input_tokens = int(usage.get("total_input_tokens") or 0)
        return DecisionResponse(
            model=self._model,
            answers=answers,
            usage=LLMTokenUsage(
                input_tokens=input_tokens,
                output_tokens=0,
                total_tokens=input_tokens,
                context_tokens=input_tokens,
            ),
        )

    async def close(self) -> None:
        await self._client.aclose()


def _gemini_question(question: Question) -> dict[str, Any]:
    if isinstance(question, Choice):
        return {"type": "choice", "instructions": question.instructions, "criteria": dict(question.options)}
    if isinstance(question, YesNo):
        out: dict[str, Any] = {"type": "noul", "instructions": question.instructions}
        if question.yes or question.no:
            out["criteria"] = {"true_description": question.yes, "false_description": question.no}
        return out
    if isinstance(question, Score):
        return {"type": "score", "instructions": question.instructions, "criteria": list(question.levels)}
    raise TypeError(f"not a question: {question!r}")


def _gemini_answer(question: Question, raw: dict[str, Any]) -> DecisionAnswer:
    confidence = float(raw.get("confidence") or 0.0)
    if isinstance(question, Choice):
        return ChoiceAnswer(
            str(raw["choice"]),
            {str(k): float(v) for k, v in (raw.get("probabilities") or {}).items()},
            confidence,
        )
    if isinstance(question, YesNo):
        return YesNoAnswer(float(raw["noul"]), confidence)
    probabilities = raw.get("probabilities") or {}
    return ScoreAnswer(
        float(raw["score"]),
        [float(probabilities.get(str(i), 0.0)) for i in range(len(question.levels))],
        confidence,
    )


def render_answers(request: DecisionRequest, response: DecisionResponse) -> str:
    """The answers as a Markdown list, one item per question in the
    questions' order: ``- team: billing (0.92)``, ``- urgent: yes (0.97)``,
    ``- frustration: 1.48 of 3``. Replies render as Markdown in the CLI and
    the admin, where plain lines would run together.
    """
    lines: list[str] = []
    for name, question in request.questions.items():
        answer = response.answers.get(name)
        if isinstance(answer, ChoiceAnswer):
            lines.append(f"- {name}: {answer.choice} ({answer.probabilities.get(answer.choice, answer.confidence):.2f})")
        elif isinstance(answer, YesNoAnswer):
            yes = answer.probability >= 0.5
            shown = answer.probability if yes else 1 - answer.probability
            lines.append(f"- {name}: {'yes' if yes else 'no'} ({shown:.2f})")
        elif isinstance(answer, ScoreAnswer):
            top = len(question.levels) - 1 if isinstance(question, Score) else len(answer.probabilities) - 1
            lines.append(f"- {name}: {answer.score:.2f} of {top}")
    return "\n".join(lines)


__all__ = [
    "Choice",
    "ChoiceAnswer",
    "DecisionAnswer",
    "DecisionError",
    "DecisionProvider",
    "DecisionRequest",
    "DecisionResponse",
    "GeminiDecisionProvider",
    "Question",
    "Score",
    "ScoreAnswer",
    "YesNo",
    "YesNoAnswer",
    "input_text",
    "render_answers",
]
