"""Независимые криптографические и сериализационные примитивы авторизации.

HTTP-сессии, транзакции и проверка ролей остаются в server.py:
этот модуль не зависит от HTTP handler или SQLite.
"""
import hashlib
import hmac
from datetime import datetime, timezone


def hash_password(password, salt):
    """PBKDF2-HMAC-SHA256; формат совместим с существующими записями users."""
    return hashlib.pbkdf2_hmac(
        "sha256", password.encode(), bytes.fromhex(salt), 120_000
    ).hex()


def verify_password(password, salt, expected_hash):
    """Сравнение хеша без раннего выхода по содержимому."""
    return hmac.compare_digest(hash_password(password, salt), expected_hash)


def public_user(row):
    """Безопасное представление пользователя без salt/password_hash."""
    return {
        "id": row["id"],
        "username": row["username"],
        "name": row["name"],
        "role": row["role"],
        "company_id": row["company_id"],
    }


def session_is_expired(expires_at, now=None):
    """Проверяет срок сессии для ISO-строк и legacy datetime SQLite.

    Значения без часового пояса трактуются как UTC, поскольку все даты
    CRM хранятся в UTC. Некорректный срок блокирует сессию (fail closed).
    """
    if not expires_at:
        return True
    try:
        expiry = datetime.fromisoformat(str(expires_at).replace("Z", "+00:00"))
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=timezone.utc)
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        return expiry <= current
    except (TypeError, ValueError, OverflowError):
        return True
