// Plain JavaScript so node --test can run it without a build step.

import { wholeNumber } from "./form-values.mjs";

/**
 * What the Parts tab's form holds. The lengths are text, so a field can be emptied and
 * retyped.
 * @typedef {{
 *   shortest: string,
 *   longest: string,
 *   labelled: boolean,
 *   label: string,
 *   last_label: string,
 *   position: "top-left" | "bottom",
 *   page_name: string,
 * }} PartsForm
 */

/** The form as it opens: what the server's parts preset has (presets.Parts). */
/** @type {PartsForm} */
export const PARTS_DEFAULTS = {
  shortest: "90",
  longest: "150",
  labelled: true,
  label: "Part {part}",
  last_label: "Last Episode",
  position: "bottom",
  page_name: "",
};

// Marks a kept form whose label's place was there to choose since the label moved to the
// bottom by default (2026-12-10). A form kept before has "top-left" only because that was
// how the form opened, so it opens at the bottom like everyone's.
const PLACES = 2;

// The server's limits (presets.Parts), so a wrong length is said before anything uploads.
export const SHORTEST = [10, 600];
export const LONGEST = [20, 900];

/**
 * Seconds as a person reads a video's length: 90 -> "1:30".
 * @param {number} seconds
 */
export function clock(seconds) {
  const whole = Math.max(0, Math.round(seconds));
  return `${Math.floor(whole / 60)}:${String(whole % 60).padStart(2, "0")}`;
}

/**
 * What is wrong with the two lengths, in words; null when they are fine.
 * @param {PartsForm} form
 * @returns {string | null}
 */
export function lengthProblem(form) {
  const shortest = wholeNumber(form.shortest, SHORTEST[0], SHORTEST[1]);
  const longest = wholeNumber(form.longest, LONGEST[0], LONGEST[1]);
  if (shortest === null) return `The shortest is ${SHORTEST[0]} to ${SHORTEST[1]} seconds.`;
  if (longest === null) return `The longest is ${LONGEST[0]} to ${LONGEST[1]} seconds.`;
  if (shortest > longest) return "The shortest part is longer than the longest.";
  return null;
}

/**
 * The form as the server takes it (PartsRequest). Without the label, both of its texts
 * are empty: nothing is written on the parts.
 * @param {PartsForm} form
 */
export function partsChoices(form) {
  return {
    shortest: Number(form.shortest),
    longest: Number(form.longest),
    label: form.labelled ? form.label.trim() : "",
    last_label: form.labelled ? form.last_label.trim() : "",
    position: form.position,
    page_name: form.page_name.trim(),
  };
}

/**
 * The form kept from last time (as JSON), with anything missing or of the wrong kind as
 * it opens the first time.
 * @param {string | null} stored
 * @returns {PartsForm}
 */
export function keptForm(stored) {
  let found = {};
  try {
    const read = JSON.parse(stored ?? "{}");
    if (read && typeof read === "object" && !Array.isArray(read)) found = read;
  } catch {
    // Not JSON: as the first time.
  }
  const form = { ...PARTS_DEFAULTS };
  for (const key of Object.keys(PARTS_DEFAULTS)) {
    if (typeof found[key] === typeof PARTS_DEFAULTS[key]) form[key] = found[key];
  }
  if (found.places !== PLACES || (form.position !== "top-left" && form.position !== "bottom")) {
    form.position = PARTS_DEFAULTS.position;
  }
  return form;
}

/**
 * The form as this browser keeps it for next time (keptForm reads it back).
 * @param {PartsForm} form
 */
export function keptText(form) {
  return JSON.stringify({ ...form, places: PLACES });
}

/**
 * What a video whose first part was made as a trial says about the parts still to make.
 * @param {number} waiting
 */
export function waitingText(waiting) {
  const more = waiting === 1 ? "1 more part is" : `${waiting} more parts are`;
  return `Trial ready: part 1 is made. ${more} planned and waiting.`;
}

/**
 * The shape a part's player opens in, before its thumbnail says: parts are vertical;
 * the ones made with the tab's earlier preset (and people's copies of it) were wide.
 * @param {string} preset
 */
export function partShape(preset) {
  return preset.endsWith("-16x9") ? "16 / 9" : "9 / 16";
}

/**
 * @typedef {{ id: number, preset: string, edl: { part?: number | null, parts?: number | null } }} PartOutput
 * @typedef {{
 *   id: string,
 *   parent_id: string | null,
 *   outputs: PartOutput[],
 * }} PartsJob
 */

/**
 * One folder per video: the job that cut it and, with it, the jobs that made one of its
 * parts again (their parent is in the folder), wherever the list has them. Folders come
 * in the list's order (the newest job first). A folder's parts are in order, one of each
 * number: of a part made again, the newest. `planned` is how many parts the video has.
 * @template {PartsJob} J
 * @param {J[]} jobs
 * @returns {{ video: J, again: J[], parts: { output: J["outputs"][number], job: J }[], planned: number }[]}
 */
export function videoFolders(jobs) {
  const known = new Map(jobs.map((job) => [job.id, job]));
  /** @param {J} job */
  const videoOf = (job) => {
    let at = job;
    for (let steps = 0; steps < 50; steps += 1) {
      const parent = at.parent_id ? known.get(at.parent_id) : undefined;
      if (!parent) break;
      at = parent;
    }
    return at;
  };
  /** @type {Map<string, { video: J, again: J[] }>} */
  const folders = new Map();
  for (const job of jobs) {
    const video = videoOf(job);
    const folder = folders.get(video.id) ?? { video, again: [] };
    if (job !== video) folder.again.push(job);
    folders.set(video.id, folder);
  }
  return [...folders.values()].map(({ video, again }) => {
    /** @type {Map<number, { output: J["outputs"][number], job: J }>} */
    const newest = new Map();
    for (const job of [video, ...again]) {
      for (const output of job.outputs) {
        const part = output.edl.part;
        if (!part) continue;
        const found = newest.get(part);
        if (!found || output.id > found.output.id) newest.set(part, { output, job });
      }
    }
    const parts = [...newest.entries()].sort((a, b) => a[0] - b[0]).map(([, made]) => made);
    const planned = Math.max(0, ...parts.map((p) => p.output.edl.parts ?? 0), parts.length);
    return { video, again, parts, planned };
  });
}
