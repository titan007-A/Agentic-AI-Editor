"use client";

import { ArrowDown, ArrowUp, Play, Plus, Sparkles, Trash2 } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { secondPictures } from "@/lib/song-parts.mjs";
import { cn } from "@/lib/utils";
import type {
  AnimationActor,
  AnimationCastMember,
  AnimationItem,
  AnimationPerson,
  AnimationPlan,
  AnimationScene,
  AnimationVisual,
  AnimationVisualKind,
} from "@/lib/api";

const SELECT =
  "min-h-11 w-full rounded-md border-[1.5px] border-foreground bg-[var(--field)] px-2 text-sm";

export const VISUALS: Record<AnimationVisualKind, string> = {
  title: "Headline",
  stat: "Big number",
  icons: "Characters / objects",
  compare: "A vs B",
  list: "List",
  timeline: "Timeline",
  place: "Place on a globe",
  quote: "Quote",
  reveal: "Mystery reveal",
  dots: "Glowing dots",
  scene: "Characters acting",
  country: "Country on the map",
  moment: "A painted moment (Song story)",
  verse: "Sung line (singer edit)",
};
// How the camera moves over a Song story moment's picture (plan.py CAMERAS).
const CAMERAS = [
  ["push_in", "Slowly closer"],
  ["pull_out", "Slowly back"],
  ["pan_left", "Pan left"],
  ["pan_right", "Pan right"],
  ["rise", "Rise up"],
  ["close_up", "Sudden close-up (the line that hits hardest)"],
  ["still", "Still"],
] as const;

/** How a singer edit's line shows the singer (animate/singer.py SHOTS). */
export const SHOTS = [
  ["hero", "Singer big, waist up"],
  ["close", "Singer's face, close"],
  ["far", "Singer small, far off"],
  ["print", "Photo as a torn print"],
  ["mirror", "Singer and their reflection"],
  ["echo", "Three fading copies"],
  ["silhouette", "Dark outline against the light"],
  ["words", "Only the words, huge"],
  ["painted", "Singer painted in (the Mac's image model)"],
] as const;

const SETTINGS = ["room", "street", "park", "office", "night", "school", "shop", "stage", "plain"];
const ACTIONS = [
  "idle",
  "talk",
  "walk_in",
  "walk_out",
  "run_in",
  "wave",
  "point",
  "think",
  "celebrate",
  "sad",
  "shocked",
  "angry",
  "shrug",
  "sit",
  "read",
  "give",
  "cry",
];
const FEELINGS = ["neutral", "happy", "sad", "angry", "surprised", "scared", "thinking"];
const LOOKS = ["man", "woman", "boy", "girl", "old man", "old woman"];
const blankActor = (name: string): AnimationActor => ({
  name,
  action: "idle",
  mood: "neutral",
  prop: "",
  says: "",
});

type Field = { key: keyof AnimationVisual; label: string; long?: boolean };

const FIELDS: Record<AnimationVisualKind, Field[]> = {
  title: [
    { key: "text", label: "Headline" },
    { key: "highlight", label: "Highlighted words" },
    { key: "kicker", label: "Small label above (optional)" },
  ],
  stat: [
    { key: "value", label: "Number" },
    { key: "prefix", label: "Before it ($, ~)" },
    { key: "suffix", label: "After it (million, %, years)" },
    { key: "text", label: "What it counts" },
  ],
  icons: [{ key: "text", label: "Caption" }],
  compare: [],
  list: [{ key: "text", label: "Title" }],
  timeline: [],
  place: [
    { key: "text", label: "Place" },
    { key: "detail", label: "Detail (country, era)" },
    { key: "emoji", label: "Pin emoji" },
  ],
  quote: [
    { key: "text", label: "Quote", long: true },
    { key: "by", label: "Who said it" },
  ],
  reveal: [
    { key: "text", label: "Question" },
    { key: "answer", label: "Answer" },
    { key: "emoji", label: "Emoji" },
  ],
  dots: [
    { key: "value", label: "Word or number (max 8)" },
    { key: "text", label: "Caption" },
  ],
  country: [
    { key: "text", label: "Country (as the voice says it)" },
    { key: "country", label: "Country on the map, if the voice says it another way (optional)" },
    { key: "value", label: "Number badge: #3 for a ranking, 5,580 for a count (optional)" },
    { key: "emoji", label: "Badge icon (one emoji, optional)" },
  ],
  scene: [
    { key: "text", label: "Title of this part (a name, a place, Years later...)" },
    { key: "detail", label: "Red note with an arrow at the first person (optional)" },
    { key: "emoji", label: "Big object beside them (one emoji, optional)" },
  ],
  moment: [],
  verse: [
    { key: "highlight", label: "Key words in red (words of the line)" },
    { key: "emoji", label: "Red doodle: ❓ ⭐ ❤️ ➡️ ❌ 👑 ✨ (or empty)" },
  ],
};

