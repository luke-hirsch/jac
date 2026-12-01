/** The coach link: a read-only page for a career coach (the Arbeitsagentur's caseworker, a
 *  mandated coach) at jac.<domain>/coach/#coach_…, made in Account → Career coach. The key sits
 *  behind the `#`, so it never reaches a server or a proxy log, or another site as a Referer. The
 *  page speaks German or English (the coach's browser picks, a switch changes it); the owner's
 *  settings page is English like the rest of jac. The server's `jac/coach.py` decides what a link
 *  shows, `jac/coach_export.py` writes the Excel file in the same two languages. */

export const COACH_SCOPES = [
  "sent",
  "drafts",
  "responses",
  "letters",
  "salary",
  "fit",
  "career",
] as const;
export type CoachScope = (typeof COACH_SCOPES)[number];

/** What a new link shows until the owner ticks more. */
export const DEFAULT_COACH_SCOPES: CoachScope[] = ["sent", "career"];

export type CoachLang = "de" | "en";

export type CoachState =
  | "sent"
  | "follow_up"
  | "draft"
  | "approved"
  | "inactive";

/** One application as a link shows it. The last three come only with their pick. */
export type CoachRow = {
  title: string;
  company: string;
  address: string;
  posting_url: string;
  created_on: string;
  sent_on: string | null;
  delivery: "" | "email" | "manual";
  state: CoachState;
  letter?: string;
  salary_note?: string;
  fit?: number | null;
};

/** Counts only: no row says which employer answered, or how. */
export type CoachResponses = {
  total: number;
  interview: number;
  offer: number;
  rejected: number;
  other: number;
  waiting: number;
};

export type CoachCareer = {
  jobs: {
    title: string;
    company: string;
    city: string;
    job_type: string;
    started: string | null;
    ended: string | null;
    description: string;
  }[];
  education: {
    institution: string;
    degree: string;
    field_of_study: string;
    city: string;
    started: string | null;
    ended: string | null;
    grade: string;
    description: string;
  }[];
  projects: {
    name: string;
    started: string | null;
    ended: string | null;
    url: string;
    description: string;
  }[];
  certifications: {
    name: string;
    issuer: string;
    issued_on: string | null;
    expires_on: string | null;
  }[];
  skills: { name: string; category: string; proficiency: string }[];
  languages: { name: string; fluency: string }[];
};

/** What the page gets: each part only when the link's picks include it. */
export type CoachView = {
  owner: { name: string };
  scopes: CoachScope[];
  sent?: CoachRow[];
  drafts?: CoachRow[];
  responses?: CoachResponses;
  career?: CoachCareer;
};

const KEY_PATTERN = /^coach_[A-Za-z0-9_-]{20,}$/;

/** The key from the URL's fragment (`#coach_…`), or null when it's missing or mangled. */
export function coachKeyFromHash(hash: string): string | null {
  const key = hash.startsWith("#") ? hash.slice(1) : hash;
  return KEY_PATTERN.test(key) ? key : null;
}

export function coachLinkUrl(origin: string, key: string): string {
  return `${origin}/coach/#${key}`;
}

/** `?preview=sent,career`: the known picks, once each, in the list's order. */
export function parseScopes(raw: string | undefined): CoachScope[] {
  const wanted = new Set((raw ?? "").split(","));
  return COACH_SCOPES.filter((s) => wanted.has(s));
}

/** `scopes` with `scope` ticked or not, in the list's order. */
export function toggleScope(
  scopes: readonly CoachScope[],
  scope: CoachScope,
  on: boolean,
): CoachScope[] {
  return COACH_SCOPES.filter((s) => (s === scope ? on : scopes.includes(s)));
}

/** The browser's first German or English preference; German when it names neither, since the
 *  coach this exists for is a German agency's. */
export function initialLang(languages: readonly string[]): CoachLang {
  for (const l of languages) {
    const code = l.toLowerCase();
    if (code.startsWith("de")) return "de";
    if (code.startsWith("en")) return "en";
  }
  return "de";
}

const MONTHS_EN = [
  "Jan",
  "Feb",
  "Mar",
  "Apr",
  "May",
  "Jun",
  "Jul",
  "Aug",
  "Sep",
  "Oct",
  "Nov",
  "Dec",
];

function parts(iso: string): [string, string, string] {
  const [y, m, d] = iso.slice(0, 10).split("-");
  return [y, m, d];
}

/** A day as each language writes it: 27.11.2026, 27 Nov 2026. */
export function formatDay(iso: string | null, lang: CoachLang): string {
  if (!iso) return "–";
  const [y, m, d] = parts(iso);
  return lang === "de"
    ? `${d}.${m}.${y}`
    : `${Number(d)} ${MONTHS_EN[Number(m) - 1]} ${y}`;
}

/** A CV entry's month: 11/2026, Nov 2026. */
export function formatMonth(iso: string | null, lang: CoachLang): string {
  if (!iso) return "";
  const [y, m] = parts(iso);
  return lang === "de" ? `${m}/${y}` : `${MONTHS_EN[Number(m) - 1]} ${y}`;
}

