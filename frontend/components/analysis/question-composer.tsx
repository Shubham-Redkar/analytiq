"use client";

import React, { useState, useRef, useEffect } from "react";
import { Send, Square, Sparkles } from "lucide-react";

interface QuestionComposerProps {
  onSubmit: (question: string) => Promise<boolean | void> | boolean | void;
  onCancel?: () => void;
  isRunning?: boolean;
  disabled?: boolean;
  quotaExhausted?: boolean;
  quotaExhaustedReason?: string;
  suggestedQuestions?: string[];
}

export function QuestionComposer({
  onSubmit,
  onCancel,
  isRunning = false,
  disabled = false,
  quotaExhausted = false,
  quotaExhaustedReason,
  suggestedQuestions = [],
}: QuestionComposerProps) {
  const [question, setQuestion] = useState("");
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const submittingRef = useRef(false);

  // Auto-grow textarea height
  useEffect(() => {
    if (textareaRef.current) {
      textareaRef.current.style.height = "auto";
      textareaRef.current.style.height = `${Math.min(textareaRef.current.scrollHeight, 160)}px`;
    }
  }, [question]);

  const handleSubmit = (e?: React.FormEvent) => {
    if (e) e.preventDefault();
    // Do not allow submission while an analysis is running, disabled, quota-exhausted, or double-clicked
    if (isRunning || disabled || quotaExhausted || submittingRef.current) return;
    const trimmed = question.trim();
    if (!trimmed || trimmed.length < 3) return;
    submittingRef.current = true;
    const prevDraft = question;
    setQuestion("");
    if (textareaRef.current) {
      textareaRef.current.style.height = "auto";
    }
    try {
      const outcome = onSubmit(trimmed);
      if (outcome && typeof (outcome as Promise<unknown>).then === "function") {
        void (outcome as Promise<boolean | void>)
          .then((res) => {
            if (res === false) {
              setQuestion((curr) => (curr === "" ? prevDraft : curr));
            }
          })
          .finally(() => {
            submittingRef.current = false;
          });
        return;
      }
      if (outcome === false) {
        setQuestion(prevDraft);
      }
      submittingRef.current = false;
    } catch {
      submittingRef.current = false;
    }
  };

  const handleKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      // Only submit if not running or quota-exhausted
      if (!isRunning && !quotaExhausted) {
        void handleSubmit();
      }
    }
  };

  return (
    <div className="space-y-2">
      {suggestedQuestions.length > 0 && !isRunning && (
        <div className="space-y-1.5">
          <div className="flex items-center gap-1.5 text-xs text-muted-foreground font-medium">
            <Sparkles className="h-3.5 w-3.5 text-primary" />
            <span>Suggested questions:</span>
          </div>
          <div className="flex flex-wrap gap-1.5">
            {suggestedQuestions.map((q, idx) => (
              <button
                key={idx}
                type="button"
                onClick={() => {
                  setQuestion(q);
                  textareaRef.current?.focus();
                }}
                disabled={disabled}
                className="text-xs px-3 py-1 rounded-full border bg-muted/40 hover:bg-muted text-foreground/80 hover:text-foreground transition disabled:opacity-50 cursor-pointer"
              >
                {q}
              </button>
            ))}
          </div>
        </div>
      )}

      <form
        onSubmit={handleSubmit}
        className="relative flex items-end border border-input rounded-xl bg-card shadow-2xs focus-within:ring-2 focus-within:ring-primary/20 focus-within:border-primary transition"
      >
        <textarea
          ref={textareaRef}
          value={question}
          onChange={(e) => setQuestion(e.target.value)}
          onKeyDown={handleKeyDown}
          disabled={disabled}
          rows={1}
          placeholder={
            disabled
              ? "Select a ready dataset to begin analysis..."
              : isRunning
                ? "Prepare your next question while analysis is running..."
                : "Ask a question about your dataset..."
          }
          className="w-full resize-none bg-transparent px-4 py-3 text-[15px] leading-relaxed text-foreground placeholder:text-muted-foreground focus:outline-none max-h-40 min-h-[48px]"
        />

        <div className="p-2 shrink-0 flex items-center gap-1.5">
          {isRunning ? (
            <button
              type="button"
              onClick={onCancel}
              className="p-2.5 rounded-lg border border-border/80 bg-muted text-foreground hover:bg-muted/80 transition flex items-center justify-center cursor-pointer shadow-2xs"
              title="Stop analysis"
              aria-label="Stop analysis"
            >
              <Square className="h-4 w-4 fill-foreground text-foreground" />
            </button>
          ) : (
            <button
              type="submit"
              disabled={
                disabled || quotaExhausted || !question.trim() || question.trim().length < 3
              }
              className="p-2.5 rounded-lg bg-primary text-primary-foreground hover:bg-primary/90 disabled:opacity-40 transition flex items-center justify-center cursor-pointer shadow-2xs"
              title={
                quotaExhausted
                  ? quotaExhaustedReason || "Rolling analysis query limit reached"
                  : "Submit analytical question"
              }
              aria-label={
                quotaExhausted
                  ? quotaExhaustedReason || "Rolling analysis query limit reached"
                  : "Submit analytical question"
              }
            >
              <Send className="h-4 w-4" />
            </button>
          )}
        </div>
      </form>
    </div>
  );
}
