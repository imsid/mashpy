export function buildAgentUsage(host = null, workflows = []) {
  const usage = new Map();
  const add = (agentId, entry) => {
    if (!agentId) return;
    const entries = usage.get(agentId) || [];
    entries.push(entry);
    usage.set(agentId, entries);
  };

  if (host) {
    // The companion routes every event to one of the host's member agents.
    add('companion', { type: 'host', id: 'host', role: 'router' });
    for (const member of host.agents || []) {
      const agentId = typeof member === 'string' ? member : member.agent_id;
      add(agentId, { type: 'host', id: 'companion', role: 'routes here' });
    }
  }

  for (const workflow of workflows) {
    for (const step of workflow.steps || []) {
      if (step.kind === 'agent' && step.agent_id) {
        add(step.agent_id, {
          type: 'workflow',
          id: workflow.workflow_id,
          role: step.step_id,
        });
      }
      for (const agentId of step.agent_ids || []) {
        add(agentId, {
          type: 'workflow',
          id: workflow.workflow_id,
          role: step.step_id,
        });
      }
    }
  }
  return usage;
}

export function agentAnchor(agentId) {
  return `agent-${encodeURIComponent(agentId)}`;
}