const ITEMS: Partial<Record<AnimationVisualKind, { keys: (keyof AnimationItem)[]; max: number }>> =
  {
    icons: { keys: ["emoji", "motion"], max: 3 },
    compare: { keys: ["emoji", "text", "value"], max: 2 },
    list: { keys: ["emoji", "text"], max: 5 },
    timeline: { keys: ["year", "text"], max: 5 },
    country: { keys: ["text", "emoji", "art"], max: 5 },
    verse: { keys: ["text"], max: 3 },
  };
const ITEM_LABEL: Record<keyof AnimationItem, string> = {
  emoji: "Emoji",
  text: "Text",
  year: "Year",
  value: "Value",
  motion: "Motion",
  art: "Card picture (what the AI paints)",
  image: "Picture file",
  art_seed: "Paint again",
};
const MOTIONS = [
  "pop",
  "float",
  "walk_left",
  "walk_right",
  "shake",
  "spin",
  "grow",
  "fall",
  "pulse",
];

export function blankVisual(kind: AnimationVisualKind = "title"): AnimationVisual {
  return {
    kind,
    text: "",
    highlight: "",
    kicker: "",
    value: "",
    prefix: "",
    suffix: "",
    detail: "",
    by: "",
    answer: "",
    emoji: "",
    items: [],
  };
}

const blankItem = (): AnimationItem => ({
  emoji: "",
  text: "",
  year: "",
  value: "",
  motion: "pop",
});

/**
 * The reel scene by scene: what the voice says and what is shown, each field editable,
 * scenes moved, removed, added, or written again by the AI. Edits are kept here until
 * saved; saving records the changed scenes' voice again.
 */
