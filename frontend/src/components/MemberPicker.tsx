"use client";

import { Search, X } from "lucide-react";
import { useEffect, useRef, useState } from "react";

import { api } from "@/lib/api";
import { cx } from "@/lib/format";
import { useDebounced } from "@/lib/hooks";
import type { MemberListItem } from "@/lib/types";

import { Badge, statusTone } from "./ui";

/** Staff-only member search (GET /members?q=). */
export function MemberPicker({ value, onChange, placeholder = "Search members…" }: {
  value: MemberListItem | null;
  onChange: (m: MemberListItem | null) => void;
  placeholder?: string;
}) {
  const [q, setQ] = useState("");
  const [open, setOpen] = useState(false);
  const [results, setResults] = useState<MemberListItem[]>([]);
  const debounced = useDebounced(q, 200);
  const box = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) return;
    const ctrl = new AbortController();
    api<MemberListItem[]>(`/members?limit=8${debounced ? `&q=${encodeURIComponent(debounced)}` : ""}`, { signal: ctrl.signal })
      .then(setResults)
      .catch(() => {});
    return () => ctrl.abort();
  }, [debounced, open]);

  useEffect(() => {
    const close = (e: MouseEvent) => {
      if (box.current && !box.current.contains(e.target as Node)) setOpen(false);
    };
    document.addEventListener("mousedown", close);
    return () => document.removeEventListener("mousedown", close);
  }, []);

  if (value) {
    return (
      <div className="flex h-10 items-center justify-between rounded-lg border border-line bg-raised px-3">
        <span className="truncate text-sm font-medium text-white">{value.full_name}</span>
        <button onClick={() => onChange(null)} className="text-zinc-500 hover:text-white" aria-label="Clear member">
          <X className="size-4" />
        </button>
      </div>
    );
  }
  return (
    <div ref={box} className="relative">
      <Search className="pointer-events-none absolute left-3 top-1/2 size-4 -translate-y-1/2 text-zinc-600" />
      <input
        value={q}
        onChange={(e) => setQ(e.target.value)}
        onFocus={() => setOpen(true)}
        placeholder={placeholder}
        className="h-10 w-full rounded-lg border border-line bg-raised pl-9 pr-3 text-sm text-white placeholder:text-zinc-600 focus:border-accent focus:outline-none"
      />
      {open && results.length > 0 && (
        <ul className="absolute z-30 mt-1 max-h-72 w-full overflow-auto rounded-lg border border-line bg-panel py-1 shadow-2xl">
          {results.map((m) => (
            <li key={m.id}>
              <button
                onClick={() => {
                  onChange(m);
                  setOpen(false);
                  setQ("");
                }}
                className={cx("flex w-full items-center justify-between gap-3 px-3 py-2 text-left text-sm hover:bg-raised")}
              >
                <span className="truncate text-zinc-200">{m.full_name}</span>
                {m.membership_status ? <Badge tone={statusTone(m.membership_status)}>{m.membership_status}</Badge> : <Badge>no plan</Badge>}
              </button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
