import { PageHeader, Card } from '../components/Page.jsx';
import { StatGrid, Stat } from '../components/StatGrid.jsx';
import { Async } from '../components/State.jsx';
import { BarChart } from '../components/BarChart.jsx';
import { Button } from '../components/Form.jsx';
import { api } from '../lib/api.js';
import { useApi } from '../lib/useApi.js';
import { useBreakpoint } from '../lib/useMediaQuery.js';
import { compactNumber } from '../lib/format.js';

const DAY = 86400;
const WINDOW_DAYS = 30;
// A phone plots a shorter window so the bars stay legible. The fetch and the
// series are still the full 30 days; only the plotted tail narrows.
const NARROW_WINDOW_DAYS = 14;

const TRACES_SERIES = { key: 'traces', label: 'Traces', barClass: 'fill-blue-500', dotClass: 'bg-blue-500' };
const TOKENS_SERIES = { key: 'tokens', label: 'Tokens', barClass: 'fill-emerald-500', dotClass: 'bg-emerald-500' };
const DECISION_SERIES = {
  key: 'decisionTokens',
  label: 'Decision model tokens',
  barClass: 'fill-violet-500',
  dotClass: 'bg-violet-500',
};

// With decision model calls in the window, tokens split into LLM tokens and
// decision model tokens (input only); otherwise one Tokens series.
function usageSeries(decisionTokens) {
  if (!decisionTokens) return [TRACES_SERIES, TOKENS_SERIES];
  return [TRACES_SERIES, { ...TOKENS_SERIES, label: 'LLM tokens' }, DECISION_SERIES];
}

// Key a unix timestamp to the start of its day in the viewer's local timezone.
// The backend buckets on UTC midnight, so without this the bars land under the
// wrong day for anyone west of UTC and disagree with the local times in Logs.
function localDayKey(unixSeconds) {
  const d = new Date(unixSeconds * 1000);
  d.setHours(0, 0, 0, 0);
  return Math.floor(d.getTime() / 1000);
}

// Fetch agents, then per-agent hourly usage + sessions, and aggregate into host
// totals and a merged daily series. Hourly buckets (not daily) so re-bucketing
// to the viewer's local day is accurate: each bucket's instant maps to the
// right local day, and traces (request_count) and tokens come from the same
// source, keeping the two bars on the same day. Per-agent calls because the
// telemetry endpoints are agent-scoped by design.
async function loadOverview() {
  const [{ agents = [] }, { workflows = [] }] = await Promise.all([
    api.listAgents(),
    api.listWorkflows(),
  ]);
  const fromTs = Math.floor(Date.now() / 1000) - WINDOW_DAYS * DAY;

  const perAgent = await Promise.all(
    agents.map(async (a) => {
      const [usage, sessions] = await Promise.all([
        api.usage({ agent_id: a.agent_id, bucket: 'hour', from_ts: fromTs }).catch(() => ({ buckets: [] })),
        api.listSessions(a.agent_id).catch(() => ({ sessions: [] })),
      ]);
      return { usage: usage.buckets || [], sessions: sessions.sessions || [] };
    }),
  );

  const merged = new Map();
  let tokens = 0;
  let decisionTokens = 0;
  let sessions = 0;
  let traceTotal = 0;
  for (const { usage, sessions: ss } of perAgent) {
    sessions += ss.length;
    for (const b of usage) {
      // Decision model calls count input tokens only; the usage totals
      // include them, so LLM tokens are the rest.
      const bucketDecision = b.decision_tokens || 0;
      const bucketTokens = (b.input_tokens || 0) + (b.output_tokens || 0) - bucketDecision;
      const bucketTraces = b.request_count || 0;
      tokens += bucketTokens;
      decisionTokens += bucketDecision;
      traceTotal += bucketTraces;
      const key = localDayKey(b.bucket_start);
      const cur = merged.get(key) || { traces: 0, tokens: 0, decisionTokens: 0 };
      cur.traces += bucketTraces;
      cur.tokens += bucketTokens;
      cur.decisionTokens += bucketDecision;
      merged.set(key, cur);
    }
  }

  // Build a contiguous local-day series so empty days still show.
  const series = [];
  for (let i = WINDOW_DAYS - 1; i >= 0; i -= 1) {
    const day = new Date();
    day.setHours(0, 0, 0, 0);
    day.setDate(day.getDate() - i);
    const key = Math.floor(day.getTime() / 1000);
    const entry = merged.get(key) || { traces: 0, tokens: 0, decisionTokens: 0 };
    const label = day.toLocaleDateString(undefined, { month: 'numeric', day: 'numeric' });
    series.push({
      label,
      traces: entry.traces,
      tokens: entry.tokens,
      decisionTokens: entry.decisionTokens,
    });
  }

  return {
    counts: {
      agents: agents.length,
      workflows: workflows.length,
      sessions,
      tokens,
      decisionTokens,
      traces: traceTotal,
    },
    series,
  };
}

export default function Overview() {
  const state = useApi(loadOverview, []);
  const wide = useBreakpoint('sm');
  const windowDays = wide ? WINDOW_DAYS : NARROW_WINDOW_DAYS;

  return (
    <div className="space-y-6">
      <PageHeader
        title="Overview"
        description="Deployment health and recent activity across the host."
        actions={
          <Button variant="ghost" onClick={state.reload}>
            Refresh
          </Button>
        }
      />

      <Async state={state}>
        {(data) => (
          <>
            <StatGrid columns={3}>
              <Stat label="Agents" value={data.counts.agents} to="/agents" />
              <Stat label="Workflows" value={data.counts.workflows} to="/workflows" />
              <Stat
                label="Sessions"
                value={data.counts.sessions}
                hint="across all agents"
                to="/logs?tab=sessions"
              />
            </StatGrid>

            <Card className="p-3 sm:p-4">
              <div className="mb-3 flex items-center justify-between">
                <h2 className="text-sm font-semibold">Usage</h2>
                <span className="text-xs text-slate-400">Last {windowDays} days</span>
              </div>
              <BarChart
                data={data.series.slice(-windowDays)}
                series={usageSeries(data.counts.decisionTokens)}
                format={compactNumber}
              />
            </Card>
          </>
        )}
      </Async>
    </div>
  );
}
