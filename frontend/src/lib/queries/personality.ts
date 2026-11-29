import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/lib/api";
import { runAiJob, type AiJob } from "./jobs";

/** `/api/spa/personality/anecdotes/`: a story from the user's life, in their words. Its facts
 *  live in `story` only; `shows` is what it says about them, without facts. `vibe` stories are
 *  never told in a letter; a `story` may be, where `fits_when` matches the posting. */
export type AnecdoteUse = "vibe" | "story";
export type Anecdote = {
  id: number;
  title: string;
  story: string;
  shows: string;
  use: AnecdoteUse;
  fits_when: string;
  created_at: string;
  updated_at: string;
};
export type AnecdoteInput = Pick<
  Anecdote,
  "title" | "story" | "shows" | "use" | "fits_when"
>;

export type LetterTone = "personal" | "neutral" | "formal";
export type LetterFocus = "soft_skill" | "balanced" | "technical";

/** `/api/spa/personality/`: who the user is (the dossier, without facts) and the letter defaults. */
export type PersonalityRow = {
  id: number;
  dossier: string;
  dossier_updated_at: string | null;
  /** An anecdote says more than the dossier: one changed after it, or there is none yet. */
  dossier_stale: boolean;
  letter_tone: LetterTone;
  letter_focus: LetterFocus;
  /** One rule per line: every letter writer follows them, jac's own and Claude's. */
  style_rules: string;
  /** jac's own checks behind the rules: a slip comes back as a warning. */
  style_no_dashes: boolean;
  style_no_antithesis: boolean;
  style_candidate_first: boolean;
  style_no_fit_claims: boolean;
  writing_sample: string;
  style_dossier: string;
  sample_updated_at: string | null;
  style_built_at: string | null;
  updated_at: string;
};

export const TONE_OPTIONS: { value: LetterTone; label: string }[] = [
  { value: "personal", label: "Personal" },
  { value: "neutral", label: "Neutral" },
  { value: "formal", label: "Formal" },
];
export const FOCUS_OPTIONS: { value: LetterFocus; label: string }[] = [
  { value: "soft_skill", label: "Soft-skill focus" },
  { value: "balanced", label: "Balanced" },
  { value: "technical", label: "Technical focus" },
];

const URL = "/api/spa/personality/";
const KEY = ["personality"];

export const USE_OPTIONS: { value: AnecdoteUse; label: string }[] = [
  { value: "vibe", label: "Vibe only: never told, only what it shows" },
  { value: "story", label: "Story: may open a letter where it fits" },
];

/** Mirrors PersonalityProfile.style_rules' max_length (spa/models.py). */
export const MAX_STYLE_RULES_LEN = 2000;
/** Mirrors spa/models.py: the dossier and an anecdote's fields. */
export const MAX_DOSSIER_LEN = 2000;
export const MAX_ANECDOTE_TITLE_LEN = 120;
export const MAX_STORY_LEN = 3000;
export const MAX_SHOWS_LEN = 500;
export const MAX_FITS_WHEN_LEN = 500;

/* ---------- pure helpers (unit-tested) ---------- */

export function emptyAnecdote(): AnecdoteInput {
  return { title: "", story: "", shows: "", use: "vibe", fits_when: "" };
}

/** Mirror of AnecdoteSerializer: an error per field, {} when it saves. */
export function validateAnecdote(
  draft: AnecdoteInput,
): Partial<Record<keyof AnecdoteInput, string>> {
  const errors: Partial<Record<keyof AnecdoteInput, string>> = {};
  const caps: [keyof AnecdoteInput, number][] = [
    ["title", MAX_ANECDOTE_TITLE_LEN],
    ["story", MAX_STORY_LEN],
    ["shows", MAX_SHOWS_LEN],
    ["fits_when", MAX_FITS_WHEN_LEN],
  ];
  if (!draft.title.trim()) errors.title = "It needs a title.";
  if (!draft.story.trim()) errors.story = "It needs the story.";
  if (draft.use === "story" && !draft.fits_when.trim())
    errors.fits_when =
      "A story to tell says when it fits: the employers, sectors or places it opens a letter for.";
  for (const [field, cap] of caps)
    if (draft[field].trim().length > cap)
      errors[field] = `Keep it under ${cap} characters.`;
  return errors;
}

