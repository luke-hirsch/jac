import { describe, it, expect } from "vitest";
import {
  CANDIDATE_FIRST,
  CHECKS,
  NO_ANTITHESIS,
  NO_DASHES,
  NO_FIT_CLAIMS,
  antithesisFragments,
  dashFragments,
  fitClaimFragments,
  openingFragments,
  sentences,
  styleChecks,
  styleWarnings,
} from "@/lib/style";

/**
 * The editor's copy of `jac/style.py`. The cases mirror `DashCheckTests`,
 * `AntithesisCheckTests`, `OpeningCheckTests`, `FitClaimCheckTests` and `StyleWarningTests` in
 * `backend/jac/tests/test_pipeline.py`: keep the two in step.
 */

describe("dashFragments (mirrors DashCheckTests)", () => {
  it("flags every em dash", () => {
    for (const text of [
      "Ich bringe drei Jahre Erfahrung mit — und das mit Freude.",
      "I bring three years of experience—and curiosity.",
    ])
      expect(dashFragments(text)).toHaveLength(1);
  });

  it("flags a spaced en dash between clauses", () => {
    expect(dashFragments("Ich bringe Erfahrung mit – und Neugier.")).toEqual([
      "…bringe Erfahrung mit – und Neugier.",
    ]);
    expect(dashFragments("I build backends – and I enjoy it.")).not.toEqual([]);
  });

  it("flags a spaced hyphen between clauses", () => {
    expect(dashFragments("Ich mag Python - und Rust.")).not.toEqual([]);
    expect(dashFragments("I bring experience - and curiosity.")).not.toEqual(
      [],
    );
  });

  it("leaves ranges alone", () => {
    for (const text of [
      "Von 2020–2023 war ich dort.",
      "Siehe S. 4–6.",
      "From 2020 – 2023 and 10 - 12 every day.",
    ])
      expect(dashFragments(text), text).toEqual([]);
  });

  it("leaves compounds alone", () => {
    for (const text of [
      "Ich habe eine Django-App gebaut.",
      "Fünf Jahre im E-Commerce.",
      "Front- und Backend aus einer Hand.",
      "A well-tested, open-source tool.",
    ])
      expect(dashFragments(text), text).toEqual([]);
  });

  it("leaves bullets and minus signs alone", () => {
    expect(dashFragments("- Python\n– Rust\nUmsatz um –20 % gesenkt.")).toEqual(
      [],
    );
  });

  it("quotes the dash in its words", () => {
    const [quote] = dashFragments(
      "Ich bringe drei Jahre Erfahrung mit — und das mit Freude.",
    );
    expect(quote).toContain("Erfahrung mit — und das");
  });

  it("sees a no-break space as space", () => {
    expect(dashFragments("Erfahrung – und Neugier.")).toEqual([
      "Erfahrung – und Neugier.",
    ]);
  });
});

