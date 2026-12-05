import { useState } from 'react';
import { useNavigate, useParams } from 'react-router-dom';

import { PageHeader, Card } from '../components/Page.jsx';
import { Async } from '../components/State.jsx';
import { Button } from '../components/Form.jsx';
import { Mono } from '../components/Chip.jsx';
import { CopyId } from '../components/CopyId.jsx';
import { JsonBlock } from '../components/Json.jsx';
import {
  Breadcrumbs,
  RunTable,
  ScheduleStatusBadge,
} from '../components/workflows/WorkflowUI.jsx';
import { api } from '../lib/api.js';
import { useApi } from '../lib/useApi.js';
import { formatUtc } from '../lib/format.js';
import { scheduleActions } from '../lib/workflow.js';

const ACTIONS = {
  pause: {
    label: 'Pause schedule',
    busy: 'Pausing…',
    confirm: 'Pause this schedule? A run in flight finishes; no new runs start until it is resumed.',
  },
  resume: {
    label: 'Resume schedule',
    busy: 'Resuming…',
    confirm: 'Resume this schedule? It runs again from its next cron time; times missed while paused are skipped.',
  },
  cancel: {
    label: 'Cancel schedule',
    busy: 'Cancelling…',
    confirm: 'Cancel this schedule for good? A run in flight stops at its next step.',
  },
};

function Field({ label, children }) {
  return <div><dt className="text-xs text-slate-400">{label}</dt><dd>{children}</dd></div>;
}

export default function ScheduleDetail() {
  const { scheduleId } = useParams();
  const navigate = useNavigate();
  const state = useApi(() => api.getWorkflowSchedule(scheduleId), [scheduleId]);
  const [pending, setPending] = useState(null);
  const [actionError, setActionError] = useState(null);

  async function change(action) {
    if (!window.confirm(ACTIONS[action].confirm)) return;
    setActionError(null);
    setPending(action);
    try {
      await api.changeWorkflowSchedule(scheduleId, action);
      state.reload();
    } catch (error) {
      setActionError(error.message || `Failed to ${action} schedule.`);
    } finally {
      setPending(null);
    }
  }

  return (
    <div>
      <Breadcrumbs items={[{ label: 'Schedules', to: '/schedules' }, { label: scheduleId }]} />
      <Async state={state}>
        {(schedule) => (
          <>
            <PageHeader
              title="Workflow schedule"
              description={schedule.workflow_id}
              actions={
                <>
                  <Button variant="ghost" onClick={state.reload} disabled={state.loading}>↻ Refresh</Button>
                  {scheduleActions(schedule.status).map((action) => (
                    <Button
                      key={action}
                      variant="secondary"
                      onClick={() => change(action)}
                      disabled={pending !== null}
                    >
                      {pending === action ? ACTIONS[action].busy : ACTIONS[action].label}
                    </Button>
                  ))}
                </>
              }
            />

            {actionError ? (
              <p className="mb-4 rounded-md border border-rose-200 bg-rose-50 p-3 text-sm text-rose-700">{actionError}</p>
            ) : null}

            <Card className="mb-6 p-4">
              <div className="flex flex-wrap items-center gap-2">
                <ScheduleStatusBadge schedule={schedule} />
                <CopyId value={schedule.schedule_id} />
              </div>
              <dl className="mt-4 grid grid-cols-1 gap-3 text-sm sm:grid-cols-2 lg:grid-cols-4">
                <Field label="Workflow"><Mono>{schedule.workflow_id}</Mono></Field>
                <Field label="Cron (UTC)"><Mono>{schedule.cron}</Mono></Field>
                <Field label="Next run">{formatUtc(schedule.next_fire_at)}</Field>
                <Field label="Until">{schedule.until ? formatUtc(schedule.until) : 'no end'}</Field>
                <Field label="Created">{formatUtc(schedule.created_at)}</Field>
                {schedule.ended_at ? <Field label="Ended">{formatUtc(schedule.ended_at)}</Field> : null}
                <Field label="Runs">{schedule.fires}</Field>
                <Field label="Failures in a row">{schedule.failures}</Field>
                <Field label="Attempts per step">{schedule.max_attempts}</Field>
                {schedule.dedup_key ? <Field label="Dedup key">{schedule.dedup_key}</Field> : null}
                {schedule.origin_session_id ? (
                  <Field label="Reports to session"><CopyId value={schedule.origin_session_id} /></Field>
                ) : null}
                {schedule.app_id ? <Field label="App">{schedule.app_id}</Field> : null}
                {schedule.policy_id ? <Field label="Policy">{schedule.policy_id}</Field> : null}
              </dl>
            </Card>

            <div className="mb-6 grid grid-cols-1 gap-4 lg:grid-cols-2">
              <section>
                <h2 className="mb-2 font-display text-sm font-semibold">Workflow input</h2>
                <JsonBlock value={schedule.workflow_input ?? {}} />
              </section>
              <section>
                <h2 className="mb-2 font-display text-sm font-semibold">Last output</h2>
                {schedule.last_output ? (
                  <JsonBlock value={schedule.last_output} />
                ) : <p className="rounded-md border border-dashed border-slate-200 p-4 text-sm text-slate-400">No run has finished yet.</p>}
              </section>
            </div>

            <section>
              <div className="mb-3 flex flex-wrap items-baseline justify-between gap-3">
                <h2 className="font-display text-base font-semibold">Runs</h2>
                {schedule.fires > (schedule.runs?.length || 0) ? (
                  <span className="text-xs text-slate-400">Newest {schedule.runs.length} of {schedule.fires}</span>
                ) : null}
              </div>
              {schedule.runs?.length ? (
                <RunTable
                  runs={schedule.runs}
                  showSchedule={false}
                  onSelect={(run) => navigate(
                    `/workflows/${encodeURIComponent(run.workflow_id)}/runs/${encodeURIComponent(run.run_id)}`,
                  )}
                />
              ) : (
                <p className="rounded-md border border-dashed border-slate-200 p-4 text-sm text-slate-400">
                  No runs yet.
                </p>
              )}
            </section>
          </>
        )}
      </Async>
    </div>
  );
}