export function AnimationScenes({
  plan,
  saved,
  starts,
  busy,
  onChange,
  onRedo,
  onPlayFrom,
}: {
  plan: AnimationPlan;
  /** The reel as last saved: what its portraits were painted from. */
  saved?: AnimationPlan | null;
  /** When each scene starts in the preview (seconds). */
  starts: number[];
  busy: boolean;
  onChange: (plan: AnimationPlan) => void;
  onRedo: (index: number) => void;
  onPlayFrom: (seconds: number) => void;
}) {
  // A Song story and a singer edit have one scene a sung line, in the song's order and timed
  // to it: none added, moved or removed, and what is sung stays.
  const songStory = plan.style === "song";
  const sung = songStory || plan.style === "singer";
  // A Song story line on screen a long time has two pictures, a scene each: which is the second.
  const secondPicture = secondPictures(plan.song?.lines ?? []);
  function setScene(i: number, scene: AnimationScene) {
    onChange({ ...plan, scenes: plan.scenes.map((s, j) => (j === i ? scene : s)) });
  }
  function move(i: number, by: number) {
    const scenes = [...plan.scenes];
    const [one] = scenes.splice(i, 1);
    scenes.splice(i + by, 0, one);
    onChange({ ...plan, scenes });
  }
  function remove(i: number) {
    onChange({ ...plan, scenes: plan.scenes.filter((_, j) => j !== i) });
  }
  function add() {
    onChange({
      ...plan,
      scenes: [...plan.scenes, { narration: "", visual: blankVisual("title"), hold: 0.35 }],
    });
  }

  return (
    <div className="space-y-3">
      <div className="grid gap-3 sm:grid-cols-2">
        <div className="space-y-1">
          <Label htmlFor="anim-title">
            {sung ? "Title (the reel's name)" : "Title (small, at the top)"}
          </Label>
          <Input
            id="anim-title"
            value={plan.title}
            onChange={(e) => onChange({ ...plan, title: e.target.value })}
          />
        </div>
        <div className={sung ? "hidden" : "space-y-1"}>
          <Label htmlFor="anim-cta">Last line (said and shown with the Follow button)</Label>
          <Input
            id="anim-cta"
            value={plan.cta}
            onChange={(e) => onChange({ ...plan, cta: e.target.value })}
          />
        </div>
      </div>
      {songStory && plan.song && (
        <PeopleEditor
          people={plan.song.people ?? []}
          saved={saved?.song?.people ?? []}
          onChange={(people) => onChange({ ...plan, song: { ...plan.song!, people } })}
        />
      )}
      {!sung && (
        <CastEditor cast={plan.cast ?? []} onChange={(cast) => onChange({ ...plan, cast })} />
      )}
      {plan.scenes.map((scene, i) => {
        const v = scene.visual;
        const items = ITEMS[v.kind];
        return (
          <div
            key={i}
            className="space-y-3 rounded-lg border-[1.5px] border-foreground p-3"
            data-testid="scene"
          >
            <div className="flex flex-wrap items-center gap-2">
              <span className="font-hand text-xl font-bold">Scene {i + 1}</span>
              {starts[i] !== undefined && (
                <Button
                  size="sm"
                  variant="ghost"
                  onClick={() => onPlayFrom(starts[i])}
                  aria-label={`Play from scene ${i + 1}`}
                >
                  <Play className="size-3.5" /> {starts[i].toFixed(1)} s
                </Button>
              )}
              <div className={cn("ml-auto flex gap-1", sung && "hidden")}>
                <Button
                  size="icon"
                  variant="ghost"
                  disabled={i === 0}
                  onClick={() => move(i, -1)}
                  aria-label="Move up"
                >
                  <ArrowUp className="size-4" />
                </Button>
                <Button
                  size="icon"
                  variant="ghost"
                  disabled={i === plan.scenes.length - 1}
                  onClick={() => move(i, 1)}
                  aria-label="Move down"
                >
                  <ArrowDown className="size-4" />
                </Button>
                <Button
                  size="icon"
                  variant="ghost"
                  disabled={plan.scenes.length <= 1}
                  onClick={() => remove(i)}
                  aria-label="Remove scene"
                >
                  <Trash2 className="size-4" />
                </Button>
              </div>
            </div>
            {sung ? (
              <div className="space-y-1">
                <Label>
                  {songStory && secondPicture[i] ? "Lyric line (its second picture)" : "Lyric line"}
                </Label>
                <p className="text-base font-semibold" data-testid="sung-line">
                  {scene.narration}
                </p>
              </div>
            ) : (
              <div className="space-y-1">
                <Label htmlFor={`narration-${i}`}>Voice says</Label>
                <Textarea
                  id={`narration-${i}`}
                  rows={2}
                  value={scene.narration}
                  onChange={(e) => setScene(i, { ...scene, narration: e.target.value })}
                />
              </div>
            )}
            {v.kind === "moment" && (
              <div className="space-y-1">
                <Label htmlFor={`camera-${i}`}>Camera</Label>
                <select
                  id={`camera-${i}`}
                  className={SELECT}
                  value={v.camera || "push_in"}
                  onChange={(e) =>
                    setScene(i, { ...scene, visual: { ...v, camera: e.target.value } })
                  }
                >
                  {CAMERAS.map(([k, label]) => (
                    <option key={k} value={k}>
                      {label}
                    </option>
                  ))}
                </select>
              </div>
            )}
            <div className={songStory ? "hidden" : "grid gap-3 sm:grid-cols-2"}>
              {v.kind === "verse" && (
                <div className="space-y-1">
                  <Label htmlFor={`shot-${i}`}>How the singer is shown</Label>
                  <select
                    id={`shot-${i}`}
                    className={SELECT}
                    value={v.shot || "hero"}
                    onChange={(e) =>
                      setScene(i, { ...scene, visual: { ...v, shot: e.target.value } })
                    }
                  >
                    {SHOTS.map(([k, label]) => (
                      <option key={k} value={k}>
                        {label}
                      </option>
                    ))}
                  </select>
                </div>
              )}
              <div className={cn("space-y-1", sung && "hidden")}>
                <Label htmlFor={`kind-${i}`}>Shows</Label>
                <select
                  id={`kind-${i}`}
                  className={SELECT}
                  value={v.kind}
                  onChange={(e) =>
                    setScene(i, {
                      ...scene,
                      visual: { ...v, kind: e.target.value as AnimationVisualKind },
                    })
                  }
                >
                  {Object.entries(VISUALS)
                    .filter(([k]) => k === v.kind || (k !== "moment" && k !== "verse"))
                    .map(([k, label]) => (
                      <option key={k} value={k}>
                        {label}
                      </option>
                    ))}
                </select>
              </div>
              {FIELDS[v.kind].map((f) => (
                <div key={f.key} className={f.long ? "space-y-1 sm:col-span-2" : "space-y-1"}>
                  <Label htmlFor={`${f.key}-${i}`}>{f.label}</Label>
                  {f.long ? (
                    <Textarea
                      id={`${f.key}-${i}`}
                      rows={2}
                      value={String(v[f.key] ?? "")}
                      onChange={(e) =>
                        setScene(i, { ...scene, visual: { ...v, [f.key]: e.target.value } })
                      }
                    />
                  ) : (
                    <Input
                      id={`${f.key}-${i}`}
                      value={String(v[f.key] ?? "")}
                      onChange={(e) =>
                        setScene(i, { ...scene, visual: { ...v, [f.key]: e.target.value } })
                      }
                    />
                  )}
                </div>
              ))}
            </div>
            {items && (
              <div className="space-y-2">
                {v.items.slice(0, items.max).map((item, k) => (
                  <div key={k} className="flex flex-wrap items-end gap-2">
                    {items.keys.map((key) => (
                      <div
                        key={key}
                        className={
                          key === "text" || key === "art"
                            ? "min-w-40 flex-1 space-y-1"
                            : "w-28 space-y-1"
                        }
                      >
                        <Label htmlFor={`${key}-${i}-${k}`} className="text-xs">
                          {v.kind === "verse" ? "Side note" : ITEM_LABEL[key]} {k + 1}
                        </Label>
                        {key === "motion" ? (
                          <select
                            id={`${key}-${i}-${k}`}
                            className={SELECT}
                            value={item.motion}
                            onChange={(e) => {
                              const next = v.items.map((it, j) =>
                                j === k ? { ...it, motion: e.target.value } : it,
                              );
                              setScene(i, { ...scene, visual: { ...v, items: next } });
                            }}
                          >
                            {MOTIONS.map((m) => (
                              <option key={m} value={m}>
                                {m.replace("_", " ")}
                              </option>
                            ))}
                          </select>
                        ) : (
                          <Input
                            id={`${key}-${i}-${k}`}
                            value={String(item[key] ?? "")}
                            onChange={(e) => {
                              const next = v.items.map((it, j) =>
                                j === k ? { ...it, [key]: e.target.value } : it,
                              );
                              setScene(i, { ...scene, visual: { ...v, items: next } });
                            }}
                          />
                        )}
                      </div>
                    ))}
                    {item.image && (
                      // eslint-disable-next-line @next/next/no-img-element
                      <img
                        src={`/api/animation-images/${item.image}`}
                        alt={`${item.text}'s card picture`}
                        className="h-14 w-11 shrink-0 rounded border-[1.5px] border-foreground object-cover"
                      />
                    )}
                    <Button
                      size="icon"
                      variant="ghost"
                      onClick={() =>
                        setScene(i, {
                          ...scene,
                          visual: { ...v, items: v.items.filter((_, j) => j !== k) },
                        })
                      }
                      aria-label={`Remove item ${k + 1}`}
                    >
                      <Trash2 className="size-4" />
                    </Button>
                  </div>
                ))}
                {v.items.length < items.max && (
                  <Button
                    size="sm"
                    variant="outline"
                    onClick={() =>
                      setScene(i, { ...scene, visual: { ...v, items: [...v.items, blankItem()] } })
                    }
                  >
                    <Plus className="size-3.5" />{" "}
                    {v.kind === "verse" ? "Add a side note" : "Add item"}
                  </Button>
                )}
              </div>
            )}
            {plan.style !== "map" && (
              <div className="flex items-start gap-3">
                {v.image && (
                  // eslint-disable-next-line @next/next/no-img-element
                  <img
                    src={`/api/animation-images/${v.image}`}
                    alt={`Scene ${i + 1}'s painting`}
                    className="h-28 w-16 shrink-0 rounded border-[1.5px] border-foreground object-cover"
                  />
                )}
                <div className="min-w-0 flex-1 space-y-1">
                  <Label htmlFor={`art-${i}`}>
                    {sung
                      ? "The picture (what the AI paints, people and all; a name from People is drawn as they look)"
                      : "Painting behind it (what the AI paints)"}
                  </Label>
                  <Textarea
                    id={`art-${i}`}
                    rows={2}
                    value={v.art ?? ""}
                    onChange={(e) =>
                      setScene(i, { ...scene, visual: { ...v, art: e.target.value } })
                    }
                  />
                  {v.art && (
                    <Button
                      size="sm"
                      variant="ghost"
                      onClick={() =>
                        setScene(i, { ...scene, visual: { ...v, art_seed: (v.art_seed ?? 0) + 1 } })
                      }
                    >
                      Paint it again
                    </Button>
                  )}
                </div>
              </div>
            )}
            {v.kind === "scene" && (
              <ActorsEditor
                index={i}
                visual={v}
                cast={plan.cast ?? []}
                onChange={(visual) => setScene(i, { ...scene, visual })}
              />
            )}
            <Button size="sm" variant="outline" disabled={busy} onClick={() => onRedo(i)}>
              <Sparkles className="size-3.5" /> Write this scene again
            </Button>
          </div>
        );
      })}
      {!sung && (
        <Button variant="outline" onClick={add} disabled={plan.scenes.length >= 24}>
          <Plus className="size-4" /> Add a scene
        </Button>
      )}
      <div className="space-y-1">
        <Label htmlFor="anim-caption">Post caption</Label>
        <Textarea
          id="anim-caption"
          rows={10}
          value={plan.caption}
          onChange={(e) => onChange({ ...plan, caption: e.target.value })}
        />
      </div>
    </div>
  );
}

