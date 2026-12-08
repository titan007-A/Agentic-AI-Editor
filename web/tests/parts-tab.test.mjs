import assert from "node:assert/strict";
import { test } from "node:test";

import {
  clock,
  keptForm,
  lengthProblem,
  PARTS_DEFAULTS,
  partsChoices,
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
    position: "top-left",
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
  const kept = JSON.stringify({ shortest: "60", labelled: false, position: "bottom", x: 1 });
  assert.deepEqual(keptForm(kept), {
    ...PARTS_DEFAULTS,
    shortest: "60",
    labelled: false,
    position: "bottom",
  });
  assert.deepEqual(keptForm(null), PARTS_DEFAULTS);
  assert.deepEqual(keptForm("not json"), PARTS_DEFAULTS);
  assert.deepEqual(keptForm('{"shortest": 60, "position": "middle"}'), PARTS_DEFAULTS);
  assert.deepEqual(keptForm("[1]"), PARTS_DEFAULTS);
});
