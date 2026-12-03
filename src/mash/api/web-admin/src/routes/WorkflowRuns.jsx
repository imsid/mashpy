import { useNavigate, useParams, useSearchParams } from 'react-router-dom';

import { PageHeader } from '../components/Page.jsx';
import { Async, Empty } from '../components/State.jsx';
import { Button, Select, TextInput } from '../components/Form.jsx';
import { FilterBar, FilterField, FilterActions } from '../components/Filters.jsx';
import { Breadcrumbs, RunTable } from '../components/workflows/WorkflowUI.jsx';
import { api } from '../lib/api.js';
import { useApi } from '../lib/useApi.js';
import { RUN_STATUSES } from '../lib/workflow.js';

const PAGE_SIZE = 50;

export default function WorkflowRuns() {
  const { workflowId } = useParams();
  const navigate = useNavigate();
  const [params, setParams] = useSearchParams();
  const status = params.get('status') || '';
  const startTime = params.get('start') || '';
  const endTime = params.get('end') || '';
  const sortDesc = params.get('sort') !== 'oldest';
  const offset = Math.max(0, Number.parseInt(params.get('offset') || '0', 10) || 0);

  const state = useApi(
    () => {
      const filters = {
        status: status || undefined,
        start_time: startTime || undefined,
        end_time: endTime || undefined,
        limit: PAGE_SIZE,
        offset,
        sort_desc: sortDesc,
      };
      // Without a workflow: every workflow's runs, composed ones included.
      return workflowId ? api.listWorkflowRuns(workflowId, filters) : api.listAllWorkflowRuns(filters);
    },
    [workflowId, status, startTime, endTime, offset, sortDesc],
  );

  function update(next) {
    const merged = new URLSearchParams(params);
    for (const [key, value] of Object.entries(next)) {
      if (value !== undefined && value !== null && value !== '') merged.set(key, String(value));
      else merged.delete(key);
    }
    if (!('offset' in next)) merged.delete('offset');
    setParams(merged, { replace: true });
  }

  return (
    <div>
      {workflowId ? (
        <Breadcrumbs items={[
          { label: 'Workflows', to: '/workflows' },
          { label: workflowId, to: `/workflows/${encodeURIComponent(workflowId)}` },
          { label: 'Runs' },
        ]} />
      ) : null}
      <PageHeader
        title="Workflow runs"
        description={workflowId
          ? `Stored runs for ${workflowId}.`
          : 'Stored runs of every workflow, composed ones included.'}
      />

      <FilterBar className="mb-4">
        <FilterField label="Status" width="sm:w-44">
          <Select value={status} onChange={(event) => update({ status: event.target.value })}>
            <option value="">All</option>
            {RUN_STATUSES.map((value) => (
              <option key={value} value={value}>{value}</option>
            ))}
          </Select>
        </FilterField>
        <FilterField label="Created after">
          <TextInput type="datetime-local" value={startTime} onChange={(event) => update({ start: event.target.value })} />
        </FilterField>
        <FilterField label="Created before">
          <TextInput type="datetime-local" value={endTime} onChange={(event) => update({ end: event.target.value })} />
        </FilterField>
        <FilterField label="Order" width="sm:w-40">
          <Select value={sortDesc ? 'newest' : 'oldest'} onChange={(event) => update({ sort: event.target.value })}>
            <option value="newest">Newest first</option>
            <option value="oldest">Oldest first</option>
          </Select>
        </FilterField>
        <FilterActions>
          <Button variant="ghost" onClick={state.reload} disabled={state.loading}>↻ Refresh</Button>
        </FilterActions>
      </FilterBar>

      <Async state={state}>
        {(data) => data.runs?.length ? (
          <>
            <RunTable
              runs={data.runs}
              showWorkflow={!workflowId}
              onSelect={(run) => navigate(
                `/workflows/${encodeURIComponent(run.workflow_id)}/runs/${encodeURIComponent(run.run_id)}`,
              )}
            />
            <div className="mt-4 flex items-center justify-between">
              <span className="text-xs text-slate-400">
                Showing {offset + 1}–{offset + data.runs.length}
              </span>
              <div className="flex gap-2">
                <Button
                  variant="secondary"
                  disabled={offset === 0}
                  onClick={() => update({ offset: Math.max(0, offset - PAGE_SIZE) })}
                >
                  Previous
                </Button>
                <Button
                  variant="secondary"
                  disabled={!data.has_more}
                  onClick={() => update({ offset: offset + PAGE_SIZE })}
                >
                  Next
                </Button>
              </div>
            </div>
          </>
        ) : <Empty>No runs match those filters.</Empty>}
      </Async>
    </div>
  );
}
