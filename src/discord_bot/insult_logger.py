from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)
DEFAULT_INSULTS_LOG_PATH = "data/insults_log.json"


def log_insult(user_id: int | str, username: str, insult_text: str, *, log_path: str | Path | None = None) -> None:
    path = Path(log_path or os.getenv("INSULTS_LOG_FILE", DEFAULT_INSULTS_LOG_PATH))
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {"updated_at": datetime.now(timezone.utc).isoformat(), "insults": []}
        if path.exists():
            try:
                raw = path.read_text(encoding="utf-8")
                parsed = json.loads(raw)
                if isinstance(parsed, dict) and isinstance(parsed.get("insults"), list):
                    data = parsed
            except Exception:
                pass

        entry = {
            "user_id": str(user_id),
            "username": str(username),
            "insult": str(insult_text),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        data["insults"].insert(0, entry)
        # Keep last 50 insults
        data["insults"] = data["insults"][:50]
        data["updated_at"] = datetime.now(timezone.utc).isoformat()

        tmp_path = path.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp_path, path)
    except Exception as error:
        logger.warning("Could not record insult log entry: %s", error)
