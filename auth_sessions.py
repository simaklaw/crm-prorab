"""SQLite persistence helpers for server-side authentication sessions.

HTTP cookies, request handlers and transaction boundaries remain in server.py.
Every helper receives an existing connection; callers own successful mutations'
commit/rollback, except expired-session cleanup which preserves the historical
immediate-commit behavior of authentication lookup.
"""


def create_session(conn, user_id, token, created_at, expires_at):
    """Insert a session using the existing database schema."""
    conn.execute(
        "INSERT INTO sessions (token, user_id, created_at, expires_at) VALUES (?,?,?,?)",
        (token, user_id, created_at, expires_at),
    )


def load_session_user(conn, token):
    """Return the joined user/session row, deleting expired sessions fail-closed."""
    from auth import session_is_expired

    row = conn.execute(
        "SELECT u.*, s.expires_at AS session_expires_at FROM sessions s "
        "JOIN users u ON u.id = s.user_id WHERE s.token=?",
        (token,),
    ).fetchone()
    if row and session_is_expired(row["session_expires_at"]):
        conn.execute("DELETE FROM sessions WHERE token=?", (token,))
        conn.commit()
        return None
    return dict(row) if row else None


def revoke_session(conn, token):
    """Delete one server-side session; transaction commit belongs to caller."""
    conn.execute("DELETE FROM sessions WHERE token=?", (token,))


def revoke_user_sessions(conn, user_id):
    """Delete all sessions for one user; transaction commit belongs to caller."""
    conn.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
