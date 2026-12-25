import type { AskResponse, CompareResponse, StatusResponse } from './types';

export class ApiError extends Error {
  status: number;
  constructor(message: string, status: number) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
  }
}

async function request<T>(url: string, options: RequestInit = {}): Promise<T> {
  let response: Response;
  try {
    response = await fetch(url, options);
  } catch (err) {
    if (err instanceof DOMException && err.name === 'AbortError') {
      throw err;
    }
    throw new ApiError('Could not reach the local ACIA backend. Is `corp-intel ui` running?', 0);
  }
  let payload: unknown = null;
  const text = await response.text();
  if (text) {
    try {
      payload = JSON.parse(text);
    } catch {
      payload = { detail: text };
    }
  }
  if (!response.ok) {
    let message = `Request failed (HTTP ${response.status})`;
    if (payload && typeof payload === 'object' && 'detail' in payload) {
      const detail = (payload as { detail?: unknown }).detail;
      if (typeof detail === 'string') {
        message = detail;
      } else if (detail && typeof detail === 'object' && 'message' in detail) {
        message = String((detail as { message?: unknown }).message);
      }
    }
    throw new ApiError(message, response.status);
  }
  return payload as T;
}

async function sha256Hex(text: string): Promise<string> {
  // CloudFront OAC to a Lambda Function URL requires the viewer to send the
  // payload hash in x-amz-content-sha256 for POST/PUT; browsers cannot sign
  // SigV4 themselves, but Web Crypto can compute this hash. Local FastAPI
  // simply ignores the extra header.
  if (typeof globalThis.crypto === 'undefined' || !globalThis.crypto.subtle) {
    return '';
  }
  const bytes = new TextEncoder().encode(text);
  const digest = await globalThis.crypto.subtle.digest('SHA-256', bytes);
  return Array.from(new Uint8Array(digest))
    .map((b) => b.toString(16).padStart(2, '0'))
    .join('');
}

async function postJson<T>(url: string, payload: unknown, signal?: AbortSignal): Promise<T> {
  const body = JSON.stringify(payload);
  const headers: Record<string, string> = { 'Content-Type': 'application/json' };
  const hash = await sha256Hex(body);
  if (hash) {
    headers['x-amz-content-sha256'] = hash;
  }
  return request<T>(url, { method: 'POST', headers, body, signal });
}

export function fetchStatus(signal?: AbortSignal): Promise<StatusResponse> {
  return request<StatusResponse>('/api/status', { method: 'GET', signal });
}

export function askQuestion(
  payload: { question: string; arm: string; model?: string },
  signal?: AbortSignal,
): Promise<AskResponse> {
  return postJson<AskResponse>('/api/ask', payload, signal);
}

export function compareArms(
  payload: { question: string; arms?: string[]; model?: string },
  signal?: AbortSignal,
): Promise<CompareResponse> {
  return postJson<CompareResponse>('/api/compare', payload, signal);
}
