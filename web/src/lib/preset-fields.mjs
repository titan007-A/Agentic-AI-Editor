// Plain JavaScript so node --test can run it without a build step.

// A preset's own words in braces, "Día {day} : Canción : {song_number}", which only the
// person can give; the song, artist and headline are found by the editor (names.py).
const FIELD = /\{(\w+)\}/g;
// Filled for every reel, never asked: {channel} / {CHANNEL} is whose channel the video is
// from (a Kick clip's streamer), see names.channel_of.
const FOUND = new Set(["song", "artist", "headline", "channel", "CHANNEL"]);

/**
 * The words a preset needs given, in the order its text has them. Blocks above or below
 * the video whose words `replaced` gives instead (a PDF's top and bottom text) don't count:
 * the edit drops them (names.with_texts), unless a block there writes {headline}.
 * @param {import("./api").Preset} preset
 * @param {string[]} [replaced] "top", "bottom"
 * @returns {string[]}
 */
export function presetFields(preset, replaced = []) {
  const found = [];
  const blocks = preset.text_blocks ?? [];
  // Where a block writes {headline}, the given words are that headline and every block
  // there stays.
  const headlined = new Set(
    blocks.filter((b) => String(b.text ?? "").includes("{headline}")).map((b) => b.anchor),
  );
  // A random field is picked by the editor for each reel (random_fields), so not asked.
  const random = new Set(Object.keys(preset.random_fields ?? {}));
  for (const block of blocks) {
    if (replaced.includes(block.anchor) && !headlined.has(block.anchor)) continue;
    for (const [, name] of String(block.text ?? "").matchAll(FIELD)) {
      if (!FOUND.has(name) && !random.has(name) && !found.includes(name)) found.push(name);
    }
  }
  return found;
}

/**
 * Every word in braces a preset's text writes that a random number can fill: not the song,
 * artist or headline, which the editor finds.
 * @param {import("./api").Preset} preset
 * @returns {string[]}
 */
export function textFields(preset) {
  const found = [];
  for (const block of preset.text_blocks ?? []) {
    for (const [, name] of String(block.text ?? "").matchAll(FIELD)) {
      if (!FOUND.has(name) && !found.includes(name)) found.push(name);
    }
  }
  return found;
}

/**
 * The words a preset needs given for one of a PDF's items: its top and bottom text stand
 * in for the preset's there, and a year the PDF writes beside the name is that item's
 * {year}, so it isn't asked for (the notes carry it).
 * @param {import("./api").Preset} preset
 * @param {{ top?: string, bottom?: string, year?: string } | undefined} entry
 * @returns {string[]}
 */
export function entryFields(preset, entry) {
  if (!entry) return presetFields(preset);
  const replaced = /** @type {const} */ (["top", "bottom"]).filter((a) => entry[a]);
  const fromPdf = /^\d{4}$/.test(String(entry.year ?? "").trim()) ? ["year"] : [];
  return presetFields(preset, [...replaced]).filter((name) => !fromPdf.includes(name));
}

/** "song_number" -> "Song number". @param {string} name */
export function fieldLabel(name) {
  const words = name.replace(/_/g, " ").trim();
  return words.charAt(0).toUpperCase() + words.slice(1);
}

/** Whether a field may be left empty: the editor finds the song's year by itself (from
 * the post's caption, else MusicBrainz). @param {string} name */
export function optional(name) {
  return name === "year";
}

/** Whether a field counts up from one video to the next: a number, "song_number". */
export function counts(/** @type {string} */ name) {
  return /(^|_)(number|no|num)$/.test(name);
}

/**
 * The notes lines that give one job its fields: a counting field is the number given plus
 * how many jobs before this one used it, so three videos are songs 34, 35 and 36.
 * @param {string[]} fields the job's preset's
 * @param {Record<string, string>} values as typed
 * @param {Record<string, number>} used per field, jobs given it so far; updated
 * @returns {string}
 */
export function fieldNotes(fields, values, used) {
  return fields
    .filter((name) => !optional(name) || (values[name] ?? "").trim())
    .map((name) => {
      const typed = (values[name] ?? "").trim();
      let value = typed;
      if (counts(name) && /^\d+$/.test(typed)) {
        value = String(Number(typed) + (used[name] ?? 0));
      }
      used[name] = (used[name] ?? 0) + 1;
      return `${name.replace(/_/g, " ")}: ${value}`;
    })
    .join("\n");
}

/**
 * What to show next time: the same day, the song after the last one given.
 * @param {Record<string, string>} values as typed
 * @param {Record<string, number>} used per field, after the jobs were made
 * @returns {Record<string, string>}
 */
