import { useEffect, useRef, useState } from 'react';

import { Chip, ModelChip } from './Chip.jsx';
import { Drawer } from './Drawer.jsx';
import { Markdown } from './Markdown.jsx';
import { Async, Empty } from './State.jsx';
import { StatGrid, StatTile } from './StatGrid.jsx';
import { Table } from './Table.jsx';
import { api } from '../lib/api.js';
import { useApi } from '../lib/useApi.js';
import { compactNumber, formatTime } from '../lib/format.js';

// A conversation's board: how full it is against the companion's threshold,
// the last summary, the share each author filled and how each entry grew it.
// The board read has the numbers; the entries read has every entry, which the
// growth chart and entry table plot.

const ENTRIES_PAGE = 500;

// Fixed categorical order (validated light: CVD ΔE ≥ 8.9 adjacent). Authors
// keep their slot by their place in by_author; past six they fold into
// "Other". The summary is neutral, not a category.
const AUTHOR_COLORS = ['#3b82f6', '#f59e0b', '#10b981', '#8b5cf6', '#f43f5e', '#06b6d4'];
const SUMMARY_COLOR = '#94a3b8';
const OTHER_COLOR = '#cbd5e1';

async function readAllEntries(sessionId) {
  const entries = [];
  let after = 0;
  for (;;) {
    const { entries: page = [] } = await api.listBoardEntries(sessionId, {
      after,
      limit: ENTRIES_PAGE,
    });
    entries.push(...page);
    if (page.length < ENTRIES_PAGE) return entries;
    after = page[page.length - 1].seq;
  }
}

function percent(share) {
  const value = share * 100;
  return value > 0 && value < 1 ? `${value.toFixed(1)}%` : `${Math.round(value)}%`;
}

// by_author with a color each: six categorical slots, then one "Other" row.
function authorSlices(rows) {
  const authors = rows.filter((r) => r.kind !== 'summary');
  const summary = rows.find((r) => r.kind === 'summary');
  const slices = authors.slice(0, AUTHOR_COLORS.length).map((r, i) => ({
    ...r,
    color: AUTHOR_COLORS[i],
  }));
  const rest = authors.slice(AUTHOR_COLORS.length);
  if (rest.length) {
    slices.push({
      author: `Other (${rest.length})`,
      kind: 'other',
      entries: rest.reduce((n, r) => n + r.entries, 0),
      tokens: rest.reduce((n, r) => n + r.tokens, 0),
      share: rest.reduce((n, r) => n + r.share, 0),
      largest: Math.max(...rest.map((r) => r.largest)),
      color: OTHER_COLOR,
    });
  }
  if (summary) slices.push({ ...summary, author: 'summary', color: SUMMARY_COLOR });
  return slices;
}

// A "decision" chip after an author whose agent answers with a decision
// model. Summaries are the companion's LLM, so they never get one.
function DecisionMark({ models, agentId, kind }) {
  if (kind === 'summary' || models?.[agentId]?.kind !== 'decision') return null;
  return (
    <Chip tone="violet" className="ml-1.5">
      decision
    </Chip>
  );
}

function Swatch({ color }) {
  return <span className="inline-block h-2.5 w-2.5 shrink-0 rounded-sm" style={{ background: color }} />;
}

function ShareBar({ slices }) {
  const [hover, setHover] = useState(null);
  return (
    <div className="space-y-2">
      <div className="flex h-3 w-full gap-[2px] overflow-hidden rounded">
        {slices.map((s) => (
          <div
            key={s.author}
            className="h-full first:rounded-l last:rounded-r"
            style={{ width: `${Math.max(s.share * 100, 0.5)}%`, background: s.color }}
            onMouseEnter={() => setHover(s)}
            onMouseLeave={() => setHover(null)}
            title={`${s.author} · ${compactNumber(s.tokens)} tokens · ${percent(s.share)}`}
          />
        ))}
      </div>
      <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-slate-600">
        {slices.map((s) => (
          <span
            key={s.author}
            className={`flex items-center gap-1.5 ${hover && hover.author !== s.author ? 'opacity-50' : ''}`}
          >
            <Swatch color={s.color} />
            {s.author} {percent(s.share)}
          </span>
        ))}
      </div>
    </div>
  );
}

