"use client";

import { Plus, Search, UserPlus, Users } from "lucide-react";
import { useRouter, useSearchParams } from "next/navigation";
import { Suspense, useState, type FormEvent } from "react";

import { StaffOnly } from "@/components/AppShell";
import { MemberDetail } from "@/components/MemberDetail";
import { Badge, Button, Card, Empty, ErrorNote, Field, Input, PageHeader, Spinner, statusTone } from "@/components/ui";
import { api, post } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { cx, inr, shortDate } from "@/lib/format";
import { useAction, useDebounced, usePoll } from "@/lib/hooks";
import type { Member, MemberListItem, Plan } from "@/lib/types";

export default function MembersPage() {
  return (
    <StaffOnly>
      <Suspense fallback={<Spinner />}>
        <Members />
      </Suspense>
    </StaffOnly>
  );
}

function Members() {
  const router = useRouter();
  const params = useSearchParams();
  const selected = params.get("id") ? Number(params.get("id")) : null;
  const [q, setQ] = useState("");
  const query = useDebounced(q, 200);
  const list = usePoll(
    () => api<MemberListItem[]>(`/members?limit=200${query ? `&q=${encodeURIComponent(query)}` : ""}`),
    15_000,
    query,
  );
  const [creating, setCreating] = useState(false);
  const select = (id: number | null) => router.replace(id ? `/members?id=${id}` : "/members", { scroll: false });

  return (
    <>
      <PageHeader
        eyebrow="SQLite · memberships · invoices"
        title="Members & billing"
        subtitle="Enrol members, freeze plans, and send a payment failure through the event broker to watch it retry."
        actions={
          <Button onClick={() => setCreating((c) => !c)}>
            <UserPlus className="size-4" /> New member
          </Button>
        }
      />
      <div className="grid gap-5 lg:grid-cols-[380px_1fr]">
        <div className="space-y-5">
          {creating && (
            <NewMemberForm
              onCreated={(m) => {
                setCreating(false);
                void list.refresh();
                select(m.id);
              }}
            />
          )}
          <Card padded={false}>
            <div className="border-b border-line p-3">
              <div className="relative">
                <Search className="pointer-events-none absolute left-3 top-1/2 size-4 -translate-y-1/2 text-zinc-600" />
                <Input value={q} onChange={(e) => setQ(e.target.value)} placeholder="Search name or email" className="pl-9" />
              </div>
            </div>
            <ErrorNote message={list.error} />
            {list.loading && !list.data ? (
              <div className="p-5">
                <Spinner />
              </div>
            ) : !list.data?.length ? (
              <Empty icon={<Users className="size-6" />} title="No members found" />
            ) : (
              <ul className="max-h-[65vh] overflow-y-auto">
                {list.data.map((m) => (
                  <li key={m.id}>
                    <button
                      onClick={() => select(m.id)}
                      className={cx(
                        "flex w-full items-center gap-3 border-b border-line/50 px-4 py-3 text-left transition-colors last:border-0",
                        selected === m.id ? "bg-raised" : "hover:bg-raised/50",
                      )}
                    >
                      <span className={cx("h-8 w-0.5 rounded-full", selected === m.id ? "bg-accent" : "bg-transparent")} />
                      <div className="min-w-0 flex-1">
                        <p className="truncate text-sm font-medium text-white">{m.full_name}</p>
                        <p className="truncate text-xs text-zinc-500">
                          {m.plan_name ? `${m.plan_name} · ends ${shortDate(m.membership_end)}` : m.email}
                        </p>
                      </div>
                      <Badge tone={statusTone(m.membership_status)}>{m.membership_status ?? "no plan"}</Badge>
                    </button>
                  </li>
                ))}
              </ul>
            )}
          </Card>
          <PlansCard />
        </div>

        <div>
          {selected ? (
            <MemberDetail key={selected} memberId={selected} onChanged={() => void list.refresh()} />
          ) : (
            <Card>
              <Empty icon={<Users className="size-8" />} title="Select a member" hint="Their membership, invoices and churn score appear here." />
            </Card>
          )}
        </div>
      </div>
    </>
  );
}

