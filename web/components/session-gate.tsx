"use client";

import { useEffect, useRef, useState } from "react";
import PublicPortal from "./public-portal";
import ReviewDesk from "./review-desk";
import SignIn from "./sign-in";

/** Who is reviewing; worker availability can change without changing this identity. */
type Session =
  | { mode: "public" }
  | { mode: "desk"; signedInAs?: string; canStartRuns?: boolean }
  | null;

interface SessionGateProps {
  forceDesk?: boolean;
}

export default function SessionGate({ forceDesk = false }: SessionGateProps) {
  const [session, setSession] = useState<Session>();
  const version = useRef(0);
  const refreshing = useRef(true);
  useEffect(() => {
    let mounted = true;
    let pending = false;
    async function refresh() {
      if (!refreshing.current || pending) return;
      pending = true;
      const requested = ++version.current;
      const current = () => mounted && refreshing.current && requested === version.current;
      const unavailable = () => {
        if (current())
          setSession((previous) =>
            previous == null || previous.mode !== "desk"
              ? previous
              : { ...previous, canStartRuns: false },
          );
      };
      try {
        const response = await fetch("/api/session", { cache: "no-store" });
        if (!current()) return;
        if (response.status === 401) {
          refreshing.current = false;
          setSession(null);
          return;
        }
        if (!response.ok) return unavailable();
        const body = await response.json().catch(() => ({}));
        if (!current()) return;
        if (body?.mode === "public") {
          refreshing.current = false;
          setSession({ mode: "public" });
        } else if (body?.mode === "tokens" && typeof body.reviewer === "string") {
          setSession({
            mode: "desk",
            signedInAs: body.reviewer,
            canStartRuns: body.can_start_runs === true,
          });
        } else if (body?.mode === "local") {
          setSession({ mode: "desk", canStartRuns: body.can_start_runs === true });
        } else unavailable();
      } catch {
        unavailable();
      } finally {
        pending = false;
      }
    }
    void refresh();
    const timer = setInterval(() => void refresh(), 5000);
    return () => {
      mounted = false;
      version.current++;
      clearInterval(timer);
    };
  }, []);

  async function signOut() {
    refreshing.current = false;
    version.current++;
    await fetch("/api/session", { method: "DELETE" }).catch(() => undefined);
    setSession(null);
  }

  if (session === undefined) return null;
  if (session === null) {
    return (
      <SignIn
        onSignedIn={(reviewer, canStartRuns) => {
          version.current++;
          refreshing.current = true;
          setSession({ mode: "desk", signedInAs: reviewer, canStartRuns });
        }}
      />
    );
  }
  if (session.mode === "public") {
    if (forceDesk) {
      return (
        <div className="public-shell">
          <main className="public-done-box">
            <p className="public-kicker">Public labelling mode</p>
            <h1 className="public-headline">The specialist review desk is offline here.</h1>
            <p className="public-lead">
              This site is open for public weed labelling without reviewer tokens.
            </p>
            <a className="public-primary-btn" href="/">
              Go to public weed labeller
            </a>
          </main>
        </div>
      );
    }
    return <PublicPortal />;
  }
  return session.signedInAs ? (
    <ReviewDesk
      canStartRuns={session.canStartRuns}
      signedInAs={session.signedInAs}
      onSignOut={signOut}
    />
  ) : (
    <ReviewDesk canStartRuns={session.canStartRuns} />
  );
}