const authorColumns = (models) => [
  {
    key: 'author',
    header: 'Author',
    primary: true,
    render: (r) => (
      <span className="flex items-center gap-2">
        <Swatch color={r.color} />
        {r.author}
        <DecisionMark models={models} agentId={r.author} kind={r.kind} />
      </span>
    ),
  },
  { key: 'kind', header: 'Kind' },
  { key: 'entries', header: 'Entries', align: 'right' },
  { key: 'tokens', header: 'Tokens', align: 'right', render: (r) => compactNumber(r.tokens) },
  { key: 'share', header: 'Share', align: 'right', render: (r) => percent(r.share) },
  { key: 'largest', header: 'Largest', align: 'right', render: (r) => compactNumber(r.largest) },
];

function useWidth() {
  const ref = useRef(null);
  const [width, setWidth] = useState(0);
  useEffect(() => {
    const node = ref.current;
    if (!node) return undefined;
    const observer = new ResizeObserver((items) => {
      const next = items[0]?.contentRect?.width;
      if (next) setWidth(next);
    });
    observer.observe(node);
    setWidth(node.getBoundingClientRect().width);
    return () => observer.disconnect();
  }, []);
  return [ref, width];
}

// board_tokens by entry number: a 2px line that drops at each summary, the
// threshold as a dashed rule, a crosshair and tooltip on hover.
function GrowthChart({ entries, threshold }) {
  const [ref, width] = useWidth();
  const [hover, setHover] = useState(null);
  const height = 180;
  const pad = { top: 12, right: 12, bottom: 22, left: 44 };

  if (!entries.length) return null;
  const top = Math.max(threshold || 0, ...entries.map((e) => e.board_tokens)) || 1;
  const plotW = Math.max(1, width - pad.left - pad.right);
  const plotH = height - pad.top - pad.bottom;
  const x = (i) => pad.left + (entries.length === 1 ? plotW / 2 : (i / (entries.length - 1)) * plotW);
  const y = (v) => pad.top + plotH - (v / top) * plotH;
  const path = entries.map((e, i) => `${i ? 'L' : 'M'}${x(i)},${y(e.board_tokens)}`).join(' ');
  const ticks = [0, top / 2, top];
  const step = entries.length > 1 ? plotW / (entries.length - 1) : plotW;

  const onMove = (event) => {
    const box = event.currentTarget.getBoundingClientRect();
    const px = event.clientX - box.left;
    const i = Math.round(((px - pad.left) / plotW) * (entries.length - 1));
    setHover(Math.min(entries.length - 1, Math.max(0, i)));
  };
  const h = hover == null ? null : entries[hover];

  return (
    <div ref={ref} className="relative">
      {width ? (
        <svg
          width={width}
          height={height}
          onMouseMove={onMove}
          onMouseLeave={() => setHover(null)}
          role="img"
          aria-label="Board size by entry"
        >
          {ticks.map((t) => (
            <g key={t}>
              <line x1={pad.left} x2={width - pad.right} y1={y(t)} y2={y(t)} className="stroke-slate-100" />
              <text x={pad.left - 6} y={y(t) + 3} textAnchor="end" className="fill-slate-400 text-[10px]">
                {compactNumber(Math.round(t))}
              </text>
            </g>
          ))}
          {threshold > 0 ? (
            <g>
              <line
                x1={pad.left}
                x2={width - pad.right}
                y1={y(threshold)}
                y2={y(threshold)}
                className="stroke-slate-400"
                strokeDasharray="4 3"
              />
              <text x={pad.left + 4} y={y(threshold) - 4} className="fill-slate-500 text-[10px]">
                threshold {compactNumber(threshold)}
              </text>
            </g>
          ) : null}
          <path d={path} fill="none" stroke="#3b82f6" strokeWidth={2} strokeLinejoin="round" />
          {entries.map((e, i) =>
            e.kind === 'summary' ? (
              <circle key={e.seq} cx={x(i)} cy={y(e.board_tokens)} r={4} fill={SUMMARY_COLOR} stroke="white" strokeWidth={2} />
            ) : null,
          )}
          <text x={pad.left} y={height - 6} className="fill-slate-400 text-[10px]">
            entry {entries[0].seq}
          </text>
          <text x={width - pad.right} y={height - 6} textAnchor="end" className="fill-slate-400 text-[10px]">
            entry {entries[entries.length - 1].seq}
          </text>
          {h ? (
            <g>
              <line x1={x(hover)} x2={x(hover)} y1={pad.top} y2={pad.top + plotH} className="stroke-slate-300" />
              <circle cx={x(hover)} cy={y(h.board_tokens)} r={4} fill="#3b82f6" stroke="white" strokeWidth={2} />
            </g>
          ) : null}
          <rect x={pad.left - step / 2} y={0} width={plotW + step} height={height} fill="transparent" />
        </svg>
      ) : (
        <div style={{ height }} />
      )}
      {h ? (
        <div
          className="pointer-events-none absolute top-0 z-10 rounded-md border border-slate-200 bg-white px-2.5 py-1.5 text-xs shadow-sm"
          style={{ left: Math.min(Math.max(x(hover) + 8, 0), Math.max(0, width - 180)) }}
        >
          <div className="font-medium text-slate-900">
            Entry {h.seq} · {h.author}
          </div>
          <div className="text-slate-500">
            {h.kind === 'summary' ? 'summary' : `+${compactNumber(h.tokens)}`} · board{' '}
            {compactNumber(h.board_tokens)}
          </div>
        </div>
      ) : null}
    </div>
  );
}

