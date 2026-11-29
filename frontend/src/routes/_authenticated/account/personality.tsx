import { useState } from "react";
import { createFileRoute } from "@tanstack/react-router";
import { toast } from "sonner";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Label } from "@/components/ui/label";
import { Separator } from "@/components/ui/separator";
import { Textarea } from "@/components/ui/textarea";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import {
  MAX_DOSSIER_LEN,
  MAX_STYLE_RULES_LEN,
  dossierState,
  useAnecdotes,
  useDeleteAnecdote,
  usePersonality,
  useRebuildDossier,
  useRebuildStyleDossier,
  TONE_OPTIONS,
  FOCUS_OPTIONS,
  type LetterTone,
  type LetterFocus,
  type Anecdote,
  type LetterSettings,
  styleState,
  useUpdateLetterSettings,
} from "@/lib/queries/personality";
import { SectionTitle } from "@/components/heading";
import { AnecdoteEditor } from "@/components/personality/anecdote-editor";

export const Route = createFileRoute("/_authenticated/account/personality")({
  component: PersonalityPage,
});

const STATE_LABEL = {
  none: "not written yet",
  stale: "your anecdotes say more",
  fresh: "up to date",
} as const;

/** Where to start, when there's nothing yet: the questions the old questionnaire asked. */
const IDEAS = [
  "What do you lose track of time doing?",
  "Where did you grow up, and what did you see there?",
  "What's a rule you happily break?",
  "What's a small thing you're disproportionately proud of?",
  "What problem can you not stop thinking about?",
];

