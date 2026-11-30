import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import React from "react";
import { AnalysisHistorySidebar } from "../components/analysis/analysis-history-sidebar";
import type { AnalysisSessionSummary } from "../lib/analysis-types";

describe("M7.1 Conversation History & Sidebar Usability", () => {
  const mockSessions: AnalysisSessionSummary[] = [
    {
      id: "session-1",
      dataset_id: "dataset-1",
      dataset_name: "Titanic Dataset",
      title: "How many records are in each passenger class?",
      run_count: 5,
      last_question: "Compare survival rates by passenger class.",
      created_at: new Date().toISOString(),
      updated_at: new Date().toISOString(),
    },
    {
      id: "session-2",
      dataset_id: "dataset-1",
      dataset_name: "Titanic Dataset",
      title: "Show the five passengers with the highest fare.",
      run_count: 1,
      last_question: "Show the five passengers with the highest fare.",
      created_at: new Date().toISOString(),
      updated_at: new Date().toISOString(),
    },
  ];

  it("displays accurate query counts and non-truncated metadata", () => {
    render(
      <AnalysisHistorySidebar
        sessions={mockSessions}
        currentSessionId="session-1"
        onSelectSession={vi.fn()}
        onNewSession={vi.fn()}
        onRenameSession={vi.fn()}
        onDeleteSession={vi.fn()}
      />
    );

    // Multi-turn session shows 5 queries
    expect(screen.getByText("Titanic Dataset · 5 queries")).toBeDefined();
    // Single-turn session shows 1 query (singular)
    expect(screen.getByText("Titanic Dataset · 1 query")).toBeDefined();
    // Header displays 2 total sessions
    expect(screen.getByText("2")).toBeDefined();
  });

  it("renders readable line-clamped titles with full title attribute for tooltips", () => {
    render(
      <AnalysisHistorySidebar
        sessions={mockSessions}
        currentSessionId="session-1"
        onSelectSession={vi.fn()}
        onNewSession={vi.fn()}
        onRenameSession={vi.fn()}
        onDeleteSession={vi.fn()}
      />
    );

    const titleEl = screen.getByText("How many records are in each passenger class?");
    expect(titleEl).toBeDefined();
    const parentContainer = titleEl.closest("[title]");
    expect(parentContainer?.getAttribute("title")).toBe(
      "How many records are in each passenger class?"
    );
  });

  it("allows selecting a session and triggers callback with correct session ID", () => {
    const onSelect = vi.fn();
    render(
      <AnalysisHistorySidebar
        sessions={mockSessions}
        currentSessionId="session-1"
        onSelectSession={onSelect}
        onNewSession={vi.fn()}
        onRenameSession={vi.fn()}
        onDeleteSession={vi.fn()}
      />
    );

    const session2El = screen.getByText("Show the five passengers with the highest fare.");
    fireEvent.click(session2El);
    expect(onSelect).toHaveBeenCalledWith("session-2");
  });

  it("allows renaming a session and triggers onRenameSession", () => {
    const onRename = vi.fn();
    render(
      <AnalysisHistorySidebar
        sessions={mockSessions}
        currentSessionId="session-1"
        onSelectSession={vi.fn()}
        onNewSession={vi.fn()}
        onRenameSession={onRename}
        onDeleteSession={vi.fn()}
      />
    );

    const renameBtns = screen.getAllByTitle("Rename");
    fireEvent.click(renameBtns[0]);

    const input = screen.getByRole("textbox");
    fireEvent.change(input, { target: { value: "Updated Session Title" } });
    fireEvent.keyDown(input, { key: "Enter", code: "Enter" });

    expect(onRename).toHaveBeenCalledWith("session-1", "Updated Session Title");
  });
});
