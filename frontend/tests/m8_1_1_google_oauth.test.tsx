import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { GoogleAuthButton, getOAuthErrorMessage } from "@/components/auth/google-auth-button";
import { api } from "@/lib/api";

vi.mock("@/lib/api", () => ({
  ApiError: class extends Error {
    status: number;
    category: string;
    constructor(msg: string, status = 500, category = "unknown") {
      super(msg);
      this.status = status;
      this.category = category;
    }
  },
  api: {
    getAuthProviders: vi.fn(),
  },
}));

describe("M8.1.1 Google OAuth UI", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("hides Google button when provider is disabled", async () => {
    vi.mocked(api.getAuthProviders).mockResolvedValue({ google_enabled: false });
    const { container } = render(<GoogleAuthButton />);
    await waitFor(() => {
      expect(api.getAuthProviders).toHaveBeenCalledTimes(1);
    });
    expect(container.querySelector("button")).toBeNull();
  });

  it("renders Google button when enabled and prevents duplicate clicks", () => {
    const onNavigate = vi.fn();
    render(
      <GoogleAuthButton enabledOverride={true} redirectPath="/analysis" onNavigate={onNavigate} />
    );

    const btn = screen.getByRole("button", { name: /continue with google/i });
    expect(btn).toBeInTheDocument();

    fireEvent.click(btn);
    expect(onNavigate).toHaveBeenCalledWith("/api/v1/auth/google?redirect=%2Fanalysis");
    expect(screen.getByRole("button", { name: /redirecting to google/i })).toBeDisabled();

    fireEvent.click(btn);
    expect(onNavigate).toHaveBeenCalledTimes(1);
  });

  it("maps OAuth error codes to sanitized user-friendly messages", () => {
    expect(getOAuthErrorMessage("access_denied")).toMatch(/cancelled/i);
    expect(getOAuthErrorMessage("linking_required")).toMatch(/already exists/i);
    expect(getOAuthErrorMessage("expired_transaction")).toMatch(/expired/i);
    expect(getOAuthErrorMessage("unknown_code")).toMatch(/unable to complete/i);
    expect(getOAuthErrorMessage(null)).toBeNull();
  });
});
