// Plain JavaScript so node --test can run it without a build step.

// The settings a preset that cuts into parts uses, by section; the rest would do nothing.
const USED = {
  General: ["label", "platform", "aspect_ratio", "resolution", "fps", "bitrate_mbps"],
  Framing: ["framing.background"],
  Audio: ["audio.language", "audio.loudness_lufs", "audio.true_peak_db"],
  Branding: ["logo.file", "logo.position", "logo.opacity", "logo.width", "logo.margin"],
};

/**
 * The editor's sections cut down to what a parts preset uses.
 * @template {{ title: string, fields: { path: string }[] }} S
 * @param {S[]} sections
 * @param {boolean} [general] only the General section (shown first), else all but it
 * @returns {S[]}
 */
export function partsSections(sections, general = false) {
  return sections
    .filter((section) => section.title in USED && (section.title === "General") === general)
    .map((section) => ({
      ...section,
      fields: section.fields.filter((field) => USED[section.title].includes(field.path)),
    }));
}
