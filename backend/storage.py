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
            conn.execute(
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
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.commit()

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
