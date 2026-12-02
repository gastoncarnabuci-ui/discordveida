from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

logger = logging.getLogger(__name__)

DEFAULT_HISTORY_DB_PATH = "data/bot_history.db"
DEFAULT_HISTORY_SNAPSHOT_PATH = "data/bot_history_snapshot.json"
DEFAULT_DIARY_DIR = "data/diary"
DEFAULT_DIARY_TIMEZONE = "America/Los_Angeles"

_TEMP_IGNORE_DURATION = timedelta(minutes=15)
_EXTENDED_COOLDOWN_DURATION = timedelta(minutes=30)
_IGNORE_DIARY_THROTTLE_SECONDS = 120.0
_DEFAULT_MOOD = "sarcastic_calm"
_DEFAULT_ENERGY = 78
_DEFAULT_IRRITATION = 14

_DATE_FILE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.md$")
_DIARY_ENTRY_RE = re.compile(
    r"^- \[(\d{2}:\d{2}:\d{2})\] \*\*([a-z_]+)\*\* · mode=([^·\n]+?) · mood=([a-z_]+) \(E:(\d+)/I:(\d+)\)(?: · user=([^\n]*?))? — ([^\n]+)$"
)
_DIARY_RULE_RE = re.compile(
    r"^- user_id=([^\s·]+) · policy=([a-z_]+)(?: · until=([^\s·]+))?(?: · note=(.+))?$"
)


def _resolve_timezone(tz_name: str | None = None) -> timezone | ZoneInfo:
    target = (tz_name or os.getenv("BOT_DIARY_TZ", "") or DEFAULT_DIARY_TIMEZONE).strip()
    try:
        return ZoneInfo(target)
    except ZoneInfoNotFoundError:
        return timezone.utc


def _sanitize_inline(text: str, *, max_len: int = 240) -> str:
    collapsed = " ".join(str(text or "").split())
    if len(collapsed) <= max_len:
        return collapsed
    return collapsed[: max_len - 1].rstrip() + "…"


