import assert from "node:assert/strict";
import { test } from "node:test";

import {
  counts,
  entryFields,
  fieldLabel,
  fieldNotes,
  nextValues,
  optional,
  presetFields,
  textFields,
} from "../src/lib/preset-fields.mjs";

// rishab's IMG_5071 and IMG_5101, as the server sends them.
const series = {
  name: "img-5071-9x16",
  text_blocks: [
    { anchor: "top", text: "Si amas las canciones" },
    { anchor: "bottom", text: "Día {day} : Canción : {song_number}" },
  ],
};
const named = {
  name: "img-5101-9x16",
  text_blocks: [
    { anchor: "top", text: "Los temas" },
    { anchor: "bottom", text: "{song} ({year}) – {artist}" },
    { anchor: "bottom", text: "Sígueme para más" },
  ],
};

test("a preset needs its own words in braces, not the song, artist or headline", () => {
  assert.deepEqual(presetFields(series), ["day", "song_number"]);
  assert.deepEqual(presetFields(named), ["year"]);
  assert.deepEqual(
    presetFields({ name: "x", text_blocks: [{ anchor: "top", text: "{headline}" }] }),
    [],
  );
  assert.deepEqual(presetFields({ name: "x" }), []);
});

test("words a PDF gives above or below take the place of the blocks there", () => {
  assert.deepEqual(presetFields(series, ["top", "bottom"]), []);
  assert.deepEqual(presetFields(series, ["top"]), ["day", "song_number"]);
  assert.deepEqual(presetFields(named, ["bottom"]), []);
});

test("fields are labelled in words and only numbers count up", () => {
  assert.equal(fieldLabel("song_number"), "Song number");
  assert.equal(fieldLabel("day"), "Day");
  assert.ok(counts("song_number"));
  assert.ok(!counts("day"));
  assert.ok(!counts("year"));
});

test("three videos are songs 34, 35 and 36 of the same day", () => {
  const values = { day: "12", song_number: "34" };
  const used = {};
  const notes = [0, 1, 2].map(() => fieldNotes(["day", "song_number"], values, used));
  assert.deepEqual(notes, [
    "day: 12\nsong number: 34",
    "day: 12\nsong number: 35",
    "day: 12\nsong number: 36",
  ]);
  assert.deepEqual(nextValues(values, used), { day: "12", song_number: "37" });
});

test("a job whose preset doesn't use a field doesn't use up a number", () => {
  const values = { day: "3", song_number: "9", year: "1992" };
  const used = {};
  assert.equal(fieldNotes(["year"], values, used), "year: 1992");
  assert.equal(fieldNotes(["day", "song_number"], values, used), "day: 3\nsong number: 9");
  assert.deepEqual(nextValues(values, used), { day: "3", song_number: "10", year: "1992" });
});

test("a number that isn't one is given as typed", () => {
  const used = {};
  assert.equal(fieldNotes(["song_number"], { song_number: " 7a " }, used), "song number: 7a");
  assert.deepEqual(nextValues({ song_number: "7a" }, used), { song_number: "7a" });
});

test("a block writing {headline} keeps its fields when the PDF gives the words above", () => {
  const preset = {
    text_blocks: [
      { anchor: "top", text: "{headline}\n\nSONG: { {song} }\n- {year} -" },
      { anchor: "bottom", text: "Día {day}" },
    ],
  };
  assert.deepEqual(presetFields(preset, ["top", "bottom"]), ["year"]);
  assert.deepEqual(presetFields(preset), ["year", "day"]);
});

test("an empty year is left for the editor to find", () => {
  assert.equal(optional("year"), true);
  assert.equal(fieldNotes(["year", "day"], { year: " ", day: "3" }, {}), "day: 3");
  assert.equal(fieldNotes(["year"], { year: "1981" }, {}), "year: 1981");
});

test("a year the PDF writes beside the name isn't asked for", () => {
  const aman = {
    name: "60s",
    text_blocks: [
      { anchor: "top", text: "{headline}\n\nSONG: { {song} }\n- {year} -" },
      { anchor: "bottom", text: "Día {day}" },
    ],
  };
  assert.deepEqual(entryFields(aman, { top: "Una frase", bottom: "", year: "1966" }), ["day"]);
  assert.deepEqual(entryFields(aman, { top: "", bottom: "", year: "" }), ["year", "day"]);
  assert.deepEqual(entryFields(aman, undefined), ["year", "day"]);
  // the bottom text replaced by the PDF's: its fields go too
  assert.deepEqual(entryFields(aman, { top: "", bottom: "Abajo", year: "1970" }), []);
});

