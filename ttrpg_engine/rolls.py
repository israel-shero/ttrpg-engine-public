"""Local transactional prototype; not a remotely authenticated service."""
import json
import secrets
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime, timezone


def degree(die: int, total: int, dc: int) -> str:
    if type(die) is not int or not 1 <= die <= 20:
        raise ValueError("invalid d20")
    level = 3 if total >= dc + 10 else 2 if total >= dc else 1 if total > dc - 10 else 0
    level = max(0, min(3, level + (die == 20) - (die == 1)))
    return ("critical_failure", "failure", "success", "critical_success")[level]


class RollStore:
    def __init__(self, path):
        self.path = path
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS receipts (
                campaign TEXT NOT NULL, request_id TEXT NOT NULL,
                receipt_id TEXT NOT NULL UNIQUE, request TEXT NOT NULL,
                result TEXT NOT NULL, PRIMARY KEY(campaign, request_id))""")

    def resolve(self, *, campaign, request_id, actor, purpose, modifier, dc, visibility):
        """Resolve one predeclared check. Caller supplies adjudicated modifier/DC.

        Retries with the same request ID return the original persisted result.
        Secret receipts are returned to a trusted GM caller only. No public API yet.
        """
        if any(not isinstance(x, str) or not x.strip() for x in (campaign, request_id, actor, purpose)):
            raise ValueError("nonempty identifiers and purpose required")
        if type(modifier) is not int or type(dc) is not int or visibility not in ("public", "secret"):
            raise ValueError("invalid check parameters")
        request = dict(campaign=campaign, request_id=request_id, actor=actor, purpose=purpose,
                       modifier=modifier, dc=dc, visibility=visibility, ruleset="pf2e", dice="1d20")
        encoded = json.dumps(request, sort_keys=True)
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute("SELECT request, result FROM receipts WHERE campaign=? AND request_id=?",
                                  (campaign, request_id)).fetchone()
            if previous:
                if previous[0] != encoded:
                    raise ValueError("request ID reused with different parameters")
                return json.loads(previous[1])
            die = secrets.randbelow(20) + 1
            total = die + modifier
            result = dict(request, receipt_id=str(uuid.uuid4()), die=die, total=total,
                          degree=degree(die, total, dc), generator="secrets.randbelow",
                          timestamp=datetime.now(timezone.utc).isoformat())
            db.execute("INSERT INTO receipts VALUES (?, ?, ?, ?, ?)",
                       (campaign, request_id, result["receipt_id"], encoded, json.dumps(result)))
            return result

    def public_receipts(self, campaign):
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute("SELECT result FROM receipts WHERE campaign=? ORDER BY rowid", (campaign,))
            return [r for (raw,) in rows if (r := json.loads(raw))["visibility"] == "public"]