export function nextValues(values, used) {
  /** @type {Record<string, string>} */
  const next = {};
  for (const [name, typed] of Object.entries(values)) {
    const value = typed.trim();
    next[name] =
      counts(name) && /^\d+$/.test(value) && used[name]
        ? String(Number(value) + used[name])
        : value;
  }
  return next;
}

/**
 * Words as the editor finds them in a text block (render/text.py words_pattern): any case,
 * any spaces or line breaks between them. Null for a selection of only spaces.
 * @param {string} words
 * @returns {RegExp | null}
 */
export function wordsPattern(words) {
  const parts = words.trim().split(/\s+/).filter(Boolean);
  if (!parts.length) return null;
  const escaped = parts.map((p) => p.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"));
  return new RegExp(escaped.join("\\s+"), "gi");
}

/**
 * A colour for the part of `text` selected from `start` to `end`: its words (spaces at the
 * ends left out) and which of their places in the text it is, as the render counts them.
 * Null when nothing but spaces is selected.
 * @param {string} text
 * @param {number} start
 * @param {number} end
 * @returns {{ words: string, occurrence: number | null } | null}
 */
export function selectionColor(text, start, end) {
  const selected = text.slice(start, end);
  const words = selected.trim();
  const pattern = wordsPattern(words);
  if (!pattern) return null;
  const at = start + (selected.length - selected.trimStart().length);
  const found = [...text.matchAll(pattern)].map((m) => m.index);
  const occurrence = found.indexOf(at);
  return { words, occurrence: occurrence >= 0 ? occurrence : null };
}

/** Whether the words of a colour are still in the text. @param {string} text @param {string} words */
export function hasWords(text, words) {
  const pattern = wordsPattern(words);
  return !!pattern && pattern.test(text);
}

/** Whether a preset makes one reel of several songs, a link each, so only the New edit form
 * can start it. @param {import("./api").Preset | undefined} preset @returns {boolean} */
export const comparesSongs = (preset) => preset?.songs?.enabled === true;

/**
 * The link typed for each song: the form's links, one a line, a line left empty for a song
 * still without one.
 * @param {string} links
 * @param {number} count
 * @returns {string[]}
 */
export function songLinks(links, count) {
  const lines = links.split("\n").map((line) => line.trim());
  return Array.from({ length: count }, (_, i) => lines[i] ?? "");
}

/**
 * The links with song `index`'s changed to what was typed there; several pasted at once
 * fill the songs after it too.
 * @param {string[]} rows
 * @param {number} index
 * @param {string} typed
 * @returns {string}
 */
export function typedLink(rows, index, typed) {
  const next = [...rows];
  const found = typed.trim().split(/\s+/);
  found.slice(0, rows.length - index).forEach((link, i) => (next[index + i] = link));
  return next.join("\n");
}

/**
 * What each song is made from, in the order they play: its link, else the next uploaded
 * file. Shorter than the songs while one has neither, longer with a file too many.
 * @param {string[]} rows
 * @param {string[]} uploads
 * @returns {string[]}
 */
export function songSources(rows, uploads) {
  const files = [...uploads];
  return [...rows.map((link) => link || files.shift() || ""), ...files].filter(Boolean);
}

/**
 * The notes lines that name the songs (songs.settle); one left empty is found from its
 * sound. @param {string[]} names @returns {string}
 */
export function songNotes(names) {
  return names
    .map((name, i) => (name.trim() ? `song ${i + 1}: ${name.trim()}` : ""))
    .filter(Boolean)
    .join("\n");
}

/**
 * Whether a preset makes reels about a song: its text names the song or artist, or its
 * post caption is about the song.
 * @param {import("./api").Preset} preset
 * @returns {boolean}
 */
export function aboutSong(preset) {
  const named = (preset.text_blocks ?? []).some((b) =>
    /\{(song|artist)\}/.test(String(b.text ?? "")),
  );
  const caption = preset.post_caption ?? {};
  return (
    comparesSongs(preset) ||
    named ||
    (caption.enabled === true && (caption.about ?? "song") === "song")
  );
}

/**
 * Whether starting an edit with this preset asks to trim the video to its length or keep
 * all of it (the trim_choice feature): not for a song's preset, nor one that only upscales
 * (always the whole video).
 * @param {import("./api").Preset} preset
 * @returns {boolean}
 */
export function asksTrim(preset) {
  return !aboutSong(preset) && preset.upscale?.enabled !== true && preset.download_only !== true;
}
