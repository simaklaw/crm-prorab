"""Низкоуровневые операции подключения к SQLite.

Схема, миграции и бизнес-инициализация остаются в server.py на этом этапе:
этот модуль отвечает только за единообразную конфигурацию соединения.
"""
import sqlite3


def connect(db_path):
    """Открывает SQLite с настройками, обязательными для всех соединений приложения."""
    if db_path is None:
        raise ValueError("Путь к базе данных не задан")
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn
