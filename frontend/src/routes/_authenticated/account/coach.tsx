import { useState } from "react";
import { createFileRoute } from "@tanstack/react-router";
import { useMutation } from "@tanstack/react-query";
import { ChevronRight } from "lucide-react";
import { toast } from "sonner";
import { LangSwitch } from "@/components/coach/lang-switch";
import { ScopePicker } from "@/components/coach/scope-picker";
import { SectionTitle } from "@/components/heading";
import { QueryError } from "@/components/query-error";
import { Button, buttonVariants } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Separator } from "@/components/ui/separator";
import {
  coachExportName,
  coachLinkUrl,
  DEFAULT_COACH_SCOPES,
  type CoachLang,
  type CoachScope,
} from "@/lib/coach";
import { downloadBlob } from "@/lib/export";
import { jacOrigin } from "@/lib/host";
import {
  fetchCoachExcel,
  useCoachLinks,
  useCreateCoachLink,
  useRevokeCoachLink,
  useSetCoachScopes,
  type CoachLinkRow,
  type NewCoachLink,
} from "@/lib/queries/coach";
import { useProfile } from "@/lib/queries/profile";
import { errorLines } from "@/lib/queries/skill";
import { cn } from "@/lib/utils";

export const Route = createFileRoute("/_authenticated/account/coach")({
  component: Coach,
});

const MAX_LINKS = 5;

/** The coach link: a read-only page of what the user picks, for a career coach such as the
 *  Arbeitsagentur's caseworker. A mail tells the user each time it's opened. The same picks
 *  download as an Excel file here, for an agency that wants the list instead of a link. */
function Coach() {
  return (
    <div className="space-y-8">
      <section className="space-y-2">
        <SectionTitle>Career coach</SectionTitle>
        <p className="text-sm text-muted-foreground">
          Give a career coach, such as your caseworker at the Agentur für
          Arbeit, a read-only link to your applications. You pick what each link
          shows and can change it later. You get an email when a link is opened,
          and you can revoke it at any time. Your notes, anecdotes, attachments
          and keys are never on it.
        </p>
      </section>
      <OwnExport />
      <Separator />
      <CreateLink />
      <LinkList />
    </div>
  );
}

function previewHref(scopes: readonly CoachScope[]): string {
  return `/coach/?${new URLSearchParams({ preview: scopes.join(",") })}`;
}

