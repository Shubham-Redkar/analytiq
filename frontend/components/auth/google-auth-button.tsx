"use client";

import { useEffect, useState } from "react";
import { api } from "@/lib/api";

const OAUTH_ERROR_MESSAGES: Record<string, string> = {
  access_denied: "Google sign-in was cancelled. You can try again or sign in with email.",
  provider_unavailable:
    "Google authentication is temporarily unavailable. Please try again later or use email.",
  expired_transaction: "Your Google sign-in attempt expired. Please try again.",
  invalid_transaction: "Your Google sign-in session could not be verified. Please try again.",
  linking_required:
    "An AnalytIQ account with this email already exists. Sign in with your email and password, then connect Google in Account Security.",
  already_linked: "This Google account is already connected to another AnalytIQ account.",
  unverified_email: "Your Google account email must be verified before signing in.",
  email_mismatch: "Your Google email must match your AnalytIQ account email to link.",
  account_inactive: "This account is inactive.",
  oauth_failed: "Unable to complete Google sign-in. Please try again.",
};

export function getOAuthErrorMessage(code: string | null): string | null {
  if (!code) return null;
  return OAUTH_ERROR_MESSAGES[code] ?? OAUTH_ERROR_MESSAGES.oauth_failed;
}

function GoogleMark() {
  return (
    <svg className="h-4 w-4 shrink-0" viewBox="0 0 24 24" aria-hidden="true">
      <path
        fill="#4285F4"
        d="M23.745 12.27c0-.7-.06-1.4-.19-2.07H12v4.51h6.6c-.29 1.52-1.14 2.82-2.4 3.68v3.05h3.88c2.27-2.09 3.665-5.17 3.665-9.17Z"
      />
      <path
        fill="#34A853"
        d="M12 24c3.24 0 5.95-1.08 7.93-2.91l-3.88-3.05c-1.08.72-2.45 1.16-4.05 1.16-3.12 0-5.77-2.11-6.72-4.96H1.29v3.14C3.26 21.3 7.31 24 12 24Z"
      />
      <path
        fill="#FBBC05"
        d="M5.28 14.24c-.24-.72-.38-1.49-.38-2.24s.14-1.52.38-2.24V6.62H1.29C.47 8.24 0 10.06 0 12s.47 3.76 1.29 5.38l3.99-3.14Z"
      />
      <path
        fill="#EA4335"
        d="M12 4.75c1.77 0 3.35.61 4.6 1.8l3.42-3.42C17.95 1.19 15.24 0 12 0 7.31 0 3.26 2.7 1.29 6.62l3.99 3.14c.95-2.85 3.6-4.96 6.72-4.96Z"
      />
    </svg>
  );
}

interface GoogleAuthButtonProps {
  redirectPath?: string;
  enabledOverride?: boolean;
  onNavigate?: (url: string) => void;
}

export function GoogleAuthButton({
  redirectPath = "/dashboard",
  enabledOverride,
  onNavigate,
}: GoogleAuthButtonProps) {
  const [googleEnabled, setGoogleEnabled] = useState<boolean>(false);
  const [isRedirecting, setIsRedirecting] = useState(false);

  useEffect(() => {
    if (enabledOverride !== undefined) {
      return;
    }
    let ignore = false;
    async function checkProvider() {
      try {
        const res = await api.getAuthProviders();
        if (!ignore) {
          setGoogleEnabled(res.google_enabled);
        }
      } catch {
        if (!ignore) {
          setGoogleEnabled(false);
        }
      }
    }
    void checkProvider();
    return () => {
      ignore = true;
    };
  }, [enabledOverride]);

  const isEnabled = enabledOverride ?? googleEnabled;
  if (!isEnabled) {
    return null;
  }

  const handleContinueWithGoogle = () => {
    if (isRedirecting) return;
    setIsRedirecting(true);
    const safeRedirect = redirectPath.startsWith("/") ? redirectPath : "/dashboard";
    const targetUrl = `/api/v1/auth/google?redirect=${encodeURIComponent(safeRedirect)}`;
    if (onNavigate) {
      onNavigate(targetUrl);
    } else {
      window.location.assign(new URL(targetUrl, window.location.origin).toString());
    }
  };

  return (
    <div className="mb-5">
      <button
        type="button"
        onClick={handleContinueWithGoogle}
        disabled={isRedirecting}
        aria-busy={isRedirecting}
        className="flex w-full h-10 sm:h-11 items-center justify-center gap-2.5 rounded-lg border border-input bg-background px-4 text-sm sm:text-[15px] font-medium text-foreground shadow-2xs transition-colors hover:bg-accent hover:text-accent-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-60 cursor-pointer"
      >
        <GoogleMark />
        <span>{isRedirecting ? "Redirecting to Google..." : "Continue with Google"}</span>
      </button>

      <div className="relative my-5 flex items-center">
        <div className="flex-grow border-t border-border" />
        <span className="mx-3 shrink-0 text-xs font-medium text-muted-foreground">
          or continue with email
        </span>
        <div className="flex-grow border-t border-border" />
      </div>
    </div>
  );
}
