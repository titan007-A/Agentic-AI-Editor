"use client";

import { Download, Folder, Upload } from "lucide-react";
import Link from "next/link";
import { useRef, useState } from "react";
import { toast } from "sonner";

import { JobStatus, jobLabel } from "@/components/job-status";
import { OutputVideo } from "@/components/output-video";
import { ProduceMore } from "@/components/produce-more";
import { RetryButton } from "@/components/retry-button";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Progress } from "@/components/ui/progress";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import { Textarea } from "@/components/ui/textarea";
import { UploadList } from "@/components/upload-list";
import { useMe } from "@/hooks/use-me";
import { usePolling } from "@/hooks/use-polling";
import { useUploads } from "@/hooks/use-uploads";
import { api, errorText, videoUrl, type Job } from "@/lib/api";
import { timeLeft } from "@/lib/eta";
import {
  clock,
  keptForm,
  keptText,
  lengthProblem,
  partsChoices,
  PARTS_DEFAULTS,
  partShape,
  type PartsForm,
  videoFolders,
} from "@/lib/parts-tab.mjs";
import { keepIfSame } from "@/lib/poller.mjs";

// What was chosen last time, kept in this browser: a page's name is typed once.
const KEY = "parts-tab";
// Quick while a video is being cut; slower otherwise (as the Jobs page).
const BUSY_MS = 3000;
const IDLE_MS = 15000;

const going = (job: Job) => job.status === "queued" || job.status === "running";

function kept(): PartsForm {
  try {
    return keptForm(localStorage.getItem(KEY));
  } catch {
    return { ...PARTS_DEFAULTS };
  }
}