function entryColumns(inContextFrom, models) {
  const dim = (r, node) => (r.seq < inContextFrom ? <span className="text-slate-400">{node}</span> : node);
  return [
    { key: 'seq', header: '#', primary: true, render: (r) => dim(r, r.seq) },
    {
      key: 'author',
      header: 'Author',
      render: (r) => (
        <span className="inline-flex items-center">
          {dim(r, r.author)}
          <DecisionMark models={models} agentId={r.agent_id} kind={r.kind} />
        </span>
      ),
    },
    { key: 'kind', header: 'Kind', render: (r) => dim(r, r.kind) },
    { key: 'created_at', header: 'Written', hideOnMobile: true, render: (r) => dim(r, formatTime(r.created_at)) },
    { key: 'tokens', header: 'Added', align: 'right', render: (r) => dim(r, compactNumber(r.tokens)) },
    { key: 'board_tokens', header: 'Total', align: 'right', render: (r) => dim(r, compactNumber(r.board_tokens)) },
  ];
}

function EntryDrawer({ entry, models, onClose }) {
  if (!entry) return null;
  const model = entry.kind === 'summary' ? null : models?.[entry.agent_id];
  const covers = entry.covers?.length === 2 ? `covers entries ${entry.covers[0]}–${entry.covers[1]}` : null;
  return (
    <Drawer
      open
      onClose={onClose}
      title={`Entry ${entry.seq} · ${entry.author}`}
      subtitle={[entry.kind, `added ${compactNumber(entry.tokens)}`, `board ${compactNumber(entry.board_tokens)}`, covers, entry.reason]
        .filter(Boolean)
        .join(' · ')}
    >
      <div className="space-y-4">
        {model ? <ModelChip kind={model.kind} name={model.name} /> : null}
        {entry.kind !== 'summary' && entry.user_message ? (
          <section>
            <h3 className="mb-1 text-xs font-medium uppercase tracking-wide text-slate-400">User</h3>
            <Markdown>{entry.user_message}</Markdown>
          </section>
        ) : null}
        {entry.kind === 'failed' ? (
          <p className="text-sm text-rose-600">{entry.error?.error || entry.error?.error_code || 'failed'}</p>
        ) : null}
        {entry.kind === 'cancelled' ? (
          <p className="text-sm text-slate-500">Cancelled before a reply</p>
        ) : null}
        {entry.agent_response ? (
          <section>
            <h3 className="mb-1 text-xs font-medium uppercase tracking-wide text-slate-400">
              {entry.kind === 'summary' ? 'Summary' : entry.agent_id}
            </h3>
            <Markdown>{entry.agent_response}</Markdown>
          </section>
        ) : null}
      </div>
    </Drawer>
  );
}