/**
 * A Song story's people: a name the story uses and how they look in every picture. Where the
 * likeness model is, each is painted once as a portrait and every picture with them is painted
 * from it; a changed look (or "Paint the portrait again") paints a new one, and those pictures,
 * when saved.
 */
function PeopleEditor({
  people,
  saved,
  onChange,
}: {
  people: AnimationPerson[];
  saved: AnimationPerson[];
  onChange: (people: AnimationPerson[]) => void;
}) {
  const set = (k: number, update: Partial<AnimationPerson>) =>
    onChange(people.map((p, j) => (j === k ? { ...p, ...update } : p)));
  // A portrait is out of date once its look, or the number to paint it again, isn't the saved one.
  const outdated = (p: AnimationPerson) => {
    const was = saved.find((s) => s.image && s.image === p.image);
    return !!was && (was.look !== p.look || (was.art_seed ?? 0) !== (p.art_seed ?? 0));
  };
  const portraits = people.some((p) => p.image);
  return (
    <div
      className="space-y-2 rounded-lg border-[1.5px] border-dashed border-foreground/50 p-3"
      data-testid="people"
    >
      <Label>
        {portraits
          ? "People in the story (each painted once as a portrait; every picture with them is painted from it)"
          : "People in the story (painted the same way in every picture)"}
      </Label>
      {people.map((p, k) => {
        const old = outdated(p);
        return (
          <div key={k} className="flex items-start gap-2" data-testid="person">
            {p.image && (
              <a
                href={`/api/animation-images/${p.image}`}
                target="_blank"
                rel="noreferrer"
                className="shrink-0"
                aria-label={`Open ${p.name || "this person"}'s portrait`}
              >
                {/* eslint-disable-next-line @next/next/no-img-element */}
                <img
                  src={`/api/animation-images/${p.image}`}
                  alt={`${p.name || "This person"}'s portrait`}
                  className={cn(
                    "h-24 w-[54px] rounded border-[1.5px] border-foreground object-cover",
                    old && "opacity-40",
                  )}
                />
              </a>
            )}
            {!p.image && portraits && (
              // someone in no picture yet (or whose portrait couldn't be painted): room kept
              <div
                className="h-24 w-[54px] shrink-0 rounded border-[1.5px] border-dashed border-foreground/40"
                aria-hidden
              />
            )}
            <div className="grid min-w-0 flex-1 gap-2 sm:grid-cols-[minmax(0,140px)_minmax(0,1fr)]">
              <Input
                aria-label={`Person ${k + 1}'s name`}
                value={p.name}
                onChange={(e) => set(k, { name: e.target.value })}
              />
              <Input
                aria-label={`How ${p.name || `person ${k + 1}`} looks`}
                value={p.look}
                onChange={(e) => set(k, { look: e.target.value })}
              />
              {old ? (
                <p className="text-xs text-muted-foreground sm:col-span-2" data-testid="repaint">
                  A new portrait of {p.name || "them"}, and the pictures with them, are painted when
                  you save.
                </p>
              ) : (
                p.image && (
                  <div className="sm:col-span-2">
                    <Button
                      size="sm"
                      variant="ghost"
                      onClick={() => set(k, { art_seed: (p.art_seed ?? 0) + 1 })}
                    >
                      Paint the portrait again
                    </Button>
                  </div>
                )
              )}
            </div>
            <Button
              size="icon"
              variant="ghost"
              onClick={() => onChange(people.filter((_, j) => j !== k))}
              aria-label={`Remove ${p.name || "person"}`}
            >
              <Trash2 className="size-4" />
            </Button>
          </div>
        );
      })}
      {people.length < 5 && (
        <Button
          size="sm"
          variant="outline"
          onClick={() => onChange([...people, { name: "", look: "" }])}
        >
          <Plus className="size-3.5" /> Add a person
        </Button>
      )}
    </div>
  );
}

