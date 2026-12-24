"use client";

import { Send } from "lucide-react";
import { useState } from "react";

import { BiometricTerminal } from "@/components/BiometricTerminal";
import { Kiosk } from "@/components/Kiosk";
import { MemberPicker } from "@/components/MemberPicker";
import { QrPass } from "@/components/QrPass";
import { Button, Card, Empty, PageHeader, Segmented } from "@/components/ui";
import { useAuth } from "@/lib/auth";
import type { MemberListItem } from "@/lib/types";

export default function CheckinPage() {
  const { isStaff, user } = useAuth();

  if (!isStaff) {
    return (
      <>
        <PageHeader eyebrow="My pass" title="Check in" subtitle="Hold this up to the front-desk scanner. It rotates on its own." />
        <Card className="mx-auto max-w-md">
          <QrPass memberId={user!.member_id!} />
        </Card>
      </>
    );
  }
  return <StaffCheckin />;
}

type Mode = "qr" | "biometric";

const HEADERS: Record<Mode, { eyebrow: string; subtitle: string }> = {
  qr: {
    eyebrow: "KV store · rotating single-use tokens",
    subtitle: "Scan a member's pass. Scanning the same code twice shows the replay protection.",
  },
  biometric: {
    eyebrow: "engine/biometric.py · device secret · TTL dedupe",
    subtitle: "Enroll a finger, then tap the sensor. Tap twice quickly to see the double-tap dedupe; watch occupancy update over SSE.",
  },
};

/** Staff view: the QR kiosk or the fingerprint terminal simulator. */
function StaffCheckin() {
  const [mode, setMode] = useState<Mode>("qr");
  return (
    <>
      <PageHeader
        eyebrow={HEADERS[mode].eyebrow}
        title="Check-in"
        subtitle={HEADERS[mode].subtitle}
        actions={
          <Segmented<Mode>
            options={[
              { value: "qr", label: "QR kiosk" },
              { value: "biometric", label: "Biometric terminal" },
            ]}
            value={mode}
            onChange={setMode}
          />
        }
      />
      {mode === "qr" ? <QrCheckin /> : <BiometricTerminal />}
    </>
  );
}

/**
 * The kiosk on the left and, on the right, a member's pass for
 * demonstrating the whole flow in one browser (in real use the pass is on the
 * member's phone).
 */
function QrCheckin() {
  const [member, setMember] = useState<MemberListItem | null>(null);
  const [token, setToken] = useState<string | null>(null);
  const [prefill, setPrefill] = useState<{ token: string; nonce: number } | null>(null);

  return (
    <>
      <div className="grid gap-5 xl:grid-cols-[1fr_400px]">
        <Kiosk prefill={prefill} />
        <Card eyebrow="Demo: the member's phone" title="Member pass">
          <MemberPicker value={member} onChange={setMember} placeholder="Pick a member to issue a pass…" />
          <div className="mt-5">
            {member ? (
              member.membership_status === "active" ? (
                <>
                  <QrPass key={member.id} memberId={member.id} onToken={setToken} />
                  <Button
                    variant="outline"
                    className="mt-5 w-full"
                    disabled={!token}
                    onClick={() => token && setPrefill({ token, nonce: Date.now() })}
                  >
                    <Send className="size-4" /> Send current code to kiosk
                  </Button>
                  <p className="mt-2 text-center text-xs text-zinc-600">
                    Then press “Replay last code” on the kiosk to see the replay rejected.
                  </p>
                </>
              ) : (
                <QrPass key={member.id} memberId={member.id} />
              )
            ) : (
              <Empty title="No member selected" hint="Issue a pass here, then scan it with the kiosk (or with a phone camera)." />
            )}
          </div>
        </Card>
      </div>
    </>
  );
}
