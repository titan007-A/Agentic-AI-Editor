"use client";

import { Upload } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { toast } from "sonner";

import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Checkbox } from "@/components/ui/checkbox";
import { Label } from "@/components/ui/label";
import { filled, PresetFieldInputs, useFieldValues } from "@/components/job-fields";
import { SongInputs } from "@/components/song-inputs";
import { Textarea } from "@/components/ui/textarea";
import { useTrimChoice } from "@/components/trim-choice";
import { UploadList } from "@/components/upload-list";
import { useMe } from "@/hooks/use-me";
import { useUploads } from "@/hooks/use-uploads";
import { api, errorText, type Job, type Preset } from "@/lib/api";
import {
  comparesSongs,
  fieldNotes,
  presetFields,
  songLinks,
  songNotes,
  songSources,
  typedLink,
} from "@/lib/preset-fields.mjs";

export function NewJobForm({ onCreated }: { onCreated: (jobs: Job[]) => void }) {
  const [presets, setPresets] = useState<Preset[]>([]);
  const [chosen, setChosen] = useState<string[]>([]);
  const [links, setLinks] = useState("");
  const [songNames, setSongNames] = useState<string[]>([]);
  const uploads = useUploads();
  const [notes, setNotes] = useState("");
  const [busy, setBusy] = useState(false);
  const fileInput = useRef<HTMLInputElement>(null);
  const fieldValues = useFieldValues();
  const trimChoice = useTrimChoice();
  const daily = useMe()?.daily_videos ?? null;
  // Jobs started on this page since it asked how many were made today.
  const [startedHere, setStartedHere] = useState(0);
  const left = daily ? Math.max(0, daily.limit - daily.made - startedHere) : null;

  useEffect(() => {
    api
      .presets()
      .then(setPresets)
      .catch(() => {});
  }, []);

  const preset = presets.find((p) => chosen.includes(p.name));
  const fields = preset ? presetFields(preset) : [];
  // A preset that compares songs makes one job of all its links, a link a song.
  const songs = comparesSongs(preset) ? Number(preset?.songs.count) : 0;
  const rows = songLinks(links, songs);
  const names = Array.from({ length: songs }, (_, i) => songNames[i] ?? "");
  const sources = songs
    ? songSources(rows, uploads.sources)
    : [
        ...links
          .split(/\s+/)
          .map((s) => s.trim())
          .filter(Boolean),
        ...uploads.sources,
      ];
  const videos = songs ? Math.min(sources.length, 1) : sources.length;

  // One preset a job: choosing one replaces the one chosen before.
  function toggle(name: string, on: boolean) {
    setChosen(on ? [name] : []);
  }

  function addFiles(files: FileList | null) {
    if (files) uploads.add(Array.from(files));
    if (fileInput.current) fileInput.current.value = "";
  }

  async function submit(event: React.FormEvent) {
    event.preventDefault();
    const trim = await trimChoice.choose([preset]);
    if (trim === null) return;
    setBusy(true);
    try {
      let jobs: Job[];
      if (songs) {
        const used: Record<string, number> = {};
        const given = fieldNotes(fields, fieldValues.values, used);
        const told = [songNotes(names), given, notes.trim()].filter(Boolean).join("\n");
        jobs = await api.createJobs(sources, chosen, told);
        fieldValues.keep(used);
      } else if (fields.length) {
        // A job each, as a number the preset writes counts up from one video to the next.
        jobs = [];
        const used: Record<string, number> = {};
        for (const source of sources) {
          const given = fieldNotes(fields, fieldValues.values, used);
          const told = [given, notes.trim()].filter(Boolean).join("\n");
          jobs.push(...(await api.createJobs([source], chosen, told, trim)));
        }
        fieldValues.keep(used);
      } else {
        jobs = await api.createJobs(sources, chosen, notes, trim);
      }
      toast.success(`${jobs.length} job${jobs.length === 1 ? "" : "s"} queued`);
      setStartedHere((n) => n + jobs.length);
      setLinks("");
      setSongNames([]);
      uploads.clear();
      setNotes("");
      onCreated(jobs);
    } catch (err) {
      toast.error(errorText(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Card className="tape">
      <CardHeader>
        <CardTitle>New edit</CardTitle>
      </CardHeader>
      <CardContent>
        <form onSubmit={submit} className="space-y-5">
          <div className="space-y-2">
            {songs ? (
              <SongInputs
                links={rows}
                names={names}
                onLink={(i, value) => setLinks(typedLink(rows, i, value))}
                onName={(i, value) => setSongNames(names.map((n, k) => (k === i ? value : n)))}
              />
            ) : (
              <>
                <Label htmlFor="links">Video links, one per line</Label>
                <Textarea
                  id="links"
                  rows={3}
                  placeholder="https://..."
                  value={links}
                  onChange={(e) => setLinks(e.target.value)}
                />
              </>
            )}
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

          <fieldset className="space-y-2">
            <legend className="mb-2 text-sm font-medium">Preset (one)</legend>
            <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
              {presets.map((p) => (
                <label
                  key={p.name}
                  className="sketch-tile flex cursor-pointer items-start gap-3 p-3 hover:bg-[var(--cream-hover)]"
                >
                  <Checkbox
                    checked={chosen.includes(p.name)}
                    onCheckedChange={(on) => toggle(p.name, on === true)}
                  />
                  <span className="space-y-0.5">
                    <span className="block text-sm font-medium">{p.label}</span>
                    <span className="block text-xs text-muted-foreground">
                      {p.resolution} · {p.min_duration}-{p.max_duration}s
                      {comparesSongs(p) && ` · ${p.songs.count} songs, one by one`}
                    </span>
                  </span>
                </label>
              ))}
            </div>
          </fieldset>

          <PresetFieldInputs
            fields={fields}
            values={fieldValues.values}
            onChange={fieldValues.setValues}
            videos={videos}
            idPrefix="job-field"
          />

          <div className="space-y-2">
            <Label htmlFor="notes">Notes for the editor (optional)</Label>
            <Textarea
              id="notes"
              rows={2}
              placeholder="e.g. start on the chorus, keep it under 40 seconds"
              value={notes}
              onChange={(e) => setNotes(e.target.value)}
            />
          </div>

          <Button
            type="submit"
            className="w-full sm:w-auto"
            disabled={
              busy ||
              uploads.pending ||
              (songs ? sources.length !== songs : sources.length === 0) ||
              chosen.length === 0 ||
              !filled(fields, fieldValues.values) ||
              (left !== null && videos > left)
            }
          >
            {uploads.pending
              ? "Waiting for the uploads..."
              : songs && sources.length > songs
                ? `Only ${songs} songs fit: remove one`
                : `Start ${videos > 1 ? `${videos} jobs` : "job"}`}
          </Button>
          {daily && left !== null && (
            <p className="text-sm text-muted-foreground" data-testid="daily-left">
              {left === 0
                ? `You've made all ${daily.limit} of today's videos; more from midnight.`
                : `${left} of ${daily.limit} videos left today.`}
            </p>
          )}
        </form>
        {trimChoice.dialog}
      </CardContent>
    </Card>
  );
}
