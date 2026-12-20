import test from 'node:test';
import assert from 'node:assert/strict';

import { reconstructMessages } from './conversation.js';

const decisionAttributes = {
  'mash.model.kind': 'decision',
  'gen_ai.request.model': 'gemini-decision-2',
  'gen_ai.usage.input_tokens': 630,
  'gen_ai.usage.output_tokens': 0,
};

test('a decision agent call is a decision message with its rendered answers', () => {
  const [message] = reconstructMessages([
    {
      event_id: 1,
      event_type: 'chat.end',
      payload: {
        attributes: decisionAttributes,
        output: { text: 'team: billing (0.98)', response: { answers: {} } },
      },
    },
  ]);
  assert.equal(message.role, 'decision');
  assert.equal(message.text, 'team: billing (0.98)');
  assert.equal(message.model, 'gemini-decision-2');
  assert.equal(message.tokenUsage.input, 630);
});

test("the companion's decision shows its route and the route's probability", () => {
  const [message] = reconstructMessages([
    {
      event_id: 1,
      event_type: 'chat.end',
      payload: {
        attributes: decisionAttributes,
        output: { route: 'calendar', answer: '', probabilities: { calendar: 0.9824, inbox: 0.01 } },
      },
    },
  ]);
  assert.equal(message.role, 'decision');
  assert.equal(message.text, 'route: calendar (0.98)');
});

test('an LLM turn keeps the assistant role and names its model', () => {
  const [message] = reconstructMessages([
    {
      event_id: 1,
      event_type: 'chat.end',
      payload: {
        assistant_text: 'hi',
        attributes: { 'gen_ai.request.model': 'gemini-3-flash', 'gen_ai.usage.input_tokens': 5 },
      },
    },
  ]);
  assert.equal(message.role, 'assistant');
  assert.equal(message.model, 'gemini-3-flash');
});
