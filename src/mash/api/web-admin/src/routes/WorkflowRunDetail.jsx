import { useEffect, useMemo, useState } from 'react';
import { Link, useNavigate, useParams } from 'react-router-dom';

import { PageHeader, Card } from '../components/Page.jsx';
import { Async } from '../components/State.jsx';
import { Button } from '../components/Form.jsx';
import { Chip } from '../components/Chip.jsx';
import { CopyId } from '../components/CopyId.jsx';
import { JsonBlock } from '../components/Json.jsx';
import { RunWorkflowDrawer } from '../components/workflows/RunWorkflowDrawer.jsx';
import { StepDetailDrawer } from '../components/workflows/StepDetailDrawer.jsx';
import {
  Breadcrumbs,
  Pipeline,
  StatusBadge,
} from '../components/workflows/WorkflowUI.jsx';
import { api } from '../lib/api.js';
import { useApi } from '../lib/useApi.js';
import { formatTime } from '../lib/format.js';
import {
  durationSeconds,
  mergeWorkflowSteps,
  TERMINAL_RUN_STATUSES,
} from '../lib/workflow.js';

function Duration({ run }) {
  const seconds = durationSeconds(run.started_at, run.finished_at);
  if (seconds === null) return <span>—</span>;
  return <span>{seconds < 1 ? `${Math.round(seconds * 1000)}ms` : `${seconds.toFixed(seconds < 10 ? 1 : 0)}s`}</span>;
}

function Field({ label, children }) {
  return <div><dt className="text-xs text-slate-400">{label}</dt><dd>{children}</dd></div>;
}

