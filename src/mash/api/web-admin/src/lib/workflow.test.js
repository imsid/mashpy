import test from 'node:test';
import assert from 'node:assert/strict';

import { workflowRunEventsUrl } from './api.js';
import {
  initialWorkflowInput,
  mergeWorkflowSteps,
  parseJsonObject,
  scheduleActions,
  scheduleStatusLabel,
  scheduleStatusTone,
  schemaFields,
  validateWorkflowInput,
  workflowEventKey,
  workflowType,
} from './workflow.js';
import { formatUtc } from './format.js';
import { agentAnchor, buildAgentUsage } from './agent.js';

const schema = {
  type: 'object',
  required: ['count'],
  properties: {
    count: { type: 'integer', minimum: 1, default: 3 },
    mode: { anyOf: [{ type: 'string' }, { type: 'null' }] },
  },
};

test('schema fields resolve required and nullable types', () => {
  assert.deepEqual(
    schemaFields(schema).map(({ name, required, type }) => ({ name, required, type })),
    [
      { name: 'count', required: true, type: 'integer' },
      { name: 'mode', required: false, type: 'string' },
    ],
  );
});

test('initial input applies defaults without replacing supplied values', () => {
  assert.deepEqual(initialWorkflowInput(schema), { count: 3 });
  assert.deepEqual(initialWorkflowInput(schema, { count: 8 }), { count: 8 });
});

test('input validation checks required fields and constraints', () => {
  assert.deepEqual(validateWorkflowInput(schema, {}), { count: 'Required.' });
  assert.deepEqual(validateWorkflowInput(schema, { count: 0 }), {
    count: 'Must be at least 1.',
  });
  assert.deepEqual(validateWorkflowInput(schema, { count: 2 }), {});
});

test('raw JSON input must be an object', () => {
  assert.deepEqual(parseJsonObject('{"ok":true}'), { value: { ok: true }, error: null });
  assert.equal(parseJsonObject('[]').error, 'Workflow input must be a JSON object.');
  assert.match(parseJsonObject('{bad').error, /valid JSON/);
});

test('definition steps remain visible before store rows arrive', () => {
  assert.deepEqual(
    mergeWorkflowSteps(
      [{ step_id: 'scan', kind: 'code', ordinal: 0 }],
      [{ step_id: 'scan', status: 'running', attempt: 2 }],
    ),
    [{ step_id: 'scan', kind: 'code', ordinal: 0, status: 'running', attempt: 2 }],
  );
});

test('stored historical steps are not hidden by the current definition', () => {
  assert.deepEqual(
    mergeWorkflowSteps([], [{ step_id: 'retired', status: 'completed', ordinal: 0 }]),
    [{ step_id: 'retired', status: 'completed', ordinal: 0 }],
  );
});

test('catalog types and event keys are deterministic', () => {
  assert.equal(workflowType({ step_kinds: { code: 1, agent: 1 } }), 'mixed');
  assert.equal(workflowType({ step_kinds: { agent: 2 } }), 'agent');
  assert.equal(workflowType({ step_kinds: { code: 0, agent: 0, sandbox: 1 } }), 'sandbox');
  assert.equal(workflowType({ step_kinds: { agent: 1, sandbox: 1 } }), 'mixed');
  assert.equal(
    workflowEventKey({ step_id: 'scan', attempt: 1, event_type: 'step.started', seq: 2 }),
    'scan:1:step.started:2',
  );
});

test('workflow event URLs encode definition and run ids', () => {
  assert.equal(
    workflowRunEventsUrl('wf/one', 'run/one'),
    '/api/v1/workflow/wf%2Fone/runs/run%2Fone/events',
  );
});

test('agent usage includes host membership and workflow step dependencies', () => {
  const usage = buildAgentUsage(
    { host_id: 'boot-1', agents: [{ agent_id: 'research' }], workflows: [] },
    [{
      workflow_id: 'gen-synthetic-evals',
      steps: [{ step_id: 'generate', kind: 'agent', agent_id: 'eval-agent' }],
    }, {
      workflow_id: 'run-experiment',
      steps: [{ step_id: 'judge-rows', kind: 'code', agent_ids: ['eval-judge-agent'] }],
    }],
  );
  assert.deepEqual(usage.get('research'), [
    { type: 'host', id: 'companion', role: 'routes here' },
  ]);
  assert.deepEqual(usage.get('companion'), [
    { type: 'host', id: 'host', role: 'router' },
  ]);
  assert.deepEqual(usage.get('eval-agent'), [
    { type: 'workflow', id: 'gen-synthetic-evals', role: 'generate' },
  ]);
  assert.deepEqual(usage.get('eval-judge-agent'), [
    { type: 'workflow', id: 'run-experiment', role: 'judge-rows' },
  ]);
  assert.equal(agentAnchor('eval-agent/judge'), 'agent-eval-agent%2Fjudge');
});

test('schedule actions follow its status', () => {
  assert.deepEqual(scheduleActions('active'), ['pause', 'cancel']);
  assert.deepEqual(scheduleActions('paused'), ['resume', 'cancel']);
  assert.deepEqual(scheduleActions('ended'), []);
});

test('an ended schedule shows why it ended', () => {
  assert.equal(scheduleStatusLabel({ status: 'ended', end_reason: 'done' }), 'ended: done');
  assert.equal(scheduleStatusLabel({ status: 'paused', end_reason: null }), 'paused');
  assert.equal(scheduleStatusTone({ status: 'ended', end_reason: 'failed' }), 'rose');
  assert.equal(scheduleStatusTone({ status: 'paused' }), 'amber');
});

test('schedule times print in UTC', () => {
  assert.equal(formatUtc(Date.UTC(2026, 11, 7, 7, 0) / 1000), '2026-12-07 07:00 UTC');
  assert.equal(formatUtc(null), '—');
});
