"use client";

import { Dumbbell, Scale, Trophy } from "lucide-react";
import { useSearchParams } from "next/navigation";
import { Suspense, useEffect, useMemo, useState, type FormEvent } from "react";

import { MemberPicker } from "@/components/MemberPicker";
import { Badge, Button, Card, Empty, ErrorNote, Field, Input, PageHeader, Segmented, Spinner } from "@/components/ui";
import { api, post } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { cx, dateTime, epley, kg, shortDate } from "@/lib/format";
import { useAction, usePoll } from "@/lib/hooks";
import type { MemberListItem, Workout, WorkoutHistory } from "@/lib/types";

const EXERCISES = ["bench press", "back squat", "deadlift", "overhead press", "front squat", "barbell row", "pull-up"];

export default function WorkoutsPage() {
  return (
    <Suspense fallback={<Spinner />}>
      <Workouts />
    </Suspense>
  );
}

function Workouts() {
  const { user, isStaff } = useAuth();
  const params = useSearchParams();
  const [picked, setPicked] = useState<MemberListItem | null>(null);

  // Staff can open a member from the Members page (?member=ID)
  useEffect(() => {
    const id = params.get("member");
    if (isStaff && id) api<MemberListItem>(`/members/${id}`).then(setPicked).catch(() => {});
  }, [params, isStaff]);

  const memberId = isStaff ? picked?.id ?? null : user!.member_id;

  return (
    <>
      <PageHeader
        eyebrow="Epley 1RM · PR detection"
        title="Workouts & PRs"
        subtitle="Log a set. The backend estimates your one-rep max and flags a PR when you beat your best."
        actions={isStaff && <div className="w-72"><MemberPicker value={picked} onChange={setPicked} placeholder="Choose a member…" /></div>}
      />
      {memberId ? (
        <Tracker key={memberId} memberId={memberId} />
      ) : (
        <Card>
          <Empty icon={<Dumbbell className="size-8" />} title="Choose a member" hint="Pick a member above to log and review their training." />
        </Card>
      )}
    </>
  );
}

