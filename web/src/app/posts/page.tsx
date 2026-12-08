"use client";

import { Bot, Copy, Download, Lightbulb, Trash2 } from "lucide-react";
import { useCallback, useEffect, useState } from "react";
import { toast } from "sonner";

import { ClaudeConnectCard } from "@/components/claude-connect";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { useMe } from "@/hooks/use-me";
import { api, errorText, type StoryIdea, type StoryPost } from "@/lib/api";

const LANGS = [
  ["it", "Italian"],
  ["es", "Spanish"],
  ["en", "English"],
  ["fr", "French"],
  ["pt", "Portuguese"],
] as const;
const FIELD = "h-11 w-full rounded-md border border-input bg-background px-3 text-base md:text-sm";

const busy = (p: StoryPost) => p.status === "queued" || p.status === "running";

function Waiting({ post }: { post: StoryPost }) {
  if (post.status === "failed")
    return <p className="text-sm break-words text-destructive">Failed: {post.error}</p>;
  if (!busy(post)) return null;
  return (
    <p className="animate-pulse text-sm text-muted-foreground">
      {post.status === "queued" ? "Waiting its turn" : post.message || "Starting"}…
    </p>
  );
}

function PostCard({ post, remove }: { post: StoryPost; remove: () => void }) {
  const { result, asked } = post;
  const files = result.files ?? [];
  const slides = result.slides ?? [];
  const left = slides.filter((s) => !s.kept);
  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-base break-words">
          {asked.singer}: {asked.idea}
        </CardTitle>
        <p className="text-sm text-muted-foreground">@{asked.page}</p>
      </CardHeader>
      <CardContent className="space-y-3">
        <Waiting post={post} />
        {files.length > 0 && (
          <>
            <div className="flex snap-x gap-3 overflow-x-auto pb-2">
              {files.map((name, n) => (
                <a
                  key={name}
                  href={`/api/posts/${post.id}/slides/${n}?download=true`}
                  className="shrink-0 snap-start"
                  title={`Download slide ${n + 1}`}
                >
                  {/* eslint-disable-next-line @next/next/no-img-element */}
                  <img
                    src={`/api/posts/${post.id}/slides/${n}`}
                    alt={`Slide ${n + 1}`}
                    loading="lazy"
                    width={216}
                    height={270}
                    className="h-[270px] w-[216px] rounded-md border"
                  />
                </a>
              ))}
            </div>
            <p className="text-sm whitespace-pre-wrap">{result.caption}</p>
            <div className="flex flex-wrap gap-2">
              <Button asChild>
                <a href={`/api/posts/${post.id}/zip`}>
                  <Download /> All slides (.zip)
                </a>
              </Button>
              <Button
                variant="outline"
                onClick={() =>
                  navigator.clipboard
                    .writeText(result.caption ?? "")
                    .then(() => toast.success("Caption copied"))
                    .catch(() => toast.error("Select the caption and copy it"))
                }
              >
                <Copy /> Copy caption
              </Button>
            </div>
            <details className="rounded-md border p-3 text-sm">
              <summary className="cursor-pointer py-1 font-medium">
                Read before posting: meaning and sources
              </summary>
              <div className="mt-2 space-y-3 break-words">
                <div>
                  <p className="font-medium">Cover: {result.cover}</p>
                  <p>{result.cover_meaning}</p>
                  {result.cover_why && (
                    <p className="text-destructive">Check: {result.cover_why}</p>
                  )}
                </div>
                {slides
                  .filter((s) => s.kept)
                  .map((s, n) => (
                    <div key={n}>
                      <p className="font-medium">{s.text}</p>
                      <p>{s.meaning}</p>
                      <p className="text-muted-foreground">Second source: {s.also}</p>
                    </div>
                  ))}
                {left.length > 0 && (
                  <div>
                    <p className="font-medium">Left out</p>
                    {left.map((s, n) => (
                      <p key={n} className="text-muted-foreground">
                        {s.text} ({s.why})
                      </p>
                    ))}
                  </div>
                )}
                <p className="text-muted-foreground">
                  Meanings are machine translations. Sources: {(result.sources ?? []).join(" | ")}
                </p>
                <p className="text-muted-foreground">
                  Photos: {(result.photos ?? []).map((p) => p.page).join(" | ") || "none found"}
                </p>
              </div>
            </details>
          </>
        )}
        {post.status !== "running" && (
          <Button variant="ghost" onClick={remove}>
            <Trash2 /> Delete
          </Button>
        )}
      </CardContent>
    </Card>
  );
}

