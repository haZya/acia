export interface Citation {
  kind: string;
  title: string;
  url?: string | null;
  doc_id?: string | null;
  source?: string;
  verified?: boolean;
  snippet?: string;
}

export interface TokenUsage {
  input: number;
  output: number;
  total: number;
  cache_read?: number;
  cache_write?: number;
}

export interface HarnessError {
  type?: string | null;
  code?: string | null;
  message?: string | null;
}

export interface AskResult {
  arm: string;
  arm_label: string;
  harness?: string | null;
  harness_version?: number | string | null;
  model_id: string;
  model_override: boolean;
  question: string;
  answer: string;
  citations: Citation[];
  latency_ms: number;
  harness_latency_ms: number;
  tokens: TokenUsage;
  tool_calls: string[];
  tool_call_count: number;
  stop_reasons: string[];
  completed: boolean;
  ok: boolean;
  timed_out: boolean;
  abstention_suspected: boolean;
  error?: HarnessError | string | null;
  attempt_count: number;
}

export interface AskResponse {
  question: string;
  snapshot_id: string;
  as_of_date: string;
  result: AskResult;
  generated_at: string;
}

export interface CompareResponse {
  question: string;
  arms: string[];
  snapshot_id: string;
  as_of_date: string;
  default_model: string;
  results: AskResult[];
  generated_at: string;
}

export interface ModelOption {
  key?: string;
  id: string;
  provider?: string | null;
  routing?: string | null;
  default?: boolean;
}

export interface ArmOption {
  key: string;
  label: string;
  harness?: string | null;
  default?: boolean;
  harness_ready?: boolean;
  harness_version?: number | string | null;
}

export interface DemoQuestion {
  id: string;
  category: string;
  question: string;
  core?: boolean;
}

export interface StatusResponse {
  deployed: boolean;
  snapshot_id: string;
  as_of_date: string;
  region?: string;
  default_model: string;
  configured_default_model?: string;
  models: ModelOption[];
  arms: ArmOption[];
  default_arm: string;
  banner: string;
  auth_mode: string;
  hosted?: boolean;
  demo_questions: DemoQuestion[];
  missing?: string[];
  kb_sync?: Record<string, { status?: string | null; expected_documents?: number | null; indexed_documents?: number | null; failed_documents?: number | null }>;
  kb?: { present?: boolean };
  max_question_chars?: number;
}
