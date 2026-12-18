import sqlite3
from datetime import datetime, timedelta, timezone

DB_PATH = "banya.db"

def _conn():
    return sqlite3.connect(DB_PATH)

def msk_today():
    return (datetime.now(timezone.utc) + timedelta(hours=3)).date().isoformat()

def init_db():
    conn = _conn()
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            full_name TEXT,
            wishes INTEGER DEFAULT 0,
            created_at TEXT
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS wishes_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            reason TEXT,
            given_by INTEGER,
            given_at TEXT
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS banyas (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            date TEXT,
            time TEXT,
            place TEXT,
            notes TEXT,
            created_by INTEGER,
            created_at TEXT,
            start_place TEXT DEFAULT 'Бутово',
            start_coords TEXT DEFAULT '55.542300,37.566500',
            dest_coords TEXT DEFAULT '54.802600,37.381510'
        )
    """)
    for col, default in [
        ("start_place", "'Бутово'"),
        ("start_coords", "'55.542300,37.566500'"),
        ("dest_coords", "'54.802600,37.381510'"),
    ]:
        try:
            cur.execute(f"ALTER TABLE banyas ADD COLUMN {col} TEXT DEFAULT {default}")
        except sqlite3.OperationalError:
            pass

    cur.execute("""
        CREATE TABLE IF NOT EXISTS quotes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            author_name TEXT,
            text TEXT,
            created_at TEXT
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS active_polls (
            poll_id TEXT PRIMARY KEY,
            created_at TEXT,
            processed INTEGER DEFAULT 0
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS poll_votes (
            poll_id TEXT,
            user_id INTEGER,
            option_id INTEGER,
            voted_at TEXT,
            PRIMARY KEY (poll_id, user_id)
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS shmot (
            week_key TEXT,
            slot INTEGER,
            user_id INTEGER,
            username TEXT,
            full_name TEXT,
            updated_at TEXT,
            PRIMARY KEY (week_key, slot)
        )
    """)
    conn.commit()
    conn.close()

def get_or_create_user(user_id: int, username, full_name):
    conn = _conn()
    cur = conn.cursor()
    cur.execute("SELECT user_id FROM users WHERE user_id = ?", (user_id,))
    if not cur.fetchone():
        cur.execute(
            "INSERT INTO users (user_id, username, full_name, wishes, created_at) VALUES (?, ?, ?, 0, ?)",
            (user_id, username, full_name, datetime.now().isoformat()),
        )
    else:
        cur.execute(
            "UPDATE users SET username = ?, full_name = ? WHERE user_id = ?",
            (username, full_name, user_id),
        )
    conn.commit()
    conn.close()

def get_user(user_id: int):
    conn = _conn()
    cur = conn.cursor()
    cur.execute("SELECT user_id, username, full_name, wishes FROM users WHERE user_id = ?", (user_id,))
    row = cur.fetchone()
    conn.close()
    return row

def get_user_by_username(username: str):
    conn = _conn()
    cur = conn.cursor()
    cur.execute(
        "SELECT user_id, username, full_name, wishes FROM users WHERE LOWER(username) = LOWER(?)",
        (username,),
    )
    row = cur.fetchone()
    conn.close()
    return row

def add_wish(user_id: int, reason: str, given_by: int):
    conn = _conn()
    cur = conn.cursor()
    cur.execute("UPDATE users SET wishes = wishes + 1 WHERE user_id = ?", (user_id,))
    cur.execute(
        "INSERT INTO wishes_log (user_id, reason, given_by, given_at) VALUES (?, ?, ?, ?)",
        (user_id, reason, given_by, datetime.now().isoformat()),
    )
    conn.commit()
    conn.close()

def remove_wish(user_id: int, reason: str, given_by: int):
    conn = _conn()
    cur = conn.cursor()
    cur.execute("SELECT wishes FROM users WHERE user_id = ?", (user_id,))
    row = cur.fetchone()
    if not row or row[0] <= 0:
        conn.close()
        return False
    cur.execute("UPDATE users SET wishes = wishes - 1 WHERE user_id = ?", (user_id,))
    cur.execute(
        "INSERT INTO wishes_log (user_id, reason, given_by, given_at) VALUES (?, ?, ?, ?)",
        (user_id, "[-] " + reason, given_by, datetime.now().isoformat()),
    )
    conn.commit()
    conn.close()
    return True

def get_all_users():
    conn = _conn()
    cur = conn.cursor()
    cur.execute("SELECT user_id, username, full_name, wishes FROM users ORDER BY wishes DESC")
    rows = cur.fetchall()
    conn.close()
    return rows

def add_banya(date: str, time_: str, place: str, notes: str, created_by: int,
              start_place: str = "Бутово",
              start_coords: str = "55.542300,37.566500",
              dest_coords: str = "54.802600,37.381510"):
    conn = _conn()
    cur = conn.cursor()
    cur.execute(
        """INSERT INTO banyas
           (date, time, place, notes, created_by, created_at, start_place, start_coords, dest_coords)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (date, time_, place, notes, created_by, datetime.now().isoformat(),
         start_place, start_coords, dest_coords),
    )
    conn.commit()
    conn.close()

def upsert_banya(date: str, time_: str, place: str, notes: str, created_by: int,
                 start_place: str = "Бутово",
                 start_coords: str = "55.542300,37.566500",
                 dest_coords: str = "54.802600,37.381510"):
    conn = _conn()
    cur = conn.cursor()
    cur.execute("DELETE FROM banyas WHERE date = ?", (date,))
    cur.execute(
        """INSERT INTO banyas
           (date, time, place, notes, created_by, created_at, start_place, start_coords, dest_coords)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (date, time_, place, notes, created_by, datetime.now().isoformat(),
         start_place, start_coords, dest_coords),
    )
    conn.commit()
    conn.close()

def delete_future_banyas():
    conn = _conn()
    cur = conn.cursor()
    today = msk_today()
    cur.execute("DELETE FROM banyas WHERE date >= ?", (today,))
    conn.commit()
    conn.close()

def get_next_banya():
    conn = _conn()
    cur = conn.cursor()
    today = msk_today()
    cur.execute(
        """SELECT id, date, time, place, notes, start_place, start_coords, dest_coords
           FROM banyas WHERE date >= ? ORDER BY date ASC, time ASC LIMIT 1""",
        (today,),
    )
    row = cur.fetchone()
    conn.close()
    return row

def save_poll(poll_id: str):
    conn = _conn()
    cur = conn.cursor()
    cur.execute(
        "INSERT OR REPLACE INTO active_polls (poll_id, created_at, processed) VALUES (?, ?, 0)",
        (poll_id, datetime.now().isoformat()),
    )
    conn.commit()
    conn.close()

def save_poll_vote(poll_id: str, user_id: int, option_id: int):
    conn = _conn()
    cur = conn.cursor()
    cur.execute(
        "INSERT OR REPLACE INTO poll_votes (poll_id, user_id, option_id, voted_at) VALUES (?, ?, ?, ?)",
        (poll_id, user_id, option_id, datetime.now().isoformat()),
    )
    conn.commit()
    conn.close()

def get_unprocessed_polls():
    conn = _conn()
    cur = conn.cursor()
    cur.execute("SELECT poll_id FROM active_polls WHERE processed = 0")
    rows = cur.fetchall()
    conn.close()
    return [r[0] for r in rows]

def get_poll_votes(poll_id: str):
    conn = _conn()
    cur = conn.cursor()
    cur.execute(
        "SELECT user_id, option_id FROM poll_votes WHERE poll_id = ? AND option_id IN (0, 4)",
        (poll_id,),
    )
    rows = cur.fetchall()
    conn.close()
    return rows

def mark_poll_processed(poll_id: str):
    conn = _conn()
    cur = conn.cursor()
    cur.execute("UPDATE active_polls SET processed = 1 WHERE poll_id = ?", (poll_id,))
    conn.commit()
    conn.close()

def add_quote(user_id: int, author_name: str, text: str):
    conn = _conn()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO quotes (user_id, author_name, text, created_at) VALUES (?, ?, ?, ?)",
        (user_id, author_name, text, datetime.now().isoformat()),
    )
    conn.commit()
    conn.close()

def get_random_quote():
    conn = _conn()
    cur = conn.cursor()
    cur.execute("SELECT author_name, text FROM quotes ORDER BY RANDOM() LIMIT 1")
    row = cur.fetchone()
    conn.close()
    return row

def get_quotes_count():
    conn = _conn()
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*) FROM quotes")
    row = cur.fetchone()
    conn.close()
    return row[0] if row else 0

def get_shmot(week_key: str):
    conn = _conn()
    cur = conn.cursor()
    cur.execute(
        "SELECT slot, user_id, username, full_name FROM shmot WHERE week_key = ? ORDER BY slot",
        (week_key,),
    )
    rows = cur.fetchall()
    conn.close()
    return rows

def set_shmot(week_key: str, slot: int, user_id: int, username, full_name):
    conn = _conn()
    cur = conn.cursor()
    cur.execute(
        "INSERT OR REPLACE INTO shmot (week_key, slot, user_id, username, full_name, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
        (week_key, slot, user_id, username, full_name, datetime.now().isoformat()),
    )
    conn.commit()
    conn.close()

def clear_shmot(week_key: str):
    conn = _conn()
    cur = conn.cursor()
    cur.execute("DELETE FROM shmot WHERE week_key = ?", (week_key,))
    conn.commit()
    conn.close()
