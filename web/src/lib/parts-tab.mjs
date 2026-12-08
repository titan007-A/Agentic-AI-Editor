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
  position: "top-left",
  page_name: "",
};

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
  if (form.position !== "top-left" && form.position !== "bottom") {
    form.position = PARTS_DEFAULTS.position;
  }
  return form;
}
