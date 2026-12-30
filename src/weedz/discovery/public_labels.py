"""Append-only public weed labelling queue, validation, SQLite store, and rate limiter."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from collections import deque
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from weedz.classification.nz_screener import COMMON_NAMES, NZ_15_WATCHLIST

PUBLIC_LICENCES = frozenset(
    {
        "cc0",
        "cc0-1.0",
        "cc0 1.0",
        "cc by",
        "cc-by",
        "cc by 4.0",
        "cc-by-4.0",
        "cc by 3.0",
        "cc-by-3.0",
        "cdla-permissive-1.0",
        "cdla permissive 1.0",
    }
)
_ID_RE = re.compile(r"^[a-zA-Z0-9_.:-]{1,120}$")
_CONTRIB_RE = re.compile(r"^[a-zA-Z0-9_-]{3,40}$")
_SUBMISSION_RE = re.compile(r"^[a-zA-Z0-9_-]{8,64}$")
_ALLOWED_SPECIES = frozenset((*NZ_15_WATCHLIST, "other"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS public_labels (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    photo_id TEXT NOT NULL,
    contributor_id TEXT NOT NULL,
    contributor_name TEXT NOT NULL DEFAULT '',
    verdict TEXT NOT NULL,
    species TEXT,
    other_species TEXT NOT NULL DEFAULT '',
    box_json TEXT,
    note TEXT NOT NULL DEFAULT '',
    client_submission_id TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_public_labels_photo ON public_labels(photo_id);
CREATE INDEX IF NOT EXISTS idx_public_labels_contrib ON public_labels(contributor_id);
"""


def watchlist_catalog() -> list[dict[str, str]]:
    """Curated 15 priority New Zealand invasive weeds for the public labelling UI."""
    return [{"species": sp, "common_name": COMMON_NAMES.get(sp, sp)} for sp in NZ_15_WATCHLIST]


def is_open_public_licence(value: str) -> bool:
    """Only CC0, CC BY, and CDLA-Permissive-1.0 photos are admissible for public display."""
    return value.strip().casefold() in PUBLIC_LICENCES