function NewMemberForm({ onCreated }: { onCreated: (m: Member) => void }) {
  const { user } = useAuth();
  const [form, setForm] = useState({ full_name: "", email: "", phone: "", username: "", password: "" });
  const set = (k: keyof typeof form) => (e: { target: { value: string } }) => setForm((f) => ({ ...f, [k]: e.target.value }));
  const create = useAction(async () => {
    const m = await post<Member>("/members", { full_name: form.full_name, email: form.email, phone: form.phone || null });
    if (user?.role === "owner" && form.username) {
      await post("/auth/users", { username: form.username, password: form.password, role: "member", member_id: m.id });
    }
    return m;
  });

  return (
    <Card title="New member" eyebrow="POST /members">
      <form
        className="space-y-3"
        onSubmit={async (e: FormEvent) => {
          e.preventDefault();
          const m = await create.run();
          if (m) onCreated(m);
        }}
      >
        <Field label="Full name">
          <Input value={form.full_name} onChange={set("full_name")} required />
        </Field>
        <Field label="Email">
          <Input type="email" value={form.email} onChange={set("email")} required />
        </Field>
        <Field label="Phone (optional)">
          <Input value={form.phone} onChange={set("phone")} />
        </Field>
        {user?.role === "owner" && (
          <div className="grid grid-cols-2 gap-3 rounded-lg border border-line p-3">
            <p className="col-span-2 text-xs text-zinc-500">Optional app login (owner only)</p>
            <Input placeholder="username" value={form.username} onChange={set("username")} />
            <Input placeholder="password (8+)" type="password" value={form.password} onChange={set("password")} minLength={form.username ? 8 : undefined} />
          </div>
        )}
        <ErrorNote message={create.error} />
        <Button type="submit" className="w-full" loading={create.busy}>
          Create member
        </Button>
      </form>
    </Card>
  );
}

function PlansCard() {
  const plans = usePoll(() => api<Plan[]>("/plans"), null);
  const [open, setOpen] = useState(false);
  const [form, setForm] = useState({ name: "", price: "", days: "30", freeze: "7" });
  const create = useAction(async () => {
    await post("/plans", {
      name: form.name,
      price_cents: Math.round(Number(form.price) * 100),
      duration_days: Number(form.days),
      max_freeze_days: Number(form.freeze),
    });
    setOpen(false);
    setForm({ name: "", price: "", days: "30", freeze: "7" });
    await plans.refresh();
  });
  return (
    <Card
      title="Plans"
      eyebrow="POST /plans"
      action={
        <Button variant="ghost" size="sm" onClick={() => setOpen((o) => !o)}>
          <Plus className="size-3.5" /> Add
        </Button>
      }
    >
      {open && (
        <form
          className="mb-4 grid grid-cols-2 gap-2 border-b border-line pb-4"
          onSubmit={(e) => {
            e.preventDefault();
            void create.run();
          }}
        >
          <Input className="col-span-2" placeholder="Plan name" value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })} required />
          <Input type="number" min="0" step="1" placeholder="Price ₹" value={form.price} onChange={(e) => setForm({ ...form, price: e.target.value })} required />
          <Input type="number" min="1" placeholder="Days" value={form.days} onChange={(e) => setForm({ ...form, days: e.target.value })} required />
          <Input type="number" min="0" placeholder="Freeze days" value={form.freeze} onChange={(e) => setForm({ ...form, freeze: e.target.value })} />
          <Button type="submit" loading={create.busy}>Save plan</Button>
          <div className="col-span-2">
            <ErrorNote message={create.error} />
          </div>
        </form>
      )}
      <ul className="space-y-2.5">
        {plans.data?.map((p) => (
          <li key={p.id} className="flex items-baseline justify-between text-sm">
            <span className="text-zinc-300">{p.name}</span>
            <span className="tabular text-zinc-500">
              {inr(p.price_cents)} · {p.duration_days}d · {p.max_freeze_days}d freeze
            </span>
          </li>
        ))}
      </ul>
    </Card>
  );
}
