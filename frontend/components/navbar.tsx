"use client";

import { useState } from "react";
import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { Menu, Shield, X } from "lucide-react";
import { useAuth } from "@/context/auth-context";
import { Button } from "@/components/ui/button";
import { ThemeToggle } from "@/components/theme-toggle";

export function Navbar() {
  const { user, loading, logout } = useAuth();
  const router = useRouter();
  const pathname = usePathname();
  const [mobileMenuOpen, setMobileMenuOpen] = useState(false);

  const handleLogout = async () => {
    setMobileMenuOpen(false);
    await logout();
    router.push("/login");
  };

  const isDashboard = pathname === "/dashboard";
  const isDatasets = pathname?.startsWith("/datasets");
  const isAnalysis = pathname?.startsWith("/analysis");
  const isReports = pathname?.startsWith("/reports");
  const isSecurity = pathname?.startsWith("/settings/security");

  const navItems = [
    { href: "/dashboard", label: "Dashboard", active: isDashboard },
    { href: "/datasets", label: "Datasets", active: isDatasets },
    { href: "/analysis", label: "Analysis", active: isAnalysis },
    { href: "/reports", label: "Reports", active: isReports },
  ];

  return (
    <header className="sticky top-0 z-50 w-full border-b border-border/60 bg-background/95 backdrop-blur supports-[backdrop-filter]:bg-background/60">
      <div className="mx-auto flex h-16 max-w-7xl items-center justify-between gap-2 px-4 sm:px-6 lg:px-8">
        <div className="flex min-w-0 items-center gap-4 lg:gap-8">
          <Link href="/" className="flex shrink-0 items-center gap-2.5">
            <span className="text-xl sm:text-2xl font-bold tracking-tight text-foreground">
              AnalytIQ
            </span>
          </Link>
          {user && (
            <nav
              className="hidden md:flex items-center gap-4 lg:gap-6 text-sm lg:text-base font-medium"
              aria-label="Main Navigation"
            >
              {navItems.map((item) => (
                <Link
                  key={item.href}
                  href={item.href}
                  aria-current={item.active ? "page" : undefined}
                  className={`whitespace-nowrap transition-colors hover:text-foreground ${
                    item.active
                      ? "text-foreground font-semibold"
                      : "text-muted-foreground font-medium"
                  }`}
                >
                  {item.label}
                </Link>
              ))}
            </nav>
          )}
        </div>

        <div className="flex shrink-0 items-center gap-2 sm:gap-3">
          <ThemeToggle />
          {loading ? (
            <div className="h-9 w-24 animate-pulse rounded-lg bg-muted" />
          ) : user ? (
            <>
              <div className="hidden md:flex items-center gap-3 lg:gap-4">
                <Link
                  href="/settings/security"
                  title="Account security"
                  className="max-w-[120px] lg:max-w-[180px] truncate text-sm lg:text-base font-medium text-foreground hover:underline underline-offset-4"
                >
                  {user.display_name}
                </Link>
                <Button
                  variant="outline"
                  size="sm"
                  onClick={handleLogout}
                  className="cursor-pointer whitespace-nowrap"
                >
                  Sign out
                </Button>
              </div>
              <button
                type="button"
                onClick={() => setMobileMenuOpen((prev) => !prev)}
                aria-expanded={mobileMenuOpen}
                aria-controls="mobile-navigation"
                aria-label={mobileMenuOpen ? "Close navigation menu" : "Open navigation menu"}
                className="inline-flex md:hidden h-9 w-9 items-center justify-center rounded-md border border-border bg-background text-foreground transition-colors hover:bg-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              >
                {mobileMenuOpen ? (
                  <X className="h-5 w-5" aria-hidden="true" />
                ) : (
                  <Menu className="h-5 w-5" aria-hidden="true" />
                )}
              </button>
            </>
          ) : (
            <div className="flex items-center gap-1.5 sm:gap-3">
              <Link href="/login">
                <Button variant="ghost" size="sm" className="cursor-pointer px-2.5 sm:px-3">
                  Sign in
                </Button>
              </Link>
              <Link href="/register">
                <Button size="sm" className="cursor-pointer px-2.5 sm:px-3">
                  Get Started
                </Button>
              </Link>
            </div>
          )}
        </div>
      </div>

      {user && mobileMenuOpen && (
        <nav
          id="mobile-navigation"
          aria-label="Mobile Navigation"
          className="md:hidden border-t border-border bg-background px-4 py-3 space-y-1"
        >
          {navItems.map((item) => (
            <Link
              key={item.href}
              href={item.href}
              aria-current={item.active ? "page" : undefined}
              onClick={() => setMobileMenuOpen(false)}
              className={`block rounded-md px-3 py-2 text-sm font-medium transition-colors ${
                item.active
                  ? "bg-muted text-foreground font-semibold"
                  : "text-muted-foreground hover:bg-muted/60 hover:text-foreground"
              }`}
            >
              {item.label}
            </Link>
          ))}
          <div className="my-2 border-t border-border pt-2 space-y-1">
            <Link
              href="/settings/security"
              aria-current={isSecurity ? "page" : undefined}
              onClick={() => setMobileMenuOpen(false)}
              className={`flex items-center gap-2 rounded-md px-3 py-2 text-sm font-medium transition-colors ${
                isSecurity
                  ? "bg-muted text-foreground font-semibold"
                  : "text-foreground hover:bg-muted/60"
              }`}
            >
              <Shield className="h-4 w-4 shrink-0 text-muted-foreground" aria-hidden="true" />
              <span className="truncate">Account Security ({user.display_name})</span>
            </Link>
            <Button
              variant="outline"
              size="sm"
              onClick={handleLogout}
              className="w-full justify-center cursor-pointer"
            >
              Sign out
            </Button>
          </div>
        </nav>
      )}
    </header>
  );
}
