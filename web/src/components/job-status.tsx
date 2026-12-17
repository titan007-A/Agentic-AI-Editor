import { Badge } from "@/components/ui/badge";
import type { Job } from "@/lib/api";

const VARIANT = {
  queued: "secondary",
  running: "default",
  done: "outline",
  failed: "destructive",
} as const;

/** A job that stopped only because it couldn't tell which song the video is: it waits
 * for the person to name it (see NameSongForm) rather than having failed. */
export const needsName = (job: Job) => job.status === "failed" && job.unnamed.length > 0;

export function JobStatus({ job }: { job: Job }) {
  if (needsName(job)) {
    return (
      <Badge variant="outline" data-tone="ask">
        needs song name
      </Badge>
    );
  }
  // Waiting for YouTube: queued again by itself, until YouTube lets it ask (job.waiting_until).
  if (job.stage === "youtube" && job.status !== "done" && job.status !== "failed") {
    return (
      <Badge variant="secondary" data-tone="ask">
        waiting for YouTube
      </Badge>
    );
  }
  // The same while no way to TikTok answers.
  if (job.stage === "tiktok" && job.status !== "done" && job.status !== "failed") {
    return (
      <Badge variant="secondary" data-tone="ask">
        waiting for TikTok
      </Badge>
    );
  }
  // A video cut on the Parts tab: part 1 is made, the others wait for Produce more.
  if (job.status === "done" && (job.parts_waiting ?? 0) > 0) {
    return (
      <Badge variant="outline" data-tone="ask">
        trial ready
      </Badge>
    );
  }
  const stage = job.stage === "wait" ? "waiting" : job.stage;
  const label = job.status === "running" ? stage : job.status;
  return <Badge variant={VARIANT[job.status]}>{label}</Badge>;
}

export function jobLabel(job: Job): string {
  if (job.title) return job.title;
  const links = job.source.split("\n");
  if (links.length > 1) return `${links.length} songs`;
  return job.source.replace(/^upload:[0-9a-f]+\//, "");
}