/** A CV entry's span; an open end is today. */
export function formatSpan(
  start: string | null,
  end: string | null,
  lang: CoachLang,
): string {
  if (!start && !end) return "";
  const until = end ? formatMonth(end, lang) : coachText(lang).present;
  return start ? `${formatMonth(start, lang)} – ${until}` : until;
}

function plural(n: number, one: string, many: string): string {
  return `${n} ${n === 1 ? one : many}`;
}

/** The responses as one line: how many, the outcomes there are, and how many wait. */
export function responsesLine(r: CoachResponses, lang: CoachLang): string {
  const de = lang === "de";
  const outcomes: [number, string, string][] = de
    ? [
        [r.interview, "Vorstellungsgespräch", "Vorstellungsgespräche"],
        [r.offer, "Angebot", "Angebote"],
        [r.rejected, "Absage", "Absagen"],
        [r.other, "sonstige Antwort", "sonstige Antworten"],
      ]
    : [
        [r.interview, "interview", "interviews"],
        [r.offer, "offer", "offers"],
        [r.rejected, "rejection", "rejections"],
        [r.other, "other response", "other responses"],
      ];
  const named = outcomes
    .filter(([n]) => n > 0)
    .map(([n, one, many]) => plural(n, one, many))
    .join(", ");
  const head =
    r.total === 0
      ? de
        ? "Noch keine Antworten."
        : "No responses yet."
      : `${plural(r.total, de ? "Antwort" : "response", de ? "Antworten" : "responses")}: ${named}.`;
  if (!r.waiting) return head;
  return `${head} ${r.waiting} ${de ? "ohne Antwort" : "without a response"}.`;
}

/** `Bewerbungsnachweis_<Name>_<day>.xlsx`, as the server names it (`coach_export.export_name`). */
export function coachExportName(
  owner: string,
  lang: CoachLang,
  today: string,
): string {
  const name = owner
    .trim()
    .replace(/\s+/g, "_")
    .replace(/[^\p{L}\p{N}_-]/gu, "");
  const base = lang === "de" ? "Bewerbungsnachweis" : "Job_applications";
  return name ? `${base}_${name}_${today}.xlsx` : `${base}_${today}.xlsx`;
}

