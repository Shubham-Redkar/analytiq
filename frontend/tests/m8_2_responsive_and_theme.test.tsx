/// <reference types="vitest/globals" />
/// <reference types="@testing-library/jest-dom/vitest" />

import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { ThemeToggle } from "../components/theme-toggle";
import { Navbar } from "../components/navbar";
import { AnalysisWorkspace } from "../components/analysis/analysis-workspace";
import * as authContext from "../context/auth-context";
import { api } from "../lib/api";

const mockPush = vi.fn();
let mockPathname = "/dashboard";

vi.mock("next/navigation", () => ({
  useRouter: () => ({
    push: mockPush,
  }),
  usePathname: () => mockPathname,
  useSearchParams: () => ({
    get: () => null,
  }),
}));

vi.mock("../lib/api", () => ({
  api: {
    getAnalysisStatus: vi.fn(),
    listAnalysisSessions: vi.fn(),
  },
  ApiError: class ApiError extends Error {},
}));

describe("M8.2 Final Closure — Theme Support & Responsive Navigation/Workspace", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    window.localStorage.clear();
    document.documentElement.classList.remove("dark");
    mockPathname = "/dashboard";
  });

  it("ThemeToggle syncs with prefers-color-scheme: dark and toggles .dark class with persistence", () => {
    Object.defineProperty(window, "matchMedia", {
      writable: true,
      value: vi.fn().mockImplementation((query: string) => ({
        matches: query === "(prefers-color-scheme: dark)",
        media: query,
        onchange: null,
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
        dispatchEvent: vi.fn(),
      })),
    });

    render(<ThemeToggle />);

    expect(document.documentElement.classList.contains("dark")).toBe(true);
    const toggleBtn = screen.getByRole("button", { name: /switch to light mode/i });
    expect(toggleBtn).toBeInTheDocument();

    fireEvent.click(toggleBtn);
    expect(document.documentElement.classList.contains("dark")).toBe(false);
    expect(window.localStorage.getItem("analytiq-theme")).toBe("light");
    expect(screen.getByRole("button", { name: /switch to dark mode/i })).toBeInTheDocument();
  });

  it("Navbar opens mobile navigation drawer with all routes, security link, and sign out", () => {
    vi.spyOn(authContext, "useAuth").mockReturnValue({
      user: {
        id: "user-1",
        email: "tester@example.com",
        display_name: "Responsive Tester",
        is_active: true,
        created_at: "2026-01-01T00:00:00Z",
      },
      loading: false,
      login: vi.fn(),
      register: vi.fn(),
      logout: vi.fn(),
      refresh: vi.fn(),
    });

    render(<Navbar />);

    const menuBtn = screen.getByRole("button", { name: /open navigation menu/i });
    expect(menuBtn).toHaveAttribute("aria-expanded", "false");

    fireEvent.click(menuBtn);
    expect(menuBtn).toHaveAttribute("aria-expanded", "true");

    const mobileNav = screen.getByRole("navigation", { name: "Mobile Navigation" });
    expect(mobileNav).toBeInTheDocument();
    expect(mobileNav).toHaveTextContent("Dashboard");
    expect(mobileNav).toHaveTextContent("Datasets");
    expect(mobileNav).toHaveTextContent("Analysis");
    expect(mobileNav).toHaveTextContent("Reports");
    expect(mobileNav).toHaveTextContent("Account Security (Responsive Tester)");
    expect(mobileNav).toHaveTextContent("Sign out");

    const securityLink = mobileNav.querySelector('a[href="/settings/security"]');
    expect(securityLink).not.toBeNull();
    fireEvent.click(securityLink!);

    expect(screen.queryByRole("navigation", { name: "Mobile Navigation" })).not.toBeInTheDocument();
  });

  it("AnalysisWorkspace renders mobile history drawer toggle and truncatable provider badge", async () => {
    vi.mocked(api.getAnalysisStatus).mockResolvedValue({
      analysis_available: true,
      provider: "gemini",
      model: "gemini-3.5-flash-lite",
      processing_mode: "cloud",
      status: "ready",
      error: null,
      timestamp: "2026-01-01T00:00:00Z",
    });
    vi.mocked(api.listAnalysisSessions).mockResolvedValue({
      items: [],
      total: 0,
      page: 1,
      page_size: 20,
      total_pages: 0,
    });

    render(
      <AnalysisWorkspace
        initialDatasets={[
          {
            id: "ds-1",
            name: "Sales Data",
            original_filename: "sales.csv",
            file_format: "CSV",
            file_size_bytes: 2048,
            row_count: 100,
            column_count: 5,
            status: "ready",
            created_at: "2026-01-01T00:00:00Z",
            updated_at: "2026-01-01T00:00:00Z",
          },
        ]}
      />
    );

    await waitFor(() => {
      expect(screen.getByText(/Cloud AI · gemini-3\.5-flash-lite/)).toBeInTheDocument();
    });

    const openDrawerBtn = screen.getByRole("button", { name: /open session history/i });
    fireEvent.click(openDrawerBtn);

    const dialog = screen.getByRole("dialog", { name: /analysis history/i });
    expect(dialog).toBeInTheDocument();

    const closeDrawerBtn = screen.getByRole("button", { name: /close history drawer/i });
    fireEvent.click(closeDrawerBtn);
    expect(screen.queryByRole("dialog", { name: /analysis history/i })).not.toBeInTheDocument();
  });
});
