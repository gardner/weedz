"use client";

import { useEffect, useState } from "react";
import {
  getContributorId,
  getSavedNickname,
  newSubmissionId,
  type PublicLabelSubmission,
  type PublicPhoto,
  type PublicStats,
  type PublicVerdict,
  saveNickname,
  type WatchlistEntry,
} from "../lib/public-labelling";
import PublicPhotoCanvas, { type PixelBox } from "./public-photo-canvas";

export type SubmitLabelResult = { ok: true } | { ok: false; error: string; retired?: boolean };

interface PublicLabellerProps {
  photos: PublicPhoto[];
  watchlist: WatchlistEntry[];
  stats: PublicStats;
  index: number;
  done: boolean;
  savedCount: number;
  saving: boolean;
  saveError: string | null;
  queueStale: boolean;
  onClearSaveError: () => void;
  onRefreshQueue: () => void;
  onSubmitLabel: (payload: PublicLabelSubmission) => Promise<SubmitLabelResult>;
  onRestart: () => void;
  onBackToIntro: () => void;
}

const VERDICT_OPTIONS: { value: PublicVerdict; label: string }[] = [
  { value: "weed", label: "Invasive weed" },
  { value: "no_weed", label: "No invasive weed" },
  { value: "native_lookalike", label: "Native lookalike" },
  { value: "unsure", label: "Can't tell / Skip" },
];

