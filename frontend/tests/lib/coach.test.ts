import { describe, expect, it } from "vitest";
import {
  COACH_SCOPES,
  coachExportName,
  coachKeyFromHash,
  coachLinkUrl,
  coachText,
  DEFAULT_COACH_SCOPES,
  formatDay,
  initialLang,
  parseScopes,
  responsesLine,
  toggleScope,
} from "@/lib/coach";

/**
 * The coach link (Account → Career coach, and jac.<domain>/coach/): the key in the URL's fragment,
 * the picks, the page's language, its dates, the responses as a count, and the Excel's name.
 */

const KEY = "coach_" + "a1B2-c3_".repeat(5);

describe("coachKeyFromHash", () => {
  it("reads the key from the fragment", () => {
    expect(coachKeyFromHash(`#${KEY}`)).toBe(KEY);
  });

  it("is null without one, or with something else there", () => {
    for (const hash of [
      "",
      "#",
      "#coach_",
      "#jac_abcdefghijklmnopqrstuvwxyz",
      `#${KEY} x`,
      `#${KEY}/`,
    ])
      expect(coachKeyFromHash(hash), hash).toBeNull();
  });
});

describe("coachLinkUrl", () => {
  it("puts the key behind the #, so it never reaches a server log", () => {
    expect(coachLinkUrl("https://jac.example.org", KEY)).toBe(
      `https://jac.example.org/coach/#${KEY}`,
    );
  });
});

describe("parseScopes", () => {
  it("keeps the known picks once each, in the list's order", () => {
    expect(parseScopes("career,sent,bogus,sent")).toEqual(["sent", "career"]);
  });

  it("is empty for nothing", () => {
    expect(parseScopes(undefined)).toEqual([]);
    expect(parseScopes("")).toEqual([]);
  });
});

describe("the picks", () => {
  it("a new link shows the sent applications and the CV", () => {
    expect(DEFAULT_COACH_SCOPES).toEqual(["sent", "career"]);
  });

  it("every pick has a label in both languages", () => {
    for (const lang of ["de", "en"] as const)
      for (const scope of COACH_SCOPES)
        expect(coachText(lang).scopes[scope], `${lang} ${scope}`).toBeTruthy();
  });
});

describe("toggleScope", () => {
  it("ticks and unticks, keeping the list's order", () => {
    expect(toggleScope(["career"], "sent", true)).toEqual(["sent", "career"]);
    expect(toggleScope(["sent", "career"], "sent", false)).toEqual(["career"]);
    expect(toggleScope(["sent"], "sent", true)).toEqual(["sent"]);
  });
});

describe("initialLang", () => {
  it("follows the browser's first German or English preference", () => {
    expect(initialLang(["de-DE", "en"])).toBe("de");
    expect(initialLang(["en-GB", "de"])).toBe("en");
    expect(initialLang(["fr-FR", "en-US"])).toBe("en");
  });

  it("is German when the browser names neither", () => {
    expect(initialLang([])).toBe("de");
    expect(initialLang(["fr-FR"])).toBe("de");
  });
});

describe("formatDay", () => {
  it("writes a day the way each language does", () => {
    expect(formatDay("2026-11-27", "de")).toBe("27.11.2026");
    expect(formatDay("2026-11-27", "en")).toBe("27 Nov 2026");
  });

  it("is a dash for no day", () => {
    expect(formatDay(null, "de")).toBe("–");
  });
});

describe("responsesLine", () => {
  const counts = {
    total: 3,
    interview: 1,
    offer: 0,
    rejected: 2,
    other: 0,
    waiting: 9,
  };

  it("counts the answers and names only the outcomes there are", () => {
    expect(responsesLine(counts, "de")).toBe(
      "3 Antworten: 1 Vorstellungsgespräch, 2 Absagen. 9 ohne Antwort.",
    );
    expect(responsesLine(counts, "en")).toBe(
      "3 responses: 1 interview, 2 rejections. 9 without a response.",
    );
  });

  it("says when nothing came back yet", () => {
    const none = { ...counts, total: 0, interview: 0, rejected: 0, waiting: 1 };
    expect(responsesLine(none, "de")).toBe(
      "Noch keine Antworten. 1 ohne Antwort.",
    );
    expect(responsesLine(none, "en")).toBe(
      "No responses yet. 1 without a response.",
    );
  });
});

describe("coachExportName", () => {
  it("names the file for its reader, the owner and the day", () => {
    expect(coachExportName("Lukas von Hirschhausen", "de", "2026-12-01")).toBe(
      "Bewerbungsnachweis_Lukas_von_Hirschhausen_2026-12-01.xlsx",
    );
    expect(coachExportName("Jane O'Neil", "en", "2026-12-01")).toBe(
      "Job_applications_Jane_ONeil_2026-12-01.xlsx",
    );
  });

  it("leaves the name out when there is none", () => {
    expect(coachExportName("  ", "de", "2026-12-01")).toBe(
      "Bewerbungsnachweis_2026-12-01.xlsx",
    );
  });
});