function today(): string {
  const d = new Date();
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

/** The same file a coach downloads, for the user to upload or hand in themselves. */
function OwnExport() {
  const profile = useProfile().data;
  const [scopes, setScopes] = useState<CoachScope[]>(DEFAULT_COACH_SCOPES);
  const [lang, setLang] = useState<CoachLang>("de");
  const name = profile
    ? profile.display_name ||
      `${profile.first_name} ${profile.last_name}`.trim()
    : "";
  const download = useMutation({
    mutationFn: async () =>
      downloadBlob(
        await fetchCoachExcel({ scopes }, lang),
        coachExportName(name, lang, today()),
      ),
    onError: (e) =>
      toast.error(errorLines(e, "Couldn't make the file. Try again.")[0]),
  });
  return (
    <section className="space-y-4">
      <div className="space-y-1">
        <h3 className="font-medium">Your own Excel file</h3>
        <p className="text-sm text-muted-foreground">
          Most agencies want the list uploaded or handed in rather than a link:
          download it here. It's the file a coach would download, and getting it
          yourself sends no email.
        </p>
      </div>
      <ScopePicker id="own" value={scopes} onChange={setScopes} />
      <div className="flex flex-wrap items-center gap-3">
        <LangSwitch
          value={lang}
          onChange={setLang}
          label="The file's language"
        />
        <Button
          onClick={() => download.mutate()}
          disabled={!scopes.length || download.isPending}
        >
          {download.isPending ? "Preparing…" : "Download Excel"}
        </Button>
        <a
          href={previewHref(scopes)}
          target="_blank"
          rel="noopener"
          className={cn(
            buttonVariants({ variant: "outline" }),
            !scopes.length && "pointer-events-none opacity-50",
          )}
        >
          Preview
        </a>
      </div>
    </section>
  );
}

function CreateLink() {
  const links = useCoachLinks();
  const create = useCreateCoachLink();
  const [name, setName] = useState("");
  const [scopes, setScopes] = useState<CoachScope[]>(DEFAULT_COACH_SCOPES);
  // Held for this visit only: dismissing the box forgets the key.
  const [minted, setMinted] = useState<NewCoachLink | null>(null);
  const full = (links.data?.length ?? 0) >= MAX_LINKS;

  function onCreate() {
    create.mutate(
      { name: name.trim(), scopes },
      {
        onSuccess: (link) => {
          setMinted(link);
          setName("");
          setScopes(DEFAULT_COACH_SCOPES);
        },
        onError: (e) =>
          toast.error(errorLines(e, "Couldn't create the link.")[0]),
      },
    );
  }

  if (minted)
    return <NewLinkBox link={minted} onDismiss={() => setMinted(null)} />;
  return (
    <section className="space-y-4">
      <h3 className="font-medium">New link</h3>
      <div className="space-y-1">
        <Label htmlFor="coach-name">Who it's for</Label>
        <Input
          id="coach-name"
          value={name}
          maxLength={60}
          disabled={full}
          placeholder="e.g. Agentur für Arbeit, Ms Example"
          onChange={(e) => setName(e.target.value)}
        />
      </div>
      <ScopePicker
        id="new"
        value={scopes}
        onChange={setScopes}
        disabled={full}
        hints
      />
      <div className="flex flex-wrap items-center gap-3">
        <Button
          onClick={onCreate}
          disabled={full || create.isPending || !name.trim() || !scopes.length}
        >
          {create.isPending ? "Creating…" : "Create link"}
        </Button>
        {full && (
          <p className="text-sm text-muted-foreground">
            At most {MAX_LINKS} links: revoke one first.
          </p>
        )}
      </div>
    </section>
  );
}

function NewLinkBox({
  link,
  onDismiss,
}: {
  link: NewCoachLink;
  onDismiss: () => void;
}) {
  const url = coachLinkUrl(jacOrigin(), link.key);
  return (
    <section className="space-y-3 border px-4 py-3">
      <p className="text-sm font-medium">
        Copy it now: the link isn't shown again.
      </p>
      <p className="text-sm text-muted-foreground">
        Send it to {link.name || "your coach"}, by email for example. Whoever
        has it sees what you picked, and you get an email when it's opened.
      </p>
      <div className="flex items-start gap-2">
        <pre className="min-w-0 flex-1 overflow-x-auto bg-muted p-2 text-xs">
          {url}
        </pre>
        <Button
          size="sm"
          variant="outline"
          onClick={() =>
            navigator.clipboard.writeText(url).then(
              () => toast.success("Copied"),
              () => toast.error("Copy failed: select the text instead."),
            )
          }
        >
          Copy
        </Button>
      </div>
      <Button size="sm" variant="ghost" onClick={onDismiss}>
        Done
      </Button>
    </section>
  );
}

function LinkList() {
  const links = useCoachLinks();
  const rows = links.data ?? [];
  return (
    <section className="space-y-3">
      <h3 className="font-medium">Links</h3>
      {rows.length ? (
        <ul className="divide-y border-y">
          {rows.map((row) => (
            <LinkItem key={row.id} row={row} />
          ))}
        </ul>
      ) : links.isError ? (
        <QueryError
          error={links.error}
          what="your links"
          onRetry={() => links.refetch()}
          retrying={links.isFetching}
        />
      ) : (
        <p className="text-sm text-muted-foreground">
          {links.isLoading ? "Loading…" : "No links yet."}
        </p>
      )}
    </section>
  );
}

function when(iso: string): string {
  return new Date(iso).toLocaleString(undefined, {
    dateStyle: "medium",
    timeStyle: "short",
  });
}

function LinkItem({ row }: { row: CoachLinkRow }) {
  const setScopes = useSetCoachScopes();
  const revoke = useRevokeCoachLink();
  const [open, setOpen] = useState(false);
  const label = row.name || row.prefix;

  function onScopes(scopes: CoachScope[]) {
    if (!scopes.length) {
      toast.error("A link shows at least one thing. Revoke it instead.");
      return;
    }
    setScopes.mutate(
      { id: row.id, scopes },
      {
        onError: (e) =>
          toast.error(errorLines(e, "Couldn't change it. Try again.")[0]),
      },
    );
  }

  function onRevoke() {
    if (!confirm(`Revoke "${label}"? The link stops working at once.`)) return;
    revoke.mutate(row.id, {
      onSuccess: () => toast.success("Link revoked"),
      onError: () => toast.error("Revoke failed"),
    });
  }

  return (
    <li className="space-y-3 py-4">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="min-w-0">
          <p className="font-medium break-words">
            {row.name || <span className="text-muted-foreground">unnamed</span>}
            <span className="ml-2 font-mono text-xs text-muted-foreground">
              {row.prefix}…
            </span>
          </p>
          <p className="text-xs text-muted-foreground">
            Created{" "}
            {new Date(row.created_at).toLocaleDateString(undefined, {
              dateStyle: "medium",
            })}{" "}
            · last opened {row.last_used_at ? when(row.last_used_at) : "never"}
          </p>
        </div>
        <div className="flex items-center gap-1">
          <a
            href={previewHref(row.scopes)}
            target="_blank"
            rel="noopener"
            className={buttonVariants({ variant: "ghost", size: "sm" })}
          >
            Preview
          </a>
          <Button
            variant="ghost"
            size="sm"
            className="text-destructive"
            disabled={revoke.isPending}
            onClick={onRevoke}
          >
            Revoke
          </Button>
        </div>
      </div>
      <ScopePicker
        id={`link-${row.id}`}
        value={row.scopes}
        onChange={onScopes}
        disabled={setScopes.isPending}
      />
      {row.visits.length > 0 && (
        <div>
          <button
            type="button"
            className="flex items-center gap-1 text-sm"
            aria-expanded={open}
            onClick={() => setOpen((o) => !o)}
          >
            <ChevronRight
              className={cn(
                "size-4 text-muted-foreground transition-transform",
                open && "rotate-90",
              )}
            />
            Latest openings ({row.visits.length})
          </button>
          {open && (
            <ul className="mt-2 space-y-1 pl-5 text-sm">
              {row.visits.map((v, i) => (
                <li key={i}>
                  {when(v.at)}
                  <span className="text-muted-foreground">
                    {" "}
                    ·{" "}
                    {v.kind === "export"
                      ? "downloaded the Excel file"
                      : "looked at the page"}
                  </span>
                </li>
              ))}
            </ul>
          )}
        </div>
      )}
    </li>
  );
}
