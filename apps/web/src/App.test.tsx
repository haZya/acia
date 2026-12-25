import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import App from './App';
import type { AskResponse, AskResult, CompareResponse, StatusResponse } from './types';

function jsonResponse(body: unknown, status = 200): Promise<Response> {
  return Promise.resolve(
    new Response(JSON.stringify(body), {
      status,
      headers: { 'Content-Type': 'application/json' },
    }),
  );
}

const STATUS: StatusResponse = {
  deployed: true,
  snapshot_id: '2026-12-19',
  as_of_date: '2026-12-19',
  region: 'us-east-1',
  default_model: 'global.amazon.ergo-1.0',
  models: [
    { id: 'global.amazon.ergo-1.0', default: true },
    { id: 'us.amazon.ergo-1.0' },
  ],
  arms: [
    { key: 'model', label: 'Model only (A)' },
    { key: 'kb', label: 'Vector KB only (B)' },
    { key: 'context', label: 'Context On (C)', default: true },
  ],
  default_arm: 'context',
  banner:
    'Research PoC only - not investment advice. Local single-user UI. Managed harness path is public-corpus only.',
  auth_mode: 'local-single-user-no-acl',
  hosted: false,
  demo_questions: [
    {
      id: 'A1',
      category: 'structured_financial',
      question: "What were Amazon's consolidated net sales for the latest fiscal year?",
    },
    {
      id: 'D1',
      category: 'hybrid_cross_source',
      question: 'What were AWS segment revenue and operating income for the latest quarter?',
    },
    { id: 'G4', category: 'acl_unanswerable', question: 'What was the closing stock price?' },
  ],
  kb_sync: {
    public: { status: 'COMPLETE', expected_documents: 106, indexed_documents: 106, failed_documents: 0 },
  },
  kb: { present: true },
  max_question_chars: 2000,
};

function makeResult(overrides: Partial<AskResult> = {}): AskResult {
  return {
    arm: 'context',
    arm_label: 'Context On (C)',
    harness: 'context_on',
    harness_version: 2,
    model_id: 'global.amazon.ergo-1.0',
    model_override: false,
    question: "What were Amazon's consolidated net sales for the latest fiscal year?",
    answer: 'FY2025 consolidated net sales were **$716.924 billion**, up 12.38% from FY2024.',
    citations: [
      {
        kind: 'document',
        title: 'Amazon 10-K (2026-02-06)',
        url: 'https://www.sec.gov/Archives/edgar/data/1018724/000101872426000004/amzn-20251231.htm',
        doc_id: 'public/sec/10k/AMZN_10-K_FY2025_2026-02-06.md',
        source: 'tool',
        verified: true,
      },
      { kind: 'table', title: 'corp_intel.financial_facts', url: null, verified: true },
    ],
    latency_ms: 42100,
    harness_latency_ms: 41000,
    tokens: { input: 1200, output: 300, total: 1500 },
    tool_calls: ['context___context___AgenticRetrieve', 'context___context___ExecuteSql'],
    tool_call_count: 2,
    stop_reasons: ['end_turn'],
    completed: true,
    ok: true,
    timed_out: false,
    abstention_suspected: false,
    error: null,
    attempt_count: 1,
    ...overrides,
  };
}

function makeAskResponse(overrides: Partial<AskResult> = {}): AskResponse {
  const result = makeResult(overrides);
  return {
    question: result.question,
    snapshot_id: '2026-12-19',
    as_of_date: '2026-12-19',
    result,
    generated_at: '2026-12-25T00:00:00Z',
  };
}