function headroomValue(board) {
  if (!board.threshold) return { value: 'off', hint: 'compaction is off' };
  if (board.headroom >= 0) {
    return { value: compactNumber(board.headroom), hint: 'tokens before the next summary' };
  }
  return { value: `over ${compactNumber(-board.headroom)}`, hint: 'the summary runs after this turn' };
}

export function BoardView({ sessionId, refreshKey = 0 }) {
  const boardState = useApi(() => api.getBoard(sessionId), [sessionId, refreshKey]);
  const entriesState = useApi(() => readAllEntries(sessionId), [sessionId, refreshKey]);
  // Each agent's model kind and name, to mark entries a decision model wrote.
  // Best-effort: without it the board shows no marks.
  const agentsState = useApi(
    () =>
      api
        .listAgents()
        .then(({ agents = [] }) => Object.fromEntries(agents.map((a) => [a.agent_id, a.model])))
        .catch(() => ({})),
    [],
  );
  const models = agentsState.data || {};
  const [open, setOpen] = useState(null);

  return (
    <Async state={boardState}>
      {(board) => {
        if (!board.last_seq) return <Empty>No board entries in this session.</Empty>;
        const summary = board.last_summary;
        const headroom = headroomValue(board);
        const slices = authorSlices(board.by_author || []);
        const inContextFrom = summary ? summary.seq : 1;
        return (
          <div className="space-y-4 py-2">
            <StatGrid columns={4}>
              <StatTile
                label="Board"
                value={
                  board.threshold
                    ? `${compactNumber(board.board_tokens)} / ${compactNumber(board.threshold)}`
                    : compactNumber(board.board_tokens)
                }
                hint="tokens since the last summary / the companion's threshold"
              />
              <StatTile label="Headroom" value={headroom.value} hint={headroom.hint} />
              <StatTile
                label="Last summary"
                value={
                  summary
                    ? `entry ${summary.seq}${summary.covers?.length === 2 ? ` · ${summary.covers[0]}–${summary.covers[1]}` : ''} · ${summary.reason}`
                    : 'none yet'
                }
                hint={summary ? `${formatTime(summary.created_at)} · ${compactNumber(summary.tokens)} tokens` : undefined}
              />
              <StatTile label="Entries since summary" value={board.entries_since_summary} />
            </StatGrid>

            {slices.length ? (
              <section className="space-y-2">
                <h3 className="text-xs font-medium uppercase tracking-wide text-slate-400">Share by author</h3>
                <ShareBar slices={slices} />
                <Table columns={authorColumns(models)} rows={slices} getRowKey={(r) => r.author} />
              </section>
            ) : null}

            <Async state={entriesState}>
              {(entries) => (
                <>
                  <section className="space-y-2">
                    <h3 className="text-xs font-medium uppercase tracking-wide text-slate-400">Growth</h3>
                    <GrowthChart entries={entries} threshold={board.threshold} />
                  </section>
                  <section className="space-y-2">
                    <h3 className="text-xs font-medium uppercase tracking-wide text-slate-400">
                      Entries
                      {summary ? (
                        <span className="ml-2 normal-case tracking-normal text-slate-400">
                          dimmed: summarized into entry {summary.seq}
                        </span>
                      ) : null}
                    </h3>
                    <Table
                      columns={entryColumns(inContextFrom, models)}
                      rows={[...entries].reverse()}
                      getRowKey={(r) => r.seq}
                      activeKey={open?.seq}
                      onRowClick={setOpen}
                    />
                  </section>
                  <EntryDrawer entry={open} models={models} onClose={() => setOpen(null)} />
                </>
              )}
            </Async>
          </div>
        );
      }}
    </Async>
  );
}