export default function PublicLabeller({
  photos,
  watchlist,
  stats,
  index,
  done,
  savedCount,
  saving,
  saveError,
  queueStale,
  onClearSaveError,
  onRefreshQueue,
  onSubmitLabel,
  onRestart,
  onBackToIntro,
}: PublicLabellerProps) {
  const [contributorId, setContributorId] = useState("");
  const [nickname, setNickname] = useState("");
  const [verdict, setVerdict] = useState<PublicVerdict | null>(null);
  const [species, setSpecies] = useState<string | null>(null);
  const [otherSpecies, setOtherSpecies] = useState("");
  const [box, setBox] = useState<PixelBox | null>(null);
  const [note, setNote] = useState("");
  const [submissionId, setSubmissionId] = useState(() => newSubmissionId());
  const currentPhotoId = !done && index < photos.length ? photos[index].id : null;
  const [draftPhotoId, setDraftPhotoId] = useState<string | null>(currentPhotoId);

  if (draftPhotoId !== currentPhotoId) {
    setDraftPhotoId(currentPhotoId);
    setVerdict(null);
    setSpecies(null);
    setOtherSpecies("");
    setBox(null);
    setNote("");
    setSubmissionId(newSubmissionId());
  }

  useEffect(() => {
    setContributorId(getContributorId());
    setNickname(getSavedNickname());
  }, []);

  if (photos.length === 0) {
    return (
      <main className="public-done-box" aria-live="polite">
        <p className="public-kicker">Queue empty</p>
        <h1 className="public-headline">No photos are queued right now.</h1>
        <p className="public-lead">
          Check back soon as new open-licensed New Zealand field photos are added.
        </p>
        <button type="button" className="public-link-btn" onClick={onBackToIntro}>
          Back to overview
        </button>
      </main>
    );
  }

  if (done || index >= photos.length) {
    return (
      <main className="public-done-box" aria-live="polite">
        <p className="public-kicker">Thank you</p>
        <h1 className="public-headline">You labelled all {photos.length} photos in this batch.</h1>
        <p className="public-lead">
          Your labels are saved under {nickname.trim() || contributorId} and added to the open New
          Zealand training set ({stats.total_labels} total community labels).
        </p>
        <div className="public-inline-actions">
          <button type="button" className="public-primary-btn" onClick={onRestart}>
            Review from photo 1
          </button>
          <button type="button" className="public-link-btn" onClick={onBackToIntro}>
            Back to overview
          </button>
        </div>
      </main>
    );
  }

  const photo = photos[index];
  const needsSpecies = verdict === "weed";
  const canSave =
    !saving &&
    verdict !== null &&
    (!needsSpecies ||
      (species !== null && (species !== "other" || otherSpecies.trim().length > 0)));

  function resetDraft() {
    setVerdict(null);
    setSpecies(null);
    setOtherSpecies("");
    setBox(null);
    setNote("");
    setSubmissionId(newSubmissionId());
    onClearSaveError();
  }

  function handleBoxChange(nextBox: PixelBox | null) {
    setBox(nextBox);
    setSubmissionId(newSubmissionId());
    if (nextBox && verdict !== "weed") {
      setVerdict("weed");
    }
  }

  function handleVerdictSelect(next: PublicVerdict) {
    setVerdict(next);
    setSubmissionId(newSubmissionId());
    onClearSaveError();
    if (next !== "weed") {
      setSpecies(null);
      setOtherSpecies("");
      setBox(null);
    }
  }

  async function handleSave() {
    if (!verdict || !canSave) return;
    const activeId = contributorId || getContributorId();
    if (!contributorId) setContributorId(activeId);

    const payload: PublicLabelSubmission = {
      photo_id: photo.id,
      contributor_id: activeId,
      contributor_name: nickname.trim(),
      verdict,
      species: verdict === "weed" ? species : null,
      other_species: verdict === "weed" && species === "other" ? otherSpecies.trim() : "",
      box: verdict === "weed" ? box : null,
      note: note.trim(),
      client_submission_id: submissionId,
    };

    const result = await onSubmitLabel(payload);
    if (result.ok) {
      resetDraft();
    }
  }

  return (
    <main className="public-workspace">
      <PublicPhotoCanvas key={photo.id} photo={photo} box={box} onBoxChange={handleBoxChange} />

      <section className="public-panel" aria-label="Label this photo">
        <div>
          <p className="public-kicker">
            Photo {index + 1} of {photos.length}
            {photo.already_labelled_by_you ? " · Previously labelled by you" : ""}
          </p>
          <h1>What do you see in this photo?</h1>
        </div>

        <fieldset className="public-fieldset">
          <legend className="public-sr-only">Verdict</legend>
          <div className="public-verdicts">
            {VERDICT_OPTIONS.map((option) => (
              <button
                key={option.value}
                type="button"
                className={`public-choice${verdict === option.value ? " selected" : ""}`}
                aria-pressed={verdict === option.value}
                onClick={() => handleVerdictSelect(option.value)}
              >
                {option.label}
              </button>
            ))}
          </div>
        </fieldset>

        {needsSpecies ? (
          <fieldset className="public-fieldset">
            <legend className="public-kicker">Which invasive weed?</legend>
            <div className="public-species-grid">
              {watchlist.map((entry) => (
                <button
                  key={entry.species}
                  type="button"
                  className={`public-species-btn${species === entry.species ? " selected" : ""}`}
                  aria-pressed={species === entry.species}
                  onClick={() => {
                    setSpecies(entry.species);
                    setSubmissionId(newSubmissionId());
                  }}
                >
                  {entry.common_name}
                  <em>{entry.species}</em>
                </button>
              ))}
              <button
                type="button"
                className={`public-species-btn${species === "other" ? " selected" : ""}`}
                aria-pressed={species === "other"}
                onClick={() => {
                  setSpecies("other");
                  setSubmissionId(newSubmissionId());
                }}
              >
                Other invasive weed
                <em>Enter name below</em>
              </button>
            </div>
            {species === "other" ? (
              <label className="public-field" htmlFor="public-other-species">
                <span>Other weed name</span>
                <input
                  id="public-other-species"
                  type="text"
                  maxLength={80}
                  value={otherSpecies}
                  onChange={(event) => {
                    setOtherSpecies(event.target.value);
                    setSubmissionId(newSubmissionId());
                  }}
                  placeholder="e.g. Banana passionfruit"
                />
              </label>
            ) : null}
          </fieldset>
        ) : null}

        <div className="public-field-row">
          <label className="public-field" htmlFor="public-nickname">
            <span>Nickname (optional)</span>
            <input
              id="public-nickname"
              type="text"
              maxLength={60}
              value={nickname}
              onChange={(event) => {
                setNickname(event.target.value);
                saveNickname(event.target.value);
                setSubmissionId(newSubmissionId());
              }}
              placeholder="Browser-only name"
            />
          </label>

          <label className="public-field" htmlFor="public-note">
            <span>Short note (optional)</span>
            <input
              id="public-note"
              type="text"
              maxLength={240}
              value={note}
              onChange={(event) => {
                setNote(event.target.value);
                setSubmissionId(newSubmissionId());
              }}
              placeholder="e.g. Along fence line"
            />
          </label>
        </div>

        {saveError ? (
          <div className="public-inline-actions" role="alert">
            <p className="public-error-note">{saveError}</p>
            {queueStale ? (
              <button type="button" className="public-link-btn" onClick={onRefreshQueue}>
                Refresh queue
              </button>
            ) : null}
          </div>
        ) : null}

        {savedCount > 0 ? (
          <p className="public-status-note" aria-live="polite">
            {savedCount} {savedCount === 1 ? "label" : "labels"} saved in this session.
          </p>
        ) : null}

        <button
          type="button"
          className="public-primary-btn"
          disabled={!canSave}
          onClick={() => void handleSave()}
        >
          {saving ? "Saving..." : "Save & next photo"}
        </button>

        <p className="public-caption">
          No sign-in needed. Your labels are grouped locally under{" "}
          <code>{contributorId || "your browser"}</code>.
        </p>
      </section>
    </main>
  );
}