export default function WorkflowRunDetail() {
  const { workflowId, runId } = useParams();
  const navigate = useNavigate();
  // The registered workflow, for its name and "Run again"; a composed run has none.
  const registeredState = useApi(
    () => api.getWorkflow(workflowId).catch((error) => {
      if (error.status === 404) return null;
      throw error;
    }),
    [workflowId],
  );
  const runState = useApi(() => api.getWorkflowRun(workflowId, runId), [workflowId, runId]);
  const eventsState = useApi(() => api.listWorkflowStepEvents(workflowId, runId), [workflowId, runId]);
  const [selectedStepId, setSelectedStepId] = useState(null);
  const [runAgainOpen, setRunAgainOpen] = useState(false);
  const [connection, setConnection] = useState('idle');
  const [actionError, setActionError] = useState(null);
  const [resuming, setResuming] = useState(false);
  const [resumePending, setResumePending] = useState(false);
  const [cancelling, setCancelling] = useState(false);

  const terminal = TERMINAL_RUN_STATUSES.has(runState.data?.status);
  const shouldWatch = Boolean(runState.data) && (!terminal || resumePending);

  useEffect(() => {
    if (!shouldWatch) {
      setConnection(terminal ? 'complete' : 'idle');
      return undefined;
    }
    setConnection('connecting');
    return api.subscribeWorkflowRun(workflowId, runId, {
      onOpen: () => setConnection('live'),
      onError: () => setConnection('reconnecting'),
      onEvent: ({ event, data }) => {
        runState.reload();
        eventsState.reload();
        if (!resumePending && (event === 'workflow.completed' ||
          (event === 'workflow.error' && TERMINAL_RUN_STATUSES.has(data.status)))) {
          setConnection('complete');
        } else if (event === 'workflow.error') {
          setConnection('reconnecting');
        }
      },
    });
  }, [workflowId, runId, runState.data?.status, shouldWatch, terminal, resumePending]);

  useEffect(() => {
    if (connection !== 'reconnecting' || !shouldWatch) return undefined;
    const timer = window.setInterval(() => {
      runState.reload();
      eventsState.reload();
    }, 2000);
    return () => window.clearInterval(timer);
  }, [connection, shouldWatch, runState.reload, eventsState.reload]);

  useEffect(() => {
    if (resumePending && runState.data?.status !== 'failed') setResumePending(false);
  }, [resumePending, runState.data?.status]);

  const runSteps = runState.data?.steps || [];
  const mergedSteps = useMemo(
    () => mergeWorkflowSteps(runState.data?.definition?.steps, runSteps),
    [runState.data?.definition?.steps, runSteps],
  );
  const selectedStep = mergedSteps.find((step) => step.step_id === selectedStepId) || null;
  const selectedEvents = (eventsState.data?.events || []).filter(
    (event) => event.step_id === selectedStepId,
  );

  async function resumeRun() {
    if (!window.confirm('Resume this run under the same run ID from its failed step?')) return;
    setActionError(null);
    setResuming(true);
    try {
      await api.resumeWorkflowRun(workflowId, runId);
      setResumePending(true);
      setConnection('reconnecting');
      runState.reload();
      eventsState.reload();
    } catch (error) {
      setActionError(error.message || 'Failed to resume run.');
    } finally {
      setResuming(false);
    }
  }

  async function cancelRun() {
    if (!window.confirm('Cancel this run? A running run stops at its next step.')) return;
    setActionError(null);
    setCancelling(true);
    try {
      await api.cancelWorkflowRun(workflowId, runId);
      runState.reload();
      eventsState.reload();
    } catch (error) {
      setActionError(error.message || 'Failed to cancel run.');
    } finally {
      setCancelling(false);
    }
  }

  return (
    <div>
      <Async state={registeredState}>
        {(registered) => (
          <Breadcrumbs items={registered ? [
            { label: 'Workflows', to: '/workflows' },
            { label: workflowId, to: `/workflows/${encodeURIComponent(workflowId)}` },
            { label: 'Runs', to: `/workflows/${encodeURIComponent(workflowId)}/runs` },
            { label: runId },
          ] : [
            { label: 'Runs', to: '/runs' },
            { label: workflowId },
            { label: runId },
          ]} />
        )}
      </Async>
      <Async state={runState}>
        {(run) => (
          <>
            <PageHeader
              title="Workflow run"
              description={registeredState.data?.metadata?.display_name || workflowId}
              actions={
                <>
                  {!terminal ? (
                    <Button variant="secondary" onClick={cancelRun} disabled={cancelling}>
                      {cancelling ? 'Cancelling…' : 'Cancel run'}
                    </Button>
                  ) : null}
                  {!run.schedule_id && (run.status === 'failed' || run.status === 'cancelled') ? (
                    <Button variant="secondary" onClick={resumeRun} disabled={resuming}>
                      {resuming ? 'Resuming…' : 'Resume run'}
                    </Button>
                  ) : null}
                  {terminal && registeredState.data ? (
                    <Button variant="primary" onClick={() => setRunAgainOpen(true)}>Run again</Button>
                  ) : null}
                </>
              }
            />

            {actionError ? (
              <p className="mb-4 rounded-md border border-rose-200 bg-rose-50 p-3 text-sm text-rose-700">{actionError}</p>
            ) : null}

            <Card className="mb-6 p-4">
              <div className="flex flex-wrap items-center gap-2">
                <StatusBadge status={run.status} />
                <CopyId value={run.run_id} />
                {!terminal ? (
                  <Chip tone={connection === 'live' ? 'emerald' : 'amber'}>{connection}</Chip>
                ) : null}
              </div>
              <dl className="mt-4 grid grid-cols-1 gap-3 text-sm sm:grid-cols-2 lg:grid-cols-4">
                <Field label="Created">{formatTime(run.created_at)}</Field>
                <Field label="Started">{formatTime(run.started_at)}</Field>
                <Field label="Finished">{formatTime(run.finished_at)}</Field>
                <Field label="Duration"><Duration run={run} /></Field>
                <Field label="Schedule">
                  {run.schedule_id ? (
                    <Link
                      to={`/schedules/${encodeURIComponent(run.schedule_id)}`}
                      className="break-all font-mono text-xs text-indigo-600 hover:underline"
                    >
                      {run.schedule_id}
                    </Link>
                  ) : 'once'}
                </Field>
                <Field label="Attempts per step">{run.max_attempts}</Field>
                {run.dedup_key ? <Field label="Dedup key">{run.dedup_key}</Field> : null}
                {run.origin_session_id ? (
                  <Field label="Reports to session"><CopyId value={run.origin_session_id} /></Field>
                ) : null}
              </dl>
            </Card>

            {run.error ? (
              <section className="mb-6 rounded-md border border-rose-200 bg-rose-50 p-4">
                <h2 className="text-xs font-medium uppercase tracking-wide text-rose-500">Workflow error</h2>
                <p className="mt-1 whitespace-pre-wrap text-sm text-rose-700">{run.error}</p>
              </section>
            ) : null}

            <div className="mb-6 grid grid-cols-1 gap-4 lg:grid-cols-2">
              <section>
                <h2 className="mb-2 font-display text-sm font-semibold">Workflow input</h2>
                {run.workflow_input !== null && run.workflow_input !== undefined ? (
                  <JsonBlock value={run.workflow_input} />
                ) : <p className="rounded-md border border-dashed border-slate-200 p-4 text-sm text-slate-400">Waiting for the run store record.</p>}
              </section>
              <section>
                <h2 className="mb-2 font-display text-sm font-semibold">
                  {terminal ? 'Result' : 'Output'}
                </h2>
                {run.result !== null && run.result !== undefined ? (
                  <JsonBlock value={run.result} />
                ) : <p className="rounded-md border border-dashed border-slate-200 p-4 text-sm text-slate-400">No output recorded.</p>}
              </section>
            </div>

            <section>
              <div className="mb-3 flex flex-wrap items-center justify-between gap-3">
                <h2 className="font-display text-base font-semibold">Steps</h2>
              </div>
              {run.definition ? (
                <Pipeline
                  definition={run.definition}
                  steps={mergedSteps}
                  onStepClick={(step) => setSelectedStepId(step.step_id)}
                />
              ) : (
                <p className="rounded-md border border-dashed border-slate-200 p-4 text-sm text-slate-400">
                  This run has no stored definition.
                </p>
              )}
            </section>

            <StepDetailDrawer
              step={selectedStep}
              events={selectedEvents}
              workflowId={workflowId}
              sessionId={run.agent_session_id}
              onClose={() => setSelectedStepId(null)}
            />
            {registeredState.data ? (
              <RunWorkflowDrawer
                definition={registeredState.data}
                open={runAgainOpen}
                initialInput={run.workflow_input}
                onClose={() => setRunAgainOpen(false)}
                onStarted={(newRun) => {
                  navigate(
                    `/workflows/${encodeURIComponent(workflowId)}/runs/${encodeURIComponent(newRun.run_id)}`,
                  );
                }}
              />
            ) : null}
          </>
        )}
      </Async>
    </div>
  );
}