function makeCompareResponse(): CompareResponse {
  const model = makeResult({
    arm: 'model',
    arm_label: 'Model only (A)',
    harness: 'model_only',
    answer: 'Without tools, FY2025 net sales cannot be verified; no citation.',
    citations: [],
    tool_calls: [],
    tool_call_count: 0,
    latency_ms: 9000,
    tokens: { input: 400, output: 150, total: 550 },
    abstention_suspected: true,
  });
  const kb = makeResult({
    arm: 'kb',
    arm_label: 'Vector KB only (B)',
    harness: 'kb_only',
    answer: 'The FY2025 10-K reports net sales of $716.924 billion.',
    citations: [makeResult().citations[0]],
    tool_calls: ['kb___Retrieve'],
    tool_call_count: 1,
    latency_ms: 31000,
    tokens: { input: 900, output: 220, total: 1120 },
  });
  const context = makeResult();
  return {
    question: context.question,
    arms: ['model', 'kb', 'context'],
    snapshot_id: '2026-12-19',
    as_of_date: '2026-12-19',
    default_model: 'global.amazon.ergo-1.0',
    results: [model, kb, context],
    generated_at: '2026-12-25T00:00:00Z',
  };
}

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('App', () => {
  it('renders banner, status badges, default controls and demo questions', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn((url: string) => {
        if (url === '/api/status') {
          return jsonResponse(STATUS);
        }
        return jsonResponse({ detail: 'unexpected' }, 404);
      }),
    );
    render(<App />);
    expect(await screen.findByText('snapshot: 2026-12-19')).toBeInTheDocument();
    expect(screen.getByTestId('app-banner')).toHaveTextContent(/not investment advice/i);
    expect(screen.getByTestId('arm-option-context')).toHaveAttribute('aria-checked', 'true');
    expect(screen.getByTestId('model-select')).toHaveValue('global.amazon.ergo-1.0');
    expect(await screen.findByTestId('demo-question-A1')).toBeInTheDocument();
    expect(screen.getByTestId('demo-question-D1')).toBeInTheDocument();
    expect(screen.getByTestId('demo-question-G4')).toBeInTheDocument();
  });

  it('asks the selected arm and renders answer, metrics and clickable citations', async () => {
    const user = userEvent.setup();
    const bodies: Record<string, unknown>[] = [];
    vi.stubGlobal(
      'fetch',
      vi.fn((url: string, init?: RequestInit) => {
        if (url === '/api/status') {
          return jsonResponse(STATUS);
        }
        if (url === '/api/ask') {
          bodies.push(JSON.parse(String(init?.body)));
          return jsonResponse(makeAskResponse());
        }
        return jsonResponse({ detail: 'unexpected' }, 404);
      }),
    );
    render(<App />);
    await screen.findByText('snapshot: 2026-12-19');
    await user.click(screen.getByTestId('demo-question-A1'));
    expect(screen.getByTestId('question-input')).toHaveValue(STATUS.demo_questions[0].question);
    await user.click(screen.getByTestId('ask-button'));
    const card = await screen.findByTestId('answer-card-context');
    expect(card).toHaveTextContent('FY2025 consolidated net sales were $716.924 billion');
    expect(card).toHaveTextContent('42.1 s');
    expect(card).toHaveTextContent('1,500 tokens (1,200 in / 300 out)');
    expect(card).toHaveTextContent('2 (context___context___AgenticRetrieve, context___context___ExecuteSql)');
    const link = screen.getByRole('link', { name: 'Amazon 10-K (2026-02-06)' });
    expect(link).toHaveAttribute('href', 'https://www.sec.gov/Archives/edgar/data/1018724/000101872426000004/amzn-20251231.htm');
    expect(link).toHaveAttribute('target', '_blank');
    expect(screen.getByText('corp_intel.financial_facts')).toBeInTheDocument();
    expect(bodies).toHaveLength(1);
    expect(bodies[0]).toMatchObject({ arm: 'context', model: 'global.amazon.ergo-1.0' });
  });

  it('shows a clear error state when the backend rejects an ask', async () => {
    const user = userEvent.setup();
    vi.stubGlobal(
      'fetch',
      vi.fn((url: string) => {
        if (url === '/api/status') {
          return jsonResponse(STATUS);
        }
        if (url === '/api/ask') {
          return jsonResponse({ detail: 'AgentCore harnesses are not deployed' }, 503);
        }
        return jsonResponse({ detail: 'unexpected' }, 404);
      }),
    );
    render(<App />);
    await screen.findByText('snapshot: 2026-12-19');
    await user.type(screen.getByTestId('question-input'), 'What was net sales?');
    await user.click(screen.getByTestId('ask-button'));
    const alert = await screen.findByTestId('error-alert');
    expect(alert).toHaveTextContent('AgentCore harnesses are not deployed');
    expect(screen.queryByTestId('answer-card-context')).not.toBeInTheDocument();
  });

  it('compares all arms and shows clearly labelled cards plus summary', async () => {
    const user = userEvent.setup();
    const bodies: Record<string, unknown>[] = [];
    vi.stubGlobal(
      'fetch',
      vi.fn((url: string, init?: RequestInit) => {
        if (url === '/api/status') {
          return jsonResponse(STATUS);
        }
        if (url === '/api/compare') {
          bodies.push(JSON.parse(String(init?.body)));
          return jsonResponse(makeCompareResponse());
        }
        return jsonResponse({ detail: 'unexpected' }, 404);
      }),
    );
    render(<App />);
    await screen.findByText('snapshot: 2026-12-19');
    await user.type(screen.getByTestId('question-input'), 'Compare net sales please');
    await user.click(screen.getByTestId('compare-button'));
    await screen.findByTestId('compare-summary');
    expect(screen.getByTestId('answer-card-model')).toBeInTheDocument();
    expect(screen.getByTestId('answer-card-kb')).toBeInTheDocument();
    expect(screen.getByTestId('answer-card-context')).toBeInTheDocument();
    expect(screen.getByTestId('answer-card-model')).toHaveTextContent('Model only (A)');
    expect(screen.getByTestId('answer-card-kb')).toHaveTextContent('Vector KB only (B)');
    expect(screen.getByTestId('answer-card-context')).toHaveTextContent('Context On (C)');
    expect(screen.getByTestId('answer-card-model')).toHaveTextContent('possible abstention');
    expect(bodies[0]).toMatchObject({ arms: ['model', 'kb', 'context'], model: 'global.amazon.ergo-1.0' });
  });

  it('supports custom model override and non-default arm selection', async () => {
    const user = userEvent.setup();
    const bodies: Record<string, unknown>[] = [];
    vi.stubGlobal(
      'fetch',
      vi.fn((url: string, init?: RequestInit) => {
        if (url === '/api/status') {
          return jsonResponse(STATUS);
        }
        if (url === '/api/ask') {
          const body = JSON.parse(String(init?.body));
          bodies.push(body);
          return jsonResponse(
            makeAskResponse({
              arm: 'kb',
              arm_label: 'Vector KB only (B)',
              model_id: body.model,
              model_override: true,
              abstention_suspected: true,
            }),
          );
        }
        return jsonResponse({ detail: 'unexpected' }, 404);
      }),
    );
    render(<App />);
    await screen.findByText('snapshot: 2026-12-19');
    await user.click(screen.getByTestId('arm-option-kb'));
    await user.selectOptions(screen.getByTestId('model-select'), '__custom__');
    await user.type(screen.getByTestId('custom-model-input'), 'us.amazon.ergo-1.0');
    await user.type(screen.getByTestId('question-input'), 'Question?');
    await user.click(screen.getByTestId('ask-button'));
    await screen.findByTestId('answer-card-kb');
    expect(bodies[0]).toMatchObject({ arm: 'kb', model: 'us.amazon.ergo-1.0' });
    expect(screen.getByTestId('abstention-badge')).toBeInTheDocument();
  });

  it('cancels an in-flight request and ignores the aborted response', async () => {
    const user = userEvent.setup();
    vi.stubGlobal(
      'fetch',
      vi.fn((url: string, init?: RequestInit) => {
        if (url === '/api/status') {
          return jsonResponse(STATUS);
        }
        if (url === '/api/ask') {
          return new Promise<Response>((_resolve, reject) => {
            init?.signal?.addEventListener('abort', () => {
              reject(new DOMException('The operation was aborted.', 'AbortError'));
            });
          });
        }
        return jsonResponse({ detail: 'unexpected' }, 404);
      }),
    );
    render(<App />);
    await screen.findByText('snapshot: 2026-12-19');
    await user.type(screen.getByTestId('question-input'), 'Slow question');
    await user.click(screen.getByTestId('ask-button'));
    expect(await screen.findByTestId('loading-indicator')).toBeInTheDocument();
    await user.click(screen.getByTestId('cancel-button'));
    expect(await screen.findByTestId('cancelled-notice')).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByTestId('loading-indicator')).not.toBeInTheDocument());
    expect(screen.queryByTestId('answer-card-context')).not.toBeInTheDocument();
    expect(screen.queryByTestId('error-alert')).not.toBeInTheDocument();
  });
});
