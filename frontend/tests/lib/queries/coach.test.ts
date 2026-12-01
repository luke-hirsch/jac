import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "@/lib/api";
import { fetchCoachExcel, fetchCoachView } from "@/lib/queries/coach";

/**
 * The coach's requests carry the key in a header and no cookie: the coach is never the user. The
 * owner's preview and own download go on the session, with the picks in the query
 * (`fetch` stubbed per test, node env).
 */

afterEach(() => vi.unstubAllGlobals());

function answer(status: number, body: unknown = {}, isJson = true): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: {
      get: (h: string) =>
        h === "content-type" && isJson ? "application/json" : null,
    },
    json: async () => body,
    text: async () => body,
    blob: async () => new Blob(["xlsx"]),
  } as unknown as Response;
}

describe("fetchCoachView", () => {
  it("sends the key as a bearer header, without cookies", async () => {
    const fetchMock = vi.fn(async (_url: string, _init: RequestInit) =>
      answer(200, { owner: { name: "Alice" }, scopes: ["sent"] }),
    );
    vi.stubGlobal("fetch", fetchMock);

    const view = await fetchCoachView("coach_abc");
    expect(view.owner.name).toBe("Alice");
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe("/api/jac/coach/view/");
    expect(new Headers(init.headers).get("Authorization")).toBe(
      "Bearer coach_abc",
    );
    expect(init.credentials).toBe("omit");
  });

  it("throws the status of a revoked link", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => answer(401, { detail: "This link no longer works." })),
    );
    const error = await fetchCoachView("coach_abc").catch((e: unknown) => e);
    expect(error).toBeInstanceOf(ApiError);
    expect((error as ApiError).status).toBe(401);
  });
});

describe("fetchCoachExcel", () => {
  it("downloads the coach's file with the key, in the page's language", async () => {
    const fetchMock = vi.fn(async (_url: string, _init: RequestInit) =>
      answer(200, null, false),
    );
    vi.stubGlobal("fetch", fetchMock);

    await expect(
      fetchCoachExcel({ key: "coach_abc" }, "en"),
    ).resolves.toBeInstanceOf(Blob);
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe("/api/jac/coach/view/export/?lang=en");
    expect(new Headers(init.headers).get("Authorization")).toBe(
      "Bearer coach_abc",
    );
    expect(init.credentials).toBe("omit");
  });

  it("downloads the owner's own pick on the session", async () => {
    const fetchMock = vi.fn(async (_url: string, _init: RequestInit) =>
      answer(200, null, false),
    );
    vi.stubGlobal("fetch", fetchMock);

    await fetchCoachExcel({ scopes: ["sent", "career"] }, "de");
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe(
      "/api/jac/coach/preview/export/?scopes=sent%2Ccareer&lang=de",
    );
    expect(new Headers(init.headers).has("Authorization")).toBe(false);
    expect(init.credentials).toBe("same-origin");
  });
});
