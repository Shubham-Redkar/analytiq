import { describe, it, expect } from "vitest";
import { buildContentSecurityPolicy } from "@/lib/csp";

describe("M8.1.2 Environment-Aware Content Security Policy", () => {
  it("allows unsafe-eval and local HMR WebSockets only in development mode", () => {
    const devCsp = buildContentSecurityPolicy(true);
    expect(devCsp).toContain("'unsafe-eval'");
    expect(devCsp).toContain("ws://localhost:3000");
    expect(devCsp).toContain("ws://127.0.0.1:3000");
    expect(devCsp).toContain("frame-ancestors 'none'");
    expect(devCsp).toContain("object-src 'none'");
  });

  it("strictly excludes unsafe-eval and dev WebSockets in production mode", () => {
    const prodCsp = buildContentSecurityPolicy(false);
    expect(prodCsp).not.toContain("'unsafe-eval'");
    expect(prodCsp).not.toContain("ws://localhost:3000");
    expect(prodCsp).not.toContain("ws://127.0.0.1:3000");
    expect(prodCsp).toContain("script-src 'self' 'unsafe-inline'");
    expect(prodCsp).toContain("connect-src 'self'");
    expect(prodCsp).toContain("frame-ancestors 'none'");
    expect(prodCsp).toContain("object-src 'none'");
  });
});