class HistoryStore:
    """Thread-safe local SQLite + Daily Diary Markdown + JSON snapshot memory store (zero external APIs)."""

    def __init__(
        self,
        *,
        db_path: str | Path | None = None,
        snapshot_path: str | Path | None = None,
        diary_dir: str | Path | None = None,
        tz_name: str | None = None,
        now_fn: Any = None,
    ) -> None:
        self.db_path = Path(
            db_path or os.getenv("BOT_HISTORY_DB", "") or DEFAULT_HISTORY_DB_PATH
        )
        self.snapshot_path = Path(
            snapshot_path
            or os.getenv("BOT_HISTORY_SNAPSHOT", "")
            or DEFAULT_HISTORY_SNAPSHOT_PATH
        )
        self.diary_dir = Path(
            diary_dir or os.getenv("BOT_DIARY_DIR", "") or DEFAULT_DIARY_DIR
        )
        self._tz = _resolve_timezone(tz_name)
        self._now_fn = now_fn
        self._lock = threading.RLock()
        self._last_ignore_diary_at: dict[str, float] = {}
        self._booted_dates: set[str] = set()

        self._init_storage()

    def _now(self) -> datetime:
        if callable(self._now_fn):
            current = self._now_fn()
            if current.tzinfo is None:
                return current.replace(tzinfo=self._tz)
            return current.astimezone(self._tz)
        return datetime.now(self._tz)

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=10.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_storage(self) -> None:
        with self._lock:
            self.diary_dir.mkdir(parents=True, exist_ok=True)
            with self._connect() as conn:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS users (
                        user_id TEXT PRIMARY KEY,
                        display_name TEXT NOT NULL,
                        text_count INTEGER NOT NULL DEFAULT 0,
                        voice_count INTEGER NOT NULL DEFAULT 0,
                        insult_count INTEGER NOT NULL DEFAULT 0,
                        reaction_count INTEGER NOT NULL DEFAULT 0,
                        ignored_count INTEGER NOT NULL DEFAULT 0,
                        last_channel TEXT NOT NULL DEFAULT '',
                        first_seen_at TEXT NOT NULL,
                        last_seen_at TEXT NOT NULL,
                        affinity_score INTEGER NOT NULL DEFAULT 0,
                        behavior_policy TEXT NOT NULL DEFAULT 'normal',
                        policy_until TEXT NOT NULL DEFAULT '',
                        behavior_note TEXT NOT NULL DEFAULT ''
                    );

                    CREATE TABLE IF NOT EXISTS conversations (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_id TEXT NOT NULL,
                        display_name TEXT NOT NULL DEFAULT '',
                        channel_id TEXT NOT NULL,
                        source TEXT NOT NULL,
                        response_mode TEXT NOT NULL DEFAULT 'normal',
                        user_input TEXT NOT NULL,
                        bot_reply TEXT NOT NULL,
                        mood_at_reply TEXT NOT NULL,
                        model_used TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS mood_events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        mood TEXT NOT NULL,
                        energy INTEGER NOT NULL,
                        irritation INTEGER NOT NULL,
                        trigger_reason TEXT NOT NULL,
                        related_user_id TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS diary_entries (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        diary_date TEXT NOT NULL,
                        entry_type TEXT NOT NULL,
                        user_id TEXT NOT NULL DEFAULT '',
                        display_name TEXT NOT NULL DEFAULT '',
                        response_mode TEXT NOT NULL DEFAULT '',
                        mood TEXT NOT NULL DEFAULT '',
                        energy INTEGER NOT NULL DEFAULT 78,
                        irritation INTEGER NOT NULL DEFAULT 14,
                        summary TEXT NOT NULL,
                        behavior_note TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL
                    );

                    CREATE INDEX IF NOT EXISTS idx_conversations_channel_user
                        ON conversations (channel_id, user_id, id DESC);
                    CREATE INDEX IF NOT EXISTS idx_diary_date
                        ON diary_entries (diary_date, id DESC);
                    """
                )

    def diary_file_path(self, date_str: str | None = None) -> Path:
        target = date_str or self._now().strftime("%Y-%m-%d")
        return self.diary_dir / f"{target}.md"

    def _parse_diary_file(self, file_path: Path) -> dict[str, Any]:
        if not file_path.exists():
            return {
                "exists": False,
                "date": file_path.stem,
                "mood": _DEFAULT_MOOD,
                "energy": _DEFAULT_ENERGY,
                "irritation": _DEFAULT_IRRITATION,
                "rules": [],
                "entries": [],
                "raw_markdown": "",
            }

        raw = file_path.read_text(encoding="utf-8")
        mood = _DEFAULT_MOOD
        energy = _DEFAULT_ENERGY
        irritation = _DEFAULT_IRRITATION
        rules: list[dict[str, str]] = []
        entries: list[dict[str, Any]] = []

        for line in raw.splitlines():
            stripped = line.strip()
            rule_match = _DIARY_RULE_RE.match(stripped)
            if rule_match:
                rules.append(
                    {
                        "user_id": rule_match.group(1),
                        "policy": rule_match.group(2),
                        "until": (rule_match.group(3) or "").strip(),
                        "note": (rule_match.group(4) or "").strip(),
                    }
                )
                continue

            entry_match = _DIARY_ENTRY_RE.match(stripped)
            if entry_match:
                time_str, entry_type, mode, m_name, m_energy, m_irr, user_part, summary = (
                    entry_match.groups()
                )
                energy = max(0, min(100, int(m_energy)))
                irritation = max(0, min(100, int(m_irr)))
                mood = m_name.strip()
                note = ""
                clean_summary = summary.strip()
                note_match = re.search(r"\s+\[nota:\s*(.+)\]$", clean_summary)
                if note_match:
                    note = note_match.group(1).strip()
                    clean_summary = clean_summary[: note_match.start()].strip()

                user_id = ""
                display_name = ""
                if user_part:
                    u_match = re.match(r"^(.*?)\s*\(([^)]+)\)$", user_part.strip())
                    if u_match:
                        display_name = u_match.group(1).strip()
                        user_id = u_match.group(2).strip()
                    else:
                        display_name = user_part.strip()

                entries.append(
                    {
                        "time": time_str,
                        "entry_type": entry_type,
                        "response_mode": mode.strip(),
                        "mood": mood,
                        "energy": energy,
                        "irritation": irritation,
                        "user_id": user_id,
                        "display_name": display_name,
                        "summary": clean_summary,
                        "behavior_note": note,
                    }
                )
                continue

            init_match = re.search(
                r"Estado inicial:\s*`([^`]+)`\s*\(Energía\s*(\d+)/100\s*·\s*Irritación\s*(\d+)/100\)",
                stripped,
            )
            if init_match and not entries:
                mood = init_match.group(1).strip()
                energy = max(0, min(100, int(init_match.group(2))))
                irritation = max(0, min(100, int(init_match.group(3))))

        return {
            "exists": True,
            "date": file_path.stem,
            "mood": mood,
            "energy": energy,
            "irritation": irritation,
            "rules": rules,
            "entries": entries,
            "raw_markdown": raw,
        }

    def _current_mood_locked(self, conn: sqlite3.Connection) -> dict[str, Any]:
        row = conn.execute(
            "SELECT mood, energy, irritation, trigger_reason, related_user_id, created_at "
            "FROM mood_events ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row is not None:
            return dict(row)
        return {
            "mood": _DEFAULT_MOOD,
            "energy": _DEFAULT_ENERGY,
            "irritation": _DEFAULT_IRRITATION,
            "trigger_reason": "Estado base de inicio",
            "related_user_id": "",
            "created_at": self._now().isoformat(),
        }

    def _append_diary_entry_locked(
        self,
        conn: sqlite3.Connection,
        *,
        now: datetime,
        entry_type: str,
        response_mode: str,
        mood: str,
        energy: int,
        irritation: int,
        summary: str,
        user_id: str = "",
        display_name: str = "",
        behavior_note: str = "",
    ) -> None:
        date_str = now.strftime("%Y-%m-%d")
        diary_path = self.diary_file_path(date_str)
        if not diary_path.exists():
            self._create_diary_file_locked(
                conn,
                now=now,
                mood=mood,
                energy=energy,
                irritation=irritation,
                origin_label="nuevo_dia",
                carried_rules=[],
            )

        clean_summary = _sanitize_inline(summary, max_len=240)
        clean_note = _sanitize_inline(behavior_note, max_len=140) if behavior_note else ""

        conn.execute(
            """
            INSERT INTO diary_entries (
                diary_date, entry_type, user_id, display_name, response_mode,
                mood, energy, irritation, summary, behavior_note, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                date_str,
                entry_type,
                user_id,
                display_name,
                response_mode,
                mood,
                energy,
                irritation,
                clean_summary,
                clean_note,
                now.isoformat(),
            ),
        )

        user_segment = ""
        if display_name or user_id:
            label = display_name or "Usuario"
            user_segment = f" · user={_sanitize_inline(label, max_len=40)} ({user_id or '0'})"
        note_segment = f" [nota: {clean_note}]" if clean_note else ""
        line = (
            f"- [{now.strftime('%H:%M:%S')}] **{entry_type}** · mode={response_mode} · "
            f"mood={mood} (E:{energy}/I:{irritation}){user_segment} — {clean_summary}{note_segment}\n"
        )

        existing = diary_path.read_text(encoding="utf-8")
        if "## Registro cronológico" not in existing:
            prefix = existing.rstrip() + "\n\n## Registro cronológico\n"
            diary_path.write_text(prefix + line, encoding="utf-8")
        else:
            with diary_path.open("a", encoding="utf-8") as fh:
                if existing and not existing.endswith("\n"):
                    fh.write("\n")
                fh.write(line)

    def _create_diary_file_locked(
        self,
        conn: sqlite3.Connection,
        *,
        now: datetime,
        mood: str,
        energy: int,
        irritation: int,
        origin_label: str,
        carried_rules: list[dict[str, str]],
    ) -> Path:
        date_str = now.strftime("%Y-%m-%d")
        diary_path = self.diary_file_path(date_str)
        diary_path.parent.mkdir(parents=True, exist_ok=True)
        rule_lines = [
            f"- user_id={r['user_id']} · policy={r['policy']}"
            + (f" · until={r['until']}" if r.get("until") else "")
            + (f" · note={r['note']}" if r.get("note") else "")
            for r in carried_rules
        ]
        if not rule_lines:
            rule_lines = ["- Sin reglas activas al iniciar el día."]

        content = "\n".join(
            [
                f"# Bitácora diaria — {date_str}",
                "",
                f"- Estado inicial: `{mood}` (Energía {energy}/100 · Irritación {irritation}/100)",
                f"- Origen de arranque: `{origin_label}`",
                "",
                "## Reglas y notas activas",
                *rule_lines,
                "",
                "## Registro cronológico",
                "",
            ]
        )
        tmp_path = diary_path.with_suffix(".tmp")
        tmp_path.write_text(content, encoding="utf-8")
        os.replace(tmp_path, diary_path)
        return diary_path

    def _sync_active_policies_from_rules_locked(
        self,
        conn: sqlite3.Connection,
        rules: list[dict[str, str]],
        now: datetime,
    ) -> None:
        for rule in rules:
            uid = str(rule.get("user_id") or "").strip()
            policy = str(rule.get("policy") or "normal").strip()
            until = str(rule.get("until") or "").strip()
            note = str(rule.get("note") or "").strip()
            if not uid or policy == "normal":
                continue
            if until:
                try:
                    until_dt = datetime.fromisoformat(until)
                    if until_dt.tzinfo is None:
                        until_dt = until_dt.replace(tzinfo=self._tz)
                    if until_dt <= now:
                        continue
                except ValueError:
                    pass
            row = conn.execute("SELECT user_id FROM users WHERE user_id = ?", (uid,)).fetchone()
            if row is None:
                conn.execute(
                    """
                    INSERT INTO users (
                        user_id, display_name, first_seen_at, last_seen_at,
                        behavior_policy, policy_until, behavior_note
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (uid, f"User {uid}", now.isoformat(), now.isoformat(), policy, until, note),
                )
            else:
                conn.execute(
                    """
                    UPDATE users
                    SET behavior_policy = ?, policy_until = ?, behavior_note = ?
                    WHERE user_id = ? AND behavior_policy = 'normal'
                    """,
                    (policy, until, note, uid),
                )

    def ensure_today_diary(self) -> dict[str, Any]:
        """Ensure today's YYYY-MM-DD.md exists; preserve on same-day restart and hydrate mood/rules."""
        with self._lock:
            now = self._now()
            today_str = now.strftime("%Y-%m-%d")
            yesterday_str = (now - timedelta(days=1)).strftime("%Y-%m-%d")
            today_path = self.diary_file_path(today_str)
            yesterday_path = self.diary_file_path(yesterday_str)

            yesterday_parsed = self._parse_diary_file(yesterday_path)
            existed_before = today_path.exists()

            with self._connect() as conn:
                db_mood_row = conn.execute(
                    "SELECT mood, energy, irritation, trigger_reason FROM mood_events ORDER BY id DESC LIMIT 1"
                ).fetchone()

                if not existed_before:
                    if yesterday_parsed["exists"]:
                        mood = yesterday_parsed["mood"]
                        energy = yesterday_parsed["energy"]
                        irritation = max(0, yesterday_parsed["irritation"] - 10)
                        origin = f"heredado_de_{yesterday_str}"
                    elif db_mood_row is not None:
                        mood = db_mood_row["mood"]
                        energy = int(db_mood_row["energy"])
                        irritation = int(db_mood_row["irritation"])
                        origin = "recuperado_sqlite"
                    else:
                        mood = _DEFAULT_MOOD
                        energy = _DEFAULT_ENERGY
                        irritation = _DEFAULT_IRRITATION
                        origin = "nuevo_dia"

                    active_rules = self._get_active_rules_locked(conn, now)
                    if not active_rules and yesterday_parsed["rules"]:
                        active_rules = yesterday_parsed["rules"]
                        self._sync_active_policies_from_rules_locked(conn, active_rules, now)

                    self._create_diary_file_locked(
                        conn,
                        now=now,
                        mood=mood,
                        energy=energy,
                        irritation=irritation,
                        origin_label=origin,
                        carried_rules=active_rules,
                    )
                    if db_mood_row is None:
                        conn.execute(
                            """
                            INSERT INTO mood_events (mood, energy, irritation, trigger_reason, related_user_id, created_at)
                            VALUES (?, ?, ?, ?, '', ?)
                            """,
                            (mood, energy, irritation, f"Inicio de bitácora ({origin})", now.isoformat()),
                        )
                    self._append_diary_entry_locked(
                        conn,
                        now=now,
                        entry_type="boot",
                        response_mode="system",
                        mood=mood,
                        energy=energy,
                        irritation=irritation,
                        summary=f"Bitácora del día {today_str} creada automáticamente ({origin}).",
                    )
                else:
                    today_parsed = self._parse_diary_file(today_path)
                    mood = today_parsed["mood"]
                    energy = today_parsed["energy"]
                    irritation = today_parsed["irritation"]
                    if db_mood_row is not None:
                        mood = db_mood_row["mood"]
                        energy = int(db_mood_row["energy"])
                        irritation = int(db_mood_row["irritation"])
                    else:
                        conn.execute(
                            """
                            INSERT INTO mood_events (mood, energy, irritation, trigger_reason, related_user_id, created_at)
                            VALUES (?, ?, ?, ?, '', ?)
                            """,
                            (mood, energy, irritation, f"Recuperado de bitácora {today_str}", now.isoformat()),
                        )
                    if today_parsed["rules"]:
                        self._sync_active_policies_from_rules_locked(conn, today_parsed["rules"], now)

                    if today_str not in self._booted_dates:
                        self._append_diary_entry_locked(
                            conn,
                            now=now,
                            entry_type="boot",
                            response_mode="system",
                            mood=mood,
                            energy=energy,
                            irritation=irritation,
                            summary=f"Reinicio en el mismo día; se conservan {len(today_parsed['entries'])} entradas previas.",
                        )

                self._booted_dates.add(today_str)

            self.write_snapshot()
            return self.get_startup_guidance()

    def _get_active_rules_locked(
        self, conn: sqlite3.Connection, now: datetime
    ) -> list[dict[str, str]]:
        rows = conn.execute(
            """
            SELECT user_id, display_name, behavior_policy, policy_until, behavior_note
            FROM users
            WHERE behavior_policy != 'normal'
            ORDER BY last_seen_at DESC
            """
        ).fetchall()
        active: list[dict[str, str]] = []
        for row in rows:
            until_raw = row["policy_until"] or ""
            if until_raw:
                try:
                    until_dt = datetime.fromisoformat(until_raw)
                    if until_dt.tzinfo is None:
                        until_dt = until_dt.replace(tzinfo=self._tz)
                    if until_dt <= now:
                        conn.execute(
                            "UPDATE users SET behavior_policy = 'normal', policy_until = '' WHERE user_id = ?",
                            (row["user_id"],),
                        )
                        continue
                except ValueError:
                    pass
            active.append(
                {
                    "user_id": str(row["user_id"]),
                    "display_name": str(row["display_name"]),
                    "policy": str(row["behavior_policy"]),
                    "until": until_raw,
                    "note": str(row["behavior_note"] or ""),
                }
            )
        return active

    def get_startup_guidance(self) -> dict[str, Any]:
        """Return bounded diary guidance (latest mood, active rules, recent <=5 notes) with zero LLM calls."""
        with self._lock:
            now = self._now()
            today_str = now.strftime("%Y-%m-%d")
            yesterday_str = (now - timedelta(days=1)).strftime("%Y-%m-%d")
            today_parsed = self._parse_diary_file(self.diary_file_path(today_str))
            yesterday_parsed = self._parse_diary_file(self.diary_file_path(yesterday_str))

            with self._connect() as conn:
                current_mood = self._current_mood_locked(conn)
                active_rules = self._get_active_rules_locked(conn, now)

            entries = [
                e for e in today_parsed.get("entries", []) if e.get("entry_type") != "boot"
            ]
            if len(entries) < 2 and yesterday_parsed.get("entries"):
                prev = [
                    e
                    for e in yesterday_parsed["entries"]
                    if e.get("entry_type") != "boot"
                ]
                entries = (prev[-3:] + entries)[-5:]
            else:
                entries = entries[-5:]

            notes: list[str] = []
            for entry in entries:
                who = entry.get("display_name") or entry.get("user_id") or "Sistema"
                notes.append(f"{who}: {_sanitize_inline(entry.get('summary', ''), max_len=85)}")

            return {
                "today_date": today_str,
                "yesterday_date": yesterday_str,
                "diary_file": str(self.diary_file_path(today_str)),
                "mood": current_mood["mood"],
                "energy": int(current_mood["energy"]),
                "irritation": int(current_mood["irritation"]),
                "trigger_reason": str(current_mood["trigger_reason"]),
                "active_rules": active_rules,
                "recent_notes": notes,
            }

    def build_prompt_cue(self) -> str:
        """Build a tiny (<= 240 char) deterministic mood & diary cue for free-tier prompt budget."""
        guidance = self.get_startup_guidance()
        mood = guidance["mood"]
        energy = guidance["energy"]
        irritation = guidance["irritation"]
        tone_map = {
            "engaged": "atento y ágil",
            "playful": "irónico y juguetón",
            "irritated": "seco, impaciente y cortante (sin agresiones)",
            "tired_quota": "breve para ahorrar energía/cuota",
            "sarcastic_calm": "seco, teatral y preciso",
        }
        tone = tone_map.get(mood, "seco y preciso")
        notes = guidance.get("recent_notes") or []
        note_hint = f" · Nota del día: {notes[-1]}" if notes else ""
        cue = (
            f"[Estado interno actual: ánimo={mood} ({tone}), energía={energy}/100, "
            f"irritación={irritation}/100{note_hint}]"
        )
        return _sanitize_inline(cue, max_len=240)

    def evaluate_user_policy(self, user_id: int | str) -> tuple[bool, str, str]:
        """Check whether a user should be temporarily ignored or placed on extended cooldown."""
        uid = str(user_id)
        with self._lock:
            now = self._now()
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT behavior_policy, policy_until, behavior_note FROM users WHERE user_id = ?",
                    (uid,),
                ).fetchone()
                if row is None:
                    return False, "normal", ""
                policy = str(row["behavior_policy"] or "normal")
                until_raw = str(row["policy_until"] or "")
                note = str(row["behavior_note"] or "")
                if policy != "normal" and until_raw:
                    try:
                        until_dt = datetime.fromisoformat(until_raw)
                        if until_dt.tzinfo is None:
                            until_dt = until_dt.replace(tzinfo=self._tz)
                        if until_dt <= now:
                            conn.execute(
                                "UPDATE users SET behavior_policy = 'normal', policy_until = '' WHERE user_id = ?",
                                (uid,),
                            )
                            return False, "normal", ""
                    except ValueError:
                        pass
                return policy == "temp_ignore", policy, note

    def _compute_next_mood(
        self,
        current: dict[str, Any],
        *,
        source: str,
        response_mode: str,
        is_insult: bool = False,
        quota_pressure: bool = False,
    ) -> tuple[str, int, int, str]:
        energy = int(current.get("energy", _DEFAULT_ENERGY))
        irritation = int(current.get("irritation", _DEFAULT_IRRITATION))
        reason = str(current.get("trigger_reason", "Interacción regular"))

        if is_insult:
            irritation = min(100, irritation + 24)
            energy = max(0, energy - 6)
            reason = "Insulto o provocación recibida"
        elif response_mode == "ignored":
            irritation = min(100, irritation + 4)
            reason = "Usuario ignorado por regla de bitácora"
        elif quota_pressure or response_mode in {"backup_free", "error"}:
            energy = max(0, energy - 14)
            irritation = min(100, irritation + 6)
            reason = "Presión de cuota gratuita / respaldo activo"
        elif response_mode in {"canned", "cached"}:
            energy = min(100, energy + 3)
            irritation = max(0, irritation - 4)
            reason = "Respuesta gratis sin consumo de cuota"
        elif source == "voice":
            energy = min(100, energy + 4)
            irritation = max(0, irritation - 6)
            reason = "Conversación activa por voz"
        else:
            energy = min(100, energy + 2)
            irritation = max(0, irritation - 5)
            reason = "Interacción de texto atendida"

        if irritation >= 58:
            mood = "irritated"
        elif energy <= 30:
            mood = "tired_quota"
        elif source == "voice" and irritation < 30 and energy >= 72:
            mood = "engaged"
        elif irritation < 20 and energy >= 85:
            mood = "playful"
        else:
            mood = "sarcastic_calm"

        return mood, energy, irritation, reason

    def record_interaction(
        self,
        *,
        user_id: int | str,
        display_name: str,
        channel_id: int | str,
        source: str,
        response_mode: str,
        user_input: str,
        bot_reply: str,
        model_used: str = "",
        quota_pressure: bool = False,
    ) -> dict[str, Any]:
        """Persist one exchange, update interlocutor tallies, mood, diary, and snapshot."""
        uid = str(user_id)
        name = _sanitize_inline(display_name or f"User {uid}", max_len=40)
        chan = str(channel_id)

        with self._lock:
            now = self._now()
            now_iso = now.isoformat()
            with self._connect() as conn:
                prev_mood = self._current_mood_locked(conn)
                mood, energy, irritation, reason = self._compute_next_mood(
                    prev_mood,
                    source=source,
                    response_mode=response_mode,
                    quota_pressure=quota_pressure,
                )

                user_row = conn.execute(
                    "SELECT * FROM users WHERE user_id = ?", (uid,)
                ).fetchone()
                is_voice = source == "voice"
                is_ignored = response_mode == "ignored"
                affinity_delta = -2 if is_ignored else (2 if is_voice else 1)

                if user_row is None:
                    conn.execute(
                        """
                        INSERT INTO users (
                            user_id, display_name, text_count, voice_count,
                            insult_count, reaction_count, ignored_count,
                            last_channel, first_seen_at, last_seen_at, affinity_score
                        ) VALUES (?, ?, ?, ?, 0, 0, ?, ?, ?, ?, ?)
                        """,
                        (
                            uid,
                            name,
                            0 if (is_voice or is_ignored) else 1,
                            1 if is_voice else 0,
                            1 if is_ignored else 0,
                            chan,
                            now_iso,
                            now_iso,
                            affinity_delta,
                        ),
                    )
                else:
                    new_affinity = max(-100, min(100, int(user_row["affinity_score"]) + affinity_delta))
                    conn.execute(
                        """
                        UPDATE users
                        SET display_name = ?,
                            text_count = text_count + ?,
                            voice_count = voice_count + ?,
                            ignored_count = ignored_count + ?,
                            last_channel = ?,
                            last_seen_at = ?,
                            affinity_score = ?
                        WHERE user_id = ?
                        """,
                        (
                            name,
                            0 if (is_voice or is_ignored) else 1,
                            1 if is_voice else 0,
                            1 if is_ignored else 0,
                            chan,
                            now_iso,
                            new_affinity,
                            uid,
                        ),
                    )

                conn.execute(
                    """
                    INSERT INTO conversations (
                        user_id, display_name, channel_id, source, response_mode,
                        user_input, bot_reply, mood_at_reply, model_used, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        uid,
                        name,
                        chan,
                        source,
                        response_mode,
                        _sanitize_inline(user_input, max_len=500),
                        _sanitize_inline(bot_reply, max_len=800),
                        mood,
                        model_used,
                        now_iso,
                    ),
                )

                mood_changed = mood != prev_mood["mood"]
                large_shift = (
                    abs(energy - int(prev_mood["energy"])) >= 12
                    or abs(irritation - int(prev_mood["irritation"])) >= 12
                )
                if mood_changed or large_shift:
                    conn.execute(
                        """
                        INSERT INTO mood_events (mood, energy, irritation, trigger_reason, related_user_id, created_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (mood, energy, irritation, reason, uid, now_iso),
                    )

                should_write_diary = True
                if is_ignored:
                    mono = now.timestamp()
                    last_t = self._last_ignore_diary_at.get(uid, 0.0)
                    if mono - last_t < _IGNORE_DIARY_THROTTLE_SECONDS:
                        should_write_diary = False
                    else:
                        self._last_ignore_diary_at[uid] = mono

                if should_write_diary:
                    entry_type = "ignore" if is_ignored else "interaction"
                    summary = (
                        f"Ignorado por regla activa ({_sanitize_inline(user_input, max_len=80)})"
                        if is_ignored
                        else f"\"{ _sanitize_inline(user_input, max_len=85) }\" -> \"{ _sanitize_inline(bot_reply, max_len=95) }\""
                    )
                    self._append_diary_entry_locked(
                        conn,
                        now=now,
                        entry_type=entry_type,
                        response_mode=response_mode,
                        mood=mood,
                        energy=energy,
                        irritation=irritation,
                        summary=summary,
                        user_id=uid,
                        display_name=name,
                        behavior_note=reason if mood_changed else "",
                    )

            self.write_snapshot()
            return {"mood": mood, "energy": energy, "irritation": irritation, "reason": reason}

    def record_insult(
        self,
        *,
        user_id: int | str,
        display_name: str,
        channel_id: int | str,
        insult_text: str,
    ) -> dict[str, Any]:
        """Record insult, shift mood toward irritated, and escalate daily behavior rule deterministically."""
        uid = str(user_id)
        name = _sanitize_inline(display_name or f"User {uid}", max_len=40)
        chan = str(channel_id)

        with self._lock:
            now = self._now()
            now_iso = now.isoformat()
            with self._connect() as conn:
                prev_mood = self._current_mood_locked(conn)
                mood, energy, irritation, reason = self._compute_next_mood(
                    prev_mood, source="text", response_mode="insult_penalty", is_insult=True
                )

                row = conn.execute(
                    "SELECT insult_count, affinity_score FROM users WHERE user_id = ?", (uid,)
                ).fetchone()
                new_insults = (int(row["insult_count"]) if row else 0) + 1
                new_affinity = max(-100, (int(row["affinity_score"]) if row else 0) - 12)

                policy = "normal"
                policy_until = ""
                behavior_note = ""
                if new_insults >= 3:
                    policy = "temp_ignore"
                    policy_until = (now + _TEMP_IGNORE_DURATION).isoformat()
                    behavior_note = f"Ignorar 15m por {new_insults} insultos acumulados"
                elif new_insults == 2:
                    policy = "extended_cooldown"
                    policy_until = (now + _EXTENDED_COOLDOWN_DURATION).isoformat()
                    behavior_note = "Cooldown extendido por insultos repetidos"
                else:
                    behavior_note = "Primer insulto registrado hoy"

                if row is None:
                    conn.execute(
                        """
                        INSERT INTO users (
                            user_id, display_name, insult_count, last_channel,
                            first_seen_at, last_seen_at, affinity_score,
                            behavior_policy, policy_until, behavior_note
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            uid,
                            name,
                            new_insults,
                            chan,
                            now_iso,
                            now_iso,
                            new_affinity,
                            policy,
                            policy_until,
                            behavior_note,
                        ),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE users
                        SET display_name = ?,
                            insult_count = ?,
                            last_channel = ?,
                            last_seen_at = ?,
                            affinity_score = ?,
                            behavior_policy = ?,
                            policy_until = ?,
                            behavior_note = ?
                        WHERE user_id = ?
                        """,
                        (
                            name,
                            new_insults,
                            chan,
                            now_iso,
                            new_affinity,
                            policy,
                            policy_until,
                            behavior_note,
                            uid,
                        ),
                    )

                conn.execute(
                    """
                    INSERT INTO mood_events (mood, energy, irritation, trigger_reason, related_user_id, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (mood, energy, irritation, reason, uid, now_iso),
                )

                self._append_diary_entry_locked(
                    conn,
                    now=now,
                    entry_type="rule" if policy != "normal" else "mood",
                    response_mode="insult_penalty",
                    mood=mood,
                    energy=energy,
                    irritation=irritation,
                    summary=f"Insulto detectado (#{new_insults}): \"{_sanitize_inline(insult_text, max_len=90)}\"",
                    user_id=uid,
                    display_name=name,
                    behavior_note=behavior_note,
                )

            self.write_snapshot()
            return {
                "mood": mood,
                "energy": energy,
                "irritation": irritation,
                "insult_count": new_insults,
                "policy": policy,
                "policy_until": policy_until,
                "behavior_note": behavior_note,
            }

    def record_reaction(self, *, user_id: int | str, display_name: str, channel_id: int | str) -> None:
        uid = str(user_id)
        name = _sanitize_inline(display_name or f"User {uid}", max_len=40)
        chan = str(channel_id)
        with self._lock:
            now_iso = self._now().isoformat()
            with self._connect() as conn:
                row = conn.execute("SELECT user_id FROM users WHERE user_id = ?", (uid,)).fetchone()
                if row is None:
                    conn.execute(
                        """
                        INSERT INTO users (user_id, display_name, reaction_count, last_channel, first_seen_at, last_seen_at)
                        VALUES (?, ?, 1, ?, ?, ?)
                        """,
                        (uid, name, chan, now_iso, now_iso),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE users
                        SET display_name = ?, reaction_count = reaction_count + 1,
                            last_channel = ?, last_seen_at = ?
                        WHERE user_id = ?
                        """,
                        (name, chan, now_iso, uid),
                    )
            self.write_snapshot()

    def record_diary_note(
        self,
        *,
        entry_type: str,
        summary: str,
        user_id: int | str = "",
        display_name: str = "",
        response_mode: str = "system",
        behavior_note: str = "",
    ) -> None:
        with self._lock:
            now = self._now()
            with self._connect() as conn:
                current = self._current_mood_locked(conn)
                self._append_diary_entry_locked(
                    conn,
                    now=now,
                    entry_type=entry_type,
                    response_mode=response_mode,
                    mood=str(current["mood"]),
                    energy=int(current["energy"]),
                    irritation=int(current["irritation"]),
                    summary=summary,
                    user_id=str(user_id) if user_id else "",
                    display_name=display_name,
                    behavior_note=behavior_note,
                )
            self.write_snapshot()

    def get_recent_channel_user_histories(
        self,
        *,
        limit_per_pair: int = 6,
        max_pairs: int = 25,
    ) -> dict[tuple[int, int], list[dict[str, str]]]:
        """Hydrate bounded conversation turns per (channel_id, user_id) for startup continuity."""
        with self._lock, self._connect() as conn:
            pairs = conn.execute(
                """
                SELECT channel_id, user_id, MAX(id) AS max_id
                FROM conversations
                WHERE response_mode != 'ignored'
                GROUP BY channel_id, user_id
                ORDER BY max_id DESC
                LIMIT ?
                """,
                (max_pairs,),
            ).fetchall()

            hydrated: dict[tuple[int, int], list[dict[str, str]]] = {}
            for pair in pairs:
                try:
                    cid = int(pair["channel_id"])
                    uid = int(pair["user_id"])
                except (TypeError, ValueError):
                    continue
                rows = conn.execute(
                    """
                    SELECT user_input, bot_reply
                    FROM conversations
                    WHERE channel_id = ? AND user_id = ? AND response_mode != 'ignored'
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (pair["channel_id"], pair["user_id"], max(1, limit_per_pair // 2)),
                ).fetchall()
                turns: list[dict[str, str]] = []
                for row in reversed(rows):
                    u_txt = _sanitize_inline(row["user_input"], max_len=280)
                    b_txt = _sanitize_inline(row["bot_reply"], max_len=320)
                    if u_txt:
                        turns.append({"role": "user", "content": u_txt})
                    if b_txt:
                        turns.append({"role": "assistant", "content": b_txt})
                if turns:
                    hydrated[(cid, uid)] = turns
            return hydrated

    def list_available_diary_dates(self) -> list[str]:
        if not self.diary_dir.exists():
            return []
        dates: list[str] = []
        for item in self.diary_dir.iterdir():
            if item.is_file():
                m = _DATE_FILE_RE.match(item.name)
                if m:
                    dates.append(m.group(1))
        return sorted(set(dates), reverse=True)

    def build_snapshot_payload(self) -> dict[str, Any]:
        with self._lock:
            now = self._now()
            today_str = now.strftime("%Y-%m-%d")
            yesterday_str = (now - timedelta(days=1)).strftime("%Y-%m-%d")
            today_parsed = self._parse_diary_file(self.diary_file_path(today_str))

            with self._connect() as conn:
                current_mood = self._current_mood_locked(conn)
                active_rules = self._get_active_rules_locked(conn, now)

                users = [
                    {
                        **dict(r),
                        "total_interactions": int(r["text_count"]) + int(r["voice_count"]),
                    }
                    for r in conn.execute(
                        """
                        SELECT user_id, display_name, text_count, voice_count,
                               insult_count, reaction_count, ignored_count,
                               last_channel, first_seen_at, last_seen_at,
                               affinity_score, behavior_policy, policy_until, behavior_note
                        FROM users
                        ORDER BY (text_count + voice_count) DESC, last_seen_at DESC
                        LIMIT 30
                        """
                    ).fetchall()
                ]

                conversations = [
                    dict(r)
                    for r in conn.execute(
                        """
                        SELECT id, user_id, display_name, channel_id, source, response_mode,
                               user_input, bot_reply, mood_at_reply, model_used, created_at
                        FROM conversations
                        ORDER BY id DESC
                        LIMIT 80
                        """
                    ).fetchall()
                ]

                mood_events = [
                    dict(r)
                    for r in conn.execute(
                        """
                        SELECT id, mood, energy, irritation, trigger_reason, related_user_id, created_at
                        FROM mood_events
                        ORDER BY id DESC
                        LIMIT 40
                        """
                    ).fetchall()
                ]

                totals_row = conn.execute(
                    """
                    SELECT
                        COUNT(*) AS total_conversations,
                        SUM(CASE WHEN source = 'voice' THEN 1 ELSE 0 END) AS voice_turns,
                        SUM(CASE WHEN source != 'voice' AND response_mode != 'ignored' THEN 1 ELSE 0 END) AS text_turns,
                        SUM(CASE WHEN response_mode IN ('canned', 'cached') THEN 1 ELSE 0 END) AS saved_quota_turns,
                        SUM(CASE WHEN response_mode = 'ignored' THEN 1 ELSE 0 END) AS ignored_turns
                    FROM conversations
                    """
                ).fetchone()
                user_count_row = conn.execute(
                    "SELECT COUNT(*) AS total_users, COALESCE(SUM(insult_count), 0) AS total_insults FROM users"
                ).fetchone()

            return {
                "updated_at": now.isoformat(),
                "current_mood": current_mood,
                "totals": {
                    "users": int(user_count_row["total_users"] if user_count_row else 0),
                    "conversations": int(totals_row["total_conversations"] or 0) if totals_row else 0,
                    "voice_turns": int(totals_row["voice_turns"] or 0) if totals_row else 0,
                    "text_turns": int(totals_row["text_turns"] or 0) if totals_row else 0,
                    "saved_quota_turns": int(totals_row["saved_quota_turns"] or 0) if totals_row else 0,
                    "ignored_turns": int(totals_row["ignored_turns"] or 0) if totals_row else 0,
                    "insults": int(user_count_row["total_insults"] if user_count_row else 0),
                },
                "top_interlocutors": users,
                "recent_conversations": conversations,
                "mood_events": mood_events,
                "diary": {
                    "today_date": today_str,
                    "yesterday_date": yesterday_str,
                    "available_dates": self.list_available_diary_dates(),
                    "active_policies": active_rules,
                    "today_entries": today_parsed.get("entries", [])[-50:],
                },
            }

    def write_snapshot(self) -> Path:
        payload = self.build_snapshot_payload()
        self.snapshot_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.snapshot_path.with_suffix(".tmp")
        tmp_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp_path, self.snapshot_path)
        return self.snapshot_path


_DEFAULT_STORE_LOCK = threading.Lock()
_DEFAULT_STORE: HistoryStore | None = None


def get_history_store() -> HistoryStore:
    global _DEFAULT_STORE
    with _DEFAULT_STORE_LOCK:
        if _DEFAULT_STORE is None:
            _DEFAULT_STORE = HistoryStore()
        return _DEFAULT_STORE
