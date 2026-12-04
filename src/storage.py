"""SQLite state persistence, briefing history, and diff detection for Moodle Daily Briefing."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any


@dataclass
class MoodleCourse:
    course_id: str
    name: str
    url: str
    short_name: str = ""
    category: str = ""


@dataclass
class MoodleTask:
    task_key: str
    course_id: str
    course_name: str
    title: str
    activity_type: str  # assign, quiz, workshop, event, etc.
    due_at: str | None  # ISO-8601 string or None
    due_label: str  # Human-readable date/time string
    status: str  # "Offen", "Abgegeben", "Überfällig", "Entwurf (nicht abgegeben)", "Unbekannt"
    url: str = ""
    description: str = ""
    source: str = "timeline"  # timeline | calendar | course_page


@dataclass
class MoodleAnnouncement:
    announcement_key: str
    course_id: str
    course_name: str
    forum_name: str
    title: str
    author: str
    published_at: str | None  # ISO-8601 string or None
    published_label: str
    url: str = ""
    snippet: str = ""


@dataclass
class MoodleMaterial:
    material_key: str
    course_id: str
    course_name: str
    section_name: str
    title: str
    resource_type: str  # Datei/Skript, Link, Ordner, Textseite, ...
    url: str = ""


@dataclass
class MoodleSnapshot:
    scraped_at: str
    courses: list[MoodleCourse] = field(default_factory=list)
    tasks: list[MoodleTask] = field(default_factory=list)
    announcements: list[MoodleAnnouncement] = field(default_factory=list)
    materials: list[MoodleMaterial] = field(default_factory=list)


@dataclass
class MoodleDiff:
    is_first_run: bool
    previous_run_at: str | None
    new_courses: list[MoodleCourse] = field(default_factory=list)
    new_tasks: list[MoodleTask] = field(default_factory=list)
    updated_tasks: list[dict[str, Any]] = field(default_factory=list)
    new_announcements: list[MoodleAnnouncement] = field(default_factory=list)
    recent_announcements: list[MoodleAnnouncement] = field(default_factory=list)
    new_materials: list[MoodleMaterial] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "is_first_run": self.is_first_run,
            "previous_run_at": self.previous_run_at,
            "new_courses": [asdict(c) for c in self.new_courses],
            "new_tasks": [asdict(t) for t in self.new_tasks],
            "updated_tasks": self.updated_tasks,
            "new_announcements": [asdict(a) for a in self.new_announcements],
            "recent_announcements": [asdict(a) for a in self.recent_announcements],
            "new_materials": [asdict(m) for m in self.new_materials],
        }


def _fingerprint(*parts: str | None) -> str:
    joined = "|".join((p or "").strip() for p in parts)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:16]


class StateStore:
    """Manages local SQLite state, briefing history, and dashboard queries."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ran_at TEXT NOT NULL,
                    status TEXT NOT NULL,
                    courses_count INTEGER NOT NULL DEFAULT 0,
                    tasks_count INTEGER NOT NULL DEFAULT 0,
                    announcements_count INTEGER NOT NULL DEFAULT 0,
                    materials_count INTEGER NOT NULL DEFAULT 0,
                    notes TEXT DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS courses (
                    course_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    url TEXT NOT NULL,
                    short_name TEXT DEFAULT '',
                    category TEXT DEFAULT '',
                    first_seen TEXT NOT NULL,
                    last_seen TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS items (
                    item_key TEXT PRIMARY KEY,
                    item_type TEXT NOT NULL,
                    course_id TEXT NOT NULL,
                    course_name TEXT NOT NULL,
                    title TEXT NOT NULL,
                    url TEXT NOT NULL,
                    due_at TEXT,
                    status TEXT,
                    published_at TEXT,
                    meta_json TEXT DEFAULT '{}',
                    fingerprint TEXT NOT NULL,
                    first_seen TEXT NOT NULL,
                    last_seen TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS briefings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    markdown_body TEXT NOT NULL,
                    html_body TEXT NOT NULL,
                    stats_json TEXT NOT NULL DEFAULT '{}',
                    email_sent INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS analyzed_sources (
                    source_key TEXT PRIMARY KEY,
                    course_id TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    doc_type TEXT DEFAULT '',
                    title TEXT DEFAULT '',
                    url TEXT DEFAULT '',
                    analyzed_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS course_events (
                    event_key TEXT PRIMARY KEY,
                    course_id TEXT NOT NULL,
                    course_name TEXT NOT NULL,
                    title TEXT NOT NULL,
                    category TEXT NOT NULL,
                    date_iso TEXT,
                    date_label TEXT NOT NULL,
                    time_label TEXT DEFAULT '',
                    location TEXT DEFAULT '',
                    what_i_need TEXT DEFAULT '',
                    description TEXT DEFAULT '',
                    source_name TEXT DEFAULT '',
                    source_url TEXT DEFAULT '',
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS kv_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_items_type ON items(item_type);
                CREATE INDEX IF NOT EXISTS idx_briefings_created ON briefings(created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_events_date ON course_events(date_iso ASC);
                CREATE INDEX IF NOT EXISTS idx_events_course ON course_events(course_id);
                """
            )
            # Lightweight migrations if DB was created before meta_json / short_name columns existed
            item_cols = {
                row["name"] for row in conn.execute("PRAGMA table_info(items)").fetchall()
            }
            if "meta_json" not in item_cols:
                conn.execute("ALTER TABLE items ADD COLUMN meta_json TEXT DEFAULT '{}'")

            course_cols = {
                row["name"] for row in conn.execute("PRAGMA table_info(courses)").fetchall()
            }
            if "short_name" not in course_cols:
                conn.execute("ALTER TABLE courses ADD COLUMN short_name TEXT DEFAULT ''")
            if "category" not in course_cols:
                conn.execute("ALTER TABLE courses ADD COLUMN category TEXT DEFAULT ''")

    def get_last_successful_run(self) -> str | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT ran_at FROM runs WHERE status = 'ok' ORDER BY id DESC LIMIT 1"
            ).fetchone()
            return str(row["ran_at"]) if row else None

    def compute_diff(
        self,
        snapshot: MoodleSnapshot,
        now: datetime,
        lookback_hours: int = 48,
    ) -> MoodleDiff:
        """Compare the freshly scraped snapshot against previously stored state."""
        previous_run_at = self.get_last_successful_run()
        is_first_run = previous_run_at is None
        cutoff = now - timedelta(hours=lookback_hours)

        with self._connect() as conn:
            known_courses = {
                row["course_id"]
                for row in conn.execute("SELECT course_id FROM courses").fetchall()
            }
            known_items = {
                row["item_key"]: dict(row)
                for row in conn.execute(
                    "SELECT item_key, item_type, due_at, status, fingerprint FROM items"
                ).fetchall()
            }

        new_courses = [c for c in snapshot.courses if c.course_id not in known_courses]

        new_tasks: list[MoodleTask] = []
        updated_tasks: list[dict[str, Any]] = []
        for task in snapshot.tasks:
            fp = _fingerprint(task.title, task.due_at, task.due_label, task.status)
            existing = known_items.get(task.task_key)
            if existing is None:
                new_tasks.append(task)
            elif existing["fingerprint"] != fp:
                changes: list[str] = []
                if existing["due_at"] != task.due_at:
                    changes.append(
                        f"Fälligkeit geändert: {existing['due_at'] or 'unbekannt'} -> {task.due_at or task.due_label}"
                    )
                if existing["status"] != task.status:
                    changes.append(
                        f"Status geändert: {existing['status'] or 'unbekannt'} -> {task.status}"
                    )
                if changes:
                    updated_tasks.append({"task": asdict(task), "changes": changes})

        new_announcements: list[MoodleAnnouncement] = []
        recent_announcements: list[MoodleAnnouncement] = []
        for ann in snapshot.announcements:
            is_new = ann.announcement_key not in known_items
            if is_new:
                new_announcements.append(ann)

            is_recent = False
            if ann.published_at:
                try:
                    pub_dt = datetime.fromisoformat(ann.published_at)
                    if pub_dt.tzinfo is None and now.tzinfo is not None:
                        pub_dt = pub_dt.replace(tzinfo=now.tzinfo)
                    if pub_dt >= cutoff:
                        is_recent = True
                except ValueError:
                    is_recent = False

            if is_recent or (is_new and not is_first_run):
                recent_announcements.append(ann)

        new_materials = [
            mat for mat in snapshot.materials if mat.material_key not in known_items
        ]

        return MoodleDiff(
            is_first_run=is_first_run,
            previous_run_at=previous_run_at,
            new_courses=new_courses,
            new_tasks=new_tasks,
            updated_tasks=updated_tasks,
            new_announcements=new_announcements,
            recent_announcements=recent_announcements,
            new_materials=new_materials,
        )

    def save_snapshot(self, snapshot: MoodleSnapshot, status: str = "ok", notes: str = "") -> None:
        """Persist the latest Moodle snapshot to SQLite."""
        ts = snapshot.scraped_at
        with self._connect() as conn:
            for course in snapshot.courses:
                conn.execute(
                    """
                    INSERT INTO courses (course_id, name, url, short_name, category, first_seen, last_seen)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(course_id) DO UPDATE SET
                        name = excluded.name,
                        url = excluded.url,
                        short_name = excluded.short_name,
                        category = excluded.category,
                        last_seen = excluded.last_seen
                    """,
                    (course.course_id, course.name, course.url, course.short_name, course.category, ts, ts),
                )

            existing_task_meta = {
                row["item_key"]: self._parse_meta(row["meta_json"])
                for row in conn.execute(
                    "SELECT item_key, meta_json FROM items WHERE item_type = 'task'"
                ).fetchall()
            }

            for task in snapshot.tasks:
                fp = _fingerprint(task.title, task.due_at, task.due_label, task.status)
                prev_meta = existing_task_meta.get(task.task_key, {})
                meta_obj: dict[str, Any] = {
                    "activity_type": task.activity_type,
                    "due_label": task.due_label,
                    "description": task.description or prev_meta.get("description", ""),
                    "source": task.source,
                }
                # Keep cached AI summary unless the task instructions changed meaningfully
                if prev_meta.get("ai_summary") and (
                    not task.description or task.description == prev_meta.get("description")
                ):
                    meta_obj["ai_summary"] = prev_meta["ai_summary"]
                meta = json.dumps(meta_obj, ensure_ascii=False)
                conn.execute(
                    """
                    INSERT INTO items (
                        item_key, item_type, course_id, course_name, title, url,
                        due_at, status, published_at, meta_json, fingerprint, first_seen, last_seen
                    )
                    VALUES (?, 'task', ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?)
                    ON CONFLICT(item_key) DO UPDATE SET
                        course_name = excluded.course_name,
                        title = excluded.title,
                        url = excluded.url,
                        due_at = excluded.due_at,
                        status = excluded.status,
                        meta_json = excluded.meta_json,
                        fingerprint = excluded.fingerprint,
                        last_seen = excluded.last_seen
                    """,
                    (
                        task.task_key,
                        task.course_id,
                        task.course_name,
                        task.title,
                        task.url,
                        task.due_at,
                        task.status,
                        meta,
                        fp,
                        ts,
                        ts,
                    ),
                )

            for ann in snapshot.announcements:
                fp = _fingerprint(ann.title, ann.published_at, ann.author)
                meta = json.dumps(
                    {
                        "forum_name": ann.forum_name,
                        "author": ann.author,
                        "published_label": ann.published_label,
                        "snippet": ann.snippet,
                    },
                    ensure_ascii=False,
                )
                conn.execute(
                    """
                    INSERT INTO items (
                        item_key, item_type, course_id, course_name, title, url,
                        due_at, status, published_at, meta_json, fingerprint, first_seen, last_seen
                    )
                    VALUES (?, 'announcement', ?, ?, ?, ?, NULL, NULL, ?, ?, ?, ?, ?)
                    ON CONFLICT(item_key) DO UPDATE SET
                        course_name = excluded.course_name,
                        title = excluded.title,
                        url = excluded.url,
                        published_at = excluded.published_at,
                        meta_json = excluded.meta_json,
                        fingerprint = excluded.fingerprint,
                        last_seen = excluded.last_seen
                    """,
                    (
                        ann.announcement_key,
                        ann.course_id,
                        ann.course_name,
                        ann.title,
                        ann.url,
                        ann.published_at,
                        meta,
                        fp,
                        ts,
                        ts,
                    ),
                )

            for mat in snapshot.materials:
                fp = _fingerprint(mat.title, mat.section_name, mat.resource_type)
                meta = json.dumps(
                    {
                        "section_name": mat.section_name,
                        "resource_type": mat.resource_type,
                    },
                    ensure_ascii=False,
                )
                conn.execute(
                    """
                    INSERT INTO items (
                        item_key, item_type, course_id, course_name, title, url,
                        due_at, status, published_at, meta_json, fingerprint, first_seen, last_seen
                    )
                    VALUES (?, 'material', ?, ?, ?, ?, NULL, NULL, NULL, ?, ?, ?, ?)
                    ON CONFLICT(item_key) DO UPDATE SET
                        course_name = excluded.course_name,
                        title = excluded.title,
                        url = excluded.url,
                        meta_json = excluded.meta_json,
                        fingerprint = excluded.fingerprint,
                        last_seen = excluded.last_seen
                    """,
                    (
                        mat.material_key,
                        mat.course_id,
                        mat.course_name,
                        mat.title,
                        mat.url,
                        meta,
                        fp,
                        ts,
                        ts,
                    ),
                )

            conn.execute(
                """
                INSERT INTO runs (
                    ran_at, status, courses_count, tasks_count,
                    announcements_count, materials_count, notes
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ts,
                    status,
                    len(snapshot.courses),
                    len(snapshot.tasks),
                    len(snapshot.announcements),
                    len(snapshot.materials),
                    notes,
                ),
            )

    def save_briefing(
        self,
        created_at: str,
        subject: str,
        markdown_body: str,
        html_body: str,
        stats: dict[str, Any],
        email_sent: bool = False,
    ) -> int:
        """Persist a generated briefing for the web dashboard and history viewer."""
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO briefings (created_at, subject, markdown_body, html_body, stats_json, email_sent)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    created_at,
                    subject,
                    markdown_body,
                    html_body,
                    json.dumps(stats, ensure_ascii=False),
                    1 if email_sent else 0,
                ),
            )
            return int(cur.lastrowid)

    def get_latest_briefing(self) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM briefings ORDER BY id DESC LIMIT 1"
            ).fetchone()
            return self._row_to_briefing(row) if row else None

    def get_briefing(self, briefing_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM briefings WHERE id = ?", (briefing_id,)
            ).fetchone()
            return self._row_to_briefing(row) if row else None

    def list_briefings(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, created_at, subject, stats_json, email_sent
                FROM briefings ORDER BY id DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
            results: list[dict[str, Any]] = []
            for row in rows:
                try:
                    stats = json.loads(row["stats_json"] or "{}")
                except json.JSONDecodeError:
                    stats = {}
                results.append(
                    {
                        "id": row["id"],
                        "created_at": row["created_at"],
                        "subject": row["subject"],
                        "stats": stats,
                        "email_sent": bool(row["email_sent"]),
                    }
                )
            return results

    def _row_to_briefing(self, row: sqlite3.Row) -> dict[str, Any]:
        try:
            stats = json.loads(row["stats_json"] or "{}")
        except json.JSONDecodeError:
            stats = {}
        return {
            "id": row["id"],
            "created_at": row["created_at"],
            "subject": row["subject"],
            "markdown_body": row["markdown_body"],
            "html_body": row["html_body"],
            "stats": stats,
            "email_sent": bool(row["email_sent"]),
        }

    def record_failed_run(self, ran_at: str, status: str, notes: str) -> None:
        """Log a failed or session-expired run without overwriting known items."""
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO runs (ran_at, status, notes) VALUES (?, ?, ?)",
                (ran_at, status, notes[:500]),
            )

    def get_dashboard_data(self) -> dict[str, Any]:
        """Return all stored courses, tasks, announcements, materials, runs, and latest briefing."""
        with self._connect() as conn:
            last_ok = conn.execute(
                "SELECT ran_at FROM runs WHERE status = 'ok' ORDER BY id DESC LIMIT 1"
            ).fetchone()
            last_ok_ts = str(last_ok["ran_at"]) if last_ok else None

            courses = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT course_id, name, url, short_name, category, first_seen, last_seen
                    FROM courses
                    WHERE (? IS NULL OR last_seen = ?)
                    ORDER BY name COLLATE NOCASE
                    """,
                    (last_ok_ts, last_ok_ts),
                ).fetchall()
            ]

            raw_tasks = conn.execute(
                """
                SELECT item_key, course_id, course_name, title, url, due_at, status, meta_json, first_seen, last_seen
                FROM items
                WHERE item_type = 'task' AND (? IS NULL OR last_seen = ?)
                ORDER BY COALESCE(due_at, '9999-12-31T23:59:59') ASC
                """,
                (last_ok_ts, last_ok_ts),
            ).fetchall()
            tasks: list[dict[str, Any]] = []
            for r in raw_tasks:
                meta = self._parse_meta(r["meta_json"])
                tasks.append(
                    {
                        "task_key": r["item_key"],
                        "course_id": r["course_id"],
                        "course_name": r["course_name"],
                        "title": r["title"],
                        "url": r["url"],
                        "due_at": r["due_at"],
                        "due_label": meta.get("due_label") or r["due_at"] or "Kein Datum",
                        "activity_type": meta.get("activity_type") or "Aufgabe",
                        "description": meta.get("description") or "",
                        "ai_summary": meta.get("ai_summary") or "",
                        "status": r["status"] or "Offen",
                        "is_new": bool(last_ok_ts and r["first_seen"] == last_ok_ts),
                    }
                )

            raw_anns = conn.execute(
                """
                SELECT item_key, course_id, course_name, title, url, published_at, meta_json, first_seen, last_seen
                FROM items
                WHERE item_type = 'announcement'
                ORDER BY COALESCE(published_at, first_seen) DESC
                LIMIT 30
                """
            ).fetchall()
            announcements: list[dict[str, Any]] = []
            for r in raw_anns:
                meta = self._parse_meta(r["meta_json"])
                announcements.append(
                    {
                        "announcement_key": r["item_key"],
                        "course_id": r["course_id"],
                        "course_name": r["course_name"],
                        "forum_name": meta.get("forum_name") or "Forum",
                        "title": r["title"],
                        "author": meta.get("author") or "",
                        "published_at": r["published_at"],
                        "published_label": meta.get("published_label") or r["published_at"] or "",
                        "snippet": meta.get("snippet") or "",
                        "url": r["url"],
                        "is_new": bool(last_ok_ts and r["first_seen"] == last_ok_ts),
                    }
                )

            raw_mats = conn.execute(
                """
                SELECT item_key, course_id, course_name, title, url, meta_json, first_seen, last_seen
                FROM items
                WHERE item_type = 'material' AND (? IS NULL OR last_seen = ?)
                ORDER BY first_seen DESC, course_name COLLATE NOCASE, title COLLATE NOCASE
                LIMIT 80
                """,
                (last_ok_ts, last_ok_ts),
            ).fetchall()
            materials: list[dict[str, Any]] = []
            for r in raw_mats:
                meta = self._parse_meta(r["meta_json"])
                materials.append(
                    {
                        "material_key": r["item_key"],
                        "course_id": r["course_id"],
                        "course_name": r["course_name"],
                        "section_name": meta.get("section_name") or "Allgemein",
                        "resource_type": meta.get("resource_type") or "Material",
                        "title": r["title"],
                        "url": r["url"],
                        "first_seen": r["first_seen"],
                        "is_new": bool(last_ok_ts and r["first_seen"] == last_ok_ts),
                    }
                )

            runs = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM runs ORDER BY id DESC LIMIT 15"
                ).fetchall()
            ]

        return {
            "last_successful_run": last_ok_ts,
            "courses": courses,
            "tasks": tasks,
            "announcements": announcements,
            "materials": materials,
            "events": self.get_events(),
            "events_meta": self.get_events_meta(),
            "runs": runs,
            "latest_briefing": self.get_latest_briefing(),
            "briefing_history": self.list_briefings(limit=15),
        }

    def get_analyzed_hashes(self, course_id: str | None = None) -> dict[str, str]:
        with self._connect() as conn:
            if course_id:
                rows = conn.execute(
                    "SELECT source_key, content_hash FROM analyzed_sources WHERE course_id = ?",
                    (course_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT source_key, content_hash FROM analyzed_sources"
                ).fetchall()
            return {str(r["source_key"]): str(r["content_hash"]) for r in rows}

    def set_kv(self, key: str, value: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO kv_state (key, value) VALUES (?, ?)",
                (key, value),
            )

    def get_kv(self, key: str) -> str | None:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM kv_state WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else None

    def replace_course_events(
        self,
        course_id: str,
        events: list[dict[str, Any]],
        sources: list[dict[str, Any]],
        updated_at: str,
    ) -> None:
        """Atomically update extracted events and analyzed document hashes for one course."""
        phonline_active = bool(self.get_kv("phonline_last_sync"))
        with self._connect() as conn:
            # Never delete PH-Online-verified exams during a Moodle course rescan
            conn.execute(
                "DELETE FROM course_events WHERE course_id = ? AND event_key NOT LIKE 'ev:ph:%'",
                (course_id,),
            )
            for ev in events:
                # If PH-Online is authoritative for exams, don't re-insert unverified Moodle exam slots
                if phonline_active and (ev.get("category") or "").strip().lower() in {"prüfung", "pruefung"}:
                    continue
                conn.execute(
                    """
                    INSERT OR REPLACE INTO course_events (
                        event_key, course_id, course_name, title, category,
                        date_iso, date_label, time_label, location,
                        what_i_need, description, source_name, source_url, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ev["event_key"],
                        course_id,
                        ev["course_name"],
                        ev["title"],
                        ev["category"],
                        ev.get("date_iso"),
                        ev["date_label"],
                        ev.get("time_label", ""),
                        ev.get("location", ""),
                        ev.get("what_i_need", ""),
                        ev.get("description", ""),
                        ev.get("source_name", ""),
                        ev.get("source_url", ""),
                        updated_at,
                    ),
                )
            for src in sources:
                conn.execute(
                    """
                    INSERT INTO analyzed_sources (
                        source_key, course_id, content_hash, doc_type, title, url, analyzed_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(source_key) DO UPDATE SET
                        content_hash = excluded.content_hash,
                        doc_type = excluded.doc_type,
                        title = excluded.title,
                        url = excluded.url,
                        analyzed_at = excluded.analyzed_at
                    """,
                    (
                        src["source_key"],
                        course_id,
                        src["content_hash"],
                        src.get("doc_type", ""),
                        src.get("title", ""),
                        src.get("url", ""),
                        updated_at,
                    ),
                )

    def sync_phonline_exams(
        self, registered_exams: list[dict[str, Any]], synced_at: str
    ) -> int:
        """Replace all exam entries with ONLY the exams actively registered in PH-Online."""
        with self._connect() as conn:
            # Preserve any useful Moodle study/material hints by matching course name
            moodle_hints: dict[str, str] = {}
            for row in conn.execute(
                "SELECT course_name, what_i_need FROM course_events WHERE LOWER(category) IN ('prüfung', 'pruefung') AND event_key NOT LIKE 'ev:ph:%'"
            ).fetchall():
                cname = (row["course_name"] or "").strip().lower()
                hint = (row["what_i_need"] or "").strip()
                if cname and hint and "keine besonderen" not in hint.lower():
                    moodle_hints[cname] = hint

            # Map course names to Moodle course_id where possible so course filter matches seamlessly
            course_map = {
                (r["name"] or "").strip().lower(): (str(r["course_id"]), str(r["name"]))
                for r in conn.execute("SELECT course_id, name FROM courses").fetchall()
            }

            # Remove ALL previous exam rows (both unverified Moodle exam dates and old PH-Online syncs)
            conn.execute(
                "DELETE FROM course_events WHERE LOWER(category) IN ('prüfung', 'pruefung') OR event_key LIKE 'ev:ph:%'"
            )

            for ex in registered_exams:
                cname_low = (ex.get("course_name") or "").strip().lower()
                matched_cid = "phonline"
                matched_cname = ex.get("course_name") or "Prüfung"
                for m_low, (cid, m_name) in course_map.items():
                    if cname_low and (cname_low in m_low or m_low in cname_low):
                        matched_cid = cid
                        matched_cname = m_name
                        break

                what_need = ex.get("what_i_need") or "✅ In PH-Online verbindlich angemeldet."
                extra_hint = moodle_hints.get(matched_cname.lower()) or moodle_hints.get(cname_low)
                if extra_hint and extra_hint not in what_need:
                    what_need = f"{what_need} · Moodle-Hinweis: {extra_hint}"

                conn.execute(
                    """
                    INSERT OR REPLACE INTO course_events (
                        event_key, course_id, course_name, title, category,
                        date_iso, date_label, time_label, location,
                        what_i_need, description, source_name, source_url, updated_at
                    )
                    VALUES (?, ?, ?, ?, 'Prüfung', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ex["event_key"],
                        matched_cid,
                        matched_cname,
                        ex["title"],
                        ex.get("date_iso"),
                        ex["date_label"],
                        ex.get("time_label", ""),
                        ex.get("location", ""),
                        what_need,
                        ex.get("description", ""),
                        ex.get("source_name", "PH-Online (Angemeldete Prüfung)"),
                        ex.get("source_url", "https://www.ph-online.ac.at/pph-augustinum/"),
                        synced_at,
                    ),
                )

            conn.execute(
                "INSERT OR REPLACE INTO kv_state (key, value) VALUES ('phonline_last_sync', ?)",
                (synced_at,),
            )
            conn.execute(
                "INSERT OR REPLACE INTO kv_state (key, value) VALUES ('phonline_exam_count', ?)",
                (str(len(registered_exams)),),
            )
        return len(registered_exams)

    def get_events(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT event_key, course_id, course_name, title, category,
                       date_iso, date_label, time_label, location,
                       what_i_need, description, source_name, source_url, updated_at
                FROM course_events
                WHERE LOWER(category) NOT IN ('einheit/lv', 'vorlesung', 'seminar', 'vu', 'vo')
                ORDER BY COALESCE(date_iso, '9999-12-31') ASC, course_name COLLATE NOCASE, title COLLATE NOCASE
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def get_events_meta(self) -> dict[str, Any]:
        with self._connect() as conn:
            src_row = conn.execute(
                "SELECT COUNT(*) AS cnt, MAX(analyzed_at) AS last_at FROM analyzed_sources"
            ).fetchone()
            ev_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM course_events WHERE LOWER(category) NOT IN ('einheit/lv', 'vorlesung', 'seminar', 'vu', 'vo')"
            ).fetchone()
            return {
                "analyzed_sources_count": int(src_row["cnt"] or 0) if src_row else 0,
                "last_deep_scan_at": str(src_row["last_at"]) if (src_row and src_row["last_at"]) else None,
                "total_events_count": int(ev_row["cnt"] or 0) if ev_row else 0,
                "phonline_last_sync": self.get_kv("phonline_last_sync"),
                "phonline_exam_count": int(self.get_kv("phonline_exam_count") or 0),
            }

    def get_task_by_key(self, task_key: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT item_key, course_id, course_name, title, url, due_at, status, meta_json
                FROM items
                WHERE item_key = ? AND item_type = 'task'
                """,
                (task_key,),
            ).fetchone()
            if not row:
                return None
            meta = self._parse_meta(row["meta_json"])
            return {
                "task_key": row["item_key"],
                "course_id": row["course_id"],
                "course_name": row["course_name"],
                "title": row["title"],
                "url": row["url"],
                "due_at": row["due_at"],
                "due_label": meta.get("due_label") or row["due_at"] or "Kein Datum",
                "activity_type": meta.get("activity_type") or "Aufgabe",
                "description": meta.get("description") or "",
                "ai_summary": meta.get("ai_summary") or "",
                "status": row["status"] or "Offen",
            }

    def update_task_summary(
        self,
        task_key: str,
        ai_summary: str,
        description: str | None = None,
        status: str | None = None,
    ) -> None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT meta_json, status FROM items WHERE item_key = ? AND item_type = 'task'",
                (task_key,),
            ).fetchone()
            if not row:
                return
            meta = self._parse_meta(row["meta_json"])
            meta["ai_summary"] = ai_summary
            if description is not None:
                meta["description"] = description
            new_status = status or row["status"]
            conn.execute(
                "UPDATE items SET meta_json = ?, status = ? WHERE item_key = ?",
                (json.dumps(meta, ensure_ascii=False), new_status, task_key),
            )

    @staticmethod
    def _parse_meta(raw: str | None) -> dict[str, Any]:
        if not raw:
            return {}
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except json.JSONDecodeError:
            return {}
