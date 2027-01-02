"""Guild-scoped durable state. Legacy DDS schemas are rejected without mutation."""
import json
import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

import aiosqlite

from ddh.blueprint import FIELDS, MODELING_KEY


def utcnow():
    return datetime.now(timezone.utc).isoformat()


class Store:
    def __init__(self, path):
        self.path = Path(path)

    @asynccontextmanager
    async def connect(self):
        async with aiosqlite.connect(self.path, timeout=15) as db:
            db.row_factory = aiosqlite.Row
            await db.execute("PRAGMA busy_timeout=15000")
            yield db

    async def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        async with self.connect() as db:
            existing = {row[0] for row in await (await db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")).fetchall()}
            if {"commissions", "user_points", "family_subscriptions"} & existing:
                raise RuntimeError("DDS 데이터베이스는 DDH에 재사용할 수 없습니다. DDH_DATABASE에 별도 경로를 설정하세요.")
            await db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS settings (
                    guild_id INTEGER NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL,
                    PRIMARY KEY(guild_id, key)
                );
                CREATE TABLE IF NOT EXISTS tickets (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL, owner_id INTEGER NOT NULL,
                    kind TEXT NOT NULL CHECK(kind IN ('developer','partner','feedback')),
                    fields TEXT NOT NULL, channel_id INTEGER UNIQUE,
                    state TEXT NOT NULL DEFAULT 'creating',
                    decision TEXT NOT NULL DEFAULT 'pending', reviewer_id INTEGER,
                    reason TEXT, close_reason TEXT, closed_by INTEGER,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS operations_log (
                    guild_id INTEGER NOT NULL, event_key TEXT NOT NULL, sink TEXT NOT NULL,
                    kind TEXT NOT NULL, body TEXT NOT NULL, occurred_at TEXT NOT NULL, delivered_at TEXT,
                    PRIMARY KEY(guild_id, event_key)
                );
                CREATE INDEX IF NOT EXISTS operations_pending
                    ON operations_log(guild_id, sink, delivered_at);
                CREATE INDEX IF NOT EXISTS operations_recent
                    ON operations_log(guild_id, kind, occurred_at);
                CREATE UNIQUE INDEX IF NOT EXISTS one_active_kind
                    ON tickets(guild_id, owner_id, kind) WHERE state IN ('creating','open');
            """)
            await db.commit()
            # Upgrade the old CHECK constraint atomically, retaining ticket
            # IDs, in-flight recovery state and the one-active-ticket index.
            schema = (await (await db.execute(
                "SELECT sql FROM sqlite_master WHERE name='tickets'")).fetchone())[0]
            if "'commission'" not in schema:
                await db.execute("BEGIN IMMEDIATE")
                await db.execute("ALTER TABLE tickets RENAME TO tickets_previous")
                await db.execute(schema.replace("'feedback'", "'feedback','commission'"))
                await db.execute("INSERT INTO tickets SELECT * FROM tickets_previous")
                await db.execute("DROP TABLE tickets_previous")
                await db.execute("CREATE UNIQUE INDEX one_active_kind ON tickets(guild_id,owner_id,kind) "
                                 "WHERE state IN ('creating','open')")
                await db.commit()
            columns = {row[1] for row in await (await db.execute("PRAGMA table_info(tickets)")).fetchall()}
            for column, definition in (("assigned_id", "INTEGER"), ("stage", "TEXT NOT NULL DEFAULT 'received'")):
                if column not in columns:
                    await db.execute(f"ALTER TABLE tickets ADD COLUMN {column} {definition}")
            await db.execute("""CREATE TABLE IF NOT EXISTS payout_accounts (
                guild_id INTEGER NOT NULL, developer_id INTEGER NOT NULL,
                bank TEXT NOT NULL, account TEXT NOT NULL, holder TEXT NOT NULL,
                updated_at TEXT NOT NULL, PRIMARY KEY(guild_id,developer_id))""")
            await db.execute("""CREATE TABLE IF NOT EXISTS commission_reviews (
                guild_id INTEGER NOT NULL, ticket_id INTEGER NOT NULL,
                owner_id INTEGER NOT NULL, developer_id INTEGER NOT NULL, field TEXT NOT NULL,
                requested_at TEXT NOT NULL, prompted_at TEXT,
                rating INTEGER CHECK(rating BETWEEN 1 AND 5), body TEXT,
                submitted_at TEXT, channel_id INTEGER, message_id INTEGER, published_at TEXT,
                PRIMARY KEY(guild_id,ticket_id))""")
            await db.execute("""CREATE TABLE IF NOT EXISTS commission_clients (
                guild_id INTEGER NOT NULL, owner_id INTEGER NOT NULL, retry_at INTEGER DEFAULT 0,
                PRIMARY KEY(guild_id,owner_id))""")
            await db.execute("""INSERT OR IGNORE INTO commission_clients (guild_id,owner_id)
                SELECT DISTINCT guild_id,owner_id FROM commission_reviews
                WHERE submitted_at IS NOT NULL AND rating BETWEEN 1 AND 5""")
            review_columns = {row[1] for row in await (await db.execute('PRAGMA table_info(commission_reviews)')).fetchall()}
            if 'receipt_at' not in review_columns:
                await db.execute('ALTER TABLE commission_reviews ADD COLUMN receipt_at TEXT')
                # Earlier releases already acknowledged these publicly. Only new
                # submissions should notify developers when this version starts.
                await db.execute('UPDATE commission_reviews SET receipt_at=published_at WHERE published_at IS NOT NULL')
            await db.commit()
        if os.name == "posix":
            self.path.chmod(0o600)

    async def get(self, guild_id, key, default=None):
        async with self.connect() as db:
            row = await (await db.execute(
                "SELECT value FROM settings WHERE guild_id=? AND key=?", (guild_id, key))).fetchone()
        return json.loads(row[0]) if row else default

    async def set(self, guild_id, key, value):
        async with self.connect() as db:
            await db.execute("INSERT INTO settings VALUES (?,?,?) ON CONFLICT(guild_id,key) "
                             "DO UPDATE SET value=excluded.value", (guild_id, key, json.dumps(value)))
            await db.commit()

    async def active(self, guild_id, owner_id, kind):
        async with self.connect() as db:
            row = await (await db.execute(
                "SELECT * FROM tickets WHERE guild_id=? AND owner_id=? AND kind=? "
                "AND state IN ('creating','open')", (guild_id, owner_id, kind))).fetchone()
        return dict(row) if row else None

    async def reserve(self, guild_id, owner_id, kind, fields, *, assigned_id=None):
        async with self.connect() as db:
            cursor = await db.execute(
                "INSERT INTO tickets(guild_id,owner_id,kind,fields,created_at,updated_at,assigned_id,stage) VALUES (?,?,?,?,?,?,?,?)",
                (guild_id, owner_id, kind, json.dumps(fields, ensure_ascii=False), utcnow(), utcnow(),
                 assigned_id, "assigned" if assigned_id else "received"))
            await db.commit()
            return await self.ticket(cursor.lastrowid, guild_id)

    async def ticket(self, ticket_id, guild_id):
        async with self.connect() as db:
            row = await (await db.execute("SELECT * FROM tickets WHERE id=? AND guild_id=?",
                                         (ticket_id, guild_id))).fetchone()
        return dict(row) if row else None

    async def channel_ticket(self, guild_id, channel_id):
        async with self.connect() as db:
            row = await (await db.execute("SELECT * FROM tickets WHERE guild_id=? AND channel_id=?",
                                         (guild_id, channel_id))).fetchone()
        return dict(row) if row else None

    async def tickets(self, guild_id, state):
        async with self.connect() as db:
            rows = await (await db.execute("SELECT * FROM tickets WHERE guild_id=? AND state=?",
                                          (guild_id, state))).fetchall()
        return [dict(row) for row in rows]

    async def approvals(self, guild_id):
        async with self.connect() as db:
            rows = await (await db.execute(
                "SELECT * FROM tickets WHERE guild_id=? AND state='open' AND decision='approving'",
                (guild_id,))).fetchall()
        return [dict(row) for row in rows]

    async def replace_requester(self, guild_id, ticket, target_id):
        """Change only the confirmed open ticket. Retain its stage and assigned artist."""
        async with self.connect() as db:
            cursor = await db.execute(
                """UPDATE tickets SET owner_id=?, updated_at=?
                   WHERE guild_id=? AND id=? AND channel_id=? AND kind='commission'
                   AND state='open' AND stage=? AND owner_id=? AND updated_at=?
                   AND NOT EXISTS (SELECT 1 FROM commission_reviews r
                       WHERE r.guild_id=tickets.guild_id AND r.ticket_id=tickets.id AND
                       (r.rating IS NOT NULL OR r.submitted_at IS NOT NULL OR r.published_at IS NOT NULL))""",
                (target_id, utcnow(), guild_id, ticket["id"], ticket["channel_id"],
                 ticket["stage"], ticket["owner_id"], ticket["updated_at"]))
            if cursor.rowcount != 1:
                raise RuntimeError("Requester change interrupted by a ticket update")
            # Keep the author of an unsubmitted request in step with the ticket,
            # even across a restart between this commit and the Discord prompt.
            await db.execute("""UPDATE commission_reviews SET owner_id=?, prompted_at=NULL, requested_at=?
                WHERE guild_id=? AND ticket_id=? AND rating IS NULL AND submitted_at IS NULL AND published_at IS NULL""",
                (target_id, utcnow(), guild_id, ticket["id"]))
            await db.commit()

    async def update_ticket(self, ticket_id, guild_id, **values):
        if not values or set(values) - {"channel_id", "state", "decision", "reviewer_id", "reason", "close_reason", "closed_by", "assigned_id", "stage"}:
            raise ValueError("Invalid ticket update")
        values["updated_at"] = utcnow()
        columns = ",".join(f"{key}=?" for key in values)
        async with self.connect() as db:
            await db.execute(f"UPDATE tickets SET {columns} WHERE id=? AND guild_id=?",
                             (*values.values(), ticket_id, guild_id))
            await db.commit()

    async def settings(self, guild_id):
        async with self.connect() as db:
            rows = await (await db.execute(
                "SELECT key,value FROM settings WHERE guild_id=?", (guild_id,))).fetchall()
        return {row["key"]: json.loads(row["value"]) for row in rows}

    async def account(self, guild_id, developer_id):
        async with self.connect() as db:
            row = await (await db.execute("SELECT * FROM payout_accounts WHERE guild_id=? AND developer_id=?",
                                         (guild_id, developer_id))).fetchone()
        return dict(row) if row else None

    async def save_account(self, guild_id, developer_id, bank, account, holder):
        async with self.connect() as db:
            await db.execute("INSERT INTO payout_accounts VALUES (?,?,?,?,?,?) "
                             "ON CONFLICT(guild_id,developer_id) DO UPDATE SET bank=excluded.bank, "
                             "account=excluded.account, holder=excluded.holder, updated_at=excluded.updated_at",
                             (guild_id, developer_id, bank, account, holder, utcnow()))
            await db.commit()

    async def delete_account(self, guild_id, developer_id):
        async with self.connect() as db:
            await db.execute("DELETE FROM payout_accounts WHERE guild_id=? AND developer_id=?", (guild_id, developer_id))
            await db.commit()

    async def request_review(self, guild_id, ticket):
        async with self.connect() as db:
            await db.execute("""INSERT INTO commission_reviews
                (guild_id,ticket_id,owner_id,developer_id,field,requested_at) VALUES (?,?,?,?,?,?)
                ON CONFLICT(guild_id,ticket_id) DO UPDATE SET
                  owner_id=excluded.owner_id, developer_id=excluded.developer_id,
                  requested_at=excluded.requested_at, prompted_at=NULL
                WHERE commission_reviews.rating IS NULL AND commission_reviews.submitted_at IS NULL
                  AND commission_reviews.published_at IS NULL
                  AND (commission_reviews.developer_id != excluded.developer_id
                       OR commission_reviews.owner_id != excluded.owner_id)""",
                (guild_id, ticket['id'], ticket['owner_id'], ticket['assigned_id'],
                 json.loads(ticket['fields'])['_field'], utcnow()))
            await db.commit()
        return await self.commission_review(guild_id, ticket['id'])

    async def commission_review(self, guild_id, ticket_id):
        async with self.connect() as db:
            row = await (await db.execute("SELECT * FROM commission_reviews WHERE guild_id=? AND ticket_id=?",
                                         (guild_id, ticket_id))).fetchone()
        return dict(row) if row else None

    async def submit_review(self, guild_id, ticket_id, rating, body, channel_id):
        async with self.connect() as db:
            cursor = await db.execute("""UPDATE commission_reviews
                SET rating=?,body=?,submitted_at=?,channel_id=?
                WHERE guild_id=? AND ticket_id=? AND rating IS NULL""",
                (rating, body, utcnow(), channel_id, guild_id, ticket_id))
            if cursor.rowcount:
                await db.execute("""INSERT OR IGNORE INTO commission_clients (guild_id,owner_id)
                    SELECT guild_id,owner_id FROM commission_reviews WHERE guild_id=? AND ticket_id=?""",
                    (guild_id, ticket_id))
            await db.commit()
            return cursor.rowcount == 1

    async def pending_clients(self, guild_id, *, owner_id=None):
        async with self.connect() as db:
            rows = await (await db.execute("""SELECT owner_id FROM commission_clients
                WHERE guild_id=? AND retry_at <= unixepoch() AND (? IS NULL OR owner_id=?)
                ORDER BY retry_at,owner_id LIMIT 20""", (guild_id, owner_id, owner_id))).fetchall()
        return [row[0] for row in rows]

    async def client_result(self, guild_id, owner_id, *, retry_at):
        async with self.connect() as db:
            await db.execute("""UPDATE commission_clients SET retry_at=?
                WHERE guild_id=? AND owner_id=? AND retry_at IS NOT NULL""", (retry_at, guild_id, owner_id))
            await db.commit()

    async def mark_review(self, guild_id, ticket_id, *, message_id=None):
        async with self.connect() as db:
            if message_id is None:
                await db.execute("UPDATE commission_reviews SET prompted_at=? WHERE guild_id=? AND ticket_id=?",
                                 (utcnow(), guild_id, ticket_id))
            else:
                await db.execute("UPDATE commission_reviews SET message_id=?,published_at=? WHERE guild_id=? AND ticket_id=?",
                                 (message_id, utcnow(), guild_id, ticket_id))
            await db.commit()

    async def pending_reviews(self, guild_id):
        # Reactivating a field must not publish previously archived reviews.
        since = await self.get(guild_id, MODELING_KEY + ":role")
        if not since:
            since = "" if await self.get(guild_id, MODELING_KEY) else None
        async with self.connect() as db:
            marks = ",".join("?" for _ in FIELDS)
            rows = await (await db.execute(f"""SELECT r.* FROM commission_reviews r JOIN tickets t
                ON t.guild_id=r.guild_id AND t.id=r.ticket_id WHERE r.guild_id=? AND r.field IN ({marks})
                AND (r.field != 'modeling' OR COALESCE(r.submitted_at, r.requested_at) >= ?) AND (
                  (r.rating IS NOT NULL AND (r.published_at IS NULL OR r.receipt_at IS NULL)) OR
                  (r.rating IS NULL AND r.prompted_at IS NULL AND t.stage='delivered'
                   AND t.state IN ('open','closed') AND t.assigned_id=r.developer_id))
                ORDER BY r.rating IS NULL, r.requested_at LIMIT 20""", (guild_id, *FIELDS, since))).fetchall()
        return [dict(row) for row in rows]

    async def mark_review_receipt(self, guild_id, ticket_id):
        async with self.connect() as db:
            await db.execute('UPDATE commission_reviews SET receipt_at=? WHERE guild_id=? AND ticket_id=?',
                             (utcnow(), guild_id, ticket_id))
            await db.commit()

    async def record_event(self, guild_id, key, sink, kind, body, when):
        async with self.connect() as db:
            result = await db.execute(
                "INSERT OR IGNORE INTO operations_log(guild_id,event_key,sink,kind,body,occurred_at) "
                "VALUES (?,?,?,?,?,?)", (guild_id, key, sink, kind, body, when))
            await db.commit()
            return result.rowcount == 1

    async def pending_events(self, guild_id, sink, limit=10):
        async with self.connect() as db:
            rows = await (await db.execute(
                "SELECT event_key,body,occurred_at FROM operations_log "
                "WHERE guild_id=? AND sink=? AND delivered_at IS NULL ORDER BY rowid LIMIT ?",
                (guild_id, sink, limit))).fetchall()
        return [dict(row) for row in rows]

    async def mark_delivered(self, guild_id, events):
        async with self.connect() as db:
            await db.executemany(
                "UPDATE operations_log SET delivered_at=? WHERE guild_id=? AND event_key=?",
                [(utcnow(), guild_id, event["event_key"]) for event in events])
            await db.commit()

    async def count_events(self, guild_id, kind, since):
        async with self.connect() as db:
            row = await (await db.execute(
                "SELECT COUNT(*) FROM operations_log WHERE guild_id=? AND kind=? AND occurred_at>=?",
                (guild_id, kind, since))).fetchone()
            return row[0]

    async def purge_delivered_events(self, guild_id, cutoff):
        async with self.connect() as db:
            await db.execute("DELETE FROM operations_log WHERE guild_id=? AND delivered_at<?", (guild_id, cutoff))
            await db.commit()
