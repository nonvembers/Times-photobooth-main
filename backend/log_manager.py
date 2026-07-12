"""
Log manager — records every print transaction locally.
Stored as newline-delimited JSON in logs/prints.json
"""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from datetime import datetime, date

log = logging.getLogger("photobooth.logger")


class LogManager:
    def __init__(self, logs_dir: Path):
        self.log_path = logs_dir / "prints.json"
        self.log_path.touch(exist_ok=True)
        self._lock = threading.Lock()

    def log_print(
        self,
        name:        str,
        frame_type:  int,
        template_id: str | None,
        copies:      int,
        price:       float,
    ):
        """Appends one transaction record. `price` is the session total (copies × unit)."""
        record = {
            "ts":          datetime.now().isoformat(),
            "date":        date.today().isoformat(),
            "name":        name,
            "frame_type":  frame_type,
            "template_id": template_id,
            "copies":      copies,
            "price":       round(float(price), 2),
        }
        with self._lock:
            with open(self.log_path, "a") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
        log.info(f"Logged: {copies}× frame {frame_type} — {price} THB — {name or 'anon'}")

    def _load_all(self) -> list[dict]:
        records = []
        with self._lock:
            with open(self.log_path) as f:
                for line in f:
                    line = line.strip()
                    if line:
                        try:
                            records.append(json.loads(line))
                        except json.JSONDecodeError:
                            pass
        return records

    def get_stats(self) -> dict:
        """Returns aggregate stats for the admin dashboard."""
        records = self._load_all()
        today   = date.today().isoformat()

        today_records   = [r for r in records if r.get("date") == today]
        month_prefix    = today[:7]  # "YYYY-MM"
        month_records   = [r for r in records if r.get("date", "").startswith(month_prefix)]

        def agg(recs):
            return {
                "prints":   sum(r.get("copies", 0) for r in recs),
                "revenue":  sum(r.get("price",  0) for r in recs),
                "sessions": len(recs),
            }

        return {
            "today":    agg(today_records),
            "month":    agg(month_records),
            "alltime":  agg(records),
            "last_print": records[-1] if records else None,
        }

    def get_recent(self, limit: int = 50) -> dict:
        """Returns most recent N transactions."""
        records = self._load_all()
        return {
            "records": list(reversed(records[-limit:])),
            "total":   len(records),
        }