const TEXT = {
  de: {
    title: (name: string) => `Bewerbungsnachweis: ${name}`,
    readOnly: (name: string) =>
      `Nur zum Lesen. ${name} bekommt eine E-Mail, wenn dieser Link geöffnet wird.`,
    shows: "Dieser Link zeigt",
    download: "Als Excel herunterladen",
    downloading: "Wird erstellt…",
    downloadFailed:
      "Die Datei konnte nicht erstellt werden. Bitte noch einmal versuchen.",
    sentCount: (n: number) =>
      plural(n, "versendete Bewerbung", "versendete Bewerbungen"),
    scopes: {
      sent: "versendete Bewerbungen",
      drafts: "Entwürfe",
      responses: "Antworten (nur Anzahl)",
      letters: "Anschreiben",
      salary: "Gehaltsnotizen",
      fit: "Passung",
      career: "Lebenslauf",
    } satisfies Record<CoachScope, string>,
    sections: {
      sent: "Versendete Bewerbungen",
      drafts: "Entwürfe (nicht versendet)",
      responses: "Antworten",
      career: "Lebenslauf",
    },
    none: "Keine.",
    columns: {
      sent_on: "Beworben am",
      created_on: "Angelegt am",
      company: "Arbeitgeber",
      title: "Stelle",
      delivery: "Art",
      state: "Stand",
      ad: "Anzeige",
      fit: "Passung",
      more: "Details",
    },
    adLink: "Anzeige",
    show: "Details",
    hide: "Ausblenden",
    letter: "Anschreiben",
    salary: "Gehaltsnotiz",
    untitled: "Ohne Titel",
    delivery: { email: "E-Mail", manual: "Portal oder Post", "": "–" },
    state: {
      sent: "Versendet",
      follow_up: "Nachgefasst",
      draft: "Entwurf",
      approved: "Fertig, nicht versendet",
      inactive: "Nicht weiterverfolgt",
    } satisfies Record<CoachState, string>,
    career: {
      jobs: "Berufserfahrung",
      education: "Ausbildung",
      projects: "Projekte",
      certifications: "Zertifikate",
      skills: "Kenntnisse",
      languages: "Sprachen",
    },
    present: "heute",
    grade: "Note",
    expires: "gültig bis",
    category: {
      technical: "Fachlich",
      soft: "Persönlich",
      domain: "Branche",
      other: "Sonstiges",
    } as Record<string, string>,
    proficiency: {
      beginner: "Grundkenntnisse",
      intermediate: "Fortgeschritten",
      advanced: "Sehr gut",
      expert: "Experte",
    } as Record<string, string>,
    fluency: {
      native: "Muttersprache",
      fluent: "Fließend",
      professional: "Verhandlungssicher",
      conversational: "Gute Kenntnisse",
      basic: "Grundkenntnisse",
    } as Record<string, string>,
    jobType: {
      ft: "Vollzeit",
      pt: "Teilzeit",
      ct: "Befristet",
      fl: "Freiberuflich",
      in: "Praktikum",
      vl: "Ehrenamt",
    } as Record<string, string>,
    errors: {
      incomplete:
        "Dieser Link ist unvollständig. Bitte kopiere ihn noch einmal ganz aus der Nachricht.",
      revoked:
        "Dieser Link funktioniert nicht mehr: Er wurde gelöscht oder ist nicht vollständig kopiert.",
      throttled:
        "Zu viele Aufrufe. Bitte in einer Stunde noch einmal versuchen.",
      other:
        "Die Seite konnte nicht geladen werden. Bitte später noch einmal versuchen.",
    },
    loading: "Wird geladen…",
    language: "Sprache",
  },
  en: {
    title: (name: string) => `Job applications: ${name}`,
    readOnly: (name: string) =>
      `Read only. ${name} gets an email when this link is opened.`,
    shows: "This link shows",
    download: "Download as Excel",
    downloading: "Preparing…",
    downloadFailed: "The file couldn't be made. Try again.",
    sentCount: (n: number) =>
      plural(n, "sent application", "sent applications"),
    scopes: {
      sent: "sent applications",
      drafts: "drafts",
      responses: "responses (counts only)",
      letters: "cover letters",
      salary: "salary notes",
      fit: "fit ratings",
      career: "CV",
    } satisfies Record<CoachScope, string>,
    sections: {
      sent: "Sent applications",
      drafts: "Drafts (not sent)",
      responses: "Responses",
      career: "CV",
    },
    none: "None.",
    columns: {
      sent_on: "Applied on",
      created_on: "Created on",
      company: "Employer",
      title: "Position",
      delivery: "Via",
      state: "State",
      ad: "Ad",
      fit: "Fit",
      more: "Details",
    },
    adLink: "Ad",
    show: "Details",
    hide: "Hide",
    letter: "Cover letter",
    salary: "Salary note",
    untitled: "Untitled",
    delivery: { email: "Email", manual: "Portal or post", "": "–" },
    state: {
      sent: "Sent",
      follow_up: "Followed up",
      draft: "Draft",
      approved: "Ready, not sent",
      inactive: "Not pursued",
    } satisfies Record<CoachState, string>,
    career: {
      jobs: "Work experience",
      education: "Education",
      projects: "Projects",
      certifications: "Certifications",
      skills: "Skills",
      languages: "Languages",
    },
    present: "present",
    grade: "Grade",
    expires: "valid until",
    category: {
      technical: "Technical",
      soft: "Soft",
      domain: "Domain",
      other: "Other",
    } as Record<string, string>,
    proficiency: {
      beginner: "Beginner",
      intermediate: "Intermediate",
      advanced: "Advanced",
      expert: "Expert",
    } as Record<string, string>,
    fluency: {
      native: "Native",
      fluent: "Fluent",
      professional: "Professional",
      conversational: "Conversational",
      basic: "Basic",
    } as Record<string, string>,
    jobType: {
      ft: "Full-time",
      pt: "Part-time",
      ct: "Contract",
      fl: "Freelance",
      in: "Internship",
      vl: "Volunteer",
    } as Record<string, string>,
    errors: {
      incomplete:
        "This link is incomplete. Copy all of it from the message again.",
      revoked:
        "This link no longer works: it was revoked, or it wasn't copied whole.",
      throttled: "Too many requests. Try again in an hour.",
      other: "The page couldn't be loaded. Try again later.",
    },
    loading: "Loading…",
    language: "Language",
  },
};

export type CoachText = (typeof TEXT)["de"];

export function coachText(lang: CoachLang): CoachText {
  return TEXT[lang];
}

/** The owner's side (Account → Career coach), in English: what each pick means. */
export const SCOPE_LABELS: Record<CoachScope, { label: string; hint: string }> =
  {
    sent: {
      label: "Sent applications",
      hint: "Every application you marked sent: the day, the employer and their address, the position, how you sent it, and a link to the ad.",
    },
    drafts: {
      label: "Drafts",
      hint: "Applications you never sent, including the ones you dropped.",
    },
    responses: {
      label: "Responses, as counts",
      hint: "How many answered, and how (interview, offer, rejection). No application says which.",
    },
    letters: {
      label: "Cover letters",
      hint: "The letter of each application the link shows.",
    },
    salary: {
      label: "Salary notes",
      hint: "Your salary note on each application: for a coach who checks your expectations.",
    },
    fit: {
      label: "Fit ratings",
      hint: "How well you fit each posting, 1 to 5: for a coach who checks where you apply.",
    },
    career: {
      label: "CV entries",
      hint: "Your jobs, education, projects, certifications, skills and languages.",
    },
  };
