import { Fragment, useState, type ReactNode } from "react";
import { SectionTitle } from "@/components/heading";
import { Button } from "@/components/ui/button";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import {
  coachText,
  formatDay,
  formatMonth,
  formatSpan,
  responsesLine,
  type CoachCareer,
  type CoachLang,
  type CoachRow,
  type CoachView,
} from "@/lib/coach";

/** What a coach link shows, read only: the sent applications, the drafts, the responses as a
 *  count and the CV, each only when the link's picks include it. */
export function CoachViewBody({
  data,
  lang,
}: {
  data: CoachView;
  lang: CoachLang;
}) {
  const t = coachText(lang);
  return (
    <div className="space-y-12">
      {data.sent && (
        <section className="space-y-3">
          <SectionTitle>{t.sections.sent}</SectionTitle>
          <p className="text-sm text-muted-foreground">
            {t.sentCount(data.sent.length)}
            {data.responses ? ` · ${responsesLine(data.responses, lang)}` : ""}
          </p>
          <ApplicationsTable rows={data.sent} day="sent_on" lang={lang} />
        </section>
      )}
      {data.responses && !data.sent && (
        <section className="space-y-3">
          <SectionTitle>{t.sections.responses}</SectionTitle>
          <p>{responsesLine(data.responses, lang)}</p>
        </section>
      )}
      {data.drafts && (
        <section className="space-y-3">
          <SectionTitle>{t.sections.drafts}</SectionTitle>
          <ApplicationsTable rows={data.drafts} day="created_on" lang={lang} />
        </section>
      )}
      {data.career && <CareerSection career={data.career} lang={lang} />}
    </div>
  );
}

function ApplicationsTable({
  rows,
  day,
  lang,
}: {
  rows: CoachRow[];
  day: "sent_on" | "created_on";
  lang: CoachLang;
}) {
  const t = coachText(lang);
  // Held by row index: the list doesn't change while the page is open.
  const [open, setOpen] = useState<ReadonlySet<number>>(new Set());
  if (!rows.length)
    return <p className="text-sm text-muted-foreground">{t.none}</p>;

  const sent = day === "sent_on";
  const withFit = rows.some((r) => "fit" in r);
  const withMore = rows.some((r) => "letter" in r || "salary_note" in r);
  const columns = 5 + (sent ? 1 : 0) + (withFit ? 1 : 0) + (withMore ? 1 : 0);

  function toggle(i: number) {
    setOpen((prev) => {
      const next = new Set(prev);
      if (next.has(i)) next.delete(i);
      else next.add(i);
      return next;
    });
  }

  return (
    <Table>
      <TableHeader>
        <TableRow>
          <TableHead>{t.columns[day]}</TableHead>
          <TableHead>{t.columns.company}</TableHead>
          <TableHead>{t.columns.title}</TableHead>
          {sent && <TableHead>{t.columns.delivery}</TableHead>}
          <TableHead>{t.columns.state}</TableHead>
          {withFit && <TableHead>{t.columns.fit}</TableHead>}
          <TableHead>{t.columns.ad}</TableHead>
          {withMore && <TableHead className="text-right" />}
        </TableRow>
      </TableHeader>
      <TableBody>
        {rows.map((r, i) => (
          <Fragment key={i}>
            <TableRow>
              <TableCell className="whitespace-nowrap tabular-nums align-top">
                {formatDay(r[day], lang)}
              </TableCell>
              <TableCell className="align-top">
                <div className="min-w-40 whitespace-normal">
                  {r.company || "–"}
                </div>
                {r.address && (
                  <div className="text-xs text-muted-foreground whitespace-normal">
                    {r.address}
                  </div>
                )}
              </TableCell>
              <TableCell className="min-w-48 whitespace-normal align-top">
                {r.title || t.untitled}
              </TableCell>
              {sent && (
                <TableCell className="align-top">
                  {t.delivery[r.delivery]}
                </TableCell>
              )}
              <TableCell className="align-top">{t.state[r.state]}</TableCell>
              {withFit && (
                <TableCell className="tabular-nums align-top">
                  {r.fit ? `${r.fit}/5` : "–"}
                </TableCell>
              )}
              <TableCell className="align-top">
                {r.posting_url ? (
                  <a
                    href={r.posting_url}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="underline underline-offset-2"
                  >
                    {t.adLink}
                  </a>
                ) : (
                  "–"
                )}
              </TableCell>
              {withMore && (
                <TableCell className="text-right align-top">
                  {(r.letter || r.salary_note) && (
                    <Button
                      variant="ghost"
                      size="sm"
                      aria-expanded={open.has(i)}
                      onClick={() => toggle(i)}
                    >
                      {open.has(i) ? t.hide : t.show}
                    </Button>
                  )}
                </TableCell>
              )}
            </TableRow>
            {open.has(i) && (
              <TableRow className="hover:bg-transparent">
                <TableCell colSpan={columns} className="whitespace-normal">
                  <div className="max-w-3xl space-y-4 py-2">
                    {r.salary_note && (
                      <More label={t.salary} text={r.salary_note} />
                    )}
                    {r.letter && <More label={t.letter} text={r.letter} />}
                  </div>
                </TableCell>
              </TableRow>
            )}
          </Fragment>
        ))}
      </TableBody>
    </Table>
  );
}

