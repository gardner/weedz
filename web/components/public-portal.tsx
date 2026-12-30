"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import {
  getContributorId,
  type PublicLabelSubmission,
  type PublicQueueResponse,
  type PublicStats,
  publicPhotoImageUrl,
  safeHttpsUrl,
} from "../lib/public-labelling";
import PublicLabeller, { type SubmitLabelResult } from "./public-labeller";

export default function PublicPortal() {
  const [queue, setQueue] = useState<PublicQueueResponse | null>(null);
  const [stats, setStats] = useState<PublicStats | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [view, setView] = useState<"intro" | "label">("intro");
  const [progress, setProgress] = useState({ index: 0, done: false, savedCount: 0 });
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [queueStale, setQueueStale] = useState(false);
  const savingRef = useRef(false);

  const [reloadTick, setReloadTick] = useState(0);

  const loadQueue = useCallback(async (signal: AbortSignal, _attempt: number) => {
    const contributorId = getContributorId();
    setError(null);
    setQueueStale(false);
    setSaveError(null);
    try {
      const response = await fetch(
        `/api/public/queue?contributor_id=${encodeURIComponent(contributorId)}`,
        { cache: "no-store", signal },
      );
      if (signal.aborted) return;
      if (!response.ok) {
        setError("Could not load the public photo queue right now.");
        return;
      }
      const data = (await response.json()) as PublicQueueResponse;
      if (signal.aborted) return;
      setQueue(data);
      setStats(data.stats);
      setProgress((current) => ({
        index: 0,
        done: false,
        savedCount: current.savedCount,
      }));
    } catch (caught) {
      if (signal.aborted || (caught instanceof DOMException && caught.name === "AbortError")) {
        return;
      }
      setError("Could not reach the labelling service. Please try again.");
    }
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    void loadQueue(controller.signal, reloadTick);
    return () => controller.abort();
  }, [loadQueue, reloadTick]);

  const currentStats = stats ?? queue?.stats;
  const previewPhoto = queue?.photos[0] ?? null;
  const previewHref = safeHttpsUrl(previewPhoto?.source_url ?? null);

  async function handleSubmitLabel(payload: PublicLabelSubmission): Promise<SubmitLabelResult> {
    if (savingRef.current) {
      return { ok: false, error: "A label is already being saved." };
    }
    savingRef.current = true;
    setSaving(true);
    setSaveError(null);
    const total = queue?.photos.length ?? 0;
    try {
      const response = await fetch("/api/public/labels", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const body = await response.json().catch(() => ({}));
      if (!response.ok) {
        if (response.status === 404) {
          const message = "This photo was retired from the queue. Refresh to load current photos.";
          setSaveError(message);
          setQueueStale(true);
          return { ok: false, error: message, retired: true };
        }
        const message =
          typeof body?.detail === "string" ? body.detail : "Could not save your label.";
        setSaveError(message);
        return { ok: false, error: message };
      }
      const nextStats = body?.stats as PublicStats | undefined;
      if (nextStats) setStats(nextStats);
      setQueue((current) =>
        current
          ? {
              ...current,
              stats: nextStats ?? current.stats,
              photos: current.photos.map((item) =>
                item.id === payload.photo_id
                  ? { ...item, already_labelled_by_you: true, label_count: item.label_count + 1 }
                  : item,
              ),
            }
          : current,
      );
      setProgress((current) => {
        const nextIndex = current.index + 1;
        return {
          index: nextIndex >= total ? current.index : nextIndex,
          done: nextIndex >= total,
          savedCount: current.savedCount + 1,
        };
      });
      return { ok: true };
    } catch {
      const message = "Network error while saving. Please try again.";
      setSaveError(message);
      return { ok: false, error: message };
    } finally {
      savingRef.current = false;
      setSaving(false);
    }
  }

  function handleRestart() {
    setSaveError(null);
    setProgress((current) => ({ ...current, index: 0, done: false }));
  }

  return (
    <div className="public-shell">
      <header className="public-topbar">
        <a
          className="public-brand"
          href="/"
          onClick={(event) => {
            event.preventDefault();
            setView("intro");
          }}
        >
          weedz
          <span>Aotearoa New Zealand invasive weed dataset</span>
        </a>
        <nav className="public-nav" aria-label="Labelling navigation">
          {currentStats ? (
            <span>
              {currentStats.total_labels} labels · {currentStats.contributors} volunteers
            </span>
          ) : null}
          {view === "label" ? (
            <button type="button" className="public-link-btn" onClick={() => setView("intro")}>
              Overview
            </button>
          ) : (
            <button
              type="button"
              className="public-link-btn"
              disabled={!queue}
              onClick={() => setView("label")}
            >
              Label photos
            </button>
          )}
        </nav>
      </header>

      {error ? (
        <main className="public-done-box">
          <p className="public-error-note" role="alert">
            {error}
          </p>
          <button
            type="button"
            className="public-link-btn"
            onClick={() => setReloadTick((tick) => tick + 1)}
          >
            Try again
          </button>
        </main>
      ) : !queue || !currentStats ? (
        <main className="public-done-box">
          <p className="public-kicker">Loading</p>
          <p className="public-lead">Preparing New Zealand field photos...</p>
        </main>
      ) : view === "label" ? (
        <PublicLabeller
          photos={queue.photos}
          watchlist={queue.watchlist}
          stats={currentStats}
          index={progress.index}
          done={progress.done}
          savedCount={progress.savedCount}
          saving={saving}
          saveError={saveError}
          queueStale={queueStale}
          onClearSaveError={() => setSaveError(null)}
          onRefreshQueue={() => setReloadTick((tick) => tick + 1)}
          onSubmitLabel={handleSubmitLabel}
          onRestart={handleRestart}
          onBackToIntro={() => setView("intro")}
        />
      ) : (
        <main className="public-landing">
          <div>
            {queue.has_video ? (
              <>
                <figure className="public-video-frame">
                  {/* biome-ignore lint/a11y/useMediaCaption: Captions are burned into the editorial documentary stream. */}
                  <video
                    controls
                    playsInline
                    preload="metadata"
                    src="/api/public/video"
                    aria-label="Short documentary explaining invasive weeds in New Zealand and how volunteer labels help"
                  />
                </figure>
                <p className="public-caption">
                  Two-minute field briefing: why spotting pest plants early matters, and how your
                  labels teach open conservation AI.
                </p>
              </>
            ) : previewPhoto ? (
              <figure className="public-photo-preview">
                {/* biome-ignore lint/performance/noImgElement: Local API stream cannot use next/image static optimization. */}
                <img
                  src={publicPhotoImageUrl(previewPhoto.id)}
                  alt={`Sample New Zealand field observation from ${previewPhoto.source_label}`}
                />
                <figcaption className="public-caption">
                  Sample from queue: {previewPhoto.source_label} · {previewPhoto.attribution} (
                  {previewPhoto.license})
                  {previewHref ? (
                    <>
                      {" · "}
                      <a
                        className="public-subtle-link"
                        href={previewHref}
                        target="_blank"
                        rel="noreferrer noopener"
                      >
                        Source
                      </a>
                    </>
                  ) : null}
                </figcaption>
              </figure>
            ) : null}
          </div>

          <div>
            <p className="public-kicker">Aotearoa New Zealand · Open conservation dataset</p>
            <h1 className="public-headline">Help spot invasive weeds early.</h1>
            <p className="public-lead">
              Invasive weeds like Scotch broom, old man&apos;s beard, and Russell lupin spread
              quietly along roadsides and riverbeds. Help label real New Zealand photos so open AI
              tools can alert rangers while infestations are still small.
            </p>

            <ol className="public-steps">
              <li>
                <strong>1. Look at one photo.</strong> Each photo is open-licensed and stripped of
                GPS coordinates.
              </li>
              <li>
                <strong>2. Drag a box if you spot a weed.</strong> Pick the species from New
                Zealand&apos;s 15-weed watchlist, or mark the photo clear.
              </li>
              <li>
                <strong>3. No account or login needed.</strong> Label one photo or fifty — every
                verified example strengthens the public dataset.
              </li>
            </ol>

            <button type="button" className="public-primary-btn" onClick={() => setView("label")}>
              Start labelling photos
            </button>

            <div className="public-stats-strip">
              <div>
                <div className="public-stat-num">{currentStats.total_photos}</div>
                <div className="public-stat-label">Photos in queue</div>
              </div>
              <div>
                <div className="public-stat-num">{currentStats.total_labels}</div>
                <div className="public-stat-label">Labels recorded</div>
              </div>
              <div>
                <div className="public-stat-num">{currentStats.contributors}</div>
                <div className="public-stat-label">Volunteers</div>
              </div>
            </div>
          </div>
        </main>
      )}
    </div>
  );
}
