"use client";

import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";

/** A link for each song of a reel that compares several, in the order they play, and a name
 * for the ones the person wants to name themselves. */
export function SongInputs({
  links,
  names,
  onLink,
  onName,
}: {
  links: string[];
  names: string[];
  onLink: (index: number, value: string) => void;
  onName: (index: number, value: string) => void;
}) {
  return (
    <fieldset className="space-y-3">
      <legend className="text-sm font-medium">
        {links.length} songs by one singer, in the order they play
      </legend>
      {links.map((link, i) => (
        <div key={i} className="grid gap-2 sm:grid-cols-[1fr_12rem]">
          <div className="space-y-1">
            <Label htmlFor={`song-link-${i}`}>Song {i + 1} link</Label>
            <Input
              id={`song-link-${i}`}
              inputMode="url"
              autoComplete="off"
              placeholder="https://..."
              value={link}
              onChange={(e) => onLink(i, e.target.value)}
              onPaste={(e) => {
                // An input drops line breaks, which would run several links into one.
                const pasted = e.clipboardData.getData("text").trim();
                if (!/\s/.test(pasted)) return;
                e.preventDefault();
                onLink(i, pasted);
              }}
            />
          </div>
          <div className="space-y-1">
            <Label htmlFor={`song-name-${i}`}>Song {i + 1} name</Label>
            <Input
              id={`song-name-${i}`}
              maxLength={80}
              placeholder="found by itself"
              value={names[i] ?? ""}
              onChange={(e) => onName(i, e.target.value)}
            />
          </div>
        </div>
      ))}
      <p className="text-xs text-muted-foreground">
        The best part of each song is picked and its own sound is kept. Uploaded files take the
        songs without a link, in order.
      </p>
    </fieldset>
  );
}
