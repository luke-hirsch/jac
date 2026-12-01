import { useState, type ReactNode } from "react";
import { createFileRoute } from "@tanstack/react-router";
import { useMutation, useQuery } from "@tanstack/react-query";
import { z } from "zod";
import { toast } from "sonner";
import { CoachViewBody } from "@/components/coach/coach-view";
import { LangSwitch } from "@/components/coach/lang-switch";
import { PageTitle } from "@/components/heading";
import { Page } from "@/components/page";
import { Button } from "@/components/ui/button";
import { ApiError } from "@/lib/api";
import {
  coachExportName,
  coachKeyFromHash,
  coachText,
  initialLang,
  parseScopes,
  type CoachLang,
  type CoachScope,
  type CoachText,
} from "@/lib/coach";
import { downloadBlob } from "@/lib/export";
import { jacOrigin, leaveTo, siteHost } from "@/lib/host";
import {
  fetchCoachExcel,
  fetchCoachPreview,
  fetchCoachView,
} from "@/lib/queries/coach";

/** jac.<domain>/coach/#coach_…: what a coach link shows, read only, for whoever holds it. No
 *  login and no app around it. `?preview=sent,career` is the owner's look at a pick, on their
 *  session: it records nothing and mails nobody. "coach" is a reserved handle
 *  (settings.RESERVED_HANDLES): this static route wins over `/$handle/`. */
const coachSearchSchema = z.object({
  preview: z
    .string()
    .regex(/^[a-z,]{0,80}$/)
    .optional()
    .catch(undefined),
});

export const Route = createFileRoute("/coach/")({
  validateSearch: coachSearchSchema,
  head: () => ({
    meta: [
      { title: "jac · Coach" },
      { name: "robots", content: "noindex" },
      { name: "referrer", content: "no-referrer" },
    ],
  }),
  beforeLoad: () => {
    if (siteHost() !== "jac") {
      // The key is in the fragment, which the router's location may not carry: take the browser's.
      const { pathname, search, hash } = window.location;
      return leaveTo(jacOrigin() + pathname + search + hash);
    }
  },
  component: CoachPage,
});

function today(): string {
  const d = new Date();
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

function CoachPage() {
  const { preview } = Route.useSearch();
  // Read once: the page never changes its own fragment.
  const [key] = useState(() => coachKeyFromHash(window.location.hash));
  const scopes: CoachScope[] | null =
    !key && preview !== undefined ? parseScopes(preview) : null;
  const [lang, setLang] = useState<CoachLang>(() =>
    initialLang(
      navigator.languages?.length ? navigator.languages : [navigator.language],
    ),
  );
  const t = coachText(lang);

  const view = useQuery({
    queryKey: ["coach", key ? "view" : "preview", key ?? scopes?.join(",")],
    queryFn: () =>
      key ? fetchCoachView(key) : fetchCoachPreview(scopes ?? []),
    enabled: Boolean(key) || scopes !== null,
    // Every fetch of the coach's view is an opening the owner hears about: fetch once.
    staleTime: Infinity,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
    retry: false,
  });

  const download = useMutation({
    mutationFn: async () => {
      const source = key ? { key } : { scopes: scopes ?? [] };
      const blob = await fetchCoachExcel(source, lang);
      downloadBlob(
        blob,
        coachExportName(view.data?.owner.name ?? "", lang, today()),
      );
    },
    onError: () => toast.error(t.downloadFailed),
  });

  const switcher = (
    <LangSwitch value={lang} onChange={setLang} label={t.language} />
  );

  if (!key && scopes === null)
    return <Message switcher={switcher} text={t.errors.incomplete} />;
  if (view.isPending)
    return <Message switcher={switcher} text={t.loading} muted />;
  if (view.isError)
    return (
      <Message
        switcher={switcher}
        text={errorText(view.error, t, Boolean(key))}
      />
    );

  const data = view.data;
  const name = data.owner.name;
  return (
    <div lang={lang}>
      <Page as="main">
        <header className="space-y-4">
          <div className="flex justify-end">{switcher}</div>
          <PageTitle>{t.title(name)}</PageTitle>
          {key ? (
            <p className="text-muted-foreground">{t.readOnly(name)}</p>
          ) : (
            <p className="border-l-2 border-primary pl-3 text-sm">
              Preview: what a coach link with these picks shows. Nothing is
              recorded and nobody is mailed.
            </p>
          )}
          <p className="text-sm text-muted-foreground">
            {t.shows}: {data.scopes.map((s) => t.scopes[s]).join(", ") || "–"}.
          </p>
          <Button
            onClick={() => download.mutate()}
            disabled={download.isPending}
          >
            {download.isPending ? t.downloading : t.download}
          </Button>
        </header>
        <CoachViewBody data={data} lang={lang} />
      </Page>
    </div>
  );
}

function errorText(error: unknown, t: CoachText, coach: boolean): string {
  if (!(error instanceof ApiError)) return t.errors.other;
  if (error.status === 429) return t.errors.throttled;
  if (coach && error.status === 401) return t.errors.revoked;
  // The owner's preview without a session.
  if (!coach && (error.status === 401 || error.status === 403))
    return "Sign in to jac to see this preview.";
  return t.errors.other;
}

function Message({
  switcher,
  text,
  muted = false,
}: {
  switcher: ReactNode;
  text: string;
  muted?: boolean;
}) {
  return (
    <Page as="main" width="narrow">
      <div className="flex justify-end">{switcher}</div>
      <p className={muted ? "text-muted-foreground" : ""}>{text}</p>
    </Page>
  );
}