describe("antithesisFragments (mirrors AntithesisCheckTests)", () => {
  it("flags German antitheses", () => {
    for (const [text, quote] of [
      [
        "Ich schreibe nicht nur Code, sondern auch Dokumentation.",
        "nicht nur Code, sondern auch",
      ],
      [
        "Das ist keine Aufgabe, sondern eine Berufung.",
        "keine Aufgabe, sondern",
      ],
      ["Ich suche keinen Job, sondern eine Mission.", "keinen Job, sondern"],
      [
        "Es geht nicht um Tempo, sondern um Qualität.",
        "nicht um Tempo, sondern",
      ],
      [
        "NICHT NUR schnell, SONDERN AUCH sauber.",
        "NICHT NUR schnell, SONDERN AUCH",
      ],
    ]) {
      const found = antithesisFragments(text);
      expect(found, text).toHaveLength(1);
      expect(found[0]).toContain(quote);
    }
  });

  it("flags English antitheses", () => {
    for (const [text, quote] of [
      [
        "I do not just write code, I ship it, but I also run it.",
        "not just write",
      ],
      [
        "Not only did I build it, but I also ran it.",
        "Not only did I build it, but",
      ],
      ["This isn't a job for me, it's a calling.", "isn't a job for me, it's"],
      ["This isn’t a job, it’s a calling.", "isn’t a job, it’s"],
      ["It is not a job but a mission.", "not a job but a"],
      ["It's not about code; it's about people.", "It's not about code; it's"],
      ["That’s not a job – it’s a mission.", "That’s not a job – it’s"],
      ["This is not a job, it's a mission.", "is not a job, it's"],
    ]) {
      const found = antithesisFragments(text);
      expect(found, text).toHaveLength(1);
      expect(found[0]).toContain(quote);
    }
  });

  it("leaves sondern without a negation alone", () => {
    for (const text of [
      "Sondern auch das Team profitiert davon.",
      "Besonders reizt mich die Aufgabe.",
      "Wir wollen uns nicht absondern.",
    ])
      expect(antithesisFragments(text), text).toEqual([]);
  });

  it("leaves isn't and it's without a clause break alone", () => {
    for (const text of [
      "It isn't hard to see why it's a fit.",
      "It isn't easy, but it's worth it.",
      "Let's not wait, it's late.",
    ])
      expect(antithesisFragments(text), text).toEqual([]);
  });

  it("doesn't count a negation in another sentence", () => {
    expect(
      antithesisFragments(
        "Ich habe die Daten nicht gelöscht. Sondern archiviert.",
      ),
    ).toEqual([]);
    expect(
      antithesisFragments("I am not a fan of meetings. But I run good ones."),
    ).toEqual([]);
  });

  it("doesn't end a sentence at an abbreviation", () => {
    for (const text of [
      "Ich habe nicht z. B. Java gelernt, sondern Python.",
      "Ich habe nicht z.B. Java gelernt, sondern Python.",
      "Ich habe kein Java bzw. C# genutzt, sondern Python.",
      "Ich fange nicht am 1. März an, sondern im April.",
      "Ich habe nicht mit Dr. Meier gearbeitet, sondern allein.",
      "This isn't e.g. a job, it's a calling.",
    ])
      expect(antithesisFragments(text), text).toHaveLength(1);
  });

  it("still ends a sentence at a year", () => {
    expect(
      sentences("Ich bin seit 2023 dabei. Davor war ich z. B. in Berlin."),
    ).toEqual(["Ich bin seit 2023 dabei.", "Davor war ich z. B. in Berlin."]);
    expect(sentences("Das war 2023. Nicht lange.")).toEqual([
      "Das war 2023.",
      "Nicht lange.",
    ]);
  });

  it("quotes once per sentence", () => {
    expect(
      antithesisFragments(
        "Nicht nur Code, sondern auch Teams. Keine Phrase, sondern Substanz.",
      ),
    ).toHaveLength(2);
  });
});

