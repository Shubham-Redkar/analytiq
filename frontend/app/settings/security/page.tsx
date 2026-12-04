"use client";

import { Suspense, useEffect, useState } from "react";
import { useRouter, useSearchParams } from "next/navigation";
import { CheckCircle2, ShieldCheck } from "lucide-react";
import { useAuth } from "@/context/auth-context";
import { api, ApiError } from "@/lib/api";
import { Button } from "@/components/ui/button";
import { getOAuthErrorMessage } from "@/components/auth/google-auth-button";

function SecuritySettingsContent() {
  const { user, loading } = useAuth();
  const router = useRouter();
  const searchParams = useSearchParams();

  const oauthSuccess = searchParams.get("oauth") === "linked";
  const oauthError = getOAuthErrorMessage(searchParams.get("oauth_error"));

  const [googleEnabled, setGoogleEnabled] = useState(false);
  const [googleConnected, setGoogleConnected] = useState(false);
  const [hasPassword, setHasPassword] = useState(true);
  const [statusLoading, setStatusLoading] = useState(true);
  const [password, setPassword] = useState("");
  const [actionError, setActionError] = useState<string | null>(null);
  const [actionSuccess, setActionSuccess] = useState<string | null>(
    oauthSuccess ? "Google account connected successfully." : null
  );
  const [isSubmitting, setIsSubmitting] = useState(false);

  useEffect(() => {
    if (!loading && !user) {
      router.push("/login?redirect=/settings/security");
    }
  }, [user, loading, router]);

  useEffect(() => {
    let ignore = false;
    async function loadStatus() {
      if (!user) return;
      try {
        setStatusLoading(true);
        const [providers, linkStatus] = await Promise.all([
          api.getAuthProviders(),
          api.getGoogleLinkStatus(),
        ]);
        if (!ignore) {
          setGoogleEnabled(providers.google_enabled);
          setGoogleConnected(linkStatus.google_connected);
          setHasPassword(linkStatus.has_password);
        }
      } catch {
        if (!ignore) {
          setActionError("Unable to load account security status.");
        }
      } finally {
        if (!ignore) {
          setStatusLoading(false);
        }
      }
    }
    void loadStatus();
    return () => {
      ignore = true;
    };
  }, [user]);

  const handleConnectGoogle = async (e: React.FormEvent) => {
    e.preventDefault();
    setActionError(null);
    setActionSuccess(null);
    setIsSubmitting(true);
    try {
      const res = await api.initiateGoogleLink(hasPassword ? password : undefined);
      window.location.assign(res.authorization_url);
    } catch (err: unknown) {
      if (err instanceof ApiError) {
        setActionError(err.message);
      } else {
        setActionError("Unable to initiate Google account linking.");
      }
      setIsSubmitting(false);
    }
  };

  const handleDisconnectGoogle = async () => {
    setActionError(null);
    setActionSuccess(null);
    setIsSubmitting(true);
    try {
      await api.unlinkGoogle();
      setGoogleConnected(false);
      setActionSuccess("Google account disconnected.");
    } catch (err: unknown) {
      if (err instanceof ApiError) {
        setActionError(err.message);
      } else {
        setActionError("Unable to disconnect Google account.");
      }
    } finally {
      setIsSubmitting(false);
    }
  };

  if (loading || !user) {
    return (
      <main className="mx-auto max-w-3xl px-4 py-8 sm:px-6 lg:px-8">
        <div className="h-40 animate-pulse rounded-xl border border-border bg-card" />
      </main>
    );
  }

  const displayedError = actionError ?? oauthError;

  return (
    <main className="mx-auto max-w-3xl px-4 py-8 sm:px-6 lg:px-8">
      <div className="mb-6 flex items-center gap-3">
        <ShieldCheck className="h-6 w-6 text-foreground" />
        <div>
          <h1 className="text-2xl font-bold tracking-tight text-foreground">Account Security</h1>
          <p className="text-sm text-muted-foreground">
            Manage authentication methods for {user.email}
          </p>
        </div>
      </div>

      {displayedError && (
        <div
          role="alert"
          className="mb-5 rounded-lg border border-destructive/30 bg-destructive/10 p-3.5 text-sm font-medium text-destructive"
        >
          {displayedError}
        </div>
      )}

      {actionSuccess && (
        <div
          role="status"
          className="mb-5 flex items-center gap-2 rounded-lg border border-emerald-500/30 bg-emerald-500/10 p-3.5 text-sm font-medium text-emerald-700 dark:text-emerald-300"
        >
          <CheckCircle2 className="h-4 w-4 shrink-0" />
          <span>{actionSuccess}</span>
        </div>
      )}

      <section className="rounded-xl border border-border bg-card p-6 shadow-xs">
        <div className="flex flex-col gap-4 sm:flex-row sm:items-center sm:justify-between">
          <div>
            <h2 className="text-base font-semibold text-card-foreground">Google Authentication</h2>
            <p className="mt-1 text-sm text-muted-foreground">
              {statusLoading
                ? "Checking connection status..."
                : googleConnected
                  ? "Connected. You can sign in using your Google account."
                  : googleEnabled
                    ? "Not connected. Link your Google account for one-click sign-in."
                    : "Google sign-in is currently disabled on this server."}
            </p>
          </div>
          {!statusLoading && (
            <span
              className={`inline-flex w-fit items-center rounded-full px-2.5 py-0.5 text-xs font-medium ${
                googleConnected
                  ? "bg-emerald-500/15 text-emerald-700 dark:text-emerald-300"
                  : "bg-muted text-muted-foreground"
              }`}
            >
              {googleConnected ? "Connected" : "Not connected"}
            </span>
          )}
        </div>

        {!statusLoading && googleEnabled && !googleConnected && (
          <form
            onSubmit={handleConnectGoogle}
            className="mt-5 space-y-4 border-t border-border pt-5"
          >
            {hasPassword && (
              <div>
                <label
                  htmlFor="link-password"
                  className="mb-1.5 block text-sm font-medium text-foreground"
                >
                  Confirm current password to connect Google
                </label>
                <input
                  id="link-password"
                  type="password"
                  autoComplete="current-password"
                  required
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  placeholder="••••••••"
                  className="h-10 w-full max-w-sm rounded-lg border border-input bg-background px-3.5 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                />
              </div>
            )}
            <Button type="submit" disabled={isSubmitting} className="cursor-pointer">
              {isSubmitting ? "Redirecting to Google..." : "Connect Google"}
            </Button>
          </form>
        )}

        {!statusLoading && googleConnected && (
          <div className="mt-5 border-t border-border pt-5">
            {hasPassword ? (
              <Button
                type="button"
                variant="outline"
                disabled={isSubmitting}
                onClick={handleDisconnectGoogle}
                className="cursor-pointer"
              >
                Disconnect Google
              </Button>
            ) : (
              <p className="text-xs text-muted-foreground">
                This account uses Google sign-in exclusively and cannot disconnect its only
                authentication method.
              </p>
            )}
          </div>
        )}
      </section>
    </main>
  );
}

export default function SecuritySettingsPage() {
  return (
    <Suspense
      fallback={
        <main className="mx-auto max-w-3xl px-4 py-8 sm:px-6 lg:px-8">
          <div className="h-40 animate-pulse rounded-xl border border-border bg-card" />
        </main>
      }
    >
      <SecuritySettingsContent />
    </Suspense>
  );
}
