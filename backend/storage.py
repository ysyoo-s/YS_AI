"""Local SQLite persistence and file export helpers for the Voice AI Assistant."""

from __future__ import annotations

from contextlib import contextmanager
import csv
import json
import re
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator

# MIGRATIONS[i] moves the schema from user_version i to i + 1. Append only, never edit a shipped step.
MIGRATIONS: tuple[str, ...] = (
    # v1: judgment history and settings (the schema shipped before versioning)
    """
    CREATE TABLE IF NOT EXISTS judgments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        timestamp TEXT NOT NULL,
        engine TEXT NOT NULL,
        transcript TEXT NOT NULL,
        intent TEXT NOT NULL,
        urgency TEXT NOT NULL,
        confidence REAL NOT NULL,
        summary TEXT NOT NULL,
        payload_json TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS settings (
        key TEXT PRIMARY KEY,
        value_json TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    """,
    # v2: HUD theme / widget layout profiles
    """
    CREATE TABLE IF NOT EXISTS hud_profiles (
        name TEXT PRIMARY KEY,
        config_json TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    """,
)
SCHEMA_VERSION = len(MIGRATIONS)


class LocalStorage:
    def __init__(self, base_dir: Path | str):
        self.base_dir = Path(base_dir)
        self.data_dir = self.base_dir / "data"
        self.notes_dir = self.data_dir / "notes"
        self.logs_dir = self.data_dir / "logs"
        self.calendar_dir = self.data_dir / "calendar"
        self.db_path = self.data_dir / "assistant.db"

        for directory in (self.data_dir, self.notes_dir, self.logs_dir, self.calendar_dir):
            directory.mkdir(parents=True, exist_ok=True)

        self._init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            self._run_migrations(conn)

    @staticmethod
    def _run_migrations(conn: sqlite3.Connection) -> None:
        """Bring the schema up to SCHEMA_VERSION using PRAGMA user_version.

        Every step only creates what is missing, so a v0 file that already holds the
        v1 tables (any pre-versioning assistant.db) keeps all of its rows.
        """
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        for target, step in enumerate(MIGRATIONS, start=1):
            if version < target:
                conn.executescript(step)
                conn.execute(f"PRAGMA user_version = {target}")
        conn.commit()

    def get_hud_profile(self, name: str = "default") -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT config_json FROM hud_profiles WHERE name = ?", (name,)).fetchone()
        if row is None:
            return None
        try:
            return json.loads(row["config_json"])
        except json.JSONDecodeError:
            return None

    def save_hud_profile(self, config: dict[str, Any], name: str = "default") -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO hud_profiles (name, config_json, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    config_json = excluded.config_json,
                    updated_at = excluded.updated_at
                """,
                (name, json.dumps(config, ensure_ascii=False), datetime.now().isoformat()),
            )

    def get_setting(self, key: str, default: Any = None) -> Any:
        """Return a JSON-decoded setting value, or ``default`` when missing or unreadable."""
        with self._connect() as conn:
            row = conn.execute("SELECT value_json FROM settings WHERE key = ?", (key,)).fetchone()
        if row is None:
            return default
        try:
            return json.loads(row["value_json"])
        except json.JSONDecodeError:
            return default

    def set_setting(self, key: str, value: Any) -> None:
        """Insert or replace a JSON-encodable setting value."""
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO settings (key, value_json, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value_json = excluded.value_json,
                    updated_at = excluded.updated_at
                """,
                (key, json.dumps(value, ensure_ascii=False), datetime.now().isoformat()),
            )
            conn.commit()

    def save_judgment(self, result: dict[str, Any]) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO judgments (
                    timestamp, engine, transcript, intent, urgency, confidence, summary, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    result.get("timestamp", datetime.now().isoformat()),
                    result.get("engine", "local"),
                    result.get("transcript", ""),
                    result.get("intent", "question"),
                    result.get("urgency", "normal"),
                    float(result.get("confidence", 0.85)),
                    result.get("summary", ""),
                    json.dumps(result, ensure_ascii=False),
                ),
            )
            conn.commit()
            return int(cur.lastrowid)

    def list_history(self, limit: int = 30) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT payload_json FROM judgments ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        items: list[dict[str, Any]] = []
        for row in rows:
            try:
                items.append(json.loads(row["payload_json"]))
            except json.JSONDecodeError:
                continue
        return items

    def get_recent_context(self, limit: int = 4) -> list[dict[str, Any]]:
        """Last ``limit`` judgments as conversation context, ordered oldest -> newest.

        Built from the judgments table, so clear_history() also clears the context.
        """
        limit = max(0, int(limit))
        if limit == 0:
            return []
        items = self.list_history(limit=limit)
        items.reverse()
        return [
            {
                "transcript": item.get("transcript", ""),
                "intent": item.get("intent", ""),
                "summary": item.get("summary", ""),
                "reply_text": item.get("reply_text", ""),
                "actions": item.get("actions", []) if isinstance(item.get("actions"), list) else [],
            }
            for item in items
        ]

    def search_history(
        self,
        keyword: str = "",
        period: str = "all",
        limit: int = 10,
        today: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Newest-first judgment history filtered by optional keyword and period."""
        if period not in ("today", "week", "month", "all"):
            raise ValueError("조회 기간은 today, week, month, all 중 하나여야 합니다.")
        needle = (keyword or "").strip().lower()
        cap = max(1, min(int(limit or 10), 50))
        ref = today or datetime.now()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT timestamp, payload_json FROM judgments ORDER BY id DESC"
            ).fetchall()
        results: list[dict[str, Any]] = []
        for row in rows:
            if not self._period_matches(row["timestamp"] or "", period, ref):
                continue
            try:
                item = json.loads(row["payload_json"])
            except json.JSONDecodeError:
                continue
            if item.get("intent") == "query_history":
                continue
            if needle:
                haystack = " ".join(
                    str(item.get(k) or "") for k in ("transcript", "summary", "reply_text", "intent")
                ).lower()
                if needle not in haystack:
                    continue
            results.append(item)
            if len(results) >= cap:
                break
        return results

    def clear_history(self) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM judgments")
            conn.commit()

    @staticmethod
    def _safe_slug(text: str, fallback: str) -> str:
        cleaned = re.sub(r"[^\w가-힣-]+", "_", (text or "").strip()).strip("_")
        return (cleaned[:40] or fallback)

    def save_markdown_note(self, title: str, content: str, created_at: str | None = None) -> Path:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        slug = self._safe_slug(title, "voice_note")
        path = self.notes_dir / f"{stamp}_{slug}.md"
        created = created_at or datetime.now().strftime("%Y.%m.%d %H:%M")
        body = f"# {title or '음성 메모'}\n\n- 작성 시각: {created}\n\n## 원문 발화\n\n{content}\n"
        path.write_text(body, encoding="utf-8")
        return path

    def append_expense_csv(self, date_str: str, category: str, amount: int | float, memo: str) -> Path:
        path = self.logs_dir / "expenses.csv"
        exists = path.exists()
        with path.open("a", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            if not exists:
                writer.writerow(["날짜", "분류", "금액", "내용"])
            writer.writerow([date_str, category, amount, memo])
        return path

    # ------------------------------------------------------------------
    # Local history queries ("오늘 지출 얼마야?", "최근 메모 보여줘")
    # ------------------------------------------------------------------

    @staticmethod
    def _period_matches(day_text: str, period: str, today: datetime) -> bool:
        if period == "all":
            return True
        try:
            day = datetime.fromisoformat((day_text or "").strip()[:10]).date()
        except ValueError:
            return False
        ref = today.date()
        if period == "today":
            return day == ref
        if period == "week":  # Monday .. today
            return (ref - timedelta(days=ref.weekday())) <= day <= ref
        if period == "month":
            return (day.year, day.month) == (ref.year, ref.month)
        raise ValueError("조회 기간은 today, week, month, all 중 하나여야 합니다.")

    def summarize_expenses(self, period: str = "today", today: datetime | None = None) -> dict[str, Any]:
        """Total / count / per-category sums from data/logs/expenses.csv.

        A missing or empty file is not an error: it simply sums to 0원 (0건).
        """
        if period not in ("today", "week", "month", "all"):
            raise ValueError("조회 기간은 today, week, month, all 중 하나여야 합니다.")
        ref = today or datetime.now()
        path = self.logs_dir / "expenses.csv"
        total = 0
        count = 0
        by_category: dict[str, int] = {}
        if path.exists():
            with path.open("r", encoding="utf-8-sig", newline="") as f:
                reader = csv.reader(f)
                for row in reader:
                    if len(row) < 3 or row[0] == "날짜":
                        continue
                    if not self._period_matches(row[0], period, ref):
                        continue
                    try:
                        amount = int(round(float(str(row[2]).replace(",", "").strip() or 0)))
                    except ValueError:
                        continue
                    category = (row[1] or "일반").strip() or "일반"
                    total += amount
                    count += 1
                    by_category[category] = by_category.get(category, 0) + amount
        return {"period": period, "total": total, "count": count, "byCategory": by_category}

    def search_notes(self, keyword: str = "", limit: int = 5) -> list[dict[str, Any]]:
        """Newest-first markdown notes whose title/body contains ``keyword`` (all when empty)."""
        needle = (keyword or "").strip().lower()
        limit = max(1, min(int(limit or 5), 50))
        results: list[dict[str, Any]] = []
        for path in sorted(self.notes_dir.glob("*.md"), key=lambda p: p.name, reverse=True):
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            first = text.splitlines()[0] if text else ""
            title = first.lstrip("#").strip() or path.stem
            if needle and needle not in text.lower() and needle not in path.name.lower():
                continue
            body = text.split("## 원문 발화", 1)[-1].strip()
            results.append(
                {
                    "title": title,
                    "name": path.name,
                    "path": str(path),
                    "snippet": re.sub(r"\s+", " ", body)[:80],
                }
            )
            if len(results) >= limit:
                break
        return results

    def save_ics_event(self, title: str, iso_local: str | None, description: str) -> Path:
        try:
            start = datetime.fromisoformat(iso_local) if iso_local else datetime.now() + timedelta(hours=1)
        except ValueError:
            start = datetime.now() + timedelta(hours=1)
        end = start + timedelta(hours=1)

        fmt = "%Y%m%dT%H%M%S"
        stamp = datetime.now().strftime(fmt)
        slug = self._safe_slug(title, "event")
        path = self.calendar_dir / f"{stamp}_{slug}.ics"

        ics = "\r\n".join(
            [
                "BEGIN:VCALENDAR",
                "VERSION:2.0",
                "PRODID:-//Voice AI Assistant//Local App//KO",
                "BEGIN:VEVENT",
                f"UID:{stamp}@voice-ai-assistant.local",
                f"DTSTAMP:{stamp}",
                f"DTSTART:{start.strftime(fmt)}",
                f"DTEND:{end.strftime(fmt)}",
                f"SUMMARY:{title or '새 일정'}",
                f"DESCRIPTION:{(description or '').replace(chr(10), ' ')}",
                "END:VEVENT",
                "END:VCALENDAR",
                "",
            ]
        )
        path.write_text(ics, encoding="utf-8")
        return path
