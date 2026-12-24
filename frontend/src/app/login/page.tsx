"use client";

import { ArrowRight, KeyRound } from "lucide-react";
import { useRouter } from "next/navigation";
import { useEffect, useState, type FormEvent } from "react";

import { Button, ErrorNote, Field, Input } from "@/components/ui";
import { ApiError } from "@/lib/api";
import { useAuth } from "@/lib/auth";

const DEMO = [
  { username: "owner", password: "ironcore-owner", role: "Owner", note: "everything" },
  { username: "trainer", password: "ironcore-trainer", role: "Trainer", note: "kiosk, members, system" },
  { username: "member", password: "ironcore-member", role: "Member", note: "own pass & workouts" },
];

export default function LoginPage() {
  const { login, user } = useAuth();
  const router = useRouter();
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (user) router.replace("/");
  }, [user, router]);

  async function submit(u = username, p = password, e?: FormEvent) {
    e?.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await login(u, p);
      router.replace("/");
    } catch (err) {
      setError(err instanceof ApiError ? err.detail : String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="grid min-h-dvh lg:grid-cols-[1.1fr_1fr]">
      {/* Brand panel */}
      <div className="relative hidden overflow-hidden border-r border-line bg-[#0c0c0e] lg:block">
        <div
          className="absolute inset-0 opacity-[0.07]"
          style={{
            backgroundImage: "linear-gradient(#fff 1px, transparent 1px), linear-gradient(90deg, #fff 1px, transparent 1px)",
            backgroundSize: "48px 48px",
          }}
        />
        <div className="relative flex h-full flex-col justify-between p-12">
          <span className="grid size-10 place-items-center rounded-md bg-accent font-display text-2xl text-black">IC</span>
          <div>
            <p className="mb-4 text-xs font-semibold uppercase tracking-[0.3em] text-accent">Gym operating system</p>
            <h1 className="font-display text-[9rem] leading-[0.85] tracking-wide text-white">
              Iron
              <br />
              Core
            </h1>
            <p className="mt-6 max-w-md text-sm leading-relaxed text-zinc-400">
              Check-ins, billing, churn and PRs on engines built from scratch: a Redis-style KV store, a Kafka-style
              event log, and a churn model in plain Python.
            </p>
          </div>
          <p className="font-mono text-xs text-zinc-600">kv_server · event_broker · analytics · sqlite</p>
        </div>
      </div>

      {/* Form */}
      <div className="flex items-center justify-center p-6">
        <div className="w-full max-w-sm">
          <h2 className="font-display text-5xl tracking-wide text-white">Sign in</h2>
          <p className="mb-8 mt-1 text-sm text-zinc-500">Use your IronCore account.</p>

          <form onSubmit={(e) => void submit(username, password, e)} className="space-y-4">
            <Field label="Username">
              <Input autoFocus autoComplete="username" value={username} onChange={(e) => setUsername(e.target.value)} required />
            </Field>
            <Field label="Password">
              <Input type="password" autoComplete="current-password" value={password} onChange={(e) => setPassword(e.target.value)} required />
            </Field>
            <ErrorNote message={error} />
            <Button type="submit" size="lg" className="w-full" loading={busy}>
              Sign in <ArrowRight className="size-4" />
            </Button>
          </form>

          <div className="mt-10">
            <p className="mb-3 flex items-center gap-2 text-[11px] font-semibold uppercase tracking-[0.14em] text-zinc-500">
              <KeyRound className="size-3.5" /> Demo accounts (local only)
            </p>
            <div className="space-y-2">
              {DEMO.map((d) => (
                <button
                  key={d.username}
                  type="button"
                  disabled={busy}
                  onClick={() => {
                    setUsername(d.username);
                    setPassword(d.password);
                    void submit(d.username, d.password);
                  }}
                  className="flex w-full items-center justify-between rounded-lg border border-line bg-panel px-4 py-3 text-left transition-colors hover:border-accent/50"
                >
                  <span>
                    <span className="block text-sm font-semibold text-white">{d.role}</span>
                    <span className="font-mono text-xs text-zinc-500">
                      {d.username} / {d.password}
                    </span>
                  </span>
                  <span className="text-xs text-zinc-500">{d.note}</span>
                </button>
              ))}
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}