describe("openingFragments (mirrors OpeningCheckTests)", () => {
  it("flags German mirrored openings", () => {
    for (const text of [
      "Sie suchen eine erfahrene Backend-Entwicklerin. Ich bringe acht Jahre mit.",
      "Ihr sucht jemanden, der anpackt.",
      "Ihre Stellenanzeige hat mich sofort angesprochen.",
      "Ihr Unternehmen steht für nachhaltige Software.",
      "Euer Produkt begeistert mich seit Jahren.",
      "In Ihrer Anzeige auf StepStone beschreiben Sie ein kleines Team.",
      "Die Beispiel GmbH sucht einen Backend-Entwickler.",
      "Ich bin über LinkedIn auf Ihre Stellenanzeige gestoßen.",
      "Die ausgeschriebene Stelle als Teamlead reizt mich.",
      "Mit großem Interesse habe ich Ihre Ausschreibung gelesen.",
      "Hiermit bewerbe ich mich um die Stelle als Entwickler.",
      "Gerne bewerbe ich mich als Data Engineer.",
      "Ich möchte mich als Data Engineer bei Ihnen bewerben.",
    ])
      expect(openingFragments(text), text).toHaveLength(1);
  });

  it("flags English mirrored openings", () => {
    for (const text of [
      "You are looking for a backend engineer, so I'm applying.",
      "You’re looking for someone who ships.",
      "Your team builds tools I use every day.",
      "Acme is hiring a platform engineer.",
      "The role of Senior Backend Engineer appeals to me.",
      "With great interest I read your job posting.",
      "I am writing to apply for the Senior Backend role.",
      "I'm excited to apply for the data engineer role.",
      "I came across your posting on LinkedIn.",
    ])
      expect(openingFragments(text), text).toHaveLength(1);
  });

  it("leaves an opening with the candidate alone", () => {
    for (const text of [
      "Seit acht Jahren baue ich Backends, die nachts nicht anrufen.",
      "Als Backend-Entwickler mit acht Jahren Erfahrung weiß ich, was ein Team trägt.",
      "Ich räume gern auf, in Code und in Prozessen.",
      "Ich suche eine Stelle, in der ich Verantwortung übernehme.",
      "Mein letztes Team suchte lange nach einer Lösung, ich habe sie gebaut.",
      "Kunden, die eine Lösung suchen, habe ich zehn Jahre lang beraten.",
      "Ausschreibungen für Bauprojekte habe ich fünf Jahre lang geleitet.",
      "Postings für Instagram habe ich drei Jahre lang geplant.",
      "Eight years of Django taught me that boring is good.",
      "With an interest in distributed systems, I built a queue.",
      "I read code before I write it.",
      "",
    ])
      expect(openingFragments(text), text).toEqual([]);
  });

  it("reads only the first sentence", () => {
    expect(
      openingFragments(
        "Acht Jahre Django haben mich gelehrt, langweilig zu bauen. Ihr Team sucht genau das.",
      ),
    ).toEqual([]);
    expect(
      openingFragments(
        "Seit acht Jahren baue ich Backends, und Sie suchen genau das.",
      ),
    ).toEqual([]);
  });

  it("quotes the first words", () => {
    expect(
      openingFragments(
        "Sie suchen eine erfahrene Backend-Entwicklerin, die gern Verantwortung übernimmt. Ich bin sie.",
      ),
    ).toEqual([
      "Sie suchen eine erfahrene Backend-Entwicklerin, die gern Verantwortung…",
    ]);
    expect(openingFragments("Ihr sucht jemanden.")).toEqual([
      "Ihr sucht jemanden.",
    ]);
  });

  it("looks past a slipped salutation or a quote mark", () => {
    expect(
      openingFragments(
        "Sehr geehrte Frau Muster,\n\nSie suchen eine Entwicklerin.",
      ),
    ).toEqual(["Sie suchen eine Entwicklerin."]);
    expect(openingFragments("„Sie suchen jemanden“, stand dort.")).toHaveLength(
      1,
    );
  });
});

describe("fitClaimFragments (mirrors FitClaimCheckTests)", () => {
  it("flags fit claims", () => {
    for (const text of [
      "Genau diese Mischung beschreibt eure Stelle.",
      "Das ist genau das, was ihr sucht.",
      "Genau dieser Blick fürs Ganze fehlt eurem Team.",
      "Meine Jahre im Support beschreiben Ihre ausgeschriebene Stelle ziemlich gut.",
      "Beides zusammen beschreibt deine Rolle.",
      "That's exactly what you're looking for.",
      "It is exactly what your team needs.",
    ])
      expect(fitClaimFragments(text), text).toEqual([text]);
  });

  it("leaves evidence alone", () => {
    for (const text of [
      "Ich habe acht Jahre Buchhaltungssoftware gebaut.",
      "Die Abrechnung war ungenau, das habe ich geändert.",
      "Genauso dachte ich damals.",
      "Ich habe genau dann eingegriffen, als es brannte.",
      "Es stimmt genau, dass ich gern aufräume.",
      "Ihre Anzeige beschreibt ein kleines Team.",
      "I know exactly what users need.",
      "I did exactly that.",
      "",
    ])
      expect(fitClaimFragments(text), text).toEqual([]);
  });

  it("reads every sentence and quotes each once", () => {
    expect(
      fitClaimFragments(
        "Ich habe zehn Jahre Lohnbuchhaltung gemacht. Genau das sucht ihr. Genau das sucht ihr.",
      ),
    ).toEqual(["Genau das sucht ihr."]);
  });

  it("shortens a long sentence", () => {
    const sentence = `Genau das sucht ihr, ${"und noch viel mehr ".repeat(10)}am Ende.`;
    const [quote] = fitClaimFragments(sentence);
    expect(quote.startsWith("Genau das sucht ihr,")).toBe(true);
    expect(quote).toContain(" … ");
    expect(quote.endsWith("am Ende.")).toBe(true);
  });
});