/** The story's characters: a name and a look each; the same name looks the same all through. */
function CastEditor({
  cast,
  onChange,
}: {
  cast: AnimationCastMember[];
  onChange: (cast: AnimationCastMember[]) => void;
}) {
  return (
    <div className="space-y-2 rounded-lg border-[1.5px] border-dashed border-foreground/50 p-3">
      <div className="font-hand text-xl font-bold">Characters</div>
      {!cast.length && (
        <p className="text-xs text-muted-foreground">
          None: this reel has no characters. Add one to act in &quot;Characters acting&quot; scenes.
        </p>
      )}
      {cast.map((member, k) => (
        <div key={k} className="flex flex-wrap items-end gap-2">
          <div className="min-w-32 flex-1 space-y-1">
            <Label htmlFor={`cast-name-${k}`} className="text-xs">
              Name
            </Label>
            <Input
              id={`cast-name-${k}`}
              value={member.name}
              onChange={(e) =>
                onChange(cast.map((c, j) => (j === k ? { ...c, name: e.target.value } : c)))
              }
            />
          </div>
          <div className="w-36 space-y-1">
            <Label htmlFor={`cast-look-${k}`} className="text-xs">
              Looks like
            </Label>
            <select
              id={`cast-look-${k}`}
              className={SELECT}
              value={member.look}
              onChange={(e) =>
                onChange(cast.map((c, j) => (j === k ? { ...c, look: e.target.value } : c)))
              }
            >
              {LOOKS.map((l) => (
                <option key={l} value={l}>
                  {l}
                </option>
              ))}
            </select>
          </div>
          <Button
            size="icon"
            variant="ghost"
            onClick={() => onChange(cast.filter((_, j) => j !== k))}
            aria-label={`Remove ${member.name || "character"}`}
          >
            <Trash2 className="size-4" />
          </Button>
        </div>
      ))}
      {cast.length < 4 && (
        <Button
          size="sm"
          variant="outline"
          onClick={() => onChange([...cast, { name: `Person ${cast.length + 1}`, look: "man" }])}
        >
          <Plus className="size-3.5" /> Add a character
        </Button>
      )}
    </div>
  );
}

