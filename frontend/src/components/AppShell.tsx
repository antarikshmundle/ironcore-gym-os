"use client";

import { Cpu, Dumbbell, LayoutDashboard, LogOut, QrCode, Users, type LucideIcon } from "lucide-react";
import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useEffect, type ReactNode } from "react";

import { useAuth } from "@/lib/auth";
import { cx } from "@/lib/format";
import { LiveProvider } from "@/lib/live";
import type { Role } from "@/lib/types";

import { CommandPalette, PaletteButton } from "./CommandPalette";
import { DlqToasts, LiveIndicator } from "./Live";
import { Badge, Spinner } from "./ui";

interface NavItem {
  href: string;
  label: Record<"staff" | "member", string>;
  icon: LucideIcon;
  roles: Role[];
}

const NAV: NavItem[] = [
  { href: "/", label: { staff: "Dashboard", member: "Home" }, icon: LayoutDashboard, roles: ["owner", "trainer", "member"] },
  { href: "/checkin", label: { staff: "Check-in", member: "My Pass" }, icon: QrCode, roles: ["owner", "trainer", "member"] },
  { href: "/members", label: { staff: "Members", member: "Members" }, icon: Users, roles: ["owner", "trainer"] },
  { href: "/workouts", label: { staff: "Workouts", member: "Workouts" }, icon: Dumbbell, roles: ["owner", "trainer", "member"] },
  { href: "/system", label: { staff: "System", member: "System" }, icon: Cpu, roles: ["owner", "trainer"] },
];

function Logo() {
  return (
    <Link href="/" className="flex items-center gap-2.5">
      <span className="grid size-8 place-items-center rounded-md bg-accent font-display text-xl text-black">IC</span>
      <span className="font-display text-3xl leading-none tracking-wider text-white">IronCore</span>
    </Link>
  );
}

export function AppShell({ children }: { children: ReactNode }) {
  const { user, loading, isStaff, logout } = useAuth();
  const pathname = usePathname();
  const router = useRouter();
  const isLogin = pathname === "/login";

  useEffect(() => {
    if (!loading && !user && !isLogin) router.replace("/login");
  }, [loading, user, isLogin, router]);

  if (isLogin) return <>{children}</>;
  if (loading || !user) {
    return (
      <div className="grid min-h-dvh place-items-center">
        <Spinner label="Loading IronCore…" />
      </div>
    );
  }

  const items = NAV.filter((n) => n.roles.includes(user.role));
  const audience = isStaff ? "staff" : "member";
  const isActive = (href: string) => (href === "/" ? pathname === "/" : pathname.startsWith(href));

  return (
    // One event stream per signed-in user; a new login gets a fresh one.
    <LiveProvider key={user.user_id}>
    <div className="min-h-dvh md:grid md:grid-cols-[232px_1fr]">
      {/* Sidebar (desktop) */}
      <aside className="sticky top-0 hidden h-dvh flex-col border-r border-line bg-[#0c0c0e] md:flex">
        <div className="px-5 pb-5 pt-6">
          <Logo />
        </div>
        <div className="px-3 pb-4">
          <PaletteButton />
        </div>
        <nav className="flex-1 space-y-0.5 px-3">
          {items.map(({ href, label, icon: Icon }) => (
            <Link
              key={href}
              href={href}
              className={cx(
                "group flex items-center gap-3 rounded-lg px-3 py-2.5 text-sm font-medium transition-colors",
                isActive(href) ? "bg-raised text-white" : "text-zinc-400 hover:bg-raised/60 hover:text-white",
              )}
            >
              <Icon className={cx("size-4", isActive(href) ? "text-accent" : "text-zinc-500 group-hover:text-zinc-300")} />
              {label[audience]}
              {isActive(href) && <span className="ml-auto h-4 w-0.5 rounded-full bg-accent" />}
            </Link>
          ))}
        </nav>
        <div className="px-5 pb-3">
          <LiveIndicator />
        </div>
        <div className="border-t border-line p-4">
          <div className="mb-3 flex items-center gap-3">
            <div className="grid size-9 place-items-center rounded-full border border-line bg-raised text-sm font-semibold uppercase text-white">
              {(user.member_name ?? user.username).slice(0, 2)}
            </div>
            <div className="min-w-0">
              <p className="truncate text-sm font-medium text-white">{user.member_name ?? user.username}</p>
              <Badge tone={user.role === "owner" ? "accent" : user.role === "trainer" ? "sky" : "zinc"}>{user.role}</Badge>
            </div>
          </div>
          <button
            onClick={() => void logout()}
            className="flex w-full items-center gap-2 rounded-lg px-2 py-2 text-sm text-zinc-500 transition-colors hover:bg-raised hover:text-white"
          >
            <LogOut className="size-4" /> Sign out
          </button>
        </div>
      </aside>

      {/* Top bar (mobile) */}
      <header className="sticky top-0 z-20 border-b border-line bg-ink/90 backdrop-blur md:hidden">
        <div className="flex items-center justify-between px-4 py-3">
          <Logo />
          <div className="flex items-center gap-1">
            <LiveIndicator className="mr-1" />
            <PaletteButton compact />
            <button onClick={() => void logout()} aria-label="Sign out" className="rounded-md p-2 text-zinc-400 hover:text-white">
              <LogOut className="size-5" />
            </button>
          </div>
        </div>
        <nav className="flex gap-1 overflow-x-auto px-3 pb-2">
          {items.map(({ href, label, icon: Icon }) => (
            <Link
              key={href}
              href={href}
              className={cx(
                "flex shrink-0 items-center gap-1.5 rounded-md px-3 py-1.5 text-xs font-semibold",
                isActive(href) ? "bg-accent text-black" : "bg-raised text-zinc-400",
              )}
            >
              <Icon className="size-3.5" /> {label[audience]}
            </Link>
          ))}
        </nav>
      </header>

      <main className="mx-auto w-full max-w-[1400px] px-4 py-6 md:px-8 md:py-8">{children}</main>
      {isStaff && <DlqToasts />}
      <CommandPalette />
    </div>
    </LiveProvider>
  );
}

/** Shown when a member opens a staff-only page by URL. The API would answer 403 anyway. */
export function StaffOnly({ children }: { children: ReactNode }) {
  const { isStaff } = useAuth();
  if (isStaff) return <>{children}</>;
  return (
    <div className="grid place-items-center py-24 text-center">
      <p className="font-display text-5xl text-white">Staff only</p>
      <p className="mt-2 text-sm text-zinc-500">This area is for owners and trainers.</p>
      <Link href="/" className="mt-6 text-sm font-semibold text-accent hover:underline">
        Back home
      </Link>
    </div>
  );
}