class PublicLabelIn(BaseModel):
    """Validated append-only public volunteer label submission."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    photo_id: str = Field(min_length=1, max_length=120)
    contributor_id: str = Field(min_length=3, max_length=40)
    contributor_name: str = Field(default="", max_length=60)
    verdict: Literal["weed", "no_weed", "native_lookalike", "unsure"]
    species: str | None = Field(default=None, max_length=80)
    other_species: str = Field(default="", max_length=80)
    box: tuple[int, int, int, int] | None = None
    note: str = Field(default="", max_length=240)
    client_submission_id: str | None = Field(default=None, min_length=8, max_length=64)

    @field_validator("photo_id")
    @classmethod
    def _valid_photo_id(cls, value: str) -> str:
        if not _ID_RE.match(value):
            raise ValueError("Invalid photo identifier")
        return value

    @field_validator("contributor_id")
    @classmethod
    def _valid_contributor_id(cls, value: str) -> str:
        if not _CONTRIB_RE.match(value):
            raise ValueError("Contributor ID must use 3-40 letters, digits, underscores, or dashes")
        return value

    @field_validator("client_submission_id")
    @classmethod
    def _valid_submission_id(cls, value: str | None) -> str | None:
        if value is not None and not _SUBMISSION_RE.match(value):
            raise ValueError("Invalid client submission identifier")
        return value

    def _validate_box(self) -> None:
        if self.box is None:
            return
        x1, y1, x2, y2 = self.box
        if x1 < 0 or y1 < 0 or x2 <= x1 or y2 <= y1:
            raise ValueError("Box must have positive width and height inside the photo")

    @model_validator(mode="after")
    def _check_consistency(self) -> PublicLabelIn:
        if self.verdict == "weed":
            if self.species is not None and self.species not in _ALLOWED_SPECIES:
                raise ValueError("Unknown watchlist species")
            if self.species == "other" and not self.other_species:
                raise ValueError("Enter a weed name when selecting 'other'")
            if self.species != "other" and self.other_species:
                raise ValueError("other_species is only valid when species is 'other'")
        elif self.species is not None or self.other_species or self.box is not None:
            raise ValueError("Species and box are only valid when verdict is 'weed'")
        self._validate_box()
        return self


class WriteRateLimiter:
    """Thread-safe bounded sliding-window rate limiter; fails closed when saturated."""

    def __init__(
        self,
        *,
        max_requests: int = 60,
        window_seconds: float = 60.0,
        max_keys: int = 4096,
    ) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.max_keys = max(1, max_keys)
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def _prune_stale(self, cutoff: float) -> None:
        stale = [k for k, q in self._hits.items() if not q or q[-1] <= cutoff]
        for k in stale:
            del self._hits[k]

    def allow(self, key: str, *, now_ts: float | None = None) -> bool:
        ts = time.monotonic() if now_ts is None else now_ts
        cutoff = ts - self.window_seconds
        with self._lock:
            if key not in self._hits and len(self._hits) >= self.max_keys:
                self._prune_stale(cutoff)
                if len(self._hits) >= self.max_keys:
                    return False
            bucket = self._hits.setdefault(key, deque())
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= self.max_requests:
                return False
            bucket.append(ts)
            return True


def _ensure_submission_column(conn: sqlite3.Connection) -> None:
    cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(public_labels)").fetchall()}
    if "client_submission_id" not in cols:
        conn.execute("ALTER TABLE public_labels ADD COLUMN client_submission_id TEXT")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_public_labels_submission "
        "ON public_labels(client_submission_id) WHERE client_submission_id IS NOT NULL"
    )


class PublicLabelStore:
    """Reads open-licensed public photos and persists volunteer labels in SQLite."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.queue_dir = self.root / "public-queue"
        self.db_path = self.root / "public_labels.sqlite3"
        self._schema_inode: tuple[int, int] | None = None
        self._init_lock = threading.Lock()

    def _current_inode(self) -> tuple[int, int] | None:
        try:
            st = self.db_path.stat()
            if st.st_size == 0:
                return None
            return (st.st_dev, st.st_ino)
        except FileNotFoundError:
            return None

    def _initialize_db(self) -> None:
        self._schema_inode = None
        self.root.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=30)
        try:
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)
            _ensure_submission_column(conn)
            conn.commit()
            self._schema_inode = self._current_inode()
        finally:
            conn.close()

    def _connect(self) -> sqlite3.Connection:
        inode = self._current_inode()
        if inode is None or inode != self._schema_inode:
            with self._init_lock:
                inode = self._current_inode()
                if inode is None or inode != self._schema_inode:
                    self._initialize_db()
        conn = sqlite3.connect(self.db_path, timeout=30)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=5000")
        except Exception:
            conn.close()
            raise
        return conn

    def _load_manifest_photos(self) -> list[dict[str, object]]:
        manifest = self.queue_dir / "manifest.json"
        if not manifest.is_file():
            return []
        images_root = (self.queue_dir / "images").resolve()
        raw = json.loads(manifest.read_text(encoding="utf-8"))
        out: list[dict[str, object]] = []
        for item in raw.get("photos", []):
            lic = str(item.get("license", ""))
            if not is_open_public_licence(lic):
                continue
            image_file = str(item["image_file"])
            candidate = (self.queue_dir / image_file).resolve()
            if not candidate.is_relative_to(images_root) or not candidate.is_file():
                continue
            sp_hint = item.get("ai_hint_species")
            out.append(
                {
                    "id": str(item["id"]),
                    "image_file": image_file,
                    "width": int(item["width"]),
                    "height": int(item["height"]),
                    "source_label": str(item.get("source_label", "Open Field Photo")),
                    "attribution": str(item.get("attribution", "Open dataset")),
                    "license": lic,
                    "source_url": item.get("source_url"),
                    "ai_hint_species": str(sp_hint) if sp_hint else None,
                    "ai_hint_common_name": COMMON_NAMES.get(str(sp_hint)) if sp_hint else None,
                }
            )
        return out

    def _counts_on(
        self, db: sqlite3.Connection, contributor_id: str | None
    ) -> tuple[dict[str, int], set[str], int, int, int]:
        started_tx = not db.in_transaction
        if started_tx:
            db.execute("BEGIN")
        try:
            per_photo = {
                str(r["photo_id"]): int(r["c"])
                for r in db.execute(
                    "SELECT photo_id, COUNT(*) AS c FROM public_labels GROUP BY photo_id"
                ).fetchall()
            }
            seen: set[str] = set()
            your_labels = 0
            if contributor_id:
                seen = {
                    str(r["photo_id"])
                    for r in db.execute(
                        "SELECT DISTINCT photo_id FROM public_labels WHERE contributor_id = ?",
                        (contributor_id,),
                    ).fetchall()
                }
                row = db.execute(
                    "SELECT COUNT(*) AS c FROM public_labels WHERE contributor_id = ?",
                    (contributor_id,),
                ).fetchone()
                your_labels = int(row["c"]) if row else 0
            totals = db.execute(
                "SELECT COUNT(*) AS n, COUNT(DISTINCT contributor_id) AS u FROM public_labels"
            ).fetchone()
            total_labels = int(totals["n"]) if totals else 0
            contributors = int(totals["u"]) if totals else 0
        finally:
            if started_tx and db.in_transaction:
                db.execute("COMMIT")
        return per_photo, seen, total_labels, contributors, your_labels

    def _build_stats(
        self,
        items: list[dict[str, object]],
        per_photo: dict[str, int],
        total_labels: int,
        contributors: int,
        your_labels: int,
    ) -> dict[str, int]:
        valid_ids = {str(item["id"]) for item in items}
        return {
            "total_photos": len(items),
            "labelled_photos": sum(1 for pid in per_photo if pid in valid_ids),
            "total_labels": total_labels,
            "contributors": contributors,
            "your_labels": your_labels,
        }

    def queue_snapshot(
        self, *, contributor_id: str | None = None, limit: int = 200
    ) -> tuple[list[dict[str, object]], dict[str, int]]:
        """Read photos and community stats from a single consistent SQLite snapshot."""
        items = self._load_manifest_photos()
        with closing(self._connect()) as db:
            per_photo, seen, total_labels, contributors, your_labels = self._counts_on(
                db, contributor_id
            )
        enriched: list[tuple[int, dict[str, object]]] = []
        for order_idx, item in enumerate(items):
            pid = str(item["id"])
            public_item = {k: v for k, v in item.items() if k != "image_file"}
            public_item["label_count"] = per_photo.get(pid, 0)
            public_item["already_labelled_by_you"] = pid in seen
            enriched.append((order_idx, public_item))
        enriched.sort(
            key=lambda pair: (
                bool(pair[1]["already_labelled_by_you"]),
                int(pair[1]["label_count"]),  # type: ignore[arg-type]
                pair[0],
            )
        )
        photos_out = [pair[1] for pair in enriched[: max(1, min(limit, 500))]]
        stats_out = self._build_stats(items, per_photo, total_labels, contributors, your_labels)
        return photos_out, stats_out

    def photos(
        self, *, contributor_id: str | None = None, limit: int = 200
    ) -> list[dict[str, object]]:
        photos_out, _ = self.queue_snapshot(contributor_id=contributor_id, limit=limit)
        return photos_out

    def photo_record(self, photo_id: str) -> dict[str, object] | None:
        for item in self._load_manifest_photos():
            if item["id"] == photo_id:
                return item
        return None

    def image_path(self, photo_id: str) -> Path | None:
        rec = self.photo_record(photo_id)
        if rec is None:
            return None
        images_root = (self.queue_dir / "images").resolve()
        candidate = (self.queue_dir / str(rec["image_file"])).resolve()
        if not candidate.is_relative_to(images_root) or not candidate.is_file():
            return None
        return candidate

    def video_path(self) -> Path | None:
        media_root = (self.root / "media").resolve()
        candidate = (media_root / "explainer.mp4").resolve()
        if not candidate.is_relative_to(media_root) or not candidate.is_file():
            return None
        return candidate

    def stats(self, contributor_id: str | None = None) -> dict[str, int]:
        items = self._load_manifest_photos()
        with closing(self._connect()) as db:
            per_photo, _, total_labels, contributors, your_labels = self._counts_on(
                db, contributor_id
            )
        return self._build_stats(items, per_photo, total_labels, contributors, your_labels)

    def _match_existing_submission(
        self,
        db: sqlite3.Connection,
        label: PublicLabelIn,
        box_json: str | None,
    ) -> int | None:
        if label.client_submission_id is None:
            return None
        row = db.execute(
            "SELECT id, photo_id, contributor_id, contributor_name, verdict, "
            "species, other_species, box_json, note "
            "FROM public_labels WHERE client_submission_id = ?",
            (label.client_submission_id,),
        ).fetchone()
        if row is None:
            return None
        stored = (
            row["photo_id"],
            row["contributor_id"],
            row["contributor_name"],
            row["verdict"],
            row["species"],
            row["other_species"],
            row["box_json"],
            row["note"],
        )
        incoming = (
            label.photo_id,
            label.contributor_id,
            label.contributor_name,
            label.verdict,
            label.species,
            label.other_species,
            box_json,
            label.note,
        )
        if stored != incoming:
            raise ValueError("Submission ID already used for a different label")
        return int(row["id"])

    def record(self, label: PublicLabelIn) -> dict[str, object]:
        items = self._load_manifest_photos()
        box_json = json.dumps(list(label.box)) if label.box is not None else None
        created = datetime.now(UTC).isoformat()
        with closing(self._connect()) as db:
            existing_id = self._match_existing_submission(db, label, box_json)
            if existing_id is not None:
                per_photo, _, total_labels, contributors, your_labels = self._counts_on(
                    db, label.contributor_id
                )
                stats_out = self._build_stats(
                    items, per_photo, total_labels, contributors, your_labels
                )
                return {"saved": True, "id": existing_id, "stats": stats_out}
            rec = next((item for item in items if item["id"] == label.photo_id), None)
            if rec is None:
                raise KeyError("Photo not found")
            if label.box is not None:
                width = int(rec["width"])  # type: ignore[arg-type]
                height = int(rec["height"])  # type: ignore[arg-type]
                if label.box[2] > width or label.box[3] > height:
                    raise ValueError("Box extends beyond photo boundaries")
            row_id = self._insert_idempotent(db, label, box_json, created)
            per_photo, _, total_labels, contributors, your_labels = self._counts_on(
                db, label.contributor_id
            )
        stats_out = self._build_stats(items, per_photo, total_labels, contributors, your_labels)
        return {"saved": True, "id": row_id, "stats": stats_out}

    def _insert_idempotent(
        self,
        db: sqlite3.Connection,
        label: PublicLabelIn,
        box_json: str | None,
        created: str,
    ) -> int:
        try:
            with db:
                cur = db.execute(
                    "INSERT INTO public_labels("
                    "photo_id, contributor_id, contributor_name, verdict, species, "
                    "other_species, box_json, note, client_submission_id, created_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        label.photo_id,
                        label.contributor_id,
                        label.contributor_name,
                        label.verdict,
                        label.species,
                        label.other_species,
                        box_json,
                        label.note,
                        label.client_submission_id,
                        created,
                    ),
                )
                return int(cur.lastrowid or 0)
        except sqlite3.IntegrityError:
            matched = self._match_existing_submission(db, label, box_json)
            if matched is not None:
                return matched
            raise

    def export_labels(self) -> list[dict[str, object]]:
        """Export all community labels for downstream dataset curation and CVAT import."""
        with closing(self._connect()) as db:
            rows = db.execute("SELECT * FROM public_labels ORDER BY id").fetchall()
        out: list[dict[str, object]] = []
        for r in rows:
            item = dict(r)
            item["box"] = json.loads(item.pop("box_json")) if item["box_json"] else None
            out.append(item)
        return out