/** Mirrors PersonalityProfile.dossier_stale: "none" without a dossier and nothing to write it
 *  from, "stale" when an anecdote says more than it, "fresh" otherwise. */
export function dossierState(
  row: Pick<PersonalityRow, "dossier" | "dossier_stale">,
): "none" | "stale" | "fresh" {
  if (row.dossier_stale) return "stale";
  return row.dossier.trim() ? "fresh" : "none";
}

/** Style-dossier freshness — mirrors PersonalityProfile.style_stale server-side.
 *  Generation rebuilds it automatically on the next run (ensure_style_dossier). */
export function styleState(
  row: Pick<
    PersonalityRow,
    "writing_sample" | "style_dossier" | "sample_updated_at" | "style_built_at"
  >,
): "none" | "stale" | "fresh" {
  if (!row.writing_sample.trim()) return "none";
  if (!row.style_dossier || !row.style_built_at) return "stale";
  if (
    row.sample_updated_at &&
    Date.parse(row.sample_updated_at) > Date.parse(row.style_built_at)
  )
    return "stale";
  return "fresh";
}

export function personalityHint(
  capable: boolean,
  row: PersonalityRow | undefined,
): string | null {
  if (!capable || !row) return null;
  if (row.dossier.trim()) return null;
  return (
    "No personality yet: the letter can't reflect who you are. Add a few anecdotes " +
    "under Account → Personality, and write the description from them."
  );
}

/* ---------- query hooks ---------- */

export function usePersonality(enabled = true) {
  return useQuery({
    queryKey: KEY,
    queryFn: () => api<PersonalityRow>(URL),
    enabled,
  });
}

export type LetterSettings = Pick<
  PersonalityRow,
  | "dossier"
  | "letter_tone"
  | "letter_focus"
  | "style_rules"
  | "style_no_dashes"
  | "style_no_antithesis"
  | "style_candidate_first"
  | "style_no_fit_claims"
  | "writing_sample"
>;

export function useUpdateLetterSettings() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (patch: Partial<LetterSettings>) =>
      api<PersonalityRow>(URL, {
        method: "PATCH",
        body: JSON.stringify(patch),
      }),
    onSuccess: () => qc.invalidateQueries({ queryKey: KEY }),
  });
}

export function useRebuildDossier() {
  const qc = useQueryClient();
  return useMutation({
    // Any executor can distil — no grade gate, unlike generation. Blank body =
    // the user's default executor ([fullstack]-chat-assistant-rework can add a pick).
    mutationFn: () =>
      runAiJob(() =>
        api<AiJob<{ dossier: string }>>(`${URL}rebuild/`, { method: "POST" }),
      ),
    onSuccess: () => qc.invalidateQueries({ queryKey: KEY }),
  });
}

/** Same endpoint as useRebuildDossier; kind="style" force-rebuilds the writing-style
 *  dossier (ensure_style_dossier) instead of the personality one. */
export function useRebuildStyleDossier() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () =>
      runAiJob(() =>
        api<AiJob<{ dossier: string }>>(`${URL}rebuild/`, {
          method: "POST",
          body: JSON.stringify({ kind: "style" }),
        }),
      ),
    onSuccess: () => qc.invalidateQueries({ queryKey: KEY }),
  });
}

const ANECDOTES_URL = "/api/spa/personality/anecdotes/";
const ANECDOTES_KEY = ["personality", "anecdotes"];

export function useAnecdotes() {
  return useQuery({
    queryKey: ANECDOTES_KEY,
    queryFn: () => api<Anecdote[]>(ANECDOTES_URL),
  });
}

/** Create (no id) or change one. Both refresh the profile too: its `dossier_stale` moves. */
export function useSaveAnecdote() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ id, ...input }: AnecdoteInput & { id?: number }) =>
      api<Anecdote>(id ? `${ANECDOTES_URL}${id}/` : ANECDOTES_URL, {
        method: id ? "PATCH" : "POST",
        body: JSON.stringify(input),
      }),
    onSuccess: () => qc.invalidateQueries({ queryKey: KEY }),
  });
}

export function useDeleteAnecdote() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: number) =>
      api<void>(`${ANECDOTES_URL}${id}/`, { method: "DELETE" }),
    onSuccess: () => qc.invalidateQueries({ queryKey: KEY }),
  });
}
