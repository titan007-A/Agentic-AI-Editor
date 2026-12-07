import assert from "node:assert/strict";
import { test } from "node:test";

import { partsSections } from "../src/lib/preset-parts.mjs";

const sections = [
  { title: "General", fields: [{ path: "label" }, { path: "max_duration" }] },
  { title: "Captions", fields: [{ path: "captions.enabled" }] },
  { title: "Branding", fields: [{ path: "logo.file" }, { path: "intro" }] },
];

test("a parts preset shows only the settings it uses", () => {
  assert.deepEqual(partsSections(sections, true), [
    { title: "General", fields: [{ path: "label" }] },
  ]);
  assert.deepEqual(partsSections(sections), [
    { title: "Branding", fields: [{ path: "logo.file" }] },
  ]);
});
