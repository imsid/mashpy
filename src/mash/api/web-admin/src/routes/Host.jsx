import { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { PageHeader, Card } from '../components/Page.jsx';
import { Async } from '../components/State.jsx';
import { Chip, Mono } from '../components/Chip.jsx';
import { Drawer } from '../components/Drawer.jsx';
import { Button, Field, TextInput, TextArea } from '../components/Form.jsx';
import { api } from '../lib/api.js';
import { useApi } from '../lib/useApi.js';

function randomSession() {
  return `admin-${Math.random().toString(36).slice(2, 8)}`;
}

function MemberRow({ label, items }) {
  return (
    <div className="flex items-start gap-2">
      <span className="w-20 shrink-0 pt-0.5 text-xs font-medium uppercase tracking-wide text-slate-400">
        {label}
      </span>
      <div className="flex flex-wrap gap-1.5">
        {items.length ? (
          items.map((id) => <Chip key={id}>{id}</Chip>)
        ) : (
          <span className="text-xs text-slate-400">none</span>
        )}
      </div>
    </div>
  );
}

function PostEventDrawer({ open, onClose }) {
  const navigate = useNavigate();
  const [message, setMessage] = useState('');
  const [sessionId, setSessionId] = useState(randomSession());
  const [appId, setAppId] = useState('');
  const [policyId, setPolicyId] = useState('');
  const [sending, setSending] = useState(false);
  const [result, setResult] = useState(null);
  const [error, setError] = useState(null);

  const send = async () => {
    setSending(true);
    setError(null);
    setResult(null);
    try {
      const res = await api.postEvent(sessionId.trim(), {
        event_id: crypto.randomUUID(),
        message: message.trim(),
        app_id: appId.trim(),
        policy_id: policyId.trim(),
      });
      setResult(res);
    } catch (err) {
      setError(err);
    } finally {
      setSending(false);
    }
  };

  return (
    <Drawer
      open={open}
      onClose={onClose}
      title="Post event"
      subtitle="Post an event to the host. The companion routes it."
      footer={
        <div className="flex items-center justify-between">
          <span className="text-xs text-rose-600">{error?.message || ''}</span>
          <Button
            variant="primary"
            onClick={send}
            disabled={
              sending || !message.trim() || !sessionId.trim() || !appId.trim() || !policyId.trim()
            }
          >
            {sending ? 'Sending…' : 'Post event'}
          </Button>
        </div>
      }
    >
      <div className="space-y-4">
        <Field label="Session ID">
          <TextInput value={sessionId} onChange={(e) => setSessionId(e.target.value)} />
        </Field>
        <Field label="App ID" hint="The app the request acts for.">
          <TextInput value={appId} onChange={(e) => setAppId(e.target.value)} />
        </Field>
        <Field label="Policy ID" hint="The policy the request runs under.">
          <TextInput value={policyId} onChange={(e) => setPolicyId(e.target.value)} />
        </Field>
        <Field label="Message">
          <TextArea
            rows={4}
            value={message}
            onChange={(e) => setMessage(e.target.value)}
            placeholder="Ask the host something…"
          />
        </Field>
        {result ? (
          <Card className="space-y-2 bg-slate-50 p-3 text-sm">
            <div className="font-medium text-emerald-700">Event {result.status}</div>
            <div className="flex items-center gap-2">
              <span className="text-slate-500">Event</span>
              <Mono>{result.event_id}</Mono>
            </div>
            <div className="flex items-center gap-2">
              <span className="text-slate-500">Request</span>
              <Mono>{result.request_id}</Mono>
            </div>
            <Button
              variant="secondary"
              onClick={() =>
                navigate(
                  `/logs?agent=companion&session=${encodeURIComponent(result.session_id || sessionId)}`,
                )
              }
            >
              View in Logs →
            </Button>
          </Card>
        ) : null}
      </div>
    </Drawer>
  );
}

export default function Host() {
  const state = useApi(() => api.getHost(), []);
  const [posting, setPosting] = useState(false);

  return (
    <div>
      <PageHeader
        title="Host"
        description="The agents and workflows the companion routes each message to. The deploy sets them."
        actions={
          <Button variant="primary" onClick={() => setPosting(true)}>
            Post event
          </Button>
        }
      />
      <Async state={state}>
        {(host) => (
          <Card className="space-y-2 p-4 text-sm">
            <div className="flex items-center gap-2">
              <span className="w-20 shrink-0 text-xs font-medium uppercase tracking-wide text-slate-400">
                Host id
              </span>
              <Mono>{host.host_id}</Mono>
            </div>
            <MemberRow label="Agents" items={(host.agents || []).map((a) => a.agent_id)} />
            <MemberRow label="Workflows" items={host.workflows || []} />
          </Card>
        )}
      </Async>
      <PostEventDrawer open={posting} onClose={() => setPosting(false)} />
    </div>
  );
}
