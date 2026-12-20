"""Decision request and response types, and the Gemini Decisions adapter.

The adapter runs against an httpx mock transport: no real API is called.
"""

from __future__ import annotations

import json
import os
import unittest
from unittest.mock import patch

import httpx

from mash.core.context import Message, MessageRole
from mash.core.llm.decisions import (
    Choice,
    ChoiceAnswer,
    DecisionError,
    DecisionRequest,
    DecisionResponse,
    GeminiDecisionProvider,
    Score,
    ScoreAnswer,
    YesNo,
    YesNoAnswer,
    input_text,
    render_answers,
)
from mash.core.llm.types import LLMTokenUsage
from mash.runtime.errors import is_retryable


def _request() -> DecisionRequest:
    return DecisionRequest(
        input=[
            Message(role=MessageRole.USER, content="[entry 1 · inbox]\nany mail?"),
            Message(role=MessageRole.ASSISTANT, content="Two new emails."),
            Message(role=MessageRole.USER, content="my card was charged twice"),
        ],
        questions={
            "team": Choice("Which team handles it?", {"billing": "charges", "technical": "", "other": ""}),
            "urgent": YesNo("Does the customer need help today?", yes="today"),
            "frustration": Score("How frustrated is the customer?", ["calm", "annoyed", "angry"]),
        },
    )


def _response() -> DecisionResponse:
    return DecisionResponse(
        model="gemini-decision-2",
        answers={
            "team": ChoiceAnswer("billing", {"billing": 0.92, "technical": 0.05, "other": 0.03}, 0.92),
            "urgent": YesNoAnswer(0.97, 0.97),
            "frustration": ScoreAnswer(1.48, [0.1, 0.32, 0.58], 0.4),
        },
        usage=LLMTokenUsage(input_tokens=120, output_tokens=0, context_tokens=120),
    )


class SerializationTests(unittest.TestCase):
    def test_a_request_round_trips_through_json(self) -> None:
        request = _request()
        data = json.loads(json.dumps(request.to_dict()))

        again = DecisionRequest.from_dict(data)

        self.assertEqual(again.questions, request.questions)
        self.assertEqual(
            [(m.role, m.content) for m in again.input], [(m.role, m.content) for m in request.input]
        )

    def test_a_response_round_trips_through_json(self) -> None:
        response = _response()
        data = json.loads(json.dumps(response.to_dict()))

        again = DecisionResponse.from_dict(data)

        self.assertEqual(again.model, "gemini-decision-2")
        self.assertEqual(again.answers, response.answers)
        self.assertEqual(again.usage.input_tokens, 120)
        self.assertEqual(data["answers"]["urgent"], {"type": "yes_no", "probability": 0.97, "confidence": 0.97})

    def test_the_answers_render_one_line_per_question(self) -> None:
        text = render_answers(_request(), _response())

        self.assertEqual(text, "- team: billing (0.92)\n- urgent: yes (0.97)\n- frustration: 1.48 of 2")

    def test_a_no_shows_the_probability_of_no(self) -> None:
        request = DecisionRequest(input=[], questions={"spam": YesNo("Is it spam?")})
        response = DecisionResponse(model="m", answers={"spam": YesNoAnswer(0.1, 0.9)})

        self.assertEqual(render_answers(request, response), "- spam: no (0.90)")

    def test_messages_become_one_text_input(self) -> None:
        self.assertEqual(
            input_text(_request().input),
            "[entry 1 · inbox]\nany mail?\n\nReply: Two new emails.\n\nmy card was charged twice",
        )


GEMINI_BODY = {
    "answers": {
        "team": {
            "type": "choice",
            "choice": "billing",
            "probabilities": {"billing": 0.92, "technical": 0.05, "other": 0.03},
            "confidence": 0.92,
        },
        "urgent": {"type": "noul", "noul": 0.97, "confidence": 0.97},
        "frustration": {
            "type": "score",
            "score": 1.48,
            "legend": {"0": "calm", "1": "annoyed", "2": "angry"},
            "probabilities": {"0": 0.1, "1": 0.32, "2": 0.58},
            "confidence": 0.4,
        },
    },
    "usage": {"total_input_tokens": 120, "total_output_tokens": 0, "total_tokens": 120},
}


class GeminiDecisionProviderTests(unittest.IsolatedAsyncioTestCase):
    def _provider(self, handler) -> GeminiDecisionProvider:
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        return GeminiDecisionProvider(api_key="k", client=client)

    async def test_the_request_is_gemini_s_body_and_the_answers_come_back_typed(self) -> None:
        sent: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            sent.append(request)
            return httpx.Response(200, json=GEMINI_BODY)

        provider = self._provider(handler)
        response = await provider.decide(_request())

        [request] = sent
        self.assertEqual(str(request.url), "https://generativelanguage.googleapis.com/v1beta/decisions")
        self.assertEqual(request.headers["x-goog-api-key"], "k")
        body = json.loads(request.content)
        self.assertEqual(body["model"], "gemini-decision-2")
        self.assertEqual(body["input"], input_text(_request().input))
        self.assertEqual(
            body["questions"],
            {
                "team": {
                    "type": "choice",
                    "instructions": "Which team handles it?",
                    "criteria": {"billing": "charges", "technical": "", "other": ""},
                },
                "urgent": {
                    "type": "noul",
                    "instructions": "Does the customer need help today?",
                    "criteria": {"true_description": "today", "false_description": ""},
                },
                "frustration": {
                    "type": "score",
                    "instructions": "How frustrated is the customer?",
                    "criteria": ["calm", "annoyed", "angry"],
                },
            },
        )
        self.assertEqual(response.answers, _response().answers)
        self.assertEqual((response.usage.input_tokens, response.usage.output_tokens), (120, 0))
        self.assertEqual(response.model, "gemini-decision-2")

    async def test_a_yes_no_with_no_descriptions_sends_no_criteria(self) -> None:
        provider = self._provider(lambda r: httpx.Response(200, json={}))
        body = provider.request_body(DecisionRequest(input=[], questions={"q": YesNo("Is it?")}))

        self.assertEqual(body["questions"]["q"], {"type": "noul", "instructions": "Is it?"})

    async def test_a_rate_limit_is_retryable_and_a_bad_request_is_not(self) -> None:
        for status, retryable in ((429, True), (503, True), (400, False)):
            provider = self._provider(lambda r, s=status: httpx.Response(s, json={"error": {"code": "x"}}))
            with self.assertRaises(DecisionError) as raised:
                await provider.decide(_request())
            self.assertIn(f"HTTP {status}", str(raised.exception))
            self.assertEqual(is_retryable(raised.exception), retryable, status)

    async def test_a_missing_answer_fails(self) -> None:
        provider = self._provider(lambda r: httpx.Response(200, json={"answers": {}}))

        with self.assertRaises(DecisionError):
            await provider.decide(_request())

    def test_the_key_comes_from_the_environment(self) -> None:
        with patch.dict(os.environ, {"GEMINI_API_KEY": "", "GOOGLE_API_KEY": ""}):
            with self.assertRaises(ValueError):
                GeminiDecisionProvider()
        with patch.dict(os.environ, {"GEMINI_API_KEY": "", "GOOGLE_API_KEY": "g"}):
            self.assertEqual(GeminiDecisionProvider().model, "gemini-decision-2")


if __name__ == "__main__":
    unittest.main()
