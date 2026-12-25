import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import { formatMs, formatTokens } from '../format';
import type { AskResult } from '../types';
import { Citations } from './Citations';

interface Props {
  result: AskResult;
  snapshotId: string;
  compact?: boolean;
}

function errorText(error: AskResult['error']): string {
  if (!error) {
    return '';
  }
  if (typeof error === 'string') {
    return error;
  }
  const code = error.code ? ` [${error.code}]` : '';
  return `${error.type || 'Error'}${code}: ${error.message || ''}`;
}

export function AnswerCard({ result, snapshotId, compact = false }: Props) {
  const statusLabel = result.ok ? 'Complete' : result.timed_out ? 'Timed out' : 'Failed';
  const toolSummary =
    result.tool_call_count > 0
      ? `${result.tool_call_count}${result.tool_calls.length ? ` (${result.tool_calls.join(', ')})` : ''}`
      : '0';
  return (
    <article
      className={`answer-card ${result.ok ? '' : 'answer-error'} ${compact ? 'compact' : ''}`}
      data-testid={`answer-card-${result.arm}`}
    >
      <header className="answer-header">
        <div>
          <h3>{result.arm_label || result.arm}</h3>
          <div className="chip-row">
            <span className="chip chip-arm">{result.arm}</span>
            <span className="chip">model: {result.model_id}</span>
            {result.model_override && <span className="chip chip-override">override</span>}
            <span className="chip">snapshot: {snapshotId}</span>
          </div>
        </div>
        <div className="badge-stack">
          <span className={`status-badge ${result.ok ? 'status-ok' : 'status-fail'}`}>{statusLabel}</span>
          {result.abstention_suspected && result.ok && (
            <span className="status-badge status-warn" data-testid="abstention-badge">
              possible abstention
            </span>
          )}
        </div>
      </header>

      <div className="metrics-row" aria-label="Answer metrics">
        <span>
          <strong>Latency:</strong> {formatMs(result.latency_ms)}
        </span>
        <span>
          <strong>Tokens:</strong> {formatTokens(result.tokens)}
        </span>
        <span>
          <strong>Tool calls:</strong> {toolSummary}
        </span>
        {result.attempt_count > 1 && (
          <span>
            <strong>Attempts:</strong> {result.attempt_count}
          </span>
        )}
      </div>

      {result.abstention_suspected && result.ok && (
        <div className="notice notice-warn">
          This answer appears to state that information is unavailable or limited in the snapshot. Verify the cited
          sources before relying on it.
        </div>
      )}

      {!result.ok && (
        <div className="notice notice-error" role="alert">
          <strong>Request did not complete.</strong> {errorText(result.error) || 'The harness returned no final answer.'}
        </div>
      )}

      <div className="answer-body markdown-body" data-testid={`answer-text-${result.arm}`}>
        {result.answer ? (
          <ReactMarkdown
            remarkPlugins={[remarkGfm]}
            components={{
              a: ({ node: _node, ...props }) => <a {...props} target="_blank" rel="noopener noreferrer" />,
            }}
          >
            {result.answer}
          </ReactMarkdown>
        ) : (
          <p className="muted">{result.ok ? 'No answer text returned.' : 'No answer was produced.'}</p>
        )}
      </div>

      <Citations citations={result.citations} />
    </article>
  );
}