/** Who acts in a character scene, and where: 1-2 actors from the cast. */
function ActorsEditor({
  index,
  visual,
  cast,
  onChange,
}: {
  index: number;
  visual: AnimationVisual;
  cast: AnimationCastMember[];
  onChange: (visual: AnimationVisual) => void;
}) {
  const actors = visual.actors ?? [];
  const names = cast.map((c) => c.name).filter(Boolean);
  const set = (k: number, actor: AnimationActor) =>
    onChange({ ...visual, actors: actors.map((a, j) => (j === k ? actor : a)) });
  const choose = (
    id: string,
    label: string,
    value: string,
    options: string[],
    pick: (v: string) => void,
  ) => (
    <div className="w-32 space-y-1">
      <Label htmlFor={id} className="text-xs">
        {label}
      </Label>
      <select id={id} className={SELECT} value={value} onChange={(e) => pick(e.target.value)}>
        {(options.includes(value) ? options : [value, ...options]).map((o) => (
          <option key={o} value={o}>
            {o.replace("_", " ")}
          </option>
        ))}
      </select>
    </div>
  );
  return (
    <div className="space-y-2">
      <div className="flex flex-wrap gap-2">
        {choose(`setting-${index}`, "Where", visual.setting || "room", SETTINGS, (setting) =>
          onChange({ ...visual, setting }),
        )}
        {choose(
          `crowd-${index}`,
          "People around",
          String(visual.crowd ?? 0),
          ["0", "1", "2", "3", "4", "5", "6", "7", "8"],
          (crowd) => onChange({ ...visual, crowd: Number(crowd) }),
        )}
      </div>
      {actors.map((actor, k) => (
        <div key={k} className="flex flex-wrap items-end gap-2 rounded-md bg-[var(--field)] p-2">
          {choose(`actor-${index}-${k}`, `Who ${k + 1}`, actor.name, names, (name) =>
            set(k, { ...actor, name }),
          )}
          {choose(`action-${index}-${k}`, "Does", actor.action, ACTIONS, (action) =>
            set(k, { ...actor, action }),
          )}
          {choose(`mood-${index}-${k}`, "Feels", actor.mood, FEELINGS, (mood) =>
            set(k, { ...actor, mood }),
          )}
          <div className="w-20 space-y-1">
            <Label htmlFor={`prop-${index}-${k}`} className="text-xs">
              Holds
            </Label>
            <Input
              id={`prop-${index}-${k}`}
              value={actor.prop}
              placeholder="🎁"
              onChange={(e) => set(k, { ...actor, prop: e.target.value })}
            />
          </div>
          <div className="min-w-40 flex-1 space-y-1">
            <Label htmlFor={`says-${index}-${k}`} className="text-xs">
              Says (bubble, optional)
            </Label>
            <Input
              id={`says-${index}-${k}`}
              value={actor.says}
              onChange={(e) => set(k, { ...actor, says: e.target.value })}
            />
          </div>
          <Button
            size="icon"
            variant="ghost"
            onClick={() => onChange({ ...visual, actors: actors.filter((_, j) => j !== k) })}
            aria-label={`Remove actor ${k + 1}`}
          >
            <Trash2 className="size-4" />
          </Button>
        </div>
      ))}
      {actors.length < 2 && (
        <Button
          size="sm"
          variant="outline"
          onClick={() =>
            onChange({
              ...visual,
              actors: [...actors, blankActor(names[actors.length] ?? names[0] ?? "Sam")],
            })
          }
        >
          <Plus className="size-3.5" /> Add someone to this scene
        </Button>
      )}
    </div>
  );
}
