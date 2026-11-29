import { describe, it, expect } from "vitest";
import {
  MAX_ANECDOTE_TITLE_LEN,
  MAX_FITS_WHEN_LEN,
  MAX_SAMPLE_LEN,
  MAX_SHOWS_LEN,
  MAX_STORY_LEN,
  dossierState,
  emptyAnecdote,
  personalityHint,
  validateAnecdote,
  validateSample,
  type PersonalityRow,
} from "@/lib/queries/personality";

/**
 * Unit tests for the pure helpers behind the personality page (anecdotes and the dossier) and
 * the generate panel's hint. No DOM, no network: per the frontend test layout the page
 * component stays untested.
 */

function row(over: Partial<PersonalityRow> = {}): PersonalityRow {
  return {
    id: 1,
    dossier: "",
    dossier_updated_at: null,
    dossier_stale: false,
    letter_tone: "neutral",
    letter_focus: "balanced",
    style_rules: "",
    style_no_dashes: true,
    style_no_antithesis: true,
    style_candidate_first: true,
    style_no_fit_claims: true,
    style_dossier: "",
    style_updated_at: null,
    updated_at: "2026-07-12T00:00:00Z",
    ...over,
  };
}

describe("validateAnecdote (mirror of AnecdoteSerializer)", () => {
  it("passes a vibe-only anecdote with a title and a story", () => {
    expect(
      validateAnecdote({
        ...emptyAnecdote(),
        title: "Grandmother",
        story: "I cared for her.",
      }),
    ).toEqual({});
  });

  it("needs a title and a story, blank or not", () => {
    const errors = validateAnecdote({
      ...emptyAnecdote(),
      title: "  ",
      story: "",
    });
    expect(Object.keys(errors).sort()).toEqual(["story", "title"]);
  });

  it("asks a story when it fits", () => {
    const draft = {
      ...emptyAnecdote(),
      title: "Highlands",
      story: "I walked the trail.",
      use: "story" as const,
    };
    expect(validateAnecdote(draft)).toHaveProperty("fits_when");
    expect(
      validateAnecdote({ ...draft, fits_when: "A Scottish employer." }),
    ).toEqual({});
  });

  it("caps every field at the model's length", () => {
    const errors = validateAnecdote({
      title: "x".repeat(MAX_ANECDOTE_TITLE_LEN + 1),
      story: "x".repeat(MAX_STORY_LEN + 1),
      shows: "x".repeat(MAX_SHOWS_LEN + 1),
      use: "story",
      fits_when: "x".repeat(MAX_FITS_WHEN_LEN + 1),
    });
    expect(Object.keys(errors).sort()).toEqual([
      "fits_when",
      "shows",
      "story",
      "title",
    ]);
  });

  it("starts a new anecdote vibe-only", () => {
    expect(emptyAnecdote().use).toBe("vibe");
  });
});

describe("dossierState", () => {
  it("none without a dossier and nothing to write it from", () => {
    expect(dossierState(row())).toBe("none");
  });
  it("stale when an anecdote says more than the dossier, written or not", () => {
    expect(dossierState(row({ dossier_stale: true }))).toBe("stale");
    expect(dossierState(row({ dossier: "d", dossier_stale: true }))).toBe(
      "stale",
    );
  });
  it("fresh when there's a dossier and nothing newer", () => {
    expect(dossierState(row({ dossier: "d" }))).toBe("fresh");
  });
});

describe("personalityHint", () => {
  it("silent when unticked or while the row is still loading", () => {
    expect(personalityHint(false, row())).toBeNull();
    expect(personalityHint(true, undefined)).toBeNull();
  });
  it("nags when there's no personality yet: the letter can't reflect it", () => {
    const hint = personalityHint(true, row());
    expect(hint).toMatch(/reflect who you are/i);
    expect(hint).toMatch(/anecdote/i);
  });
  it("silent once there's a dossier", () => {
    expect(personalityHint(true, row({ dossier: "Calm." }))).toBeNull();
  });
});

describe("validateSample (mirror of the rebuild view)", () => {
  it("needs some text, up to the cap", () => {
    expect(validateSample("  ")).toMatch(/paste/i);
    expect(validateSample("x".repeat(MAX_SAMPLE_LEN + 1))).toMatch(
      new RegExp(String(MAX_SAMPLE_LEN)),
    );
    expect(validateSample("x".repeat(MAX_SAMPLE_LEN))).toBeNull();
  });
});
