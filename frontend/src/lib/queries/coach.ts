import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, ApiError } from "@/lib/api";
import type { CoachLang, CoachScope, CoachView } from "@/lib/coach";
import type { Page } from "./paginated";

const COACH_API = "/api/jac/coach/";
const KEY = ["jac", "coach", "links"] as const;

export type CoachVisit = { at: string; kind: "view" | "export" };

export type CoachLinkRow = {
  id: number;
  name: string;
  prefix: string;
  scopes: CoachScope[];
  created_at: string;
  last_used_at: string | null;
  visits: CoachVisit[]; // the latest 20, newest first
};

/** The create response: the row and its key, which nothing shows again. */
export type NewCoachLink = CoachLinkRow & { key: string };

async function raw(url: string, init: RequestInit): Promise<Response> {
  const res = await fetch(url, init);
  if (!res.ok) {
    const isJson = res.headers
      .get("content-type")
      ?.includes("application/json");
    throw new ApiError(
      res.status,
      isJson ? await res.json().catch(() => null) : null,
    );
  }
  return res;
}

/** The coach's view: the key in the header, no cookie. The coach is never the user, even when
 *  the owner opens their own link in a browser that's signed in. */
export async function fetchCoachView(key: string): Promise<CoachView> {
  const res = await raw(`${COACH_API}view/`, {
    headers: { Authorization: `Bearer ${key}` },
    credentials: "omit",
  });
  return (await res.json()) as CoachView;
}

/** The owner's preview of a pick, on the session. Records nothing, mails nobody. */
export function fetchCoachPreview(scopes: CoachScope[]): Promise<CoachView> {
  const q = new URLSearchParams({ scopes: scopes.join(",") });
  return api<CoachView>(`${COACH_API}preview/?${q}`);
}

/** The Excel file: the coach's (by key) or the owner's own pick (on the session). */
export async function fetchCoachExcel(
  source: { key: string } | { scopes: CoachScope[] },
  lang: CoachLang,
): Promise<Blob> {
  if ("key" in source) {
    const q = new URLSearchParams({ lang });
    const res = await raw(`${COACH_API}view/export/?${q}`, {
      headers: { Authorization: `Bearer ${source.key}` },
      credentials: "omit",
    });
    return res.blob();
  }
  const q = new URLSearchParams({ scopes: source.scopes.join(","), lang });
  const res = await raw(`${COACH_API}preview/export/?${q}`, {
    credentials: "same-origin",
  });
  return res.blob();
}

export function useCoachLinks() {
  return useQuery({
    queryKey: KEY,
    // At most five per user: one page holds them all.
    queryFn: async () =>
      (await api<Page<CoachLinkRow>>(`${COACH_API}links/`)).results,
  });
}

export function useCreateCoachLink() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ name, scopes }: { name: string; scopes: CoachScope[] }) =>
      api<NewCoachLink>(`${COACH_API}links/`, {
        method: "POST",
        body: JSON.stringify({ name, scopes }),
      }),
    onSuccess: () => qc.invalidateQueries({ queryKey: KEY }),
  });
}

export function useSetCoachScopes() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ id, scopes }: { id: number; scopes: CoachScope[] }) =>
      api<CoachLinkRow>(`${COACH_API}links/${id}/`, {
        method: "PATCH",
        body: JSON.stringify({ scopes }),
      }),
    // On a failure too: the boxes show what the server holds.
    onSettled: () => qc.invalidateQueries({ queryKey: KEY }),
  });
}

export function useRevokeCoachLink() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: number) =>
      api<void>(`${COACH_API}links/${id}/`, { method: "DELETE" }),
    onSuccess: () => qc.invalidateQueries({ queryKey: KEY }),
  });
}