describe("styleWarnings (mirrors StyleWarningTests)", () => {
  it("names the part, the rule and the fragment", () => {
    const [warning] = styleWarnings(
      { body: "Erfahrung — und Neugier." },
      CHECKS,
    );
    expect(warning).toBe(
      'The body breaks the no_dashes rule (no em or en dashes as punctuation): "Erfahrung — und Neugier."',
    );
  });

  it("checks the frame too", () => {
    const warnings = styleWarnings(
      { body: "Clean.", salutation: "Hallo – Team," },
      CHECKS,
    );
    expect(warnings).toHaveLength(1);
    expect(warnings[0]).toContain("The salutation");
  });

  it("keeps a check that is off quiet", () => {
    const body = "Erfahrung — und nicht nur Code, sondern auch Teams.";
    const warnings = styleWarnings({ body }, [NO_ANTITHESIS]);
    expect(warnings).toHaveLength(1);
    expect(warnings[0]).toContain(NO_ANTITHESIS);
    expect(styleWarnings({ body }, [])).toEqual([]);
  });

  it("reads the opening in the body only", () => {
    expect(
      styleWarnings(
        {
          body: "Seit acht Jahren baue ich Backends.",
          closing: "Ihr Max Muster",
        },
        CHECKS,
      ),
    ).toEqual([]);
    expect(styleWarnings({ body: "Ihr sucht jemanden." }, CHECKS)).toEqual([
      'The body breaks the candidate_first rule (open with the candidate, not the company or the posting): "Ihr sucht jemanden."',
    ]);
  });

  it("flags a fit claim anywhere in the body", () => {
    expect(
      styleWarnings(
        { body: "Seit acht Jahren baue ich Backends. Genau das sucht ihr." },
        CHECKS,
      ),
    ).toEqual([
      'The body breaks the no_fit_claims rule (no sentence telling the reader the candidate fits the role): "Genau das sucht ihr."',
    ]);
    const others = CHECKS.filter((c) => c !== NO_FIT_CLAIMS);
    const body = "Seit acht Jahren baue ich Backends. Genau das sucht ihr.";
    expect(styleWarnings({ body }, others)).toEqual([]);
  });
});

describe("styleChecks", () => {
  it("follows the profile's toggles", () => {
    expect(
      styleChecks({
        style_no_dashes: true,
        style_no_antithesis: true,
        style_candidate_first: true,
        style_no_fit_claims: true,
      }),
    ).toEqual([NO_DASHES, NO_ANTITHESIS, CANDIDATE_FIRST, NO_FIT_CLAIMS]);
    expect(
      styleChecks({
        style_no_dashes: false,
        style_no_antithesis: true,
        style_candidate_first: false,
        style_no_fit_claims: true,
      }),
    ).toEqual([NO_ANTITHESIS, NO_FIT_CLAIMS]);
  });

  it("checks nothing until the profile has loaded", () => {
    expect(styleChecks(undefined)).toEqual([]);
  });
});