function More({ label, text }: { label: string; text: string }) {
  return (
    <div className="space-y-1">
      <p className="text-xs font-medium text-muted-foreground">{label}</p>
      <p className="whitespace-pre-line text-sm">{text}</p>
    </div>
  );
}

function CareerSection({
  career,
  lang,
}: {
  career: CoachCareer;
  lang: CoachLang;
}) {
  const t = coachText(lang);
  const skillsByCategory = new Map<string, string[]>();
  for (const s of career.skills) {
    const label = t.proficiency[s.proficiency];
    const named = label ? `${s.name} (${label})` : s.name;
    skillsByCategory.set(s.category, [
      ...(skillsByCategory.get(s.category) ?? []),
      named,
    ]);
  }
  return (
    <section className="space-y-8">
      <SectionTitle>{t.sections.career}</SectionTitle>
      <CareerGroup title={t.career.jobs} show={career.jobs.length > 0}>
        {career.jobs.map((j, i) => (
          <CareerItem
            key={i}
            when={formatSpan(j.started, j.ended, lang)}
            title={j.title}
            sub={[j.company, j.city, t.jobType[j.job_type]]
              .filter(Boolean)
              .join(" · ")}
            body={j.description}
          />
        ))}
      </CareerGroup>
      <CareerGroup
        title={t.career.education}
        show={career.education.length > 0}
      >
        {career.education.map((e, i) => (
          <CareerItem
            key={i}
            when={formatSpan(e.started, e.ended, lang)}
            title={
              [e.degree, e.field_of_study].filter(Boolean).join(" · ") ||
              e.institution
            }
            sub={[e.institution, e.city, e.grade ? `${t.grade} ${e.grade}` : ""]
              .filter(Boolean)
              .join(" · ")}
            body={e.description}
          />
        ))}
      </CareerGroup>
      <CareerGroup title={t.career.projects} show={career.projects.length > 0}>
        {career.projects.map((p, i) => (
          <CareerItem
            key={i}
            when={formatSpan(p.started, p.ended, lang)}
            title={p.name}
            sub={p.url}
            body={p.description}
          />
        ))}
      </CareerGroup>
      <CareerGroup
        title={t.career.certifications}
        show={career.certifications.length > 0}
      >
        {career.certifications.map((c, i) => (
          <CareerItem
            key={i}
            when={formatMonth(c.issued_on, lang)}
            title={c.name}
            sub={[
              c.issuer,
              c.expires_on
                ? `${t.expires} ${formatMonth(c.expires_on, lang)}`
                : "",
            ]
              .filter(Boolean)
              .join(" · ")}
          />
        ))}
      </CareerGroup>
      <CareerGroup title={t.career.skills} show={career.skills.length > 0}>
        {[...skillsByCategory].map(([category, names]) => (
          <CareerItem
            key={category}
            when={t.category[category] ?? category}
            title=""
            body={names.join(", ")}
          />
        ))}
      </CareerGroup>
      <CareerGroup
        title={t.career.languages}
        show={career.languages.length > 0}
      >
        <CareerItem
          when=""
          title=""
          body={career.languages
            .map((l) =>
              t.fluency[l.fluency]
                ? `${l.name} (${t.fluency[l.fluency]})`
                : l.name,
            )
            .join(", ")}
        />
      </CareerGroup>
    </section>
  );
}

function CareerGroup({
  title,
  show,
  children,
}: {
  title: string;
  show: boolean;
  children: ReactNode;
}) {
  if (!show) return null;
  return (
    <div className="space-y-3">
      <h3 className="font-heading font-semibold">{title}</h3>
      <ul className="divide-y border-y">{children}</ul>
    </div>
  );
}

function CareerItem({
  when,
  title,
  sub,
  body,
}: {
  when: string;
  title: string;
  sub?: string;
  body?: string;
}) {
  return (
    <li className="grid gap-1 py-3 md:grid-cols-[11rem_1fr] md:gap-6">
      <div className="text-sm text-muted-foreground tabular-nums">{when}</div>
      <div className="min-w-0 space-y-1">
        {title && <p className="font-medium">{title}</p>}
        {sub && (
          <p className="text-sm text-muted-foreground break-words">{sub}</p>
        )}
        {body && (
          <p className="whitespace-pre-line text-sm break-words">{body}</p>
        )}
      </div>
    </li>
  );
}
