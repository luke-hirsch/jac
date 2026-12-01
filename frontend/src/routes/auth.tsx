import { createFileRoute, Outlet } from "@tanstack/react-router";
import { fetchSession } from "@/lib/auth";
import { apexOrigin, jacOrigin, leaveTo, siteHost } from "@/lib/host";

export const Route = createFileRoute("/auth")({
  // Bootstrap the csrftoken cookie before any child renders. allauth's
  // browser_view decorator calls get_token() on every /_allauth/browser/v1/*
  // hit, so any GET seeds the cookie the signup/login POSTs need. The session goes into the
  // context, so the sign-in and sign-up pages can send a signed-in visitor on without asking again.
  beforeLoad: async ({ location }) => {
    if (siteHost() !== "jac") return leaveTo(jacOrigin() + location.href);
    return { session: await fetchSession() };
  },
  component: () => (
    <div className="min-h-screen grid place-items-center bg-muted/30 px-5 py-10">
      <div className="w-full max-w-sm space-y-6">
        <a
          href={apexOrigin()}
          className="block text-center text-sm text-muted-foreground hover:underline"
        >
          ← back to home
        </a>
        <Outlet />
      </div>
    </div>
  ),
});
