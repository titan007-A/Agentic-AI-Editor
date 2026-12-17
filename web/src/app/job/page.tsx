"use client";

import { ArrowLeft, Trash2 } from "lucide-react";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { Suspense, useCallback, useEffect, useRef, useState } from "react";
import { toast } from "sonner";

import { JobStatus, jobLabel, needsName } from "@/components/job-status";
import { NameSongForm } from "@/components/name-song-form";
import { OutputCard } from "@/components/output-card";
import { ProduceMore } from "@/components/produce-more";
import { RetryButton } from "@/components/retry-button";
import { BlockButton, SongNoticeCard } from "@/components/song-notice";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Snowman } from "@/components/snowman";
import { Progress } from "@/components/ui/progress";
import { useFun } from "@/hooks/use-fun";
import { useJobEvents } from "@/hooks/use-job-events";
import { api, ApiError, errorText, type Job } from "@/lib/api";
import { confetti } from "@/lib/confetti";
import { cheer } from "@/lib/fun-events";
import { timeLeft } from "@/lib/eta";
import { toastKey, toastText } from "@/lib/song-notice.mjs";
import { sounds } from "@/lib/sounds";

function JobDetail() {
  const id = useSearchParams().get("id") ?? "";
  const router = useRouter();
  const [loaded, setLoaded] = useState<Job | null>(null);
  // Until the job asked for arrives, the one before (after Regenerate) isn't shown.
  const job = loaded?.id === id ? loaded : null;
  const wanted = useRef(id);
  const [deleting, setDeleting] = useState(false);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    wanted.current = id;
  });

  /** Fetches the job and says whether it is still running. With `quietOffline`, a
   * server that can't be reached counts as running, to be tried again without a word. */
  const load = useCallback(
    (quietOffline = false) =>
      api
        .job(id)
        .then((next) => {
          if (wanted.current !== id) return false;
          setLoaded(next);
          return next.status === "queued" || next.status === "running";
        })
        .catch((err) => {
          if (quietOffline && !(err instanceof ApiError)) return true;
          toast.error(errorText(err));
          return false;
        }),
    [id],
  );
  const follow = useCallback(() => load(true), [load]);

  useEffect(() => {
    if (id) load();
  }, [id, load]);

  const active = job?.status === "queued" || job?.status === "running";
  const fun = useFun();
  // Watched while it ran and now done: a little snowfall and a bell.
  const was = useRef<string | null>(null);
  useEffect(() => {
    const status = job?.status ?? null;
    const watched = was.current === "running" || was.current === "queued";
    if (fun && watched && status === "done") {
      confetti(60, true);
      sounds.ready();
      cheer("done");
    } else if (fun && watched && status === "failed") cheer("failed");
    was.current = status;
  }, [job?.status, fun]);
  const events = useJobEvents(id, active, follow);
  // The edit found the song: its notice comes with the job, asked for again now.
  const songEvents = events.filter((e) => e.stage === "song").length;
  useEffect(() => {
    if (songEvents > 0) void load(true);
  }, [songEvents, load]);
  // A notice that turns up while the page is open is said once more, as a toast.
  const toasted = useRef<{ id: string; key: string | null } | null>(null);
  useEffect(() => {
    if (!job) return;
    const key = toastKey(job.id, job.song);
    const before = toasted.current;
    toasted.current = { id: job.id, key };
    if (before?.id !== job.id || !key || key === before.key) return;
    const text = toastText(job.song);
    if (job.song?.blocked) toast.error(text);
    else toast.warning(text);
  }, [job]);
  // The time left is worked out on the server: asked again now and then while it runs.
  useEffect(() => {
    if (!active) return;
    const every = window.setInterval(() => void load(true), 15000);
    return () => window.clearInterval(every);
  }, [active, load]);
  const left = active ? timeLeft(job?.eta_seconds, job?.status === "queued") : null;
  // Where the job is: its song's word isn't a stage.
  const latest = events.filter((e) => e.stage !== "song").at(-1);
  const progress = latest?.progress ?? job?.progress ?? 0;

  async function remove() {
    setBusy(true);
    try {
      await api.deleteJob(id);
      setDeleting(false);
      router.push("/");
    } catch (err) {
      toast.error(errorText(err));
    } finally {
      setBusy(false);
    }
  }

  if (!job) return <p className="text-sm text-muted-foreground">Loading...</p>;
  // The job is fetched once; while it runs, the latest event says where it is now.
  const now = active && latest ? { ...job, status: "running" as const, stage: latest.stage } : job;
  const named = captionSong(job);

  return (
    <div className="space-y-6">
      <div className="flex items-start gap-3">
        <Button variant="ghost" size="icon" asChild>
          <Link href="/" aria-label="Back to jobs">
            <ArrowLeft />
          </Link>
        </Button>
        <div className="min-w-0 flex-1 space-y-1">
          <h1 className="line-clamp-2 font-hand text-3xl leading-tight font-bold break-words sm:text-4xl">
            <span className="marker">{jobLabel(job)}</span>
          </h1>
          {job.source.split("\n").map((source) => (
            <p key={source} className="truncate text-xs text-muted-foreground">
              {source}
            </p>
          ))}
          {job.notes && <p className="text-sm">Notes: {job.notes}</p>}
          {job.trim === false && (
            <p className="text-sm">Whole video: not trimmed to the preset&apos;s length</p>
          )}
        </div>
        <JobStatus job={now} />
        {job.status === "failed" && <RetryButton job={job} onRetried={setLoaded} />}
        {(!active || job.waiting_until) && (
          <Button
            variant="ghost"
            size="icon"
            onClick={() => setDeleting(true)}
            aria-label="Delete job"
          >
            <Trash2 />
          </Button>
        )}
      </div>

      {active && (
        <Card className="gap-3 p-4">
          {fun ? (
            <div className="flex items-center gap-4">
              <Snowman value={progress} label="Job progress" />
              <div className="min-w-0 flex-1 space-y-2">
                <Progress value={progress * 100} />
                <p className="text-sm">{latest?.message ?? "Waiting for a free slot..."}</p>
                {left && (
                  <p className="text-sm font-semibold" data-testid="eta">
                    {left}
                  </p>
                )}
              </div>
            </div>
          ) : (
            <>
              <Progress value={progress * 100} />
              <p className="text-sm">{latest?.message ?? "Waiting for a free slot..."}</p>
              {left && (
                <p className="text-sm font-semibold" data-testid="eta">
                  {left}
                </p>
              )}
            </>
          )}
          <ul className="max-h-48 space-y-1 overflow-y-auto font-mono text-xs text-muted-foreground">
            {events.map((e, i) => (
              <li key={i}>
                {new Date(e.time + "Z").toLocaleTimeString()} {e.stage}: {e.message}
              </li>
            ))}
          </ul>
        </Card>
      )}

      {job.song ? (
        <SongNoticeCard notice={job.song} jobId={job.id} onAdded={() => void load(true)} />
      ) : (
        named && (
          <Card className="flex-row flex-wrap items-center justify-between gap-2 p-3">
            <p className="text-sm">Did a label block or take down this reel?</p>
            <BlockButton {...named} jobId={job.id} />
          </Card>
        )
      )}

      {needsName(job) ? (
        <NameSongForm job={job} />
      ) : (
        job.status === "failed" && (
          <Card className="border-destructive p-4">
            <p className="text-sm whitespace-pre-wrap text-destructive">{job.error}</p>
          </Card>
        )
      )}

      <ProduceMore job={job} onStarted={setLoaded} />

      <div className="grid grid-cols-1 gap-6 md:grid-cols-2">
        {job.outputs.map((output) => (
          <OutputCard key={output.id} job={job} output={output} />
        ))}
      </div>

      <Dialog open={deleting} onOpenChange={setDeleting}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Delete this job?</DialogTitle>
            <DialogDescription>
              {jobLabel(job)} and its {job.outputs.length === 1 ? "video" : "videos"} are removed
              from the app. This can&apos;t be undone.
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button variant="destructive" disabled={busy} onClick={remove}>
              Delete job
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}

/** The song a finished job's post caption named, when its edit didn't know it. */
function captionSong(job: Job): { song: string; artist: string } | null {
  if (job.status !== "done") return null;
  const named = job.outputs.find((o) => o.caption_song);
  return named ? { song: named.caption_song, artist: named.caption_artist } : null;
}

export default function JobPage() {
  return (
    <Suspense>
      <JobDetail />
    </Suspense>
  );
}
