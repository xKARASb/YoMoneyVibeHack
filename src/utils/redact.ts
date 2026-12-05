const AUTH = /^Bearer\s+(\S+?)(?:,\s*User\s+(\S+))?$/;

function hideToken(token: string): string {
  if (token.length <= 6) return '***';
  return `${token.slice(0, 3)}***${token.slice(-2)}`;
}

function maskAuthorization(value: string): string {
  const match = AUTH.exec(value.trim());
  if (!match) return 'Bearer ***';
  const partner = hideToken(match[1]);
  return match[2] ? `Bearer ${partner}, User ${hideToken(match[2])}` : `Bearer ${partner}`;
}

export function maskHeaders(headers: Record<string, unknown>): Record<string, unknown> {
  const masked: Record<string, unknown> = {};
  for (const [key, value] of Object.entries(headers)) {
    masked[key] =
      key.toLowerCase() === 'authorization' && typeof value === 'string'
        ? maskAuthorization(value)
        : value;
  }
  return masked;
}

export function redactBody(body: unknown): unknown {
  if (!body || typeof body !== 'object' || Array.isArray(body)) return body;
  const hidden = { ...(body as Record<string, unknown>) };
  if ('password' in hidden) hidden.password = '***';
  if ('user_token' in hidden) hidden.user_token = '***';
  return hidden;
}

export function formatJson(value: unknown): string {
  if (value == null) return '';
  if (typeof value === 'string') return value;
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}
