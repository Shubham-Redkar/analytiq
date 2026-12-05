/**
 * Build an environment-aware Content Security Policy string.
 *
 * Development mode permits `'unsafe-eval'` (required by React 19 dev callstack
 * reconstruction) and local HMR WebSockets, while production strictly forbids
 * `'unsafe-eval'` and development WebSocket origins.
 */
export function buildContentSecurityPolicy(isDevelopment: boolean): string {
  const scriptSrc = ["'self'", "'unsafe-inline'", ...(isDevelopment ? ["'unsafe-eval'"] : [])];
  const connectSrc = [
    "'self'",
    ...(isDevelopment ? ["ws://localhost:3000", "ws://127.0.0.1:3000"] : []),
  ];

  return [
    "default-src 'self'",
    `script-src ${scriptSrc.join(" ")}`,
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data: blob:",
    "font-src 'self' data:",
    `connect-src ${connectSrc.join(" ")}`,
    "object-src 'none'",
    "frame-ancestors 'none'",
    "base-uri 'self'",
    "form-action 'self'",
  ].join("; ");
}