function NewParts({ onCreated }: { onCreated: () => void }) {
  const [form, setForm] = useState<PartsForm>(kept);
  const [links, setLinks] = useState("");
  const uploads = useUploads();
  const [busy, setBusy] = useState(false);
  const fileInput = useRef<HTMLInputElement>(null);
  const daily = useMe()?.daily_videos ?? null;
  // Jobs started here since the page asked how many were made today.
  const [startedHere, setStartedHere] = useState(0);
  const left = daily ? Math.max(0, daily.limit - daily.made - startedHere) : null;

  const sources = [
    ...links
      .split(/\s+/)
      .map((s) => s.trim())
      .filter(Boolean),
    ...uploads.sources,
  ];
  const problem = lengthProblem(form);
  const set = (change: Partial<PartsForm>) => setForm((now) => ({ ...now, ...change }));

  function addFiles(files: FileList | null) {
    if (files) uploads.add(Array.from(files));
    if (fileInput.current) fileInput.current.value = "";
  }

  async function submit(event: React.FormEvent) {
    event.preventDefault();
    setBusy(true);
    try {
      const jobs = await api.createParts(sources, partsChoices(form));
      toast.success(
        jobs.length === 1
          ? "Making part 1 as a trial"
          : `Making part 1 of ${jobs.length} videos as a trial`,
      );
      try {
        localStorage.setItem(KEY, keptText(form));
      } catch {
        // Not kept; chosen again next time.
      }
      setStartedHere((n) => n + jobs.length);
      setLinks("");
      uploads.clear();
      onCreated();
    } catch (err) {
      toast.error(errorText(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Card className="tape">
      <CardHeader>
        <CardTitle>A long video in parts</CardTitle>
      </CardHeader>
      <CardContent>
        <form onSubmit={submit} className="space-y-5">
          <p className="text-sm text-muted-foreground">
            The whole video, in order, as vertical 9:16 parts with the whole picture in the frame,
            nothing cropped or stretched: each ends after a sentence, in a pause or at a scene
            change. Part 1 is made first, as a trial; Produce more then makes the others. No preset
            to choose.
          </p>
          <div className="space-y-2">
            <Label htmlFor="parts-links">Video links (YouTube too), one per line</Label>
            <Textarea
              id="parts-links"
              rows={2}
              placeholder="https://..."
              value={links}
              onChange={(e) => setLinks(e.target.value)}
            />
            <div className="flex flex-wrap items-center gap-2">
              <input
                ref={fileInput}
                type="file"
                accept="video/*"
                multiple
                hidden
                onChange={(e) => addFiles(e.target.files)}
              />
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={() => fileInput.current?.click()}
              >
                <Upload /> Upload files
              </Button>
              <UploadList items={uploads.items} onRemove={uploads.remove} />
            </div>
          </div>

          <div className="grid grid-cols-2 items-end gap-3">
            <div className="space-y-1">
              <Label htmlFor="parts-shortest">No part shorter than (s)</Label>
              <Input
                id="parts-shortest"
                inputMode="numeric"
                className="h-11"
                value={form.shortest}
                onChange={(e) => set({ shortest: e.target.value })}
                aria-invalid={problem !== null}
              />
            </div>
            <div className="space-y-1">
              <Label htmlFor="parts-longest">No part longer than (s)</Label>
              <Input
                id="parts-longest"
                inputMode="numeric"
                className="h-11"
                value={form.longest}
                onChange={(e) => set({ longest: e.target.value })}
                aria-invalid={problem !== null}
              />
            </div>
            <p
              className={`col-span-2 text-xs ${problem ? "text-destructive" : "text-muted-foreground"}`}
              data-testid="parts-range"
            >
              {problem ??
                `Every part is ${clock(Number(form.shortest))} to ${clock(Number(form.longest))} long, where the video's length allows it.`}
            </p>
          </div>

          <div className="space-y-3">
            <div className="flex min-h-11 items-center gap-3">
              <Switch
                id="parts-labelled"
                checked={form.labelled}
                onCheckedChange={(labelled) => set({ labelled })}
              />
              <Label htmlFor="parts-labelled">Write the part&apos;s number on it</Label>
            </div>
            {form.labelled && (
              <div className="grid grid-cols-1 items-end gap-3 sm:grid-cols-2">
                <div className="space-y-1">
                  <Label htmlFor="parts-label">Label ({"{part}"}: its number)</Label>
                  <Input
                    id="parts-label"
                    className="h-11"
                    maxLength={60}
                    value={form.label}
                    onChange={(e) => set({ label: e.target.value })}
                  />
                </div>
                <div className="space-y-1">
                  <Label htmlFor="parts-last">Last part&apos;s label (empty: numbered too)</Label>
                  <Input
                    id="parts-last"
                    className="h-11"
                    maxLength={60}
                    value={form.last_label}
                    onChange={(e) => set({ last_label: e.target.value })}
                  />
                </div>
                <div className="space-y-1">
                  <Label htmlFor="parts-position">Label&apos;s place</Label>
                  <Select
                    value={form.position}
                    onValueChange={(v) => set({ position: v as PartsForm["position"] })}
                  >
                    <SelectTrigger id="parts-position" className="h-11 w-full">
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value="bottom">bottom, in the middle of the picture</SelectItem>
                      <SelectItem value="top-left">above the picture, left</SelectItem>
                    </SelectContent>
                  </Select>
                </div>
              </div>
            )}
            <div className="space-y-1">
              <Label htmlFor="parts-page">
                Page name, above the picture on the right (empty: none)
              </Label>
              <Input
                id="parts-page"
                className="h-11 sm:max-w-sm"
                maxLength={60}
                placeholder="@yourpage"
                value={form.page_name}
                onChange={(e) => set({ page_name: e.target.value })}
              />
            </div>
          </div>

          <Button
            type="submit"
            className="w-full sm:w-auto"
            disabled={
              busy ||
              uploads.pending ||
              sources.length === 0 ||
              problem !== null ||
              (left !== null && sources.length > left)
            }
          >
            {uploads.pending
              ? "Waiting for the uploads..."
              : sources.length > 1
                ? `Cut ${sources.length} videos into parts (part 1 first)`
                : "Cut into parts (part 1 first)"}
          </Button>
          {daily && left !== null && (
            <p className="text-sm text-muted-foreground" data-testid="daily-left">
              {left === 0
                ? `You've made all ${daily.limit} of today's videos; more from midnight.`
                : `${left} of ${daily.limit} videos left today.`}
            </p>
          )}
        </form>
      </CardContent>
    </Card>
  );
}

/** One video's folder: the job that cut it, with the parts made again by later jobs, as
 * one group named after the video. */
function VideoFolder({
  folder,
  onChange,
}: {
  folder: ReturnType<typeof videoFolders<Job>>[number];
  onChange: () => void;
}) {
  const { video: job, again, parts, planned } = folder;
  const left = timeLeft(job.eta_seconds, job.status === "queued");
  const making = again.filter(going);
  return (
    <Card className="gap-3 px-4 py-3" data-testid="parts-job">
      <div className="flex items-start justify-between gap-3">
        <Link
          href={`/job/?id=${job.id}`}
          className="flex min-w-0 items-start gap-2 text-sm font-medium break-words underline-offset-4 hover:underline"
        >
          <Folder className="mt-0.5 size-4 shrink-0" aria-hidden />
          <span className="min-w-0" data-testid="parts-folder">
            {jobLabel(job)}
          </span>
        </Link>
        <JobStatus job={job} />
      </div>
      <div className="flex flex-wrap gap-x-3 text-xs text-muted-foreground">
        {job.parts && (
          <span>
            {clock(job.parts.shortest)} to {clock(job.parts.longest)}
          </span>
        )}
        {parts.length > 0 && (
          <span data-testid="parts-count">
            {parts.length < planned
              ? `${parts.length} of ${planned} parts`
              : `${parts.length} part${parts.length === 1 ? "" : "s"}`}
          </span>
        )}
        <span>{new Date(job.created_at + "Z").toLocaleString()}</span>
      </div>
      {going(job) && (
        <div className="space-y-1">
          {job.parts_phase === "rest" && (
            <p className="text-xs text-muted-foreground">Making the other parts</p>
          )}
          <div className="flex items-center gap-2">
            <Progress value={job.progress * 100} className="h-1.5 flex-1" />
            {left && (
              <span className="shrink-0 text-xs text-muted-foreground" data-testid="eta">
                {left}
              </span>
            )}
          </div>
        </div>
      )}
      {making.map((one) => (
        <div key={one.id} className="flex items-center gap-2 text-xs text-muted-foreground">
          <span className="shrink-0">Making a part again</span>
          <Progress value={one.progress * 100} className="h-1.5 flex-1" />
        </div>
      ))}
      {[job, ...again]
        .filter((one) => one.error)
        .map((one) => (
          <p key={one.id} className="text-sm break-words text-destructive">
            {one.status === "failed" ? "Failed: " : "Not every part was made: "}
            {one.error}
          </p>
        ))}
      {job.status === "failed" && (
        <RetryButton job={job} onRetried={onChange} className="self-start" />
      )}
      <ProduceMore job={job} onStarted={onChange} />
      {parts.length > 0 && (
        <div className="grid grid-cols-2 gap-3 lg:grid-cols-3">
          {parts.map(({ output, job: madeBy }) => (
            <div key={output.id} className="space-y-1" data-testid="part">
              <OutputVideo output={output} shape={partShape(output.preset)} />
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="text-sm">
                  <span className="font-semibold">Part {output.edl.part}</span>
                  <span className="text-muted-foreground">
                    {" "}
                    · {clock(output.duration)}
                    {madeBy !== job && " · made again"}
                  </span>
                </span>
                <Button variant="outline" size="sm" className="min-h-11 sm:min-h-0" asChild>
                  <a href={videoUrl(output, true)} aria-label={`Download part ${output.edl.part}`}>
                    <Download /> Download
                  </a>
                </Button>
              </div>
            </div>
          ))}
        </div>
      )}
      {job.status === "done" && (
        <p className="text-xs text-muted-foreground">
          <Link href={`/job/?id=${job.id}`} className="underline underline-offset-4">
            Open the job
          </Link>{" "}
          to post a part to Buffer, copy its caption, share it or make one part again.
        </p>
      )}
    </Card>
  );
}

export default function PartsPage() {
  const me = useMe();
  const allowed = me?.features?.includes("parts_tab") ?? false;
  const [jobs, setJobs] = useState<Job[]>([]);
  const [loaded, setLoaded] = useState(false);
  const busy = jobs.some(going);

  const refresh = usePolling(
    () =>
      api
        .partsJobs()
        .then((next) => {
          setJobs((current) => keepIfSame(current, next));
          setLoaded(true);
        })
        .catch(() => {}),
    allowed ? (busy ? BUSY_MS : IDLE_MS) : null,
  );

  if (!me) return null;
  if (!allowed) {
    return <p className="text-sm text-muted-foreground">Parts aren&apos;t on for this account.</p>;
  }
  return (
    <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
      <NewParts onCreated={refresh} />
      <section className="min-w-0 space-y-3">
        <h2 className="font-hand text-3xl font-bold">Your videos in parts</h2>
        {loaded && jobs.length === 0 && (
          <p className="text-sm text-muted-foreground">
            None yet. A video you cut into parts shows here, its parts together in a folder of its
            name, and on Jobs like any other.
          </p>
        )}
        <div className="space-y-3">
          {videoFolders(jobs).map((folder) => (
            <VideoFolder key={folder.video.id} folder={folder} onChange={refresh} />
          ))}
        </div>
      </section>
    </div>
  );
}
