"use client";

/**
 * Ctrl+K / ⌘K command palette: jump to any page, or search members,
 * workouts and the audit log through GET /search (our BM25 engine).
 *
 * Keyboard: ↑ ↓ move, Enter opens, Esc closes, Ctrl+K toggles. Typing is
 * debounced and stale responses are dropped (each keystroke aborts the
 * previous request), so results never flicker back to an older query.
 */

import {
  ArrowRight,
  Cpu,
  CornerDownLeft,
  Dumbbell,
  LayoutDashboard,
  QrCode,
  ScrollText,
  Search,
  User,
  Users,
  type LucideIcon,
} from "lucide-react";
import { useRouter } from "next/navigation";
import { Fragment, useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";

import { api, ApiError } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { cx } from "@/lib/format";
import { useDebounced } from "@/lib/hooks";
import type { SearchResponse, SearchResult } from "@/lib/types";

interface Item {
  key: string;
  group: string;
  icon: LucideIcon;
  title: string;
  subtitle?: string;
  url: string;
  terms?: string[];
}

const PAGES: { title: string; url: string; icon: LucideIcon; staff: boolean; words: string }[] = [
  { title: "Dashboard", url: "/", icon: LayoutDashboard, staff: false, words: "home floor occupancy churn heatmap live" },
  { title: "Check-in", url: "/checkin", icon: QrCode, staff: false, words: "kiosk scan qr pass" },
  { title: "Members", url: "/members", icon: Users, staff: true, words: "billing invoices plans freeze" },
  { title: "Workouts", url: "/workouts", icon: Dumbbell, staff: false, words: "pr lifts training log" },
  { title: "System", url: "/system", icon: Cpu, staff: true, words: "broker kv dlq audit lag internals" },
];

const KIND: Record<SearchResult["kind"], { group: string; icon: LucideIcon }> = {
  member: { group: "Members", icon: User },
  workout: { group: "Workouts", icon: Dumbbell },
  audit: { group: "Audit log", icon: ScrollText },
};

/** Bold the words that start with a matched index term ("squat" also marks "squats"). */
function highlight(text: string, terms: string[] | undefined): ReactNode {
  if (!terms?.length) return text;
  const parts = text.split(/([^\p{L}\p{N}]+)/u);
  return parts.map((part, i) => {
    const plain = part.normalize("NFKD").replace(/\p{M}/gu, "").toLowerCase();
    return plain && terms.some((t) => plain.startsWith(t)) ? (
      <mark key={i} className="rounded-sm bg-accent/20 px-0.5 text-accent">
        {part}
      </mark>
    ) : (
      <Fragment key={i}>{part}</Fragment>
    );
  });
}

export function CommandPalette() {
  const { isStaff } = useAuth();
  const router = useRouter();
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [active, setActive] = useState(0);
  const [results, setResults] = useState<SearchResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);
  const listRef = useRef<HTMLUListElement>(null);
  const restoreFocus = useRef<HTMLElement | null>(null);
  const debounced = useDebounced(query, 140);
  const isMac = typeof navigator !== "undefined" && /Mac|iPhone|iPad/.test(navigator.platform);

  const close = useCallback(() => {
    setOpen(false);
    restoreFocus.current?.focus?.();
  }, []);

  // Global shortcut, plus a custom event so buttons elsewhere can open it.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        setOpen((o) => {
          if (!o) restoreFocus.current = document.activeElement as HTMLElement | null;
          return !o;
        });
      }
    };
    const onOpen = () => {
      restoreFocus.current = document.activeElement as HTMLElement | null;
      setOpen(true);
    };
    window.addEventListener("keydown", onKey);
    window.addEventListener("ironcore:palette", onOpen);
    return () => {
      window.removeEventListener("keydown", onKey);
      window.removeEventListener("ironcore:palette", onOpen);
    };
  }, []);

  useEffect(() => {
    if (open) {
      setQuery("");
      setResults(null);
      setError(null);
      setActive(0);
      window.setTimeout(() => inputRef.current?.focus(), 0);
    }
  }, [open]);

  // Live search: one request per settled query; a newer query aborts the older one.
  useEffect(() => {
    const q = debounced.trim();
    if (!open || !q) {
      setResults(null);
      setLoading(false);
      return;
    }
    const ctl = new AbortController();
    setLoading(true);
    api<SearchResponse>(`/search?q=${encodeURIComponent(debounced)}&limit=12`, { signal: ctl.signal })
      .then((r) => {
        setResults(r);
        setError(null);
      })
      .catch((err) => {
        if ((err as Error).name !== "AbortError") setError(err instanceof ApiError ? err.detail : String(err));
      })
      .finally(() => {
        if (!ctl.signal.aborted) setLoading(false);
      });
    return () => ctl.abort();
  }, [debounced, open]);

  const items = useMemo<Item[]>(() => {
    const q = query.trim().toLowerCase();
    const pages = PAGES.filter((p) => isStaff || !p.staff)
      .filter((p) => !q || `${p.title} ${p.words}`.toLowerCase().split(/\s+/).some((w) => w.startsWith(q.split(/\s+/).pop()!)))
      .map<Item>((p) => ({ key: `page:${p.url}`, group: "Go to", icon: p.icon, title: p.title, url: p.url }));
    const found = (results?.results ?? []).map<Item>((r) => ({
      key: r.id,
      group: KIND[r.kind]?.group ?? r.kind,
      icon: KIND[r.kind]?.icon ?? Search,
      title: r.title,
      subtitle: r.subtitle,
      url: r.url,
      terms: r.terms,
    }));
    // Search hits first once the user has typed something; pages first otherwise.
    return q ? [...found, ...pages] : pages;
  }, [query, results, isStaff]);

  useEffect(() => setActive(0), [results, query]);

  useEffect(() => {
    listRef.current?.querySelector(`[data-index="${active}"]`)?.scrollIntoView({ block: "nearest" });
  }, [active]);

  const go = (item: Item | undefined) => {
    if (!item) return;
    setOpen(false);
    router.push(item.url);
  };

  const onKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === "ArrowDown") {
      e.preventDefault();
      setActive((i) => (items.length ? (i + 1) % items.length : 0));
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      setActive((i) => (items.length ? (i - 1 + items.length) % items.length : 0));
    } else if (e.key === "Enter") {
      e.preventDefault();
      go(items[active]);
    } else if (e.key === "Escape") {
      e.preventDefault();
      close();
    } else if (e.key === "Tab") {
      e.preventDefault(); // keep focus inside the dialog
    }
  };

  if (!open) return null;

  let lastGroup = "";
  return (
    <div className="fixed inset-0 z-[60] flex items-start justify-center bg-black/70 px-4 pt-[12vh] backdrop-blur-sm" onMouseDown={close}>
      <div
        role="dialog"
        aria-modal="true"
        aria-label="Search and jump"
        className="w-full max-w-xl animate-pop overflow-hidden rounded-2xl border border-line bg-panel shadow-[0_30px_80px_-20px_rgba(0,0,0,0.9)]"
        onMouseDown={(e) => e.stopPropagation()}
        onKeyDown={onKeyDown}
      >
        <div className="flex items-center gap-3 border-b border-line px-4">
          <Search className={cx("size-4 shrink-0", loading ? "animate-pulse text-accent" : "text-zinc-500")} />
          <input
            ref={inputRef}
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder={isStaff ? "Search members, workouts, audit log… or jump to a page" : "Search your workouts… or jump to a page"}
            className="h-14 w-full bg-transparent text-[15px] text-white placeholder:text-zinc-600 focus:outline-none"
            role="combobox"
            aria-expanded="true"
            aria-controls="palette-list"
            aria-activedescendant={items[active] ? `palette-${active}` : undefined}
            autoComplete="off"
            spellCheck={false}
          />
          <kbd className="hidden rounded border border-line px-1.5 py-0.5 font-mono text-[10px] text-zinc-500 sm:block">Esc</kbd>
        </div>

        <ul ref={listRef} id="palette-list" role="listbox" className="max-h-[56vh] overflow-y-auto py-2">
          {error && <li className="px-4 py-3 text-sm text-red-400">{error}</li>}
          {items.map((item, i) => {
            const header = item.group !== lastGroup ? item.group : null;
            lastGroup = item.group;
            const Icon = item.icon;
            return (
              <Fragment key={item.key}>
                {header && <li className="px-4 pb-1 pt-3 text-[10px] font-semibold uppercase tracking-[0.16em] text-zinc-600">{header}</li>}
                <li
                  id={`palette-${i}`}
                  data-index={i}
                  role="option"
                  aria-selected={i === active}
                  onMouseMove={() => setActive(i)}
                  onClick={() => go(item)}
                  className={cx(
                    "mx-2 flex cursor-pointer items-center gap-3 rounded-lg px-3 py-2.5",
                    i === active ? "bg-raised text-white" : "text-zinc-300",
                  )}
                >
                  <Icon className={cx("size-4 shrink-0", i === active ? "text-accent" : "text-zinc-500")} />
                  <div className="min-w-0 flex-1">
                    <p className="truncate text-sm">{highlight(item.title, item.terms)}</p>
                    {item.subtitle && <p className="truncate text-xs text-zinc-500">{highlight(item.subtitle, item.terms)}</p>}
                  </div>
                  {i === active ? <CornerDownLeft className="size-3.5 shrink-0 text-zinc-500" /> : <ArrowRight className="size-3.5 shrink-0 text-zinc-700" />}
                </li>
              </Fragment>
            );
          })}
          {query.trim() && !loading && results && !results.results.length && !error && (
            <li className="px-4 py-6 text-center text-sm text-zinc-500">No matches for “{query.trim()}”</li>
          )}
        </ul>

        <div className="flex items-center justify-between gap-3 border-t border-line px-4 py-2 text-[11px] text-zinc-600">
          <span className="flex items-center gap-3">
            <span><kbd className="font-mono">↑↓</kbd> move</span>
            <span><kbd className="font-mono">↵</kbd> open</span>
            <span><kbd className="font-mono">{isMac ? "⌘" : "Ctrl"} K</kbd> toggle</span>
          </span>
          <span className="font-mono">{results ? `BM25 · ${results.results.length} hits · ${results.took_ms} ms` : "engine/search_engine.py"}</span>
        </div>
      </div>
    </div>
  );
}

/** A button that opens the palette (for the sidebar and the mobile header). */
export function PaletteButton({ compact = false }: { compact?: boolean }) {
  const isMac = typeof navigator !== "undefined" && /Mac|iPhone|iPad/.test(navigator.platform);
  const open = () => window.dispatchEvent(new Event("ironcore:palette"));
  if (compact) {
    return (
      <button onClick={open} aria-label="Search" className="rounded-md p-2 text-zinc-400 hover:text-white">
        <Search className="size-5" />
      </button>
    );
  }
  return (
    <button
      onClick={open}
      className="flex w-full items-center gap-2 rounded-lg border border-line bg-raised/40 px-3 py-2 text-sm text-zinc-500 transition-colors hover:border-zinc-600 hover:text-zinc-300"
    >
      <Search className="size-4" />
      <span className="flex-1 text-left">Search…</span>
      <kbd className="rounded border border-line px-1.5 font-mono text-[10px]">{isMac ? "⌘K" : "Ctrl K"}</kbd>
    </button>
  );
}