test("a random field isn't asked for, but can still be made random", () => {
  const random = { ...series, random_fields: { day: [1, 100], song_number: [1, 5] } };
  assert.deepEqual(presetFields(random), []);
  assert.deepEqual(presetFields({ ...series, random_fields: { day: [1, 100] } }), ["song_number"]);
  assert.deepEqual(textFields(random), ["day", "song_number"]);
  assert.deepEqual(textFields(named), ["year"]);
});

test("a selection becomes its words and which place in the text it is", async () => {
  const { selectionColor, hasWords } = await import("../src/lib/preset-fields.mjs");
  const text = "WHERE MUSIC SPEAKS\nlouder than music";
  const second = text.lastIndexOf("music");
  assert.deepEqual(selectionColor(text, second, second + 5), { words: "music", occurrence: 1 });
  assert.deepEqual(selectionColor(text, 6, 11), { words: "MUSIC", occurrence: 0 });
  // Spaces around are left out; across the line break; part of a word.
  assert.deepEqual(selectionColor(text, 11, 25), { words: "SPEAKS\nlouder", occurrence: 0 });
  assert.deepEqual(selectionColor(text, 14, 17), { words: "EAK", occurrence: 0 });
  assert.equal(selectionColor(text, 5, 6), null);
  assert.equal(hasWords(text, "speaks louder"), true);
  assert.equal(hasWords(text, "rock"), false);
});

test("only presets that aren't about a song ask whether to trim", async () => {
  const { aboutSong, asksTrim } = await import("../src/lib/preset-fields.mjs");
  // aman's 80s (names the song, caption about it) and military (caption about the video).
  const eighties = {
    text_blocks: [{ anchor: "top", text: "{song}" }],
    post_caption: { enabled: true, about: "song" },
  };
  const military = {
    text_blocks: [{ anchor: "bottom", text: "Sígueme" }],
    post_caption: { enabled: true, about: "video" },
  };
  assert.equal(aboutSong(eighties), true);
  assert.equal(asksTrim(eighties), false);
  assert.equal(asksTrim(military), true);
  // A caption about the song names it even with no {song} in the text.
  assert.equal(asksTrim({ post_caption: { enabled: true, about: "song" } }), false);
  // No post caption at all: nothing says it is about a song.
  assert.equal(asksTrim({ post_caption: { enabled: false, about: "song" } }), true);
  assert.equal(asksTrim({ text_blocks: [{ text: "by {artist}" }] }), false);
  // An upscale is always the whole video.
  assert.equal(asksTrim({ upscale: { enabled: true } }), false);
});

test("songs to compare take a link each, uploads filling the ones without", async () => {
  const { asksTrim, comparesSongs, songLinks, songNotes, songSources, typedLink } =
    await import("../src/lib/preset-fields.mjs");
  const preset = { name: "three", songs: { enabled: true, count: 3 } };
  assert.equal(comparesSongs(preset), true);
  assert.equal(comparesSongs({ name: "x", songs: { enabled: false } }), false);
  assert.equal(comparesSongs(undefined), false);
  assert.equal(asksTrim(preset), false);
  // What was typed in the one box before the preset was chosen stays.
  assert.deepEqual(songLinks("https://a\nhttps://b", 3), ["https://a", "https://b", ""]);
  assert.equal(typedLink(["https://a", "", ""], 2, "https://c"), "https://a\n\nhttps://c");
  // Three pasted at once fill the three; a fourth has nowhere to go.
  assert.equal(
    typedLink(["", "", ""], 0, "https://a\nhttps://b  https://c https://d"),
    "https://a\nhttps://b\nhttps://c",
  );
  assert.equal(typedLink(["https://a", "https://b", ""], 0, ""), "\nhttps://b\n");
  assert.deepEqual(songSources(["https://a", "", ""], ["upload:1/x.mp4"]), [
    "https://a",
    "upload:1/x.mp4",
  ]);
  assert.deepEqual(songSources(["", "b", "c"], ["u1", "u2"]), ["u1", "b", "c", "u2"]);
  assert.equal(songNotes(["", " Hello ", ""]), "song 2: Hello");
});