function PersonalityPage() {
  const personality = usePersonality();
  const anecdotes = useAnecdotes();
  const deleteAnecdote = useDeleteAnecdote();
  const rebuild = useRebuildDossier();
  const rebuildStyle = useRebuildStyleDossier();
  const settings = useUpdateLetterSettings();
  // Its own mutation, so saving the dossier doesn't show the other buttons as saving.
  const dossierSave = useUpdateLetterSettings();
  // Its own mutation, so saving the rules doesn't show the sample's button as saving.
  const rulesSave = useUpdateLetterSettings();
  const [sample, setSample] = useState<string | null>(null);
  if (personality.data && sample === null)
    setSample(personality.data.writing_sample);
  const [rules, setRules] = useState<string | null>(null);
  if (personality.data && rules === null)
    setRules(personality.data.style_rules);
  // Seeded from the server once; refetches must not clobber edits (adjust-state-
  // during-render, same pattern as the content card's server re-seed).
  const [dossier, setDossier] = useState<string | null>(null);
  if (personality.data && dossier === null)
    setDossier(personality.data.dossier);
  // The anecdote being edited: null when the dialog is closed, "new" for a new one.
  const [editing, setEditing] = useState<Anecdote | "new" | null>(null);

  if (!personality.data || dossier === null || !anecdotes.data)
    return <p className="text-sm">loading…</p>;
  const row = personality.data;
  const list = anecdotes.data;

  const state = dossierState(row);
  const dossierDirty = dossier.trim() !== row.dossier.trim();
  const showsSomething = list.some((a) => a.shows.trim());

  const styleFresh = styleState(row);
  const sampleDirty =
    sample !== null && sample.trim() !== row.writing_sample.trim();
  const rulesDirty = rules !== null && rules.trim() !== row.style_rules.trim();

  function saveSetting(patch: Partial<LetterSettings>) {
    settings.mutate(patch, {
      onError: () => toast.error("Could not save the letter setting"),
    });
  }
  function saveRules() {
    rulesSave.mutate(
      { style_rules: (rules ?? "").trim() },
      {
        // The server stores one trimmed rule per line: show that, not the draft.
        onSuccess: (saved) => {
          setRules(saved.style_rules);
          toast.success("Style rules saved");
        },
        onError: () => toast.error("Could not save the style rules"),
      },
    );
  }
  function saveSample() {
    settings.mutate(
      { writing_sample: (sample ?? "").trim() },
      {
        onSuccess: () => toast.success("Writing sample saved"),
        onError: () => toast.error("Could not save the writing sample"),
      },
    );
  }
  function saveDossier() {
    dossierSave.mutate(
      { dossier: (dossier ?? "").trim() },
      {
        onSuccess: (saved) => {
          setDossier(saved.dossier);
          toast.success("Personality saved");
        },
        onError: () => toast.error("Could not save the personality"),
      },
    );
  }

  function onRebuild() {
    rebuild.mutate(undefined, {
      onSuccess: (result) => {
        const text = result.dossier ?? "";
        if (!text) {
          toast.error("Nothing came back: the personality stays as it was");
          return;
        }
        setDossier(text);
        toast.success("Personality written from your anecdotes");
      },
      onError: () => toast.error("Could not write the personality"),
    });
  }

  function onDelete(anecdote: Anecdote) {
    if (!confirm(`Delete "${anecdote.title}"? It can't be brought back.`))
      return;
    deleteAnecdote.mutate(anecdote.id, {
      onSuccess: () => toast.success("Anecdote deleted"),
      onError: () => toast.error("Could not delete the anecdote"),
    });
  }

  function onRebuildStyle() {
    rebuildStyle.mutate(undefined, {
      onSuccess: () => toast.success("Writing dossier rebuilt"),
      onError: () => toast.error("Could not rebuild the writing dossier"),
    });
  }

  return (
    <div className="space-y-5">
      <div>
        <SectionTitle>Personality</SectionTitle>
        <p className="text-sm text-muted-foreground">
          Anecdotes are stories from your life, in your words. Each one says
          what it shows about you, and that is what your letters draw on. Only
          the ones you mark as a story are ever told, and only to a reader they
          fit. Claude can collect them with you through the connector: ask it to
          interview you.
        </p>
      </div>

      <div className="space-y-3">
        <div className="flex flex-wrap items-center gap-2">
          <h3 className="text-sm font-medium">Anecdotes</h3>
          <span className="text-xs text-muted-foreground">{list.length}</span>
          <Button
            size="sm"
            variant="outline"
            className="ml-auto"
            onClick={() => setEditing("new")}
          >
            Add an anecdote
          </Button>
        </div>
        {list.length === 0 ? (
          <div className="space-y-1 text-sm text-muted-foreground">
            <p>None yet. Somewhere to start:</p>
            <ul className="list-inside list-disc">
              {IDEAS.map((idea) => (
                <li key={idea}>{idea}</li>
              ))}
            </ul>
          </div>
        ) : (
          <ul className="divide-y border">
            {list.map((a) => (
              <li key={a.id} className="space-y-1 p-3">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="text-sm font-medium">{a.title}</span>
                  <Badge variant={a.use === "story" ? "default" : "outline"}>
                    {a.use === "story" ? "Story" : "Vibe only"}
                  </Badge>
                  <div className="ml-auto flex gap-1">
                    <Button
                      size="sm"
                      variant="ghost"
                      onClick={() => setEditing(a)}
                    >
                      Edit
                    </Button>
                    <Button
                      size="sm"
                      variant="ghost"
                      onClick={() => onDelete(a)}
                      disabled={deleteAnecdote.isPending}
                    >
                      Delete
                    </Button>
                  </div>
                </div>
                <p className="text-sm text-muted-foreground">
                  {a.shows || "Doesn't say yet what it shows."}
                </p>
                {a.use === "story" && (
                  <p className="text-xs text-muted-foreground">
                    Fits when: {a.fits_when}
                  </p>
                )}
              </li>
            ))}
          </ul>
        )}
        {editing !== null && (
          <AnecdoteEditor
            key={editing === "new" ? "new" : editing.id}
            anecdote={editing === "new" ? null : editing}
            open
            onOpenChange={(open) => !open && setEditing(null)}
          />
        )}
      </div>

      <div className="space-y-2">
        <div className="flex flex-wrap items-center gap-2">
          <h3 className="text-sm font-medium">Who you are</h3>
          <Badge variant="outline">{STATE_LABEL[state]}</Badge>
        </div>
        <Textarea
          id="dossier"
          value={dossier}
          rows={5}
          maxLength={MAX_DOSSIER_LEN}
          placeholder="Your traits, values, motives and how you work, in a few sentences."
          onChange={(e) => setDossier(e.target.value)}
        />
        <p className="text-xs text-muted-foreground">
          No facts in here: no names, places, employers or dates. Every letter
          leans on it for tone and emphasis, none quotes it.
        </p>
        <div className="flex flex-wrap items-center gap-3">
          <Button
            onClick={saveDossier}
            disabled={!dossierDirty || dossierSave.isPending}
          >
            {dossierSave.isPending ? "Saving…" : "Save"}
          </Button>
          <Button
            variant="outline"
            onClick={onRebuild}
            disabled={!showsSomething || rebuild.isPending}
          >
            {rebuild.isPending ? "Writing…" : "Write it from my anecdotes"}
          </Button>
        </div>
      </div>
      <Separator />

      <div className="space-y-4">
        <div>
          <h3 className="text-sm font-medium">Cover-letter voice</h3>
          <p className="text-sm text-muted-foreground">
            The default tone × focus for every letter, your style rules, and a
            sample of your own writing the model imitates. A run can override
            the tone/focus for one application.
          </p>
        </div>

        <div className="grid grid-cols-2 gap-3">
          <div className="space-y-1">
            <Label>Tone</Label>
            <Select
              value={row.letter_tone}
              onValueChange={(v) =>
                saveSetting({ letter_tone: v as LetterTone })
              }
            >
              <SelectTrigger>
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {TONE_OPTIONS.map((o) => (
                  <SelectItem key={o.value} value={o.value}>
                    {o.label}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>
          <div className="space-y-1">
            <Label>Focus</Label>
            <Select
              value={row.letter_focus}
              onValueChange={(v) =>
                saveSetting({ letter_focus: v as LetterFocus })
              }
            >
              <SelectTrigger>
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {FOCUS_OPTIONS.map((o) => (
                  <SelectItem key={o.value} value={o.value}>
                    {o.label}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>
        </div>

        <div className="space-y-1">
          <Label htmlFor="style-rules">Style rules</Label>
          <Textarea
            id="style-rules"
            value={rules ?? ""}
            rows={4}
            maxLength={MAX_STYLE_RULES_LEN}
            placeholder="One rule per line, e.g. No exclamation marks."
            onChange={(e) => setRules(e.target.value)}
          />
          <p className="text-xs text-muted-foreground">
            One rule per line. Every letter follows them, jac&apos;s own and the
            ones Claude writes. The four checks flag a slip as a warning; they
            never rewrite the letter.
          </p>
          <div className="flex flex-wrap items-center gap-4">
            <Button
              onClick={saveRules}
              disabled={!rulesDirty || rulesSave.isPending}
            >
              {rulesSave.isPending ? "Saving…" : "Save rules"}
            </Button>
            <div className="flex items-center gap-2">
              <Checkbox
                id="style-no-dashes"
                checked={row.style_no_dashes}
                onCheckedChange={(v) =>
                  saveSetting({ style_no_dashes: v === true })
                }
              />
              <Label htmlFor="style-no-dashes">
                Check for dashes as punctuation
              </Label>
            </div>
            <div className="flex items-center gap-2">
              <Checkbox
                id="style-no-antithesis"
                checked={row.style_no_antithesis}
                onCheckedChange={(v) =>
                  saveSetting({ style_no_antithesis: v === true })
                }
              />
              <Label htmlFor="style-no-antithesis">
                Check for &ldquo;not X but Y&rdquo;
              </Label>
            </div>
            <div className="flex items-center gap-2">
              <Checkbox
                id="style-candidate-first"
                checked={row.style_candidate_first}
                onCheckedChange={(v) =>
                  saveSetting({ style_candidate_first: v === true })
                }
              />
              <Label htmlFor="style-candidate-first">
                Check that the letter opens with me
              </Label>
            </div>
            <div className="flex items-center gap-2">
              <Checkbox
                id="style-no-fit-claims"
                checked={row.style_no_fit_claims}
                onCheckedChange={(v) =>
                  saveSetting({ style_no_fit_claims: v === true })
                }
              />
              <Label htmlFor="style-no-fit-claims">
                Check for &ldquo;exactly what you&rsquo;re looking for&rdquo;
              </Label>
            </div>
          </div>
        </div>

        <div className="space-y-1">
          <Label htmlFor="writing-sample">Writing sample</Label>
          <Textarea
            id="writing-sample"
            value={sample ?? ""}
            rows={6}
            placeholder="Paste a few paragraphs you wrote — an email, a blog post, an old cover letter…"
            onChange={(e) => setSample(e.target.value)}
          />
          <div className="flex items-center gap-3">
            <Button
              onClick={saveSample}
              disabled={!sampleDirty || settings.isPending}
            >
              {settings.isPending ? "Saving…" : "Save sample"}
            </Button>
            <Badge variant="outline">
              {styleFresh === "none"
                ? "no style yet"
                : styleFresh === "stale"
                  ? "rebuilds on the next generation"
                  : "up to date"}
            </Badge>
            <Button
              size="sm"
              variant="outline"
              className="ml-auto"
              onClick={onRebuildStyle}
              disabled={styleFresh === "none" || rebuildStyle.isPending}
            >
              {rebuildStyle.isPending ? "Rebuilding…" : "Rebuild now"}
            </Button>
          </div>
          {row.style_dossier && (
            <p className="whitespace-pre-wrap rounded-sm border bg-muted/40 p-3 text-sm">
              {row.style_dossier}
            </p>
          )}
        </div>
      </div>
    </div>
  );
}
