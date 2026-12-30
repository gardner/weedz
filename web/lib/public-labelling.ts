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

let memoryContributorId: string | null = null;
let memoryNickname = "";

function randomSuffix(): string {
  const bytes = new Uint8Array(4);
  if (typeof crypto !== "undefined" && crypto.getRandomValues) {
    crypto.getRandomValues(bytes);
    return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
  }
  return Math.random().toString(16).slice(2, 10);
}

/** Stable browser-local contributor ID, with in-tab memory fallback if localStorage is blocked. */
export function getContributorId(): string {
  if (typeof window === "undefined") return "volunteer-ssr";
  try {
    const existing = window.localStorage.getItem(CONTRIB_ID_KEY);
    if (existing && /^[a-zA-Z0-9_-]{3,40}$/.test(existing)) {
      memoryContributorId = existing;
      return existing;
    }
    const fresh = memoryContributorId ?? `kiwi-${randomSuffix()}`;
    memoryContributorId = fresh;
    window.localStorage.setItem(CONTRIB_ID_KEY, fresh);
    return fresh;
  } catch {
    if (!memoryContributorId) memoryContributorId = `kiwi-${randomSuffix()}`;
    return memoryContributorId;
  }
}

export function getSavedNickname(): string {
  if (typeof window === "undefined") return "";
  try {
    const stored = window.localStorage.getItem(CONTRIB_NAME_KEY);
    if (stored !== null) {
      memoryNickname = stored;
      return stored;
    }
    return memoryNickname;
  } catch {
    return memoryNickname;
  }
}

export function saveNickname(name: string): void {
  const clipped = name.slice(0, 60);
  memoryNickname = clipped;
  if (typeof window === "undefined") return;
  try {
    window.localStorage.setItem(CONTRIB_NAME_KEY, clipped);
  } catch {
    // Keep in-memory fallback for restricted browsing modes.
  }
}

export function safeHttpsUrl(url: string | null): string | null {
  if (!url) return null;
  try {
    const parsed = new URL(url);
    return parsed.protocol === "https:" ? parsed.toString() : null;
  } catch {
    return null;
  }
}

export function publicPhotoImageUrl(photoId: string): string {
  return `/api/public/photos/${encodeURIComponent(photoId)}/image`;
}
