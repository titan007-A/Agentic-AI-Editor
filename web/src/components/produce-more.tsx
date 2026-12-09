"use client";

import { Scissors } from "lucide-react";
import { useState } from "react";
import { toast } from "sonner";

import { Button } from "@/components/ui/button";
import { api, errorText, type Job } from "@/lib/api";
import { waitingText } from "@/lib/parts-tab.mjs";

/** For a video whose first part was made as a trial: how many parts wait, and the button
 * that makes them all. Nothing for any other job. */
export function ProduceMore({ job, onStarted }: { job: Job; onStarted: (job: Job) => void }) {
  const [busy, setBusy] = useState(false);
  const waiting = job.status === "done" ? (job.parts_waiting ?? 0) : 0;
  if (waiting <= 0) return null;

  async function start() {
    setBusy(true);
    try {
      onStarted(await api.moreParts(job.id));
      toast.success(`Making the other ${waiting === 1 ? "part" : `${waiting} parts`}`);
    } catch (err) {
      toast.error(errorText(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div
      className="flex flex-wrap items-center justify-between gap-2 rounded-sm border border-dashed p-3"
      data-testid="trial"
    >
      <p className="min-w-0 text-sm">{waitingText(waiting)}</p>
      <Button size="sm" className="min-h-11 sm:min-h-0" disabled={busy} onClick={start}>
        <Scissors /> {busy ? "Starting..." : "Produce more"}
      </Button>
    </div>
  );
}
