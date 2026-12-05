import { useNavigate, useSearchParams } from 'react-router-dom';

import { PageHeader } from '../components/Page.jsx';
import { Async, Empty } from '../components/State.jsx';
import { Button, Select } from '../components/Form.jsx';
import { FilterBar, FilterField, FilterActions } from '../components/Filters.jsx';
import { ScheduleTable } from '../components/workflows/WorkflowUI.jsx';
import { api } from '../lib/api.js';
import { useApi } from '../lib/useApi.js';
import { SCHEDULE_STATUSES } from '../lib/workflow.js';

const PAGE_SIZE = 50;

export default function Schedules() {
  const navigate = useNavigate();
  const [params, setParams] = useSearchParams();
  const status = params.get('status') || '';
  const offset = Math.max(0, Number.parseInt(params.get('offset') || '0', 10) || 0);

  const state = useApi(
    () => api.listWorkflowSchedules({ status: status || undefined, limit: PAGE_SIZE, offset }),
    [status, offset],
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
      <PageHeader
        title="Workflow schedules"
        description="Each schedule starts a new run of its workflow at the times of a cron expression, read in UTC."
      />

      <FilterBar className="mb-4">
        <FilterField label="Status" width="sm:w-44">
          <Select value={status} onChange={(event) => update({ status: event.target.value })}>
            <option value="">All</option>
            {SCHEDULE_STATUSES.map((value) => (
              <option key={value} value={value}>{value}</option>
            ))}
          </Select>
        </FilterField>
        <FilterActions>
          <Button variant="ghost" onClick={state.reload} disabled={state.loading}>↻ Refresh</Button>
        </FilterActions>
      </FilterBar>

      <Async state={state}>
        {(data) => data.schedules?.length ? (
          <>
            <ScheduleTable
              schedules={data.schedules}
              onSelect={(schedule) => navigate(`/schedules/${encodeURIComponent(schedule.schedule_id)}`)}
            />
            <div className="mt-4 flex items-center justify-between">
              <span className="text-xs text-slate-400">
                Showing {offset + 1}–{offset + data.schedules.length}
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
        ) : <Empty>No schedules match those filters.</Empty>}
      </Async>
    </div>
  );
}
