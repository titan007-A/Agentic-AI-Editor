"use client";

import { RefreshCw, Trash2 } from "lucide-react";
import { useCallback, useEffect, useState } from "react";
import { toast } from "sonner";

import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { api, errorText, type TikTokGateway, type TikTokWay } from "@/lib/api";
import { cn } from "@/lib/utils";

function Row({ label, value, bad }: { label: string; value: string; bad?: boolean }) {
  return (
    <div className="flex justify-between gap-4 py-2">
      <dt className="shrink-0 text-muted-foreground">{label}</dt>
      <dd className={cn("min-w-0 text-right break-words", bad && "text-destructive")}>{value}</dd>
    </div>
  );
}

/** What to do about what the check found, in a line. */
function advice(state: TikTokGateway): string | null {
  if (state.backup?.tiktok && state.tiktok !== true)
    return state.set
      ? "The gateway Mac isn't answering, so TikTok goes through the backup. Nothing to do."
      : null;
  if (state.tunnel === false)
    return "The tunnel to the gateway Mac is down: that Mac may be off, asleep or off Tailscale. On the live Mac: scripts/macos-tiktok-gateway.sh status";
  if (state.tiktok === false)
    return "The tunnel is up but TikTok doesn't answer: the VPN on the gateway Mac is most likely off.";
  return null;
}

const answer = (way: TikTokWay) =>
  way.tiktok
    ? `answers (${way.seconds} s)`
    : `no answer${way.tiktok_said ? ` (${way.tiktok_said})` : ""}`;

/** The backup: a NordVPN login, tried on TikTok before it is kept and never shown again. */
function Backup({
  backup,
  primary,
  onChange,
}: {
  backup: TikTokWay | null;
  primary: boolean;
  onChange: (state: TikTokGateway) => void;
}) {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);

  async function run(work: () => Promise<TikTokGateway>, done: string) {
    setBusy(true);
    try {
      onChange(await work());
      setUsername("");
      setPassword("");
      toast.success(done);
    } catch (err) {
      toast.error(errorText(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="space-y-3 border-t pt-3 text-sm" data-testid="tiktok-backup">
      <p className="font-semibold">
        {backup
          ? `Backup (NordVPN): ${backup.tunnel === false ? `down (${backup.tunnel_said})` : answer(backup)}`
          : "Backup (NordVPN): not set"}
      </p>
      <p className="text-muted-foreground">
        With a NordVPN login here, TikTok keeps working while the gateway Mac is off.
      </p>
      {primary ? (
        <form
          className="space-y-3"
          onSubmit={(e) => {
            e.preventDefault();
            run(() => api.setTiktokBackup(username, password), "TikTok answers: backup saved");
          }}
        >
          <ol className="list-decimal space-y-1 pl-5 text-muted-foreground">
            <li>Sign in at my.nordaccount.com and open NordVPN.</li>
            <li>Under Advanced settings, choose &quot;Set up NordVPN manually&quot;.</li>
            <li>
              Open &quot;Service credentials&quot;, confirm the code NordVPN mails you, and copy the
              username and password here. They are not your email and password.
            </li>
          </ol>
          <div className="grid gap-3 sm:grid-cols-2">
            <div className="space-y-1">
              <Label htmlFor="nord-username">Service username</Label>
              <Input
                id="nord-username"
                autoComplete="off"
                autoCapitalize="none"
                spellCheck={false}
                value={username}
                onChange={(e) => setUsername(e.target.value)}
              />
            </div>
            <div className="space-y-1">
              <Label htmlFor="nord-password">Service password</Label>
              <Input
                id="nord-password"
                type="password"
                autoComplete="off"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
              />
            </div>
          </div>
          <div className="flex flex-wrap gap-2">
            <Button
              type="submit"
              disabled={busy || username.trim().length < 4 || password.trim().length < 4}
            >
              {busy ? "Trying TikTok..." : backup ? "Replace backup" : "Save backup"}
            </Button>
            {backup && (
              <Button
                type="button"
                variant="ghost"
                disabled={busy}
                onClick={() => run(api.forgetTiktokBackup, "Backup removed")}
              >
                <Trash2 /> Remove
              </Button>
            )}
          </div>
        </form>
      ) : (
        <p className="text-muted-foreground">The primary account sets this.</p>
      )}
    </div>
  );
}

/** The TikTok gateway: a second Mac on a VPN that TikTok goes through, checked when shown. */
export function TikTokGatewayCard({ primary }: { primary: boolean }) {
  const [state, setState] = useState<TikTokGateway | null>(null);
  const [checking, setChecking] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);

  const check = useCallback(async () => {
    setChecking(true);
    setProblem(null);
    try {
      setState(await api.tiktokGateway());
    } catch (err) {
      setProblem(errorText(err));
    } finally {
      setChecking(false);
    }
  }, []);

  useEffect(() => {
    api
      .tiktokGateway()
      .then(setState)
      .catch((err) => setProblem(errorText(err)));
  }, []);

  const told = state && advice(state);
  return (
    <Card data-tiktok-gateway>
      <CardHeader>
        <CardTitle>TikTok gateway</CardTitle>
      </CardHeader>
      <CardContent className="space-y-3">
        <p className="text-sm text-muted-foreground">
          TikTok is blocked here, so a second Mac on a VPN carries it. With it set up, TikTok links
          download and the Researcher can search TikTok. Nothing else goes through it. While no way
          to TikTok answers, TikTok jobs wait and start by themselves.
        </p>
        {state === null && !problem && <p className="text-sm text-muted-foreground">Checking...</p>}
        {state && !state.set && (
          <p className="text-sm">
            No gateway Mac is set up on this server
            {state.backup ? "" : ": TikTok links are refused"}. The steps are in
            docs/tiktok-gateway.md in the editor&apos;s code.
          </p>
        )}
        {state?.set && (
          <dl className="divide-y text-sm">
            <Row label="Gateway" value={state.direct ? "none needed (direct)" : state.proxy} />
            {state.tunnel !== null && (
              <Row
                label="Tunnel"
                value={state.tunnel ? "up" : `down (${state.tunnel_said})`}
                bad={!state.tunnel}
              />
            )}
            <Row label="TikTok through it" value={answer(state)} bad={!state.tiktok} />
          </dl>
        )}
        {told && <p className="text-sm break-words">{told}</p>}
        {problem && (
          <p className="text-sm break-words text-destructive" role="alert">
            {problem}
          </p>
        )}
        <Button variant="outline" disabled={checking} onClick={check}>
          <RefreshCw className={checking ? "animate-spin" : undefined} />
          {checking ? "Checking..." : "Check again"}
        </Button>
        {state && !state.direct && (
          <Backup backup={state.backup} primary={primary} onChange={setState} />
        )}
      </CardContent>
    </Card>
  );
}
