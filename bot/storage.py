"""SQLite storage for check-in places."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from .visit_schedule import MINSK, first_matching_day, first_overlap, local_day


@dataclass
class Place:
    name: str
    lat: float
    lon: float
    address: str = ""
    services: list[str] = field(default_factory=list)
    balance_min: int = 0
    balance_track: bool = False
    alias: str = ""
    service_types: dict[str, str] = field(default_factory=dict)


class PlaceStore:
    def __init__(self, db_path: str):
        self.db = sqlite3.connect(db_path)
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS places("
            "  name TEXT PRIMARY KEY COLLATE NOCASE,"
            "  lat REAL NOT NULL,"
            "  lon REAL NOT NULL,"
            "  address TEXT NOT NULL DEFAULT '',"
            "  services TEXT NOT NULL DEFAULT '[]')"
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS settings("
            "  key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS admins("
            "  venue TEXT NOT NULL COLLATE NOCASE,"
            "  tg_id INTEGER NOT NULL,"
            "  created REAL NOT NULL DEFAULT 0,"
            "  PRIMARY KEY(venue, tg_id))"
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS invites("
            "  token TEXT PRIMARY KEY,"
            "  venue TEXT NOT NULL COLLATE NOCASE,"
            "  created_by INTEGER NOT NULL,"
            "  created REAL NOT NULL)"
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS requests("
            "  id TEXT PRIMARY KEY,"
            "  venue TEXT NOT NULL COLLATE NOCASE,"
            "  service TEXT NOT NULL DEFAULT '',"
            "  owner INTEGER NOT NULL,"
            "  state TEXT NOT NULL,"
            "  updated REAL NOT NULL)"
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS visit_schedule("
            "  id TEXT PRIMARY KEY, owner INTEGER NOT NULL,"
            "  venue TEXT NOT NULL, service TEXT,"
            "  due REAL NOT NULL, state TEXT NOT NULL DEFAULT 'pending')"
        )
        schedule_columns = {row[1] for row in self.db.execute("PRAGMA table_info(visit_schedule)")}
        for column, definition in (
            ("weekdays", "INTEGER NOT NULL DEFAULT 0"),
            ("until_day", "TEXT"),
            ("series_id", "TEXT"),
        ):
            if column not in schedule_columns:
                self.db.execute(f"ALTER TABLE visit_schedule ADD COLUMN {column} {definition}")
        self.db.execute(
            "CREATE INDEX IF NOT EXISTS visit_schedule_due ON visit_schedule(state, due)"
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS balance_log("
            "  venue TEXT NOT NULL COLLATE NOCASE,"
            "  delta INTEGER NOT NULL,"
            "  reason TEXT NOT NULL DEFAULT '',"
            "  ts REAL NOT NULL)"
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS deletes("
            "  chat_id INTEGER NOT NULL,"
            "  msg_id INTEGER NOT NULL,"
            "  at REAL NOT NULL,"
            "  PRIMARY KEY(chat_id, msg_id))"
        )
        for col in ("address TEXT NOT NULL DEFAULT ''",
                    "services TEXT NOT NULL DEFAULT '[]'",
                    "balance_min INTEGER NOT NULL DEFAULT 0",
                    "balance_track INTEGER NOT NULL DEFAULT 0",
                    "alias TEXT NOT NULL DEFAULT ''",
                    "service_types TEXT NOT NULL DEFAULT '{}'"):
            try:
                self.db.execute(f"ALTER TABLE places ADD COLUMN {col}")
            except sqlite3.OperationalError:
                pass
        self.db.commit()

    def add(self, name: str, lat: float, lon: float, address: str = "",
            services: list[str] | None = None,
            service_types: dict[str, str] | None = None) -> None:
        prev = self.get(name)
        svc = services if services is not None else (prev.services if prev else [])
        kinds = service_types if service_types is not None else (prev.service_types if prev else {})
        kinds = {name: kinds[name] for name in svc if name in kinds}
        bal_min = prev.balance_min if prev else 0
        bal_trk = prev.balance_track if prev else False
        alias = prev.alias if prev else ""
        self.db.execute(
            "INSERT OR REPLACE INTO places(name, lat, lon, address, services, "
            "balance_min, balance_track, alias, service_types) VALUES(?,?,?,?,?,?,?,?,?)",
            (name, lat, lon, address, json.dumps(svc, ensure_ascii=False),
             bal_min, 1 if bal_trk else 0, alias, json.dumps(kinds, ensure_ascii=False)),
        )
        self.db.commit()

    def refresh_service_types(self, name: str, observed: dict[str, str]) -> int:
        place = self.get(name)
        if place is None:
            return 0
        matched = {service: observed[service] for service in place.services if service in observed}
        merged = {**place.service_types, **matched}
        self.db.execute("UPDATE places SET service_types=? WHERE name=?",
                        (json.dumps(merged, ensure_ascii=False), name))
        self.db.commit()
        return len(matched)

    def remove(self, name: str) -> bool:
        cur = self.db.execute("DELETE FROM places WHERE name=?", (name,))
        self.db.commit()
        return cur.rowcount > 0

    @staticmethod
    def _row(r) -> Place:
        return Place(r[0], r[1], r[2], r[3], json.loads(r[4] or "[]"),
                     r[5], bool(r[6]), r[7], json.loads(r[8] or '{}'))

    def get(self, name: str) -> Place | None:
        row = self.db.execute(
            "SELECT name, lat, lon, address, services, balance_min, "
            "balance_track, alias, service_types FROM places WHERE name=?",
            (name,),
        ).fetchone()
        return self._row(row) if row else None

    def list(self) -> list[Place]:
        return [
            self._row(r)
            for r in self.db.execute(
                "SELECT name, lat, lon, address, services, balance_min, "
                "balance_track, alias, service_types FROM places ORDER BY name"
            )
        ]

    def set_alias(self, name: str, alias: str) -> None:
        self.db.execute("UPDATE places SET alias=? WHERE name=?",
                        (alias, name))
        self.db.commit()

    # ---------- hour balance ----------

    def set_balance_track(self, name: str, on: bool) -> None:
        self.db.execute(
            "UPDATE places SET balance_track=? WHERE name=?",
            (1 if on else 0, name))
        self.db.commit()

    def balance_of(self, name: str) -> int:
        r = self.db.execute(
            "SELECT balance_min FROM places WHERE name=?", (name,)).fetchone()
        return r[0] if r else 0

    def add_balance(self, name: str, delta_min: int) -> int:
        self.db.execute(
            "UPDATE places SET balance_min=balance_min+? WHERE name=?",
            (delta_min, name))
        self.db.commit()
        return self.balance_of(name)

    def set_balance(self, name: str, minutes: int) -> None:
        self.db.execute(
            "UPDATE places SET balance_min=? WHERE name=?",
            (minutes, name))
        self.db.commit()

    def log_balance(self, venue: str, delta_min: int, reason: str) -> None:
        import time
        self.db.execute(
            "INSERT INTO balance_log(venue, delta, reason, ts) "
            "VALUES(?,?,?,?)", (venue, delta_min, reason, time.time()))
        self.db.commit()

    # ---------- scheduled message deletion ----------

    def schedule_delete(self, chat_id: int, msg_id: int,
                        delay: float) -> None:
        import time
        self.db.execute(
            "INSERT OR REPLACE INTO deletes(chat_id, msg_id, at) "
            "VALUES(?,?,?)", (chat_id, msg_id, time.time() + delay))
        self.db.commit()

    def due_deletes(self) -> list[tuple[int, int]]:
        import time
        return self.db.execute(
            "SELECT chat_id, msg_id FROM deletes WHERE at<=?",
            (time.time(),)).fetchall()

    def pop_delete(self, chat_id: int, msg_id: int) -> None:
        self.db.execute(
            "DELETE FROM deletes WHERE chat_id=? AND msg_id=?",
            (chat_id, msg_id))
        self.db.commit()

    def settings_keys(self, prefix: str) -> list[str]:
        return [r[0] for r in self.db.execute(
            "SELECT key FROM settings WHERE key LIKE ?",
            (prefix + "%",))]

    def get_setting(self, key: str, default: str = "") -> str:
        row = self.db.execute(
            "SELECT value FROM settings WHERE key=?", (key,)
        ).fetchone()
        return row[0] if row else default

    def set_setting(self, key: str, value: str) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO settings(key, value) VALUES(?,?)",
            (key, value),
        )
        self.db.commit()

    def jitter_on(self) -> bool:
        return self.get_setting("jitter", "1") != "0"

    def set_name(self, tg_id: int, alias: str) -> None:
        self.set_setting(f"name:{tg_id}", alias)

    def name_of(self, tg_id: int) -> str:
        return self.get_setting(f"name:{tg_id}")

    # ---------- venue admins ----------

    def add_admin(self, venue: str, tg_id: int) -> None:
        import time
        self.db.execute(
            "INSERT OR IGNORE INTO admins(venue, tg_id, created) VALUES(?,?,?)",
            (venue, tg_id, time.time()),
        )
        self.db.commit()

    def del_admin(self, venue: str, tg_id: int) -> None:
        self.db.execute(
            "DELETE FROM admins WHERE venue=? AND tg_id=?", (venue, tg_id))
        self.db.commit()

    def admins_for(self, venue: str) -> list[int]:
        return [r[0] for r in self.db.execute(
            "SELECT tg_id FROM admins WHERE venue=?", (venue,))]

    def venues_of(self, tg_id: int) -> list[str]:
        return [r[0] for r in self.db.execute(
            "SELECT venue FROM admins WHERE tg_id=? ORDER BY venue", (tg_id,))]

    def is_admin(self, tg_id: int) -> bool:
        return bool(self.venues_of(tg_id))

    def all_admin_ids(self) -> list[int]:
        return [r[0] for r in self.db.execute("SELECT DISTINCT tg_id FROM admins")]

    # ---------- invites ----------

    def add_invite(self, token: str, venue: str, created_by: int) -> None:
        import time
        self.db.execute(
            "INSERT INTO invites(token, venue, created_by, created) "
            "VALUES(?,?,?,?)", (token, venue, created_by, time.time()))
        self.db.commit()

    def take_invite(self, token: str):
        row = self.db.execute(
            "SELECT venue, created_by FROM invites WHERE token=?",
            (token,)).fetchone()
        if row:
            self.db.execute("DELETE FROM invites WHERE token=?", (token,))
            self.db.commit()
        return row  # (venue, created_by) or None

    # ---------- scheduled visits ----------

    def add_scheduled_visit(self, job_id, owner, venue, service, due, weekdays=0, end=None):
        """Reserve dates account-wide and return the first conflicting date, if any."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            rows = self.db.execute(
                "SELECT due, weekdays, until_day, state FROM visit_schedule "
                "WHERE state IN ('pending','running','finished','interrupted')"
            )
            conflicts = []
            for other_due, other_weekdays, other_end, state in rows:
                overlap = first_overlap(due, weekdays, end, {
                    "due": other_due,
                    "weekdays": other_weekdays if state == "pending" else 0,
                    "until_day": other_end,
                })
                if overlap is not None:
                    conflicts.append(overlap)
            if conflicts:
                return min(conflicts)
            self.db.execute(
                "INSERT INTO visit_schedule(id, owner, venue, service, due, "
                "weekdays, until_day, series_id) VALUES(?,?,?,?,?,?,?,?)",
                (job_id, owner, venue, service, due, weekdays,
                 end.isoformat() if end else None, job_id if weekdays else None),
            )
        return None

    def cancel_scheduled_visit(self, job_id, owner):
        with self.db:
            row = self.db.execute(
                "UPDATE visit_schedule SET state='cancelled' WHERE owner=? AND state='pending' "
                "AND (id=? OR series_id=(SELECT series_id FROM visit_schedule WHERE id=? AND owner=?))",
                (owner, job_id, job_id, owner),
            )
            return row.rowcount > 0

    def advance_scheduled_visit(self, job, state, now):
        """Consume this occurrence and persist its successor in one transaction."""
        with self.db:
            row = self.db.execute(
                "UPDATE visit_schedule SET state=? WHERE id=? AND state='pending'",
                (state, job["id"]),
            )
            if row.rowcount != 1:
                return False
            if job["weekdays"] and local_day(job["due"]) < date.max:
                due = datetime.fromtimestamp(job["due"], MINSK)
                start = max(due.date() + timedelta(days=1), local_day(now))
                end = date.fromisoformat(job["until_day"]) if job["until_day"] else None
                next_day = first_matching_day(start, job["weekdays"], end)
                if next_day is not None:
                    self.db.execute(
                        "INSERT INTO visit_schedule(id, owner, venue, service, due, "
                        "weekdays, until_day, series_id) VALUES(?,?,?,?,?,?,?,?)",
                        (f"{job['series_id']}-{next_day:%Y%m%d}", job["owner"], job["venue"],
                         job["service"], datetime.combine(next_day, due.time(), MINSK).timestamp(),
                         job["weekdays"], job["until_day"], job["series_id"]),
                    )
        return True

    def scheduled_visit_already_started(self, due):
        midnight = datetime.combine(local_day(due), datetime.min.time(), MINSK)
        return self.db.execute(
            "SELECT 1 FROM visit_schedule WHERE due>=? AND due<? "
            "AND state IN ('running','finished','interrupted') LIMIT 1",
            (midnight.timestamp(), (midnight + timedelta(days=1)).timestamp()),
        ).fetchone() is not None

    def scheduled_visits(self, *, owner=None, state="pending", due_by=None, limit=20):
        sql = "SELECT id, owner, venue, service, due, state, weekdays, until_day, series_id FROM visit_schedule WHERE state=?"
        args = [state]
        if owner is not None:
            sql += " AND owner=?"
            args.append(owner)
        if due_by is not None:
            sql += " AND due<=?"
            args.append(due_by)
        sql += " ORDER BY due, id LIMIT ?"
        args.append(limit)
        keys = ("id", "owner", "venue", "service", "due", "state", "weekdays", "until_day", "series_id")
        return [dict(zip(keys, row)) for row in self.db.execute(sql, args)]

    def recent_visit_times(self, owner, venue, service):
        return [due for due, in self.db.execute(
            "SELECT due FROM visit_schedule WHERE owner=? AND venue=? COLLATE NOCASE "
            "AND service IS ? AND state!='cancelled' ORDER BY rowid DESC LIMIT 2",
            (owner, venue, service),
        )]

    def change_schedule_state(self, job_id, owner, previous, state):
        row = self.db.execute(
            "UPDATE visit_schedule SET state=? WHERE id=? AND owner=? AND state=?",
            (state, job_id, owner, previous),
        )
        self.db.commit()
        return row.rowcount == 1

    # ---------- visit requests ----------

    def put_request(self, req_id: str, venue: str, service: str,
                    owner: int, state: str) -> None:
        import time
        self.db.execute(
            "INSERT OR REPLACE INTO requests(id, venue, service, owner, "
            "state, updated) VALUES(?,?,?,?,?,?)",
            (req_id, venue, service, owner, state, time.time()))
        self.db.commit()

    def get_request(self, req_id: str):
        r = self.db.execute(
            "SELECT id, venue, service, owner, state FROM requests "
            "WHERE id=?", (req_id,)).fetchone()
        return ({"id": r[0], "venue": r[1], "service": r[2],
                 "owner": r[3], "state": r[4]} if r else None)

    def set_request_state(self, req_id: str, state: str) -> None:
        import time
        self.db.execute(
            "UPDATE requests SET state=?, updated=? WHERE id=?",
            (state, time.time(), req_id))
        self.db.commit()

    def close_open_requests(self, venue: str | None = None) -> None:
        """Close every open request — optionally only one venue's."""
        import time
        if venue is None:
            self.db.execute(
                "UPDATE requests SET state='closed', updated=? "
                "WHERE state IN ('waiting','ready','sent','expired','failed')",
                (time.time(),))
        else:
            self.db.execute(
                "UPDATE requests SET state='closed', updated=? "
                "WHERE venue=? AND state IN ('waiting','ready','sent','expired','failed')",
                (time.time(), venue))
        self.db.commit()

    def current_request(self):
        """The single globally-active request, if any."""
        r = self.db.execute(
            "SELECT id, venue, service, owner, state FROM requests "
            "WHERE state IN ('waiting','ready','sent','expired','failed') "
            "ORDER BY updated DESC LIMIT 1").fetchone()
        return ({"id": r[0], "venue": r[1], "service": r[2],
                 "owner": r[3], "state": r[4]} if r else None)

    def open_requests_for_admin(self, tg_id: int):
        rows = self.db.execute(
            "SELECT r.id, r.venue, r.service, r.owner, r.state "
            "FROM requests r JOIN admins a ON a.venue=r.venue "
            "WHERE a.tg_id=? AND r.state IN ('waiting','ready','sent','expired','failed') "
            "ORDER BY r.updated DESC", (tg_id,)).fetchall()
        return [{"id": r[0], "venue": r[1], "service": r[2],
                 "owner": r[3], "state": r[4]} for r in rows]