function Tracker({ memberId }: { memberId: number }) {
  const history = usePoll(() => api<WorkoutHistory>(`/members/${memberId}/workouts`), null);
  const [result, setResult] = useState<Workout | null>(null);

  return (
    <div className="grid gap-5 lg:grid-cols-[380px_1fr]">
      <div className="space-y-5">
        <LogForm
          memberId={memberId}
          onLogged={(w) => {
            setResult(w);
            void history.refresh();
          }}
        />
        {result && <ResultBanner w={result} />}
        <BodyweightCard workouts={history.data?.workouts ?? []} />
      </div>
      <div className="space-y-5">
        <Card eyebrow="best estimated 1RM per lift" title="Personal bests">
          {history.loading && !history.data ? (
            <Spinner />
          ) : history.data?.personal_bests.length ? (
            <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
              {history.data.personal_bests.map((pb) => (
                <div key={pb.exercise} className="rounded-lg border border-line bg-raised/40 p-4">
                  <p className="truncate text-xs font-semibold uppercase tracking-wider text-zinc-500">{pb.exercise}</p>
                  <p className="tabular mt-1 font-display text-4xl leading-none text-white">{pb.est_1rm_kg.toFixed(1)}</p>
                  <p className="mt-1 text-xs text-zinc-500">
                    kg e1RM · {pb.weight_kg}×{pb.reps} · {shortDate(pb.performed_at)}
                  </p>
                </div>
              ))}
            </div>
          ) : (
            <Empty icon={<Trophy className="size-6" />} title="No lifts yet" hint="Log a set to set your first PR." />
          )}
        </Card>

        <Card title="History" eyebrow="workouts" padded={false}>
          <ErrorNote message={history.error} />
          {history.data?.workouts.length ? (
            <div className="max-h-[520px] overflow-y-auto">
              <table className="w-full text-sm">
                <thead className="sticky top-0 bg-panel">
                  <tr className="border-b border-line text-left text-[11px] uppercase tracking-[0.12em] text-zinc-500">
                    <th className="px-5 py-2.5 font-semibold">When</th>
                    <th className="px-3 py-2.5 font-semibold">Exercise</th>
                    <th className="px-3 py-2.5 font-semibold">Set</th>
                    <th className="px-5 py-2.5 text-right font-semibold">e1RM</th>
                  </tr>
                </thead>
                <tbody>
                  {history.data.workouts.map((w) => (
                    <tr key={w.id} className={cx("border-b border-line/50 last:border-0", w.id === result?.id && "bg-accent/5")}>
                      <td className="px-5 py-2.5 text-xs text-zinc-500">{dateTime(w.performed_at)}</td>
                      <td className="px-3 py-2.5 capitalize text-zinc-200">
                        {w.kind === "lift" ? w.exercise : <span className="flex items-center gap-1.5 text-zinc-400"><Scale className="size-3.5" /> body weight</span>}
                      </td>
                      <td className="tabular px-3 py-2.5 text-zinc-300">{w.kind === "lift" ? `${w.weight_kg} kg × ${w.reps}` : kg(w.body_weight_kg)}</td>
                      <td className="px-5 py-2.5 text-right">
                        <span className="tabular text-zinc-300">{w.est_1rm_kg ? w.est_1rm_kg.toFixed(1) : "–"}</span>
                        {w.is_pr && <Badge tone="accent" className="ml-2">PR</Badge>}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : (
            !history.loading && <Empty title="Nothing logged yet" />
          )}
        </Card>
      </div>
    </div>
  );
}

function LogForm({ memberId, onLogged }: { memberId: number; onLogged: (w: Workout) => void }) {
  const [kind, setKind] = useState<"lift" | "bodyweight">("lift");
  const [exercise, setExercise] = useState("bench press");
  const [weight, setWeight] = useState("");
  const [reps, setReps] = useState("5");
  const [bw, setBw] = useState("");
  const log = useAction(async () =>
    post<Workout>("/workouts", kind === "lift"
      ? { member_id: memberId, kind, exercise, weight_kg: Number(weight), reps: Number(reps) }
      : { member_id: memberId, kind, body_weight_kg: Number(bw) }),
  );
  const preview = kind === "lift" && Number(weight) > 0 && Number(reps) > 0 ? epley(Number(weight), Number(reps)) : null;

  return (
    <Card title="Log a set" eyebrow="POST /workouts" action={<Segmented value={kind} onChange={setKind} options={[{ value: "lift", label: "Lift" }, { value: "bodyweight", label: "Body wt" }]} />}>
      <form
        className="space-y-3"
        onSubmit={async (e: FormEvent) => {
          e.preventDefault();
          const w = await log.run();
          if (w) {
            onLogged(w);
            if (kind === "lift") setWeight("");
            else setBw("");
          }
        }}
      >
        {kind === "lift" ? (
          <>
            <Field label="Exercise">
              <Input list="exercises" value={exercise} onChange={(e) => setExercise(e.target.value)} required />
              <datalist id="exercises">
                {EXERCISES.map((x) => (
                  <option key={x} value={x} />
                ))}
              </datalist>
            </Field>
            <div className="grid grid-cols-2 gap-3">
              <Field label="Weight (kg)">
                <Input type="number" step="0.5" min="0.5" value={weight} onChange={(e) => setWeight(e.target.value)} required className="tabular text-lg" />
              </Field>
              <Field label="Reps">
                <Input type="number" min="1" max="100" value={reps} onChange={(e) => setReps(e.target.value)} required className="tabular text-lg" />
              </Field>
            </div>
            <p className="tabular text-xs text-zinc-500">
              Estimated 1RM: <span className="font-semibold text-zinc-200">{preview ? `${preview.toFixed(1)} kg` : "–"}</span>
              <span className="text-zinc-600"> · w × (1 + reps/30)</span>
            </p>
          </>
        ) : (
          <Field label="Body weight (kg)">
            <Input type="number" step="0.1" min="20" value={bw} onChange={(e) => setBw(e.target.value)} required className="tabular text-lg" />
          </Field>
        )}
        <ErrorNote message={log.error} />
        <Button type="submit" className="w-full" size="lg" loading={log.busy}>
          <Dumbbell className="size-4" /> Log {kind === "lift" ? "set" : "weigh-in"}
        </Button>
      </form>
    </Card>
  );
}

function ResultBanner({ w }: { w: Workout }) {
  if (w.kind !== "lift") {
    return <div className="animate-pop rounded-xl border border-line bg-panel p-4 text-sm text-zinc-300">Weigh-in saved: {kg(w.body_weight_kg)}</div>;
  }
  if (!w.is_pr) {
    return (
      <div key={w.id} className="animate-pop rounded-xl border border-line bg-panel p-4">
        <p className="text-sm text-zinc-300">
          Logged {w.weight_kg} kg × {w.reps} · e1RM {w.est_1rm_kg?.toFixed(1)} kg
        </p>
        <p className="mt-1 text-xs text-zinc-500">Not a PR this time. Keep stacking sessions.</p>
      </div>
    );
  }
  const gain = w.previous_best_1rm_kg != null && w.est_1rm_kg != null ? w.est_1rm_kg - w.previous_best_1rm_kg : null;
  return (
    <div key={w.id} className="animate-pop relative overflow-hidden rounded-xl border border-accent bg-accent p-5 text-black">
      <Trophy className="absolute -right-3 -top-3 size-24 opacity-15" />
      <p className="font-display text-6xl leading-none tracking-wide">New PR</p>
      <p className="mt-1 text-sm font-semibold capitalize">
        {w.exercise}: {w.weight_kg} kg × {w.reps}
      </p>
      <p className="tabular mt-2 text-sm">
        e1RM {w.est_1rm_kg?.toFixed(1)} kg{gain != null ? ` (+${gain.toFixed(1)} kg over ${w.previous_best_1rm_kg?.toFixed(1)})` : " (first one on record)"}
      </p>
    </div>
  );
}

function BodyweightCard({ workouts }: { workouts: Workout[] }) {
  const points = useMemo(
    () => workouts.filter((w) => w.kind === "bodyweight" && w.body_weight_kg).map((w) => ({ t: new Date(w.performed_at).getTime(), v: w.body_weight_kg! })).reverse(),
    [workouts],
  );
  if (points.length < 2) return null;
  const w = 320;
  const h = 80;
  const minV = Math.min(...points.map((p) => p.v)) - 0.5;
  const maxV = Math.max(...points.map((p) => p.v)) + 0.5;
  const minT = points[0].t;
  const spanT = points[points.length - 1].t - minT || 1;
  const xy = points.map((p) => [((p.t - minT) / spanT) * w, h - ((p.v - minV) / (maxV - minV)) * h] as const);
  const line = xy.map(([x, y], i) => `${i ? "L" : "M"}${x.toFixed(1)},${y.toFixed(1)}`).join("");
  const delta = points[points.length - 1].v - points[0].v;
  return (
    <Card eyebrow="trend" title="Body weight" action={<span className={cx("tabular text-sm font-semibold", delta <= 0 ? "text-accent" : "text-amber-400")}>{delta > 0 ? "+" : ""}{delta.toFixed(1)} kg</span>}>
      <svg viewBox={`-4 -4 ${w + 8} ${h + 8}`} className="h-24 w-full" preserveAspectRatio="none">
        <path d={`${line}L${w},${h + 4}L0,${h + 4}Z`} fill="var(--color-accent)" opacity="0.08" />
        <path d={line} fill="none" stroke="var(--color-accent)" strokeWidth="2" vectorEffect="non-scaling-stroke" />
      </svg>
      <div className="mt-2 flex justify-between text-xs text-zinc-500">
        <span>{kg(points[0].v)}</span>
        <span className="tabular text-white">{kg(points[points.length - 1].v)}</span>
      </div>
    </Card>
  );
}
