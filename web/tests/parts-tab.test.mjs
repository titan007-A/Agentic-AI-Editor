import assert from "node:assert/strict";
import { test } from "node:test";

import {
  clock,
  keptForm,
  keptText,
  lengthProblem,
  PARTS_DEFAULTS,
  partsChoices,
  partShape,
  videoFolders,
  waitingText,
} from "../src/lib/parts-tab.mjs";

test("a length reads as minutes and seconds", () => {
  assert.equal(clock(90), "1:30");
  assert.equal(clock(150), "2:30");
  assert.equal(clock(125.4), "2:05");
  assert.equal(clock(59.6), "1:00");
});

test("the form opens with 1:30 to 2:30 and nothing wrong", () => {
  assert.equal(lengthProblem(PARTS_DEFAULTS), null);
  assert.deepEqual(partsChoices(PARTS_DEFAULTS), {
    shortest: 90,
    longest: 150,
    label: "Part {part}",
    last_label: "Last Episode",
    position: "bottom",
    page_name: "",
  });
});

test("lengths out of range or the wrong way round are said before starting", () => {
  const form = (shortest, longest) => ({ ...PARTS_DEFAULTS, shortest, longest });
  assert.match(lengthProblem(form("", "150")), /shortest is 10 to 600/);
  assert.match(lengthProblem(form("5", "150")), /shortest is 10 to 600/);
  assert.match(lengthProblem(form("90", "901")), /longest is 20 to 900/);
  assert.match(lengthProblem(form("90", "2.5")), /longest/);
  assert.match(lengthProblem(form("200", "150")), /longer than the longest/);
  assert.equal(lengthProblem(form("120", "120")), null);
});

test("without the label nothing is written on the parts", () => {
  const sent = partsChoices({ ...PARTS_DEFAULTS, labelled: false, page_name: " @page " });
  assert.equal(sent.label, "");
  assert.equal(sent.last_label, "");
  assert.equal(sent.page_name, "@page");
});

test("what was chosen last time comes back, and nonsense doesn't", () => {
  const form = { ...PARTS_DEFAULTS, shortest: "60", labelled: false, position: "top-left" };
  assert.deepEqual(keptForm(keptText(form)), form);
  assert.deepEqual(keptForm(keptText({ ...form, position: "bottom" })).position, "bottom");
  assert.deepEqual(keptForm(null), PARTS_DEFAULTS);
  assert.deepEqual(keptForm("not json"), PARTS_DEFAULTS);
  assert.deepEqual(keptForm('{"shortest": 60, "position": "middle"}'), PARTS_DEFAULTS);
  assert.deepEqual(keptForm("[1]"), PARTS_DEFAULTS);
});

test("a form kept before the label moved to the bottom opens with it at the bottom", () => {
  const before = JSON.stringify({ shortest: "60", position: "top-left", page_name: "@page" });
  assert.deepEqual(keptForm(before), {
    ...PARTS_DEFAULTS,
    shortest: "60",
    page_name: "@page",
  });
});

const part = (id, number, of, preset = "story-parts-9x16") => ({
  id,
  preset,
  edl: { part: number, parts: of },
});
const job = (id, outputs, parent_id = null) => ({ id, parent_id, outputs });

test("each video is one folder, with the parts made again inside it", () => {
  const story = job("story", [part(1, 1, 3), part(2, 2, 3), part(3, 3, 3)]);
  const again = job("again", [part(9, 2, 3)], "story");
  const twice = job("twice", [part(12, 2, 3)], "again");
  const other = job("other", [part(5, 1, 2), part(6, 2, 2)]);
  // Newest first, as the server lists them.
  const folders = videoFolders([twice, again, other, story]);
  assert.deepEqual(
    folders.map((f) => [f.video.id, f.again.map((j) => j.id)]),
    [
      ["story", ["twice", "again"]],
      ["other", []],
    ],
  );
  // One of each number, in order; of a part made again, the newest.
  assert.deepEqual(
    folders[0].parts.map((p) => [p.output.edl.part, p.output.id, p.job.id]),
    [
      [1, 1, "story"],
      [2, 12, "twice"],
      [3, 3, "story"],
    ],
  );
  assert.equal(folders[0].planned, 3);
  assert.equal(folders[1].parts.length, 2);
});

test("a trial's folder has its one part and knows how many the video has", () => {
  const [folder] = videoFolders([job("trial", [part(1, 1, 14)])]);
  assert.equal(folder.parts.length, 1);
  assert.equal(folder.planned, 14);
  assert.equal(
    waitingText(13),
    "Trial ready: part 1 is made. 13 more parts are planned and waiting.",
  );
  assert.match(waitingText(1), /1 more part is planned/);
});

test("a part made again whose video is not listed is a folder of its own", () => {
  const [folder] = videoFolders([job("again", [part(9, 2, 3)], "gone")]);
  assert.equal(folder.video.id, "again");
  assert.deepEqual(
    folder.parts.map((p) => p.output.id),
    [9],
  );
  assert.equal(folder.planned, 3);
  // A job still running has no parts yet, and jobs that point at each other don't hang.
  assert.deepEqual(videoFolders([job("new", [])])[0].parts, []);
  assert.ok(videoFolders([job("a", [], "b"), job("b", [], "a")]).length >= 1);
});

test("parts open vertical, the earlier wide ones wide", () => {
  assert.equal(partShape("story-parts-9x16"), "9 / 16");
  assert.equal(partShape("story-parts-16x9"), "16 / 9");
});
