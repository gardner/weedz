/** Types and lightweight local contributor identity for token-free public labelling. */

export type PublicVerdict = "weed" | "no_weed" | "native_lookalike" | "unsure";

export interface PublicPhoto {
  id: string;
  width: number;
  height: number;
  source_label: string;
  attribution: string;
  license: string;
  source_url: string | null;
  ai_hint_species: string | null;
  ai_hint_common_name: string | null;
  label_count: number;
  already_labelled_by_you: boolean;
}

export interface WatchlistEntry {
  species: string;
  common_name: string;
}

export interface PublicStats {
  total_photos: number;
  labelled_photos: number;
  total_labels: number;
  contributors: number;
  your_labels: number;
}

export interface PublicQueueResponse {
  photos: PublicPhoto[];
  watchlist: WatchlistEntry[];
  stats: PublicStats;
  has_video: boolean;
}

export interface PublicLabelSubmission {
  photo_id: string;
  contributor_id: string;
  contributor_name: string;
  verdict: PublicVerdict;
  species: string | null;
  other_species: string;
  box: [number, number, number, number] | null;
  note: string;
}

const CONTRIB_ID_KEY = "weedz-public-contributor-id";
const CONTRIB_NAME_KEY = "weedz-public-contributor-name";

function randomSuffix(): string {
  const bytes = new Uint8Array(4);
  if (typeof crypto !== "undefined" && crypto.getRandomValues) {
    crypto.getRandomValues(bytes);
    return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
  }
  return Math.random().toString(16).slice(2, 10);
}

/** Stable browser-local contributor ID so one volunteer's labels stay grouped together. */
export function getContributorId(): string {
  if (typeof window === "undefined") return "volunteer-ssr";
  try {
    const existing = window.localStorage.getItem(CONTRIB_ID_KEY);
    if (existing && /^[a-zA-Z0-9_-]{3,40}$/.test(existing)) return existing;
    const fresh = `kiwi-${randomSuffix()}`;
    window.localStorage.setItem(CONTRIB_ID_KEY, fresh);
    return fresh;
  } catch {
    return `kiwi-${randomSuffix()}`;
  }
}

export function getSavedNickname(): string {
  if (typeof window === "undefined") return "";
  try {
    return window.localStorage.getItem(CONTRIB_NAME_KEY) ?? "";
  } catch {
    return "";
  }
}

export function saveNickname(name: string): void {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.setItem(CONTRIB_NAME_KEY, name.slice(0, 60));
  } catch {
    // Ignore storage failures in restricted browsing modes.
  }
}

export function publicPhotoImageUrl(photoId: string): string {
  return `/api/public/photos/${encodeURIComponent(photoId)}/image`;
}
