import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { ApiError, askQuestion, compareArms, fetchStatus } from './api';
import { AnswerCard } from './components/AnswerCard';
import { formatMs, formatNumber } from './format';
import type { ArmOption, AskResponse, CompareResponse, ModelOption, StatusResponse } from './types';

const FALLBACK_BANNER =
  'Research PoC only - not investment advice. Local single-user UI. The managed harness/gateway path is public-corpus only and does not enforce per-user ACLs; ACLs are demonstrated with direct identity-enhanced sessions.';

const FALLBACK_ARMS: ArmOption[] = [
  { key: 'context', label: 'Context On (C)', default: true },
  { key: 'kb', label: 'Vector KB only (B)' },
  { key: 'model', label: 'Model only (A)' },
];

const FALLBACK_MODELS: ModelOption[] = [
  { id: 'global.amazon.ergo-1.0', default: true },
  { id: 'us.amazon.ergo-1.0' },
];

type ResultState =
  | { kind: 'ask'; response: AskResponse }
  | { kind: 'compare'; response: CompareResponse }
  | null;

function errorMessage(err: unknown): string {
  if (err instanceof ApiError) {
    return err.message;
  }
  if (err instanceof Error) {
    return err.message;
  }
  return 'Unexpected error';
}

export default function App() {
  const [status, setStatus] = useState<StatusResponse | null>(null);
  const [statusError, setStatusError] = useState<string | null>(null);
  const [statusLoading, setStatusLoading] = useState(true);
  const [question, setQuestion] = useState('');
  const [arm, setArm] = useState('context');
  const [modelChoice, setModelChoice] = useState('global.amazon.ergo-1.0');
  const [customModel, setCustomModel] = useState('');
  const [loadingKind, setLoadingKind] = useState<'ask' | 'compare' | null>(null);
  const [elapsed, setElapsed] = useState(0);
  const [result, setResult] = useState<ResultState>(null);
  const [error, setError] = useState<string | null>(null);
  const [cancelled, setCancelled] = useState(false);

  const abortRef = useRef<AbortController | null>(null);
  const seqRef = useRef(0);
  const timerRef = useRef<number | null>(null);
  const initializedRef = useRef(false);
  const statusAbortRef = useRef<AbortController | null>(null);

  const loadStatus = useCallback(async () => {
    statusAbortRef.current?.abort();
    const controller = new AbortController();
    statusAbortRef.current = controller;
    setStatusLoading(true);
    setStatusError(null);
    try {
      const data = await fetchStatus(controller.signal);
      setStatus(data);
      if (!initializedRef.current) {
        initializedRef.current = true;
        setArm(data.default_arm || 'context');
        setModelChoice(data.default_model || 'global.amazon.ergo-1.0');
      }
    } catch (err) {
      if (err instanceof DOMException && err.name === 'AbortError') {
        return;
      }
      setStatusError(errorMessage(err));
    } finally {
      if (!controller.signal.aborted) {
        setStatusLoading(false);
      }
    }
  }, []);

  useEffect(() => {
    void loadStatus();
    return () => {
      statusAbortRef.current?.abort();
      abortRef.current?.abort();
      if (timerRef.current !== null) {
        window.clearInterval(timerRef.current);
      }
    };
  }, [loadStatus]);

  const arms = useMemo<ArmOption[]>(() => {
    if (status?.arms && status.arms.length > 0) {
      return status.arms;
    }
    return FALLBACK_ARMS;
  }, [status]);

  const modelOptions = useMemo<ModelOption[]>(() => {
    if (status?.models && status.models.length > 0) {
      return status.models;
    }
    return FALLBACK_MODELS;
  }, [status]);

  const demoQuestions = status?.demo_questions || [];
  const effectiveModel = modelChoice === '__custom__' ? customModel.trim() : modelChoice.trim();
  const stackUnavailable = Boolean(status && !status.deployed);
  const busy = loadingKind !== null;

  const startTimer = () => {
    const started = Date.now();
    setElapsed(0);
    if (timerRef.current !== null) {
      window.clearInterval(timerRef.current);
    }
    timerRef.current = window.setInterval(() => {
      setElapsed(Math.floor((Date.now() - started) / 1000));
    }, 250);
  };

  const stopTimer = () => {
    if (timerRef.current !== null) {
      window.clearInterval(timerRef.current);
      timerRef.current = null;
    }
    setElapsed(0);
  };

  const cancelRequest = () => {
    seqRef.current += 1;
    abortRef.current?.abort();
    abortRef.current = null;
    setLoadingKind(null);
    stopTimer();
    setCancelled(true);
  };

  const runAsk = async () => {
    const q = question.trim();
    if (!q) {
      setError('Enter a question first.');
      return;
    }
    if (stackUnavailable) {
      setError('The harness stack is not deployed according to local artifacts. Run `make up` (with approval) first.');
      return;
    }
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    const seq = ++seqRef.current;
    setLoadingKind('ask');
    setError(null);
    setCancelled(false);
    setResult(null);
    startTimer();
    try {
      const response = await askQuestion(
        { question: q, arm, model: effectiveModel || undefined },
        controller.signal,
      );
      if (seq !== seqRef.current) {
        return;
      }
      setResult({ kind: 'ask', response });
    } catch (err) {
      if (err instanceof DOMException && err.name === 'AbortError') {
        return;
      }
      if (seq !== seqRef.current) {
        return;
      }
      setError(errorMessage(err));
    } finally {
      if (seq === seqRef.current) {
        setLoadingKind(null);
        stopTimer();
      }
    }
  };

  const runCompare = async () => {
    const q = question.trim();
    if (!q) {
      setError('Enter a question first.');
      return;
    }
    if (stackUnavailable) {
      setError('The harness stack is not deployed according to local artifacts. Run `make up` (with approval) first.');
      return;
    }
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    const seq = ++seqRef.current;
    setLoadingKind('compare');
    setError(null);
    setCancelled(false);
    setResult(null);
    startTimer();
    try {
      const response = await compareArms(
        { question: q, arms: arms.map((a) => a.key), model: effectiveModel || undefined },
        controller.signal,
      );
      if (seq !== seqRef.current) {
        return;
      }
      setResult({ kind: 'compare', response });
    } catch (err) {
      if (err instanceof DOMException && err.name === 'AbortError') {
        return;
      }
      if (seq !== seqRef.current) {
        return;
      }
      setError(errorMessage(err));
    } finally {
      if (seq === seqRef.current) {
        setLoadingKind(null);
        stopTimer();
      }
    }
  };

  const loadingLabel =
    loadingKind === 'compare'
      ? `Comparing ${arms.length} arms - each arm is a paid harness invocation`
      : `Asking ${arms.find((a) => a.key === arm)?.label || arm}`;

  return (
    <div className="app-shell">
      <header className="app-header">
        <div className="header-title">
          <span className="eyebrow">Amazon Corporate Intelligence Assistant</span>
          <h1>Frozen-snapshot research assistant</h1>
          <p className="subtitle">
            Compare model-only, vector KB-only and Context On answers over the Amazon.com, Inc. snapshot.
          </p>
        </div>
        <div className="status-cluster" aria-label="Environment status">
          {status && (
            <>
              <span className="chip">snapshot: {status.snapshot_id}</span>
              <span className="chip">as of: {status.as_of_date}</span>
              <span className="chip">default model: {status.default_model}</span>
              <span className={`chip ${status.deployed ? 'chip-ok' : 'chip-warn'}`}>
                {status.deployed ? 'stack deployed' : 'not deployed'}
              </span>
              {status.hosted && <span className="chip chip-warn">hosted demo</span>}
            </>
          )}
          {statusLoading && <span className="chip">loading status...</span>}
        </div>
      </header>

      <div className="banner" role="note" data-testid="app-banner">
        <strong>Research PoC only - not investment advice.</strong> {status?.banner || FALLBACK_BANNER}
      </div>

      {statusError && (
        <div className="notice notice-error" role="alert" data-testid="status-error">
          <strong>Could not load backend status.</strong> {statusError}{' '}
          <button type="button" className="link-button" onClick={() => void loadStatus()}>
            Retry
          </button>
        </div>
      )}

      {stackUnavailable && (
        <div className="notice notice-warn" data-testid="deployed-warning">
          The AgentCore harness stack is not deployed according to local artifacts. Ask/Compare are disabled until
          you run <code>make up</code> (with explicit approval).
        </div>
      )}

      <main className="main-grid">
        <section className="panel composer" aria-label="Ask a question">
          <label htmlFor="question-input" className="field-label">
            Question
          </label>
          <textarea
            id="question-input"
            data-testid="question-input"
            value={question}
            onChange={(e) => setQuestion(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) {
                e.preventDefault();
                void runAsk();
              }
            }}
            placeholder="Ask about Amazon's reported financials, filings, segments, events or management commentary..."
            rows={4}
            maxLength={status?.max_question_chars || 2000}
            disabled={busy}
          />
          <div className="field-hint">
            Ctrl/Cmd + Enter asks. Max {status?.max_question_chars || 2000} characters. Each ask invokes one deployed
            harness with a fresh session (paid AWS call).
          </div>

          {demoQuestions.length > 0 && (
            <div className="demo-questions">
              <div className="field-label">Demo questions</div>
              <div className="demo-list">
                {demoQuestions.map((dq) => (
                  <button
                    type="button"
                    key={dq.id}
                    className="demo-button"
                    data-testid={`demo-question-${dq.id}`}
                    disabled={busy}
                    onClick={() => setQuestion(dq.question)}
                    title={dq.question}
                  >
                    <span className="demo-id">{dq.id}</span>
                    <span className="demo-category">{dq.category}</span>
                    <span className="demo-text">{dq.question}</span>
                  </button>
                ))}
              </div>
            </div>
          )}

          <div className="controls">
            <div className="control-group">
              <span className="field-label" id="arm-label">
                Arm
              </span>
              <div className="segmented" role="radiogroup" aria-labelledby="arm-label">
                {arms.map((a) => (
                  <button
                    type="button"
                    key={a.key}
                    role="radio"
                    aria-checked={arm === a.key}
                    className={`segment ${arm === a.key ? 'segment-active' : ''}`}
                    data-testid={`arm-option-${a.key}`}
                    disabled={busy}
                    onClick={() => setArm(a.key)}
                  >
                    {a.label}
                    {a.key === 'context' && <span className="segment-sub">default</span>}
                  </button>
                ))}
              </div>
            </div>

            <div className="control-group">
              <label className="field-label" htmlFor="model-select">
                Model
              </label>
              <select
                id="model-select"
                data-testid="model-select"
                value={modelChoice}
                onChange={(e) => setModelChoice(e.target.value)}
                disabled={busy}
              >
                {modelOptions.map((m) => (
                  <option key={m.id} value={m.id}>
                    {m.id}
                    {m.default ? ' (default)' : ''}
                  </option>
                ))}
                <option value="__custom__">Custom model id...</option>
              </select>
              {modelChoice === '__custom__' && (
                <input
                  type="text"
                  data-testid="custom-model-input"
                  aria-label="Custom model id"
                  placeholder="provider.model-id"
                  value={customModel}
                  onChange={(e) => setCustomModel(e.target.value)}
                  disabled={busy}
                  maxLength={128}
                />
              )}
              <div className="field-hint">Default is {status?.default_model || 'global.amazon.ergo-1.0'}.</div>
            </div>
          </div>

          <div className="actions">
            <button
              type="button"
              className="button primary"
              data-testid="ask-button"
              onClick={() => void runAsk()}
              disabled={busy || stackUnavailable}
            >
              Ask
            </button>
            <button
              type="button"
              className="button secondary"
              data-testid="compare-button"
              onClick={() => void runCompare()}
              disabled={busy || stackUnavailable}
            >
              Compare arms
            </button>
            {busy && (
              <button type="button" className="button ghost" data-testid="cancel-button" onClick={cancelRequest}>
                Cancel
              </button>
            )}
          </div>

          {cancelled && !busy && (
            <div className="notice" data-testid="cancelled-notice">
              Request cancelled. Any in-flight harness call is ignored when it returns; results are not shown.
            </div>
          )}

          {error && (
            <div className="notice notice-error" role="alert" data-testid="error-alert">
              {error}
            </div>
          )}

          {busy && (
            <div className="loading-panel" role="status" aria-live="polite" data-testid="loading-indicator">
              <span className="spinner" aria-hidden="true" />
              <div>
                <div>{loadingLabel}</div>
                <div className="muted">Elapsed: {elapsed}s. Harness calls can take up to about 5 minutes.</div>
              </div>
            </div>
          )}
        </section>

        <section className="panel results" aria-label="Answers" aria-live="polite" data-testid="result-region">
          {!result && !busy && (
            <div className="empty-state">
              <h2>Ask the frozen snapshot</h2>
              <p className="muted">
                Pick a demo question or write your own, then use <strong>Ask</strong> for one arm or{' '}
                <strong>Compare arms</strong> to see all three labelled answers side by side with citations, latency,
                token usage and tool calls.
              </p>
              {status && Object.keys(status.kb_sync || {}).length > 0 && (
                <div className="kb-status">
                  {Object.entries(status.kb_sync || {}).map(([name, info]) => (
                    <span key={name} className="chip">
                      KB {name}: {info.status || 'unknown'} ({info.indexed_documents ?? '?'}/
                      {info.expected_documents ?? '?'})
                    </span>
                  ))}
                </div>
              )}
            </div>
          )}

          {result?.kind === 'ask' && (
            <AnswerCard result={result.response.result} snapshotId={result.response.snapshot_id} />
          )}

          {result?.kind === 'compare' && (
            <div className="compare-view">
              <div className="compare-head">
                <h2>Side-by-side comparison</h2>
                <p className="muted">
                  Question: {result.response.question} | Snapshot {result.response.snapshot_id}
                </p>
              </div>
              <div className="compare-table-wrap">
                <table className="compare-summary" data-testid="compare-summary">
                  <thead>
                    <tr>
                      <th>Arm</th>
                      <th>Status</th>
                      <th>Latency</th>
                      <th>Tokens</th>
                      <th>Tools</th>
                      <th>Sources</th>
                    </tr>
                  </thead>
                  <tbody>
                    {result.response.results.map((r) => (
                      <tr key={r.arm}>
                        <td>{r.arm_label}</td>
                        <td>
                          {r.ok ? (r.abstention_suspected ? 'ok / abstain?' : 'ok') : r.timed_out ? 'timeout' : 'error'}
                        </td>
                        <td>{formatMs(r.latency_ms)}</td>
                        <td>{formatNumber(r.tokens?.total)}</td>
                        <td>{r.tool_call_count}</td>
                        <td>{r.citations?.length || 0}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
              <div className="compare-grid">
                {result.response.results.map((r) => (
                  <AnswerCard key={r.arm} result={r} snapshotId={result.response.snapshot_id} compact />
                ))}
              </div>
            </div>
          )}
        </section>
      </main>

      <footer className="app-footer">
        <span>
          Snapshot {status?.snapshot_id || '2026-12-19'} - frozen public corpus plus clearly labelled synthetic notes.
        </span>
        <span>Managed harness/gateway path is public-corpus only (no per-user ACL). Token usage comes from harness metadata.</span>
      </footer>
    </div>
  );
}
