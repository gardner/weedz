"use client";

import { useEffect, useState } from "react";
import {
  getContributorId,
  type PublicQueueResponse,
  type PublicStats,
  publicPhotoImageUrl,
} from "../lib/public-labelling";
import PublicLabeller from "./public-labeller";

export default function PublicPortal() {
  const [queue, setQueue] = useState<PublicQueueResponse | null>(null);
  const [stats, setStats] = useState<PublicStats | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [view, setView] = useState<"intro" | "label">("intro");

  useEffect(() => {
    let active = true;
    const contributorId = getContributorId();
    async function loadQueue() {
      try {
        const response = await fetch(
          `/api/public/queue?contributor_id=${encodeURIComponent(contributorId)}`,
          { cache: "no-store" },
        );
        if (!response.ok) {
          if (active) setError("Could not load the public photo queue right now.");
          return;
        }
        const data = (await response.json()) as PublicQueueResponse;
        if (!active) return;
        setQueue(data);
        setStats(data.stats);
      } catch {
        if (active) setError("Could not reach the labelling service. Please refresh.");
      }
    }
    void loadQueue();
    return () => {
      active = false;
    };
  }, []);

  const currentStats = stats ?? queue?.stats;
  const previewPhoto = queue?.photos[0] ?? null;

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
        <main className="public-done-box" role="alert">
          <p className="public-error-note">{error}</p>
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
          onStatsChange={setStats}
          onBackToIntro={() => setView("intro")}
        />
      ) : (
        <main className="public-landing">
          <div>
            {queue.has_video ? (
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
                </figcaption>
              </figure>
            ) : null}
            <p className="public-caption">
              Two-minute field briefing: why spotting pest plants early matters, and how your labels
              teach open conservation AI.
            </p>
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
