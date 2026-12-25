export function formatMs(ms: number | null | undefined): string {
  const value = Number(ms || 0);
  if (value >= 1000) {
    return `${(value / 1000).toFixed(1)} s`;
  }
  return `${value} ms`;
}

export function formatNumber(value: number | null | undefined): string {
  return Number(value || 0).toLocaleString('en-US');
}

export function formatTokens(tokens?: { input?: number; output?: number; total?: number }): string {
  if (!tokens) {
    return '0 tokens';
  }
  return `${formatNumber(tokens.total)} tokens (${formatNumber(tokens.input)} in / ${formatNumber(tokens.output)} out)`;
}