export default function PostsPage() {
  const me = useMe();
  const [pages, setPages] = useState<string[]>([]);
  const [posts, setPosts] = useState<StoryPost[]>([]);
  const [page, setPage] = useState("");
  const [singer, setSinger] = useState("");
  const [idea, setIdea] = useState("");
  const [lang, setLang] = useState("it");
  const [singers, setSingers] = useState("");
  const [sending, setSending] = useState(false);
  const [connecting, setConnecting] = useState(false);
  const allowed = me?.features?.includes("story_posts");

  const load = useCallback(
    () =>
      api.posts().then((got) => {
        setPages(got.pages);
        setPosts(got.posts);
        setPage((now) => now || got.pages[0] || "");
      }),
    [],
  );
  useEffect(() => {
    if (allowed) load().catch((err) => toast.error(errorText(err)));
  }, [allowed, load]);
  const working = posts.some(busy);
  useEffect(() => {
    if (!working) return;
    const every = window.setInterval(() => load().catch(() => {}), 4000);
    return () => window.clearInterval(every);
  }, [working, load]);

  const send = async (start: () => Promise<StoryPost>, said: string) => {
    setSending(true);
    try {
      await start();
      await load();
      toast.success(said);
    } catch (err) {
      toast.error(errorText(err));
    } finally {
      setSending(false);
    }
  };

  const use = (found: StoryIdea, language: string) => {
    setSinger(found.singer);
    setIdea(found.idea);
    setLang(language);
    window.scrollTo({ top: 0, behavior: "smooth" });
  };

  if (me && !allowed)
    return <p className="text-muted-foreground">Posts aren&apos;t on for this account.</p>;

  const ideas = posts.find((p) => p.kind === "ideas");
  return (
    <div className="space-y-6">
      <Card className="tape">
        <CardHeader>
          <CardTitle>Make a story post</CardTitle>
        </CardHeader>
        <CardContent>
          <form
            className="space-y-4"
            onSubmit={(e) => {
              e.preventDefault();
              send(
                () => api.makePost({ page, singer: singer.trim(), idea: idea.trim(), lang }),
                "Making it: this takes a few minutes",
              );
            }}
          >
            <div className="grid gap-4 sm:grid-cols-2">
              <div className="space-y-1">
                <Label htmlFor="page">Page</Label>
                <select
                  id="page"
                  className={FIELD}
                  value={page}
                  onChange={(e) => setPage(e.target.value)}
                >
                  {pages.map((p) => (
                    <option key={p} value={p}>
                      @{p}
                    </option>
                  ))}
                </select>
              </div>
              <div className="space-y-1">
                <Label htmlFor="lang">Language</Label>
                <select
                  id="lang"
                  className={FIELD}
                  value={lang}
                  onChange={(e) => setLang(e.target.value)}
                >
                  {LANGS.map(([code, name]) => (
                    <option key={code} value={code}>
                      {name}
                    </option>
                  ))}
                </select>
              </div>
            </div>
            <div className="space-y-1">
              <Label htmlFor="singer">Singer or band</Label>
              <Input
                id="singer"
                required
                minLength={2}
                maxLength={80}
                value={singer}
                onChange={(e) => setSinger(e.target.value)}
                placeholder="Anna Oxa"
              />
            </div>
            <div className="space-y-1">
              <Label htmlFor="idea">The story</Label>
              <Textarea
                id="idea"
                required
                minLength={5}
                maxLength={300}
                value={idea}
                onChange={(e) => setIdea(e.target.value)}
                placeholder="her punk debut at Sanremo 1978"
              />
            </div>
            <Button type="submit" disabled={sending || !page}>
              Make the post
            </Button>
          </form>
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-2">
            <Lightbulb className="size-5" /> No story in mind?
          </CardTitle>
        </CardHeader>
        <CardContent className="space-y-3">
          <div className="space-y-1">
            <Label htmlFor="singers">Singers (up to 5, separated by commas)</Label>
            <Input
              id="singers"
              value={singers}
              onChange={(e) => setSingers(e.target.value)}
              placeholder="Anna Oxa, Mina"
            />
          </div>
          <Button
            variant="outline"
            disabled={sending || !singers.trim()}
            onClick={() =>
              send(
                () =>
                  api.makeStoryIdeas({
                    singers: singers
                      .split(",")
                      .map((s) => s.trim())
                      .filter(Boolean)
                      .slice(0, 5),
                    lang,
                  }),
                "Reading their news",
              )
            }
          >
            Suggest stories
          </Button>
          {ideas && <Waiting post={ideas} />}
          {(ideas?.result.ideas ?? []).map((found, n) => (
            <div key={n} className="space-y-1 rounded-md border p-3 text-sm break-words">
              <p className="font-medium">
                {found.singer}: {found.idea}
              </p>
              <p>{found.hook}</p>
              <p className="text-muted-foreground">{found.why}</p>
              <Button variant="outline" onClick={() => use(found, ideas!.asked.lang)}>
                Use this
              </Button>
            </div>
          ))}
        </CardContent>
      </Card>

      <div className="space-y-3">
        <Button
          variant="outline"
          aria-expanded={connecting}
          onClick={() => setConnecting((now) => !now)}
        >
          <Bot /> Connect Claude
        </Button>
        {!connecting && (
          <p className="text-sm text-muted-foreground">
            Can&apos;t read the post&apos;s language? Claude can read a post and tell you what each
            slide says and whether it is right.
          </p>
        )}
        {connecting && <ClaudeConnectCard tab="posts" />}
      </div>

      {posts
        .filter((p) => p.kind === "post")
        .map((p) => (
          <PostCard
            key={p.id}
            post={p}
            remove={() => {
              if (!window.confirm("Delete this post and its slides?")) return;
              api
                .deletePost(p.id)
                .then(load)
                .catch((err) => toast.error(errorText(err)));
            }}
          />
        ))}
    </div>
  );
}
