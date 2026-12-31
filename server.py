#!/usr/bin/env python3
"""Локальная веб-CRM для небольшой строительной компании.

Запуск: python -B server.py --host 127.0.0.1 --port 8765 --db ./demo.sqlite3
Деньги хранятся в копейках (INTEGER), количество — в тысячных долях (INTEGER).
Округление суммы строки до копеек выполняется только на сервере.
"""
import argparse
import base64
import csv
import hashlib
import html
import io
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import traceback
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
import urllib.error
import urllib.request

from db import connect as _connect_db
from stock_cost import issue_cost_split, allocate_return_cost, replay_cost_events
from auth import hash_password, public_user, verify_password
from auth_sessions import create_session, load_session_user, revoke_session, revoke_user_sessions
from finance import (
    amount_in_words, calculate_line_amount_kop as _calculate_line_amount_kop,
    fmt_money, fmt_signed_money,
)

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

DB_PATH = None  # устанавливается в make_server()
_write_lock = threading.Lock()

# Внешние числовые значения ограничены до преобразования в SQLite INTEGER.
MAX_QTY_MILLI = 10 ** 12       # 1 млрд единиц измерения
MAX_PRICE_KOP = 10 ** 12       # 10 млрд рублей за единицу
MAX_SQLITE_INT = 2 ** 63 - 1


@contextmanager
def write_transaction(conn):
    """Сериализованная транзакция записи вместе с обязательным событием аудита."""
    with _write_lock:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise


class ApiError(Exception):
    def __init__(self, status, message, **extra):
        super().__init__(message)
        self.status = status
        self.message = message
        self.extra = extra


# ---------- деньги и количества ----------

def parse_decimal(raw, field):
    if raw is None:
        raise ApiError(400, f"Поле «{field}» пустое")
    s = str(raw).strip().replace("\u00a0", "").replace(" ", "").replace(",", ".")
    if s == "":
        raise ApiError(400, f"Поле «{field}» пустое")
    try:
        d = Decimal(s)
    except InvalidOperation:
        raise ApiError(400, f"«{raw}» — не число в поле «{field}»")
    if not d.is_finite():
        raise ApiError(400, f"«{raw}» — не число в поле «{field}»")
    return d


def qty_to_milli(raw, field="Количество"):
    d = parse_decimal(raw, field)
    if d <= 0:
        raise ApiError(400, f"«{field}» должно быть больше нуля")
    if d.as_tuple().exponent < -3:
        raise ApiError(400, f"«{field}»: не более трёх знаков после запятой")
    if d > Decimal(MAX_QTY_MILLI) / 1000:
        raise ApiError(400, f"«{field}» превышает допустимый предел")
    return int(d * 1000)


def price_to_kop(raw, field="Цена"):
    d = parse_decimal(raw, field)
    if d <= 0:
        raise ApiError(400, f"«{field}» должна быть больше нуля (пустая цена не заменяется нулём)")
    if d.as_tuple().exponent < -2:
        raise ApiError(400, f"«{field}»: не более двух знаков после запятой (копейки)")
    if d > Decimal(MAX_PRICE_KOP) / 100:
        raise ApiError(400, f"«{field}» превышает допустимый предел")
    return int(d * 100)


def line_amount_kop(qty_milli, price_kop):
    try:
        return _calculate_line_amount_kop(qty_milli, price_kop, MAX_SQLITE_INT)
    except ValueError as exc:
        raise ApiError(400, str(exc)) from exc


def clean_norm_fields(body):
    """Опциональные код нормы (ФСНБ/ГЭСН) и её источник.

    Код не выдумывается и не проверяется против внешней базы в runtime:
    CRM только сохраняет то, что ввёл пользователь, и фиксирует источник,
    чтобы код можно было сверить с открытыми данными ФГИС ЦС.
    """
    code = str(body.get("norm_code") or "").strip()
    if len(code) > 40 or (code and not re.fullmatch(r"[A-Za-zА-Яа-я0-9][A-Za-zА-Яа-я0-9._\-/]*", code)):
        raise ApiError(400, "Код нормы: буквы, цифры и знаки .-_/ , не длиннее 40 символов")
    source = str(body.get("norm_source") or "").strip()
    if len(source) > 300:
        raise ApiError(400, "Источник нормы превышает 300 символов")
    if code and not source:
        raise ApiError(400, "Для кода нормы укажите источник (например, ФСНБ-2022, ФГИС ЦС)")
    return code, source


def fmt_qty(milli):
    d = (Decimal(milli) / 1000).normalize()
    s = format(d, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s.replace(".", ",")


def task_progress(plan_milli, accepted_milli, due_date):
    """Процент принятого объёма по плану задачи; исторические превышения ограничиваются 100%."""
    plan = max(0, int(plan_milli or 0))
    accepted = max(0, int(accepted_milli or 0))
    pct = round(min(accepted, plan) * 100.0 / plan, 1) if plan else 0.0
    today = datetime.now(timezone.utc).date().isoformat()
    overdue = bool(due_date and due_date < today and accepted < plan)
    return pct, overdue


def project_work_progress(conn, project_id):
    """Взвешенный прогресс назначенных задач по стоимости планового объёма."""
    rows = conn.execute(
        "SELECT t.plan_milli, e.price_kop, "
        "COALESCE(SUM(CASE WHEN r.status='accepted' "
        "THEN COALESCE(r.accepted_milli,0) ELSE 0 END),0) accepted_milli "
        "FROM tasks t JOIN estimate_items e ON e.id=t.estimate_item_id "
        "LEFT JOIN reports r ON r.task_id=t.id "
        "WHERE t.project_id=? GROUP BY t.id",
        (project_id,)).fetchall()
    planned_value = sum(max(0, int(r["plan_milli"])) * int(r["price_kop"]) for r in rows)
    accepted_value = sum(
        min(max(0, int(r["accepted_milli"] or 0)), max(0, int(r["plan_milli"])))
        * int(r["price_kop"]) for r in rows)
    return round(accepted_value * 100.0 / planned_value, 1) if planned_value else 0.0


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------- база ----------

SCHEMA = """
CREATE TABLE IF NOT EXISTS companies (
  id INTEGER PRIMARY KEY, name TEXT NOT NULL,
  inn TEXT NOT NULL DEFAULT '', customer_name TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL REFERENCES companies(id),
  username TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
  role TEXT NOT NULL CHECK (role IN ('owner','foreman')),
  salt TEXT NOT NULL, password_hash TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
  token TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS projects (
  id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL REFERENCES companies(id),
  name TEXT NOT NULL, address TEXT NOT NULL DEFAULT '',
  archived_at TEXT, archived_by INTEGER REFERENCES users(id),
  archive_reason TEXT NOT NULL DEFAULT '',
  UNIQUE (company_id, name)
);
CREATE TABLE IF NOT EXISTS project_members (
  company_id INTEGER NOT NULL REFERENCES companies(id),
  project_id INTEGER NOT NULL REFERENCES projects(id),
  user_id INTEGER NOT NULL REFERENCES users(id),
  assigned_by INTEGER REFERENCES users(id),
  created_at TEXT NOT NULL,
  PRIMARY KEY (project_id, user_id)
);
CREATE TABLE IF NOT EXISTS estimate_items (
  id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL REFERENCES projects(id),
  name TEXT NOT NULL, unit TEXT NOT NULL,
  qty_milli INTEGER NOT NULL CHECK (qty_milli > 0),
  price_kop INTEGER NOT NULL CHECK (price_kop > 0),
  source_row INTEGER, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS change_orders (
  id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL REFERENCES companies(id),
  project_id INTEGER NOT NULL REFERENCES projects(id),
  request_id TEXT NOT NULL, request_fingerprint TEXT NOT NULL,
  description TEXT NOT NULL, unit TEXT NOT NULL,
  qty_milli INTEGER NOT NULL CHECK (qty_milli > 0),
  request_comment TEXT NOT NULL DEFAULT '',
  requested_by INTEGER NOT NULL REFERENCES users(id),
  status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','approved','rejected')),
  created_at TEXT NOT NULL, decided_at TEXT,
  decided_by INTEGER REFERENCES users(id), decision_comment TEXT NOT NULL DEFAULT '',
  customer_confirmed INTEGER NOT NULL DEFAULT 0 CHECK (customer_confirmed IN (0,1)),
  customer_confirmation_ref TEXT NOT NULL DEFAULT '',
  approved_price_kop INTEGER,
  assignee_id INTEGER REFERENCES users(id), due_date TEXT,
  estimate_item_id INTEGER REFERENCES estimate_items(id),
  task_id INTEGER REFERENCES tasks(id),
  UNIQUE (project_id, request_id)
);
CREATE TABLE IF NOT EXISTS change_order_history (
  id INTEGER PRIMARY KEY, change_order_id INTEGER NOT NULL REFERENCES change_orders(id),
  company_id INTEGER NOT NULL REFERENCES companies(id), actor_id INTEGER NOT NULL REFERENCES users(id),
  actor_name TEXT NOT NULL DEFAULT '', event TEXT NOT NULL, details TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_change_orders_project ON change_orders(company_id, project_id, id);
CREATE INDEX IF NOT EXISTS ix_change_order_history ON change_order_history(change_order_id, id);
CREATE TABLE IF NOT EXISTS imports (
  id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL REFERENCES projects(id),
  fingerprint TEXT NOT NULL, filename TEXT NOT NULL, added INTEGER NOT NULL,
  created_at TEXT NOT NULL, UNIQUE (project_id, fingerprint)
);
CREATE TABLE IF NOT EXISTS tasks (
  id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL REFERENCES projects(id),
  estimate_item_id INTEGER NOT NULL REFERENCES estimate_items(id),
  assignee_id INTEGER NOT NULL REFERENCES users(id),
  due_date TEXT NOT NULL, plan_milli INTEGER NOT NULL CHECK (plan_milli > 0),
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reports (
  id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES tasks(id),
  author_id INTEGER NOT NULL REFERENCES users(id),
  qty_milli INTEGER NOT NULL CHECK (qty_milli > 0),
  comment TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'submitted' CHECK (status IN ('submitted','accepted','returned')),
  accepted_milli INTEGER, decision_comment TEXT NOT NULL DEFAULT '',
  invoiced_milli INTEGER NOT NULL DEFAULT 0,
  request_id TEXT,
  created_at TEXT NOT NULL, decided_at TEXT
);
CREATE TABLE IF NOT EXISTS work_material_norms (
  id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL REFERENCES companies(id),
  project_id INTEGER NOT NULL REFERENCES projects(id),
  estimate_item_id INTEGER NOT NULL REFERENCES estimate_items(id),
  material_id INTEGER NOT NULL REFERENCES materials(id),
  qty_per_unit_milli INTEGER NOT NULL CHECK (qty_per_unit_milli > 0),
  created_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  UNIQUE (estimate_item_id, material_id)
);
CREATE INDEX IF NOT EXISTS ix_work_material_norms_project
  ON work_material_norms(company_id, project_id, estimate_item_id);
CREATE TABLE IF NOT EXISTS report_material_usage (
  id INTEGER PRIMARY KEY, report_id INTEGER NOT NULL REFERENCES reports(id),
  material_id INTEGER NOT NULL REFERENCES materials(id),
  material_name_snapshot TEXT NOT NULL, material_unit_snapshot TEXT NOT NULL,
  norm_id_snapshot INTEGER, norm_qty_per_unit_milli_snapshot INTEGER,
  actual_qty_milli INTEGER CHECK (actual_qty_milli IS NULL OR actual_qty_milli > 0),
  created_at TEXT NOT NULL,
  UNIQUE (report_id, material_id)
);
CREATE INDEX IF NOT EXISTS ix_report_material_usage_report
  ON report_material_usage(report_id, material_id);
CREATE TABLE IF NOT EXISTS doc_batches (
  id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL REFERENCES projects(id),
  request_id TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS documents (
  id INTEGER PRIMARY KEY, batch_id INTEGER NOT NULL REFERENCES doc_batches(id),
  company_id INTEGER NOT NULL REFERENCES companies(id),
  project_id INTEGER NOT NULL REFERENCES projects(id),
  kind TEXT NOT NULL CHECK (kind IN ('act','invoice')),
  number TEXT NOT NULL, total_kop INTEGER NOT NULL, created_at TEXT NOT NULL,
  company_name_snapshot TEXT, company_inn_snapshot TEXT, customer_name_snapshot TEXT,
  project_name_snapshot TEXT, project_address_snapshot TEXT,
  status TEXT NOT NULL DEFAULT 'issued' CHECK (status IN ('issued','voided')),
  void_reason TEXT NOT NULL DEFAULT '', voided_at TEXT, voided_by INTEGER,
  UNIQUE (company_id, kind, number)
);
CREATE TABLE IF NOT EXISTS document_lines (
  id INTEGER PRIMARY KEY, document_id INTEGER NOT NULL REFERENCES documents(id),
  report_id INTEGER NOT NULL REFERENCES reports(id),
  description TEXT NOT NULL, unit TEXT NOT NULL,
  qty_milli INTEGER NOT NULL, price_kop INTEGER NOT NULL, amount_kop INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS price_book (
  id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL REFERENCES companies(id),
  name TEXT NOT NULL, unit TEXT NOT NULL,
  qty_milli INTEGER NOT NULL DEFAULT 1000 CHECK (qty_milli > 0),
  price_kop INTEGER NOT NULL CHECK (price_kop > 0),
  section TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL, UNIQUE (company_id, name, unit)
);
CREATE TABLE IF NOT EXISTS project_files (
  id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL REFERENCES projects(id),
  company_id INTEGER NOT NULL REFERENCES companies(id),
  kind TEXT NOT NULL CHECK (kind IN ('plan','model3d','photo','doc')),
  name TEXT NOT NULL, mime TEXT NOT NULL DEFAULT '',
  size_bytes INTEGER NOT NULL, data BLOB NOT NULL,
  created_by INTEGER, created_at TEXT NOT NULL,
  report_id INTEGER REFERENCES reports(id)
);
CREATE TABLE IF NOT EXISTS report_photo_batches (
  id INTEGER PRIMARY KEY, report_id INTEGER NOT NULL REFERENCES reports(id),
  request_id TEXT NOT NULL, fingerprint TEXT NOT NULL, created_at TEXT NOT NULL,
  UNIQUE (report_id, request_id)
);
CREATE TABLE IF NOT EXISTS snags (
  id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL REFERENCES projects(id),
  company_id INTEGER NOT NULL REFERENCES companies(id),
  file_id INTEGER NOT NULL REFERENCES project_files(id),
  x REAL NOT NULL CHECK (x >= 0 AND x <= 1), y REAL NOT NULL CHECK (y >= 0 AND y <= 1),
  title TEXT NOT NULL, comment TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','fixed','closed')),
  author_id INTEGER, author_name TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS shifts (
  id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL REFERENCES companies(id),
  project_id INTEGER NOT NULL REFERENCES projects(id),
  user_id INTEGER NOT NULL REFERENCES users(id),
  work_date TEXT NOT NULL, start_time TEXT NOT NULL DEFAULT '08:00',
  end_time TEXT NOT NULL DEFAULT '17:00', note TEXT NOT NULL DEFAULT '',
  created_by INTEGER, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS time_entries (
  id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL REFERENCES companies(id),
  project_id INTEGER NOT NULL REFERENCES projects(id),
  user_id INTEGER NOT NULL REFERENCES users(id),
  work_date TEXT NOT NULL, minutes INTEGER NOT NULL CHECK (minutes > 0),
  kind TEXT NOT NULL DEFAULT 'work' CHECK (kind IN ('work','break','travel','other','vacation','sick','dayoff')),
  note TEXT NOT NULL DEFAULT '', created_by INTEGER, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_events (
  id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL REFERENCES companies(id),
  actor_id INTEGER, actor_name TEXT NOT NULL DEFAULT '',
  action TEXT NOT NULL, entity TEXT NOT NULL DEFAULT '', entity_id INTEGER,
  project_id INTEGER, details TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS materials (
  id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL REFERENCES companies(id),
  project_id INTEGER NOT NULL REFERENCES projects(id),
  name TEXT NOT NULL, unit TEXT NOT NULL DEFAULT 'шт',
  min_qty_milli INTEGER NOT NULL DEFAULT 0 CHECK (min_qty_milli >= 0),
  created_at TEXT NOT NULL, UNIQUE (project_id, name, unit)
);
CREATE TABLE IF NOT EXISTS stock_moves (
  id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL REFERENCES companies(id),
  project_id INTEGER NOT NULL REFERENCES projects(id),
  material_id INTEGER NOT NULL REFERENCES materials(id),
  move_type TEXT NOT NULL CHECK (move_type IN ('in','out','return')),
  qty_milli INTEGER NOT NULL CHECK (qty_milli > 0),
  price_kop INTEGER NOT NULL DEFAULT 0 CHECK (price_kop >= 0),
  comment TEXT NOT NULL DEFAULT '', created_by INTEGER, created_at TEXT NOT NULL,
  request_id TEXT, issued_to_user_id INTEGER REFERENCES users(id),
  reservation_id INTEGER REFERENCES stock_reservations(id),
  return_of_move_id INTEGER REFERENCES stock_moves(id)
);
CREATE TABLE IF NOT EXISTS stock_transfers (
  id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL REFERENCES companies(id),
  source_project_id INTEGER NOT NULL REFERENCES projects(id),
  destination_project_id INTEGER NOT NULL REFERENCES projects(id),
  source_material_id INTEGER NOT NULL REFERENCES materials(id),
  destination_material_id INTEGER NOT NULL REFERENCES materials(id),
  name_snapshot TEXT NOT NULL, unit_snapshot TEXT NOT NULL,
  qty_milli INTEGER NOT NULL CHECK (qty_milli > 0),
  unit_cost_kop INTEGER NOT NULL DEFAULT 0 CHECK (unit_cost_kop >= 0),
  total_cost_kop INTEGER NOT NULL DEFAULT 0 CHECK (total_cost_kop >= 0),
  status TEXT NOT NULL DEFAULT 'in_transit' CHECK (status IN ('in_transit','received')),
  request_id TEXT NOT NULL, request_fingerprint TEXT NOT NULL,
  comment TEXT NOT NULL DEFAULT '',
  created_by INTEGER NOT NULL REFERENCES users(id), created_at TEXT NOT NULL,
  received_by INTEGER REFERENCES users(id), received_at TEXT,
  UNIQUE (company_id, request_id)
);
CREATE TABLE IF NOT EXISTS stock_transfer_history (
  id INTEGER PRIMARY KEY, transfer_id INTEGER NOT NULL REFERENCES stock_transfers(id),
  company_id INTEGER NOT NULL REFERENCES companies(id), actor_id INTEGER NOT NULL REFERENCES users(id),
  actor_name TEXT NOT NULL DEFAULT '', event TEXT NOT NULL,
  details TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_stock_transfers_source ON stock_transfers(company_id, source_project_id, id);
CREATE INDEX IF NOT EXISTS ix_stock_transfers_destination ON stock_transfers(company_id, destination_project_id, status, id);
CREATE INDEX IF NOT EXISTS ix_stock_transfer_history ON stock_transfer_history(transfer_id, id);
CREATE TABLE IF NOT EXISTS stock_reservations (
  id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL REFERENCES companies(id),
  project_id INTEGER NOT NULL REFERENCES projects(id),
  material_id INTEGER NOT NULL REFERENCES materials(id),
  qty_milli INTEGER NOT NULL CHECK (qty_milli > 0),
  status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','released')),
  request_id TEXT NOT NULL, request_fingerprint TEXT NOT NULL,
  comment TEXT NOT NULL DEFAULT '',
  created_by INTEGER NOT NULL REFERENCES users(id), created_at TEXT NOT NULL,
  released_by INTEGER REFERENCES users(id), released_at TEXT,
  UNIQUE (company_id, request_id)
);
CREATE INDEX IF NOT EXISTS ix_stock_reservations_active
  ON stock_reservations(company_id, material_id, status);
CREATE TABLE IF NOT EXISTS invoice_payments (
  id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL REFERENCES companies(id),
  document_id INTEGER NOT NULL REFERENCES documents(id),
  amount_kop INTEGER NOT NULL CHECK (amount_kop > 0),
  paid_date TEXT NOT NULL, method TEXT NOT NULL DEFAULT 'bank'
    CHECK (method IN ('bank','cash','card')),
  comment TEXT NOT NULL DEFAULT '', created_by INTEGER, created_at TEXT NOT NULL,
  request_id TEXT
);
CREATE TABLE IF NOT EXISTS purchase_requests (
  id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL REFERENCES companies(id),
  project_id INTEGER NOT NULL REFERENCES projects(id),
  requested_by INTEGER NOT NULL REFERENCES users(id),
  status TEXT NOT NULL DEFAULT 'pending',
  need_by TEXT NOT NULL, comment TEXT NOT NULL DEFAULT '',
  decision_by INTEGER REFERENCES users(id), decided_at TEXT,
  decision_comment TEXT NOT NULL DEFAULT '',
  supplier TEXT NOT NULL DEFAULT '', supplier_id INTEGER REFERENCES suppliers(id), order_number TEXT NOT NULL DEFAULT '',
  expected_delivery TEXT, request_id TEXT, request_fingerprint TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS purchase_request_lines (
  id INTEGER PRIMARY KEY, request_id INTEGER NOT NULL REFERENCES purchase_requests(id),
  material_id INTEGER NOT NULL REFERENCES materials(id),
  name_snapshot TEXT NOT NULL, unit_snapshot TEXT NOT NULL,
  qty_milli INTEGER NOT NULL CHECK (qty_milli > 0),
  received_milli INTEGER NOT NULL DEFAULT 0 CHECK (received_milli >= 0),
  actual_price_kop INTEGER NOT NULL DEFAULT 0 CHECK (actual_price_kop >= 0),
  planned_price_kop INTEGER CHECK (planned_price_kop IS NULL OR planned_price_kop > 0)
);
CREATE TABLE IF NOT EXISTS purchase_deliveries (
  id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL REFERENCES companies(id),
  purchase_request_id INTEGER NOT NULL REFERENCES purchase_requests(id),
  delivery_ref TEXT NOT NULL, transport_cost_kop INTEGER NOT NULL DEFAULT 0 CHECK (transport_cost_kop >= 0),
  status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','allocated')),
  created_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL, allocated_at TEXT,
  UNIQUE(company_id, purchase_request_id, delivery_ref)
);
CREATE INDEX IF NOT EXISTS ix_purchase_deliveries_request
  ON purchase_deliveries(purchase_request_id, id);
CREATE TABLE IF NOT EXISTS purchase_receipts (
  id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL REFERENCES companies(id),
  request_id TEXT NOT NULL, fingerprint TEXT NOT NULL,
  purchase_request_id INTEGER NOT NULL REFERENCES purchase_requests(id),
  line_id INTEGER NOT NULL REFERENCES purchase_request_lines(id),
  stock_move_id INTEGER NOT NULL REFERENCES stock_moves(id),
  delivery_id INTEGER REFERENCES purchase_deliveries(id),
  qty_milli INTEGER NOT NULL, price_kop INTEGER NOT NULL, created_at TEXT NOT NULL,
  UNIQUE(company_id, request_id)
);
CREATE TABLE IF NOT EXISTS purchase_delivery_allocations (
  id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL REFERENCES companies(id),
  purchase_request_id INTEGER NOT NULL REFERENCES purchase_requests(id),
  delivery_id INTEGER NOT NULL REFERENCES purchase_deliveries(id),
  receipt_id INTEGER NOT NULL UNIQUE REFERENCES purchase_receipts(id),
  transport_cost_kop INTEGER NOT NULL CHECK (transport_cost_kop >= 0),
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_purchase_delivery_allocations_request
  ON purchase_delivery_allocations(purchase_request_id, delivery_id);
CREATE TABLE IF NOT EXISTS purchase_request_history (
  id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL REFERENCES companies(id),
  purchase_request_id INTEGER NOT NULL REFERENCES purchase_requests(id),
  actor_id INTEGER REFERENCES users(id), actor_name TEXT NOT NULL DEFAULT '',
  action TEXT NOT NULL, details_json TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS suppliers (
  id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL REFERENCES companies(id),
  name TEXT NOT NULL, name_key TEXT NOT NULL, inn TEXT NOT NULL DEFAULT '',
  contact_name TEXT NOT NULL DEFAULT '', phone TEXT NOT NULL DEFAULT '',
  email TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '',
  is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0,1)),
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  UNIQUE(company_id, name_key)
);
CREATE INDEX IF NOT EXISTS ix_suppliers_company ON suppliers(company_id, is_active, name);
CREATE TABLE IF NOT EXISTS purchase_documents (
  id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL REFERENCES companies(id),
  purchase_request_id INTEGER NOT NULL REFERENCES purchase_requests(id),
  purchase_receipt_id INTEGER REFERENCES purchase_receipts(id),
  file_id INTEGER NOT NULL UNIQUE REFERENCES project_files(id),
  doc_type TEXT NOT NULL CHECK (doc_type IN ('invoice','waybill','act','other')),
  created_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_purchase_documents_request
  ON purchase_documents(purchase_request_id, id);
CREATE INDEX IF NOT EXISTS ix_purchase_request_history
  ON purchase_request_history(purchase_request_id, id);
CREATE INDEX IF NOT EXISTS ix_tasks_project ON tasks(project_id);
CREATE INDEX IF NOT EXISTS ix_reports_task ON reports(task_id, status);
CREATE INDEX IF NOT EXISTS ix_items_project ON estimate_items(project_id);
CREATE INDEX IF NOT EXISTS ix_docs_project ON documents(project_id, kind);
CREATE INDEX IF NOT EXISTS ix_snags_file ON snags(file_id, status);
CREATE INDEX IF NOT EXISTS ix_audit_company ON audit_events(company_id, id);
CREATE INDEX IF NOT EXISTS ix_stock_moves_mat ON stock_moves(material_id, id);
CREATE INDEX IF NOT EXISTS ix_payments_doc ON invoice_payments(document_id, id);
CREATE INDEX IF NOT EXISTS ix_shifts_project ON shifts(project_id, work_date);
CREATE INDEX IF NOT EXISTS ix_time_project ON time_entries(project_id, work_date);
"""


_MIGRATIONS = [
    ("projects", "archived_at", "TEXT"),
    ("projects", "archived_by", "INTEGER REFERENCES users(id)"),
    ("projects", "archive_reason", "TEXT NOT NULL DEFAULT ''"),
    ("users", "is_active", "INTEGER NOT NULL DEFAULT 1"),
    ("reports", "decided_by", "INTEGER"),
    ("reports", "accepted_price_kop", "INTEGER"),
    ("reports", "accepted_name_snapshot", "TEXT"),
    ("reports", "accepted_unit_snapshot", "TEXT"),
    ("reports", "request_id", "TEXT"),
    ("reports", "work_date", "TEXT"),
    ("project_files", "report_id", "INTEGER REFERENCES reports(id)"),
    ("project_files", "upload_request_id", "TEXT"),
    ("documents", "company_name_snapshot", "TEXT"),
    ("documents", "company_inn_snapshot", "TEXT"),
    ("documents", "customer_name_snapshot", "TEXT"),
    ("documents", "project_name_snapshot", "TEXT"),
    ("documents", "project_address_snapshot", "TEXT"),
    ("documents", "period_start", "TEXT"),
    ("documents", "period_end", "TEXT"),
    ("documents", "status", "TEXT NOT NULL DEFAULT 'issued'"),
    ("documents", "void_reason", "TEXT NOT NULL DEFAULT ''"),
    ("documents", "voided_at", "TEXT"),
    ("documents", "voided_by", "INTEGER"),
    ("tasks", "start_date", "TEXT"),
    ("tasks", "depends_on_id", "INTEGER"),
    ("sessions", "expires_at", "TEXT NOT NULL DEFAULT ''"),
    ("stock_moves", "request_id", "TEXT"),
    ("stock_moves", "issued_to_user_id", "INTEGER REFERENCES users(id)"),
    ("invoice_payments", "request_id", "TEXT"),
    ("doc_batches", "request_fingerprint", "TEXT"),
    ("purchase_requests", "request_id", "TEXT"),
    ("purchase_requests", "request_fingerprint", "TEXT"),
    ("purchase_requests", "supplier_id", "INTEGER REFERENCES suppliers(id)"),
    ("purchase_receipts", "delivery_id", "INTEGER REFERENCES purchase_deliveries(id)"),
    ("purchase_request_lines", "planned_price_kop", "INTEGER"),
    ("stock_moves", "reservation_id", "INTEGER REFERENCES stock_reservations(id)"),
    ("stock_moves", "return_of_move_id", "INTEGER REFERENCES stock_moves(id)"),
    ("stock_moves", "cost_total_kop", "INTEGER"),
    ("stock_moves", "material_name_snapshot", "TEXT"),
    ("stock_moves", "unit_snapshot", "TEXT"),
    ("stock_moves", "recipient_name_snapshot", "TEXT"),
    ("stock_moves", "created_by_name_snapshot", "TEXT"),
    ("stock_moves", "project_name_snapshot", "TEXT"),
    ("stock_moves", "project_address_snapshot", "TEXT"),
    ("stock_reservations", "consumed_milli", "INTEGER NOT NULL DEFAULT 0"),
    ("stock_reservations", "close_reason", "TEXT NOT NULL DEFAULT ''"),
    ("stock_reservations", "task_id", "INTEGER REFERENCES tasks(id)"),
    ("change_order_history", "actor_name", "TEXT NOT NULL DEFAULT ''"),
]


def ensure_columns(conn):
    """Добавляет новые колонки в существующие базы (для старых demo.sqlite3)."""
    for table, col, ddl in _MIGRATIONS:
        cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]
        if col not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_purchase_supplier ON purchase_requests(company_id, supplier_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_project_files_report ON project_files(report_id, id)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_stock_moves_return_issue ON stock_moves(return_of_move_id, id)")
    # Старые сессии без срока: выдаём им срок 7 дней от создания, а не бессрочный вход.
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(sessions)")]
        if "expires_at" in cols:
            conn.execute("UPDATE sessions SET expires_at = datetime(created_at, '+7 days') "
                         "WHERE expires_at IS NULL OR expires_at = ''")
    except sqlite3.Error:
        pass
    # Старая таблица time_entries имела CHECK только work/break/travel/other.
    # SQLite не умеет ослаблять CHECK через ALTER — безопасно пересобираем таблицу с сохранением данных и индексов.
    try:
        row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='time_entries'").fetchone()
        if row and row["sql"] and "vacation" not in row["sql"]:
            conn.execute("PRAGMA foreign_keys = OFF")
            conn.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE time_entries_new (
                  id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL REFERENCES companies(id),
                  project_id INTEGER NOT NULL REFERENCES projects(id),
                  user_id INTEGER NOT NULL REFERENCES users(id),
                  work_date TEXT NOT NULL, minutes INTEGER NOT NULL CHECK (minutes > 0),
                  kind TEXT NOT NULL DEFAULT 'work' CHECK (kind IN ('work','break','travel','other','vacation','sick','dayoff')),
                  note TEXT NOT NULL DEFAULT '', created_by INTEGER, created_at TEXT NOT NULL
                );
                INSERT INTO time_entries_new SELECT * FROM time_entries;
                DROP TABLE time_entries;
                ALTER TABLE time_entries_new RENAME TO time_entries;
                CREATE INDEX IF NOT EXISTS ix_time_project ON time_entries(project_id, work_date);
                COMMIT;
            """)
            conn.execute("PRAGMA foreign_keys = ON")
    except sqlite3.Error:
        try:
            conn.execute("PRAGMA foreign_keys = ON")
        except sqlite3.Error:
            pass
    conn.commit()


# Versioned migrations are applied after the one-time legacy compatibility bootstrap.
# Version 1 marks completion of historic column/table repairs.
# Version 2 creates the direct-expense ledger; future structural changes use version 3+.
def _migration_002_project_expenses(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS project_expenses (
            id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL REFERENCES companies(id),
            project_id INTEGER NOT NULL REFERENCES projects(id),
            expense_date TEXT NOT NULL, category TEXT NOT NULL,
            payee TEXT NOT NULL DEFAULT '',
            amount_kop INTEGER NOT NULL CHECK (amount_kop > 0),
            method TEXT NOT NULL DEFAULT 'bank' CHECK (method IN ('bank','cash','card','other')),
            comment TEXT NOT NULL DEFAULT '',
            created_by INTEGER NOT NULL REFERENCES users(id),
            created_by_name TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            request_id TEXT NOT NULL, request_fingerprint TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','voided')),
            void_reason TEXT NOT NULL DEFAULT '', voided_at TEXT,
            voided_by INTEGER REFERENCES users(id),
            UNIQUE (company_id, request_id)
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_project_expenses_project "
        "ON project_expenses(company_id, project_id, expense_date, id)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_project_expenses_status "
        "ON project_expenses(company_id, project_id, status)")
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS trg_project_expenses_no_delete
        BEFORE DELETE ON project_expenses
        BEGIN SELECT RAISE(ABORT, 'PROJECT_EXPENSE_IMMUTABLE'); END
    """)


def _migration_003_customer_advance_ledger(conn):
    """Отдельный неизменяемый регистр поступивших авансов, зачётов и возвратов."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS customer_advances (
            id INTEGER PRIMARY KEY,
            company_id INTEGER NOT NULL REFERENCES companies(id),
            project_id INTEGER NOT NULL REFERENCES projects(id),
            receipt_date TEXT NOT NULL,
            amount_kop INTEGER NOT NULL CHECK (amount_kop > 0),
            method TEXT NOT NULL DEFAULT 'bank' CHECK (method IN ('bank','cash','card','other')),
            comment TEXT NOT NULL DEFAULT '',
            created_by INTEGER NOT NULL REFERENCES users(id),
            created_by_name TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            request_id TEXT NOT NULL,
            request_fingerprint TEXT NOT NULL,
            UNIQUE (company_id, request_id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS customer_advance_allocations (
            id INTEGER PRIMARY KEY,
            company_id INTEGER NOT NULL REFERENCES companies(id),
            project_id INTEGER NOT NULL REFERENCES projects(id),
            advance_id INTEGER NOT NULL REFERENCES customer_advances(id),
            invoice_document_id INTEGER NOT NULL REFERENCES documents(id),
            amount_kop INTEGER NOT NULL CHECK (amount_kop > 0),
            allocated_date TEXT NOT NULL,
            comment TEXT NOT NULL DEFAULT '',
            created_by INTEGER NOT NULL REFERENCES users(id),
            created_by_name TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            request_id TEXT NOT NULL,
            request_fingerprint TEXT NOT NULL,
            UNIQUE (company_id, request_id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS customer_advance_refunds (
            id INTEGER PRIMARY KEY,
            company_id INTEGER NOT NULL REFERENCES companies(id),
            project_id INTEGER NOT NULL REFERENCES projects(id),
            advance_id INTEGER NOT NULL REFERENCES customer_advances(id),
            refund_date TEXT NOT NULL,
            amount_kop INTEGER NOT NULL CHECK (amount_kop > 0),
            method TEXT NOT NULL DEFAULT 'bank' CHECK (method IN ('bank','cash','card','other')),
            comment TEXT NOT NULL DEFAULT '',
            created_by INTEGER NOT NULL REFERENCES users(id),
            created_by_name TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            request_id TEXT NOT NULL,
            request_fingerprint TEXT NOT NULL,
            UNIQUE (company_id, request_id)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS ix_customer_advances_project ON customer_advances(company_id, project_id, receipt_date, id)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_customer_advance_allocations_invoice ON customer_advance_allocations(company_id, invoice_document_id, id)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_customer_advance_allocations_advance ON customer_advance_allocations(company_id, advance_id, id)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_customer_advance_refunds_advance ON customer_advance_refunds(company_id, advance_id, id)")
    for table, label in (
        ("customer_advances", "CUSTOMER_ADVANCE_IMMUTABLE"),
        ("customer_advance_allocations", "CUSTOMER_ADVANCE_ALLOCATION_IMMUTABLE"),
        ("customer_advance_refunds", "CUSTOMER_ADVANCE_REFUND_IMMUTABLE"),
    ):
        conn.execute(
            f"CREATE TRIGGER IF NOT EXISTS trg_{table}_no_update "
            f"BEFORE UPDATE ON {table} BEGIN SELECT RAISE(ABORT, '{label}'); END")
        conn.execute(
            f"CREATE TRIGGER IF NOT EXISTS trg_{table}_no_delete "
            f"BEFORE DELETE ON {table} BEGIN SELECT RAISE(ABORT, '{label}'); END")
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS trg_customer_advance_allocation_validate
        BEFORE INSERT ON customer_advance_allocations
        WHEN NOT EXISTS (
            SELECT 1 FROM customer_advances a
            JOIN documents d ON d.id=NEW.invoice_document_id
            JOIN projects p ON p.id=NEW.project_id
            WHERE a.id=NEW.advance_id
              AND a.company_id=NEW.company_id AND a.project_id=NEW.project_id
              AND d.company_id=NEW.company_id AND d.project_id=NEW.project_id
              AND d.kind='invoice' AND d.status='issued'
              AND p.archived_at IS NULL
        )
        BEGIN SELECT RAISE(ABORT, 'CUSTOMER_ADVANCE_ALLOCATION_SCOPE'); END
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS trg_customer_advance_receipt_archived
        BEFORE INSERT ON customer_advances
        WHEN EXISTS (SELECT 1 FROM projects WHERE id=NEW.project_id
                     AND company_id=NEW.company_id AND archived_at IS NOT NULL)
        BEGIN SELECT RAISE(ABORT, 'PROJECT_ARCHIVED'); END
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS trg_customer_advance_refund_archived
        BEFORE INSERT ON customer_advance_refunds
        WHEN EXISTS (SELECT 1 FROM projects WHERE id=NEW.project_id
                     AND company_id=NEW.company_id AND archived_at IS NOT NULL)
        BEGIN SELECT RAISE(ABORT, 'PROJECT_ARCHIVED'); END
    """)


def _migration_004_customer_advance_allocation_reversals(conn):
    """Append-only сторно ошибочных зачётов авансов заказчика."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS customer_advance_allocation_reversals (
            id INTEGER PRIMARY KEY,
            company_id INTEGER NOT NULL REFERENCES companies(id),
            project_id INTEGER NOT NULL REFERENCES projects(id),
            allocation_id INTEGER NOT NULL REFERENCES customer_advance_allocations(id),
            amount_kop INTEGER NOT NULL CHECK (amount_kop > 0),
            reversal_date TEXT NOT NULL,
            reason TEXT NOT NULL,
            created_by INTEGER NOT NULL REFERENCES users(id),
            created_by_name TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            request_id TEXT NOT NULL,
            request_fingerprint TEXT NOT NULL,
            UNIQUE (company_id, request_id)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS ix_customer_advance_reversals_allocation ON customer_advance_allocation_reversals(company_id, allocation_id, id)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_customer_advance_reversals_project ON customer_advance_allocation_reversals(company_id, project_id, reversal_date, id)")
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS trg_customer_advance_reversal_validate
        BEFORE INSERT ON customer_advance_allocation_reversals
        WHEN NOT EXISTS (
            SELECT 1 FROM customer_advance_allocations a
            JOIN customer_advances ca ON ca.id=a.advance_id
            JOIN documents d ON d.id=a.invoice_document_id
            JOIN projects p ON p.id=a.project_id
            WHERE a.id=NEW.allocation_id
              AND a.company_id=NEW.company_id AND a.project_id=NEW.project_id
              AND ca.company_id=NEW.company_id AND ca.project_id=NEW.project_id
              AND d.company_id=NEW.company_id AND d.project_id=NEW.project_id
              AND d.kind='invoice' AND d.status='issued'
              AND p.archived_at IS NULL
        )
        BEGIN SELECT RAISE(ABORT, 'CUSTOMER_ADVANCE_REVERSAL_SCOPE'); END
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS trg_customer_advance_reversal_amount
        BEFORE INSERT ON customer_advance_allocation_reversals
        WHEN NEW.amount_kop + COALESCE((
            SELECT SUM(amount_kop) FROM customer_advance_allocation_reversals
            WHERE allocation_id=NEW.allocation_id
        ),0) > COALESCE((
            SELECT amount_kop FROM customer_advance_allocations WHERE id=NEW.allocation_id
        ),0)
        BEGIN SELECT RAISE(ABORT, 'CUSTOMER_ADVANCE_REVERSAL_AMOUNT'); END
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS trg_customer_advance_reversal_no_update
        BEFORE UPDATE ON customer_advance_allocation_reversals
        BEGIN SELECT RAISE(ABORT, 'CUSTOMER_ADVANCE_REVERSAL_IMMUTABLE'); END
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS trg_customer_advance_reversal_no_delete
        BEFORE DELETE ON customer_advance_allocation_reversals
        BEGIN SELECT RAISE(ABORT, 'CUSTOMER_ADVANCE_REVERSAL_IMMUTABLE'); END
    """)


def _migration_005_session_token_hash(conn):
    """Replace plaintext session tokens with SHA-256 digests and invalidate old sessions."""
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(sessions)")}
    if "token_hash" in columns and "token" not in columns:
        return
    conn.execute("""
        CREATE TABLE sessions_new (
            token_hash TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id),
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL DEFAULT ''
        )
    """)
    # Existing raw tokens are intentionally not migrated: every pre-v5 session
    # is invalidated so no plaintext bearer token survives in the active DB.
    conn.execute("DROP TABLE sessions")
    conn.execute("ALTER TABLE sessions_new RENAME TO sessions")


def _migration_006_stock_cost_events(conn):
    """Create the append-only cost-event ledger; existing stock history is not guessed/backfilled."""
    conn.execute("""
        CREATE TABLE stock_cost_events (
            id INTEGER PRIMARY KEY,
            company_id INTEGER NOT NULL REFERENCES companies(id),
            project_id INTEGER NOT NULL REFERENCES projects(id),
            material_id INTEGER NOT NULL REFERENCES materials(id),
            event_type TEXT NOT NULL CHECK (event_type IN (
                'opening_unknown', 'receipt', 'issue', 'return',
                'transfer_out', 'transfer_in', 'freight_adjustment',
                'inventory_adjustment', 'reversal'
            )),
            qty_delta_milli INTEGER NOT NULL DEFAULT 0,
            unknown_qty_delta_milli INTEGER NOT NULL DEFAULT 0,
            cost_delta_kop INTEGER,
            effective_at TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            source_type TEXT NOT NULL,
            source_id INTEGER NOT NULL CHECK (source_id > 0),
            related_event_id INTEGER REFERENCES stock_cost_events(id),
            request_key TEXT NOT NULL,
            actor_id INTEGER REFERENCES users(id),
            actor_name_snapshot TEXT NOT NULL DEFAULT '',
            comment TEXT NOT NULL DEFAULT '',
            CHECK (
                unknown_qty_delta_milli = 0
                OR (
                    qty_delta_milli > 0
                    AND unknown_qty_delta_milli > 0
                    AND unknown_qty_delta_milli <= qty_delta_milli
                )
                OR (
                    qty_delta_milli < 0
                    AND unknown_qty_delta_milli < 0
                    AND unknown_qty_delta_milli >= qty_delta_milli
                )
            ),
            CHECK (
                cost_delta_kop IS NOT NULL
                OR qty_delta_milli = unknown_qty_delta_milli
            ),
            UNIQUE(company_id, request_key),
            UNIQUE(company_id, material_id, source_type, source_id, event_type)
        )
    """)
    conn.execute("""
        CREATE INDEX ix_stock_cost_events_replay
        ON stock_cost_events(company_id, material_id, effective_at, id)
    """)
    conn.execute("""
        CREATE INDEX ix_stock_cost_events_source
        ON stock_cost_events(company_id, source_type, source_id)
    """)
    conn.execute("""
        CREATE TRIGGER trg_stock_cost_events_no_update
        BEFORE UPDATE ON stock_cost_events
        BEGIN SELECT RAISE(ABORT, 'STOCK_COST_EVENT_IMMUTABLE'); END
    """)
    conn.execute("""
        CREATE TRIGGER trg_stock_cost_events_no_delete
        BEFORE DELETE ON stock_cost_events
        BEGIN SELECT RAISE(ABORT, 'STOCK_COST_EVENT_IMMUTABLE'); END
    """)
    conn.execute("""
        CREATE TRIGGER trg_stock_cost_events_no_archived_insert
        BEFORE INSERT ON stock_cost_events
        WHEN EXISTS (
            SELECT 1 FROM projects
            WHERE id=NEW.project_id AND company_id=NEW.company_id AND archived_at IS NOT NULL
        )
        BEGIN SELECT RAISE(ABORT, 'PROJECT_ARCHIVED'); END
    """)


def _migration_007_stock_inventory_adjustments(conn):
    """Add an immutable, auditable physical stock-count adjustment journal."""
    conn.execute("""
        CREATE TABLE stock_inventory_adjustments (
            id INTEGER PRIMARY KEY,
            company_id INTEGER NOT NULL REFERENCES companies(id),
            project_id INTEGER NOT NULL REFERENCES projects(id),
            material_id INTEGER NOT NULL REFERENCES materials(id),
            balance_before_milli INTEGER NOT NULL CHECK (balance_before_milli >= 0),
            counted_qty_milli INTEGER NOT NULL CHECK (counted_qty_milli >= 0),
            qty_delta_milli INTEGER NOT NULL CHECK (qty_delta_milli != 0),
            known_cost_delta_kop INTEGER,
            unknown_qty_delta_milli INTEGER NOT NULL DEFAULT 0,
            reason TEXT NOT NULL CHECK (length(trim(reason)) >= 3),
            comment TEXT NOT NULL DEFAULT '',
            request_id TEXT NOT NULL,
            request_fingerprint TEXT NOT NULL,
            actor_id INTEGER REFERENCES users(id),
            actor_name_snapshot TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            UNIQUE(company_id, request_id),
            CHECK (counted_qty_milli = balance_before_milli + qty_delta_milli),
            CHECK (
                (qty_delta_milli > 0 AND unknown_qty_delta_milli >= 0
                 AND unknown_qty_delta_milli <= qty_delta_milli)
                OR
                (qty_delta_milli < 0 AND unknown_qty_delta_milli <= 0
                 AND unknown_qty_delta_milli >= qty_delta_milli)
            ),
            CHECK (
                known_cost_delta_kop IS NOT NULL
                OR unknown_qty_delta_milli = qty_delta_milli
            ),
            CHECK (
                known_cost_delta_kop IS NULL
                OR (qty_delta_milli > 0 AND known_cost_delta_kop >= 0)
                OR (qty_delta_milli < 0 AND known_cost_delta_kop <= 0)
            )
        )
    """)
    conn.execute("""
        CREATE INDEX ix_stock_inventory_adjustments_material
        ON stock_inventory_adjustments(company_id, material_id, id)
    """)
    conn.execute("""
        CREATE TRIGGER trg_stock_inventory_adjustments_no_update
        BEFORE UPDATE ON stock_inventory_adjustments
        BEGIN SELECT RAISE(ABORT, 'STOCK_INVENTORY_ADJUSTMENT_IMMUTABLE'); END
    """)
    conn.execute("""
        CREATE TRIGGER trg_stock_inventory_adjustments_no_delete
        BEFORE DELETE ON stock_inventory_adjustments
        BEGIN SELECT RAISE(ABORT, 'STOCK_INVENTORY_ADJUSTMENT_IMMUTABLE'); END
    """)
    conn.execute("""
        CREATE TRIGGER trg_stock_inventory_adjustments_no_archived_insert
        BEFORE INSERT ON stock_inventory_adjustments
        WHEN EXISTS (
            SELECT 1 FROM projects
            WHERE id=NEW.project_id AND company_id=NEW.company_id AND archived_at IS NOT NULL
        )
        BEGIN SELECT RAISE(ABORT, 'PROJECT_ARCHIVED'); END
    """)


def _migration_008_executive_documents(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS executive_documents (
            id INTEGER PRIMARY KEY,
            company_id INTEGER NOT NULL REFERENCES companies(id),
            project_id INTEGER NOT NULL REFERENCES projects(id),
            doc_type TEXT NOT NULL CHECK (doc_type IN ('AOSR','AOOK')),
            doc_number TEXT NOT NULL DEFAULT '',
            document_date TEXT NOT NULL DEFAULT '',
            inspection_date TEXT NOT NULL DEFAULT '',
            work_name TEXT NOT NULL,
            work_location TEXT NOT NULL,
            project_document TEXT NOT NULL,
            materials_description TEXT NOT NULL DEFAULT '',
            quality_documents TEXT NOT NULL DEFAULT '',
            inspection_result TEXT NOT NULL DEFAULT '',
            subsequent_work TEXT NOT NULL DEFAULT '',
            participants_json TEXT NOT NULL DEFAULT '[]',
            attachments_json TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','voided')),
            request_id TEXT NOT NULL,
            request_fingerprint TEXT NOT NULL,
            created_by INTEGER NOT NULL REFERENCES users(id),
            created_by_name TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            void_reason TEXT NOT NULL DEFAULT '',
            UNIQUE(company_id, request_id)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS ix_executive_documents_project ON executive_documents(company_id, project_id, doc_type, id)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS executive_document_events (
            id INTEGER PRIMARY KEY,
            company_id INTEGER NOT NULL,
            project_id INTEGER NOT NULL,
            document_id INTEGER NOT NULL REFERENCES executive_documents(id),
            event TEXT NOT NULL,
            details TEXT NOT NULL DEFAULT '',
            actor_id INTEGER REFERENCES users(id),
            actor_name TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS trg_executive_document_no_delete
        BEFORE DELETE ON executive_documents
        BEGIN SELECT RAISE(ABORT, 'EXECUTIVE_DOCUMENT_IMMUTABLE'); END
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS trg_executive_document_event_no_update
        BEFORE UPDATE ON executive_document_events
        BEGIN SELECT RAISE(ABORT, 'EXECUTIVE_EVENT_IMMUTABLE'); END
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS trg_executive_document_event_no_delete
        BEFORE DELETE ON executive_document_events
        BEGIN SELECT RAISE(ABORT, 'EXECUTIVE_EVENT_IMMUTABLE'); END
    """)


def _migration_009_executive_document_versions(conn):
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(executive_documents)").fetchall()}
    if "version" not in columns:
        conn.execute("ALTER TABLE executive_documents ADD COLUMN version INTEGER NOT NULL DEFAULT 1")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS executive_document_versions (
            id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL, project_id INTEGER NOT NULL,
            document_id INTEGER NOT NULL REFERENCES executive_documents(id),
            version INTEGER NOT NULL, snapshot_json TEXT NOT NULL, change_summary TEXT NOT NULL DEFAULT '',
            request_id TEXT NOT NULL, request_fingerprint TEXT NOT NULL,
            actor_id INTEGER REFERENCES users(id), actor_name TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL, UNIQUE(document_id, version), UNIQUE(company_id, request_id)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS ix_executive_document_versions_doc ON executive_document_versions(company_id, document_id, version)")
    for row in conn.execute("SELECT * FROM executive_documents").fetchall():
        snapshot = {key: row[key] for key in (
            "doc_type", "doc_number", "document_date", "inspection_date", "work_name",
            "work_location", "project_document", "materials_description", "quality_documents",
            "inspection_result", "subsequent_work", "participants_json", "attachments_json",
            "status", "void_reason")}
        request_id = "migration-v1-" + str(row["id"])
        fingerprint = hashlib.sha256(json.dumps(snapshot, ensure_ascii=False, sort_keys=True,
            separators=(",", ":")).encode("utf-8")).hexdigest()
        conn.execute(
            "INSERT OR IGNORE INTO executive_document_versions "
            "(company_id, project_id, document_id, version, snapshot_json, change_summary, "
            "request_id, request_fingerprint, actor_id, actor_name, created_at) "
            "VALUES (?,?,?,?,?,'Исходная редакция до включения версионирования',?,?,?,?,?)",
            (row["company_id"], row["project_id"], row["id"], 1,
             json.dumps(snapshot, ensure_ascii=False), request_id, fingerprint,
             row["created_by"], row["created_by_name"], row["created_at"]))
    conn.execute("""CREATE TRIGGER IF NOT EXISTS trg_executive_document_version_no_update
        BEFORE UPDATE ON executive_document_versions
        BEGIN SELECT RAISE(ABORT, 'EXECUTIVE_VERSION_IMMUTABLE'); END""")
    conn.execute("""CREATE TRIGGER IF NOT EXISTS trg_executive_document_version_no_delete
        BEFORE DELETE ON executive_document_versions
        BEGIN SELECT RAISE(ABORT, 'EXECUTIVE_VERSION_IMMUTABLE'); END""")


def _migration_010_aook_payload(conn):
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(executive_documents)").fetchall()}
    if "aook_data_json" not in columns:
        conn.execute("ALTER TABLE executive_documents ADD COLUMN aook_data_json TEXT NOT NULL DEFAULT '{}'")


def _migration_011_construction_journals(conn):
    statements = (
        """CREATE TABLE IF NOT EXISTS construction_journals (
            id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL, project_id INTEGER NOT NULL,
            journal_number TEXT NOT NULL,
            construction_type TEXT NOT NULL CHECK(construction_type IN ('construction','reconstruction','capital_repair')),
            start_date TEXT NOT NULL, end_date TEXT NOT NULL DEFAULT '',
            permit_number TEXT NOT NULL DEFAULT '', permit_date TEXT NOT NULL DEFAULT '',
            parties_json TEXT NOT NULL DEFAULT '{}',
            status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','closed')),
            mode TEXT NOT NULL DEFAULT 'paper_working' CHECK(mode='paper_working'),
            request_id TEXT NOT NULL, request_fingerprint TEXT NOT NULL,
            created_by INTEGER NOT NULL, created_by_name TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,
            UNIQUE(company_id, request_id), UNIQUE(company_id, project_id, journal_number)
        )""",
        """CREATE TABLE IF NOT EXISTS construction_journal_entries (
            id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL, project_id INTEGER NOT NULL,
            journal_id INTEGER NOT NULL REFERENCES construction_journals(id),
            section_no INTEGER NOT NULL CHECK(section_no IN (1,2,3,5)),
            entry_date TEXT NOT NULL, payload_json TEXT NOT NULL,
            correction_of_id INTEGER REFERENCES construction_journal_entries(id),
            correction_reason TEXT NOT NULL DEFAULT '', request_id TEXT NOT NULL,
            request_fingerprint TEXT NOT NULL, created_by INTEGER NOT NULL,
            created_by_name TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,
            UNIQUE(company_id, request_id)
        )""",
        """CREATE TABLE IF NOT EXISTS construction_journal_events (
            id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL, project_id INTEGER NOT NULL,
            journal_id INTEGER NOT NULL REFERENCES construction_journals(id),
            event TEXT NOT NULL, details TEXT NOT NULL DEFAULT '',
            actor_id INTEGER NOT NULL, actor_name TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL
        )""",
        "CREATE INDEX IF NOT EXISTS idx_construction_journals_project ON construction_journals(company_id, project_id, id)",
        "CREATE INDEX IF NOT EXISTS idx_construction_journal_entries_journal ON construction_journal_entries(company_id, journal_id, section_no, entry_date, id)",
        """CREATE TRIGGER IF NOT EXISTS trg_construction_journal_entries_no_update
            BEFORE UPDATE ON construction_journal_entries
            BEGIN SELECT RAISE(ABORT, 'CONSTRUCTION_JOURNAL_ENTRY_IMMUTABLE'); END""",
        """CREATE TRIGGER IF NOT EXISTS trg_construction_journal_entries_no_delete
            BEFORE DELETE ON construction_journal_entries
            BEGIN SELECT RAISE(ABORT, 'CONSTRUCTION_JOURNAL_ENTRY_IMMUTABLE'); END""",
        """CREATE TRIGGER IF NOT EXISTS trg_construction_journal_events_no_update
            BEFORE UPDATE ON construction_journal_events
            BEGIN SELECT RAISE(ABORT, 'CONSTRUCTION_JOURNAL_EVENT_IMMUTABLE'); END""",
        """CREATE TRIGGER IF NOT EXISTS trg_construction_journal_events_no_delete
            BEFORE DELETE ON construction_journal_events
            BEGIN SELECT RAISE(ABORT, 'CONSTRUCTION_JOURNAL_EVENT_IMMUTABLE'); END""",
    )
    for statement in statements:
        conn.execute(statement)


def _migration_012_construction_journal_title_versions(conn):
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(construction_journals)").fetchall()}
    additions = (
        ("title_version", "INTEGER NOT NULL DEFAULT 1"),
        ("actual_end_date", "TEXT NOT NULL DEFAULT ''"),
        ("closed_at", "TEXT NOT NULL DEFAULT ''"),
        ("closed_by", "INTEGER NOT NULL DEFAULT 0"),
        ("closed_by_name", "TEXT NOT NULL DEFAULT ''"),
        ("close_reason", "TEXT NOT NULL DEFAULT ''"),
    )
    for column, ddl in additions:
        if column not in columns:
            conn.execute(f"ALTER TABLE construction_journals ADD COLUMN {column} {ddl}")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS construction_journal_title_versions (
            id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL, project_id INTEGER NOT NULL,
            journal_id INTEGER NOT NULL REFERENCES construction_journals(id),
            version INTEGER NOT NULL, snapshot_json TEXT NOT NULL, change_summary TEXT NOT NULL DEFAULT '',
            request_id TEXT NOT NULL, request_fingerprint TEXT NOT NULL,
            actor_id INTEGER NOT NULL, actor_name TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,
            UNIQUE(journal_id, version), UNIQUE(company_id, request_id)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS ix_construction_journal_title_versions_journal "
                 "ON construction_journal_title_versions(company_id, journal_id, version)")
    conn.execute("""CREATE TRIGGER IF NOT EXISTS trg_construction_journal_title_version_no_update
        BEFORE UPDATE ON construction_journal_title_versions
        BEGIN SELECT RAISE(ABORT, 'CONSTRUCTION_JOURNAL_TITLE_VERSION_IMMUTABLE'); END""")
    conn.execute("""CREATE TRIGGER IF NOT EXISTS trg_construction_journal_title_version_no_delete
        BEFORE DELETE ON construction_journal_title_versions
        BEGIN SELECT RAISE(ABORT, 'CONSTRUCTION_JOURNAL_TITLE_VERSION_IMMUTABLE'); END""")
    for row in conn.execute("SELECT * FROM construction_journals").fetchall():
        snapshot = {key: row[key] for key in (
            "journal_number", "construction_type", "start_date", "end_date",
            "permit_number", "permit_date", "parties_json", "status", "mode")}
        request_id = "journal-title-v1-" + str(row["id"])
        fingerprint = hashlib.sha256(json.dumps(
            snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        conn.execute(
            "INSERT OR IGNORE INTO construction_journal_title_versions "
            "(company_id, project_id, journal_id, version, snapshot_json, change_summary, "
            "request_id, request_fingerprint, actor_id, actor_name, created_at) "
            "VALUES (?,?,?,?,?,'Исходная редакция титульных сведений',?,?,?,?,?)",
            (row["company_id"], row["project_id"], row["id"], 1,
             json.dumps(snapshot, ensure_ascii=False), request_id, fingerprint,
             row["created_by"], row["created_by_name"], row["created_at"]))


def _migration_013_normative_rate_codes(conn):
    """Коды норм (ФСНБ/ГЭСН) и источник для справочника расценок и сметы.

    Поля опциональны: существующие позиции компании не получают выдуманных
    кодов. Источник фиксируется текстом, чтобы код нормы можно было сверить
    с первоисточником (открытые данные ФГИС ЦС), а не с пересказом.
    """
    for table in ("price_book", "estimate_items"):
        columns = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        for column, ddl in (
            ("norm_code", "TEXT NOT NULL DEFAULT ''"),
            ("norm_source", "TEXT NOT NULL DEFAULT ''"),
        ):
            if column not in columns:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_price_book_norm_code "
        "ON price_book(company_id, norm_code)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_estimate_items_norm_code "
        "ON estimate_items(norm_code)")


def _migration_014_c13_4_stable_identifiers(conn):
    """Раздельные внешние GUID объекта и стабильные CRM UUID документов/записей."""
    for table, additions in (
        ("projects", (
            ("c13_4_permanent_object_id", "TEXT NOT NULL DEFAULT ''"),
            ("c13_4_permanent_object_uuid", "TEXT NOT NULL DEFAULT ''"),
            ("c13_4_permanent_object_id_source", "TEXT NOT NULL DEFAULT ''"),
            ("c13_4_permanent_object_uuid_source", "TEXT NOT NULL DEFAULT ''"),
            ("c13_4_identifiers_version", "INTEGER NOT NULL DEFAULT 0"),
        )),
        ("construction_journals", (("c13_4_document_uuid", "TEXT NOT NULL DEFAULT ''"),)),
        ("construction_journal_entries", (("c13_4_record_uuid", "TEXT NOT NULL DEFAULT ''"),)),
    ):
        columns = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        for column, ddl in additions:
            if column not in columns:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS construction_object_identifier_versions (
            id INTEGER PRIMARY KEY,
            company_id INTEGER NOT NULL,
            project_id INTEGER NOT NULL REFERENCES projects(id),
            version INTEGER NOT NULL,
            permanent_object_id TEXT NOT NULL DEFAULT '',
            permanent_object_uuid TEXT NOT NULL DEFAULT '',
            permanent_object_id_source TEXT NOT NULL DEFAULT '',
            permanent_object_uuid_source TEXT NOT NULL DEFAULT '',
            change_summary TEXT NOT NULL,
            request_id TEXT NOT NULL,
            request_fingerprint TEXT NOT NULL,
            actor_id INTEGER NOT NULL,
            actor_name TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            UNIQUE(project_id, version),
            UNIQUE(company_id, request_id)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS ix_construction_object_identifier_versions_project "
                 "ON construction_object_identifier_versions(company_id, project_id, version)")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_project_c13_4_object_id "
                 "ON projects(company_id, c13_4_permanent_object_id) "
                 "WHERE c13_4_permanent_object_id <> ''")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_project_c13_4_object_uuid "
                 "ON projects(company_id, c13_4_permanent_object_uuid) "
                 "WHERE c13_4_permanent_object_uuid <> ''")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_journal_c13_4_document_uuid "
                 "ON construction_journals(c13_4_document_uuid) WHERE c13_4_document_uuid <> ''")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_journal_entry_c13_4_record_uuid "
                 "ON construction_journal_entries(c13_4_record_uuid) WHERE c13_4_record_uuid <> ''")
    conn.execute("""CREATE TRIGGER IF NOT EXISTS trg_construction_object_identifier_version_no_update
        BEFORE UPDATE ON construction_object_identifier_versions
        BEGIN SELECT RAISE(ABORT, 'CONSTRUCTION_OBJECT_IDENTIFIER_VERSION_IMMUTABLE'); END""")
    conn.execute("""CREATE TRIGGER IF NOT EXISTS trg_construction_object_identifier_version_no_delete
        BEFORE DELETE ON construction_object_identifier_versions
        BEGIN SELECT RAISE(ABORT, 'CONSTRUCTION_OBJECT_IDENTIFIER_VERSION_IMMUTABLE'); END""")

    for table, id_column, uuid_column in (
        ("construction_journals", "id", "c13_4_document_uuid"),
        ("construction_journal_entries", "id", "c13_4_record_uuid"),
    ):
        for row in conn.execute(f"SELECT {id_column} FROM {table} WHERE {uuid_column}='' ").fetchall():
            conn.execute(f"UPDATE {table} SET {uuid_column}=? WHERE {id_column}=?",
                         (str(uuid.uuid4()), row[id_column]))


def _migration_015_construction_journal_participants(conn):
    """Заявленные представители журнала. Запись не подтверждает полномочия."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS construction_journal_participants (
            id INTEGER PRIMARY KEY,
            company_id INTEGER NOT NULL,
            project_id INTEGER NOT NULL REFERENCES projects(id),
            journal_id INTEGER NOT NULL REFERENCES construction_journals(id),
            c13_4_participant_uuid TEXT NOT NULL,
            party_role TEXT NOT NULL,
            organization_name TEXT NOT NULL,
            inn TEXT NOT NULL DEFAULT '',
            ogrn TEXT NOT NULL DEFAULT '',
            last_name TEXT NOT NULL,
            first_name TEXT NOT NULL,
            middle_name TEXT NOT NULL DEFAULT '',
            position TEXT NOT NULL,
            authority_doc_name TEXT NOT NULL,
            authority_doc_number TEXT NOT NULL,
            authority_doc_date TEXT NOT NULL,
            nrs_number TEXT NOT NULL DEFAULT '',
            authority_status TEXT NOT NULL DEFAULT 'declared_not_verified',
            request_id TEXT NOT NULL,
            request_fingerprint TEXT NOT NULL,
            actor_id INTEGER NOT NULL,
            actor_name TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            UNIQUE(company_id, request_id),
            UNIQUE(c13_4_participant_uuid)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS ix_construction_journal_participants_journal "
                 "ON construction_journal_participants(company_id, journal_id, id)")
    conn.execute("""CREATE TRIGGER IF NOT EXISTS trg_construction_journal_participants_no_update
        BEFORE UPDATE ON construction_journal_participants
        BEGIN SELECT RAISE(ABORT, 'CONSTRUCTION_JOURNAL_PARTICIPANT_IMMUTABLE'); END""")
    conn.execute("""CREATE TRIGGER IF NOT EXISTS trg_construction_journal_participants_no_delete
        BEFORE DELETE ON construction_journal_participants
        BEGIN SELECT RAISE(ABORT, 'CONSTRUCTION_JOURNAL_PARTICIPANT_IMMUTABLE'); END""")


def _migration_016_journal_participant_authority_files(conn):
    """Неизменяемая ссылка и snapshot предоставленного файла основания."""
    columns = {row["name"] for row in conn.execute(
        "PRAGMA table_info(construction_journal_participants)").fetchall()}
    if "authority_file_id" not in columns:
        conn.execute("ALTER TABLE construction_journal_participants ADD COLUMN "
                     "authority_file_id INTEGER REFERENCES project_files(id)")
    if "authority_file_snapshot_json" not in columns:
        conn.execute("ALTER TABLE construction_journal_participants ADD COLUMN "
                     "authority_file_snapshot_json TEXT NOT NULL DEFAULT '{}'")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_construction_journal_participants_authority_file "
                 "ON construction_journal_participants(authority_file_id) "
                 "WHERE authority_file_id IS NOT NULL")


def _migration_017_executive_document_internal_uuid(conn):
    """Stable internal CRM identity; this is not an external C13.4 identifier."""
    columns = {row["name"] for row in conn.execute(
        "PRAGMA table_info(executive_documents)").fetchall()}
    if "internal_uuid" not in columns:
        conn.execute("ALTER TABLE executive_documents ADD COLUMN "
                     "internal_uuid TEXT NOT NULL DEFAULT ''")
    for row in conn.execute(
            "SELECT id FROM executive_documents WHERE internal_uuid='' ").fetchall():
        conn.execute("UPDATE executive_documents SET internal_uuid=? WHERE id=?",
                     (str(uuid.uuid4()), row["id"]))
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_executive_documents_internal_uuid "
                 "ON executive_documents(internal_uuid) WHERE internal_uuid<>''")


def _migration_018_section6_import_storage(conn):
    """Create a disabled, scoped and append-only store for received GSN source files."""
    statements = (
        """CREATE TABLE IF NOT EXISTS section6_imports (
            id INTEGER PRIMARY KEY,
            company_id INTEGER NOT NULL REFERENCES companies(id),
            project_id INTEGER NOT NULL REFERENCES projects(id),
            journal_id INTEGER NOT NULL REFERENCES construction_journals(id),
            request_id TEXT NOT NULL CHECK(length(request_id) BETWEEN 1 AND 200),
            request_fingerprint TEXT NOT NULL
                CHECK(length(request_fingerprint)=64 AND request_fingerprint NOT GLOB '*[^0-9a-f]*'),
            source_filename TEXT NOT NULL CHECK(length(source_filename) BETWEEN 1 AND 200),
            declared_mime TEXT NOT NULL DEFAULT '' CHECK(length(declared_mime)<=100),
            detected_mime TEXT NOT NULL CHECK(length(detected_mime) BETWEEN 1 AND 100),
            source_claim TEXT NOT NULL DEFAULT '' CHECK(length(source_claim)<=500),
            channel_claim TEXT NOT NULL DEFAULT 'manual_upload' CHECK(channel_claim='manual_upload'),
            size_bytes INTEGER NOT NULL CHECK(size_bytes BETWEEN 1 AND 26214400),
            sha256 TEXT NOT NULL
                CHECK(length(sha256)=64 AND sha256 NOT GLOB '*[^0-9a-f]*'),
            content BLOB NOT NULL CHECK(length(content)=size_bytes),
            imported_by INTEGER NOT NULL REFERENCES users(id),
            imported_by_name TEXT NOT NULL DEFAULT '' CHECK(length(imported_by_name)<=200),
            received_at TEXT NOT NULL,
            replacement_of_id INTEGER REFERENCES section6_imports(id),
            UNIQUE(company_id, request_id),
            UNIQUE(company_id, project_id, journal_id, sha256)
        )""",
        """CREATE TABLE IF NOT EXISTS section6_import_events (
            id INTEGER PRIMARY KEY,
            import_id INTEGER NOT NULL REFERENCES section6_imports(id),
            company_id INTEGER NOT NULL REFERENCES companies(id),
            project_id INTEGER NOT NULL REFERENCES projects(id),
            journal_id INTEGER NOT NULL REFERENCES construction_journals(id),
            event_type TEXT NOT NULL CHECK(event_type IN (
                'received','duplicate_attempt','validation_result','source_review_result',
                'signature_result','guid_link_result','replacement','retention_review')),
            details TEXT NOT NULL DEFAULT '' CHECK(length(details)<=4000),
            actor_id INTEGER REFERENCES users(id),
            actor_name TEXT NOT NULL DEFAULT '' CHECK(length(actor_name)<=200),
            created_at TEXT NOT NULL
        )""",
        "CREATE INDEX IF NOT EXISTS ix_section6_imports_scope "
        "ON section6_imports(company_id, project_id, journal_id, id)",
        "CREATE INDEX IF NOT EXISTS ix_section6_import_events_scope "
        "ON section6_import_events(company_id, project_id, journal_id, import_id, id)",
        """CREATE TRIGGER IF NOT EXISTS trg_section6_import_scope_insert
            BEFORE INSERT ON section6_imports
            WHEN NOT EXISTS (
                SELECT 1 FROM construction_journals j
                JOIN projects p ON p.id=j.project_id
                WHERE j.id=NEW.journal_id AND j.company_id=NEW.company_id
                  AND j.project_id=NEW.project_id AND j.status='active'
                  AND p.company_id=NEW.company_id AND p.archived_at IS NULL
            ) OR NOT EXISTS (
                SELECT 1 FROM users u
                WHERE u.id=NEW.imported_by AND u.company_id=NEW.company_id
            ) OR (NEW.replacement_of_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM section6_imports prior
                WHERE prior.id=NEW.replacement_of_id
                  AND prior.company_id=NEW.company_id
                  AND prior.project_id=NEW.project_id
                  AND prior.journal_id=NEW.journal_id
            ))
            BEGIN SELECT RAISE(ABORT, 'SECTION6_SCOPE_MISMATCH'); END""",
        """CREATE TRIGGER IF NOT EXISTS trg_section6_import_event_scope_insert
            BEFORE INSERT ON section6_import_events
            WHEN NOT EXISTS (
                SELECT 1 FROM section6_imports i
                WHERE i.id=NEW.import_id AND i.company_id=NEW.company_id
                  AND i.project_id=NEW.project_id AND i.journal_id=NEW.journal_id
            ) OR (NEW.actor_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM users u
                WHERE u.id=NEW.actor_id AND u.company_id=NEW.company_id
            ))
            BEGIN SELECT RAISE(ABORT, 'SECTION6_EVENT_SCOPE_MISMATCH'); END""",
        """CREATE TRIGGER IF NOT EXISTS trg_section6_imports_no_replace
            BEFORE INSERT ON section6_imports
            WHEN EXISTS (SELECT 1 FROM section6_imports WHERE id=NEW.id)
              OR EXISTS (SELECT 1 FROM section6_imports
                         WHERE company_id=NEW.company_id AND request_id=NEW.request_id)
              OR EXISTS (SELECT 1 FROM section6_imports
                         WHERE company_id=NEW.company_id AND project_id=NEW.project_id
                           AND journal_id=NEW.journal_id AND sha256=NEW.sha256)
            BEGIN SELECT RAISE(ABORT, 'SECTION6_IMPORT_IMMUTABLE'); END""",
        """CREATE TRIGGER IF NOT EXISTS trg_section6_import_events_no_replace
            BEFORE INSERT ON section6_import_events
            WHEN EXISTS (SELECT 1 FROM section6_import_events WHERE id=NEW.id)
            BEGIN SELECT RAISE(ABORT, 'SECTION6_IMPORT_EVENT_IMMUTABLE'); END""",
        """CREATE TRIGGER IF NOT EXISTS trg_section6_imports_no_update
            BEFORE UPDATE ON section6_imports
            BEGIN SELECT RAISE(ABORT, 'SECTION6_IMPORT_IMMUTABLE'); END""",
        """CREATE TRIGGER IF NOT EXISTS trg_section6_imports_no_delete
            BEFORE DELETE ON section6_imports
            BEGIN SELECT RAISE(ABORT, 'SECTION6_IMPORT_IMMUTABLE'); END""",
        """CREATE TRIGGER IF NOT EXISTS trg_section6_import_events_no_update
            BEFORE UPDATE ON section6_import_events
            BEGIN SELECT RAISE(ABORT, 'SECTION6_IMPORT_EVENT_IMMUTABLE'); END""",
        """CREATE TRIGGER IF NOT EXISTS trg_section6_import_events_no_delete
            BEFORE DELETE ON section6_import_events
            BEGIN SELECT RAISE(ABORT, 'SECTION6_IMPORT_EVENT_IMMUTABLE'); END""",
    )
    for statement in statements:
        conn.execute(statement)


SCHEMA_MIGRATIONS = [
    (1, "legacy_schema_baseline", lambda conn: None),
    (2, "project_expenses_ledger", _migration_002_project_expenses),
    (3, "customer_advance_ledger", _migration_003_customer_advance_ledger),
    (4, "customer_advance_allocation_reversals", _migration_004_customer_advance_allocation_reversals),
    (5, "session_token_hash", _migration_005_session_token_hash),
    (6, "stock_cost_events", _migration_006_stock_cost_events),
    (7, "stock_inventory_adjustments", _migration_007_stock_inventory_adjustments),
    (8, "executive_documents", _migration_008_executive_documents),
    (9, "executive_document_versions", _migration_009_executive_document_versions),
    (10, "aook_structured_payload", _migration_010_aook_payload),
    (11, "construction_journals", _migration_011_construction_journals),
    (12, "construction_journal_title_versions", _migration_012_construction_journal_title_versions),
    (13, "normative_rate_codes", _migration_013_normative_rate_codes),
    (14, "c13_4_stable_identifiers", _migration_014_c13_4_stable_identifiers),
    (15, "construction_journal_participants", _migration_015_construction_journal_participants),
    (16, "journal_participant_authority_files", _migration_016_journal_participant_authority_files),
    (17, "executive_document_internal_uuid", _migration_017_executive_document_internal_uuid),
    (18, "section6_import_storage", _migration_018_section6_import_storage),
]


def apply_schema_migrations(conn):
    """Apply ordered, transactional schema migrations and persist their versions."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            applied_at TEXT NOT NULL
        )
    """)
    current = int(conn.execute(
        "SELECT COALESCE(MAX(version), 0) FROM schema_migrations").fetchone()[0])
    latest_supported = max((version for version, _name, _fn in SCHEMA_MIGRATIONS), default=0)
    if current > latest_supported:
        raise RuntimeError(
            f"База данных имеет версию схемы {current}, эта версия CRM поддерживает только {latest_supported}")
    for version, name, migrate in SCHEMA_MIGRATIONS:
        exists = conn.execute(
            "SELECT 1 FROM schema_migrations WHERE version=?", (version,)).fetchone()
        if exists:
            continue
        conn.execute("BEGIN IMMEDIATE")
        try:
            migrate(conn)
            conn.execute(
                "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?,?,?)",
                (version, name, now_iso()))
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def ensure_project_archive_triggers(conn):
    """Database-level read-only guard for archived projects, including legacy write paths."""
    direct_tables = (
        "project_members", "estimate_items", "imports", "tasks", "doc_batches", "change_orders",
        "project_files", "snags", "shifts", "time_entries", "materials", "stock_moves",
        "purchase_requests", "construction_journals", "construction_journal_entries",
        "construction_journal_events", "construction_journal_title_versions",
        "construction_journal_participants",
        "construction_object_identifier_versions", "section6_imports", "section6_import_events",
    )
    existing_tables = {row["name"] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    for table in direct_tables:
        if table not in existing_tables:
            continue
        for event in ("INSERT", "UPDATE", "DELETE"):
            ref = "NEW" if event != "DELETE" else "OLD"
            condition = f"EXISTS (SELECT 1 FROM projects WHERE id={ref}.project_id AND archived_at IS NOT NULL)"
            if event == "UPDATE":
                condition = (
                    "EXISTS (SELECT 1 FROM projects WHERE id=OLD.project_id AND archived_at IS NOT NULL) "
                    "OR EXISTS (SELECT 1 FROM projects WHERE id=NEW.project_id AND archived_at IS NOT NULL)"
                )
            conn.execute(
                f"CREATE TRIGGER IF NOT EXISTS trg_archived_{table}_{event.lower()} "
                f"BEFORE {event} ON {table} WHEN {condition} "
                "BEGIN SELECT RAISE(ABORT, 'PROJECT_ARCHIVED'); END"
            )
    # Reports reference tasks, while documents also carry project_id directly.
    for event in ("INSERT", "UPDATE", "DELETE"):
        ref = "NEW" if event != "DELETE" else "OLD"
        if event == "UPDATE":
            condition = (
                "EXISTS (SELECT 1 FROM tasks t JOIN projects p ON p.id=t.project_id "
                "WHERE t.id=OLD.task_id AND p.archived_at IS NOT NULL) "
                "OR EXISTS (SELECT 1 FROM tasks t JOIN projects p ON p.id=t.project_id "
                "WHERE t.id=NEW.task_id AND p.archived_at IS NOT NULL)"
            )
        else:
            condition = (
                f"EXISTS (SELECT 1 FROM tasks t JOIN projects p ON p.id=t.project_id "
                f"WHERE t.id={ref}.task_id AND p.archived_at IS NOT NULL)"
            )
        conn.execute(
            f"CREATE TRIGGER IF NOT EXISTS trg_archived_reports_{event.lower()} "
            f"BEFORE {event} ON reports WHEN {condition} "
            "BEGIN SELECT RAISE(ABORT, 'PROJECT_ARCHIVED'); END"
        )
    # Дочерние строки снабжения наследуют архивный запрет от заявки.
    for table in ("purchase_request_lines", "purchase_receipts", "purchase_documents", "purchase_deliveries", "purchase_delivery_allocations"):
        for event in ("INSERT", "UPDATE", "DELETE"):
            ref = "NEW" if event != "DELETE" else "OLD"
            fk_column = "request_id" if table == "purchase_request_lines" else "purchase_request_id"
            if event == "UPDATE":
                condition = (
                    "EXISTS (SELECT 1 FROM purchase_requests pr JOIN projects p ON p.id=pr.project_id "
                    f"WHERE pr.id=OLD.{fk_column} AND p.archived_at IS NOT NULL) "
                    "OR EXISTS (SELECT 1 FROM purchase_requests pr JOIN projects p ON p.id=pr.project_id "
                    f"WHERE pr.id=NEW.{fk_column} AND p.archived_at IS NOT NULL)"
                )
            else:
                condition = (
                    f"EXISTS (SELECT 1 FROM purchase_requests pr JOIN projects p ON p.id=pr.project_id "
                    f"WHERE pr.id={ref}.{fk_column} AND p.archived_at IS NOT NULL)"
                )
            conn.execute(
                f"CREATE TRIGGER IF NOT EXISTS trg_archived_{table}_{event.lower()} "
                f"BEFORE {event} ON {table} WHEN {condition} "
                "BEGIN SELECT RAISE(ABORT, 'PROJECT_ARCHIVED'); END"
            )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS trg_change_order_history_no_update "
        "BEFORE UPDATE ON change_order_history "
        "BEGIN SELECT RAISE(ABORT, 'CHANGE_ORDER_HISTORY_IMMUTABLE'); END"
    )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS trg_change_order_history_no_delete "
        "BEFORE DELETE ON change_order_history "
        "BEGIN SELECT RAISE(ABORT, 'CHANGE_ORDER_HISTORY_IMMUTABLE'); END"
    )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS trg_purchase_history_insert_archived "
        "BEFORE INSERT ON purchase_request_history WHEN EXISTS ("
        "SELECT 1 FROM purchase_requests pr JOIN projects p ON p.id=pr.project_id "
        "WHERE pr.id=NEW.purchase_request_id AND p.archived_at IS NOT NULL) "
        "BEGIN SELECT RAISE(ABORT, 'PROJECT_ARCHIVED'); END"
    )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS trg_purchase_history_no_update "
        "BEFORE UPDATE ON purchase_request_history "
        "BEGIN SELECT RAISE(ABORT, 'PURCHASE_HISTORY_IMMUTABLE'); END"
    )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS trg_purchase_history_no_delete "
        "BEFORE DELETE ON purchase_request_history "
        "BEGIN SELECT RAISE(ABORT, 'PURCHASE_HISTORY_IMMUTABLE'); END"
    )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS trg_purchase_documents_no_update "
        "BEFORE UPDATE ON purchase_documents "
        "BEGIN SELECT RAISE(ABORT, 'PURCHASE_DOCUMENT_IMMUTABLE'); END"
    )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS trg_purchase_documents_no_delete "
        "BEFORE DELETE ON purchase_documents "
        "BEGIN SELECT RAISE(ABORT, 'PURCHASE_DOCUMENT_IMMUTABLE'); END"
    )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS trg_purchase_delivery_allocations_no_update "
        "BEFORE UPDATE ON purchase_delivery_allocations "
        "BEGIN SELECT RAISE(ABORT, 'PURCHASE_ALLOCATION_IMMUTABLE'); END"
    )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS trg_purchase_delivery_allocations_no_delete "
        "BEFORE DELETE ON purchase_delivery_allocations "
        "BEGIN SELECT RAISE(ABORT, 'PURCHASE_ALLOCATION_IMMUTABLE'); END"
    )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS trg_purchase_deliveries_no_delete "
        "BEFORE DELETE ON purchase_deliveries "
        "BEGIN SELECT RAISE(ABORT, 'PURCHASE_DELIVERY_IMMUTABLE'); END"
    )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS trg_purchase_deliveries_no_reopen "
        "BEFORE UPDATE ON purchase_deliveries WHEN OLD.status='allocated' "
        "BEGIN SELECT RAISE(ABORT, 'PURCHASE_DELIVERY_IMMUTABLE'); END"
    )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS trg_stock_transfers_no_archived_insert "
        "BEFORE INSERT ON stock_transfers WHEN "
        "EXISTS (SELECT 1 FROM projects WHERE id=NEW.source_project_id AND archived_at IS NOT NULL) "
        "OR EXISTS (SELECT 1 FROM projects WHERE id=NEW.destination_project_id AND archived_at IS NOT NULL) "
        "BEGIN SELECT RAISE(ABORT, 'PROJECT_ARCHIVED'); END"
    )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS trg_stock_transfers_no_archived_update "
        "BEFORE UPDATE ON stock_transfers WHEN "
        "EXISTS (SELECT 1 FROM projects WHERE id=OLD.source_project_id AND archived_at IS NOT NULL) "
        "OR EXISTS (SELECT 1 FROM projects WHERE id=OLD.destination_project_id AND archived_at IS NOT NULL) "
        "OR EXISTS (SELECT 1 FROM projects WHERE id=NEW.source_project_id AND archived_at IS NOT NULL) "
        "OR EXISTS (SELECT 1 FROM projects WHERE id=NEW.destination_project_id AND archived_at IS NOT NULL) "
        "BEGIN SELECT RAISE(ABORT, 'PROJECT_ARCHIVED'); END"
    )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS trg_stock_transfer_history_no_update "
        "BEFORE UPDATE ON stock_transfer_history "
        "BEGIN SELECT RAISE(ABORT, 'STOCK_TRANSFER_HISTORY_IMMUTABLE'); END"
    )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS trg_stock_transfer_history_no_delete "
        "BEFORE DELETE ON stock_transfer_history "
        "BEGIN SELECT RAISE(ABORT, 'STOCK_TRANSFER_HISTORY_IMMUTABLE'); END"
    )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS trg_archived_documents_insert "
        "BEFORE INSERT ON documents WHEN EXISTS "
        "(SELECT 1 FROM projects WHERE id=NEW.project_id AND archived_at IS NOT NULL) "
        "BEGIN SELECT RAISE(ABORT, 'PROJECT_ARCHIVED'); END"
    )
    conn.commit()


def log_audit(conn, user, action, entity, entity_id=None, details="", project_id=None):
    """Пишет аудит в той же транзакции, что и действие; ошибка должна откатить действие."""
    conn.execute(
        "INSERT INTO audit_events (company_id, actor_id, actor_name, action, entity,"
        " entity_id, project_id, details, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (user["company_id"], user["id"], user.get("name", ""), action, entity,
         entity_id, project_id, (details or "")[:500], now_iso()))


def connect():
    """Совместимая точка входа для API и тестов; путь остаётся управляемым server.py."""
    return _connect_db(DB_PATH)


def seed(conn):
    """Учебные данные. Идемпотентно: повторный запуск ничего не размножает."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "INSERT OR IGNORE INTO companies (id, name, inn, customer_name) VALUES (1, ?, ?, ?)",
            ("Учебная строительная компания", "0000000000", "Частный заказчик (демо)"))
        conn.execute("INSERT OR IGNORE INTO projects (id, company_id, name, address) "
                     "VALUES (1, 1, 'Дом', 'Учебный участок, 1')")
        for username, name, role, password in (
            ("owner", "Анна Смирнова", "owner", "owner123"),
            ("prorab", "Иван Петров", "foreman", "prorab123"),
        ):
            if not conn.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
                salt = secrets.token_hex(16)
                conn.execute("INSERT INTO users (company_id, username, name, role, salt, password_hash) "
                             "VALUES (1,?,?,?,?,?)",
                             (username, name, role, salt, hash_password(password, salt)))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


# ---------- импорт сметы ----------

HEADER_HINTS = {
    "name": ("наименование", "название", "работа", "работы", "name", "описание"),
    "unit": ("единица", "ед", "ед.", "ед.изм", "unit", "единица измерения"),
    "qty": ("количество", "кол-во", "объем", "объём", "qty", "quantity"),
    "price": ("цена", "ставка", "price", "расценка", "цена за единицу"),
}


def parse_grid(filename, data):
    ext = Path(filename).suffix.lower()
    if ext == ".xls":
        raise ApiError(400, "Старый формат XLS не поддерживается. Откройте файл в табличном "
                            "редакторе (Excel или LibreOffice Calc) и сохраните копию в формате "
                            "XLSX, затем загрузите её.")
    if ext in (".csv", ".txt"):
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            try:
                text = data.decode("cp1251")
            except UnicodeDecodeError:
                raise ApiError(400, "Не удалось прочитать CSV: кодировка не UTF-8 и не Windows-1251")
        first = next((ln for ln in text.splitlines() if ln.strip()), "")
        delim = max((";", ",", "\t"), key=first.count)
        rows = [[c.strip() for c in r] for r in csv.reader(io.StringIO(text), delimiter=delim)]
        rows = [r for r in rows if any(c != "" for c in r)]
        return rows
    if ext == ".xlsx":
        try:
            import openpyxl
        except ImportError:
            raise ApiError(500, "Для XLSX нужен пакет openpyxl: pip install openpyxl")
        try:
            wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        except Exception:
            raise ApiError(400, "Не удалось открыть XLSX. Проверьте, что файл не повреждён.")
        ws = wb.active
        rows = []
        for row in ws.iter_rows(values_only=True):
            cells = []
            for v in row:
                if v is None:
                    cells.append("")
                elif isinstance(v, float) and v.is_integer():
                    cells.append(str(int(v)))
                else:
                    cells.append(str(v).strip())
            if any(c != "" for c in cells):
                rows.append(cells)
        wb.close()
        return rows
    raise ApiError(400, "Поддерживаются файлы CSV и XLSX")


def guess_mapping(rows):
    """Возвращает (mapping, has_header). Индексы колонок 0-based."""
    if not rows:
        return {"name": None, "unit": None, "qty": None, "price": None}, False
    head = [c.lower().replace("ё", "е").strip() for c in rows[0]]
    mapping = {}
    for field, hints in HEADER_HINTS.items():
        idx = None
        for i, c in enumerate(head):
            if any(h in c for h in hints):
                idx = i
                break
        mapping[field] = idx
    has_header = mapping["name"] is not None and mapping["unit"] is not None
    if not has_header:
        mapping = {k: None for k in HEADER_HINTS}
    return mapping, has_header


def validate_mapping(mapping, width):
    if not isinstance(mapping, dict):
        raise ApiError(400, "Не задано сопоставление колонок")
    out = {}
    for field in ("name", "unit", "qty", "price"):
        v = mapping.get(field)
        if v is None or v == "":
            raise ApiError(400, f"Сопоставьте колонку «{ {'name':'Наименование','unit':'Единица','qty':'Количество','price':'Цена'}[field] }»")
        v = int(v)
        if not (0 <= v < width):
            raise ApiError(400, "Сопоставление указывает на несуществующую колонку")
        out[field] = v
    if len(set(out.values())) != 4:
        raise ApiError(400, "Каждая из четырёх колонок должна быть сопоставлена с разной колонкой файла")
    return out


def validate_rows(rows, mapping, has_header):
    result = []
    start = 1 if has_header else 0
    for i in range(start, len(rows)):
        row = rows[i]
        row_num = i + 1  # номер исходной строки файла, 1-based
        get = lambda f: row[mapping[f]] if mapping[f] < len(row) else ""
        errors = []
        name, unit = get("name").strip(), get("unit").strip()
        if not name:
            errors.append("Наименование обязательно")
        if not unit:
            errors.append("Единица обязательна")
        qty_milli = price_kop = amount = None
        raw_qty, raw_price = get("qty").strip(), get("price").strip()
        try:
            qty_milli = qty_to_milli(raw_qty)
        except ApiError as e:
            errors.append(e.message)
        if raw_price == "":
            errors.append("Цена не указана: пустая цена не заменяется нулём")
        else:
            try:
                price_kop = price_to_kop(raw_price)
            except ApiError as e:
                errors.append(e.message)
        if qty_milli is not None and price_kop is not None:
            amount = line_amount_kop(qty_milli, price_kop)
        result.append({
            "row_num": row_num, "name": name, "unit": unit,
            "qty": raw_qty, "price": raw_price,
            "qty_milli": qty_milli, "price_kop": price_kop,
            "amount_kop": amount, "errors": errors, "ok": not errors,
        })
    return result


def import_fingerprint(data, mapping):
    return hashlib.sha256(data + b"|" + json.dumps(mapping, sort_keys=True).encode()).hexdigest()


def decode_upload(body):
    filename = body.get("filename") or "file.csv"
    try:
        data = base64.b64decode(body.get("content_b64") or "", validate=True)
    except Exception:
        raise ApiError(400, "Не удалось прочитать содержимое файла")
    if not data:
        raise ApiError(400, "Файл пуст")
    if len(data) > 10 * 1024 * 1024:
        raise ApiError(400, "Файл больше 10 МБ")
    return filename, data


# ---------- сервер ----------

class App:
    def __init__(self):
        self.routes = []

    def dispatch(self, method, path, handler):
        for m, rx, fn in self.routes:
            mt = rx.match(path)
            if mt and m == method:
                return fn(handler, **mt.groupdict())
        raise ApiError(404, "Не найдено")


app = App()


class Handler(BaseHTTPRequestHandler):
    server_version = "CRMPro prorab/2.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    # --- утилиты ---
    def json_body(self):
        raw = getattr(self, "_body", b"") or b"{}"
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            raise ApiError(400, "Некорректный JSON")

    def raw_body(self, limit):
        raw = getattr(self, "_body", b"")
        if not raw:
            raise ApiError(400, "Пустое тело запроса")
        if len(raw) > limit:
            raise ApiError(413, "Слишком большой файл")
        return raw

    def send_json(self, obj, status=200, headers=None):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        if status >= 400:
            self.send_header("Connection", "close")
            self.close_connection = True
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def send_html(self, text, status=200):
        data = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                         "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
                         "connect-src 'self'; frame-ancestors 'none'; base-uri 'self'")
        self.end_headers()
        self.wfile.write(data)

    def current_user(self, conn):
        cookie = SimpleCookie(self.headers.get("Cookie") or "")
        morsel = cookie.get("crm_session")
        if not morsel:
            return None
        return load_session_user(conn, morsel.value)

    def require_user(self, conn, role=None):
        user = self.current_user(conn)
        if not user:
            raise ApiError(401, "Нужно войти в систему")
        if user.get("is_active", 1) == 0:
            raise ApiError(403, "Учётная запись отключена. Обратитесь к владельцу компании.")
        if role and user["role"] != role:
            raise ApiError(403, "Недостаточно прав: действие доступно только роли «%s»" %
                         ("владелец" if role == "owner" else "прораб"))
        return user

    _LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")

    def _check_local_host(self):
        """Защита от DNS rebinding: запросы только с локального Host/Origin."""
        raw_host = (self.headers.get("Host") or "").strip().lower()
        if raw_host.startswith("["):
            host = raw_host[1:].split("]", 1)[0]
        else:
            host = raw_host.split(":")[0].strip()
        # Браузерный тест и curl всегда шлют Host; пустой Host у HTTP/1.0 допустим только для health-пинга — не пропускаем API.
        if host and host not in self._LOCAL_HOSTS:
            raise ApiError(403, "Недопустимый Host: CRM доступна только локально")
        origin = self.headers.get("Origin")
        if origin:
            try:
                oh = (urlparse(origin).hostname or "").lower()
            except Exception:
                oh = ""
            if oh and oh not in self._LOCAL_HOSTS:
                raise ApiError(403, "Недопустимый Origin: запрос отклонён")

    def handle_request(self, method):
        path = urlparse(self.path).path
        try:
            self._check_local_host()
            length = int(self.headers.get("Content-Length") or 0)
            if length > 34 * 1024 * 1024:
                raise ApiError(413, "Слишком большой запрос")
            # Тело читаем всегда, даже если endpoint вернёт 403/404:
            # иначе непрочитанные байты ломают следующий запрос на keep-alive соединении.
            self._body = self.rfile.read(length) if length else b""
            app.dispatch(method, path, self)
        except ApiError as e:
            self.send_json({"error": e.message, **e.extra}, status=e.status)
        except sqlite3.IntegrityError as e:
            if "PROJECT_ARCHIVED" in str(e):
                self.send_json({"error": "Объект находится в архиве. Восстановите его, чтобы возобновить рабочие операции."}, status=409)
            else:
                traceback.print_exc()
                self.send_json({"error": "Внутренняя ошибка сервера. Подробности — в консоли сервера."}, status=500)
        except BrokenPipeError:
            pass
        except Exception as e:
            traceback.print_exc()
            self.send_json({"error": "Внутренняя ошибка сервера. Подробности — в консоли сервера."}, status=500)

    def do_GET(self):
        self.handle_request("GET")

    def do_POST(self):
        self.handle_request("POST")

    def do_PATCH(self):
        self.handle_request("PATCH")

    def do_PUT(self):
        self.handle_request("PUT")

    def do_DELETE(self):
        self.handle_request("DELETE")


def with_conn(fn):
    def wrapped(handler, **kw):
        conn = connect()
        try:
            return fn(handler, conn, **kw)
        finally:
            conn.close()
    return wrapped


def route(method, pattern):
    def deco(fn):
        app.routes.append((method, re.compile("^" + pattern + "$"), with_conn(fn)))
        return fn
    return deco


# ---------- статические файлы ----------

@route("GET", r"/")
def index(h, conn):
    h.send_html((STATIC_DIR / "index.html").read_text(encoding="utf-8"))


@route("GET", r"/static/pdfjs/(?P<name>[A-Za-z0-9_.\-/]+)")
def pdfjs_static_file(h, conn, name):
    root = (STATIC_DIR / "pdfjs").resolve()
    path = (root / name).resolve()
    if not path.is_file() or not path.is_relative_to(root):
        raise ApiError(404, "Файл не найден")
    content_types = {
        ".mjs": "text/javascript", ".js": "text/javascript",
        ".wasm": "application/wasm", ".ttf": "font/ttf",
        ".pfb": "application/octet-stream", ".bcmap": "application/octet-stream",
        ".txt": "text/plain",
    }
    data = path.read_bytes()
    h.send_response(200)
    h.send_header("Content-Type", content_types.get(path.suffix, "application/octet-stream"))
    h.send_header("Content-Length", str(len(data)))
    h.send_header("Cache-Control", "no-cache")
    h.send_header("X-Content-Type-Options", "nosniff")
    h.end_headers()
    h.wfile.write(data)


@route("GET", r"/static/ocr/(?P<name>[A-Za-z0-9_.\-/]+)")
def ocr_static_file(h, conn, name):
    root = (STATIC_DIR / "ocr").resolve()
    path = (root / name).resolve()
    if not path.is_file() or not path.is_relative_to(root):
        raise ApiError(404, "Файл не найден")
    content_types = {
        ".js": "text/javascript; charset=utf-8",
        ".wasm": "application/wasm",
        ".gz": "application/gzip",
        ".txt": "text/plain; charset=utf-8",
        ".md": "text/markdown; charset=utf-8",
    }
    data = path.read_bytes()
    h.send_response(200)
    h.send_header("Content-Type", content_types.get(path.suffix, "application/octet-stream"))
    h.send_header("Content-Length", str(len(data)))
    h.send_header("Cache-Control", "no-cache")
    h.send_header("X-Content-Type-Options", "nosniff")
    h.end_headers()
    h.wfile.write(data)


@route("GET", r"/static/(?P<name>[A-Za-z0-9_.\-]+)")
def static_file(h, conn, name):
    p = STATIC_DIR / name
    if not p.is_file() or not p.resolve().is_relative_to(STATIC_DIR):
        raise ApiError(404, "Файл не найден")
    types = {".js": "text/javascript", ".css": "text/css", ".html": "text/html",
             ".svg": "image/svg+xml", ".png": "image/png", ".ico": "image/x-icon"}
    data = p.read_bytes()
    h.send_response(200)
    h.send_header("Content-Type", types.get(p.suffix, "application/octet-stream") + "; charset=utf-8")
    h.send_header("Content-Length", str(len(data)))
    h.send_header("Cache-Control", "no-cache")
    h.send_header("X-Content-Type-Options", "nosniff")
    h.end_headers()
    h.wfile.write(data)


# ---------- аутентификация ----------

_SESSION_TTL_SECONDS = 7 * 24 * 3600
_login_failures = {}  # username -> (count, last_fail_iso)
_LOGIN_MAX_FAILS = 5
_LOGIN_LOCK_SECONDS = 60


def _session_expiry_iso():
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc) + timedelta(seconds=_SESSION_TTL_SECONDS)).isoformat()


def _login_locked(username):
    rec = _login_failures.get(username)
    if not rec or rec[0] < _LOGIN_MAX_FAILS:
        return False
    try:
        from datetime import datetime
        last = datetime.fromisoformat(rec[1])
        from datetime import timezone
        delta = (datetime.now(timezone.utc) - last).total_seconds()
    except Exception:
        return False
    return delta < _LOGIN_LOCK_SECONDS


def _login_note_fail(username):
    rec = _login_failures.get(username, (0, ""))
    _login_failures[username] = (rec[0] + 1, now_iso())


@route("POST", r"/api/login")
def login(h, conn):
    body = h.json_body()
    username = (body.get("username") or "").strip()
    password = body.get("password") or ""
    if _login_locked(username):
        raise ApiError(429, "Слишком много неудачных попыток входа. Подождите минуту и попробуйте снова.")
    row = conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
    if not row or not verify_password(password, row["salt"], row["password_hash"]):
        _login_note_fail(username)
        raise ApiError(401, "Неверный логин или пароль. Для демо: owner / owner123 или prorab / prorab123")
    if "is_active" in row.keys() and row["is_active"] == 0:
        raise ApiError(403, "Учётная запись отключена. Обратитесь к владельцу компании.")
    _login_failures.pop(username, None)
    token = secrets.token_urlsafe(32)
    create_session(conn, row["id"], token, now_iso(), _session_expiry_iso())
    conn.commit()
    h.send_json({"user": public_user(row)}, headers={
        "Set-Cookie": f"crm_session={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age=604800"})


@route("PATCH", r"/api/me/password")
def change_password(h, conn):
    user = h.require_user(conn)
    body = h.json_body()
    current = body.get("current_password") or ""
    new = body.get("new_password") or ""
    row = conn.execute("SELECT * FROM users WHERE id=?", (user["id"],)).fetchone()
    if not row or not verify_password(current, row["salt"], row["password_hash"]):
        raise ApiError(401, "Текущий пароль введён неверно")
    if len(new) < 6:
        raise ApiError(400, "Новый пароль должен быть не короче 6 символов")
    salt = secrets.token_hex(16)
    conn.execute("UPDATE users SET salt=?, password_hash=? WHERE id=?",
                 (salt, hash_password(new, salt), user["id"]))
    # Все сессии пользователя завершаются: вход нужно повторить новым паролем.
    revoke_user_sessions(conn, user["id"])
    log_audit(conn, user, "password_changed", "user", user["id"], "Пароль изменён, сессии завершены")
    conn.commit()
    h.send_json({"ok": True}, headers={"Set-Cookie": "crm_session=; Path=/; HttpOnly; Max-Age=0"})


@route("POST", r"/api/logout")
def logout(h, conn):
    cookie = SimpleCookie(h.headers.get("Cookie") or "")
    m = cookie.get("crm_session")
    if m:
        revoke_session(conn, m.value)
        conn.commit()
    h.send_json({"ok": True}, headers={"Set-Cookie": "crm_session=; Path=/; HttpOnly; Max-Age=0"})


@route("GET", r"/api/me")
def me(h, conn):
    user = h.current_user(conn)
    if not user:
        h.send_json({"user": None})
        return
    if user.get("is_active", 1) == 0:
        # Bootstrap endpoint не должен раскрывать данные отключённой учётной записи.
        cookie = SimpleCookie(h.headers.get("Cookie") or "")
        morsel = cookie.get("crm_session")
        if morsel:
            revoke_session(conn, morsel.value)
            conn.commit()
        h.send_json({"user": None})
        return
    company = conn.execute("SELECT * FROM companies WHERE id=?", (user["company_id"],)).fetchone()
    h.send_json({"user": public_user(user), "company": dict(company)})


# ---------- обзор и объекты ----------

def project_totals(conn, project_id):
    est = conn.execute("SELECT qty_milli, price_kop FROM estimate_items WHERE project_id=?",
                       (project_id,)).fetchall()
    estimate_kop = sum(line_amount_kop(r["qty_milli"], r["price_kop"]) for r in est)
    inv = conn.execute("SELECT COALESCE(SUM(total_kop),0) s FROM documents "
                       "WHERE project_id=? AND kind='invoice' AND status='issued'", (project_id,)).fetchone()["s"]
    acc_rows = conn.execute(
        "SELECT r.accepted_milli, r.invoiced_milli, COALESCE(r.accepted_price_kop, e.price_kop) AS price_kop "
        "FROM reports r "
        "JOIN tasks t ON t.id=r.task_id JOIN estimate_items e ON e.id=t.estimate_item_id "
        "WHERE t.project_id=? AND r.status='accepted'", (project_id,)).fetchall()
    accepted_kop = sum(line_amount_kop(r["accepted_milli"] or 0, r["price_kop"]) for r in acc_rows)
    unbilled_kop = sum(line_amount_kop((r["accepted_milli"] or 0) - r["invoiced_milli"], r["price_kop"])
                       for r in acc_rows if (r["accepted_milli"] or 0) > r["invoiced_milli"])
    paid_kop = conn.execute(
        "SELECT COALESCE((SELECT SUM(p.amount_kop) FROM invoice_payments p "
        "JOIN documents d ON d.id=p.document_id WHERE d.project_id=? AND d.kind='invoice' "
        "AND d.status='issued'),0) + "
        "COALESCE((SELECT SUM(a.amount_kop - COALESCE((SELECT SUM(rv.amount_kop) "
        "FROM customer_advance_allocation_reversals rv WHERE rv.allocation_id=a.id),0)) "
        "FROM customer_advance_allocations a JOIN documents d ON d.id=a.invoice_document_id "
        "WHERE d.project_id=? AND d.kind='invoice' AND d.status='issued'),0) s",
        (project_id, project_id)).fetchone()["s"]
    # Сравниваем действующие строки счетов с теми же объёмами по ставкам,
    # зафиксированным при приёмке. Сторнированные строки не участвуют.
    billed_lines = conn.execute(
        "SELECT dl.qty_milli, dl.amount_kop, dl.price_kop, "
        "COALESCE(r.accepted_price_kop, e.price_kop) accepted_price_kop "
        "FROM document_lines dl "
        "JOIN documents d ON d.id=dl.document_id "
        "JOIN reports r ON r.id=dl.report_id "
        "JOIN tasks t ON t.id=r.task_id "
        "JOIN estimate_items e ON e.id=t.estimate_item_id "
        "WHERE d.project_id=? AND d.kind='invoice' AND d.status='issued'",
        (project_id,)).fetchall()
    billing_variance_kop = sum(
        r["amount_kop"]
        - line_amount_kop(r["qty_milli"], r["accepted_price_kop"])
        for r in billed_lines)
    return estimate_kop, inv, accepted_kop, unbilled_kop, paid_kop, billing_variance_kop


def project_advance_totals(conn, project_id):
    """Денежный оборот по авансам отдельно от оплаты счетов и признания выручки."""
    received = conn.execute(
        "SELECT COALESCE(SUM(amount_kop),0) s FROM customer_advances WHERE project_id=?",
        (int(project_id),)).fetchone()["s"]
    allocated = conn.execute(
        "SELECT COALESCE(SUM(a.amount_kop - COALESCE((SELECT SUM(rv.amount_kop) "
        "FROM customer_advance_allocation_reversals rv WHERE rv.allocation_id=a.id),0)),0) s "
        "FROM customer_advance_allocations a WHERE a.project_id=?",
        (int(project_id),)).fetchone()["s"]
    refunded = conn.execute(
        "SELECT COALESCE(SUM(amount_kop),0) s FROM customer_advance_refunds WHERE project_id=?",
        (int(project_id),)).fetchone()["s"]
    return {
        "customer_advance_received_kop": int(received),
        "customer_advance_allocated_kop": int(allocated),
        "customer_advance_refunded_kop": int(refunded),
        "customer_advance_available_kop": int(received) - int(allocated) - int(refunded),
    }


@route("GET", r"/api/overview")
def overview(h, conn):
    user = h.require_user(conn, "owner")
    projects = conn.execute("SELECT * FROM projects WHERE company_id=? AND archived_at IS NULL ORDER BY id",
                            (user["company_id"],)).fetchall()
    archived_projects = conn.execute(
        "SELECT * FROM projects WHERE company_id=? AND archived_at IS NOT NULL ORDER BY archived_at DESC, id",
        (user["company_id"],)).fetchall()
    out = []
    archived_out = []
    for p in [*projects, *archived_projects]:
        est_kop, inv_kop, acc_kop, unb_kop, paid_kop, variance_kop = project_totals(conn, p["id"])
        advance_totals = project_advance_totals(conn, p["id"])
        cnt = conn.execute(
            "SELECT (SELECT COUNT(*) FROM estimate_items WHERE project_id=?) items,"
            " (SELECT COUNT(*) FROM tasks WHERE project_id=?) tasks,"
            " (SELECT COUNT(*) FROM reports r JOIN tasks t ON t.id=r.task_id"
            "  WHERE t.project_id=? AND r.status='submitted') pending",
            (p["id"], p["id"], p["id"])).fetchone()
        row = {**dict(p), "estimate_total_kop": est_kop, "invoiced_total_kop": inv_kop,
                "accepted_total_kop": acc_kop, "unbilled_kop": unb_kop,
                "paid_kop": paid_kop, "debt_kop": inv_kop - paid_kop,
                **advance_totals,
                "billing_variance_kop": variance_kop,
                "items_count": cnt["items"], "tasks_count": cnt["tasks"],
                "pending_reports": cnt["pending"],
                "work_progress_pct": project_work_progress(conn, p["id"])}
        (archived_out if p["archived_at"] else out).append(row)
    h.send_json({"projects": out, "archived_projects": archived_out})


@route("GET", r"/api/projects/(?P<pid>\d+)")
def project_detail(h, conn, pid):
    user = h.require_user(conn, "owner")
    pid = int(pid)
    p = conn.execute("SELECT * FROM projects WHERE id=? AND company_id=?",
                     (pid, user["company_id"])).fetchone()
    if not p:
        raise ApiError(404, "Объект не найден")
    est_kop, inv_kop, acc_kop, unb_kop, paid_kop, variance_kop = project_totals(conn, pid)
    advance_totals = project_advance_totals(conn, pid)
    items = []
    for r in conn.execute("SELECT * FROM estimate_items WHERE project_id=? ORDER BY id", (pid,)):
        planned = conn.execute(
            "SELECT COALESCE(SUM(plan_milli),0) total FROM tasks WHERE estimate_item_id=?",
            (r["id"],)).fetchone()["total"]
        accepted = conn.execute(
            "SELECT COALESCE(SUM(rep.accepted_milli),0) total FROM reports rep "
            "JOIN tasks t ON t.id=rep.task_id WHERE t.estimate_item_id=? AND rep.status='accepted'",
            (r["id"],)).fetchone()["total"]
        items.append({**dict(r),
            "amount_kop": line_amount_kop(r["qty_milli"], r["price_kop"]),
            "planned_milli": planned, "accepted_milli": accepted,
            "available_plan_milli": r["qty_milli"] - planned})
    tasks = []
    for t in conn.execute(
            "SELECT t.*, e.name item_name, e.unit, e.price_kop, u.name assignee_name "
            "FROM tasks t JOIN estimate_items e ON e.id=t.estimate_item_id "
            "JOIN users u ON u.id=t.assignee_id WHERE t.project_id=? ORDER BY t.id", (pid,)):
        sums = conn.execute(
            "SELECT COALESCE(SUM(CASE WHEN status!='returned' THEN qty_milli ELSE 0 END),0) submitted,"
            " COALESCE(SUM(CASE WHEN status='submitted' THEN qty_milli ELSE 0 END),0) pending,"
            " COALESCE(SUM(CASE WHEN status='returned' THEN qty_milli ELSE 0 END),0) returned,"
            " COALESCE(SUM(CASE WHEN status='accepted' THEN COALESCE(accepted_milli,0) ELSE 0 END),0) accepted,"
            " COALESCE(SUM(CASE WHEN status='accepted' THEN invoiced_milli ELSE 0 END),0) invoiced "
            "FROM reports WHERE task_id=?", (t["id"],)).fetchone()
        _pct, _ov = task_progress(t["plan_milli"], sums["accepted"], t["due_date"])
        material_norms = [dict(row) for row in conn.execute(
            "SELECT n.material_id, m.name material_name, m.unit material_unit, n.qty_per_unit_milli "
            "FROM work_material_norms n JOIN materials m ON m.id=n.material_id "
            "WHERE n.company_id=? AND n.project_id=? AND n.estimate_item_id=? ORDER BY m.name",
            (user["company_id"], t["project_id"], t["estimate_item_id"]))]
        tasks.append({**dict(t), "material_norms": material_norms, "submitted_milli": sums["submitted"],
                      "pending_milli": sums["pending"], "returned_milli": sums["returned"],
                      "accepted_milli": sums["accepted"], "invoiced_milli": sums["invoiced"],
                      "remaining_milli": max(0, t["plan_milli"] - sums["accepted"]),
                      "progress_pct": _pct, "overdue": _ov})
    reports = [dict(r) for r in conn.execute(
        "SELECT r.*, t.project_id, COALESCE(r.accepted_name_snapshot, e.name) item_name, "
        "COALESCE(r.accepted_unit_snapshot, e.unit) unit, e.price_kop, u.name author_name, "
        "dec.name decider_name "
        "FROM reports r JOIN tasks t ON t.id=r.task_id "
        "JOIN estimate_items e ON e.id=t.estimate_item_id JOIN users u ON u.id=r.author_id "
        "LEFT JOIN users dec ON dec.id=r.decided_by "
        "WHERE t.project_id=? ORDER BY r.id DESC", (pid,))]
    report_ids = [r["id"] for r in reports]
    if report_ids:
        marks = ",".join("?" for _ in report_ids)
        photo_rows = conn.execute(
            f"SELECT id, report_id, name, size_bytes, created_at FROM project_files "
            f"WHERE report_id IN ({marks}) ORDER BY id", report_ids).fetchall()
        photos_by_report = {}
        for photo in photo_rows:
            photos_by_report.setdefault(photo["report_id"], []).append(dict(photo))
        for report in reports:
            report["photos"] = photos_by_report.get(report["id"], [])
            report["material_consumption"] = [dict(row) for row in conn.execute(
                "SELECT material_id, material_name_snapshot, material_unit_snapshot, "
                "norm_qty_per_unit_milli_snapshot, actual_qty_milli "
                "FROM report_material_usage WHERE report_id=? ORDER BY material_name_snapshot",
                (report["id"],))]
    else:
        photos_by_report = {}
    docs = []
    for r in conn.execute("SELECT * FROM documents WHERE project_id=? ORDER BY id", (pid,)):
        d = dict(r)
        paid = _invoice_paid_kop(conn, d["id"])
        d["paid_kop"] = int(paid)
        d["debt_kop"] = int(d["total_kop"] - paid) if d["kind"] == "invoice" and d.get("status", "issued") == "issued" else 0
        d["payment_status"] = ("voided" if d.get("status") == "voided" else
                               ("paid" if d["kind"] == "invoice" and paid >= d["total_kop"] and d["total_kop"] > 0 else
                                ("partial" if d["kind"] == "invoice" and paid > 0 else "issued")))
        docs.append(d)
    foremen = [dict(r) for r in conn.execute(
        "SELECT id, name, username, is_active FROM users "
        "WHERE company_id=? AND role='foreman' AND is_active=1 ORDER BY id",
        (user["company_id"],))]
    project_expenses = [dict(r) for r in conn.execute(
        "SELECT * FROM project_expenses WHERE company_id=? AND project_id=? "
        "ORDER BY expense_date DESC, id DESC",
        (user["company_id"], pid))]
    project_expenses_total_kop = sum(
        int(r["amount_kop"]) for r in project_expenses if r["status"] == "active")
    company = conn.execute("SELECT * FROM companies WHERE id=?", (user["company_id"],)).fetchone()
    h.send_json({"project": dict(p), "company": dict(company),
                 "estimate": items, "tasks": tasks, "reports": reports,
                 "documents": docs, "foremen": foremen,
                 "project_expenses": project_expenses,
                 "project_expenses_total_kop": project_expenses_total_kop,
                 "estimate_total_kop": est_kop, "invoiced_total_kop": inv_kop,
                 "accepted_total_kop": acc_kop, "unbilled_kop": unb_kop,
                 "billing_variance_kop": variance_kop,
                 "paid_kop": paid_kop, "debt_kop": inv_kop - paid_kop,
                 **advance_totals,
                 "work_progress_pct": project_work_progress(conn, pid)})



# ---------- прямые расходы объекта ----------
def _project_expense_project(conn, user, pid):
    project = conn.execute(
        "SELECT * FROM projects WHERE id=? AND company_id=?",
        (int(pid), user["company_id"])).fetchone()
    if not project:
        raise ApiError(404, "Объект не найден")
    return project


def _project_expense_row(conn, user, expense_id):
    row = conn.execute(
        "SELECT * FROM project_expenses WHERE id=? AND company_id=?",
        (int(expense_id), user["company_id"])).fetchone()
    if not row:
        raise ApiError(404, "Расход не найден")
    return row


@route("GET", r"/api/projects/(?P<pid>\d+)/expenses")
def list_project_expenses(h, conn, pid):
    user = h.require_user(conn, "owner")
    project = _project_expense_project(conn, user, pid)
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM project_expenses WHERE company_id=? AND project_id=? "
        "ORDER BY expense_date DESC, id DESC",
        (user["company_id"], project["id"]))]
    total = sum(int(r["amount_kop"]) for r in rows if r["status"] == "active")
    h.send_json({"expenses": rows, "active_total_kop": total,
                 "voided_total_kop": sum(int(r["amount_kop"]) for r in rows if r["status"] == "voided")})


@route("POST", r"/api/projects/(?P<pid>\d+)/expenses")
def create_project_expense(h, conn, pid):
    user = h.require_user(conn, "owner")
    project = _project_expense_project(conn, user, pid)
    body = h.json_body()
    expense_date = valid_date_str(body.get("expense_date"), "Дата расхода")
    category = str(body.get("category") or "").strip()
    if not category or len(category) > 80:
        raise ApiError(400, "Укажите категорию расхода (до 80 символов)")
    payee = str(body.get("payee") or "").strip()
    if len(payee) > 160:
        raise ApiError(400, "Получатель платежа не должен превышать 160 символов")
    amount_kop = price_to_kop(body.get("amount"), "Сумма расхода")
    method = str(body.get("method") or "bank").strip()
    if method not in ("bank", "cash", "card", "other"):
        raise ApiError(400, "Способ оплаты: банк, наличные, карта или другое")
    comment = str(body.get("comment") or "").strip()
    if len(comment) > 1000:
        raise ApiError(400, "Комментарий не должен превышать 1000 символов")
    request_id = str(body.get("request_id") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", request_id):
        raise ApiError(400, "Нужен request_id длиной 8–64 символа для защиты от повторной записи")
    fingerprint = hashlib.sha256(json.dumps({
        "project_id": int(project["id"]), "expense_date": expense_date,
        "category": category, "payee": payee, "amount_kop": amount_kop,
        "method": method, "comment": comment,
    }, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    with write_transaction(conn):
        current = _project_expense_project(conn, user, pid)
        if current["archived_at"]:
            raise ApiError(409, "Архивный объект доступен только для чтения")
        existing = conn.execute(
            "SELECT * FROM project_expenses WHERE company_id=? AND request_id=?",
            (user["company_id"], request_id)).fetchone()
        if existing:
            if existing["created_by"] != user["id"] or existing["request_fingerprint"] != fingerprint:
                raise ApiError(409, "Этот request_id уже использован для другой записи")
            h.send_json({"id": existing["id"], "status": existing["status"], "duplicate": True})
            return
        cur = conn.execute(
            "INSERT INTO project_expenses (company_id, project_id, expense_date, category, payee, "
            "amount_kop, method, comment, created_by, created_by_name, created_at, request_id, "
            "request_fingerprint) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (user["company_id"], project["id"], expense_date, category, payee, amount_kop,
             method, comment, user["id"], user.get("name", ""), now_iso(),
             request_id, fingerprint))
        log_audit(conn, user, "project_expense_created", "project_expense", cur.lastrowid,
                  f"{fmt_money(amount_kop)} · {category} · {payee or 'получатель не указан'}",
                  project_id=project["id"])
    h.send_json({"id": cur.lastrowid, "status": "active", "duplicate": False}, status=201)


@route("POST", r"/api/project-expenses/(?P<eid>\d+)/void")
def void_project_expense(h, conn, eid):
    user = h.require_user(conn, "owner")
    expense = _project_expense_row(conn, user, eid)
    body = h.json_body()
    reason = str(body.get("reason") or "").strip()
    if not reason or len(reason) > 500:
        raise ApiError(400, "Укажите причину аннулирования (до 500 символов)")
    with write_transaction(conn):
        current = _project_expense_row(conn, user, eid)
        project = _project_expense_project(conn, user, current["project_id"])
        if project["archived_at"]:
            raise ApiError(409, "Архивный объект доступен только для чтения")
        if current["status"] == "voided":
            if current["void_reason"] != reason:
                raise ApiError(409, "Расход уже аннулирован с другой причиной")
            h.send_json({"id": current["id"], "status": "voided", "duplicate": True})
            return
        conn.execute(
            "UPDATE project_expenses SET status='voided', void_reason=?, voided_at=?, voided_by=? "
            "WHERE id=? AND company_id=? AND status='active'",
            (reason, now_iso(), user["id"], current["id"], user["company_id"]))
        log_audit(conn, user, "project_expense_voided", "project_expense", current["id"],
                  f"{fmt_money(current['amount_kop'])} · {reason}",
                  project_id=current["project_id"])
    h.send_json({"id": current["id"], "status": "voided", "duplicate": False})


# ---------- согласование дополнительных работ ----------

def _change_order_project(conn, user, pid, allow_foreman=False):
    project = conn.execute(
        "SELECT * FROM projects WHERE id=? AND company_id=?",
        (int(pid), user["company_id"])).fetchone()
    if not project:
        raise ApiError(404, "Объект не найден")
    if allow_foreman and user["role"] == "foreman":
        member = conn.execute(
            "SELECT 1 FROM project_members WHERE project_id=? AND user_id=? AND company_id=?",
            (project["id"], user["id"], user["company_id"])).fetchone()
        if not member:
            raise ApiError(404, "Объект не найден")
    elif user["role"] != "owner":
        raise ApiError(403, "Недостаточно прав")
    return project


def _change_order_history(conn, row, user, event, details=""):
    conn.execute(
        "INSERT INTO change_order_history "
        "(change_order_id, company_id, actor_id, actor_name, event, details, created_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (row["id"], user["company_id"], user["id"], user.get("name", ""), event, (details or "")[:500], now_iso()))


@route("GET", r"/api/projects/(?P<pid>\d+)/change-orders")
def list_change_orders(h, conn, pid):
    user = h.require_user(conn)
    project = _change_order_project(conn, user, pid, allow_foreman=True)
    if user["role"] == "owner":
        rows = conn.execute(
            "SELECT co.*, u.name requester_name, d.name decider_name "
            "FROM change_orders co JOIN users u ON u.id=co.requested_by "
            "LEFT JOIN users d ON d.id=co.decided_by "
            "WHERE co.company_id=? AND co.project_id=? ORDER BY co.id DESC",
            (user["company_id"], project["id"])).fetchall()
    else:
        rows = conn.execute(
            "SELECT co.*, u.name requester_name, d.name decider_name "
            "FROM change_orders co JOIN users u ON u.id=co.requested_by "
            "LEFT JOIN users d ON d.id=co.decided_by "
            "WHERE co.company_id=? AND co.project_id=? AND co.requested_by=? ORDER BY co.id DESC",
            (user["company_id"], project["id"], user["id"])).fetchall()
    orders = []
    for row in rows:
        item = dict(row)
        item["history"] = [dict(event) for event in conn.execute(
            "SELECT h.event, h.details, h.created_at, h.actor_name "
            "FROM change_order_history h "
            "WHERE h.change_order_id=? AND h.company_id=? ORDER BY h.id",
            (row["id"], user["company_id"])).fetchall()]
        orders.append(item)
    h.send_json({"change_orders": orders})


@route("POST", r"/api/projects/(?P<pid>\d+)/change-orders")
def create_change_order(h, conn, pid):
    user = h.require_user(conn)
    if user["role"] != "foreman":
        raise ApiError(403, "Заявку на дополнительную работу создаёт прораб")
    project = _change_order_project(conn, user, pid, allow_foreman=True)
    body = h.json_body()
    description = str(body.get("description") or "").strip()
    unit = str(body.get("unit") or "").strip()
    comment = str(body.get("comment") or "").strip()
    request_id = str(body.get("request_id") or "").strip()
    if not description or len(description) > 300:
        raise ApiError(400, "Укажите наименование дополнительной работы (до 300 символов)")
    if not unit or len(unit) > 40:
        raise ApiError(400, "Укажите единицу измерения (до 40 символов)")
    if len(comment) > 2000:
        raise ApiError(400, "Комментарий не должен превышать 2000 символов")
    if not request_id or len(request_id) > 100:
        raise ApiError(400, "Не указан ключ запроса")
    qty = qty_to_milli(body.get("qty"), "Количество")
    fingerprint = hashlib.sha256(json.dumps(
        {"description": description, "unit": unit, "qty_milli": qty, "comment": comment},
        ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    with write_transaction(conn):
        current = conn.execute(
            "SELECT * FROM projects WHERE id=? AND company_id=?",
            (project["id"], user["company_id"])).fetchone()
        if not current:
            raise ApiError(404, "Объект не найден")
        if current["archived_at"]:
            raise ApiError(409, "Архивный объект доступен только для чтения")
        existing = conn.execute(
            "SELECT * FROM change_orders WHERE project_id=? AND request_id=?",
            (project["id"], request_id)).fetchone()
        if existing:
            if existing["request_fingerprint"] != fingerprint:
                raise ApiError(409, "Ключ запроса уже использован с другими данными")
            h.send_json({"id": existing["id"], "status": existing["status"], "duplicate": True})
            return
        cur = conn.execute(
            "INSERT INTO change_orders (company_id, project_id, request_id, request_fingerprint, "
            "description, unit, qty_milli, request_comment, requested_by, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (user["company_id"], project["id"], request_id, fingerprint,
             description, unit, qty, comment, user["id"], now_iso()))
        row = conn.execute("SELECT * FROM change_orders WHERE id=?", (cur.lastrowid,)).fetchone()
        _change_order_history(conn, row, user, "created",
                               f"{description}: {fmt_qty(qty)} {unit}. {comment}")
        log_audit(conn, user, "change_order_created", "change_order", row["id"],
                  f"Запрошена дополнительная работа: {description}, {fmt_qty(qty)} {unit}",
                  project_id=project["id"])
    h.send_json({"id": cur.lastrowid, "status": "pending", "duplicate": False}, status=201)


@route("POST", r"/api/change-orders/(?P<oid>\d+)/decision")
def decide_change_order(h, conn, oid):
    user = h.require_user(conn, "owner")
    body = h.json_body()
    action = str(body.get("action") or "").strip().lower()
    comment = str(body.get("comment") or "").strip()
    if action not in ("approve", "reject"):
        raise ApiError(400, "Неизвестное решение")
    if action == "reject" and not comment:
        raise ApiError(400, "Укажите причину отклонения")
    if len(comment) > 2000:
        raise ApiError(400, "Комментарий не должен превышать 2000 символов")
    with write_transaction(conn):
        row = conn.execute(
            "SELECT co.*, p.archived_at FROM change_orders co "
            "JOIN projects p ON p.id=co.project_id "
            "WHERE co.id=? AND co.company_id=?",
            (int(oid), user["company_id"])).fetchone()
        if not row:
            raise ApiError(404, "Заявка не найдена")
        if row["status"] != "pending":
            raise ApiError(409, "Заявка уже рассмотрена")
        if row["archived_at"]:
            raise ApiError(409, "Архивный объект доступен только для чтения")
        if action == "reject":
            conn.execute(
                "UPDATE change_orders SET status='rejected', decided_at=?, decided_by=?, "
                "decision_comment=? WHERE id=? AND status='pending'",
                (now_iso(), user["id"], comment, row["id"]))
            _change_order_history(conn, row, user, "rejected", comment)
            log_audit(conn, user, "change_order_rejected", "change_order", row["id"],
                      comment, project_id=row["project_id"])
            h.send_json({"id": row["id"], "status": "rejected"})
            return
        confirmed = body.get("customer_confirmed") is True
        confirmation_ref = str(body.get("customer_confirmation_ref") or "").strip()
        if not confirmed or not confirmation_ref or len(confirmation_ref) > 500:
            raise ApiError(400, "Для утверждения обязательно подтвердите согласие заказчика и укажите реквизит/способ подтверждения")
        price = price_to_kop(body.get("price"), "Цена")
        due = valid_date_str(body.get("due_date"), "Срок")
        try:
            assignee_id = int(body.get("assignee_id"))
        except (TypeError, ValueError):
            raise ApiError(400, "Выберите ответственного прораба")
        project = conn.execute(
            "SELECT * FROM projects WHERE id=? AND company_id=?",
            (row["project_id"], user["company_id"])).fetchone()
        foreman = conn.execute(
            "SELECT * FROM users WHERE id=? AND company_id=? AND role='foreman' AND is_active=1",
            (assignee_id, user["company_id"])).fetchone()
        if not foreman:
            raise ApiError(400, "Выберите активного прораба своей компании")
        if not conn.execute(
            "SELECT 1 FROM project_members WHERE project_id=? AND user_id=? AND company_id=?",
            (project["id"], foreman["id"], user["company_id"])).fetchone():
            raise ApiError(400, "Сначала назначьте прораба в команду объекта")
        item_cur = conn.execute(
            "INSERT INTO estimate_items (project_id, name, unit, qty_milli, price_kop, source_row, created_at) "
            "VALUES (?,?,?,?,?,NULL,?)",
            (project["id"], row["description"], row["unit"], row["qty_milli"], price, now_iso()))
        task_cur = conn.execute(
            "INSERT INTO tasks (project_id, estimate_item_id, assignee_id, due_date, plan_milli, "
            "created_at, start_date, depends_on_id) VALUES (?,?,?,?,?,?,?,NULL)",
            (project["id"], item_cur.lastrowid, foreman["id"], due, row["qty_milli"], now_iso(), due))
        conn.execute(
            "UPDATE change_orders SET status='approved', decided_at=?, decided_by=?, decision_comment=?, "
            "customer_confirmed=1, customer_confirmation_ref=?, approved_price_kop=?, assignee_id=?, "
            "due_date=?, estimate_item_id=?, task_id=? WHERE id=? AND status='pending'",
            (now_iso(), user["id"], comment, confirmation_ref, price, foreman["id"], due,
             item_cur.lastrowid, task_cur.lastrowid, row["id"]))
        _ensure_project_foreman_member(conn, user, project, foreman)
        _change_order_history(conn, row, user, "approved",
            f"Заказчик подтвердил: {confirmation_ref}; цена {fmt_money(price)}; "
            f"прораб {foreman['name']}; срок {due}. {comment}")
        log_audit(conn, user, "change_order_approved", "change_order", row["id"],
                  f"Созданы позиция сметы №{item_cur.lastrowid} и задача №{task_cur.lastrowid}; "
                  f"подтверждение заказчика: {confirmation_ref}",
                  project_id=project["id"])
    h.send_json({"id": row["id"], "status": "approved",
                 "estimate_item_id": item_cur.lastrowid, "task_id": task_cur.lastrowid})


# ---------- импорт ----------

def get_project_owner(conn, h, pid):
    user = h.require_user(conn, "owner")
    p = conn.execute("SELECT * FROM projects WHERE id=? AND company_id=?",
                     (int(pid), user["company_id"])).fetchone()
    if not p:
        raise ApiError(404, "Объект не найден")
    return user, p


@route("POST", r"/api/projects/(?P<pid>\d+)/estimate/parse")
def import_parse(h, conn, pid):
    get_project_owner(conn, h, pid)
    filename, data = decode_upload(h.json_body())
    rows = parse_grid(filename, data)
    if not rows:
        raise ApiError(400, "В файле нет строк")
    mapping, has_header = guess_mapping(rows)
    h.send_json({"filename": filename, "rows_preview": rows[:30], "total_rows": len(rows),
                 "width": max(len(r) for r in rows), "suggested_mapping": mapping,
                 "has_header": has_header})


@route("POST", r"/api/projects/(?P<pid>\d+)/estimate/preview")
def import_preview(h, conn, pid):
    _, p = get_project_owner(conn, h, pid)
    body = h.json_body()
    filename, data = decode_upload(body)
    rows = parse_grid(filename, data)
    width = max((len(r) for r in rows), default=0)
    mapping = validate_mapping(body.get("mapping"), width)
    has_header = bool(body.get("has_header"))
    checked = validate_rows(rows, mapping, has_header)
    valid = [r for r in checked if r["ok"]]
    fp = import_fingerprint(data, mapping)
    dup = conn.execute("SELECT * FROM imports WHERE project_id=? AND fingerprint=?",
                       (p["id"], fp)).fetchone()
    h.send_json({
        "rows": checked, "valid_count": len(valid), "invalid_count": len(checked) - len(valid),
        "total_kop": sum(r["amount_kop"] for r in valid),
        "duplicate": bool(dup),
        "duplicate_info": dict(dup) if dup else None,
    })


@route("POST", r"/api/projects/(?P<pid>\d+)/estimate/commit")
def import_commit(h, conn, pid):
    user, p = get_project_owner(conn, h, pid)
    body = h.json_body()
    filename, data = decode_upload(body)
    rows = parse_grid(filename, data)
    width = max((len(r) for r in rows), default=0)
    mapping = validate_mapping(body.get("mapping"), width)
    checked = validate_rows(rows, mapping, bool(body.get("has_header")))
    valid = [r for r in checked if r["ok"]]
    fp = import_fingerprint(data, mapping)
    with _write_lock:
        conn.execute("BEGIN IMMEDIATE")
        try:
            dup = conn.execute("SELECT * FROM imports WHERE project_id=? AND fingerprint=?",
                               (p["id"], fp)).fetchone()
            if dup:
                conn.execute("ROLLBACK")
                h.send_json({"added": 0, "skipped": len(checked), "duplicate": True,
                             "message": "Этот файл с тем же сопоставлением уже импортирован на этот "
                                        "объект. Дубли не добавлены."})
                return
            if not valid:
                conn.execute("ROLLBACK")
                raise ApiError(422, "Нет корректных строк: исправьте ошибки в файле и загрузите снова. "
                                    "Ни одна позиция не добавлена.",
                               rows=[r for r in checked if not r["ok"]], added=0)
            conn.execute("INSERT INTO imports (project_id, fingerprint, filename, added, created_at) "
                         "VALUES (?,?,?,?,?)", (p["id"], fp, filename, len(valid), now_iso()))
            for r in valid:
                conn.execute("INSERT INTO estimate_items (project_id, name, unit, qty_milli, price_kop,"
                             " source_row, created_at) VALUES (?,?,?,?,?,?,?)",
                             (p["id"], r["name"], r["unit"], r["qty_milli"], r["price_kop"],
                              r["row_num"], now_iso()))
            log_audit(conn, user, "estimate_imported", "project", p["id"],
                      f"{filename}: добавлено позиций {len(valid)}", project_id=p["id"])
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    h.send_json({"added": len(valid), "skipped": len(checked) - len(valid), "duplicate": False,
                 "total_kop": sum(r["amount_kop"] for r in valid),
                 "message": f"Добавлено позиций: {len(valid)}. Строки с ошибками пропущены: "
                            f"{len(checked) - len(valid)}."})


@route("PATCH", r"/api/estimate-items/(?P<iid>\d+)")
def edit_item(h, conn, iid):
    user = h.require_user(conn, "owner")
    body = h.json_body()
    fields, values = [], []
    if "price" in body:
        fields.append("price_kop=?"); values.append(price_to_kop(body["price"]))
    new_qty_milli = None
    if "qty" in body:
        new_qty_milli = qty_to_milli(body["qty"])
        fields.append("qty_milli=?"); values.append(new_qty_milli)
    if "name" in body:
        if not str(body["name"]).strip():
            raise ApiError(400, "Наименование обязательно")
        fields.append("name=?"); values.append(str(body["name"]).strip())
    if "unit" in body:
        if not str(body["unit"]).strip():
            raise ApiError(400, "Единица обязательна")
        fields.append("unit=?"); values.append(str(body["unit"]).strip())
    if "norm_code" in body or "norm_source" in body:
        norm_code, norm_source = clean_norm_fields(body)
        fields.append("norm_code=?"); values.append(norm_code)
        fields.append("norm_source=?"); values.append(norm_source)
    if not fields:
        raise ApiError(400, "Нечего обновлять")
    changed = ", ".join(k for k in ("name", "unit", "qty", "price", "norm_code", "norm_source") if k in body)
    with _write_lock:
        conn.execute("BEGIN IMMEDIATE")
        try:
            item = conn.execute(
                "SELECT e.* FROM estimate_items e JOIN projects p ON p.id=e.project_id "
                "WHERE e.id=? AND p.company_id=?", (int(iid), user["company_id"])).fetchone()
            if not item:
                raise ApiError(404, "Позиция не найдена")
            if new_qty_milli is not None:
                allocated = conn.execute(
                    "SELECT COALESCE(SUM(plan_milli),0) total FROM tasks WHERE estimate_item_id=?",
                    (item["id"],)).fetchone()["total"]
                accepted = conn.execute(
                    "SELECT COALESCE(SUM(r.accepted_milli),0) total FROM reports r "
                    "JOIN tasks t ON t.id=r.task_id WHERE t.estimate_item_id=? AND r.status='accepted'",
                    (item["id"],)).fetchone()["total"]
                if new_qty_milli < max(allocated, accepted):
                    raise ApiError(409,
                        f"Нельзя уменьшить сметное количество до {fmt_qty(new_qty_milli)}: "
                        f"распределено по задачам {fmt_qty(allocated)}, принято {fmt_qty(accepted)}. "
                        "Сначала скорректируйте план работ.")
            conn.execute(f"UPDATE estimate_items SET {', '.join(fields)} WHERE id=?",
                         values + [item["id"]])
            log_audit(conn, user, "estimate_item_edited", "estimate_item", item["id"],
                      f"Позиция «{item['name']}»: изменены поля: {changed}",
                      project_id=item["project_id"])
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    h.send_json({"ok": True, "note": "Ранее принятые работы и выпущенные документы сохраняют снимок "
                                     "наименования, единицы и ставки на момент приёмки/выпуска."})


@route("POST", r"/api/projects/(?P<pid>\d+)/estimate/manual")
def add_manual_item(h, conn, pid):
    user, p = get_project_owner(conn, h, pid)
    body = h.json_body()
    name = str(body.get("name") or "").strip()
    unit = str(body.get("unit") or "").strip()
    if not name:
        raise ApiError(400, "Наименование обязательно")
    if not unit:
        raise ApiError(400, "Единица обязательна")
    qty = qty_to_milli(body.get("qty"), "Количество")
    price = price_to_kop(body.get("price"), "Цена")
    norm_code, norm_source = clean_norm_fields(body)
    with write_transaction(conn):
        p = conn.execute("SELECT * FROM projects WHERE id=? AND company_id=?",
                         (p["id"], user["company_id"])).fetchone()
        if not p:
            raise ApiError(404, "Объект не найден")
        cur = conn.execute("INSERT INTO estimate_items (project_id, name, unit, qty_milli, price_kop,"
                           " source_row, norm_code, norm_source, created_at) VALUES (?,?,?,?,?,NULL,?,?,?)",
                           (p["id"], name, unit, qty, price, norm_code, norm_source, now_iso()))
        log_audit(conn, user, "estimate_item_manual", "estimate_item", cur.lastrowid,
                  f"Вручную: «{name}» {fmt_qty(qty)} {unit} × {fmt_money(price)}", project_id=p["id"])
    h.send_json({"id": cur.lastrowid, "amount_kop": line_amount_kop(qty, price)}, status=201)


@route("POST", r"/api/estimate-items/(?P<iid>\d+)/to-price-book")
def item_to_price_book(h, conn, iid):
    user = h.require_user(conn, "owner")
    body = h.json_body()
    section = str(body.get("section") or "").strip()[:100]
    note = str(body.get("note") or "").strip()[:500]
    body_norm_code, body_norm_source = clean_norm_fields(body)
    try:
        with write_transaction(conn):
            item = conn.execute(
                "SELECT e.* FROM estimate_items e JOIN projects pr ON pr.id=e.project_id "
                "WHERE e.id=? AND pr.company_id=?", (int(iid), user["company_id"])).fetchone()
            if not item:
                raise ApiError(404, "Позиция не найдена")
            norm_code = body_norm_code or str(item["norm_code"] or "")
            norm_source = body_norm_source or str(item["norm_source"] or "")
            if norm_code and not norm_source:
                raise ApiError(400, "Для кода нормы укажите источник (например, ФСНБ-2022, ФГИС ЦС)")
            cur = conn.execute("INSERT INTO price_book (company_id, name, unit, qty_milli, price_kop,"
                               " section, note, norm_code, norm_source, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                               (user["company_id"], item["name"], item["unit"], item["qty_milli"],
                                item["price_kop"], section, note, norm_code, norm_source, now_iso()))
            log_audit(conn, user, "price_book_added", "price_book", cur.lastrowid,
                      f"В справочник: «{item['name']}» {item['unit']} × {fmt_money(item['price_kop'])}",
                      project_id=item["project_id"])
    except sqlite3.IntegrityError as exc:
        if getattr(exc, "sqlite_errorname", "") != "SQLITE_CONSTRAINT_UNIQUE":
            raise
        raise ApiError(400, "Такая позиция (наименование + единица) уже есть в справочнике")
    h.send_json({"id": cur.lastrowid}, status=201)


# ---------- задачи ----------

@route("POST", r"/api/projects/(?P<pid>\d+)/tasks")
def create_task(h, conn, pid):
    user, p = get_project_owner(conn, h, pid)
    body = h.json_body()
    due = valid_date_str(body.get("due_date"), "Срок")
    start_raw = str(body.get("start_date") or "").strip()
    start = valid_date_str(start_raw, "Начало") if start_raw else due
    if start > due:
        raise ApiError(400, "Начало задачи позже срока: укажите начало не позже срока")
    dep_id = body.get("depends_on_id")
    if dep_id in (None, ""):
        dep_id = None
    plan = qty_to_milli(body.get("plan_qty"), "План")

    # Активность назначаемого прораба, смета и зависимость читаются после
    # получения write-lock. Иначе параллельная деактивация могла бы пройти
    # между проверкой is_active и созданием задачи.
    with _write_lock:
        conn.execute("BEGIN IMMEDIATE")
        try:
            item = conn.execute("SELECT * FROM estimate_items WHERE id=? AND project_id=?",
                                (body.get("estimate_item_id"), p["id"])).fetchone()
            if not item:
                raise ApiError(400, "Выберите позицию сметы")
            if p["archived_at"]:
                raise ApiError(409, "Архивный объект доступен только для чтения")
            allocated = conn.execute(
                "SELECT COALESCE(SUM(plan_milli),0) total FROM tasks WHERE estimate_item_id=?",
                (item["id"],)).fetchone()["total"]
            available = max(0, item["qty_milli"] - allocated)
            if plan > available:
                raise ApiError(400,
                    f"Нельзя распределить больше сметного объёма: в смете "
                    f"{fmt_qty(item['qty_milli'])} {item['unit']}, уже распределено "
                    f"{fmt_qty(allocated)}, доступно {fmt_qty(available)}.")
            foreman = conn.execute(
                "SELECT * FROM users WHERE id=? AND company_id=? AND role='foreman' AND is_active=1",
                (body.get("assignee_id"), p["company_id"])).fetchone()
            if not foreman:
                raise ApiError(400, "Выберите активного прораба")
            if dep_id is not None:
                dep = conn.execute("SELECT id FROM tasks WHERE id=? AND project_id=?",
                                   (dep_id, p["id"])).fetchone()
                if not dep:
                    raise ApiError(400, "Предшествующая задача не найдена на этом объекте")
                dep_id = dep["id"]
            cur = conn.execute(
                "INSERT INTO tasks (project_id, estimate_item_id, assignee_id, due_date,"
                " plan_milli, created_at, start_date, depends_on_id) VALUES (?,?,?,?,?,?,?,?)",
                (p["id"], item["id"], foreman["id"], due, plan, now_iso(), start, dep_id))
            _ensure_project_foreman_member(conn, user, p, foreman)
            log_audit(conn, user, "task_created", "task", cur.lastrowid,
                      f"{item['name']}: план {fmt_qty(plan)} {item['unit']}, прораб {foreman['name']}, "
                      f"период {start} — {due}" + (f", после задачи №{dep_id}" if dep_id else ""),
                      project_id=p["id"])
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    h.send_json({"id": cur.lastrowid, "unit": item["unit"], "price_kop": item["price_kop"]})


@route("PATCH", r"/api/tasks/(?P<tid>\d+)")
def edit_task(h, conn, tid):
    user = h.require_user(conn, "owner")
    body = h.json_body()
    # Все чтения, проверки зависимостей, запись и аудит сериализованы:
    # параллельное изменение графа задач не может создать цикл.
    with write_transaction(conn):
        task = conn.execute(
            "SELECT t.* FROM tasks t JOIN projects pr ON pr.id=t.project_id "
            "WHERE t.id=? AND pr.company_id=?", (int(tid), user["company_id"])).fetchone()
        if not task:
            raise ApiError(404, "Задача не найдена")
        start = task["start_date"] or task["due_date"]
        due = task["due_date"]
        plan_milli = task["plan_milli"]
        if "plan_qty" in body:
            plan_milli = qty_to_milli(body["plan_qty"], "План")
            accepted_for_task = conn.execute(
                "SELECT COALESCE(SUM(accepted_milli),0) total FROM reports "
                "WHERE task_id=? AND status='accepted'", (task["id"],)
            ).fetchone()["total"]
            other_allocated = conn.execute(
                "SELECT COALESCE(SUM(plan_milli),0) total FROM tasks "
                "WHERE estimate_item_id=? AND id<>?",
                (task["estimate_item_id"], task["id"])
            ).fetchone()["total"]
            item = conn.execute(
                "SELECT qty_milli FROM estimate_items WHERE id=?",
                (task["estimate_item_id"],)
            ).fetchone()
            available_for_task = max(0, item["qty_milli"] - other_allocated)
            if plan_milli < accepted_for_task:
                raise ApiError(409,
                    f"Нельзя установить план ниже уже принятого объёма "
                    f"{fmt_qty(accepted_for_task)}.")
            if plan_milli > available_for_task:
                raise ApiError(400,
                    f"План задачи превышает свободный остаток позиции сметы: "
                    f"доступно {fmt_qty(available_for_task)}.")
        if body.get("start_date") not in (None, ""):
            start = valid_date_str(body["start_date"], "Начало")
        if body.get("due_date") not in (None, ""):
            due = valid_date_str(body["due_date"], "Срок")
        if start > due:
            raise ApiError(400, "Начало задачи позже срока: укажите начало не позже срока")
        dep_id = task["depends_on_id"]
        if "depends_on_id" in body:
            raw_dep = body.get("depends_on_id")
            if raw_dep in (None, ""):
                dep_id = None
            else:
                try:
                    raw_dep_int = int(raw_dep)
                except (TypeError, ValueError):
                    raise ApiError(400, "Предшествующая задача указана неверно")
                if raw_dep_int == task["id"]:
                    raise ApiError(400, "Задача не может зависеть сама от себя")
                dep = conn.execute("SELECT id FROM tasks WHERE id=? AND project_id=?",
                                   (raw_dep_int, task["project_id"])).fetchone()
                if not dep:
                    raise ApiError(400, "Предшествующая задача не найдена на этом объекте")
                dep_id = dep["id"]
                rows = conn.execute("SELECT id, depends_on_id FROM tasks WHERE project_id=?",
                                    (task["project_id"],)).fetchall()
                edges = {r["id"]: (dep_id if r["id"] == task["id"] else r["depends_on_id"]) for r in rows}
                if _detect_cycles(edges):
                    raise ApiError(400, "Зависимость создаёт цикл: выберите другую предшествующую задачу")
        conn.execute("UPDATE tasks SET start_date=?, due_date=?, depends_on_id=?, plan_milli=? WHERE id=?",
                     (start, due, dep_id, plan_milli, task["id"]))
        audit_text = f"Период {start} — {due}"
        if plan_milli != task["plan_milli"]:
            audit_text += f", план {fmt_qty(task['plan_milli'])} → {fmt_qty(plan_milli)}"
        audit_text += (f", после задачи №{dep_id}" if dep_id else ", без предшествующей")
        log_audit(conn, user, "task_edited", "task", task["id"], audit_text,
                  project_id=task["project_id"])
    h.send_json({"ok": True, "start_date": start, "due_date": due,
                 "depends_on_id": dep_id, "plan_milli": plan_milli})

@route("GET", r"/api/my/tasks")
def my_tasks(h, conn):
    user = h.require_user(conn, "foreman")
    tasks = []
    for t in conn.execute(
            "SELECT t.*, e.name item_name, e.unit, e.price_kop, p.name project_name "
            "FROM tasks t JOIN estimate_items e ON e.id=t.estimate_item_id "
            "JOIN projects p ON p.id=t.project_id WHERE t.assignee_id=? ORDER BY t.id", (user["id"],)):
        sums = conn.execute(
            "SELECT COALESCE(SUM(CASE WHEN status!='returned' THEN qty_milli ELSE 0 END),0) submitted,"
            " COALESCE(SUM(CASE WHEN status='submitted' THEN qty_milli ELSE 0 END),0) pending,"
            " COALESCE(SUM(CASE WHEN status='returned' THEN qty_milli ELSE 0 END),0) returned,"
            " COALESCE(SUM(CASE WHEN status='accepted' THEN COALESCE(accepted_milli,0) ELSE 0 END),0) accepted "
            "FROM reports WHERE task_id=?",
            (t["id"],)).fetchone()
        _pct, _ov = task_progress(t["plan_milli"], sums["accepted"], t["due_date"])
        material_norms = [dict(row) for row in conn.execute(
            "SELECT n.material_id, m.name material_name, m.unit material_unit, n.qty_per_unit_milli "
            "FROM work_material_norms n JOIN materials m ON m.id=n.material_id "
            "WHERE n.company_id=? AND n.project_id=? AND n.estimate_item_id=? ORDER BY m.name",
            (user["company_id"], t["project_id"], t["estimate_item_id"]))]
        tasks.append({**dict(t), "material_norms": material_norms, "submitted_milli": sums["submitted"],
                      "pending_milli": sums["pending"], "returned_milli": sums["returned"],
                      "accepted_milli": sums["accepted"],
                      "remaining_milli": max(0, t["plan_milli"] - sums["accepted"]),
                      "progress_pct": _pct, "overdue": _ov})
    h.send_json({"tasks": tasks})


# ---------- отчёты прораба ----------

@route("POST", r"/api/reports")
def create_report(h, conn):
    user = h.require_user(conn, "foreman")
    body = h.json_body()
    qty = qty_to_milli(body.get("qty"))
    if qty > 10 ** 12:
        raise ApiError(400, "Количество слишком большое: проверьте ввод")
    work_date = str(body.get("work_date") or datetime.now(timezone.utc).date().isoformat()).strip()
    try:
        if datetime.strptime(work_date, "%Y-%m-%d").date().isoformat() != work_date:
            raise ValueError("invalid date")
    except ValueError:
        raise ApiError(400, "Дата выполнения должна быть в формате ГГГГ-ММ-ДД")
    raw_consumption = body.get("material_consumption") or []
    if not isinstance(raw_consumption, list) or len(raw_consumption) > 100:
        raise ApiError(400, "Некорректный список фактического расхода материалов")
    material_consumption = []
    seen_materials = set()
    for entry in raw_consumption:
        if not isinstance(entry, dict):
            raise ApiError(400, "Строка расхода материала заполнена неверно")
        try:
            material_id = int(entry.get("material_id"))
        except (TypeError, ValueError):
            raise ApiError(400, "В строке расхода не выбран материал")
        if material_id in seen_materials:
            raise ApiError(400, "Один материал указан в расходе несколько раз")
        seen_materials.add(material_id)
        material_qty = qty_to_milli(entry.get("qty"), "Фактический расход")
        material_consumption.append((material_id, material_qty))
    material_consumption.sort()
    comment = str(body.get("comment") or "").strip()
    if len(comment) > 2000:
        raise ApiError(400, "Комментарий длиннее 2000 символов")
    request_id = str(body.get("request_id") or "").strip()
    if request_id and not re.match(r"^[A-Za-z0-9_-]{8,64}$", request_id):
        raise ApiError(400, "Идентификатор отчёта должен содержать 8–64 символа: латиница, цифры, дефис или подчёркивание")

    with _write_lock:
        conn.execute("BEGIN IMMEDIATE")
        try:
            # Повторно проверяем активность автора и назначение задачи уже под
            # write-lock. Деактивация не должна пересекаться с отправкой отчёта
            # так, чтобы запрос, начавшийся после неё, всё ещё проходил.
            active_user = conn.execute(
                "SELECT id FROM users WHERE id=? AND company_id=? "
                "AND role='foreman' AND is_active=1",
                (user["id"], user["company_id"])).fetchone()
            if not active_user:
                raise ApiError(403, "Учётная запись отключена. Обратитесь к владельцу компании.")
            task = conn.execute(
                "SELECT * FROM tasks WHERE id=? AND assignee_id=?",
                (body.get("task_id"), user["id"])).fetchone()
            if not task:
                raise ApiError(403, "Можно сдавать работы только по своим задачам")

            if request_id:
                existing = conn.execute(
                    "SELECT * FROM reports WHERE request_id=?", (request_id,)).fetchone()
                if existing:
                    same_request = (
                        existing["author_id"] == user["id"]
                        and existing["task_id"] == task["id"]
                        and existing["qty_milli"] == qty
                        and existing["comment"] == comment
                        and (not body.get("work_date") or existing["work_date"] == work_date)
                    )
                    existing_usage = conn.execute(
                        "SELECT material_id, actual_qty_milli FROM report_material_usage "
                        "WHERE report_id=? AND actual_qty_milli IS NOT NULL ORDER BY material_id",
                        (existing["id"],)).fetchall()
                    same_request = same_request and [
                        (int(row["material_id"]), int(row["actual_qty_milli"])) for row in existing_usage
                    ] == material_consumption
                    if not same_request:
                        raise ApiError(409, "Этот идентификатор уже использован для другого отчёта")
                    conn.execute("ROLLBACK")
                    h.send_json({"id": existing["id"], "status": existing["status"],
                                 "idempotent": True})
                    return

            stamp = now_iso()
            cur = conn.execute(
                "INSERT INTO reports (task_id, author_id, qty_milli, comment, request_id, work_date, created_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (task["id"], user["id"], qty, comment, request_id or None, work_date, stamp))
            report_id = cur.lastrowid
            norm_rows = conn.execute(
                "SELECT n.id norm_id, n.material_id, n.qty_per_unit_milli, m.name, m.unit "
                "FROM work_material_norms n JOIN materials m ON m.id=n.material_id "
                "WHERE n.company_id=? AND n.project_id=? AND n.estimate_item_id=? "
                "ORDER BY n.material_id",
                (user["company_id"], task["project_id"], task["estimate_item_id"])).fetchall()
            usage_by_material = {mid: amount for mid, amount in material_consumption}
            known_materials = {int(row["material_id"]) for row in norm_rows}
            if material_consumption:
                material_ids = [mid for mid, _amount in material_consumption]
                marks = ",".join("?" for _ in material_ids)
                scoped = conn.execute(
                    f"SELECT id FROM materials WHERE company_id=? AND project_id=? AND id IN ({marks})",
                    (user["company_id"], task["project_id"], *material_ids)).fetchall()
                if len(scoped) != len(material_ids):
                    raise ApiError(400, "Фактический расход содержит материал с другого объекта")
            for norm in norm_rows:
                conn.execute(
                    "INSERT INTO report_material_usage "
                    "(report_id, material_id, material_name_snapshot, material_unit_snapshot, "
                    "norm_id_snapshot, norm_qty_per_unit_milli_snapshot, actual_qty_milli, created_at) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (report_id, norm["material_id"], norm["name"], norm["unit"],
                     norm["norm_id"], norm["qty_per_unit_milli"],
                     usage_by_material.get(int(norm["material_id"])), stamp))
            for material_id, actual_qty in material_consumption:
                if material_id in known_materials:
                    continue
                material = conn.execute(
                    "SELECT name, unit FROM materials WHERE id=? AND company_id=? AND project_id=?",
                    (material_id, user["company_id"], task["project_id"])).fetchone()
                conn.execute(
                    "INSERT INTO report_material_usage "
                    "(report_id, material_id, material_name_snapshot, material_unit_snapshot, "
                    "norm_id_snapshot, norm_qty_per_unit_milli_snapshot, actual_qty_milli, created_at) "
                    "VALUES (?,?,?,?,NULL,NULL,?,?)",
                    (report_id, material_id, material["name"], material["unit"], actual_qty, stamp))
            log_audit(conn, user, "report_created", "report", report_id,
                      f"Сдано {fmt_qty(qty)} на {work_date}; фактический расход: "
                      f"{len(material_consumption)} поз.", project_id=task["project_id"])
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    h.send_json({"id": report_id, "status": "submitted", "idempotent": False})



@route("POST", r"/api/reports/(?P<rid>\d+)/photos")
def upload_report_photos(h, conn, rid):
    user = h.require_user(conn)
    body = h.json_body()
    photos = body.get("photos")
    request_id = str(body.get("request_id") or "").strip()
    if not re.match(r"^[A-Za-z0-9_-]{8,64}$", request_id):
        raise ApiError(400, "Нужен корректный идентификатор загрузки фотографий")
    if not isinstance(photos, list) or not photos or len(photos) > 8:
        raise ApiError(400, "К одному отчёту можно приложить от 1 до 8 фотографий за раз")
    report = conn.execute(
        "SELECT r.*, t.project_id, p.company_id FROM reports r "
        "JOIN tasks t ON t.id=r.task_id JOIN projects p ON p.id=t.project_id "
        "WHERE r.id=? AND p.company_id=?", (int(rid), user["company_id"])).fetchone()
    if not report:
        raise ApiError(404, "Отчёт не найден")
    if user["role"] == "foreman" and report["author_id"] != user["id"]:
        raise ApiError(403, "Можно прикладывать фотографии только к собственным отчётам")
    if user["role"] not in ("owner", "foreman"):
        raise ApiError(403, "Недостаточно прав")
    decoded = []
    total_bytes = 0
    digest = hashlib.sha256()
    allowed = {
        ".jpg": ("image/jpeg", lambda b: b.startswith(b"\xff\xd8\xff")),
        ".jpeg": ("image/jpeg", lambda b: b.startswith(b"\xff\xd8\xff")),
        ".png": ("image/png", lambda b: b.startswith(b"\x89PNG\r\n\x1a\n")),
        ".webp": ("image/webp", lambda b: len(b) >= 12 and b[:4] == b"RIFF" and b[8:12] == b"WEBP"),
    }
    for item in photos:
        if not isinstance(item, dict):
            raise ApiError(400, "Некорректная запись фотографии")
        filename = str(item.get("filename") or "photo.jpg").replace("\\", "/").split("/")[-1][:180]
        ext = Path(filename).suffix.lower()
        if ext not in allowed:
            raise ApiError(400, "Поддерживаются только фотографии JPG, PNG и WebP")
        try:
            data = base64.b64decode(item.get("content_b64") or "", validate=True)
        except Exception:
            raise ApiError(400, "Не удалось прочитать одну из фотографий")
        if not data or len(data) > 5 * 1024 * 1024:
            raise ApiError(413, "Каждая фотография должна быть не пустой и не больше 5 МБ")
        mime, signature_ok = allowed[ext]
        if not signature_ok(data):
            raise ApiError(400, f"Файл «{filename}» не соответствует формату изображения")
        total_bytes += len(data)
        if total_bytes > 16 * 1024 * 1024:
            raise ApiError(413, "Общий размер фотографий не должен превышать 16 МБ")
        digest.update(filename.encode("utf-8"))
        digest.update(b"\\0")
        digest.update(data)
        decoded.append((filename, mime, data))
    fingerprint = digest.hexdigest()
    with write_transaction(conn):
        fresh = conn.execute(
            "SELECT r.*, t.project_id, p.company_id FROM reports r "
            "JOIN tasks t ON t.id=r.task_id JOIN projects p ON p.id=t.project_id "
            "WHERE r.id=? AND p.company_id=?", (int(rid), user["company_id"])).fetchone()
        if not fresh:
            raise ApiError(404, "Отчёт не найден")
        if user["role"] == "foreman" and fresh["author_id"] != user["id"]:
            raise ApiError(403, "Можно прикладывать фотографии только к собственным отчётам")
        existing_batch = conn.execute(
            "SELECT fingerprint FROM report_photo_batches WHERE report_id=? AND request_id=?",
            (int(rid), request_id)).fetchone()
        if existing_batch:
            if existing_batch["fingerprint"] != fingerprint:
                raise ApiError(409, "Идентификатор загрузки уже использован для других фотографий")
            existing = conn.execute(
                "SELECT id, report_id, name, size_bytes, created_at FROM project_files "
                "WHERE report_id=? AND upload_request_id=? ORDER BY id",
                (int(rid), request_id)).fetchall()
            h.send_json({"photos": [dict(x) for x in existing], "idempotent": True})
            return
        current_count = conn.execute(
            "SELECT COUNT(*) c FROM project_files WHERE report_id=?", (int(rid),)).fetchone()["c"]
        if current_count + len(decoded) > 8:
            raise ApiError(409, "К отчёту можно приложить не более 8 фотографий")
        conn.execute(
            "INSERT INTO report_photo_batches (report_id, request_id, fingerprint, created_at) "
            "VALUES (?,?,?,?)", (int(rid), request_id, fingerprint, now_iso()))
        ids = []
        for filename, mime, data in decoded:
            cur = conn.execute(
                "INSERT INTO project_files (project_id, company_id, kind, name, mime, size_bytes, "
                "data, created_by, created_at, report_id, upload_request_id) "
                "VALUES (?,?, 'photo', ?, ?, ?, ?, ?, ?, ?, ?)",
                (fresh["project_id"], user["company_id"], filename, mime, len(data),
                 data, user["id"], now_iso(), int(rid), request_id))
            ids.append(cur.lastrowid)
        log_audit(conn, user, "report_photos_uploaded", "report", int(rid),
                  f"Добавлено фотографий: {len(ids)}", project_id=fresh["project_id"])
        rows = conn.execute(
            "SELECT id, report_id, name, size_bytes, created_at FROM project_files "
            "WHERE id IN (" + ",".join("?" for _ in ids) + ") ORDER BY id", ids).fetchall()
    h.send_json({"photos": [dict(x) for x in rows], "idempotent": False}, status=201)


@route("GET", r"/api/my/reports")
def my_reports(h, conn):
    user = h.require_user(conn, "foreman")
    rows = [dict(r) for r in conn.execute(
        "SELECT r.*, COALESCE(r.accepted_name_snapshot, e.name) item_name, "
        "COALESCE(r.accepted_unit_snapshot, e.unit) unit, p.name project_name "
        "FROM reports r JOIN tasks t ON t.id=r.task_id "
        "JOIN estimate_items e ON e.id=t.estimate_item_id JOIN projects p ON p.id=t.project_id "
        "WHERE r.author_id=? ORDER BY r.id DESC", (user["id"],))]
    if rows:
        ids = [r["id"] for r in rows]
        marks = ",".join("?" for _ in ids)
        photos = conn.execute(
            f"SELECT id, report_id, name, size_bytes, created_at FROM project_files "
            f"WHERE report_id IN ({marks}) ORDER BY id", ids).fetchall()
        grouped = {}
        for photo in photos:
            grouped.setdefault(photo["report_id"], []).append(dict(photo))
        for report in rows:
            report["photos"] = grouped.get(report["id"], [])
            report["material_consumption"] = [dict(row) for row in conn.execute(
                "SELECT material_name_snapshot, material_unit_snapshot, "
                "norm_qty_per_unit_milli_snapshot, actual_qty_milli "
                "FROM report_material_usage WHERE report_id=? ORDER BY material_name_snapshot",
                (report["id"],))]
    h.send_json({"reports": rows})


# ---------- приёмка ----------

@route("POST", r"/api/reports/(?P<rid>\d+)/decision")
def decide_report(h, conn, rid):
    user = h.require_user(conn, "owner")
    body = h.json_body()
    report_exists = conn.execute(
        "SELECT r.id FROM reports r JOIN tasks t ON t.id=r.task_id "
        "JOIN projects p ON p.id=t.project_id "
        "WHERE r.id=? AND p.company_id=?", (int(rid), user["company_id"])).fetchone()
    if not report_exists:
        raise ApiError(404, "Отчёт не найден")
    action = body.get("action")
    comment = str(body.get("comment") or "").strip()
    with _write_lock:
        conn.execute("BEGIN IMMEDIATE")
        try:
            # Re-read all decision inputs after acquiring the write reservation.
            # Estimate price and task plan may have changed since the initial
            # authorization lookup; the accepted snapshot must use this fresh state.
            report = conn.execute(
                "SELECT r.*, t.project_id AS project_id, t.estimate_item_id AS estimate_item_id, "
                "t.plan_milli AS task_plan_milli, e.name item_name, e.unit AS unit, e.price_kop AS estimate_price_kop, "
                "e.qty_milli AS estimate_qty_milli "
                "FROM reports r JOIN tasks t ON t.id=r.task_id "
                "JOIN projects p ON p.id=t.project_id "
                "JOIN estimate_items e ON e.id=t.estimate_item_id "
                "WHERE r.id=? AND p.company_id=?", (int(rid), user["company_id"])).fetchone()
            if not report:
                raise ApiError(404, "Отчёт не найден")
            if report["status"] != "submitted":
                raise ApiError(409, "Решение по этому отчёту уже принято")
            if action == "return":
                if not comment:
                    raise ApiError(400, "Для возврата нужен комментарий: объясните прорабу, что исправить")
                conn.execute("UPDATE reports SET status='returned', decision_comment=?, decided_at=?,"
                             " decided_by=?, accepted_milli=NULL WHERE id=?",
                             (comment, now_iso(), user["id"], report["id"]))
                log_audit(conn, user, "report_returned", "report", report["id"],
                          f"Отчёт по «{report['item_name']}» возвращён: {comment[:200]}",
                          project_id=report["project_id"])
            elif action == "accept":
                if body.get("accepted_qty") in (None, ""):
                    accepted = report["qty_milli"]
                else:
                    accepted = qty_to_milli(body["accepted_qty"], "Принятый объём")
                if accepted > 10 ** 12:
                    raise ApiError(400, "Принятый объём слишком большой: проверьте ввод")
                if accepted > report["qty_milli"]:
                    raise ApiError(400, f"Нельзя принять больше сданного: сдано "
                                        f"{fmt_qty(report['qty_milli'])}, нельзя принять "
                                        f"{fmt_qty(accepted)}")
                accepted_before = conn.execute(
                    "SELECT COALESCE(SUM(accepted_milli),0) total FROM reports "
                    "WHERE task_id=? AND status='accepted'", (report["task_id"],)
                ).fetchone()["total"]
                accepted_after = accepted_before + accepted
                if accepted_after > report["task_plan_milli"]:
                    remaining = max(0, report["task_plan_milli"] - accepted_before)
                    raise ApiError(400,
                        f"Нельзя принять объём сверх плана задачи: план "
                        f"{fmt_qty(report['task_plan_milli'])}, уже принято "
                        f"{fmt_qty(accepted_before)}, доступно для приёмки {fmt_qty(remaining)}.")
                item_accepted_before = conn.execute(
                    "SELECT COALESCE(SUM(r.accepted_milli),0) total FROM reports r "
                    "JOIN tasks t ON t.id=r.task_id "
                    "WHERE t.estimate_item_id=? AND r.status='accepted'",
                    (report["estimate_item_id"],)).fetchone()["total"]
                if item_accepted_before + accepted > report["estimate_qty_milli"]:
                    remaining = max(0, report["estimate_qty_milli"] - item_accepted_before)
                    raise ApiError(400,
                        f"Нельзя принять больше количества позиции сметы: в смете "
                        f"{fmt_qty(report['estimate_qty_milli'])}, уже принято по всем задачам "
                        f"{fmt_qty(item_accepted_before)}, доступно {fmt_qty(remaining)}. "
                        "Для дополнительных работ добавьте отдельную позицию сметы.")
                conn.execute("UPDATE reports SET status='accepted', accepted_milli=?, accepted_price_kop=?,"
                             " accepted_name_snapshot=?, accepted_unit_snapshot=?, decision_comment=?,"
                             " decided_at=?, decided_by=? WHERE id=?",
                             (accepted, report["estimate_price_kop"], report["item_name"], report["unit"],
                              comment, now_iso(), user["id"], report["id"]))
                log_audit(conn, user, "report_accepted", "report", report["id"],
                          f"Принято {fmt_qty(accepted)} из {fmt_qty(report['qty_milli'])} {report['unit']}"
                          f" по «{report['item_name']}»", project_id=report["project_id"])
            else:
                raise ApiError(400, "Неизвестное действие")
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    h.send_json({"ok": True})


# ---------- исполнительная документация ----------

def _executive_document_row(conn, user, did):
    row = conn.execute(
        "SELECT * FROM executive_documents WHERE id=? AND company_id=?",
        (int(did), user["company_id"])).fetchone()
    if not row:
        raise ApiError(404, "Исполнительный документ не найден")
    return row


def _executive_document_completeness(data):
    """Administrative field checklist; it is not a legal conclusion or approval to sign."""
    participants = data.get("participants") or []
    attachments = data.get("attachments") or []
    if data.get("doc_type") == "AOOK":
        aook = data.get("aook_data") or {}
        decision = aook.get("decision") or {}
        checks = [
            ("construction", "Предъявленные ответственные конструкции", bool(data.get("work_name") and aook.get("construction_description"))),
            ("project", "Проектная документация и разработчики", bool(data.get("project_document") and aook.get("project_designers"))),
            ("hidden_works", "Ссылки на АОСР скрытых работ", bool(aook.get("hidden_works_refs"))),
            ("materials", "Материалы и документы качества", bool(aook.get("materials_quality") or any(a.get("category") == "material" for a in attachments))),
            ("evidence", "Исполнительные схемы, экспертизы, обследования и подтверждения", bool(aook.get("supporting_documents") or attachments)),
            ("tests", "Испытания и опробования", bool(aook.get("tests"))),
            ("dates", "Даты начала и окончания работ", bool(aook.get("start_date") and aook.get("end_date"))),
            ("compliance", "Подтверждение соответствия и нормативные основания", bool(aook.get("compliance"))),
            ("decision", "Решение комиссии", bool(decision.get("use_as_intended") or decision.get("partial_load_percent") or decision.get("full_load_conditions") or decision.get("subsequent_work"))),
        ]
        items = [{"code": code, "label": label, "complete": complete} for code, label, complete in checks]
        completed = sum(1 for item in items if item["complete"])
        return {"completed": completed, "total": len(items), "missing": [item["label"] for item in items if not item["complete"]],
                "items": items, "notice": "Проверка заполнения полей АООК не подтверждает фактическое освидетельствование, безопасность конструкции или юридическую комплектность."}
    categories = {str(item.get("category") or "") for item in attachments}
    checks = [
        ("number_date", "Номер и дата акта", bool(data.get("doc_number") and data.get("document_date"))),
        ("inspection_date", "Дата освидетельствования", bool(data.get("inspection_date"))),
        ("participants", "Состав участников комиссии", bool(participants) and all(
            bool(str(item.get("name") or "").strip() and str(item.get("role") or "").strip())
            for item in participants)),
        ("project_document", "Проектная/рабочая документация", bool(data.get("project_document"))),
        ("materials", "Сведения о материалах", bool(data.get("materials_description") or "material" in categories)),
        ("quality", "Документы качества или лабораторные подтверждения",
         bool(data.get("quality_documents") or categories.intersection({"quality", "laboratory"}))),
        ("inspection_result", "Результат фактического осмотра", bool(data.get("inspection_result"))),
        ("subsequent_work", "Заключение о последующих работах", bool(data.get("subsequent_work"))),
        ("attachments", "Файлы приложений", bool(attachments)),
    ]
    items = [{"code": code, "label": label, "complete": complete}
             for code, label, complete in checks]
    completed = sum(1 for item in items if item["complete"])
    return {
        "completed": completed,
        "total": len(items),
        "missing": [item["label"] for item in items if not item["complete"]],
        "items": items,
        "notice": "Это проверка заполнения карточки CRM, а не юридическое заключение о комплектности или подтверждение освидетельствования."
    }


def _executive_document_versions(conn, user, did):
    rows = conn.execute(
        "SELECT version, snapshot_json, change_summary, actor_name, created_at "
        "FROM executive_document_versions WHERE company_id=? AND document_id=? ORDER BY version DESC",
        (user["company_id"], int(did))).fetchall()
    return [{"version": row["version"], "snapshot": json.loads(row["snapshot_json"]),
             "change_summary": row["change_summary"], "actor_name": row["actor_name"],
             "created_at": row["created_at"]} for row in rows]


def _executive_document_payload(row):
    data = dict(row)
    data["participants"] = json.loads(data.pop("participants_json") or "[]")
    data["attachments"] = json.loads(data.pop("attachments_json") or "[]")
    data["aook_data"] = json.loads(data.pop("aook_data_json", "{}") or "{}")
    data["completeness"] = _executive_document_completeness(data)
    data["version"] = int(data.get("version") or 1)
    return data


_C13_4_GUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-5][0-9a-f]{3}-[089ab][0-9a-f]{3}-[0-9a-f]{12}")


def _clean_executive_document_participant(item, doc_type):
    if not isinstance(item, dict):
        raise ApiError(400, "Некорректная запись участника комиссии")
    person = {
        "name": str(item.get("name") or "").strip()[:200],
        "role": str(item.get("role") or item.get("category") or "").strip()[:200],
        "category": str(item.get("category") or "").strip()[:40],
        "position": str(item.get("position") or "").strip()[:200],
        "organization": str(item.get("organization") or "").strip()[:200],
        "authority": str(item.get("authority") or "").strip()[:500],
    }
    if not person["name"] or not person["role"]:
        raise ApiError(400, "Для каждого участника укажите ФИО и роль")
    if doc_type == "AOOK" and person["category"] not in (
            "developer", "builder", "builder_control", "designer", "subcontractor"):
        raise ApiError(400, "Для участника АООК выберите категорию полномочий")

    external_person_id = str(item.get("external_person_id") or "").strip().lower()
    external_person_id_source = str(item.get("external_person_id_source") or "").strip()
    supplied_status = item.get("external_person_id_status")
    if len(external_person_id_source) > 500:
        raise ApiError(400, "Источник внешнего GUID не должен превышать 500 символов")
    if external_person_id:
        if not _C13_4_GUID_RE.fullmatch(external_person_id):
            raise ApiError(400, "Внешний GUID лица должен соответствовать типу bt:GUID C13.4")
        if not external_person_id_source:
            raise ApiError(400, "Укажите источник заявленного внешнего GUID лица")
        external_person_id_status = "declared_not_verified"
    else:
        if external_person_id_source:
            raise ApiError(400, "Источник GUID нельзя указать без самого внешнего GUID")
        external_person_id_status = "not_provided"
    if supplied_status not in (None, "", external_person_id_status):
        raise ApiError(400, "Статус внешнего GUID задаётся CRM; проверка личности не выполняется")
    person.update({
        "external_person_id": external_person_id,
        "external_person_id_source": external_person_id_source,
        "external_person_id_status": external_person_id_status,
    })
    return person


def _executive_document_signer_identity_snapshot(participants):
    snapshot = []
    for item in (participants if isinstance(participants, list) else []):
        if not isinstance(item, dict):
            continue
        person_id = str(item.get("external_person_id") or "").strip()
        source = str(item.get("external_person_id_source") or "").strip()
        if not person_id and not source:
            status = "not_provided"
        elif _C13_4_GUID_RE.fullmatch(person_id.lower()) and source:
            status = "declared_not_verified"
        else:
            status = "invalid_or_incomplete"
        snapshot.append({
            "name": str(item.get("name") or "").strip(),
            "position": str(item.get("position") or "").strip(),
            "organization": str(item.get("organization") or "").strip(),
            "external_person_id": person_id,
            "external_person_id_source": source,
            "external_person_id_status": status,
        })
    return snapshot


def _clean_aook_data(raw):
    if not isinstance(raw, dict):
        raise ApiError(400, "Данные АООК должны быть объектом")
    keys = ("construction_description", "project_designers", "hidden_works_refs", "materials_quality",
            "supporting_documents", "tests", "compliance", "additional_info", "full_load_conditions", "subsequent_work")
    result = {key: str(raw.get(key) or "").strip() for key in keys}
    nested_decision = raw.get("decision") if isinstance(raw.get("decision"), dict) else {}
    if not result["full_load_conditions"]:
        result["full_load_conditions"] = str(nested_decision.get("full_load_conditions") or "").strip()
    if not result["subsequent_work"]:
        result["subsequent_work"] = str(nested_decision.get("subsequent_work") or "").strip()
    if any(len(value) > 4000 for value in result.values()):
        raise ApiError(400, "Одно из полей АООК превышает 4000 символов")
    for key in ("start_date", "end_date"):
        value = str(raw.get(key) or "").strip()
        if value:
            try:
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value): raise ValueError("format")
                datetime.strptime(value, "%Y-%m-%d")
            except ValueError:
                raise ApiError(400, "Даты работ должны быть календарными датами ГГГГ-ММ-ДД")
        result[key] = value
    if result["start_date"] and result["end_date"] and result["end_date"] < result["start_date"]:
        raise ApiError(400, "Дата окончания работ не может быть раньше даты начала")
    decision = raw.get("decision") or {}
    if not isinstance(decision, dict): raise ApiError(400, "Решение комиссии должно быть объектом")
    use = decision.get("use_as_intended", False)
    if not isinstance(use, bool): raise ApiError(400, "Признак использования по назначению должен быть логическим")
    partial = decision.get("partial_load_percent")
    if partial in ("", None): partial = None
    else:
        if isinstance(partial, bool):
            raise ApiError(400, "Процент частичного нагружения должен быть целым числом")
        try: partial = int(partial)
        except (TypeError, ValueError): raise ApiError(400, "Процент частичного нагружения должен быть целым числом")
        if not 1 <= partial <= 100: raise ApiError(400, "Процент частичного нагружения должен быть от 1 до 100")
    result["decision"] = {"use_as_intended": use, "partial_load_percent": partial,
                          "full_load_conditions": result.pop("full_load_conditions"),
                          "subsequent_work": result["subsequent_work"]}
    result["copies_count"] = str(raw.get("copies_count") or "").strip()[:100]
    return result



def _construction_journal_row(conn, user, jid):
    row = conn.execute(
        "SELECT * FROM construction_journals WHERE id=? AND company_id=?",
        (int(jid), user["company_id"])).fetchone()
    if not row:
        raise ApiError(404, "Общий журнал работ не найден")
    return row


_JOURNAL_PARTY_ROLES = {
    "developer": "Застройщик",
    "technical_customer": "Технический заказчик",
    "operating_entity": "Лицо, ответственное за эксплуатацию здания, сооружения",
    "regional_operator": "Региональный оператор",
    "design_organization": "Лицо, осуществляющее подготовку проектной документации",
    "construction_organization": "Лицо, осуществляющее строительство",
}
_JOURNAL_PARTICIPANT_AUTHORITY_STATUS = "declared_not_verified"


def _digits_checksum(digits, coefficients):
    return sum(digit * coefficient for digit, coefficient in zip(digits, coefficients)) % 11 % 10


def _valid_inn(value):
    if not re.fullmatch(r"\d{10}|\d{12}", value):
        return False
    digits = [int(char) for char in value]
    if len(value) == 10:
        return _digits_checksum(digits, (2, 4, 10, 3, 5, 9, 4, 6, 8)) == digits[9]
    return (_digits_checksum(digits, (7, 2, 4, 10, 3, 5, 9, 4, 6, 8)) == digits[10]
            and _digits_checksum(digits, (3, 7, 2, 4, 10, 3, 5, 9, 4, 6, 8)) == digits[11])


def _valid_ogrn(value):
    if re.fullmatch(r"\d{13}", value):
        return int(value[:12]) % 11 % 10 == int(value[12])
    if re.fullmatch(r"\d{15}", value):
        return int(value[:14]) % 13 % 10 == int(value[14])
    return False


def _participant_public(row):
    item = dict(row)
    item["party_role_label"] = _JOURNAL_PARTY_ROLES.get(item["party_role"], item["party_role"])
    item["authority_document"] = {
        "name": item["authority_doc_name"],
        "number": item["authority_doc_number"],
        "date": item["authority_doc_date"],
    }
    try:
        authority_file = json.loads(item.get("authority_file_snapshot_json") or "{}")
    except (TypeError, json.JSONDecodeError):
        authority_file = {}
    item["authority_file"] = authority_file or None
    item.pop("authority_file_snapshot_json", None)
    item["authority_status"] = _JOURNAL_PARTICIPANT_AUTHORITY_STATUS
    item["verification"] = _JOURNAL_PARTICIPANT_AUTHORITY_STATUS
    return item


def _journal_participant_snapshot(row):
    item = _participant_public(row)
    return {
        "id": int(item["id"]),
        "c13_4_participant_uuid": str(item["c13_4_participant_uuid"]),
        "party_role": str(item["party_role"]),
        "party_role_label": str(item["party_role_label"]),
        "organization_name": str(item["organization_name"]),
        "name": " ".join(part for part in (
            item.get("last_name"), item.get("first_name"), item.get("middle_name")) if part),
        "position": str(item["position"]),
        "inn": str(item.get("inn") or ""),
        "ogrn": str(item.get("ogrn") or ""),
        "authority_document": item["authority_document"],
        "nrs_number": str(item.get("nrs_number") or ""),
        "authority_file": item["authority_file"],
        "authority_status": _JOURNAL_PARTICIPANT_AUTHORITY_STATUS,
        "verification": _JOURNAL_PARTICIPANT_AUTHORITY_STATUS,
    }


def _clean_journal_participant(body):
    if not isinstance(body, dict):
        raise ApiError(400, "Сведения о представителе должны быть объектом")
    supplied_status = body.get("authority_status")
    if supplied_status not in (None, "", _JOURNAL_PARTICIPANT_AUTHORITY_STATUS):
        raise ApiError(400, "CRM не подтверждает полномочия; статус проверки задать нельзя")
    if str(body.get("c13_4_participant_uuid") or "").strip():
        raise ApiError(400, "GUID представителя назначает CRM. Внешний идентификатор участника XML сюда не принимается")
    role = str(body.get("party_role") or "").strip()
    if role in ("construction_control", "customer_construction_control", "state_supervision",
                "gsn", "supervisory_authority"):
        raise ApiError(400, "Роли строительного контроля заказчика и государственного надзора этой записью не создаются")
    if role not in _JOURNAL_PARTY_ROLES:
        raise ApiError(400, "Укажите сторону из титульного перечня журнала")
    clean = {
        "party_role": role,
        "organization_name": _journal_text(body, "organization_name", "Организация", 250, True),
        "last_name": _journal_text(body, "last_name", "Фамилия", 80, True),
        "first_name": _journal_text(body, "first_name", "Имя", 80, True),
        "middle_name": _journal_text(body, "middle_name", "Отчество", 80),
        "position": _journal_text(body, "position", "Должность", 200, True),
        "authority_doc_name": _journal_text(body, "authority_doc_name", "Наименование документа о полномочиях", 250, True),
        "authority_doc_number": _journal_text(body, "authority_doc_number", "Номер документа о полномочиях", 120, True),
        "authority_doc_date": valid_date_str(body.get("authority_doc_date"), "Дата документа о полномочиях"),
        "nrs_number": _journal_text(body, "nrs_number", "Номер записи в НРС", 40),
    }
    raw_file_id = body.get("authority_file_id")
    if raw_file_id in (None, ""):
        clean["authority_file_id"] = None
    elif type(raw_file_id) is int and raw_file_id > 0:
        clean["authority_file_id"] = raw_file_id
    elif isinstance(raw_file_id, str) and re.fullmatch(r"[1-9][0-9]*", raw_file_id.strip()):
        clean["authority_file_id"] = int(raw_file_id.strip())
    else:
        raise ApiError(400, "Файл-основание должен быть выбран из документов объекта")
    inn = _journal_text(body, "inn", "ИНН", 12)
    ogrn = _journal_text(body, "ogrn", "ОГРН", 15)
    if inn and not _valid_inn(inn):
        raise ApiError(400, "ИНН не проходит проверку формата и контрольного числа")
    if ogrn and not _valid_ogrn(ogrn):
        raise ApiError(400, "ОГРН или ОГРНИП не проходит проверку формата и контрольного числа")
    if clean["nrs_number"] and not re.fullmatch(r"[0-9A-Za-zА-Яа-яЁё./-]{1,40}", clean["nrs_number"]):
        raise ApiError(400, "Номер НРС содержит недопустимые символы")
    clean["inn"] = inn
    clean["ogrn"] = ogrn
    return clean


def _journal_authority_file_snapshot(conn, company_id, project_id, file_id):
    if file_id is None:
        return None
    row = conn.execute(
        "SELECT f.* FROM project_files f WHERE f.id=? AND f.company_id=? AND f.project_id=? "
        "AND f.kind='doc' AND f.report_id IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM purchase_documents pd WHERE pd.file_id=f.id)",
        (int(file_id), int(company_id), int(project_id))).fetchone()
    if not row:
        raise ApiError(400, "Файл должен быть документом, загруженным в тот же объект")
    contents = bytes(row["data"])
    return {
        "id": int(row["id"]),
        "name": str(row["name"]),
        "mime": str(row["mime"] or ""),
        "size_bytes": len(contents),
        "sha256": hashlib.sha256(contents).hexdigest(),
        "uploaded_at": str(row["created_at"]),
        "verification": "user_provided_not_verified",
    }


def _construction_journal_payload(row, conn):
    data = dict(row)
    data["parties"] = json.loads(data.pop("parties_json") or "{}")
    entries = conn.execute(
        "SELECT * FROM construction_journal_entries WHERE company_id=? AND journal_id=? ORDER BY entry_date, id",
        (row["company_id"], row["id"])).fetchall()
    data["entries"] = []
    entry_uuids = {entry["id"]: entry["c13_4_record_uuid"] for entry in entries}
    for entry in entries:
        item = dict(entry)
        item["payload"] = json.loads(item.pop("payload_json") or "{}")
        item["correction_of_uuid"] = entry_uuids.get(item.get("correction_of_id"))
        data["entries"].append(item)
    data["sections"] = {str(section): sum(1 for entry in data["entries"] if entry["section_no"] == section)
                        for section in (1, 2, 3, 5)}
    participants = conn.execute(
        "SELECT * FROM construction_journal_participants WHERE company_id=? AND journal_id=? ORDER BY id",
        (row["company_id"], row["id"])).fetchall()
    data["participants"] = [_participant_public(participant) for participant in participants]
    data["mode_label"] = "Рабочий реестр / бумажная заготовка"
    data["title_version"] = int(data.get("title_version") or 1)
    return data


def _construction_journal_entry_payload(row, conn):
    data = dict(row)
    data["payload"] = json.loads(data.pop("payload_json") or "{}")
    data["correction_of_uuid"] = None
    if data.get("correction_of_id"):
        prior = conn.execute(
            "SELECT c13_4_record_uuid FROM construction_journal_entries WHERE id=? AND journal_id=?",
            (data["correction_of_id"], data["journal_id"])).fetchone()
        data["correction_of_uuid"] = prior["c13_4_record_uuid"] if prior else None
    return data


@route("GET", r"/api/construction-journals/(?P<jid>\d+)/print")
def print_construction_journal(h, conn, jid):
    user = h.require_user(conn)
    journal = _construction_journal_row(conn, user, jid)
    project = _change_order_project(conn, user, journal["project_id"], allow_foreman=True)
    payload = _construction_journal_payload(journal, conn)
    versions = conn.execute(
        "SELECT version, change_summary, actor_name, created_at FROM construction_journal_title_versions "
        "WHERE company_id=? AND journal_id=? ORDER BY version",
        (user["company_id"], journal["id"])).fetchall()
    h.send_html(_render_construction_journal_print(payload, project, versions))


def _render_construction_journal_print(data, project, title_versions):
    def e(value):
        return html.escape("" if value is None else str(value))
    construction_labels = {
        "construction": "Строительство",
        "reconstruction": "Реконструкция",
        "capital_repair": "Капитальный ремонт",
    }
    party_labels = {
        "developer": "Застройщик / технический заказчик",
        "technical_customer": "Технический заказчик",
        "operating_entity": "Лицо, ответственное за эксплуатацию",
        "regional_operator": "Региональный оператор",
        "design_organization": "Лицо, осуществляющее подготовку проектной документации",
        "construction_organization": "Лицо, осуществляющее строительство",
    }
    field_labels = {
        "organization": "Организация",
        "person_name": "ФИО специалиста",
        "position": "Должность",
        "work_type": "Вид работ",
        "start_date": "Дата начала",
        "end_date": "Дата окончания",
        "journal_name": "Специальный журнал",
        "issued_date": "Дата выдачи",
        "representative": "Представитель, ведущий журнал",
        "representative_position": "Должность представителя",
        "handover_date": "Дата передачи",
        "receiver_organization": "Организация получателя",
        "receiver": "Получатель",
        "receiver_position": "Должность получателя",
        "handover_basis": "Основание передачи",
        "link_or_file": "Ссылка или файл спецжурнала",
        "conditions": "Условия производства работ",
        "work_name": "Наименование и описание работ",
        "work_location": "Место работ",
        "method": "Методы выполнения",
        "materials": "Материалы, изделия и конструкции",
        "tests": "Испытания и опробования",
        "contractor_representative": "Представитель подрядчика",
        "contractor_position": "Должность представителя подрядчика",
        "document_name": "Наименование документа",
        "document_number": "Номер документа",
        "document_date": "Дата подписания",
        "signers": "Должности и ФИО подписантов",
        "confirmed_signed": "Пользователь CRM вручную подтвердил факт подписания; CRM не проверяла подписи и полномочия",
        "confirmation_method": "Способ подтверждения в CRM",
        "confirmation_actor_id": "ID пользователя CRM, сделавшего отметку",
        "confirmation_actor_name": "Пользователь CRM, сделавший отметку",
        "confirmation_recorded_at": "Время фиксации ручного подтверждения",
        "executive_document_id": "Документ в реестре CRM №",
        "executive_document_internal_uuid": "Внутренний UUID карточки CRM (не внешний ID C13.4)",
        "executive_document_type": "Тип документа в реестре CRM",
        "executive_document_version": "Редакция документа в реестре CRM",
        "executive_document_signers_snapshot": "Подписанты из карточки документа CRM",
        "executive_document_signers_identity_snapshot": "Заявленные GUID и источники подписантов (не проверены CRM)",
        "executive_document_attachments_count": "Приложений в карточке документа CRM",
        "signed_original_file_id": "Подписанный оригинал, файл №",
        "signed_original_name": "Подписанный оригинал, имя файла",
        "signed_original_sha256": "Подписанный оригинал, SHA-256",
        "signed_original_size_bytes": "Подписанный оригинал, размер, байт",
        "signed_original_uploaded_at": "Подписанный оригинал, загружен",
    }
    section_titles = {
        1: "Раздел 1. Список инженерно-технического персонала лица, осуществляющего строительство",
        2: "Раздел 2. Перечень специальных журналов и журналов авторского надзора",
        3: "Раздел 3. Сведения о выполнении работ",
        5: "Раздел 5. Перечень исполнительной документации",
    }

    def fmt_value(value):
        if value == "manual_crm_checkbox":
            return "Ручная отметка пользователя CRM (без OTP)"
        if value is True:
            return "да"
        if value is False or value is None:
            return ""
        return str(value)

    def party_rows():
        rows = []
        for key, label in party_labels.items():
            party = (data.get("parties") or {}).get(key) or {}
            values = [str(party.get(field) or "").strip() for field in
                      ("organization", "representative", "position", "authority")]
            if any(values):
                rows.append(
                    "<tr><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td></tr>".format(
                        e(label), e(values[0]), e(values[1]), e(values[2]), e(values[3])))
        return "".join(rows) or "<tr><td colspan='5'>Сведения о сторонах не заполнены.</td></tr>"

    def participant_rows():
        rows = []
        for participant in data.get("participants") or []:
            document = participant.get("authority_document") or {}
            authority_file = participant.get("authority_file") or {}
            requisites = "{}, № {} от {}".format(
                document.get("name") or "", document.get("number") or "", document.get("date") or "")
            file_details = "—"
            if authority_file:
                file_details = "{} ({} байт), SHA-256 {} — не проверен CRM".format(
                    authority_file.get("name") or "Файл", authority_file.get("size_bytes", ""),
                    authority_file.get("sha256") or "не указан")
            person = " ".join(part for part in (
                participant.get("last_name"), participant.get("first_name"), participant.get("middle_name")) if part)
            extra = []
            if participant.get("inn"):
                extra.append("ИНН " + str(participant["inn"]))
            if participant.get("ogrn"):
                extra.append("ОГРН " + str(participant["ogrn"]))
            if participant.get("nrs_number"):
                extra.append("НРС " + str(participant["nrs_number"]) + " (не проверен)")
            rows.append(
                "<tr><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td><code>{}</code></td></tr>".format(
                    e(participant.get("party_role_label") or ""),
                    e(participant.get("organization_name") or ""),
                    e(person),
                    e(participant.get("position") or ""),
                    e(requisites + (("; " + ", ".join(extra)) if extra else "")),
                    e(file_details),
                    e(participant.get("c13_4_participant_uuid") or "")))
        return "".join(rows)

    def entry_rows(section_no):
        rows = []
        for entry in data.get("entries", []):
            if entry.get("section_no") != section_no:
                continue
            details = []
            for key, value in (entry.get("payload") or {}).items():
                if key == "executive_document_signers_identity_snapshot" and isinstance(value, list):
                    identity_rows = []
                    for signer in value:
                        if not isinstance(signer, dict):
                            continue
                        name = " ".join(part for part in (
                            str(signer.get("name") or "").strip(),
                            str(signer.get("position") or "").strip()) if part)
                        identity_rows.append(
                            "{}: GUID {}, источник {}; статус {}".format(
                                name or "Подписант",
                                signer.get("external_person_id") or "не указан",
                                signer.get("external_person_id_source") or "не указан",
                                signer.get("external_person_id_status") or "не указан"))
                    if identity_rows:
                        details.append(
                            f"<div><b>{e(field_labels.get(key, key))}:</b> "
                            f"{e('; '.join(identity_rows))}</div>")
                    continue
                if key == "contractor_participant_snapshot" and isinstance(value, dict):
                    document = value.get("authority_document") or {}
                    proof = value.get("authority_file") or {}
                    participant_details = (
                        "Карточка заявленного представителя: {} · {} · {}; UUID CRM: {}. "
                        "Документ: {} № {} от {}. Статус полномочий: заявлено, CRM не проверяет."
                    ).format(value.get("name") or "", value.get("organization_name") or "",
                             value.get("position") or "", value.get("c13_4_participant_uuid") or "",
                             document.get("name") or "", document.get("number") or "",
                             document.get("date") or "")
                    if proof:
                        participant_details += " Файл: {} · SHA-256 {} (не проверен).".format(
                            proof.get("name") or "", proof.get("sha256") or "")
                    else:
                        participant_details += " Файл-основание не прикреплён."
                    details.append(f"<div><b>Связь с карточкой представителя:</b> {e(participant_details)}</div>")
                    continue
                text = fmt_value(value).strip()
                if text:
                    details.append(f"<div><b>{e(field_labels.get(key, key))}:</b> {e(text)}</div>")
            correction = ""
            if entry.get("correction_of_id"):
                correction = (f"<div><b>Исправление записи № {e(entry.get('correction_of_id'))}.</b> "
                              f"Причина: {e(entry.get('correction_reason') or 'не указана')}</div>")
            rows.append(
                "<tr><td>{}</td><td>{}</td><td>{}</td><td>{}{}</td></tr>".format(
                    e(entry.get("id", "")),
                    e(entry.get("entry_date", "")),
                    e(entry.get("created_by_name") or ""),
                    "".join(details) or "—",
                    correction))
        return "".join(rows) or "<tr><td colspan='4'>Записей в разделе пока нет.</td></tr>"

    def section_block(section_no):
        return f"""<h2>{e(section_titles[section_no])}</h2>
<table><thead><tr><th>№ записи</th><th>Дата события</th><th>Внёс запись</th><th>Сведения записи</th></tr></thead>
<tbody>{entry_rows(section_no)}</tbody></table>"""

    version_rows = "".join(
        "<tr><td>{}</td><td>{}</td><td>{}</td><td>{}</td></tr>".format(
            e(str(row["version"])), e(row["created_at"][:10]), e(row["actor_name"] or ""), e(row["change_summary"] or ""))
        for row in title_versions) or "<tr><td colspan='4'>История титульных сведений не ведётся.</td></tr>"
    status_text = "Журнал закрыт" if data.get("status") == "closed" else "Журнал ведётся"
    closure = ""
    if data.get("closed_at"):
        closure = (f"<p><b>Фактическое окончание работ:</b> {e(data.get('actual_end_date') or 'не указано')}; "
                   f"<b>закрыт:</b> {e(data.get('closed_at')[:10])}"
                   f"{' пользователем ' + e(data.get('closed_by_name')) if data.get('closed_by_name') else ''}.</p>"
                   f"<p><b>Основание закрытия:</b> {e(data.get('close_reason') or 'не указано')}</p>")
    return f"""<!DOCTYPE html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Общий журнал работ № {e(data.get('journal_number') or '')} — рабочая печатная форма</title>
<style>
 body {{ font-family: Georgia, 'Times New Roman', serif; color:#111; margin:24px; }}
 .sheet {{ max-width: 980px; margin: 0 auto; }}
 h1 {{ font-size: 22px; margin: 0 0 6px; }}
 h2 {{ font-size: 17px; margin: 28px 0 8px; }}
 .warning {{ border:2px solid #8a3324; color:#8a3324; padding:10px 12px; font-weight:bold; margin:14px 0; }}
 .meta {{ color:#333; margin-bottom:12px; }}
 table {{ border-collapse: collapse; width: 100%; margin: 8px 0 14px; }}
 th, td {{ border: 1px solid #444; padding: 7px 8px; font-size: 13px; text-align:left; vertical-align:top; }}
 th {{ background:#f2f2f2; }}
 .toolbar {{ max-width:980px; margin: 0 auto 16px; }}
 button {{ font-size:15px; padding:8px 18px; cursor:pointer; }}
 @page {{ size: A4 landscape; margin: 12mm; }}
 @media print {{ .toolbar {{ display:none; }} body {{ margin: 0; }} .sheet {{ max-width:none; }} }}
</style></head><body>
<div class="toolbar"><button onclick="window.print()">Печать</button>
<span style="color:#555"> Печатная форма открывается отдельно от интерфейса.</span></div>
<div class="sheet">
<h1>Общий журнал работ № {e(data.get('journal_number') or '')}</h1>
<div class="warning">Рабочая форма CRM; не является электронным журналом XML и не подтверждает подписи. Соответствие приказу Минстроя России № 1026/пр в электронной форме не заявляется.</div>
<div class="meta"><b>Объект:</b> «{e(project['name'])}»{', ' + e(project['address']) if project['address'] else ''}<br>
<b>Вид работ:</b> {e(construction_labels.get(data.get('construction_type'), data.get('construction_type') or ''))} ·
<b>начало:</b> {e(data.get('start_date') or 'не указано')} ·
<b>окончание по титулу:</b> {e(data.get('end_date') or 'не указано')}<br>
<b>Разрешение на строительство:</b> {e(data.get('permit_number') or 'не указано')}
{(' от ' + e(data.get('permit_date'))) if data.get('permit_date') else ''} ·
<b>редакция титульных сведений:</b> {e(str(data.get('title_version') or 1))} ·
<b>статус:</b> {e(status_text)}<br>
<b>Режим CRM:</b> {e(data.get('mode_label') or 'Рабочий реестр / бумажная заготовка')}</div>
{closure}
<h2>Титульные сведения о сторонах строительства</h2>
<table><thead><tr><th>Сторона</th><th>Организация</th><th>Представитель</th><th>Должность</th><th>Основание полномочий</th></tr></thead>
<tbody>{party_rows()}</tbody></table>
<p>Таблица выше — свободные титульные сведения. Она не заменяет карточку представителя и не подтверждает полномочия.</p>
<h2>Заявленные представители</h2>
<p>Каждая строка внесена пользователем CRM. Статус полномочий: заявлено, CRM не проверяет. Приложенный файл и его SHA-256 фиксируют только предоставленное содержимое и не подтверждают подлинность или достаточность документа. GUID назначает CRM как стабильный идентификатор своей записи; это не идентификатор участника из внешнего XML-пакета и не подтверждение НРС. Такая запись не открывает разделы 4 и 6.</p>
<table><thead><tr><th>Сторона</th><th>Организация</th><th>Представитель</th><th>Должность</th><th>Документ о полномочиях</th><th>Файл и SHA-256 (не проверен)</th><th>GUID записи CRM</th></tr></thead>
<tbody>{participant_rows() or "<tr><td colspan='7'>Структурированные представители не внесены.</td></tr>"}</tbody></table>
<h2>История титульных сведений</h2>
<table><thead><tr><th>Редакция</th><th>Дата</th><th>Автор</th><th>Основание изменения</th></tr></thead>
<tbody>{version_rows}</tbody></table>
{section_block(1)}
{section_block(2)}
{section_block(3)}
{section_block(5)}
<p><b>Разделы 4 и 6</b> в этой рабочей форме не заполняются: раздел 4 требует подтверждённых полномочий представителя заказчика по строительному контролю, раздел 6 — полномочий должностного лица органа государственного строительного надзора.</p>
<p>Записи являются append-only: исправление оформляется новой записью со ссылкой на исходную и причиной. Дата события может отличаться от даты внесения записи в CRM.</p>
</div></body></html>"""


def _journal_text(payload, key, label, limit=4000, required=False):
    value = str(payload.get(key) or "").strip()
    if required and not value:
        raise ApiError(400, f"Заполните поле «{label}»")
    if len(value) > limit:
        raise ApiError(400, f"Поле «{label}» превышает {limit} символов")
    return value


def _clean_journal_parties(parties):
    if not isinstance(parties, dict):
        raise ApiError(400, "Сведения о сторонах должны быть объектом")
    clean_parties = {}
    for key in ("developer", "technical_customer", "operating_entity", "regional_operator",
                "design_organization", "construction_organization"):
        item = parties.get(key) or {}
        if not isinstance(item, dict):
            raise ApiError(400, "Некорректные сведения о стороне строительства")
        clean_parties[key] = {
            "organization": _journal_text(item, "organization", "Организация", 250),
            "representative": _journal_text(item, "representative", "Представитель", 200),
            "position": _journal_text(item, "position", "Должность", 200),
            "authority": _journal_text(item, "authority", "Основание полномочий", 500),
        }
    return clean_parties


def _journal_title_snapshot(journal_number, construction_type, start_date, end_date,
                            permit_number, permit_date, clean_parties, status="active"):
    return {
        "journal_number": journal_number,
        "construction_type": construction_type,
        "start_date": start_date,
        "end_date": end_date,
        "permit_number": permit_number,
        "permit_date": permit_date,
        "parties_json": json.dumps(clean_parties, ensure_ascii=False),
        "status": status,
        "mode": "paper_working",
    }


def _journal_fingerprint(payload):
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True,
        separators=(",", ":")).encode("utf-8")).hexdigest()


def _construction_journal_entry_fingerprint(journal_id, section_no, entry_date, payload,
                                            correction_of_id, correction_reason):
    if section_no == 5:
        source = payload if isinstance(payload, dict) else {}
        payload = {key: source.get(key, "") for key in (
            "document_name", "document_number", "document_date", "work_type",
            "work_location", "signers")}
        payload.update({
            "confirmed_signed": source.get("confirmed_signed") is True,
            "executive_document_id": source.get("executive_document_id"),
            "signed_original_file_id": source.get("signed_original_file_id"),
        })
    return _journal_fingerprint({
        "journal_id": journal_id,
        "section_no": section_no,
        "entry_date": entry_date,
        "payload": payload,
        "correction_of_id": correction_of_id,
        "correction_reason": correction_reason,
    })


def _construction_object_identifiers_payload(project, conn):
    history = conn.execute(
        "SELECT version, permanent_object_id, permanent_object_uuid, "
        "permanent_object_id_source, permanent_object_uuid_source, change_summary, "
        "actor_name, created_at FROM construction_object_identifier_versions "
        "WHERE company_id=? AND project_id=? ORDER BY version DESC",
        (project["company_id"], project["id"])).fetchall()
    return {
        "project_id": int(project["id"]),
        "version": int(project["c13_4_identifiers_version"] or 0),
        "permanent_object_id": project["c13_4_permanent_object_id"] or "",
        "permanent_object_uuid": project["c13_4_permanent_object_uuid"] or "",
        "permanent_object_id_source": project["c13_4_permanent_object_id_source"] or "",
        "permanent_object_uuid_source": project["c13_4_permanent_object_uuid_source"] or "",
        "verification": "not_verified_by_crm",
        "history": [dict(row) for row in history],
    }


_C13_4_GUID_PATTERN = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-5][0-9a-f]{3}-[089ab][0-9a-f]{3}-[0-9a-f]{12}")


@route("GET", r"/api/projects/(?P<pid>\d+)/construction-object-identifiers")
def get_construction_object_identifiers(h, conn, pid):
    user = h.require_user(conn)
    project = _change_order_project(conn, user, pid, allow_foreman=True)
    h.send_json({"identifiers": _construction_object_identifiers_payload(project, conn)})


@route("PUT", r"/api/projects/(?P<pid>\d+)/construction-object-identifiers")
def put_construction_object_identifiers(h, conn, pid):
    user, project = get_project_owner(conn, h, pid)
    if project["archived_at"]:
        raise ApiError(409, "Нельзя менять идентификаторы архивного объекта")
    body = h.json_body()
    values = {}
    for value_key, source_key, label in (
        ("permanent_object_id", "permanent_object_id_source", "permanentObjectId"),
        ("permanent_object_uuid", "permanent_object_uuid_source", "permanentObjectUUID"),
    ):
        value = _journal_text(body, value_key, label, 36)
        source = _journal_text(body, source_key, "Источник " + label, 500)
        if value and not _C13_4_GUID_PATTERN.fullmatch(value):
            raise ApiError(400, f"Поле {label} должно соответствовать GUID из XSD C13.4 (строчные шестнадцатеричные символы)")
        if value and not source:
            raise ApiError(400, f"Укажите документ или источник для {label}")
        if not value and source:
            raise ApiError(400, f"Источник для {label} нельзя сохранить без самого идентификатора")
        values[value_key] = value
        values[source_key] = source
    if not (values["permanent_object_id"] or values["permanent_object_uuid"]):
        raise ApiError(400, "Укажите permanentObjectId и/или permanentObjectUUID из подтверждённого источника")
    expected_version = body.get("expected_version")
    if isinstance(expected_version, bool) or not isinstance(expected_version, int) or expected_version < 0:
        raise ApiError(400, "Укажите текущую версию идентификаторов объекта")
    change_summary = _journal_text(body, "change_summary", "Основание изменения", 500, True)
    request_id = str(body.get("request_id") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", request_id):
        raise ApiError(400, "Нужен request_id длиной 8–64 символа")
    fingerprint_payload = {"project_id": int(project["id"]), **values,
                           "expected_version": expected_version, "change_summary": change_summary}
    fingerprint = _journal_fingerprint(fingerprint_payload)
    with write_transaction(conn):
        previous_request = conn.execute(
            "SELECT request_fingerprint FROM construction_object_identifier_versions "
            "WHERE company_id=? AND request_id=?", (user["company_id"], request_id)).fetchone()
        if previous_request:
            if previous_request["request_fingerprint"] != fingerprint:
                raise ApiError(409, "Этот request_id уже использован для другого изменения идентификаторов")
            current = conn.execute("SELECT * FROM projects WHERE id=? AND company_id=?",
                                   (project["id"], user["company_id"])).fetchone()
            h.send_json({"identifiers": _construction_object_identifiers_payload(current, conn),
                         "idempotent": True})
            return
        current = conn.execute("SELECT * FROM projects WHERE id=? AND company_id=?",
                               (project["id"], user["company_id"])).fetchone()
        if int(current["c13_4_identifiers_version"] or 0) != expected_version:
            raise ApiError(409, "Идентификаторы объекта уже изменились. Обновите карточку и повторите действие")
        current_values = {
            "permanent_object_id": current["c13_4_permanent_object_id"] or "",
            "permanent_object_uuid": current["c13_4_permanent_object_uuid"] or "",
            "permanent_object_id_source": current["c13_4_permanent_object_id_source"] or "",
            "permanent_object_uuid_source": current["c13_4_permanent_object_uuid_source"] or "",
        }
        if all(current_values[key] == values[key] for key in values):
            h.send_json({"identifiers": _construction_object_identifiers_payload(current, conn),
                         "idempotent": True})
            return
        for column, value_key in (("c13_4_permanent_object_id", "permanent_object_id"),
                                  ("c13_4_permanent_object_uuid", "permanent_object_uuid")):
            if values[value_key]:
                duplicate = conn.execute(
                    f"SELECT id FROM projects WHERE company_id=? AND id<>? AND {column}=?",
                    (user["company_id"], project["id"], values[value_key])).fetchone()
                if duplicate:
                    raise ApiError(409, f"{value_key} уже привязан к другому объекту этой компании")
        version = expected_version + 1
        conn.execute(
            "UPDATE projects SET c13_4_permanent_object_id=?, c13_4_permanent_object_uuid=?, "
            "c13_4_permanent_object_id_source=?, c13_4_permanent_object_uuid_source=?, "
            "c13_4_identifiers_version=? WHERE id=? AND company_id=?",
            (values["permanent_object_id"], values["permanent_object_uuid"],
             values["permanent_object_id_source"], values["permanent_object_uuid_source"],
             version, project["id"], user["company_id"]))
        conn.execute(
            "INSERT INTO construction_object_identifier_versions "
            "(company_id, project_id, version, permanent_object_id, permanent_object_uuid, "
            "permanent_object_id_source, permanent_object_uuid_source, change_summary, request_id, "
            "request_fingerprint, actor_id, actor_name, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (user["company_id"], project["id"], version, values["permanent_object_id"],
             values["permanent_object_uuid"], values["permanent_object_id_source"],
             values["permanent_object_uuid_source"], change_summary, request_id, fingerprint,
             user["id"], str(user.get("name") or ""), now_iso()))
        log_audit(conn, user, "construction_object_identifiers_changed", "project", project["id"],
                  change_summary, project_id=project["id"])
    current = conn.execute("SELECT * FROM projects WHERE id=? AND company_id=?",
                           (project["id"], user["company_id"])).fetchone()
    h.send_json({"identifiers": _construction_object_identifiers_payload(current, conn),
                 "idempotent": False}, status=201)


@route("GET", r"/api/projects/(?P<pid>\d+)/construction-journals")
def list_construction_journals(h, conn, pid):
    user = h.require_user(conn)
    project = _change_order_project(conn, user, pid, allow_foreman=True)
    rows = conn.execute(
        "SELECT * FROM construction_journals WHERE company_id=? AND project_id=? ORDER BY id DESC",
        (user["company_id"], project["id"])).fetchall()
    h.send_json({"journals": [_construction_journal_payload(row, conn) for row in rows]})


@route("POST", r"/api/projects/(?P<pid>\d+)/construction-journals")
def create_construction_journal(h, conn, pid):
    user, project = get_project_owner(conn, h, pid)
    if project["archived_at"]:
        raise ApiError(409, "Нельзя создавать журнал для архивного объекта")
    body = h.json_body()
    journal_number = _journal_text(body, "journal_number", "Номер журнала", 100, True)
    construction_type = str(body.get("construction_type") or "").strip()
    if construction_type not in ("construction", "reconstruction", "capital_repair"):
        raise ApiError(400, "Выберите вид строительства, реконструкции или капитального ремонта")
    start_date = valid_date_str(body.get("start_date"), "Дата начала работ")
    end_date = valid_date_str(body.get("end_date"), "Дата окончания работ") if body.get("end_date") else ""
    if end_date and end_date < start_date:
        raise ApiError(400, "Дата окончания не может быть раньше даты начала")
    permit_number = _journal_text(body, "permit_number", "Номер разрешения", 120)
    permit_date = valid_date_str(body.get("permit_date"), "Дата разрешения") if body.get("permit_date") else ""
    parties = body.get("parties") or {}
    clean_parties = _clean_journal_parties(parties)
    request_id = str(body.get("request_id") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", request_id):
        raise ApiError(400, "Нужен request_id длиной 8–64 символа")
    fingerprint_payload = {"project_id": int(project["id"]), "journal_number": journal_number,
        "construction_type": construction_type, "start_date": start_date, "end_date": end_date,
        "permit_number": permit_number, "permit_date": permit_date, "parties": clean_parties}
    fingerprint = _journal_fingerprint(fingerprint_payload)
    with write_transaction(conn):
        existing = conn.execute("SELECT * FROM construction_journals WHERE company_id=? AND request_id=?",
                                 (user["company_id"], request_id)).fetchone()
        if existing:
            if existing["request_fingerprint"] != fingerprint:
                raise ApiError(409, "Этот request_id уже использован для другого журнала")
            h.send_json({"journal": _construction_journal_payload(existing, conn), "idempotent": True})
            return
        document_uuid = str(uuid.uuid4())
        cur = conn.execute(
            "INSERT INTO construction_journals (company_id, project_id, journal_number, construction_type, "
            "start_date, end_date, permit_number, permit_date, parties_json, request_id, request_fingerprint, "
            "created_by, created_by_name, created_at, c13_4_document_uuid) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (user["company_id"], project["id"], journal_number, construction_type, start_date, end_date,
             permit_number, permit_date, json.dumps(clean_parties, ensure_ascii=False), request_id,
             fingerprint, user["id"], str(user.get("name") or ""), now_iso(), document_uuid))
        jid = cur.lastrowid
        title_snapshot = _journal_title_snapshot(
            journal_number, construction_type, start_date, end_date,
            permit_number, permit_date, clean_parties)
        conn.execute(
            "INSERT INTO construction_journal_title_versions "
            "(company_id, project_id, journal_id, version, snapshot_json, change_summary, "
            "request_id, request_fingerprint, actor_id, actor_name, created_at) "
            "VALUES (?,?,?,?,?,'Первоначальная редакция титульных сведений',?,?,?,?,?)",
            (user["company_id"], project["id"], jid, 1,
             json.dumps(title_snapshot, ensure_ascii=False),
             "journal-title-v1-" + str(jid), _journal_fingerprint(title_snapshot),
             user["id"], str(user.get("name") or ""), now_iso()))
        conn.execute(
            "INSERT INTO construction_journal_events (company_id, project_id, journal_id, event, details, "
            "actor_id, actor_name, created_at) VALUES (?,?,?,'created','Создан рабочий реестр общего журнала',?,?,?)",
            (user["company_id"], project["id"], jid, user["id"], str(user.get("name") or ""), now_iso()))
        log_audit(conn, user, "construction_journal_created", "construction_journal", jid,
                  "Создан рабочий журнал № " + journal_number, project_id=project["id"])
    row = conn.execute("SELECT * FROM construction_journals WHERE id=?", (jid,)).fetchone()
    h.send_json({"journal": _construction_journal_payload(row, conn), "idempotent": False}, status=201)


@route("GET", r"/api/construction-journals/(?P<jid>\d+)/title-versions")
def list_construction_journal_title_versions(h, conn, jid):
    user = h.require_user(conn)
    journal = _construction_journal_row(conn, user, jid)
    _change_order_project(conn, user, journal["project_id"], allow_foreman=True)
    rows = conn.execute(
        "SELECT * FROM construction_journal_title_versions WHERE company_id=? AND journal_id=? ORDER BY version DESC",
        (user["company_id"], journal["id"])).fetchall()
    versions = []
    for row in rows:
        item = dict(row)
        snapshot = json.loads(item.pop("snapshot_json") or "{}")
        if "parties_json" in snapshot:
            snapshot["parties"] = json.loads(snapshot.pop("parties_json") or "{}")
        item["snapshot"] = snapshot
        versions.append(item)
    h.send_json({"versions": versions})


@route("PUT", r"/api/construction-journals/(?P<jid>\d+)/title")
def update_construction_journal_title(h, conn, jid):
    user, journal_project = None, None
    user = h.require_user(conn, "owner")
    journal = _construction_journal_row(conn, user, jid)
    project = _change_order_project(conn, user, journal["project_id"])
    if project["archived_at"]:
        raise ApiError(409, "Объект находится в архиве")
    if journal["status"] != "active":
        raise ApiError(409, "Закрытый журнал нельзя изменять")
    body = h.json_body()
    try:
        expected_version = int(body.get("expected_version"))
    except (TypeError, ValueError):
        raise ApiError(400, "Укажите ожидаемую редакцию титульных сведений")
    if expected_version < 1:
        raise ApiError(400, "Некорректная редакция титульных сведений")
    journal_number = _journal_text(body, "journal_number", "Номер журнала", 100, True)
    construction_type = str(body.get("construction_type") or "").strip()
    if construction_type not in ("construction", "reconstruction", "capital_repair"):
        raise ApiError(400, "Выберите вид строительства, реконструкции или капитального ремонта")
    start_date = valid_date_str(body.get("start_date"), "Дата начала работ")
    end_date = valid_date_str(body.get("end_date"), "Дата окончания работ") if body.get("end_date") else ""
    if end_date and end_date < start_date:
        raise ApiError(400, "Дата окончания не может быть раньше даты начала")
    permit_number = _journal_text(body, "permit_number", "Номер разрешения", 120)
    permit_date = valid_date_str(body.get("permit_date"), "Дата разрешения") if body.get("permit_date") else ""
    clean_parties = _clean_journal_parties(body.get("parties") or {})
    change_summary = _journal_text(body, "change_summary", "Основание изменения титульных сведений", 500, True)
    request_id = str(body.get("request_id") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", request_id):
        raise ApiError(400, "Нужен request_id длиной 8–64 символа")
    snapshot = _journal_title_snapshot(
        journal_number, construction_type, start_date, end_date,
        permit_number, permit_date, clean_parties, status="active")
    fingerprint = _journal_fingerprint({
        "journal_id": journal["id"], "expected_version": expected_version,
        "snapshot": snapshot, "change_summary": change_summary})
    with write_transaction(conn):
        duplicate = conn.execute(
            "SELECT * FROM construction_journal_title_versions WHERE company_id=? AND request_id=?",
            (user["company_id"], request_id)).fetchone()
        if duplicate:
            if duplicate["request_fingerprint"] != fingerprint or duplicate["journal_id"] != journal["id"]:
                raise ApiError(409, "Этот request_id уже использован для другой редакции титульных сведений")
            current = _construction_journal_row(conn, user, jid)
            h.send_json({"journal": _construction_journal_payload(current, conn), "idempotent": True})
            return
        current = _construction_journal_row(conn, user, jid)
        if current["status"] != "active":
            raise ApiError(409, "Закрытый журнал нельзя изменять")
        if int(current["title_version"] or 1) != expected_version:
            raise ApiError(409, "Титульные сведения уже изменены. Обновите карточку журнала и повторите действие")
        next_version = expected_version + 1
        conn.execute(
            "UPDATE construction_journals SET journal_number=?, construction_type=?, start_date=?, end_date=?, "
            "permit_number=?, permit_date=?, parties_json=?, title_version=? WHERE id=? AND company_id=?",
            (journal_number, construction_type, start_date, end_date, permit_number, permit_date,
             json.dumps(clean_parties, ensure_ascii=False), next_version, journal["id"], user["company_id"]))
        conn.execute(
            "INSERT INTO construction_journal_title_versions "
            "(company_id, project_id, journal_id, version, snapshot_json, change_summary, "
            "request_id, request_fingerprint, actor_id, actor_name, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (user["company_id"], project["id"], journal["id"], next_version,
             json.dumps(snapshot, ensure_ascii=False), change_summary, request_id, fingerprint,
             user["id"], str(user.get("name") or ""), now_iso()))
        conn.execute(
            "INSERT INTO construction_journal_events (company_id, project_id, journal_id, event, details, "
            "actor_id, actor_name, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (user["company_id"], project["id"], journal["id"], "title_changed",
             f"Титульные сведения, редакция {next_version}: {change_summary}",
             user["id"], str(user.get("name") or ""), now_iso()))
        log_audit(conn, user, "construction_journal_title_changed", "construction_journal", journal["id"],
                  f"Редакция титульных сведений {next_version}", project_id=project["id"])
    updated = _construction_journal_row(conn, user, jid)
    h.send_json({"journal": _construction_journal_payload(updated, conn), "idempotent": False})


@route("POST", r"/api/construction-journals/(?P<jid>\d+)/close")
def close_construction_journal(h, conn, jid):
    user = h.require_user(conn, "owner")
    journal = _construction_journal_row(conn, user, jid)
    project = _change_order_project(conn, user, journal["project_id"])
    if project["archived_at"]:
        raise ApiError(409, "Объект находится в архиве")
    body = h.json_body()
    actual_end_date = valid_date_str(body.get("actual_end_date"), "Дата фактического окончания работ")
    if actual_end_date < journal["start_date"]:
        raise ApiError(400, "Дата фактического окончания не может быть раньше даты начала работ")
    close_reason = _journal_text(body, "close_reason", "Основание закрытия журнала", 500, True)
    if body.get("confirmed_closed") is not True:
        raise ApiError(400, "Подтвердите закрытие журнала отдельной отметкой")
    request_id = str(body.get("request_id") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", request_id):
        raise ApiError(400, "Нужен request_id длиной 8–64 символа")
    fingerprint = _journal_fingerprint({
        "journal_id": journal["id"], "actual_end_date": actual_end_date,
        "close_reason": close_reason, "confirmed_closed": True})
    with write_transaction(conn):
        current = _construction_journal_row(conn, user, jid)
        if current["status"] == "closed":
            stored = _journal_fingerprint({
                "journal_id": current["id"], "actual_end_date": current["actual_end_date"],
                "close_reason": current["close_reason"], "confirmed_closed": True})
            if stored == fingerprint:
                h.send_json({"journal": _construction_journal_payload(current, conn), "idempotent": True})
                return
            raise ApiError(409, "Журнал уже закрыт")
        if current["status"] != "active":
            raise ApiError(409, "Журнал уже закрыт")
        now = now_iso()
        conn.execute(
            "UPDATE construction_journals SET status='closed', actual_end_date=?, end_date=?, "
            "closed_at=?, closed_by=?, closed_by_name=?, close_reason=? WHERE id=? AND company_id=? AND status='active'",
            (actual_end_date, actual_end_date, now, user["id"],
             str(user.get("name") or ""), close_reason, journal["id"], user["company_id"]))
        conn.execute(
            "INSERT INTO construction_journal_events (company_id, project_id, journal_id, event, details, "
            "actor_id, actor_name, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (user["company_id"], project["id"], journal["id"], "closed",
             f"Журнал закрыт. Дата фактического окончания: {actual_end_date}. {close_reason}",
             user["id"], str(user.get("name") or ""), now))
        log_audit(conn, user, "construction_journal_closed", "construction_journal", journal["id"],
                  f"Закрыт журнал № {current['journal_number']}", project_id=project["id"])
    updated = _construction_journal_row(conn, user, jid)
    h.send_json({"journal": _construction_journal_payload(updated, conn), "idempotent": False})


@route("POST", r"/api/construction-journals/(?P<jid>\d+)/participants")
def create_construction_journal_participant(h, conn, jid):
    user = h.require_user(conn, "owner")
    journal = _construction_journal_row(conn, user, jid)
    project = _change_order_project(conn, user, journal["project_id"])
    if project["archived_at"]:
        raise ApiError(409, "Объект находится в архиве")
    body = h.json_body()
    clean = _clean_journal_participant(body)
    request_id = str(body.get("request_id") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", request_id):
        raise ApiError(400, "Нужен request_id длиной 8–64 символа")
    fingerprint = _journal_fingerprint({"journal_id": journal["id"], **clean})
    with write_transaction(conn):
        duplicate = conn.execute(
            "SELECT * FROM construction_journal_participants WHERE company_id=? AND request_id=?",
            (user["company_id"], request_id)).fetchone()
        if duplicate:
            if (duplicate["request_fingerprint"] != fingerprint
                    or int(duplicate["journal_id"]) != int(journal["id"])):
                raise ApiError(409, "Этот request_id уже использован для другого представителя")
            h.send_json({"participant": _participant_public(duplicate), "idempotent": True})
            return
        current = _construction_journal_row(conn, user, jid)
        if current["status"] != "active":
            raise ApiError(409, "Закрытый журнал нельзя дополнять")
        authority_file = _journal_authority_file_snapshot(
            conn, user["company_id"], project["id"], clean["authority_file_id"])
        participant_uuid = str(uuid.uuid4())
        cur = conn.execute(
            "INSERT INTO construction_journal_participants ("
            "company_id, project_id, journal_id, c13_4_participant_uuid, party_role, "
            "organization_name, inn, ogrn, last_name, first_name, middle_name, position, "
            "authority_doc_name, authority_doc_number, authority_doc_date, nrs_number, "
            "authority_status, authority_file_id, authority_file_snapshot_json, request_id, "
            "request_fingerprint, actor_id, actor_name, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (user["company_id"], project["id"], journal["id"], participant_uuid, clean["party_role"],
             clean["organization_name"], clean["inn"], clean["ogrn"], clean["last_name"],
             clean["first_name"], clean["middle_name"], clean["position"],
             clean["authority_doc_name"], clean["authority_doc_number"], clean["authority_doc_date"],
             clean["nrs_number"], _JOURNAL_PARTICIPANT_AUTHORITY_STATUS,
             clean["authority_file_id"], json.dumps(authority_file or {}, ensure_ascii=False,
                                                    sort_keys=True),
             request_id, fingerprint, user["id"], str(user.get("name") or ""), now_iso()))
        participant_id = cur.lastrowid
        conn.execute(
            "INSERT INTO construction_journal_events (company_id, project_id, journal_id, event, details, "
            "actor_id, actor_name, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (user["company_id"], project["id"], journal["id"], "participant_declared",
             "Заявлен представитель стороны «{}»: {} {}.".format(
                 _JOURNAL_PARTY_ROLES[clean["party_role"]], clean["last_name"], clean["first_name"]),
             user["id"], str(user.get("name") or ""), now_iso()))
        log_audit(conn, user, "construction_journal_participant_declared",
                  "construction_journal_participant", participant_id,
                  "Заявлен представитель журнала № " + current["journal_number"],
                  project_id=project["id"])
    row = conn.execute(
        "SELECT * FROM construction_journal_participants WHERE id=? AND company_id=?",
        (participant_id, user["company_id"])).fetchone()
    h.send_json({"participant": _participant_public(row), "idempotent": False}, status=201)


@route("POST", r"/api/construction-journals/(?P<jid>\d+)/entries")
def create_construction_journal_entry(h, conn, jid):
    user = h.require_user(conn)
    journal = _construction_journal_row(conn, user, jid)
    project = _change_order_project(conn, user, journal["project_id"], allow_foreman=True)
    if project["archived_at"] or journal["status"] != "active":
        raise ApiError(409, "Журнал закрыт или объект находится в архиве")
    body = h.json_body()
    try:
        section_no = int(body.get("section_no"))
    except (TypeError, ValueError):
        raise ApiError(400, "Укажите номер раздела журнала")
    if section_no in (4, 6):
        raise ApiError(403, "Этот раздел требует полномочий заказчика по строительному контролю или государственного надзора; CRM не может назначить их автоматически")
    if section_no not in (1, 2, 3, 5):
        raise ApiError(400, "Допустимы разделы 1, 2, 3 и 5")
    if section_no in (2, 5) and user["role"] != "owner":
        raise ApiError(403, "Этот раздел вносит уполномоченный представитель владельца журнала")
    payload = body.get("payload")
    if not isinstance(payload, dict):
        raise ApiError(400, "Содержание записи должно быть объектом")
    entry_date = valid_date_str(body.get("entry_date"), "Дата события")
    clean = {}
    schemas = {
        1: (("organization","Организация",250,True),("person_name","ФИО специалиста",200,True),
            ("position","Должность",200,True),("work_type","Вид выполняемых работ",500,True),
            ("start_date","Дата начала работы на объекте",10,False),("end_date","Дата окончания работы на объекте",10,False)),
        2: (("journal_name","Наименование специального журнала",300,True),("issued_date","Дата выдачи",10,True),
            ("organization","Организация, ведущая журнал",250,True),
            ("representative","Представитель, ведущий журнал",200,True),
            ("representative_position","Должность представителя, ведущего журнал",200,False),
            ("handover_date","Дата передачи заказчику",10,True),
            ("receiver_organization","Организация получателя",250,True),
            ("receiver","Получатель",200,True),
            ("receiver_position","Должность получателя",200,False),
            ("handover_basis","Основание передачи / реквизиты выдачи",500,False),
            ("link_or_file","Ссылка на электронный журнал или файл",500,False)),
        3: (("conditions","Условия производства работ",1500,True),("work_name","Наименование и описание работ",4000,True),
            ("work_location","Место работ: оси, отметки, этаж/участок",1500,True),("method","Методы выполнения",1500,True),
            ("materials","Материалы, изделия и конструкции",2000,False),("tests","Испытания и опробования",2000,False),
            ("contractor_representative","ФИО представителя подрядчика",200,False),
            ("contractor_position","Должность представителя подрядчика",200,False)),
        5: (("document_name","Наименование исполнительного документа",300,True),("document_number","Номер документа",120,True),
            ("document_date","Дата подписания",10,True),("work_type","Вид работ",500,True),
            ("work_location","Место расположения конструкции/участка",1500,True),("signers","Должности и ФИО подписантов",1500,True)),
    }
    for key, label, limit, required in schemas[section_no]:
        clean[key] = _journal_text(payload, key, label, limit, required)
        if key in ("start_date","end_date","issued_date","handover_date","document_date") and clean[key]:
            clean[key] = valid_date_str(clean[key], label)
    request_id = str(body.get("request_id") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", request_id):
        raise ApiError(400, "Нужен request_id длиной 8–64 символа")
    correction_of_id = body.get("correction_of_id")
    if correction_of_id not in (None, ""):
        try:
            correction_of_id = int(correction_of_id)
        except (TypeError, ValueError):
            raise ApiError(400, "Некорректная ссылка на исправляемую запись")
    else:
        correction_of_id = None
    correction_reason = _journal_text(body, "correction_reason", "Причина исправления", 500)
    if section_no == 3:
        raw_participant_id = payload.get("contractor_participant_id")
        if raw_participant_id in (None, ""):
            clean["contractor_representative"] = _journal_text(
                payload, "contractor_representative", "ФИО представителя подрядчика", 200, True)
            clean["contractor_position"] = _journal_text(
                payload, "contractor_position", "Должность представителя подрядчика", 200, True)
        else:
            if isinstance(raw_participant_id, bool):
                raise ApiError(400, "Некорректная карточка представителя подрядчика")
            if type(raw_participant_id) is int and raw_participant_id > 0:
                participant_id = raw_participant_id
            elif isinstance(raw_participant_id, str) and re.fullmatch(r"[1-9][0-9]*", raw_participant_id.strip()):
                participant_id = int(raw_participant_id.strip())
            else:
                raise ApiError(400, "Некорректная карточка представителя подрядчика")
            participant = conn.execute(
                "SELECT * FROM construction_journal_participants WHERE id=? AND company_id=? "
                "AND project_id=? AND journal_id=?",
                (participant_id, user["company_id"], project["id"], journal["id"])).fetchone()
            if not participant or participant["party_role"] != "construction_organization":
                raise ApiError(400, "Выберите заявленного представителя лица, осуществляющего строительство, из этого журнала")
            participant_name = " ".join(part for part in (
                participant["last_name"], participant["first_name"], participant["middle_name"]) if part)
            participant_position = str(participant["position"] or "").strip()
            if (clean["contractor_representative"]
                    and clean["contractor_representative"] != participant_name):
                raise ApiError(400, "ФИО должно совпадать с выбранной карточкой заявленного представителя")
            if clean["contractor_position"] and clean["contractor_position"] != participant_position:
                raise ApiError(400, "Должность должна совпадать с выбранной карточкой заявленного представителя")
            clean["contractor_representative"] = participant_name
            clean["contractor_position"] = participant_position
            clean["contractor_participant_snapshot"] = _journal_participant_snapshot(participant)
    if section_no == 2 and clean["handover_date"] < clean["issued_date"]:
        raise ApiError(400, "Дата передачи специального журнала не может быть раньше даты его выдачи")
    if section_no == 5:
        if payload.get("confirmed_signed") is not True:
            raise ApiError(400, "Подтвердите, что исполнительный документ фактически подписан всеми необходимыми лицами")
        clean["confirmed_signed"] = True
        clean["confirmation_method"] = "manual_crm_checkbox"
        raw_document_id = payload.get("executive_document_id")
        if raw_document_id in (None, ""):
            raise ApiError(400, "Укажите исполнительный документ из реестра CRM")
        try:
            executive_document_id = int(raw_document_id)
        except (TypeError, ValueError):
            raise ApiError(400, "Некорректный идентификатор исполнительного документа")
        if isinstance(raw_document_id, bool) or executive_document_id < 1:
            raise ApiError(400, "Некорректный идентификатор исполнительного документа")
        clean["executive_document_id"] = executive_document_id
        raw_file_id = payload.get("signed_original_file_id")
        signed_file_id = None
        if raw_file_id not in (None, "") and not isinstance(raw_file_id, bool):
            try:
                candidate_file_id = int(raw_file_id)
            except (TypeError, ValueError):
                candidate_file_id = None
            if candidate_file_id is not None and candidate_file_id > 0:
                signed_file_id = candidate_file_id
        if signed_file_id is not None:
            clean["signed_original_file_id"] = signed_file_id
            request_fingerprint = _construction_journal_entry_fingerprint(
                journal["id"], section_no, entry_date, clean, correction_of_id, correction_reason)
            existing = conn.execute(
                "SELECT * FROM construction_journal_entries WHERE company_id=? AND request_id=?",
                (user["company_id"], request_id)).fetchone()
            if existing:
                existing_payload = json.loads(existing["payload_json"] or "{}")
                existing_fingerprint = _construction_journal_entry_fingerprint(
                    existing["journal_id"], existing["section_no"], existing["entry_date"],
                    existing_payload, existing["correction_of_id"], existing["correction_reason"])
                if existing_fingerprint != request_fingerprint:
                    raise ApiError(409, "Этот request_id уже использован для другой записи")
                h.send_json({"entry": _construction_journal_entry_payload(existing, conn),
                             "idempotent": True})
                return
        executive_document = conn.execute(
            "SELECT * FROM executive_documents WHERE id=? AND company_id=? AND project_id=?",
            (executive_document_id, user["company_id"], journal["project_id"])).fetchone()
        if not executive_document:
            raise ApiError(404, "Исполнительный документ не найден на этом объекте")
        if executive_document["status"] != "draft":
            raise ApiError(409, "Нельзя включать аннулированный исполнительный документ")
        stored_number = str(executive_document["doc_number"] or "").strip()
        stored_date = str(executive_document["document_date"] or "").strip()
        if not stored_number or not stored_date:
            raise ApiError(409, "В карточке исполнительного документа не заполнены номер и дата подписания")
        if clean["document_number"] != stored_number or clean["document_date"] != stored_date:
            raise ApiError(400, "Номер и дата подписания должны совпадать с карточкой исполнительного документа")
        participants = json.loads(executive_document["participants_json"] or "[]")
        stored_signers = "; ".join(
            " — ".join(part for part in (
                str(item.get("organization") or "").strip(),
                str(item.get("position") or "").strip(),
                str(item.get("name") or "").strip()) if part)
            for item in participants if isinstance(item, dict))
        if not stored_signers:
            raise ApiError(409, "В карточке исполнительного документа не заполнены подписанты")
        expected_signers = stored_signers[:1500]
        if clean["signers"] != expected_signers:
            raise ApiError(400, "Должности и ФИО подписантов должны совпадать с участниками карточки исполнительного документа")
        if signed_file_id is None:
            if raw_file_id in (None, ""):
                raise ApiError(400, "Укажите подписанный оригинал документа — приложение из карточки исполнительного документа")
            try:
                signed_file_id = int(raw_file_id)
            except (TypeError, ValueError):
                raise ApiError(400, "Некорректный идентификатор подписанного оригинала")
            if isinstance(raw_file_id, bool) or signed_file_id < 1:
                raise ApiError(400, "Некорректный идентификатор подписанного оригинала")
            clean["signed_original_file_id"] = signed_file_id
        clean["executive_document_internal_uuid"] = str(executive_document["internal_uuid"])
        clean["executive_document_type"] = str(executive_document["doc_type"])
        clean["executive_document_version"] = int(executive_document["version"] or 1)
        clean["signers"] = expected_signers
        clean["executive_document_signers_snapshot"] = expected_signers
        clean["executive_document_signers_identity_snapshot"] = \
            _executive_document_signer_identity_snapshot(participants)
        attachments = json.loads(executive_document["attachments_json"] or "[]")
        clean["executive_document_attachments_count"] = len(attachments)
        original = next((item for item in attachments
                         if isinstance(item, dict) and item.get("file_id") == signed_file_id), None)
        if not original:
            raise ApiError(400, "Подписанный оригинал не найден среди приложений этого исполнительного документа")
        stored_file = conn.execute(
            "SELECT id, name, size_bytes FROM project_files WHERE id=? AND company_id=? AND project_id=?",
            (signed_file_id, user["company_id"], journal["project_id"])).fetchone()
        if not stored_file:
            raise ApiError(404, "Файл подписанного оригинала не найден на этом объекте")
        clean["signed_original_name"] = str(original.get("name") or stored_file["name"])[:200]
        clean["signed_original_sha256"] = str(original.get("sha256") or "")[:64]
        clean["signed_original_size_bytes"] = int(original.get("size_bytes") or stored_file["size_bytes"] or 0)
        clean["signed_original_uploaded_at"] = str(original.get("uploaded_at") or "")[:40]
    if section_no == 1 and not (clean.get("start_date") or clean.get("end_date")):
        raise ApiError(400, "Для раздела 1 укажите дату начала или окончания работы специалиста")
    if section_no == 1 and clean.get("start_date") and clean.get("end_date") and clean["end_date"] < clean["start_date"]:
        raise ApiError(400, "Дата окончания работы специалиста не может быть раньше даты начала")
    if correction_of_id:
        if not correction_reason:
            raise ApiError(400, "Для исправляющей записи укажите причину")
        prior = conn.execute("SELECT * FROM construction_journal_entries WHERE id=? AND journal_id=? AND company_id=?",
                             (correction_of_id, journal["id"], user["company_id"])).fetchone()
        if not prior or prior["section_no"] != section_no:
            raise ApiError(400, "Исправляемая запись не найдена в этом разделе журнала")
    fingerprint = _construction_journal_entry_fingerprint(
        journal["id"], section_no, entry_date, clean, correction_of_id, correction_reason)
    with write_transaction(conn):
        existing = conn.execute("SELECT * FROM construction_journal_entries WHERE company_id=? AND request_id=?",
                                 (user["company_id"], request_id)).fetchone()
        if existing:
            existing_payload = json.loads(existing["payload_json"] or "{}")
            existing_fingerprint = _construction_journal_entry_fingerprint(
                existing["journal_id"], existing["section_no"], existing["entry_date"],
                existing_payload, existing["correction_of_id"], existing["correction_reason"])
            if existing_fingerprint != fingerprint:
                raise ApiError(409, "Этот request_id уже использован для другой записи")
            h.send_json({"entry": _construction_journal_entry_payload(existing, conn),
                         "idempotent": True})
            return
        created_at = now_iso()
        stored_payload = dict(clean)
        if section_no == 5:
            stored_payload.update({
                "confirmation_actor_id": int(user["id"]),
                "confirmation_actor_name": str(user.get("name") or ""),
                "confirmation_recorded_at": created_at,
            })
        record_uuid = str(uuid.uuid4())
        cur = conn.execute(
            "INSERT INTO construction_journal_entries (company_id, project_id, journal_id, section_no, entry_date, "
            "payload_json, correction_of_id, correction_reason, request_id, request_fingerprint, created_by, "
            "created_by_name, created_at, c13_4_record_uuid) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (user["company_id"], project["id"], journal["id"], section_no, entry_date,
             json.dumps(stored_payload, ensure_ascii=False), correction_of_id, correction_reason, request_id,
             fingerprint, user["id"], str(user.get("name") or ""), created_at, record_uuid))
        conn.execute(
            "INSERT INTO construction_journal_events (company_id, project_id, journal_id, event, details, "
            "actor_id, actor_name, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (user["company_id"], project["id"], journal["id"], "entry_added",
             f"Добавлена запись раздела {section_no}, ID {cur.lastrowid}", user["id"],
             str(user.get("name") or ""), created_at))
        if section_no == 5:
            confirmation_details = (
                f"Ручная отметка пользователя CRM для записи {cur.lastrowid}; "
                f"UUID карточки CRM {clean['executive_document_internal_uuid']}, "
                f"редакция {clean['executive_document_version']}, "
                f"SHA-256 приложенного оригинала {clean['signed_original_sha256']}. "
                "CRM не проверяет личность подписантов, полномочия или подпись."
            )
            conn.execute(
                "INSERT INTO construction_journal_events (company_id, project_id, journal_id, event, details, "
                "actor_id, actor_name, created_at) VALUES (?,?,?,?,?,?,?,?)",
                (user["company_id"], project["id"], journal["id"],
                 "section5_manual_confirmation_recorded", confirmation_details,
                 user["id"], str(user.get("name") or ""), created_at))
        log_audit(conn, user, "construction_journal_entry_added", "construction_journal", journal["id"],
                  f"Добавлена запись раздела {section_no}", project_id=project["id"])
    entry = conn.execute("SELECT * FROM construction_journal_entries WHERE id=?", (cur.lastrowid,)).fetchone()
    h.send_json({"entry": _construction_journal_entry_payload(entry, conn),
                 "idempotent": False}, status=201)


@route("GET", r"/api/projects/(?P<pid>\d+)/executive-documents")
def list_executive_documents(h, conn, pid):
    user = h.require_user(conn)
    project = _change_order_project(conn, user, pid, allow_foreman=True)
    rows = conn.execute(
        "SELECT * FROM executive_documents WHERE company_id=? AND project_id=? ORDER BY id DESC",
        (user["company_id"], project["id"])).fetchall()
    h.send_json({"documents": [_executive_document_payload(row) for row in rows]})


@route("POST", r"/api/projects/(?P<pid>\d+)/executive-documents")
def create_executive_document(h, conn, pid):
    user, project = get_project_owner(conn, h, pid)
    if project["archived_at"]:
        raise ApiError(409, "Нельзя создавать документы для архивного объекта")
    body = h.json_body()
    doc_type = str(body.get("doc_type") or "AOSR").upper()
    if doc_type not in ("AOSR", "AOOK"):
        raise ApiError(400, "Допустимые типы: АОСР или АООК")
    aook_data = _clean_aook_data(body.get("aook_data") or {}) if doc_type == "AOOK" else {}
    request_id = str(body.get("request_id") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", request_id):
        raise ApiError(400, "Нужен request_id длиной 8–64 символа")
    fields = {
        "doc_number": str(body.get("doc_number") or "").strip(),
        "document_date": str(body.get("document_date") or "").strip(),
        "inspection_date": str(body.get("inspection_date") or "").strip(),
        "work_name": str(body.get("work_name") or "").strip(),
        "work_location": str(body.get("work_location") or "").strip(),
        "project_document": str(body.get("project_document") or "").strip(),
        "materials_description": str(body.get("materials_description") or "").strip(),
        "quality_documents": str(body.get("quality_documents") or "").strip(),
        "inspection_result": str(body.get("inspection_result") or "").strip(),
        "subsequent_work": str(body.get("subsequent_work") or "").strip(),
    }
    for key, label in (("work_name", "Наименование ответственной конструкции" if doc_type == "AOOK" else "Наименование скрытых работ"),
                       ("work_location", "Место выполнения работ"),
                       ("project_document", "Проектная/рабочая документация")):
        if not fields[key]:
            raise ApiError(400, f"Заполните поле «{label}»")
    for key, value in fields.items():
        if len(value) > 4000:
            raise ApiError(400, "Одно из текстовых полей превышает 4000 символов")
    raw_participants = body.get("participants") or []
    if not isinstance(raw_participants, list) or len(raw_participants) > 30:
        raise ApiError(400, "Список участников должен содержать не более 30 записей")
    clean_participants = [
        _clean_executive_document_participant(item, doc_type)
        for item in raw_participants
    ]
    if any(len(fields[k]) > 0 for k in ("document_date", "inspection_date")):
        for key in ("document_date", "inspection_date"):
            if fields[key]:
                try:
                    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", fields[key]):
                        raise ValueError("format")
                    datetime.strptime(fields[key], "%Y-%m-%d")
                except ValueError:
                    raise ApiError(400, "Укажите существующую календарную дату в формате ГГГГ-ММ-ДД")
    fingerprint_payload = {"project_id": int(project["id"]), "doc_type": doc_type,
                           **fields, "participants": clean_participants, "aook_data": aook_data}
    fingerprint = hashlib.sha256(json.dumps(
        fingerprint_payload, ensure_ascii=False, sort_keys=True,
        separators=(",", ":")).encode("utf-8")).hexdigest()
    with write_transaction(conn):
        existing = conn.execute(
            "SELECT * FROM executive_documents WHERE company_id=? AND request_id=?",
            (user["company_id"], request_id)).fetchone()
        if existing:
            if existing["request_fingerprint"] != fingerprint:
                raise ApiError(409, "Этот request_id уже использован для другого акта")
            h.send_json({"document": _executive_document_payload(existing), "idempotent": True})
            return
        internal_uuid = str(uuid.uuid4())
        cur = conn.execute(
            "INSERT INTO executive_documents (company_id, project_id, internal_uuid, doc_type, doc_number, "
            "document_date, inspection_date, work_name, work_location, project_document, "
            "materials_description, quality_documents, inspection_result, subsequent_work, "
            "participants_json, aook_data_json, request_id, request_fingerprint, created_by, created_by_name, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (user["company_id"], project["id"], internal_uuid, doc_type, fields["doc_number"],
             fields["document_date"], fields["inspection_date"], fields["work_name"],
             fields["work_location"], fields["project_document"], fields["materials_description"],
             fields["quality_documents"], fields["inspection_result"], fields["subsequent_work"],
             json.dumps(clean_participants, ensure_ascii=False), json.dumps(aook_data, ensure_ascii=False), request_id, fingerprint,
             user["id"], str(user.get("name") or ""), now_iso()))
        did = cur.lastrowid
        initial_snapshot = {
            "doc_type": doc_type, **fields,
            "participants_json": json.dumps(clean_participants, ensure_ascii=False),
            "attachments_json": "[]", "aook_data_json": json.dumps(aook_data, ensure_ascii=False), "status": "draft", "void_reason": ""
        }
        initial_fingerprint = hashlib.sha256(json.dumps(
            initial_snapshot, ensure_ascii=False, sort_keys=True,
            separators=(",", ":")).encode("utf-8")).hexdigest()
        conn.execute(
            "INSERT INTO executive_document_versions "
            "(company_id, project_id, document_id, version, snapshot_json, change_summary, "
            "request_id, request_fingerprint, actor_id, actor_name, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (user["company_id"], project["id"], did, 1,
             json.dumps(initial_snapshot, ensure_ascii=False), "Первоначальный черновик",
             "aosr-v1-" + str(did), initial_fingerprint, user["id"],
             str(user.get("name") or ""), now_iso()))
        conn.execute(
            "INSERT INTO executive_document_events (company_id, project_id, document_id, event, "
            "details, actor_id, actor_name, created_at) VALUES (?,?,?,'created','Черновик исполнительного документа создан',?,?,?)",
            (user["company_id"], project["id"], did, user["id"],
             str(user.get("name") or ""), now_iso()))
        log_audit(conn, user, "executive_document_created", "executive_document", did,
                  "Создан черновик " + doc_type + ": " + fields["work_name"], project_id=project["id"])
    row = conn.execute("SELECT * FROM executive_documents WHERE id=?", (did,)).fetchone()
    h.send_json({"document": _executive_document_payload(row), "idempotent": False}, status=201)


@route("GET", r"/api/executive-documents/(?P<did>\d+)/versions")
def list_executive_document_versions(h, conn, did):
    user = h.require_user(conn, "owner")
    row = _executive_document_row(conn, user, did)
    h.send_json({"versions": _executive_document_versions(conn, user, row["id"])})


@route("PUT", r"/api/executive-documents/(?P<did>\d+)")
def update_executive_document(h, conn, did):
    user = h.require_user(conn, "owner")
    row = _executive_document_row(conn, user, did)
    if row["doc_type"] not in ("AOSR", "AOOK") or row["status"] != "draft":
        raise ApiError(409, "Изменять можно только черновик АОСР или АООК")
    project = conn.execute("SELECT * FROM projects WHERE id=? AND company_id=?",
        (row["project_id"], user["company_id"])).fetchone()
    if not project or project["archived_at"]:
        raise ApiError(409, "Объект отсутствует или находится в архиве")
    body = h.json_body()
    try:
        expected_version = int(body.get("expected_version"))
    except (TypeError, ValueError):
        raise ApiError(400, "Укажите версию черновика")
    request_id = str(body.get("request_id") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", request_id):
        raise ApiError(400, "Нужен request_id длиной 8–64 символа")
    fields = {}
    for key in ("doc_number", "document_date", "inspection_date", "work_name", "work_location",
                "project_document", "materials_description", "quality_documents",
                "inspection_result", "subsequent_work"):
        fields[key] = str(body.get(key, row[key]) or "").strip()
        if len(fields[key]) > 4000:
            raise ApiError(400, "Одно из текстовых полей превышает 4000 символов")
    for key, label in (("work_name", "Наименование ответственной конструкции" if row["doc_type"] == "AOOK" else "Наименование скрытых работ"),
                       ("work_location", "Место выполнения работ"),
                       ("project_document", "Проектная/рабочая документация")):
        if not fields[key]:
            raise ApiError(400, f"Заполните поле «{label}»")
    for key in ("document_date", "inspection_date"):
        if fields[key]:
            try:
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", fields[key]):
                    raise ValueError("format")
                datetime.strptime(fields[key], "%Y-%m-%d")
            except ValueError:
                raise ApiError(400, "Укажите существующую календарную дату в формате ГГГГ-ММ-ДД")
    participants = body.get("participants")
    if participants is None:
        clean_participants = json.loads(row["participants_json"] or "[]")
    else:
        if not isinstance(participants, list) or len(participants) > 30:
            raise ApiError(400, "Список участников должен содержать не более 30 записей")
        clean_participants = [
            _clean_executive_document_participant(item, row["doc_type"])
            for item in participants
        ]
    aook_data = (_clean_aook_data(body.get("aook_data", json.loads(row["aook_data_json"] or "{}")))
                 if row["doc_type"] == "AOOK" else {})
    snapshot = {"doc_type": row["doc_type"], **fields,
        "participants_json": json.dumps(clean_participants, ensure_ascii=False),
        "attachments_json": row["attachments_json"],
        "aook_data_json": json.dumps(aook_data, ensure_ascii=False),
        "status": row["status"], "void_reason": row["void_reason"]}
    fingerprint = hashlib.sha256(json.dumps(snapshot, ensure_ascii=False, sort_keys=True,
        separators=(",", ":")).encode("utf-8")).hexdigest()
    with write_transaction(conn):
        duplicate = conn.execute("SELECT * FROM executive_document_versions WHERE company_id=? AND request_id=?",
            (user["company_id"], request_id)).fetchone()
        if duplicate:
            if duplicate["request_fingerprint"] != fingerprint or duplicate["document_id"] != int(did):
                raise ApiError(409, "Этот request_id уже использован для другой редакции")
            current = _executive_document_row(conn, user, did)
            h.send_json({"document": _executive_document_payload(current), "idempotent": True})
            return
        current = _executive_document_row(conn, user, did)
        if int(current["version"] or 1) != expected_version:
            raise ApiError(409, "Черновик уже изменён. Обновите карточку и повторите редактирование")
        next_version = expected_version + 1
        now = now_iso()
        conn.execute(
            "UPDATE executive_documents SET doc_number=?, document_date=?, inspection_date=?, work_name=?, "
            "work_location=?, project_document=?, materials_description=?, quality_documents=?, "
            "inspection_result=?, subsequent_work=?, participants_json=?, aook_data_json=?, version=? "
            "WHERE id=? AND company_id=?",
            (fields["doc_number"], fields["document_date"], fields["inspection_date"], fields["work_name"],
             fields["work_location"], fields["project_document"], fields["materials_description"],
             fields["quality_documents"], fields["inspection_result"], fields["subsequent_work"],
             snapshot["participants_json"], snapshot["aook_data_json"], next_version, int(did), user["company_id"]))
        conn.execute(
            "INSERT INTO executive_document_versions (company_id, project_id, document_id, version, "
            "snapshot_json, change_summary, request_id, request_fingerprint, actor_id, actor_name, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (user["company_id"], row["project_id"], int(did), next_version, json.dumps(snapshot, ensure_ascii=False),
             str(body.get("change_summary") or ("Редактирование черновика АООК" if row["doc_type"] == "AOOK" else "Редактирование черновика АОСР"))[:500],
             request_id, fingerprint, user["id"], str(user.get("name") or ""), now))
        conn.execute(
            "INSERT INTO executive_document_events (company_id, project_id, document_id, event, details, actor_id, actor_name, created_at) "
            "VALUES (?,?,?,'edited',?,?,?,?)",
            (user["company_id"], row["project_id"], int(did),
             f"Создана редакция {next_version}: {str(body.get('change_summary') or 'Изменение черновика')[:400]}",
             user["id"], str(user.get("name") or ""), now))
        log_audit(conn, user, "executive_document_edited", "executive_document", int(did),
                  f"Редакция {next_version}", project_id=row["project_id"])
    updated = _executive_document_row(conn, user, did)
    h.send_json({"document": _executive_document_payload(updated), "idempotent": False})


@route("POST", r"/api/executive-documents/(?P<did>\d+)/attachments")
def upload_executive_document_attachment(h, conn, did):
    user = h.require_user(conn, "owner")
    row = _executive_document_row(conn, user, did)
    if row["doc_type"] not in ("AOSR", "AOOK") or row["status"] != "draft":
        raise ApiError(409, "Приложения можно добавлять только к черновику АОСР или АООК")
    project = conn.execute(
        "SELECT * FROM projects WHERE id=? AND company_id=?",
        (row["project_id"], user["company_id"])).fetchone()
    if not project or project["archived_at"]:
        raise ApiError(409, "Объект отсутствует или находится в архиве")
    body = h.json_body()
    request_id = str(body.get("request_id") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", request_id):
        raise ApiError(400, "Нужен request_id длиной 8–64 символа")
    filename = Path(str(body.get("filename") or "attachment").replace("\\", "/")).name
    filename = "".join(ch for ch in filename if ch.isprintable()).strip()[:200]
    if not filename:
        raise ApiError(400, "Укажите имя файла")
    ext = Path(filename).suffix.lower()
    safe_types = {
        ".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg", ".webp": "image/webp",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    }
    if ext not in safe_types:
        raise ApiError(400, "Допустимы PDF, PNG, JPG, WEBP, DOCX и XLSX")
    try:
        payload = base64.b64decode(body.get("content_b64") or "", validate=True)
    except Exception:
        raise ApiError(400, "Не удалось прочитать содержимое файла")
    if not payload:
        raise ApiError(400, "Файл пуст")
    if len(payload) > 25 * 1024 * 1024:
        raise ApiError(413, "Размер приложения не должен превышать 25 МБ")
    category = str(body.get("category") or "other").strip()
    allowed_categories = {"project", "quality", "laboratory", "material", "photo", "other"}
    if category not in allowed_categories:
        raise ApiError(400, "Неизвестный тип приложения")
    doc_number = str(body.get("doc_number") or "").strip()[:200]
    doc_date = str(body.get("doc_date") or "").strip()
    if doc_date:
        try:
            datetime.strptime(doc_date, "%Y-%m-%d")
        except ValueError:
            raise ApiError(400, "Дата документа должна быть календарной датой ГГГГ-ММ-ДД")
    try:
        pages = int(body.get("pages") or 0)
    except (TypeError, ValueError):
        raise ApiError(400, "Число листов должно быть целым")
    if pages < 0 or pages > 10000:
        raise ApiError(400, "Число листов должно быть от 0 до 10000")
    digest = hashlib.sha256(payload).hexdigest()
    fingerprint = hashlib.sha256(json.dumps(
        {"filename": filename, "sha256": digest, "category": category,
         "doc_number": doc_number, "doc_date": doc_date, "pages": pages},
        ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    with write_transaction(conn):
        current = _executive_document_row(conn, user, did)
        attachments = json.loads(current["attachments_json"] or "[]")
        previous = next((item for item in attachments if item.get("request_id") == request_id), None)
        if previous:
            if previous.get("request_fingerprint") != fingerprint:
                raise ApiError(409, "Этот request_id уже использован для другого приложения")
            h.send_json({"attachment": previous, "idempotent": True})
            return
        cur = conn.execute(
            "INSERT INTO project_files (project_id, company_id, kind, name, mime, size_bytes, data, created_by, created_at) "
            "VALUES (?,?, 'doc', ?, ?, ?, ?, ?, ?)",
            (current["project_id"], user["company_id"], filename, safe_types[ext],
             len(payload), payload, user["id"], now_iso()))
        attachment = {
            "file_id": cur.lastrowid, "name": filename, "category": category,
            "doc_number": doc_number, "doc_date": doc_date, "pages": pages,
            "size_bytes": len(payload), "sha256": digest, "request_id": request_id,
            "request_fingerprint": fingerprint, "uploaded_by": user["id"],
            "uploaded_at": now_iso()
        }
        attachments.append(attachment)
        conn.execute("UPDATE executive_documents SET attachments_json=? WHERE id=?",
                     (json.dumps(attachments, ensure_ascii=False), current["id"]))
        conn.execute(
            "INSERT INTO executive_document_events (company_id, project_id, document_id, event, details, actor_id, actor_name, created_at) "
            "VALUES (?,?,?,'attachment_added',?,?,?,?)",
            (user["company_id"], current["project_id"], current["id"],
             f"Добавлено приложение «{filename}» ({category}), SHA-256 {digest}",
             user["id"], str(user.get("name") or ""), now_iso()))
        log_audit(conn, user, "executive_document_attachment_added", "executive_document",
                  current["id"], f"Приложение: {filename}", project_id=current["project_id"])
    h.send_json({"attachment": attachment, "idempotent": False}, status=201)


@route("GET", r"/api/executive-documents/(?P<did>\d+)/aosr\.docx")
def export_aosr_docx(h, conn, did):
    user = h.require_user(conn, "owner")
    row = _executive_document_row(conn, user, did)
    if row["doc_type"] != "AOSR":
        raise ApiError(400, "Этот экспорт предназначен для АОСР")
    payload = _build_aosr_docx(_executive_document_payload(row), conn, user)
    h.send_response(200)
    h.send_header("Content-Type", "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
    h.send_header("Content-Disposition", f'attachment; filename="AOSR-draft-{row["id"]}.docx"')
    h.send_header("Content-Length", str(len(payload)))
    h.send_header("Cache-Control", "no-store")
    h.send_header("X-Content-Type-Options", "nosniff")
    h.end_headers()
    h.wfile.write(payload)


@route("GET", r"/api/executive-documents/(?P<did>\d+)/aook\.docx")
def export_aook_docx(h, conn, did):
    user = h.require_user(conn, "owner")
    row = _executive_document_row(conn, user, did)
    if row["doc_type"] != "AOOK": raise ApiError(400, "Этот экспорт предназначен для АООК")
    payload = _build_aook_docx(_executive_document_payload(row), conn, user)
    h.send_response(200)
    h.send_header("Content-Type", "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
    h.send_header("Content-Disposition", f'attachment; filename="AOOK-draft-{row["id"]}.docx"')
    h.send_header("Content-Length", str(len(payload))); h.send_header("Cache-Control", "no-store")
    h.send_header("X-Content-Type-Options", "nosniff"); h.end_headers(); h.wfile.write(payload)


def _build_aook_docx(data, conn, user):
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Cm, Pt
    project = conn.execute("SELECT * FROM projects WHERE id=? AND company_id=?", (data["project_id"], user["company_id"])).fetchone()
    company = conn.execute("SELECT * FROM companies WHERE id=?", (user["company_id"],)).fetchone()
    aook = data.get("aook_data") or {}; decision = aook.get("decision") or {}
    doc = Document(); section = doc.sections[0]
    section.top_margin = Cm(1.7); section.bottom_margin = Cm(1.7); section.left_margin = Cm(2); section.right_margin = Cm(1.5)
    doc.styles["Normal"].font.name = "Arial"; doc.styles["Normal"].font.size = Pt(9)
    title = doc.add_heading("АКТ ОСВИДЕТЕЛЬСТВОВАНИЯ ОТВЕТСТВЕННЫХ КОНСТРУКЦИЙ", 0)
    title.alignment = WD_ALIGN_PARAGRAPH.CENTER
    warning = doc.add_paragraph(); warning.alignment = WD_ALIGN_PARAGRAPH.CENTER
    run = warning.add_run("ПРОЕКТ. НЕ ПОДТВЕРЖДАЕТ ФАКТИЧЕСКОЕ ОСВИДЕТЕЛЬСТВОВАНИЕ И НЕ ЯВЛЯЕТСЯ ПОДПИСАННЫМ АКТОМ")
    run.bold = True; run.font.size = Pt(9)
    for label, value in (("Объект", project["name"]), ("Адрес", project["address"]),
                         ("Номер акта", data["doc_number"] or "не присвоен"),
                         ("Дата составления", data["document_date"] or "не указана"),
                         ("Место/участок", data["work_location"])):
        doc.add_paragraph(label + ": " + str(value or "не указано"))
    def sec(n, title_text, value):
        doc.add_heading(str(n) + ". " + title_text, level=2); doc.add_paragraph(str(value or "Сведения не внесены."))
    sec(1, "Предъявленные строительные конструкции и их характеристика", (data["work_name"] + "\n" + aook.get("construction_description", "")).strip())
    sec(2, "Проектная документация, чертежи и разработчики", (data["project_document"] + "\n" + aook.get("project_designers", "")).strip())
    sec(3, "Скрытые работы, влияющие на безопасность конструкций; реквизиты АОСР", aook.get("hidden_works_refs"))
    sec(4, "Материалы, изделия и документы качества/безопасности", aook.get("materials_quality") or data.get("materials_description"))
    sec(5, "Исполнительные схемы, экспертизы, обследования, лабораторные и иные подтверждения", aook.get("supporting_documents") or data.get("quality_documents"))
    sec(6, "Проведённые испытания и опробования; документы, даты и номера", aook.get("tests"))
    sec(7, "Даты начала и окончания работ", "Начало: " + (aook.get("start_date") or "не указано") + "; окончание: " + (aook.get("end_date") or "не указано"))
    sec(8, "Подтверждение соответствия техническим регламентам, нормативным актам и проектной документации", aook.get("compliance"))
    doc.add_heading("9. Решение комиссии", level=2); decisions = []
    if decision.get("use_as_intended"): decisions.append("Использование конструкции по назначению")
    if decision.get("partial_load_percent"): decisions.append("Частичное нагружение: " + str(decision["partial_load_percent"]) + "% проектной нагрузки")
    if decision.get("full_load_conditions"): decisions.append("Полное нагружение при условиях: " + str(decision["full_load_conditions"]))
    if decision.get("subsequent_work"): decisions.append("Разрешение последующих работ: " + str(decision["subsequent_work"]))
    doc.add_paragraph("\n".join(decisions) if decisions else "Решение комиссии не внесено.")
    doc.add_heading("Представители и подписи", level=2)
    doc.add_paragraph("Сведения о застройщике/техническом заказчике, лице, осуществляющем строительство, и строительном контроле указываются ниже по фактическим полномочиям представителей.")
    labels = {"developer":"Застройщик / технический заказчик / ответственное лицо", "builder":"Лицо, осуществляющее строительство", "builder_control":"Строительный контроль подрядчика", "designer":"Представитель проектировщика (если привлечён)", "subcontractor":"Лицо, фактически выполнившее конструкцию"}
    if data["participants"]:
        table = doc.add_table(rows=1, cols=6); table.style = "Table Grid"
        for cell, label in zip(table.rows[0].cells, ("Категория", "ФИО", "Должность", "Организация", "Основание полномочий", "Подпись")): cell.text = label
        for person in data["participants"]:
            cells = table.add_row().cells
            vals = (labels.get(person.get("category"), person.get("category", "")), person.get("name", ""), person.get("position", ""), person.get("organization", ""), person.get("authority", ""), "________________________")
            for cell, value in zip(cells, vals): cell.text = str(value or "")
    else: doc.add_paragraph("Сведения о представителях комиссии не внесены.")
    doc.add_paragraph("Подписи проставляются уполномоченными лицами после фактического освидетельствования.")
    doc.add_paragraph("Дополнительные сведения: " + (aook.get("additional_info") or "не указаны"))
    doc.add_paragraph("Количество экземпляров: " + (aook.get("copies_count") or "не указано"))
    doc.add_paragraph("Приложения: перечень приложенных документов подлежит проверке.")
    section.footer.paragraphs[0].alignment = WD_ALIGN_PARAGRAPH.CENTER
    section.footer.paragraphs[0].add_run("Сформировано CRM «Прораб» · рабочий проект АООК").italic = True
    doc.core_properties.title = "Проект АООК № " + (data["doc_number"] or str(data["id"]))
    output = io.BytesIO(); doc.save(output); return output.getvalue()


def _build_aosr_docx(data, conn, user):
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Cm, Pt

    project = conn.execute("SELECT * FROM projects WHERE id=? AND company_id=?",
                           (data["project_id"], user["company_id"])).fetchone()
    company = conn.execute("SELECT * FROM companies WHERE id=?",
                           (user["company_id"],)).fetchone()
    doc = Document()
    section = doc.sections[0]
    section.top_margin = Cm(1.7)
    section.bottom_margin = Cm(1.7)
    section.left_margin = Cm(2)
    section.right_margin = Cm(1.5)
    normal = doc.styles["Normal"]
    normal.font.name = "Arial"
    normal.font.size = Pt(9)
    title = doc.add_heading("АКТ ОСВИДЕТЕЛЬСТВОВАНИЯ СКРЫТЫХ РАБОТ", 0)
    title.alignment = WD_ALIGN_PARAGRAPH.CENTER
    warning = doc.add_paragraph()
    warning.alignment = WD_ALIGN_PARAGRAPH.CENTER
    run = warning.add_run("ПРОЕКТ. НЕ ПОДТВЕРЖДАЕТ ФАКТИЧЕСКОЕ ОСВИДЕТЕЛЬСТВОВАНИЕ И НЕ ЯВЛЯЕТСЯ ПОДПИСАННЫМ АКТОМ")
    run.bold = True
    run.font.size = Pt(9)
    doc.add_paragraph("Объект: " + str(project["name"] or ""))
    doc.add_paragraph("Адрес объекта: " + str(project["address"] or ""))
    doc.add_paragraph("Лицо, осуществляющее строительство: " + str(company["name"] or ""))
    doc.add_paragraph("Номер акта: " + (data["doc_number"] or "не присвоен"))
    doc.add_paragraph("Дата составления: " + (data["document_date"] or "не указана"))
    doc.add_paragraph("Дата освидетельствования: " + (data["inspection_date"] or "не указана"))
    doc.add_heading("1. Предъявленные скрытые работы", level=2)
    doc.add_paragraph(data["work_name"])
    doc.add_paragraph("Место выполнения: " + data["work_location"])
    doc.add_heading("2. Участники освидетельствования", level=2)
    if data["participants"]:
        table = doc.add_table(rows=1, cols=4)
        table.style = "Table Grid"
        for cell, label in zip(table.rows[0].cells, ("ФИО", "Организация", "Роль", "Основание полномочий")):
            cell.text = label
        for person in data["participants"]:
            cells = table.add_row().cells
            for cell, value in zip(cells, (person["name"], person["organization"],
                                           person["role"], person["authority"])):
                cell.text = value
    else:
        doc.add_paragraph("Состав комиссии не заполнен.")
    doc.add_heading("3. Проектная и рабочая документация", level=2)
    doc.add_paragraph(data["project_document"])
    doc.add_heading("4. Применённые материалы и изделия", level=2)
    doc.add_paragraph(data["materials_description"] or "Сведения не внесены.")
    doc.add_heading("5. Документы, подтверждающие качество", level=2)
    doc.add_paragraph(data["quality_documents"] or "Сведения не внесены.")
    doc.add_heading("6. Результаты освидетельствования", level=2)
    doc.add_paragraph(data["inspection_result"] or "Результат не внесён. Требуется фактическая проверка комиссией.")
    doc.add_heading("7. Возможность производства последующих работ", level=2)
    doc.add_paragraph(data["subsequent_work"] or "Заключение не внесено.")
    doc.add_heading("8. Подписи участников", level=2)
    doc.add_paragraph("Подписи проставляются участниками после фактического освидетельствования.")
    for person in data["participants"]:
        doc.add_paragraph(person["name"] + " (" + person["role"] + "): ____________________")
    if not data["participants"]:
        doc.add_paragraph("Представитель: ____________________ /____________________/")
    doc.add_paragraph("Приложения: перечень и файлы приложений подлежат заполнению и проверке.")
    footer = section.footer.paragraphs[0]
    footer.alignment = WD_ALIGN_PARAGRAPH.CENTER
    footer.add_run("Сформировано CRM «Прораб» · рабочий проект АОСР").italic = True
    doc.core_properties.title = "Проект АОСР № " + (data["doc_number"] or str(data["id"]))
    output = io.BytesIO()
    doc.save(output)
    return output.getvalue()


# ---------- документы ----------

def document_payload(conn, doc_id, user):
    d = conn.execute("SELECT * FROM documents WHERE id=? AND company_id=?",
                     (int(doc_id), user["company_id"])).fetchone()
    if not d:
        raise ApiError(404, "Документ не найден")
    p = dict(conn.execute("SELECT * FROM projects WHERE id=?", (d["project_id"],)).fetchone())
    c = dict(conn.execute("SELECT * FROM companies WHERE id=?", (d["company_id"],)).fetchone())
    # Снимок реквизитов на момент выпуска: поздние правки компании/объекта документ не меняют.
    if d["company_name_snapshot"]:
        c["name"] = d["company_name_snapshot"]
    if d["company_inn_snapshot"]:
        c["inn"] = d["company_inn_snapshot"]
    if d["customer_name_snapshot"]:
        c["customer_name"] = d["customer_name_snapshot"]
    if d["project_name_snapshot"]:
        p["name"] = d["project_name_snapshot"]
    if d["project_address_snapshot"]:
        p["address"] = d["project_address_snapshot"]
    lines = [dict(r) for r in conn.execute(
        "SELECT * FROM document_lines WHERE document_id=? ORDER BY id", (d["id"],))]
    return {"document": dict(d), "project": p, "company": c, "lines": lines,
            "amount_words": amount_in_words(d["total_kop"])}


@route("POST", r"/api/projects/(?P<pid>\d+)/documents")
def create_documents(h, conn, pid):
    user, p = get_project_owner(conn, h, pid)
    body = h.json_body()
    request_id = (body.get("request_id") or "").strip()
    if not re.match(r"^[A-Za-z0-9\-_]{8,64}$", request_id):
        raise ApiError(400, "Нужен идентификатор запроса (request_id)")
    lines_in = body.get("lines") or []
    if not lines_in:
        raise ApiError(400, "Выберите хотя бы одну принятую работу")
    raw_period_start = str(body.get("period_start") or "").strip()
    raw_period_end = str(body.get("period_end") or "").strip()
    if bool(raw_period_start) != bool(raw_period_end):
        raise ApiError(400, "Укажите обе границы отчётного периода или оставьте обе пустыми")
    period_start = valid_date_str(raw_period_start, "Начало отчётного периода") if raw_period_start else None
    period_end = valid_date_str(raw_period_end, "Окончание отчётного периода") if raw_period_end else None
    if period_start and period_end and period_start > period_end:
        raise ApiError(400, "Начало отчётного периода не может быть позже окончания")
    with _write_lock:
        conn.execute("BEGIN IMMEDIATE")
        try:
            # Сохраняем отпечаток исходного набора строк: один request_id
            # не должен подтверждать повтор с другим составом или ставками.
            fingerprint_payload = (lines_in if not period_start else {
                "lines": lines_in, "period_start": period_start, "period_end": period_end,
            })
            request_fingerprint = hashlib.sha256(json.dumps(
                fingerprint_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode("utf-8")).hexdigest()
            existing = conn.execute("SELECT * FROM doc_batches WHERE request_id=?",
                                    (request_id,)).fetchone()
            if existing:
                # request_id глобально уникален; чужой объект и изменённый payload — конфликт.
                if existing["project_id"] != p["id"]:
                    raise ApiError(409, "Этот идентификатор запроса уже использован")
                stored_fingerprint = existing["request_fingerprint"] if "request_fingerprint" in existing.keys() else None
                if stored_fingerprint and stored_fingerprint != request_fingerprint:
                    raise ApiError(409, "Этот request_id уже использован для другого состава документов")
                docs = [dict(r) for r in conn.execute(
                    "SELECT * FROM documents WHERE batch_id=? ORDER BY id", (existing["id"],))]
                conn.execute("ROLLBACK")
                h.send_json({"documents": docs, "idempotent": True,
                             "message": "Этот запрос уже обработан: документы не созданы повторно."})
                return
            prepared = []
            seen = set()
            for ln in lines_in:
                rid = ln.get("report_id")
                if rid in seen:
                    raise ApiError(400, "Отчёт указан дважды")
                seen.add(rid)
                r = conn.execute(
                    "SELECT r.*, COALESCE(r.accepted_name_snapshot, e.name) item_name, "
                    "COALESCE(r.accepted_unit_snapshot, e.unit) unit, "
                    "COALESCE(r.accepted_price_kop, e.price_kop) estimate_price_kop "
                    "FROM reports r JOIN tasks t ON t.id=r.task_id "
                    "JOIN estimate_items e ON e.id=t.estimate_item_id "
                    "WHERE r.id=? AND t.project_id=?", (rid, p["id"])).fetchone()
                if not r:
                    raise ApiError(400, "Отчёт не найден на этом объекте")
                if r["status"] != "accepted":
                    raise ApiError(409, f"Отчёт №{r['id']} не принят — выставлять можно только принятые работы")
                qty = (r["accepted_milli"] or 0) - r["invoiced_milli"]
                if qty <= 0:
                    raise ApiError(409, f"Работа «{r['item_name']}» (отчёт №{r['id']}) уже полностью выставлена")
                raw_price = ln.get("price")
                price = price_to_kop(raw_price, "Ставка") if raw_price not in (None, "") \
                    else r["estimate_price_kop"]
                prepared.append({"report": r, "qty_milli": qty, "price_kop": price,
                                 "amount_kop": line_amount_kop(qty, price)})
            total = sum(x["amount_kop"] for x in prepared)
            created = now_iso()
            cur = conn.execute("INSERT INTO doc_batches (project_id, request_id, created_at, request_fingerprint) "
                               "VALUES (?,?,?,?)", (p["id"], request_id, created, request_fingerprint))
            batch_id = cur.lastrowid
            comp = conn.execute("SELECT * FROM companies WHERE id=?",
                                (p["company_id"],)).fetchone()
            docs = []
            for kind, prefix in (("act", "АКТ"), ("invoice", "СЧЁТ")):
                # Номер — следующий после максимального существующего (в т.ч. аннулированного):
                # COUNT()+1 переиспользовал бы номер после удаления/сторно.
                mx = conn.execute(
                    "SELECT MAX(CAST(substr(number, instr(number,'-')+1) AS INTEGER)) m FROM documents "
                    "WHERE company_id=? AND kind=?", (p["company_id"], kind)).fetchone()["m"]
                n = (int(mx) if mx is not None else 0) + 1
                number = f"{prefix}-{n:04d}"
                cur = conn.execute("INSERT INTO documents (batch_id, company_id, project_id, kind,"
                                   " number, total_kop, created_at, period_start, period_end, company_name_snapshot,"
                                   " company_inn_snapshot, customer_name_snapshot,"
                                   " project_name_snapshot, project_address_snapshot)"
                                   " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                   (batch_id, p["company_id"], p["id"], kind, number, total, created,
                                    period_start, period_end, comp["name"], comp["inn"], comp["customer_name"],
                                    p["name"], p["address"]))
                doc_id = cur.lastrowid
                for x in prepared:
                    r = x["report"]
                    conn.execute("INSERT INTO document_lines (document_id, report_id, description,"
                                 " unit, qty_milli, price_kop, amount_kop) VALUES (?,?,?,?,?,?,?)",
                                 (doc_id, r["id"], r["item_name"], r["unit"],
                                  x["qty_milli"], x["price_kop"], x["amount_kop"]))
                docs.append({"id": doc_id, "kind": kind, "number": number, "total_kop": total,
                             "period_start": period_start, "period_end": period_end})
            for x in prepared:
                conn.execute("UPDATE reports SET invoiced_milli=accepted_milli WHERE id=?",
                             (x["report"]["id"],))
            price_changes = [
                f"отчёт №{x['report']['id']}: ставка при приёмке "
                f"{fmt_money(x['report']['estimate_price_kop'])}, ставка документа "
                f"{fmt_money(x['price_kop'])}, отклонение "
                f"{fmt_signed_money(x['amount_kop'] - line_amount_kop(x['qty_milli'], x['report']['estimate_price_kop']))}"
                for x in prepared
                if x["price_kop"] != x["report"]["estimate_price_kop"]
            ]
            audit_details = f"Акт и счёт на {fmt_money(total)}: строк {len(prepared)}"
            if price_changes:
                audit_details += ". Ручное изменение ставок: " + "; ".join(price_changes)
            log_audit(conn, user, "documents_created", "batch", batch_id,
                      audit_details, project_id=p["id"])
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    h.send_json({"documents": docs, "idempotent": False})


@route("GET", r"/api/documents/(?P<did>\d+)")
def get_document(h, conn, did):
    user = h.require_user(conn, "owner")
    h.send_json(document_payload(conn, did, user))


def _document_owner_row(conn, user, did):
    d = conn.execute("SELECT * FROM documents WHERE id=? AND company_id=?",
                     (int(did), user["company_id"])).fetchone()
    if not d:
        raise ApiError(404, "Документ не найден")
    return d


def _invoice_paid_kop(conn, document_id):
    """Сумма погашения счёта: реальные платежи плюс зачтённые авансы."""
    direct = conn.execute(
        "SELECT COALESCE(SUM(amount_kop),0) s FROM invoice_payments WHERE document_id=?",
        (int(document_id),)).fetchone()["s"]
    allocated = conn.execute(
        "SELECT COALESCE(SUM(a.amount_kop - COALESCE((SELECT SUM(rv.amount_kop) "
        "FROM customer_advance_allocation_reversals rv WHERE rv.allocation_id=a.id),0)),0) s "
        "FROM customer_advance_allocations a WHERE a.invoice_document_id=?",
        (int(document_id),)).fetchone()["s"]
    return int(direct) + int(allocated)


def _payment_status(d, paid_kop):
    if ("status" in d.keys() if hasattr(d, "keys") else d.get("status")) == "voided":
        return "voided"
    if d["kind"] != "invoice":
        return "issued"
    if paid_kop >= d["total_kop"] and d["total_kop"] > 0:
        return "paid"
    return "partial" if paid_kop > 0 else "issued"


@route("GET", r"/api/documents/(?P<did>\d+)/payments")
def list_payments(h, conn, did):
    user = h.require_user(conn, "owner")
    d = _document_owner_row(conn, user, did)
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM invoice_payments WHERE document_id=? ORDER BY paid_date, id", (d["id"],))]
    direct_paid = sum(r["amount_kop"] for r in rows)
    advance_allocations = [dict(r) for r in conn.execute(
        "SELECT a.*, ca.receipt_date, a.amount_kop - COALESCE((SELECT SUM(rv.amount_kop) "
        "FROM customer_advance_allocation_reversals rv WHERE rv.allocation_id=a.id),0) net_amount_kop "
        "FROM customer_advance_allocations a JOIN customer_advances ca ON ca.id=a.advance_id "
        "WHERE a.invoice_document_id=? ORDER BY a.allocated_date, a.id", (d["id"],))]
    for allocation in advance_allocations:
        reversals = [dict(r) for r in conn.execute(
            "SELECT amount_kop, reversal_date, reason FROM customer_advance_allocation_reversals "
            "WHERE allocation_id=? AND company_id=? ORDER BY reversal_date, id",
            (allocation["id"], user["company_id"]))]
        allocation["reversals"] = reversals
        allocation["reversed_kop"] = sum(int(r["amount_kop"]) for r in reversals)
    advance_paid = sum(r["net_amount_kop"] for r in advance_allocations)
    paid = direct_paid + advance_paid
    debt = (int(d["total_kop"] - paid)
            if d["kind"] == "invoice" and ("status" not in d.keys() or d["status"] != "voided")
            else 0)
    h.send_json({"payments": rows, "advance_allocations": advance_allocations,
                 "direct_paid_kop": direct_paid, "advance_allocated_kop": advance_paid,
                 "paid_kop": paid, "debt_kop": debt,
                 "payment_status": _payment_status(d, paid)})


@route("POST", r"/api/documents/(?P<did>\d+)/payments")
def add_payment(h, conn, did):
    user = h.require_user(conn, "owner")
    d = _document_owner_row(conn, user, did)
    if d["kind"] != "invoice":
        raise ApiError(400, "Оплаты вносятся только по счёту")
    if "status" in d.keys() and d["status"] == "voided":
        raise ApiError(409, "Счёт аннулирован: оплаты не принимаются")
    body = h.json_body()
    # Сумма — строкой в рублях (как ставки в остальном API) или готовыми копейками amount_kop.
    if body.get("amount_kop") not in (None, ""):
        raw_amount_kop = body["amount_kop"]
        # Не допускаем int(1000.9) -> 1000 и int(True) -> 1:
        # копейки должны поступать целым JSON-числом либо строкой цифр.
        if type(raw_amount_kop) is int:
            amount_kop = raw_amount_kop
        elif isinstance(raw_amount_kop, str) and re.fullmatch(r"[0-9]+", raw_amount_kop.strip()):
            amount_kop = int(raw_amount_kop.strip())
        else:
            raise ApiError(400, "Сумма в копейках должна быть целым положительным числом")
    else:
        amount_kop = price_to_kop(body.get("amount"), "Сумма оплаты")
    if amount_kop <= 0:
        raise ApiError(400, "Сумма оплаты должна быть больше нуля")
    paid_date = valid_date_str(body.get("paid_date"), "Дата оплаты")
    method = str(body.get("method") or "bank").strip()
    if method not in ("bank", "cash", "card"):
        raise ApiError(400, "Способ оплаты: банк, наличные или карта")
    comment = str(body.get("comment") or "").strip()[:300]
    request_id = str(body.get("request_id") or "").strip()
    if not re.match(r"^[A-Za-z0-9_-]{8,64}$", request_id):
        raise ApiError(400, "Нужен request_id длиной 8–64 символа для защиты от повторной оплаты")
    with _write_lock:
        conn.execute("BEGIN IMMEDIATE")
        try:
            existing = conn.execute(
                "SELECT * FROM invoice_payments WHERE company_id=? AND request_id=?",
                (user["company_id"], request_id)).fetchone()
            if existing:
                same_request = (
                    existing["created_by"] == user["id"]
                    and existing["document_id"] == d["id"]
                    and existing["amount_kop"] == amount_kop
                    and existing["paid_date"] == paid_date
                    and existing["method"] == method
                    and existing["comment"] == comment
                )
                if not same_request:
                    raise ApiError(409, "Этот request_id уже использован для другой оплаты")
                paid_total = _invoice_paid_kop(conn, d["id"])
                conn.execute("ROLLBACK")
                h.send_json({"id": existing["id"], "paid_kop": int(paid_total),
                             "debt_kop": int(d["total_kop"] - paid_total),
                             "payment_status": _payment_status(d, int(paid_total)),
                             "idempotent": True})
                return
            cur_d = conn.execute("SELECT status, total_kop FROM documents WHERE id=?", (d["id"],)).fetchone()
            if cur_d["status"] == "voided":
                raise ApiError(409, "Счёт аннулирован: оплаты не принимаются")
            already = _invoice_paid_kop(conn, d["id"])
            if already + amount_kop > cur_d["total_kop"]:
                raise ApiError(400, "Сумма оплат превышает сумму счёта")
            cur = conn.execute(
                "INSERT INTO invoice_payments (company_id, document_id, amount_kop, paid_date, method, comment, created_by, created_at, request_id) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (user["company_id"], d["id"], amount_kop, paid_date, method, comment,
                 user["id"], now_iso(), request_id))
            log_audit(conn, user, "payment_created", "document", d["id"],
                      f"{fmt_money(amount_kop)} по счёту {d['number']}", project_id=d["project_id"])
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    paid_total = _invoice_paid_kop(conn, d["id"])
    h.send_json({"id": cur.lastrowid, "paid_kop": int(paid_total),
                 "debt_kop": int(d["total_kop"] - paid_total),
                 "payment_status": _payment_status(d, int(paid_total))}, status=201)



# ---------- авансы заказчика ----------
def _customer_advance_project(conn, user, pid, allow_archived=False):
    project = conn.execute(
        "SELECT * FROM projects WHERE id=? AND company_id=?",
        (int(pid), user["company_id"])).fetchone()
    if not project:
        raise ApiError(404, "Объект не найден")
    if project["archived_at"] and not allow_archived:
        raise ApiError(409, "Архивный объект доступен только для чтения")
    return project


def _customer_advance_row(conn, user, aid):
    row = conn.execute(
        "SELECT * FROM customer_advances WHERE id=? AND company_id=?",
        (int(aid), user["company_id"])).fetchone()
    if not row:
        raise ApiError(404, "Аванс не найден")
    return row


def _amount_kop_from_body(body, label):
    raw = body.get("amount_kop")
    if raw not in (None, ""):
        if type(raw) is int:
            value = raw
        elif isinstance(raw, str) and re.fullmatch(r"[0-9]+", raw.strip()):
            value = int(raw.strip())
        else:
            raise ApiError(400, "Сумма в копейках должна быть целым положительным числом")
        if value <= 0:
            raise ApiError(400, f"{label} должна быть больше нуля")
        if value > MAX_PRICE_KOP:
            raise ApiError(400, f"{label} превышает допустимый предел")
        return value
    value = price_to_kop(body.get("amount"), label)
    if value <= 0:
        raise ApiError(400, f"{label} должна быть больше нуля")
    return value


def _advance_available_kop(conn, advance_id):
    row = conn.execute(
        "SELECT a.amount_kop "
        "- COALESCE((SELECT SUM(x.amount_kop - COALESCE((SELECT SUM(rv.amount_kop) "
        "FROM customer_advance_allocation_reversals rv WHERE rv.allocation_id=x.id),0)) "
        "FROM customer_advance_allocations x WHERE x.advance_id=a.id),0) "
        "- COALESCE((SELECT SUM(r.amount_kop) FROM customer_advance_refunds r WHERE r.advance_id=a.id),0) available "
        "FROM customer_advances a WHERE a.id=?", (int(advance_id),)).fetchone()
    return int(row["available"] or 0)


def _project_payment_ledger_payload(conn, company_id, project_id):
    rows = []
    for row in conn.execute(
            "SELECT ip.id, ip.paid_date event_date, ip.amount_kop, ip.method, ip.comment, "
            "d.id invoice_id, d.number invoice_number, u.name actor_name "
            "FROM invoice_payments ip JOIN documents d ON d.id=ip.document_id "
            "LEFT JOIN users u ON u.id=ip.created_by "
            "WHERE ip.company_id=? AND d.company_id=? AND d.project_id=? "
            "ORDER BY ip.paid_date, ip.id",
            (company_id, company_id, project_id)):
        rows.append({
            "event_id": f"payment:{row['id']}", "event_type": "direct_payment",
            "event_label": "Прямая оплата счёта", "event_date": row["event_date"],
            "amount_kop": int(row["amount_kop"]), "cash_flow": True,
            "invoice_id": int(row["invoice_id"]), "invoice_number": row["invoice_number"],
            "advance_id": None, "method": row["method"], "comment": row["comment"],
            "actor_name": row["actor_name"] or "",
        })

    for row in conn.execute(
            "SELECT a.id, a.receipt_date event_date, a.amount_kop, a.method, a.comment, "
            "a.created_by_name actor_name FROM customer_advances a "
            "WHERE a.company_id=? AND a.project_id=? ORDER BY a.receipt_date, a.id",
            (company_id, project_id)):
        rows.append({
            "event_id": f"advance:{row['id']}", "event_type": "advance_received",
            "event_label": "Поступил аванс заказчика", "event_date": row["event_date"],
            "amount_kop": int(row["amount_kop"]), "cash_flow": True,
            "invoice_id": None, "invoice_number": "", "advance_id": int(row["id"]),
            "method": row["method"], "comment": row["comment"],
            "actor_name": row["actor_name"] or "",
        })

    for row in conn.execute(
            "SELECT r.id, r.refund_date event_date, r.amount_kop, r.method, r.comment, "
            "r.advance_id, r.created_by_name actor_name FROM customer_advance_refunds r "
            "WHERE r.company_id=? AND r.project_id=? ORDER BY r.refund_date, r.id",
            (company_id, project_id)):
        rows.append({
            "event_id": f"refund:{row['id']}", "event_type": "advance_refund",
            "event_label": "Возврат аванса заказчику", "event_date": row["event_date"],
            "amount_kop": -int(row["amount_kop"]), "cash_flow": True,
            "invoice_id": None, "invoice_number": "", "advance_id": int(row["advance_id"]),
            "method": row["method"], "comment": row["comment"],
            "actor_name": row["actor_name"] or "",
        })

    for row in conn.execute(
            "SELECT a.id, a.allocated_date event_date, a.amount_kop, a.comment, "
            "a.advance_id, a.invoice_document_id invoice_id, d.number invoice_number, "
            "a.created_by_name actor_name FROM customer_advance_allocations a "
            "JOIN documents d ON d.id=a.invoice_document_id "
            "WHERE a.company_id=? AND a.project_id=? AND d.company_id=? AND d.project_id=? "
            "ORDER BY a.allocated_date, a.id",
            (company_id, project_id, company_id, project_id)):
        rows.append({
            "event_id": f"allocation:{row['id']}", "event_type": "advance_allocation",
            "event_label": "Зачёт аванса в счёт", "event_date": row["event_date"],
            "amount_kop": int(row["amount_kop"]), "cash_flow": False,
            "invoice_id": int(row["invoice_id"]), "invoice_number": row["invoice_number"],
            "advance_id": int(row["advance_id"]), "method": "",
            "comment": row["comment"], "actor_name": row["actor_name"] or "",
        })

    for row in conn.execute(
            "SELECT rv.id, rv.reversal_date event_date, rv.amount_kop, rv.reason comment, "
            "a.advance_id, a.invoice_document_id invoice_id, d.number invoice_number, "
            "rv.created_by_name actor_name FROM customer_advance_allocation_reversals rv "
            "JOIN customer_advance_allocations a ON a.id=rv.allocation_id "
            "JOIN documents d ON d.id=a.invoice_document_id "
            "WHERE rv.company_id=? AND rv.project_id=? AND a.company_id=? AND d.company_id=? "
            "AND d.project_id=? ORDER BY rv.reversal_date, rv.id",
            (company_id, project_id, company_id, company_id, project_id)):
        rows.append({
            "event_id": f"reversal:{row['id']}", "event_type": "allocation_reversal",
            "event_label": "Сторно зачёта аванса", "event_date": row["event_date"],
            "amount_kop": -int(row["amount_kop"]), "cash_flow": False,
            "invoice_id": int(row["invoice_id"]), "invoice_number": row["invoice_number"],
            "advance_id": int(row["advance_id"]), "method": "",
            "comment": row["comment"], "actor_name": row["actor_name"] or "",
        })

    rows.sort(key=lambda item: (item["event_date"], item["event_id"]), reverse=True)
    direct_paid = sum(r["amount_kop"] for r in rows if r["event_type"] == "direct_payment")
    advance_received = sum(r["amount_kop"] for r in rows if r["event_type"] == "advance_received")
    advance_refunded = -sum(r["amount_kop"] for r in rows if r["event_type"] == "advance_refund")
    allocation_net = sum(r["amount_kop"] for r in rows
                         if r["event_type"] in ("advance_allocation", "allocation_reversal"))
    cash_received = direct_paid + advance_received
    return {
        "rows": rows,
        "totals": {
            "direct_paid_kop": direct_paid,
            "advance_received_kop": advance_received,
            "cash_received_kop": cash_received,
            "advance_refunded_kop": advance_refunded,
            "cash_net_kop": cash_received - advance_refunded,
            "advance_allocated_net_kop": allocation_net,
            "invoice_applied_kop": direct_paid + allocation_net,
        },
    }


@route("GET", r"/api/projects/(?P<pid>\d+)/payment-ledger")
def project_payment_ledger(h, conn, pid):
    user = h.require_user(conn, "owner")
    project = _customer_advance_project(conn, user, pid, allow_archived=True)
    payload = _project_payment_ledger_payload(
        conn, int(user["company_id"]), int(project["id"]))
    h.send_json(payload)


def _csv_safe_text(value):
    text = str(value or "")
    if text.lstrip().startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + text
    return text


@route("GET", r"/api/projects/(?P<pid>\d+)/payment-ledger/export\.csv")
def export_project_payment_ledger(h, conn, pid):
    user = h.require_user(conn, "owner")
    project = _customer_advance_project(conn, user, pid, allow_archived=True)
    payload = _project_payment_ledger_payload(
        conn, int(user["company_id"]), int(project["id"]))
    query = parse_qs(urlparse(h.path).query)
    date_from = (query.get("from") or [""])[0].strip()
    date_to = (query.get("to") or [""])[0].strip()
    event_type = (query.get("type") or [""])[0].strip()
    allowed_event_types = {
        "direct_payment", "advance_received", "advance_refund",
        "advance_allocation", "allocation_reversal",
    }
    if event_type and event_type not in allowed_event_types:
        raise ApiError(400, "Неизвестный тип операции для экспорта")
    for label, value in (("Начальная дата", date_from), ("Конечная дата", date_to)):
        if value:
            try:
                datetime.strptime(value, "%Y-%m-%d")
            except ValueError:
                raise ApiError(400, f"{label} должна быть в формате ГГГГ-ММ-ДД")
    if date_from and date_to and date_from > date_to:
        raise ApiError(400, "Начальная дата не может быть позже конечной")
    rows = [row for row in payload["rows"]
            if (not date_from or row["event_date"] >= date_from)
            and (not date_to or row["event_date"] <= date_to)
            and (not event_type or row["event_type"] == event_type)]
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, delimiter=";", lineterminator="\r\n")
    writer.writerow([
        "Дата", "Операция", "Тип события", "Документ", "Аванс №",
        "Денежное движение", "Способ оплаты", "Сумма, ₽",
        "Комментарий", "Оформил", "ID события",
    ])
    method_labels = {"bank": "Банк", "cash": "Наличные", "card": "Карта", "other": "Другое"}
    for row in rows:
        amount = int(row["amount_kop"])
        sign = "-" if amount < 0 else ""
        rub, kop = divmod(abs(amount), 100)
        writer.writerow([
            row["event_date"], _csv_safe_text(row["event_label"]),
            row["event_type"],
            _csv_safe_text(("Счёт " + str(row["invoice_number"])) if row["invoice_number"] else ""),
            row["advance_id"] or "",
            "Да" if row["cash_flow"] else "Нет",
            method_labels.get(row["method"], row["method"] or ""),
            f"{sign}{rub},{kop:02d}",
            _csv_safe_text(row["comment"]), _csv_safe_text(row["actor_name"]),
            _csv_safe_text(row["event_id"]),
        ])
    data = buf.getvalue().encode("utf-8-sig")
    h.send_response(200)
    h.send_header("Content-Type", "text/csv; charset=utf-8")
    h.send_header("Content-Disposition",
                  f'attachment; filename="payment-ledger-{project["id"]}.csv"')
    h.send_header("Content-Length", str(len(data)))
    h.send_header("Cache-Control", "no-store")
    h.send_header("X-Content-Type-Options", "nosniff")
    h.end_headers()
    h.wfile.write(data)


@route("GET", r"/api/projects/(?P<pid>\d+)/customer-advances")
def list_customer_advances(h, conn, pid):
    user = h.require_user(conn, "owner")
    project = _customer_advance_project(conn, user, pid, allow_archived=True)
    advances = [dict(r) for r in conn.execute(
        "SELECT a.*, "
        "COALESCE((SELECT SUM(x.amount_kop - COALESCE((SELECT SUM(rv.amount_kop) "
        "FROM customer_advance_allocation_reversals rv WHERE rv.allocation_id=x.id),0)) "
        "FROM customer_advance_allocations x WHERE x.advance_id=a.id),0) allocated_kop, "
        "COALESCE((SELECT SUM(r.amount_kop) FROM customer_advance_refunds r WHERE r.advance_id=a.id),0) refunded_kop "
        "FROM customer_advances a WHERE a.company_id=? AND a.project_id=? "
        "ORDER BY a.receipt_date DESC, a.id DESC",
        (user["company_id"], project["id"]))]
    for row in advances:
        row["available_kop"] = int(row["amount_kop"] - row["allocated_kop"] - row["refunded_kop"])
    allocations = [dict(r) for r in conn.execute(
        "SELECT x.*, d.number invoice_number, d.total_kop invoice_total_kop, "
        "COALESCE((SELECT SUM(rv.amount_kop) FROM customer_advance_allocation_reversals rv "
        "WHERE rv.allocation_id=x.id),0) reversed_kop "
        "FROM customer_advance_allocations x JOIN documents d ON d.id=x.invoice_document_id "
        "WHERE x.company_id=? AND x.project_id=? ORDER BY x.allocated_date DESC, x.id DESC",
        (user["company_id"], project["id"]))]
    for allocation in allocations:
        allocation["net_amount_kop"] = int(allocation["amount_kop"] - allocation["reversed_kop"])
    reversals = [dict(r) for r in conn.execute(
        "SELECT rv.*, a.invoice_document_id, d.number invoice_number "
        "FROM customer_advance_allocation_reversals rv "
        "JOIN customer_advance_allocations a ON a.id=rv.allocation_id "
        "JOIN documents d ON d.id=a.invoice_document_id "
        "WHERE rv.company_id=? AND rv.project_id=? ORDER BY rv.reversal_date DESC, rv.id DESC",
        (user["company_id"], project["id"]))]
    refunds = [dict(r) for r in conn.execute(
        "SELECT * FROM customer_advance_refunds WHERE company_id=? AND project_id=? "
        "ORDER BY refund_date DESC, id DESC", (user["company_id"], project["id"]))]
    received = sum(r["amount_kop"] for r in advances)
    allocated = sum(r["net_amount_kop"] for r in allocations)
    refunded = sum(r["amount_kop"] for r in refunds)
    h.send_json({
        "advances": advances, "allocations": allocations, "allocation_reversals": reversals, "refunds": refunds,
        "received_total_kop": received, "allocated_total_kop": allocated,
        "refunded_total_kop": refunded,
        "available_total_kop": received - allocated - refunded,
    })


@route("POST", r"/api/projects/(?P<pid>\d+)/customer-advances")
def create_customer_advance(h, conn, pid):
    user = h.require_user(conn, "owner")
    project = _customer_advance_project(conn, user, pid)
    body = h.json_body()
    receipt_date = valid_date_str(body.get("receipt_date"), "Дата поступления")
    amount_kop = _amount_kop_from_body(body, "Сумма аванса")
    method = str(body.get("method") or "bank").strip()
    if method not in ("bank", "cash", "card", "other"):
        raise ApiError(400, "Способ поступления: банк, наличные, карта или другое")
    comment = str(body.get("comment") or "").strip()
    if len(comment) > 500:
        raise ApiError(400, "Комментарий не должен превышать 500 символов")
    request_id = str(body.get("request_id") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", request_id):
        raise ApiError(400, "Нужен request_id длиной 8–64 символа")
    fingerprint = hashlib.sha256(json.dumps({
        "project_id": int(project["id"]), "receipt_date": receipt_date,
        "amount_kop": amount_kop, "method": method, "comment": comment,
    }, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    with write_transaction(conn):
        current = _customer_advance_project(conn, user, pid)
        existing = conn.execute(
            "SELECT * FROM customer_advances WHERE company_id=? AND request_id=?",
            (user["company_id"], request_id)).fetchone()
        if existing:
            if existing["created_by"] != user["id"] or existing["request_fingerprint"] != fingerprint:
                raise ApiError(409, "Этот request_id уже использован для другой записи")
            h.send_json({"id": existing["id"], "amount_kop": existing["amount_kop"], "idempotent": True})
            return
        cur = conn.execute(
            "INSERT INTO customer_advances (company_id, project_id, receipt_date, amount_kop, method, "
            "comment, created_by, created_by_name, created_at, request_id, request_fingerprint) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (user["company_id"], current["id"], receipt_date, amount_kop, method, comment,
             user["id"], user.get("name", ""), now_iso(), request_id, fingerprint))
        log_audit(conn, user, "customer_advance_received", "customer_advance", cur.lastrowid,
                  f"Поступил аванс {fmt_money(amount_kop)}", project_id=current["id"])
    h.send_json({"id": cur.lastrowid, "amount_kop": amount_kop, "available_kop": amount_kop}, status=201)


@route("POST", r"/api/customer-advances/(?P<aid>\d+)/allocations")
def allocate_customer_advance(h, conn, aid):
    user = h.require_user(conn, "owner")
    advance = _customer_advance_row(conn, user, aid)
    body = h.json_body()
    invoice_id = body.get("invoice_document_id")
    if type(invoice_id) is not int or invoice_id <= 0:
        raise ApiError(400, "Укажите счёт для зачёта аванса")
    amount_kop = _amount_kop_from_body(body, "Сумма зачёта")
    allocated_date = valid_date_str(body.get("allocated_date"), "Дата зачёта")
    comment = str(body.get("comment") or "").strip()
    if len(comment) > 500:
        raise ApiError(400, "Комментарий не должен превышать 500 символов")
    request_id = str(body.get("request_id") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", request_id):
        raise ApiError(400, "Нужен request_id длиной 8–64 символа")
    fingerprint = hashlib.sha256(json.dumps({
        "advance_id": int(advance["id"]), "invoice_document_id": invoice_id,
        "amount_kop": amount_kop, "allocated_date": allocated_date, "comment": comment,
    }, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    with write_transaction(conn):
        current = _customer_advance_row(conn, user, aid)
        project = _customer_advance_project(conn, user, current["project_id"])
        existing = conn.execute(
            "SELECT * FROM customer_advance_allocations WHERE company_id=? AND request_id=?",
            (user["company_id"], request_id)).fetchone()
        if existing:
            if existing["created_by"] != user["id"] or existing["request_fingerprint"] != fingerprint:
                raise ApiError(409, "Этот request_id уже использован для другого зачёта")
            paid = _invoice_paid_kop(conn, invoice_id)
            invoice = conn.execute("SELECT total_kop FROM documents WHERE id=?", (invoice_id,)).fetchone()
            h.send_json({"id": existing["id"], "idempotent": True, "paid_kop": paid,
                         "debt_kop": max(0, int(invoice["total_kop"]) - paid)})
            return
        invoice = conn.execute(
            "SELECT * FROM documents WHERE id=? AND company_id=? AND project_id=?",
            (invoice_id, user["company_id"], project["id"])).fetchone()
        if not invoice:
            raise ApiError(404, "Счёт на этом объекте не найден")
        if invoice["kind"] != "invoice":
            raise ApiError(400, "Зачёт аванса возможен только в счёт")
        if invoice["status"] != "issued":
            raise ApiError(409, "Аннулированный счёт нельзя оплачивать")
        available = _advance_available_kop(conn, current["id"])
        if amount_kop > available:
            raise ApiError(400, "Сумма зачёта превышает незачтённый остаток аванса")
        already = _invoice_paid_kop(conn, invoice_id)
        if already + amount_kop > int(invoice["total_kop"]):
            raise ApiError(400, "Сумма зачёта превышает остаток задолженности по счёту")
        cur = conn.execute(
            "INSERT INTO customer_advance_allocations (company_id, project_id, advance_id, "
            "invoice_document_id, amount_kop, allocated_date, comment, created_by, created_by_name, "
            "created_at, request_id, request_fingerprint) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (user["company_id"], project["id"], current["id"], invoice_id, amount_kop,
             allocated_date, comment, user["id"], user.get("name", ""), now_iso(), request_id, fingerprint))
        log_audit(conn, user, "customer_advance_allocated", "customer_advance", current["id"],
                  f"Зачтено {fmt_money(amount_kop)} в счёт {invoice['number']}",
                  project_id=project["id"])
        paid = already + amount_kop
    h.send_json({"id": cur.lastrowid, "paid_kop": paid,
                 "debt_kop": int(invoice["total_kop"]) - paid,
                 "advance_available_kop": available - amount_kop}, status=201)


@route("POST", r"/api/customer-advance-allocations/(?P<allocation_id>\d+)/reverse")
def reverse_customer_advance_allocation(h, conn, allocation_id):
    user = h.require_user(conn, "owner")
    body = h.json_body()
    reason = str(body.get("reason") or "").strip()
    if not reason:
        raise ApiError(400, "Укажите причину сторно зачёта")
    if len(reason) > 500:
        raise ApiError(400, "Причина сторно не должна превышать 500 символов")
    reversal_date = valid_date_str(body.get("reversal_date"), "Дата сторно")
    amount_kop = _amount_kop_from_body(body, "Сумма сторно")
    request_id = str(body.get("request_id") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", request_id):
        raise ApiError(400, "Нужен request_id длиной 8–64 символа")
    fingerprint = hashlib.sha256(json.dumps({
        "allocation_id": int(allocation_id), "amount_kop": amount_kop,
        "reversal_date": reversal_date, "reason": reason,
    }, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    with write_transaction(conn):
        existing = conn.execute(
            "SELECT * FROM customer_advance_allocation_reversals WHERE company_id=? AND request_id=?",
            (user["company_id"], request_id)).fetchone()
        if existing:
            if existing["created_by"] != user["id"] or existing["request_fingerprint"] != fingerprint:
                raise ApiError(409, "Этот request_id уже использован для другого сторно")
            allocation = conn.execute(
                "SELECT * FROM customer_advance_allocations WHERE id=? AND company_id=?",
                (int(allocation_id), user["company_id"])).fetchone()
            if not allocation:
                raise ApiError(404, "Зачёт аванса не найден")
            paid = _invoice_paid_kop(conn, allocation["invoice_document_id"])
            invoice = conn.execute(
                "SELECT total_kop FROM documents WHERE id=?", (allocation["invoice_document_id"],)).fetchone()
            h.send_json({"id": existing["id"], "idempotent": True, "paid_kop": paid,
                         "debt_kop": max(0, int(invoice["total_kop"]) - paid),
                         "advance_available_kop": _advance_available_kop(conn, allocation["advance_id"])})
            return
        allocation = conn.execute(
            "SELECT a.*, d.total_kop invoice_total_kop, d.number invoice_number, d.status invoice_status "
            "FROM customer_advance_allocations a JOIN documents d ON d.id=a.invoice_document_id "
            "WHERE a.id=? AND a.company_id=? AND d.company_id=?",
            (int(allocation_id), user["company_id"], user["company_id"])).fetchone()
        if not allocation:
            raise ApiError(404, "Зачёт аванса не найден")
        project = _customer_advance_project(conn, user, allocation["project_id"])
        if allocation["invoice_status"] != "issued":
            raise ApiError(409, "Сторно зачёта по аннулированному счёту запрещено")
        reversed_kop = conn.execute(
            "SELECT COALESCE(SUM(amount_kop),0) s FROM customer_advance_allocation_reversals "
            "WHERE allocation_id=?", (allocation["id"],)).fetchone()["s"]
        remaining_kop = int(allocation["amount_kop"]) - int(reversed_kop)
        if amount_kop > remaining_kop:
            raise ApiError(400, "Сумма сторно превышает не сторнированный остаток зачёта")
        cur = conn.execute(
            "INSERT INTO customer_advance_allocation_reversals "
            "(company_id, project_id, allocation_id, amount_kop, reversal_date, reason, "
            "created_by, created_by_name, created_at, request_id, request_fingerprint) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (user["company_id"], project["id"], allocation["id"], amount_kop, reversal_date,
             reason, user["id"], user.get("name", ""), now_iso(), request_id, fingerprint))
        log_audit(conn, user, "customer_advance_allocation_reversed", "customer_advance_allocation",
                  allocation["id"],
                  f"Сторно зачёта {fmt_money(amount_kop)} по счёту {allocation['invoice_number']}: {reason}",
                  project_id=project["id"])
        paid = _invoice_paid_kop(conn, allocation["invoice_document_id"])
        available = _advance_available_kop(conn, allocation["advance_id"])
    h.send_json({"id": cur.lastrowid, "paid_kop": paid,
                 "debt_kop": max(0, int(allocation["invoice_total_kop"]) - paid),
                 "advance_available_kop": available}, status=201)


@route("POST", r"/api/customer-advances/(?P<aid>\d+)/refunds")
def refund_customer_advance(h, conn, aid):
    user = h.require_user(conn, "owner")
    advance = _customer_advance_row(conn, user, aid)
    body = h.json_body()
    refund_date = valid_date_str(body.get("refund_date"), "Дата возврата")
    amount_kop = _amount_kop_from_body(body, "Сумма возврата")
    method = str(body.get("method") or "bank").strip()
    if method not in ("bank", "cash", "card", "other"):
        raise ApiError(400, "Способ возврата: банк, наличные, карта или другое")
    comment = str(body.get("comment") or "").strip()
    if len(comment) > 500:
        raise ApiError(400, "Комментарий не должен превышать 500 символов")
    request_id = str(body.get("request_id") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", request_id):
        raise ApiError(400, "Нужен request_id длиной 8–64 символа")
    fingerprint = hashlib.sha256(json.dumps({
        "advance_id": int(advance["id"]), "refund_date": refund_date,
        "amount_kop": amount_kop, "method": method, "comment": comment,
    }, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    with write_transaction(conn):
        current = _customer_advance_row(conn, user, aid)
        project = _customer_advance_project(conn, user, current["project_id"])
        existing = conn.execute(
            "SELECT * FROM customer_advance_refunds WHERE company_id=? AND request_id=?",
            (user["company_id"], request_id)).fetchone()
        if existing:
            if existing["created_by"] != user["id"] or existing["request_fingerprint"] != fingerprint:
                raise ApiError(409, "Этот request_id уже использован для другого возврата")
            h.send_json({"id": existing["id"], "idempotent": True,
                         "available_kop": _advance_available_kop(conn, current["id"])})
            return
        available = _advance_available_kop(conn, current["id"])
        if amount_kop > available:
            raise ApiError(400, "Сумма возврата превышает незачтённый остаток аванса")
        cur = conn.execute(
            "INSERT INTO customer_advance_refunds (company_id, project_id, advance_id, refund_date, "
            "amount_kop, method, comment, created_by, created_by_name, created_at, request_id, "
            "request_fingerprint) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (user["company_id"], project["id"], current["id"], refund_date, amount_kop, method,
             comment, user["id"], user.get("name", ""), now_iso(), request_id, fingerprint))
        log_audit(conn, user, "customer_advance_refunded", "customer_advance", current["id"],
                  f"Возвращено заказчику {fmt_money(amount_kop)}",
                  project_id=project["id"])
    h.send_json({"id": cur.lastrowid, "available_kop": available - amount_kop}, status=201)


@route("POST", r"/api/documents/(?P<did>\d+)/void")
def void_document(h, conn, did):
    user = h.require_user(conn, "owner")
    d = _document_owner_row(conn, user, did)
    body = h.json_body()
    reason = str(body.get("reason") or "").strip()
    if not reason:
        raise ApiError(400, "Укажите причину аннулирования")
    if len(reason) > 500:
        raise ApiError(400, "Причина длиннее 500 символов")
    with _write_lock:
        conn.execute("BEGIN IMMEDIATE")
        try:
            cur_d = conn.execute("SELECT * FROM documents WHERE id=?", (d["id"],)).fetchone()
            project_state = conn.execute(
                "SELECT archived_at FROM projects WHERE id=? AND company_id=?",
                (cur_d["project_id"], user["company_id"])).fetchone()
            if project_state and project_state["archived_at"]:
                raise ApiError(409, "Архивный объект доступен только для просмотра истории и учёта оплат; аннулирование документов заблокировано.")
            if cur_d["status"] == "voided":
                raise ApiError(409, "Документ уже аннулирован")
            # Аннулирование затрагивает всю партию (акт и счёт), поэтому проверяем
            # оплаты по всем счетам партии независимо от выбранного пользователем документа.
            paid_invoice = conn.execute(
                "SELECT COALESCE((SELECT SUM(ip.amount_kop) FROM invoice_payments ip "
                "JOIN documents invoice ON invoice.id=ip.document_id WHERE invoice.batch_id=? "
                "AND invoice.kind='invoice'),0) + "
                "COALESCE((SELECT SUM(aa.amount_kop - COALESCE((SELECT SUM(rv.amount_kop) "
                "FROM customer_advance_allocation_reversals rv WHERE rv.allocation_id=aa.id),0)) "
                "FROM customer_advance_allocations aa JOIN documents invoice ON invoice.id=aa.invoice_document_id "
                "WHERE invoice.batch_id=? AND invoice.kind='invoice'),0) s",
                (cur_d["batch_id"], cur_d["batch_id"])).fetchone()["s"]
            if paid_invoice > 0:
                raise ApiError(409, "Нельзя аннулировать партию документов: по парному счёту уже внесены оплаты")
            conn.execute("UPDATE documents SET status='voided', void_reason=?, voided_at=?, voided_by=? WHERE id=?",
                         (reason, now_iso(), user["id"], cur_d["id"]))
            # Парный документ той же партии помечаем аннулированным той же причиной.
            conn.execute("UPDATE documents SET status='voided', void_reason=?, voided_at=?, voided_by=? "
                         "WHERE batch_id=? AND status='issued'",
                         (reason, now_iso(), user["id"], cur_d["batch_id"]))
            # Освобождаем выставленный объём пересчётом по живым документам:
            # invoiced_milli = сумма строк только issued-документов. Так повторное
            # выставление после сторно не потеряет объём, выставленный другим документом.
            affected = [r["report_id"] for r in conn.execute(
                "SELECT DISTINCT report_id FROM document_lines WHERE document_id IN "
                "(SELECT id FROM documents WHERE batch_id=?)", (cur_d["batch_id"],))]
            for rid in affected:
                live = conn.execute(
                    "SELECT COALESCE(SUM(dl.qty_milli),0) s FROM document_lines dl "
                    "JOIN documents d ON d.id=dl.document_id "
                    "WHERE dl.report_id=? AND d.status='issued'", (rid,)).fetchone()["s"]
                conn.execute("UPDATE reports SET invoiced_milli=? WHERE id=?", (int(live), rid))
            log_audit(conn, user, "document_voided", "document", cur_d["id"],
                      f"{cur_d['number']}: {reason}", project_id=cur_d["project_id"])
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    h.send_json({"ok": True, "status": "voided"})


def _build_document_xlsx(data):
    import openpyxl
    d, p, c = data["document"], data["project"], data["company"]
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = (d["number"] or "document")[:31]
    ws.append([f"Исполнитель: {c['name']}", f"ИНН: {c['inn']}"])
    ws.append([f"Заказчик: {c['customer_name']}"])
    kind_name = "Акт" if d["kind"] == "act" else "Счёт на оплату"
    ws.append([f"{kind_name} № {d['number']} от {d['created_at'][:10]}"])
    ws.append([f"Объект: {p['name']}, {p['address']}"])
    if d.get("status") == "voided":
        ws.append([f"АННУЛИРОВАН: {d.get('void_reason', '')}"])
    ws.append([])
    ws.append(["№", "Наименование работ", "Ед. изм.", "Количество", "Ставка, ₽", "Сумма, ₽"])
    for i, ln in enumerate(data["lines"], 1):
        ws.append([i, ln["description"], ln["unit"], ln["qty_milli"] / 1000.0,
                   ln["price_kop"] / 100.0, ln["amount_kop"] / 100.0])
    ws.append([])
    ws.append(["", "", "", "", "Итого:", d["total_kop"] / 100.0])
    ws.append([f"Всего наименований: {len(data['lines'])}"])
    ws.append([f"Сумма прописью: {data.get('amount_words', '')}"])
    for col in ("A", "B", "C", "D", "E", "F"):
        ws.column_dimensions[col].width = 18
    ws.column_dimensions["B"].width = 42
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()





def _build_m11_working_xlsx(data):
    """Build a working M-11 issue slip from a single stock-out snapshot."""
    import openpyxl
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    move, company = data["move"], data["company"]
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "М-11"
    ws.sheet_view.showGridLines = False
    ws.page_setup.orientation = "landscape"
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 1
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.freeze_panes = "A11"

    dark = "244B38"
    line = Side(style="thin", color="9A9A9A")
    strong = Side(style="medium", color=dark)

    def safe_text(value):
        value = str(value or "")
        return "'" + value if value[:1] in ("=", "+", "-", "@") else value

    doc_number = "М-11-" + str(int(move["id"])).zfill(6)
    ws.merge_cells("A1:G1")
    ws["A1"] = "ТРЕБОВАНИЕ-НАКЛАДНАЯ — РАБОЧАЯ ФОРМА М-11"
    ws["A1"].font = Font(name="Arial", size=14, bold=True, color="FFFFFF")
    ws["A1"].fill = PatternFill("solid", fgColor=dark)
    ws["A1"].alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[1].height = 30

    ws.merge_cells("A2:G2")
    warning = ("Рабочая форма CRM, не электронная подпись и не подтверждение фактической передачи. "
               "Проверьте основание, реквизиты и подписи до использования.")
    if not data["snapshot_complete"]:
        warning += " Часть сведений восстановлена из текущих карточек старой операции — проверьте их."
    ws["A2"] = warning
    ws["A2"].font = Font(name="Arial", size=9, italic=True, color="7E4920")
    ws["A2"].fill = PatternFill("solid", fgColor="F7EBDD")
    ws["A2"].alignment = Alignment(wrap_text=True, vertical="center")
    ws.row_dimensions[2].height = 34

    metadata = [
        ("Организация", company.get("name", ""), "ИНН", company.get("inn", "")),
        ("Объект / подразделение", move["document_project_name"], "Адрес", move["document_project_address"]),
        ("Документ", doc_number, "Дата передачи", str(move.get("created_at") or "")[:10]),
        ("Отпустил", move["document_issuer_name"], "Получил", move["document_recipient_name"]),
        ("Основание / назначение", move.get("comment", ""), "ID движения CRM", str(move["id"])),
        ("Склад / участок", move["document_project_name"], "Номер резерва", str(move.get("reservation_id") or "")),
    ]
    for row_index, (left_label, left_value, right_label, right_value) in enumerate(metadata, 4):
        ws.cell(row_index, 1, left_label).font = Font(bold=True, color=dark)
        ws.merge_cells(start_row=row_index, start_column=2, end_row=row_index, end_column=4)
        ws.cell(row_index, 2, safe_text(left_value))
        ws.cell(row_index, 5, right_label).font = Font(bold=True, color=dark)
        ws.merge_cells(start_row=row_index, start_column=6, end_row=row_index, end_column=7)
        ws.cell(row_index, 6, safe_text(right_value))
        for col in range(1, 8):
            ws.cell(row_index, col).alignment = Alignment(vertical="center", wrap_text=True)

    ws.merge_cells("A10:G10")
    ws["A10"] = "Материалы, передаваемые под ответственность получателя"
    ws["A10"].font = Font(bold=True, color=dark, size=11)

    headers = ["№", "Код", "Наименование материала", "Ед. изм.",
               "Количество", "Получатель", "Примечание"]
    for col, value in enumerate(headers, 1):
        cell = ws.cell(11, col, value)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor=dark)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = Border(top=strong, bottom=strong, left=line, right=line)
    ws.row_dimensions[11].height = 32

    values = [1, "", safe_text(move["document_material_name"]),
              safe_text(move["document_material_unit"]),
              int(move["qty_milli"]) / 1000,
              safe_text(move["document_recipient_name"]),
              safe_text(move.get("comment", ""))]
    for col, value in enumerate(values, 1):
        cell = ws.cell(12, col, value)
        cell.border = Border(top=line, bottom=line, left=line, right=line)
        cell.alignment = Alignment(vertical="top", wrap_text=(col in (3, 4, 6, 7)))
        if col == 5:
            cell.number_format = "#,##0.000"
            cell.alignment = Alignment(horizontal="right", vertical="top")

    ws.merge_cells("A13:D13")
    ws["A13"] = "ИТОГО ОТПУЩЕНО"
    ws["A13"].font = Font(bold=True, color="FFFFFF")
    ws["A13"].fill = PatternFill("solid", fgColor=dark)
    ws["E13"] = int(move["qty_milli"]) / 1000
    ws["E13"].number_format = "#,##0.000"
    ws["E13"].font = Font(bold=True, color="FFFFFF")
    ws["E13"].fill = PatternFill("solid", fgColor=dark)
    for col in range(1, 8):
        ws.cell(13, col).border = Border(top=strong, bottom=strong)

    ws.merge_cells("A16:C16")
    ws["A16"] = "Отпустил: должность, ФИО"
    ws.merge_cells("E16:G16")
    ws["E16"] = "Получил: должность, ФИО"
    for cell in (ws["A16"], ws["E16"]):
        cell.font = Font(bold=True, color=dark)
    for row_index in (18, 20):
        ws.merge_cells(start_row=row_index, start_column=1, end_row=row_index, end_column=3)
        ws.merge_cells(start_row=row_index, start_column=5, end_row=row_index, end_column=7)
        for col in (1, 5):
            ws.cell(row_index, col, " ")
            ws.cell(row_index, col).border = Border(bottom=line)
    ws.merge_cells("A19:C19")
    ws.merge_cells("E19:G19")
    ws["A19"] = "Подпись / расшифровка"
    ws["E19"] = "Подпись / расшифровка"
    ws.merge_cells("A21:C21")
    ws.merge_cells("E21:G21")
    ws["A21"] = "Дата"
    ws["E21"] = "Дата"

    widths = {1: 7, 2: 15, 3: 38, 4: 12, 5: 15, 6: 24, 7: 32}
    for col, width in widths.items():
        ws.column_dimensions[get_column_letter(col)].width = width
    ws.print_area = "A1:G21"

    source = wb.create_sheet("Источник данных")
    source.append(["Поле", "Значение"])
    source_rows = [
        ("ID движения", move["id"]),
        ("Тип движения", move["move_type"]),
        ("ID объекта", move["project_id"]),
        ("ID материала", move["material_id"]),
        ("Наименование (снимок)", safe_text(move.get("material_name_snapshot"))),
        ("Единица (снимок)", safe_text(move.get("unit_snapshot"))),
        ("Количество, milli", move["qty_milli"]),
        ("Получатель (снимок)", safe_text(move.get("recipient_name_snapshot"))),
        ("Отпустил (снимок)", safe_text(move.get("created_by_name_snapshot"))),
        ("Дата операции", move.get("created_at")),
        ("Комментарий / назначение", safe_text(move.get("comment"))),
        ("Снимок заполнен полностью", "Да" if data["snapshot_complete"] else "Нет — проверить старую операцию"),
    ]
    for record in source_rows:
        source.append(list(record))
    source.column_dimensions["A"].width = 32
    source.column_dimensions["B"].width = 64
    for cell in source[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor=dark)

    output = io.BytesIO()
    wb.save(output)
    return output.getvalue()



def _build_ks2_working_xlsx(data):
    """Build a clearly-labelled working KS-2 form from an issued act snapshot.

    Contract and signatory particulars absent from the CRM are deliberately blank.
    """
    import openpyxl
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    d, project, company = data["document"], data["project"], data["company"]
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "КС-2"
    ws.sheet_view.showGridLines = False
    ws.page_setup.orientation = "landscape"
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_margins.left = 0.25
    ws.page_margins.right = 0.25
    ws.page_margins.top = 0.45
    ws.page_margins.bottom = 0.45
    ws.freeze_panes = "A12"

    dark = "244B38"
    thin = Side(style="thin", color="9A9A9A")
    medium = Side(style="medium", color=dark)

    def safe_text(value):
        value = str(value or "")
        return "'" + value if value[:1] in ("=", "+", "-", "@") else value

    ws.merge_cells("A1:G1")
    ws["A1"] = "АКТ О ПРИЁМКЕ ВЫПОЛНЕННЫХ РАБОТ — РАБОЧАЯ ФОРМА КС-2"
    ws["A1"].font = Font(name="Arial", size=14, bold=True, color="FFFFFF")
    ws["A1"].fill = PatternFill("solid", fgColor=dark)
    ws["A1"].alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[1].height = 30

    ws.merge_cells("A2:G2")
    ws["A2"] = ("Проект для проверки. Перед подписанием проверьте договорные реквизиты, "
                "период, шифры расценок, представителей и применимость формы к договору.")
    ws["A2"].font = Font(name="Arial", size=9, italic=True, color="7E4920")
    ws["A2"].fill = PatternFill("solid", fgColor="F7EBDD")
    ws["A2"].alignment = Alignment(wrap_text=True, vertical="center")
    ws.row_dimensions[2].height = 32

    metadata = [
        ("Исполнитель", company.get("name", ""), "ИНН", company.get("inn", "")),
        ("Заказчик", company.get("customer_name", ""), "Объект", project.get("name", "")),
        ("Адрес объекта", project.get("address", ""), "Акт CRM", d.get("number", "")),
        ("Договор №", "", "Дата договора", ""),
        ("Отчётный период с", d.get("period_start") or "", "по", d.get("period_end") or ""),
        ("Дата формирования", str(d.get("created_at", ""))[:10], "Документ CRM ID", str(d.get("id", ""))),
    ]
    row = 4
    for left_label, left_value, right_label, right_value in metadata:
        ws.cell(row, 1, left_label).font = Font(bold=True, color=dark)
        ws.merge_cells(start_row=row, start_column=2, end_row=row, end_column=4)
        ws.cell(row, 2, safe_text(left_value))
        ws.cell(row, 5, right_label).font = Font(bold=True, color=dark)
        ws.merge_cells(start_row=row, start_column=6, end_row=row, end_column=7)
        ws.cell(row, 6, safe_text(right_value))
        for col in range(1, 8):
            ws.cell(row, col).alignment = Alignment(vertical="center", wrap_text=True)
        row += 1

    headers = ["№", "№ позиции / шифр", "Наименование работ", "Ед. изм.",
               "Количество", "Цена за единицу, ₽", "Стоимость, ₽"]
    header_row = 11
    for col, value in enumerate(headers, 1):
        cell = ws.cell(header_row, col, value)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor=dark)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = Border(top=medium, bottom=medium, left=thin, right=thin)
    ws.row_dimensions[header_row].height = 34

    first_data_row = header_row + 1
    for index, line in enumerate(data["lines"], 1):
        r = first_data_row + index - 1
        values = [index, "", safe_text(line.get("description")), safe_text(line.get("unit")),
                  int(line.get("qty_milli") or 0) / 1000,
                  int(line.get("price_kop") or 0) / 100,
                  int(line.get("amount_kop") or 0) / 100]
        for col, value in enumerate(values, 1):
            cell = ws.cell(r, col, value)
            cell.border = Border(left=thin, right=thin, top=thin, bottom=thin)
            cell.alignment = Alignment(vertical="top", wrap_text=(col in (2, 3, 4)))
            if col in (5, 6, 7):
                cell.number_format = '#,##0.000' if col == 5 else '#,##0.00'
                cell.alignment = Alignment(horizontal="right", vertical="top")
        if index % 2 == 0:
            for col in range(1, 8):
                ws.cell(r, col).fill = PatternFill("solid", fgColor="F8F7F2")

    total_row = first_data_row + len(data["lines"])
    ws.merge_cells(start_row=total_row, start_column=1, end_row=total_row, end_column=6)
    ws.cell(total_row, 1, "ИТОГО ПО АКТУ")
    ws.cell(total_row, 1).font = Font(bold=True, color="FFFFFF")
    ws.cell(total_row, 1).fill = PatternFill("solid", fgColor=dark)
    ws.cell(total_row, 7, int(d.get("total_kop") or 0) / 100)
    ws.cell(total_row, 7).number_format = '#,##0.00'
    ws.cell(total_row, 7).font = Font(bold=True, color="FFFFFF")
    ws.cell(total_row, 7).fill = PatternFill("solid", fgColor=dark)
    for col in range(1, 8):
        ws.cell(total_row, col).border = Border(top=medium, bottom=medium)

    sign_row = total_row + 3
    ws.merge_cells(start_row=sign_row, start_column=1, end_row=sign_row, end_column=3)
    ws.cell(sign_row, 1, "Сдал: представитель исполнителя")
    ws.merge_cells(start_row=sign_row, start_column=5, end_row=sign_row, end_column=7)
    ws.cell(sign_row, 5, "Принял: представитель заказчика")
    for col in (1, 5):
        ws.cell(sign_row, col).font = Font(bold=True, color=dark)
    for line_row in (sign_row + 2, sign_row + 4):
        ws.merge_cells(start_row=line_row, start_column=1, end_row=line_row, end_column=3)
        ws.merge_cells(start_row=line_row, start_column=5, end_row=line_row, end_column=7)
        for col in (1, 5):
            ws.cell(line_row, col, " ")
            ws.cell(line_row, col).border = Border(bottom=thin)
    ws.merge_cells(start_row=sign_row + 3, start_column=1, end_row=sign_row + 3, end_column=3)
    ws.merge_cells(start_row=sign_row + 3, start_column=5, end_row=sign_row + 3, end_column=7)
    ws.cell(sign_row + 3, 1, "ФИО, должность")
    ws.cell(sign_row + 3, 5, "ФИО, должность")
    ws.merge_cells(start_row=sign_row + 5, start_column=1, end_row=sign_row + 5, end_column=3)
    ws.merge_cells(start_row=sign_row + 5, start_column=5, end_row=sign_row + 5, end_column=7)
    ws.cell(sign_row + 5, 1, "М.П. (при наличии)")
    ws.cell(sign_row + 5, 5, "М.П. (при наличии)")

    widths = {1: 6, 2: 17, 3: 44, 4: 11, 5: 14, 6: 19, 7: 19}
    for col, width in widths.items():
        ws.column_dimensions[get_column_letter(col)].width = width
    ws.print_title_rows = f"1:{header_row}"
    ws.print_area = f"A1:G{sign_row + 5}"

    source = wb.create_sheet("Источник данных")
    source.append(["Источник", "Значение"])
    source.append(["CRM document ID", d.get("id")])
    source.append(["Номер исходного акта CRM", safe_text(d.get("number"))])
    source.append(["Статус", safe_text(d.get("status", "issued"))])
    source.append(["Сумма, коп.", int(d.get("total_kop") or 0)])
    source.append([])
    source.append(["№ строки", "ID принятого отчёта", "Работа", "Ед. изм.",
                   "Принято, milli", "Цена, коп.", "Сумма, коп."])
    for index, line in enumerate(data["lines"], 1):
        source.append([index, line.get("report_id"), safe_text(line.get("description")),
                       safe_text(line.get("unit")), line.get("qty_milli"),
                       line.get("price_kop"), line.get("amount_kop")])
    source.column_dimensions["A"].width = 22
    source.column_dimensions["B"].width = 22
    source.column_dimensions["C"].width = 42
    for col in ("D", "E", "F", "G"):
        source.column_dimensions[col].width = 18
    for cell in source[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor=dark)
    for cell in source[7]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor=dark)

    output = io.BytesIO()
    wb.save(output)
    return output.getvalue()





def _build_ks3_working_xlsx(data, act_rows, history_complete):
    """Build a working KS-3 summary from issued act snapshots only."""
    import openpyxl
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    d, project, company = data["document"], data["project"], data["company"]
    period_start, period_end = d.get("period_start"), d.get("period_end")
    year_start = str(period_end)[:4] + "-01-01"
    current = {}
    ytd = {}

    def add(target, line):
        key = (str(line.get("description") or ""), str(line.get("unit") or ""))
        if key not in target:
            target[key] = 0
        target[key] += int(line.get("amount_kop") or 0)

    current_docs = []
    ytd_docs = []
    for act in act_rows:
        start, end = act["period_start"], act["period_end"]
        if not start or not end:
            continue
        if start >= period_start and end <= period_end:
            current_docs.append(act)
            for line in act["lines"]:
                add(current, line)
        if start >= year_start and end <= period_end:
            ytd_docs.append(act)
            for line in act["lines"]:
                add(ytd, line)

    # Keep a stable order: first occurrence in issued acts, then append any
    # period-specific lines that are not in the YTD map.
    keys = list(ytd.keys())
    keys.extend(key for key in current if key not in ytd)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "КС-3"
    ws.sheet_view.showGridLines = False
    ws.page_setup.orientation = "landscape"
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.freeze_panes = "A11"

    dark = "244B38"
    copper = "7E4920"
    thin = Side(style="thin", color="9A9A9A")
    medium = Side(style="medium", color=dark)

    def safe_text(value):
        value = str(value or "")
        return "'" + value if value[:1] in ("=", "+", "-", "@") else value

    ws.merge_cells("A1:E1")
    ws["A1"] = "СПРАВКА О СТОИМОСТИ ВЫПОЛНЕННЫХ РАБОТ — РАБОЧАЯ ФОРМА КС-3"
    ws["A1"].font = Font(name="Arial", size=13, bold=True, color="FFFFFF")
    ws["A1"].fill = PatternFill("solid", fgColor=dark)
    ws["A1"].alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[1].height = 30

    warning = ("Рабочая форма. Суммы рассчитаны только по выпущенным актам; "
               "оплаты, авансы и задолженность в стоимость работ не включаются.")
    if not history_complete:
        warning += (" ВНИМАНИЕ: в истории есть акты без отчётного периода; "
                    "показанные суммы могут быть неполными.")
    ws.merge_cells("A2:E2")
    ws["A2"] = warning
    ws["A2"].font = Font(name="Arial", size=9, italic=True, color=copper)
    ws["A2"].fill = PatternFill("solid", fgColor="F7EBDD")
    ws["A2"].alignment = Alignment(wrap_text=True, vertical="center")
    ws.row_dimensions[2].height = 38 if not history_complete else 30

    metadata = [
        ("Исполнитель", company.get("name", ""), "ИНН", company.get("inn", "")),
        ("Заказчик", company.get("customer_name", ""), "Объект", project.get("name", "")),
        ("Адрес объекта", project.get("address", ""), "Справка по акту", d.get("number", "")),
        ("Отчётный период с", period_start, "по", period_end),
        ("Документов за период", len(current_docs), "Документов с начала года", len(ytd_docs)),
    ]
    row = 4
    for left_label, left_value, right_label, right_value in metadata:
        ws.cell(row, 1, left_label).font = Font(bold=True, color=dark)
        ws.merge_cells(start_row=row, start_column=2, end_row=row, end_column=3)
        ws.cell(row, 2, safe_text(left_value))
        ws.cell(row, 4, right_label).font = Font(bold=True, color=dark)
        ws.cell(row, 5, safe_text(right_value))
        for col in range(1, 6):
            ws.cell(row, col).alignment = Alignment(vertical="center", wrap_text=True)
        row += 1

    headers = ["№", "Наименование работ и затрат", "Ед. изм.",
               "С начала года, ₽", "За отчётный период, ₽"]
    header_row = 10
    for col, value in enumerate(headers, 1):
        cell = ws.cell(header_row, col, value)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor=dark)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = Border(top=medium, bottom=medium, left=thin, right=thin)
    ws.row_dimensions[header_row].height = 34

    for index, key in enumerate(keys, 1):
        row = header_row + index
        values = [index, safe_text(key[0]), safe_text(key[1]),
                  (ytd.get(key, 0) / 100) if history_complete else None,
                  current.get(key, 0) / 100]
        for col, value in enumerate(values, 1):
            cell = ws.cell(row, col, value)
            cell.border = Border(left=thin, right=thin, top=thin, bottom=thin)
            cell.alignment = Alignment(vertical="top", wrap_text=(col in (2, 3)))
            if col in (4, 5) and value is not None:
                cell.number_format = '#,##0.00'
                cell.alignment = Alignment(horizontal="right", vertical="top")
        if index % 2 == 0:
            for col in range(1, 6):
                ws.cell(row, col).fill = PatternFill("solid", fgColor="F8F7F2")

    total_row = header_row + len(keys) + 1
    ws.merge_cells(start_row=total_row, start_column=1, end_row=total_row, end_column=3)
    ws.cell(total_row, 1, "ИТОГО")
    ws.cell(total_row, 1).font = Font(bold=True, color="FFFFFF")
    ws.cell(total_row, 1).fill = PatternFill("solid", fgColor=dark)
    ws.cell(total_row, 4, sum(ytd.values()) / 100 if history_complete else None)
    ws.cell(total_row, 5, sum(current.values()) / 100)
    for col in (4, 5):
        cell = ws.cell(total_row, col)
        if cell.value is not None:
            cell.number_format = '#,##0.00'
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor=dark)
    for col in range(1, 6):
        ws.cell(total_row, col).border = Border(top=medium, bottom=medium)

    sign_row = total_row + 3
    ws.merge_cells(start_row=sign_row, start_column=1, end_row=sign_row, end_column=2)
    ws.cell(sign_row, 1, "Исполнитель: представитель")
    ws.merge_cells(start_row=sign_row, start_column=4, end_row=sign_row, end_column=5)
    ws.cell(sign_row, 4, "Заказчик: представитель")
    for col in (1, 4):
        ws.cell(sign_row, col).font = Font(bold=True, color=dark)
    for line_row in (sign_row + 2, sign_row + 4):
        ws.merge_cells(start_row=line_row, start_column=1, end_row=line_row, end_column=2)
        ws.merge_cells(start_row=line_row, start_column=4, end_row=line_row, end_column=5)
        for col in (1, 4):
            ws.cell(line_row, col, " ")
            ws.cell(line_row, col).border = Border(bottom=thin)
    ws.merge_cells(start_row=sign_row + 3, start_column=1, end_row=sign_row + 3, end_column=2)
    ws.merge_cells(start_row=sign_row + 3, start_column=4, end_row=sign_row + 3, end_column=5)
    ws.cell(sign_row + 3, 1, "ФИО, должность")
    ws.cell(sign_row + 3, 4, "ФИО, должность")

    widths = {1: 6, 2: 48, 3: 13, 4: 22, 5: 24}
    for col, width in widths.items():
        ws.column_dimensions[get_column_letter(col)].width = width
    ws.print_title_rows = f"1:{header_row}"
    ws.print_area = f"A1:E{sign_row + 4}"

    source = wb.create_sheet("Источник данных")
    source.append(["CRM document ID", "Номер акта", "Период с", "Период по", "Сумма, коп.", "Статус"])
    for act in act_rows:
        source.append([act["id"], safe_text(act["number"]), act["period_start"],
                       act["period_end"], int(act["total_kop"]), safe_text(act["status"])])
    source.append([])
    source.append(["История полная по периодам", "Да" if history_complete else "Нет"])
    source.append(["Документов за период", len(current_docs)])
    source.append(["Документов с начала года", len(ytd_docs)])
    for cell in source[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor=dark)
    for col, width in {"A": 22, "B": 20, "C": 16, "D": 16, "E": 18, "F": 16}.items():
        source.column_dimensions[col].width = width

    output = io.BytesIO()
    wb.save(output)
    return output.getvalue()


def _build_document_docx(data):
    """Формирует редактируемую локальную DOCX-форму из неизменяемого снимка документа."""
    from docx import Document
    from docx.enum.table import WD_TABLE_ALIGNMENT, WD_CELL_VERTICAL_ALIGNMENT
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Cm, Pt

    d, p, company = data["document"], data["project"], data["company"]
    doc = Document()
    section = doc.sections[0]
    section.top_margin = Cm(1.7)
    section.bottom_margin = Cm(1.7)
    section.left_margin = Cm(1.8)
    section.right_margin = Cm(1.8)
    normal = doc.styles["Normal"]
    normal.font.name = "Arial"
    normal.font.size = Pt(10)
    normal.paragraph_format.space_after = Pt(4)

    is_act = d["kind"] == "act"
    title_text = "АКТ ВЫПОЛНЕННЫХ РАБОТ" if is_act else "СЧЁТ НА ОПЛАТУ"
    title = doc.add_heading(title_text, level=0)
    title.alignment = WD_ALIGN_PARAGRAPH.CENTER
    number = doc.add_paragraph()
    number.alignment = WD_ALIGN_PARAGRAPH.CENTER
    run = number.add_run("№ " + str(d["number"]) + " от " + str(d["created_at"] or "")[:10])
    run.bold = True
    run.font.size = Pt(12)

    if d.get("status") == "voided":
        warning = doc.add_paragraph()
        warning.alignment = WD_ALIGN_PARAGRAPH.CENTER
        wr = warning.add_run("АННУЛИРОВАН")
        wr.bold = True
        wr.font.size = Pt(14)
        doc.add_paragraph("Причина аннулирования: " + str(d.get("void_reason") or ""))

    doc.add_paragraph("Исполнитель: " + str(company.get("name") or ""))
    doc.add_paragraph("ИНН исполнителя: " + str(company.get("inn") or "—"))
    doc.add_paragraph("Заказчик: " + str(company.get("customer_name") or "—"))
    doc.add_paragraph("Объект: " + str(p.get("name") or "") +
                      (", " + str(p.get("address") or "") if p.get("address") else ""))

    if is_act:
        doc.add_paragraph(
            "Стороны подтверждают выполнение и приёмку перечисленных ниже работ "
            "в объёме и по стоимости, указанным в настоящем акте."
        )
    else:
        doc.add_paragraph("Просим оплатить работы по указанному ниже перечню.")

    table = doc.add_table(rows=1, cols=6)
    table.style = "Table Grid"
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    headers = ("№", "Наименование работ", "Ед.", "Количество", "Цена", "Сумма")
    for cell, label in zip(table.rows[0].cells, headers):
        cell.text = label
        cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
        for paragraph in cell.paragraphs:
            for cell_run in paragraph.runs:
                cell_run.bold = True
    for index, line in enumerate(data["lines"], 1):
        cells = table.add_row().cells
        values = (
            str(index), str(line["description"]), str(line["unit"]),
            fmt_qty(int(line["qty_milli"])),
            fmt_money(int(line["price_kop"])),
            fmt_money(int(line["amount_kop"])),
        )
        for cell, value in zip(cells, values):
            cell.text = value
            cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER

    total = doc.add_paragraph()
    total.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    total_run = total.add_run("ИТОГО: " + fmt_money(int(d["total_kop"])))
    total_run.bold = True
    total_run.font.size = Pt(12)
    doc.add_paragraph("Всего наименований: " + str(len(data["lines"])))
    doc.add_paragraph("Сумма прописью: " + str(data.get("amount_words") or ""))

    if is_act:
        doc.add_paragraph("")
        doc.add_paragraph("Исполнитель: ____________________ /____________________/")
        doc.add_paragraph("Заказчик:    ____________________ /____________________/")
    else:
        doc.add_paragraph("Назначение платежа: оплата по счёту № " + str(d["number"]) +
                          " за работы на объекте «" + str(p.get("name") or "") + "».")

    footer = section.footer.paragraphs[0]
    footer.alignment = WD_ALIGN_PARAGRAPH.CENTER
    footer.add_run("Сформировано локальной CRM «Прораб»").italic = True
    doc.core_properties.title = title_text + " № " + str(d["number"])
    doc.core_properties.subject = "Документ по данным проекта " + str(p.get("name") or "")
    output = io.BytesIO()
    doc.save(output)
    return output.getvalue()


@route("GET", r"/api/documents/(?P<did>\d+)/export\.docx")
def export_document_docx(h, conn, did):
    user = h.require_user(conn, "owner")
    data = document_payload(conn, did, user)
    payload = _build_document_docx(data)
    d = data["document"]
    h.send_response(200)
    h.send_header("Content-Type", "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
    h.send_header("Content-Disposition", f'attachment; filename="document-{d["id"]}.docx"')
    h.send_header("Content-Length", str(len(payload)))
    h.send_header("Cache-Control", "no-store")
    h.send_header("X-Content-Type-Options", "nosniff")
    h.end_headers()
    h.wfile.write(payload)


@route("GET", r"/api/documents/(?P<did>\d+)/export\.xlsx")
def export_document_xlsx(h, conn, did):
    user = h.require_user(conn, "owner")
    data = document_payload(conn, did, user)
    payload = _build_document_xlsx(data)
    d = data["document"]
    h.send_response(200)
    h.send_header("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    h.send_header("Content-Disposition", f'attachment; filename="document-{d["id"]}.xlsx"')
    h.send_header("Content-Length", str(len(payload)))
    h.send_header("Cache-Control", "no-store")
    h.send_header("X-Content-Type-Options", "nosniff")
    h.end_headers()
    h.wfile.write(payload)



@route("GET", r"/api/documents/(?P<did>\d+)/ks2\.xlsx")
def export_document_ks2_xlsx(h, conn, did):
    user = h.require_user(conn, "owner")
    data = document_payload(conn, did, user)
    if data["document"]["kind"] != "act":
        raise ApiError(400, "Форма КС-2 формируется только из документа-акта")
    payload = _build_ks2_working_xlsx(data)
    d = data["document"]
    h.send_response(200)
    h.send_header("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    h.send_header("Content-Disposition", f'attachment; filename="KS-2-working-{d["id"]}.xlsx"')
    h.send_header("Content-Length", str(len(payload)))
    h.send_header("Cache-Control", "no-store")
    h.send_header("X-Content-Type-Options", "nosniff")
    h.end_headers()
    h.wfile.write(payload)


@route("GET", r"/api/documents/(?P<did>\d+)/ks3\.xlsx")
def export_document_ks3_xlsx(h, conn, did):
    user = h.require_user(conn, "owner")
    data = document_payload(conn, did, user)
    document = data["document"]
    if document["kind"] != "act":
        raise ApiError(400, "Форма КС-3 формируется только из документа-акта")
    if document["status"] != "issued":
        raise ApiError(409, "Нельзя сформировать КС-3 по аннулированному акту")
    period_start, period_end = document.get("period_start"), document.get("period_end")
    if not period_start or not period_end:
        raise ApiError(409, "Для КС-3 укажите отчётный период в исходном акте")
    if period_start[:4] != period_end[:4]:
        raise ApiError(409, "Рабочая форма КС-3 пока поддерживает период внутри одного календарного года")

    rows = conn.execute(
        "SELECT id, number, total_kop, status, period_start, period_end FROM documents "
        "WHERE company_id=? AND project_id=? AND kind='act' AND status='issued' ORDER BY id",
        (document["company_id"], document["project_id"])).fetchall()
    acts = []
    history_complete = True
    for row in rows:
        act = dict(row)
        if not act["period_start"] or not act["period_end"]:
            history_complete = False
        elif act["period_start"][:4] != act["period_end"][:4]:
            history_complete = False
        act["lines"] = [dict(line) for line in conn.execute(
            "SELECT description, unit, amount_kop FROM document_lines "
            "WHERE document_id=? ORDER BY id", (act["id"],))]
        acts.append(act)

    payload = _build_ks3_working_xlsx(data, acts, history_complete)
    h.send_response(200)
    h.send_header("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    h.send_header("Content-Disposition", f'attachment; filename="KS-3-working-{document["id"]}.xlsx"')
    h.send_header("Content-Length", str(len(payload)))
    h.send_header("Cache-Control", "no-store")
    h.send_header("X-Content-Type-Options", "nosniff")
    h.end_headers()
    h.wfile.write(payload)



def _build_m29_working_xlsx(project, company, period_start, period_end, reports, missing_date_count):
    """Build a traceable M-29 working workbook from accepted foreman reports."""
    import openpyxl
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "М-29"
    ws.sheet_view.showGridLines = False
    ws.freeze_panes = "A9"
    ws.page_setup.orientation = "landscape"
    ws.page_setup.paperSize = ws.PAPERSIZE_A3
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True

    dark, copper = "244B38", "7E4920"
    thin = Side(style="thin", color="C8C2B8")
    medium = Side(style="medium", color=dark)

    def safe(value):
        value = str(value or "")
        return "'" + value if value[:1] in ("=", "+", "-", "@") else value

    warnings = []
    if missing_date_count:
        warnings.append(
            f"В истории объекта есть {missing_date_count} принятых отчётов без даты выполнения. "
            "Их нельзя достоверно отнести к выбранному периоду.")
    missing_actual = sum(
        1 for report in reports for usage in report["usage"]
        if usage["norm_qty_per_unit_milli_snapshot"] is not None and usage["actual_qty_milli"] is None)
    if missing_actual:
        warnings.append(f"По {missing_actual} строкам с заданным нормативом фактический расход не указан.")
    missing_norm = sum(
        1 for report in reports for usage in report["usage"]
        if usage["norm_qty_per_unit_milli_snapshot"] is None and usage["actual_qty_milli"] is not None)
    if missing_norm:
        warnings.append(f"По {missing_norm} строкам указан факт без норматива.")
    no_usage_reports = sum(1 for report in reports if not report["usage"])
    if no_usage_reports:
        warnings.append(f"У {no_usage_reports} принятых отчётов нет снимка расхода материалов.")

    ws.merge_cells("A1:L1")
    ws["A1"] = "ОТЧЁТ О РАСХОДЕ МАТЕРИАЛОВ — РАБОЧАЯ ФОРМА М-29"
    ws["A1"].font = Font(name="Arial", size=14, bold=True, color="FFFFFF")
    ws["A1"].fill = PatternFill("solid", fgColor=dark)
    ws["A1"].alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[1].height = 30
    warning_text = ("Рабочая аналитическая форма CRM. Основание — принятые отчёты прорабов и снимки "
                    "нормативов/фактического расхода. Выдачи М-11 не используются как расход. "
                    "Положительное отклонение означает перерасход, отрицательное — экономию. "
                    "Норматив рассчитан на сданный объём; принятый объём показан отдельно.")
    if warnings:
        warning_text += " НЕПОЛНОТА ДАННЫХ: " + " ".join(warnings)
    ws.merge_cells("A2:L2")
    ws["A2"] = warning_text
    ws["A2"].font = Font(name="Arial", size=9, italic=True, color=copper)
    ws["A2"].fill = PatternFill("solid", fgColor="F7EBDD")
    ws["A2"].alignment = Alignment(wrap_text=True, vertical="center")
    ws.row_dimensions[2].height = 62 if warnings else 42

    meta = [
        ("Исполнитель", company.get("name", ""), "ИНН", company.get("inn", "")),
        ("Объект", project.get("name", ""), "Адрес", project.get("address", "")),
        ("Период с", period_start, "по", period_end),
        ("Принятых отчётов", len(reports), "Без даты в истории", missing_date_count),
    ]
    for row_no, values in enumerate(meta, 4):
        for col in (1, 3):
            ws.cell(row_no, col, values[col - 1]).font = Font(bold=True, color=dark)
        ws.merge_cells(start_row=row_no, start_column=2, end_row=row_no, end_column=2)
        ws.cell(row_no, 2, safe(values[1]))
        ws.cell(row_no, 4, values[3])
        ws.cell(row_no, 4).alignment = Alignment(wrap_text=True)
    headers = [
        "Дата работ", "Отчёт №", "Вид работы", "Ед. работы",
        "Сдано", "Принято", "Материал", "Ед. материала",
        "Норма на ед. работы", "Норматив на сданный объём",
        "Фактический расход", "Отклонение факт − норматив",
    ]
    header_row = 8
    for col, value in enumerate(headers, 1):
        cell = ws.cell(header_row, col, value)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor=dark)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = Border(top=medium, bottom=medium, left=thin, right=thin)
    ws.row_dimensions[header_row].height = 46

    detail_rows = []
    summary = {}
    for report in reports:
        if not report["usage"]:
            detail_rows.append([
                report["work_date"], report["id"], safe(report["item_name"]), safe(report["work_unit"]),
                report["qty_milli"] / 1000, (report["accepted_milli"] or 0) / 1000,
                "Расход не зафиксирован", "", None, None, None, None,
            ])
        for usage in report["usage"]:
            rate = usage["norm_qty_per_unit_milli_snapshot"]
            expected = ((int(report["qty_milli"]) * int(rate) + 500) // 1000) if rate is not None else None
            actual = usage["actual_qty_milli"]
            variance = int(actual) - expected if actual is not None and expected is not None else None
            detail_rows.append([
                report["work_date"], report["id"], safe(report["item_name"]), safe(report["work_unit"]),
                report["qty_milli"] / 1000, (report["accepted_milli"] or 0) / 1000,
                safe(usage["material_name_snapshot"]), safe(usage["material_unit_snapshot"]),
                (int(rate) / 1000) if rate is not None else None,
                (expected / 1000) if expected is not None else None,
                (int(actual) / 1000) if actual is not None else None,
                (variance / 1000) if variance is not None else None,
            ])
            key = (usage["material_name_snapshot"], usage["material_unit_snapshot"])
            agg = summary.setdefault(key, {"expected": 0, "actual": 0, "has_norm": True,
                                           "missing_actual": 0, "without_norm": 0, "reports": 0})
            agg["reports"] += 1
            if rate is None:
                agg["has_norm"] = False
                agg["without_norm"] += 1
            else:
                agg["expected"] += expected
                if actual is None:
                    agg["missing_actual"] += 1
            if actual is not None:
                agg["actual"] += int(actual)

    for index, values in enumerate(detail_rows, 1):
        row_no = header_row + index
        for col, value in enumerate(values, 1):
            cell = ws.cell(row_no, col, value)
            cell.border = Border(left=thin, right=thin, top=thin, bottom=thin)
            cell.alignment = Alignment(vertical="top", wrap_text=(col in (3, 7)))
            if col in (5, 6, 9, 10, 11, 12) and value is not None:
                cell.number_format = '#,##0.000'
                cell.alignment = Alignment(horizontal="right", vertical="top")
        if index % 2 == 0:
            for col in range(1, 13):
                ws.cell(row_no, col).fill = PatternFill("solid", fgColor="F8F7F2")
    widths = [13, 10, 30, 12, 12, 12, 28, 14, 16, 20, 18, 20]
    for index, width in enumerate(widths, 1):
        ws.column_dimensions[openpyxl.utils.get_column_letter(index)].width = width
    ws.auto_filter.ref = f"A{header_row}:L{header_row + max(1, len(detail_rows))}"

    summary_ws = wb.create_sheet("Свод по материалам")
    summary_ws.sheet_view.showGridLines = False
    summary_ws.freeze_panes = "A5"
    summary_ws.merge_cells("A1:G1")
    summary_ws["A1"] = "СВОДНЫЕ ДАННЫЕ ПО МАТЕРИАЛАМ"
    summary_ws["A1"].font = Font(bold=True, size=13, color="FFFFFF")
    summary_ws["A1"].fill = PatternFill("solid", fgColor=dark)
    summary_headers = ["Материал", "Ед.", "Норматив", "Факт (известная часть)",
                       "Отклонение", "Строк без факта", "Строк без нормы"]
    for col, value in enumerate(summary_headers, 1):
        cell = summary_ws.cell(4, col, value)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor=dark)
        cell.alignment = Alignment(wrap_text=True, horizontal="center")
        cell.border = Border(top=medium, bottom=medium, left=thin, right=thin)
    for index, (key, agg) in enumerate(sorted(summary.items()), 1):
        row_no = 4 + index
        expected = agg["expected"] / 1000 if agg["has_norm"] else None
        actual = agg["actual"] / 1000
        variance = actual - expected if expected is not None and not agg["missing_actual"] else None
        values = [safe(key[0]), safe(key[1]), expected, actual, variance,
                  agg["missing_actual"], agg["without_norm"]]
        for col, value in enumerate(values, 1):
            cell = summary_ws.cell(row_no, col, value)
            cell.border = Border(left=thin, right=thin, top=thin, bottom=thin)
            if col in (3, 4, 5) and value is not None:
                cell.number_format = '#,##0.000'
        if index % 2 == 0:
            for col in range(1, 8):
                summary_ws.cell(row_no, col).fill = PatternFill("solid", fgColor="F8F7F2")
    for col, width in enumerate([32, 12, 18, 22, 18, 18, 18], 1):
        summary_ws.column_dimensions[openpyxl.utils.get_column_letter(col)].width = width
    summary_ws.auto_filter.ref = f"A4:G{4 + max(1, len(summary))}"

    source = wb.create_sheet("Источники")
    source.append(["Отчёт №", "Дата работ", "Работа", "Сдано", "Принято", "Статус", "Комментарий"])
    for report in reports:
        source.append([report["id"], report["work_date"], safe(report["item_name"]),
                       report["qty_milli"] / 1000, (report["accepted_milli"] or 0) / 1000,
                       report["status"], safe(report["comment"])])
    for cell in source[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor=dark)
    for col, width in enumerate([12, 14, 34, 14, 14, 14, 50], 1):
        source.column_dimensions[openpyxl.utils.get_column_letter(col)].width = width
    source.freeze_panes = "A2"
    output = io.BytesIO()
    wb.save(output)
    return output.getvalue()


@route("GET", r"/api/projects/(?P<pid>\d+)/m29.xlsx")
def export_project_m29_xlsx(h, conn, pid):
    user, project_row = get_project_owner(conn, h, pid)
    project = dict(project_row)
    query = parse_qs(urlparse(h.path).query)
    period_start = valid_date_str((query.get("start") or [""])[0], "Начало периода")
    period_end = valid_date_str((query.get("end") or [""])[0], "Окончание периода")
    if period_start > period_end:
        raise ApiError(400, "Начало периода не может быть позже окончания")
    company = dict(conn.execute(
        "SELECT * FROM companies WHERE id=?", (user["company_id"],)).fetchone())
    reports = [dict(row) for row in conn.execute(
        "SELECT r.id, r.work_date, r.qty_milli, r.accepted_milli, r.status, r.comment, "
        "e.name item_name, e.unit work_unit "
        "FROM reports r JOIN tasks t ON t.id=r.task_id "
        "JOIN estimate_items e ON e.id=t.estimate_item_id "
        "WHERE t.project_id=? AND r.status='accepted' AND r.work_date>=? AND r.work_date<=? "
        "ORDER BY r.work_date, r.id",
        (project["id"], period_start, period_end))]
    for report in reports:
        report["usage"] = [dict(row) for row in conn.execute(
            "SELECT material_name_snapshot, material_unit_snapshot, "
            "norm_qty_per_unit_milli_snapshot, actual_qty_milli "
            "FROM report_material_usage WHERE report_id=? ORDER BY material_name_snapshot",
            (report["id"],))]
    missing_date_count = conn.execute(
        "SELECT COUNT(*) FROM reports r JOIN tasks t ON t.id=r.task_id "
        "WHERE t.project_id=? AND r.status='accepted' AND (r.work_date IS NULL OR r.work_date='')",
        (project["id"],)).fetchone()[0]
    payload = _build_m29_working_xlsx(project, company, period_start, period_end,
                                      reports, int(missing_date_count))
    h.send_response(200)
    h.send_header("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    h.send_header("Content-Disposition",
                  f'attachment; filename="M-29-working-{project["id"]}-{period_start}-{period_end}.xlsx"')
    h.send_header("Content-Length", str(len(payload)))
    h.send_header("Cache-Control", "no-store")
    h.send_header("X-Content-Type-Options", "nosniff")
    h.end_headers()
    h.wfile.write(payload)


@route("GET", r"/api/projects/(?P<pid>\d+)/documents/export\.csv")
def export_documents_registry(h, conn, pid):
    user, p = get_project_owner(conn, h, pid)
    rows = conn.execute("SELECT * FROM documents WHERE project_id=? ORDER BY id", (p["id"],)).fetchall()
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["Номер", "Тип", "Дата", "Статус", "Сумма, ₽", "Оплачено, ₽", "Долг, ₽", "Причина аннулирования"])
    for d in rows:
        paid = _invoice_paid_kop(conn, d["id"])
        rub, kop = divmod(int(paid), 100)
        trub, tkop = divmod(int(d["total_kop"]), 100)
        debt = int(d["total_kop"] - paid) if d["kind"] == "invoice" and not ("status" in d.keys() and d["status"] == "voided") else 0
        drub, dkop = divmod(debt, 100)
        w.writerow([d["number"], "Акт" if d["kind"] == "act" else "Счёт", d["created_at"][:10],
                    "Аннулирован" if ("status" in d.keys() and d["status"] == "voided") else "Выставлен",
                    f"{trub},{tkop:02d}", f"{rub},{kop:02d}", f"{drub},{dkop:02d}", (d["void_reason"] if "void_reason" in d.keys() and d["void_reason"] else "")])
    data = buf.getvalue().encode("utf-8-sig")
    h.send_response(200)
    h.send_header("Content-Type", "text/csv; charset=utf-8")
    h.send_header("Content-Disposition", f'attachment; filename="documents-{p["id"]}.csv"')
    h.send_header("Content-Length", str(len(data)))
    h.send_header("Cache-Control", "no-store")
    h.send_header("X-Content-Type-Options", "nosniff")
    h.end_headers()
    h.wfile.write(data)


@route("GET", r"/documents/(?P<did>\d+)/print")
def print_document(h, conn, did):
    user = h.require_user(conn, "owner")
    data = document_payload(conn, did, user)
    h.send_html(render_print(data))


def render_print(data):
    d, p, c = data["document"], data["project"], data["company"]
    title = "Акт о приёмке выполненных работ" if d["kind"] == "act" else "Счёт на оплату"
    e = html.escape
    rows = "".join(
        f"<tr><td>{i}</td><td>{e(l['description'])}</td><td>{e(l['unit'])}</td>"
        f"<td class='num'>{fmt_qty(l['qty_milli'])}</td>"
        f"<td class='num'>{fmt_money(l['price_kop'])}</td>"
        f"<td class='num'>{fmt_money(l['amount_kop'])}</td></tr>"
        for i, l in enumerate(data["lines"], 1))
    dt = d["created_at"][:10]
    extra = ("<p>Основание: смета объекта. Работы приняты владельцем.</p>" if d["kind"] == "act"
             else "<p>Оплатите счёт в течение 5 банковских дней. Назначение платежа: "
                  f"оплата по счёту {e(d['number'])} за работы на объекте «{e(p['name'])}».</p>")
    return f"""<!DOCTYPE html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{e(d['number'])} — {e(title)}</title>
<style>
 body {{ font-family: Georgia, 'Times New Roman', serif; color:#111; margin:24px; }}
 .sheet {{ max-width: 760px; margin: 0 auto; }}
 h1 {{ font-size: 20px; margin: 8px 0 2px; }}
 .meta {{ color:#333; margin-bottom:16px; }}
 table {{ border-collapse: collapse; width: 100%; margin: 12px 0; }}
 th, td {{ border: 1px solid #444; padding: 6px 8px; font-size: 14px; text-align:left; }}
 td.num, th.num {{ text-align: right; white-space: nowrap; }}
 .total {{ font-size: 16px; font-weight: bold; text-align:right; }}
 .sign {{ display:flex; justify-content:space-between; margin-top:48px; gap:24px; flex-wrap:wrap; }}
 .sign div {{ min-width: 240px; }}
 .line {{ border-bottom:1px solid #111; height: 28px; }}
 .toolbar {{ max-width:760px; margin: 0 auto 16px; }}
 button {{ font-size:15px; padding:8px 18px; cursor:pointer; }}
 @media print {{ .toolbar {{ display:none; }} body {{ margin: 0; }} }}
</style></head><body>
<div class="toolbar"><button onclick="window.print()">Печать</button>
<span style="color:#555"> Документ печатается отдельно от интерфейса.</span></div>
<div class="sheet">
<h1>{e(title)} № {e(d['number'])}</h1>
<div class="meta">Дата: {dt} &nbsp;•&nbsp; Объект: «{e(p['name'])}», {e(p['address'])}</div>
<p><b>Исполнитель:</b> {e(c['name'])}, ИНН {e(c['inn'])}<br>
<b>Заказчик:</b> {e(c['customer_name'])}</p>
{extra}
<table><thead><tr><th>№</th><th>Работа</th><th>Ед.</th>
<th class="num">Количество</th><th class="num">Ставка</th><th class="num">Сумма</th></tr></thead>
<tbody>{rows}</tbody></table>
<div class="total">Итого: {fmt_money(d['total_kop'])}</div>
<p><b>Сумма прописью:</b> {e(data.get('amount_words', ''))}</p>
<div class="sign">
<div>Исполнитель<div class="line"></div><small>{e(c['name'])}</small></div>
<div>Заказчик<div class="line"></div><small>{e(c['customer_name'])}</small></div>
</div></div></body></html>"""


def valid_date_str(s, field="Дата"):
    s = str(s or "").strip()
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", s):
        raise ApiError(400, f"Поле «{field}» укажите в формате ГГГГ-ММ-ДД")
    try:
        datetime.strptime(s, "%Y-%m-%d")
    except ValueError:
        raise ApiError(400, f"Поле «{field}» не является существующей датой")
    return s


def _detect_cycles(edges):
    """edges: {task_id: depends_on_id|None}. True, если есть цикл зависимостей."""
    for start in edges:
        seen, cur = set(), start
        while cur is not None and cur in edges:
            if cur in seen:
                return True
            seen.add(cur)
            cur = edges.get(cur)
    return False


def _file_kind(filename, mime=""):
    ext = Path(filename or "").suffix.lower()
    m = (mime or "").lower()
    if ext in (".png", ".jpg", ".jpeg", ".webp", ".gif") or m.startswith("image/"):
        return "photo"
    if ext in (".obj", ".stl", ".ply", ".glb", ".gltf", ".ifc") or m.startswith("model/"):
        return "model3d"
    if ext == ".pdf" or m == "application/pdf":
        return "doc"
    return "plan"


def _snag_public(row):
    return {**dict(row), "created_at": row["created_at"], "updated_at": row["updated_at"]}


# ---------- голос: faster-whisper (основной) + whisper.cpp (запасной) ----------

_FW_MODEL = None
_FW_LOCK = threading.Lock()
_FW_SIZES = ("tiny", "base", "small", "medium", "large-v3", "large")


def _fw_package_available():
    try:
        import faster_whisper  # noqa: F401
        return True
    except Exception:
        return False


def _whisper_cpp_available():
    model = os.environ.get("CRM_WHISPER_MODEL", "")
    binary = os.environ.get("CRM_WHISPER_BIN", "whisper-cli")
    bin_ok = bool(shutil.which(binary) or (os.path.isfile(binary) and os.access(binary, os.X_OK)))
    model_ok = bool(model and os.path.isfile(model))
    return bin_ok and model_ok, bin_ok, model_ok


def voice_status():
    ffmpeg_ok = bool(shutil.which("ffmpeg"))
    fw_pkg = _fw_package_available()
    fw_size = (os.environ.get("CRM_WHISPER_MODEL_FW", "") or "").strip()
    cpp_ok, cpp_bin, cpp_model = _whisper_cpp_available()
    reasons = []
    if fw_pkg and ffmpeg_ok:
        engine = "faster-whisper"
    elif cpp_ok and ffmpeg_ok:
        engine = "whisper.cpp"
    else:
        engine = None
        if not fw_pkg:
            reasons.append("пакет faster-whisper не установлен (pip install faster-whisper) — "
                           "или настройте whisper.cpp ниже")
        if not ffmpeg_ok:
            reasons.append("ffmpeg не найден (нужен для перекодирования записи браузера)")
        if fw_pkg and not cpp_ok:
            reasons.append("запасной whisper.cpp не настроен (нужны whisper-cli в PATH и файл "
                           "модели в CRM_WHISPER_MODEL) — это необязательно при faster-whisper")
    return {
        "available": engine is not None,
        "engine": engine,
        "faster_whisper_installed": fw_pkg,
        "faster_whisper_model": fw_size or "small",
        "whisper_cpp_available": cpp_ok and ffmpeg_ok,
        "ffmpeg_found": ffmpeg_ok,
        "reasons": reasons,
    }


def _load_fw_model():
    global _FW_MODEL
    if _FW_MODEL is not None:
        return _FW_MODEL
    with _FW_LOCK:
        if _FW_MODEL is None:
            from faster_whisper import WhisperModel
            size = (os.environ.get("CRM_WHISPER_MODEL_FW", "") or "small").strip() or "small"
            device = (os.environ.get("CRM_WHISPER_DEVICE", "") or "auto").strip() or "auto"
            compute = (os.environ.get("CRM_WHISPER_COMPUTE", "") or "").strip()
            if device == "auto":
                device = "cuda" if _cuda_available() else "cpu"
            if not compute:
                compute = "float16" if device == "cuda" else "int8"
            _FW_MODEL = WhisperModel(size, device=device, compute_type=compute)
    return _FW_MODEL


def _cuda_available():
    try:
        import ctranslate2
        return bool(ctranslate2.get_cuda_device_count())
    except Exception:
        return False


def _decode_audio_f32(audio_bytes):
    """Браузерная запись (webm/opus и т.п.) -> float32 моно 16 кГц для faster-whisper."""
    import numpy as np
    with tempfile.TemporaryDirectory(prefix="crm_voice_") as td:
        src_path = Path(td) / "input.webm"
        src_path.write_bytes(audio_bytes)
        proc = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", str(src_path), "-ar", "16000",
             "-ac", "1", "-f", "f32le", "-"],
            capture_output=True, timeout=60)
        if proc.returncode != 0 or not proc.stdout:
            raise ApiError(500, "Не удалось прочитать запись. Введите текст вручную.")
        return np.frombuffer(proc.stdout, dtype=np.float32).copy()


def _transcribe_faster_whisper(audio_bytes):
    samples = _decode_audio_f32(audio_bytes)
    model = _load_fw_model()
    segments, _info = model.transcribe(samples, language="ru", beam_size=5,
                                       vad_filter=True)
    return "".join(s.text for s in segments).strip()


def _transcribe_whisper_cpp(audio_bytes):
    binary = os.environ.get("CRM_WHISPER_BIN", "whisper-cli")
    model_path = os.environ["CRM_WHISPER_MODEL"]
    with tempfile.TemporaryDirectory(prefix="crm_voice_") as td:
        src_path = Path(td) / "input.webm"
        wav = Path(td) / "input.wav"
        src_path.write_bytes(audio_bytes)
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(src_path),
                        "-ar", "16000", "-ac", "1", str(wav)],
                       check=True, capture_output=True, timeout=60)
        proc = subprocess.run([binary, "-m", model_path, "-f", str(wav), "-l", "ru", "-nt", "-np"],
                              capture_output=True, text=True, timeout=300)
        if proc.returncode != 0:
            raise ApiError(500, "whisper-cli завершился с ошибкой. Проверьте модель и команду "
                                "проверки из README. Введите текст вручную.")
        return proc.stdout.strip()


@route("GET", r"/api/voice/status")
def voice_status_route(h, conn):
    h.require_user(conn)
    h.send_json(voice_status())


@route("POST", r"/api/transcribe")
def transcribe(h, conn):
    h.require_user(conn)  # обе роли могут расшифровывать своё аудио
    st = voice_status()
    if not st["available"]:
        raise ApiError(501, "Расшифровка недоступна: " + "; ".join(st["reasons"]) +
                       ". Введите текст вручную — это полный рабочий путь.")
    audio = h.raw_body(20 * 1024 * 1024)
    try:
        if st["engine"] == "faster-whisper":
            text = _transcribe_faster_whisper(audio)
        else:
            text = _transcribe_whisper_cpp(audio)
    except ApiError:
        raise
    except subprocess.TimeoutExpired:
        raise ApiError(504, "Расшифровка заняла слишком много времени. Введите текст вручную.")
    except subprocess.CalledProcessError:
        raise ApiError(500, "Не удалось перекодировать запись. Введите текст вручную.")
    except Exception as e:
        raise ApiError(500, f"Ошибка расшифровки: {e}. Введите текст вручную.")
    h.send_json({"text": text, "engine": st["engine"]})


# ---------- объекты, команда, компания, журнал, экспорт ----------

@route("GET", r"/api/health")
def health(h, conn):
    h.send_json({"ok": True, "app": "CRM Прораб", "voice_available": voice_status()["available"]})


@route("POST", r"/api/projects/(?P<pid>\d+)/archive")
def archive_project(h, conn, pid):
    user = h.require_user(conn, "owner")
    body = h.json_body()
    reason = str(body.get("reason") or "").strip()[:500]
    with _write_lock:
        conn.execute("BEGIN IMMEDIATE")
        try:
            project = conn.execute(
                "SELECT * FROM projects WHERE id=? AND company_id=?",
                (int(pid), user["company_id"])).fetchone()
            if not project:
                raise ApiError(404, "Объект не найден")
            if project["archived_at"]:
                raise ApiError(409, "Объект уже находится в архиве")
            pending = conn.execute(
                "SELECT COUNT(*) n FROM reports r JOIN tasks t ON t.id=r.task_id "
                "WHERE t.project_id=? AND r.status='submitted'", (project["id"],)).fetchone()["n"]
            unbilled = conn.execute(
                "SELECT COUNT(*) n FROM reports r JOIN tasks t ON t.id=r.task_id "
                "WHERE t.project_id=? AND r.status='accepted' "
                "AND COALESCE(r.accepted_milli,0)>r.invoiced_milli",
                (project["id"],)).fetchone()["n"]
            open_snags = conn.execute(
                "SELECT COUNT(*) n FROM snags WHERE project_id=? AND status!='closed'",
                (project["id"],)).fetchone()["n"]
            outstanding_stock = conn.execute(
                "SELECT COUNT(*) n FROM (SELECT material_id, issued_to_user_id, "
                "SUM(CASE WHEN move_type='out' THEN qty_milli WHEN move_type='return' THEN -qty_milli ELSE 0 END) q "
                "FROM stock_moves WHERE project_id=? AND move_type IN ('out','return') "
                "GROUP BY material_id, issued_to_user_id HAVING q>0)",
                (project["id"],)).fetchone()["n"]
            open_purchases = conn.execute(
                "SELECT COUNT(*) n FROM purchase_requests WHERE project_id=? "
                "AND status IN ('pending','approved','ordered','partially_received')",
                (project["id"],)).fetchone()["n"]
            in_transit_transfers = conn.execute(
                "SELECT COUNT(*) n FROM stock_transfers WHERE company_id=? "
                "AND status='in_transit' AND (source_project_id=? OR destination_project_id=?)",
                (user["company_id"], project["id"], project["id"])).fetchone()["n"]
            active_reservations = conn.execute(
                "SELECT COUNT(*) n FROM stock_reservations WHERE company_id=? "
                "AND project_id=? AND status='active'",
                (user["company_id"], project["id"])).fetchone()["n"]
            advance_balance = conn.execute(
                "SELECT COALESCE((SELECT SUM(amount_kop) FROM customer_advances "
                "WHERE company_id=? AND project_id=?),0) - "
                "COALESCE((SELECT SUM(a.amount_kop - COALESCE((SELECT SUM(rv.amount_kop) "
                "FROM customer_advance_allocation_reversals rv WHERE rv.allocation_id=a.id),0)) "
                "FROM customer_advance_allocations a WHERE a.company_id=? AND a.project_id=?),0) - "
                "COALESCE((SELECT SUM(amount_kop) FROM customer_advance_refunds "
                "WHERE company_id=? AND project_id=?),0) balance",
                (user["company_id"], project["id"], user["company_id"], project["id"],
                 user["company_id"], project["id"])).fetchone()["balance"]
            blockers = []
            if pending: blockers.append({"code":"pending_reports","count":int(pending),"label":"Отчёты ожидают приёмки"})
            if unbilled: blockers.append({"code":"unbilled_accepted","count":int(unbilled),"label":"Принятые объёмы ещё не выставлены"})
            if open_snags: blockers.append({"code":"open_snags","count":int(open_snags),"label":"Есть незакрытые дефекты"})
            if outstanding_stock: blockers.append({"code":"outstanding_stock","count":int(outstanding_stock),"label":"Есть невозвращённые выдачи материалов"})
            if open_purchases: blockers.append({"code":"open_purchase_requests","count":int(open_purchases),"label":"Есть незавершённые заявки и поставки"})
            if in_transit_transfers: blockers.append({"code":"in_transit_transfers","count":int(in_transit_transfers),"label":"Есть незавершённые межобъектные перемещения"})
            if active_reservations: blockers.append({"code":"active_stock_reservations","count":int(active_reservations),"label":"Есть активные резервы материалов"})
            if advance_balance > 0:
                blockers.append({"code":"unallocated_customer_advance","count":1,
                                 "label":f"Незачтённый аванс заказчика: {fmt_money(int(advance_balance))}"})
            if blockers:
                raise ApiError(409, "Нельзя архивировать объект: сначала завершите перечисленные операции.",
                               blockers=blockers)
            archived_at = now_iso()
            conn.execute(
                "UPDATE projects SET archived_at=?, archived_by=?, archive_reason=? WHERE id=?",
                (archived_at, user["id"], reason, project["id"]))
            log_audit(conn, user, "project_archived", "project", project["id"],
                      reason or "Объект перемещён в архив", project_id=project["id"])
            conn.execute("COMMIT")
        except Exception:
            try: conn.execute("ROLLBACK")
            except sqlite3.Error: pass
            raise
    h.send_json({"ok": True, "archived_at": archived_at})


@route("POST", r"/api/projects/(?P<pid>\d+)/restore")
def restore_project(h, conn, pid):
    user = h.require_user(conn, "owner")
    with write_transaction(conn):
        project = conn.execute(
            "SELECT * FROM projects WHERE id=? AND company_id=?",
            (int(pid), user["company_id"])).fetchone()
        if not project:
            raise ApiError(404, "Объект не найден")
        if not project["archived_at"]:
            raise ApiError(409, "Объект уже активен")
        conn.execute(
            "UPDATE projects SET archived_at=NULL, archived_by=NULL, archive_reason='' WHERE id=?",
            (project["id"],))
        log_audit(conn, user, "project_restored", "project", project["id"],
                  "Объект восстановлен из архива", project_id=project["id"])
    h.send_json({"ok": True})


@route("POST", r"/api/projects")
def create_project(h, conn):
    user = h.require_user(conn, "owner")
    body = h.json_body()
    name = str(body.get("name") or "").strip()
    address = str(body.get("address") or "").strip()
    if not name:
        raise ApiError(400, "Укажите название объекта")
    if len(name) > 200 or len(address) > 500:
        raise ApiError(400, "Название или адрес слишком длинные")
    try:
        with write_transaction(conn):
            cur = conn.execute("INSERT INTO projects (company_id, name, address) VALUES (?,?,?)",
                               (user["company_id"], name, address))
            log_audit(conn, user, "project_created", "project", cur.lastrowid,
                      f"Создан объект «{name}»", project_id=cur.lastrowid)
    except sqlite3.IntegrityError as exc:
        if getattr(exc, "sqlite_errorname", "") != "SQLITE_CONSTRAINT_UNIQUE":
            raise
        raise ApiError(400, "Объект с таким названием уже существует в компании")
    h.send_json({"id": cur.lastrowid, "name": name, "address": address}, status=201)


@route("PATCH", r"/api/projects/(?P<pid>\d+)")
def edit_project(h, conn, pid):
    user, p = get_project_owner(conn, h, pid)
    body = h.json_body()
    try:
        with write_transaction(conn):
            current = conn.execute("SELECT * FROM projects WHERE id=? AND company_id=?",
                                   (p["id"], user["company_id"])).fetchone()
            if not current:
                raise ApiError(404, "Объект не найден")
            if current["archived_at"]:
                raise ApiError(409, "Архивный объект нельзя редактировать. Сначала восстановите его.")
            name = str(body.get("name", current["name"])).strip()
            address = str(body.get("address", current["address"])).strip()
            if not name:
                raise ApiError(400, "Название объекта не может быть пустым")
            if len(name) > 200 or len(address) > 500:
                raise ApiError(400, "Название или адрес слишком длинные")
            conn.execute("UPDATE projects SET name=?, address=? WHERE id=?",
                         (name, address, current["id"]))
            log_audit(conn, user, "project_edited", "project", current["id"],
                      f"Объект «{current['name']}» → «{name}»", project_id=current["id"])
    except sqlite3.IntegrityError as exc:
        if getattr(exc, "sqlite_errorname", "") != "SQLITE_CONSTRAINT_UNIQUE":
            raise
        raise ApiError(400, "Объект с таким названием уже существует в компании")
    h.send_json({"ok": True, "name": name, "address": address})


@route("GET", r"/api/team")
def team_list(h, conn):
    user = h.require_user(conn, "owner")
    rows = conn.execute(
        "SELECT u.id, u.username, u.name, u.role, u.is_active,"
        " (SELECT COUNT(*) FROM tasks t WHERE t.assignee_id=u.id) tasks_count"
        " FROM users u WHERE u.company_id=? ORDER BY u.role DESC, u.id",
        (user["company_id"],)).fetchall()
    h.send_json({"users": [dict(r) for r in rows]})


@route("POST", r"/api/users")
def create_user(h, conn):
    user = h.require_user(conn, "owner")
    body = h.json_body()
    username = str(body.get("username") or "").strip()
    name = str(body.get("name") or "").strip()
    role = str(body.get("role") or "").strip()
    password = str(body.get("password") or "")
    if not re.match(r"^[A-Za-z0-9_.-]{3,32}$", username):
        raise ApiError(400, "Логин: 3–32 символа, латиница, цифры, точка, дефис или подчёркивание")
    if not name:
        raise ApiError(400, "Укажите имя сотрудника")
    if role not in ("owner", "foreman"):
        raise ApiError(400, "Выберите роль: владелец или прораб")
    if len(password) < 6:
        raise ApiError(400, "Пароль должен быть не короче 6 символов")
    salt = secrets.token_hex(16)
    password_hash = hash_password(password, salt)
    try:
        with write_transaction(conn):
            if conn.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
                raise ApiError(400, "Такой логин уже занят")
            cur = conn.execute("INSERT INTO users (company_id, username, name, role, salt, password_hash, is_active)"
                               " VALUES (?,?,?,?,?,?,1)",
                               (user["company_id"], username, name, role, salt, password_hash))
            log_audit(conn, user, "user_created", "user", cur.lastrowid,
                      f"Создан {role}: {name} ({username})")
    except sqlite3.IntegrityError as exc:
        if getattr(exc, "sqlite_errorname", "") != "SQLITE_CONSTRAINT_UNIQUE":
            raise
        raise ApiError(400, "Такой логин уже занят")
    h.send_json({"id": cur.lastrowid, "username": username, "name": name,
                 "role": role, "is_active": 1}, status=201)


def _set_user_active(h, conn, uid, active):
    user = h.require_user(conn, "owner")
    # Число активных владельцев и изменение учётной записи должны проверяться
    # под одной write-транзакцией: иначе два параллельных запроса могут
    # одновременно увидеть двух владельцев и отключить обоих.
    with _write_lock:
        conn.execute("BEGIN IMMEDIATE")
        try:
            target = conn.execute("SELECT * FROM users WHERE id=? AND company_id=?",
                                  (int(uid), user["company_id"])).fetchone()
            if not target:
                raise ApiError(404, "Пользователь не найден")
            if not active and target["id"] == user["id"]:
                raise ApiError(400, "Нельзя отключить самого себя")
            if not active and target["role"] == "owner":
                n = conn.execute(
                    "SELECT COUNT(*) c FROM users WHERE company_id=? AND role='owner' AND is_active=1",
                    (user["company_id"],)).fetchone()["c"]
                if n <= 1:
                    raise ApiError(400, "Нельзя отключить последнего активного владельца компании")
            conn.execute("UPDATE users SET is_active=? WHERE id=?",
                         (1 if active else 0, target["id"]))
            if not active:
                conn.execute("DELETE FROM sessions WHERE user_id=?", (target["id"],))
            log_audit(conn, user, "user_activated" if active else "user_deactivated", "user", target["id"],
                      f"{'Включён' if active else 'Отключён'} пользователь {target['name']} ({target['username']})")
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    h.send_json({"ok": True, "id": target["id"], "is_active": 1 if active else 0})


@route("POST", r"/api/users/(?P<uid>\d+)/deactivate")
def deactivate_user(h, conn, uid):
    _set_user_active(h, conn, uid, False)


@route("POST", r"/api/users/(?P<uid>\d+)/activate")
def activate_user(h, conn, uid):
    _set_user_active(h, conn, uid, True)


@route("PATCH", r"/api/company")
def edit_company(h, conn):
    user = h.require_user(conn, "owner")
    body = h.json_body()
    with write_transaction(conn):
        current = conn.execute("SELECT * FROM companies WHERE id=?",
                               (user["company_id"],)).fetchone()
        if not current:
            raise ApiError(404, "Компания не найдена")
        name = str(body.get("name", current["name"])).strip()
        inn = str(body.get("inn", current["inn"])).replace(" ", "").replace("\u00a0", "")
        customer = str(body.get("customer_name", current["customer_name"])).strip()
        if not name:
            raise ApiError(400, "Название компании не может быть пустым")
        if inn and (not inn.isdigit() or len(inn) not in (10, 12)):
            raise ApiError(400, "ИНН должен состоять из 10 или 12 цифр (или оставьте пустым)")
        conn.execute("UPDATE companies SET name=?, inn=?, customer_name=? WHERE id=?",
                     (name, inn, customer, current["id"]))
        log_audit(conn, user, "company_edited", "company", current["id"],
                  f"Компания «{name}», ИНН {inn or '—'}, заказчик {customer or '—'}")
    h.send_json({"ok": True, "company": {"id": current["id"], "name": name, "inn": inn,
                                          "customer_name": customer}})


_DADATA_PARTY_URL = "https://suggestions.dadata.ru/suggestions/api/4_1/rs/suggest/party"


@route("GET", r"/api/integrations/dadata/status")
def dadata_status(h, conn):
    h.require_user(conn, "owner")
    h.send_json({"configured": bool(os.environ.get("DADATA_API_TOKEN", "").strip())})


@route("POST", r"/api/integrations/dadata/party-suggest")
def dadata_suggest_party(h, conn):
    h.require_user(conn, "owner")
    token = os.environ.get("DADATA_API_TOKEN", "").strip()
    if not token:
        raise ApiError(503, "Поиск DaData не настроен на сервере (DADATA_API_TOKEN отсутствует)")
    body = h.json_body()
    if not isinstance(body, dict):
        raise ApiError(400, "Ожидается JSON-объект с поисковой строкой")
    raw_query = body.get("query")
    if not isinstance(raw_query, str):
        raise ApiError(400, "Укажите поисковую строку")
    query = raw_query.strip()
    if len(query) < 2 or len(query) > 300 or any(ord(char) < 32 for char in query):
        raise ApiError(400, "Поисковая строка должна содержать 2–300 символов без управляющих знаков")

    payload = json.dumps({"query": query, "count": 5}, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        _DADATA_PARTY_URL,
        data=payload,
        headers={
            "Authorization": f"Token {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=8) as response:
            raw_response = response.read(262145)
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            raise ApiError(429, "DaData ограничила частоту запросов. Повторите позже") from exc
        if exc.code in (401, 403):
            raise ApiError(502, "DaData отклонила ключ или доступ. Проверьте DADATA_API_TOKEN") from exc
        raise ApiError(502, f"DaData вернула ошибку HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ApiError(502, "Не удалось связаться с DaData. Проверьте сеть и повторите позже") from exc

    if len(raw_response) > 262144:
        raise ApiError(502, "Ответ DaData превысил допустимый размер")
    try:
        upstream = json.loads(raw_response.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ApiError(502, "DaData вернула некорректный ответ") from exc
    records = upstream.get("suggestions") if isinstance(upstream, dict) else None
    if not isinstance(records, list):
        raise ApiError(502, "DaData вернула неожиданный формат ответа")

    suggestions = []
    for record in records[:5]:
        if not isinstance(record, dict):
            continue
        data = record.get("data")
        data = data if isinstance(data, dict) else {}
        names = data.get("name")
        names = names if isinstance(names, dict) else {}
        value = str(record.get("value") or "").strip()[:1000]
        company_name = str(names.get("short_with_opf") or names.get("full_with_opf") or value).strip()[:500]
        raw_inn = str(data.get("inn") or "").strip()
        inn = raw_inn if raw_inn.isdigit() and len(raw_inn) in (10, 12) else ""
        if value or company_name or inn:
            suggestions.append({"value": value, "name": company_name, "inn": inn})
    h.send_json({"suggestions": suggestions})


@route("GET", r"/api/audit")
def audit_all(h, conn):
    user = h.require_user(conn, "owner")
    q = parse_qs(urlparse(h.path).query)
    try:
        limit = int((q.get("limit") or ["100"])[0])
    except ValueError:
        limit = 100
    limit = max(1, min(limit, 500))
    rows = conn.execute("SELECT * FROM audit_events WHERE company_id=? ORDER BY id DESC LIMIT ?",
                        (user["company_id"], limit)).fetchall()
    h.send_json({"events": [dict(r) for r in rows]})


@route("GET", r"/api/projects/(?P<pid>\d+)/audit")
def audit_project(h, conn, pid):
    user, p = get_project_owner(conn, h, pid)
    rows = conn.execute("SELECT * FROM audit_events WHERE company_id=? AND project_id=?"
                        " ORDER BY id DESC LIMIT 200", (user["company_id"], p["id"])).fetchall()
    h.send_json({"events": [dict(r) for r in rows]})


def _milli_plain(milli):
    sign = "-" if milli < 0 else ""
    v = abs(int(milli))
    whole, frac = divmod(v, 1000)
    if frac == 0:
        return f"{sign}{whole}"
    return f"{sign}{whole},{str(frac).zfill(3).rstrip('0')}"


@route("GET", r"/api/projects/(?P<pid>\d+)/estimate/export\.csv")
def export_estimate(h, conn, pid):
    user, p = get_project_owner(conn, h, pid)
    items = conn.execute("SELECT * FROM estimate_items WHERE project_id=? ORDER BY id",
                         (p["id"],)).fetchall()
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["Наименование", "Единица", "Количество", "Цена"])
    for it in items:
        rub, kop = divmod(it["price_kop"], 100)
        w.writerow([it["name"], it["unit"], _milli_plain(it["qty_milli"]), f"{rub},{kop:02d}"])
    data = buf.getvalue().encode("utf-8-sig")
    h.send_response(200)
    h.send_header("Content-Type", "text/csv; charset=utf-8")
    h.send_header("Content-Disposition", f'attachment; filename="smeta-{p["id"]}.csv"')
    h.send_header("Content-Length", str(len(data)))
    h.send_header("Cache-Control", "no-store")
    h.send_header("X-Content-Type-Options", "nosniff")
    h.end_headers()
    h.wfile.write(data)


# ---------- анализ 3D-мешей (trimesh при наличии, иначе встроенный парсер) ----------

def _mesh_stats_builtin(ext, data):
    """Минимум для OBJ/STL/PLY без trimesh: треугольники, вершины, bbox, объём/площадь по STL/OBJ."""
    tris = []
    if ext == "stl":
        # бинарный STL: 80 заголовок + uint32 count + 50 байт/треугольник
        if len(data) >= 84:
            import struct as _st
            n = _st.unpack_from("<I", data, 80)[0]
            if 84 + n * 50 == len(data) and n > 0:
                for i in range(n):
                    vals = _st.unpack_from("<12fH", data, 84 + i * 50)
                    tris.append(((vals[3], vals[4], vals[5]), (vals[6], vals[7], vals[8]), (vals[9], vals[10], vals[11])))
        if not tris:
            text = data.decode("utf-8", "ignore")
            verts = []
            for line in text.splitlines():
                p = line.strip().split()
                if len(p) >= 4 and p[0] == "vertex":
                    verts.append(tuple(float(x) for x in p[1:4]))
            for i in range(0, len(verts) - 2, 3):
                tris.append(tuple(verts[i:i + 3]))
    elif ext == "obj":
        text = data.decode("utf-8", "ignore")
        verts = []
        for line in text.splitlines():
            p = line.strip().split()
            if len(p) >= 4 and p[0] == "v":
                verts.append(tuple(float(x) for x in p[1:4]))
            elif p and p[0] == "f" and len(p) >= 4:
                idx = []
                ok = True
                for tok in p[1:4]:
                    try:
                        ii = int(tok.split("/")[0])
                    except Exception:
                        ok = False; break
                    idx.append(verts[ii - 1] if ii > 0 else verts[len(verts) + ii])
                if ok:
                    tris.append(tuple(idx))
    elif ext == "ply":
        text = data.decode("utf-8", "ignore")
        verts, faces, mode = [], [], None
        for line in text.splitlines():
            s = line.strip()
            if s == "end_header":
                mode = "data"; continue
            if mode != "data" or not s:
                continue
            p = s.split()
            if len(p) >= 3 and faces == [] and len(verts) >= 0 and _is_float(p[0]):
                try:
                    verts.append((float(p[0]), float(p[1]), float(p[2]))); continue
                except Exception:
                    pass
            if p and p[0].isdigit() and len(p) >= 4:
                try:
                    faces.append(tuple(int(x) for x in p[1:4]))
                except Exception:
                    pass
        for f in faces:
            if all(0 <= i < len(verts) for i in f):
                tris.append(tuple(verts[i] for i in f))
    if not tris:
        raise ApiError(400, "Не удалось разобрать треугольники модели (поддерживаются OBJ/STL/PLY; GLB — только скачать)")
    allv = [v for t in tris for v in t]
    mins = [min(v[i] for v in allv) for i in range(3)]
    maxs = [max(v[i] for v in allv) for i in range(3)]
    dims = [maxs[i] - mins[i] for i in range(3)]
    area = 0.0; vol6 = 0.0
    for a, b, c in tris:
        ux, uy, uz = b[0]-a[0], b[1]-a[1], b[2]-a[2]
        vx, vy, vz = c[0]-a[0], c[1]-a[1], c[2]-a[2]
        cx, cy, cz = uy*vz-uz*vy, uz*vx-ux*vz, ux*vy-uy*vx
        area += 0.5 * (cx*cx + cy*cy + cz*cz) ** 0.5
        vol6 += (a[0]*(b[1]*c[2]-b[2]*c[1]) - a[1]*(b[0]*c[2]-b[2]*c[0]) + a[2]*(b[0]*c[1]-b[1]*c[0]))
    return {
        "engine": "builtin", "triangles": len(tris),
        "vertices": len({v for v in allv}),
        "bounds_min": [round(x, 6) for x in mins], "bounds_max": [round(x, 6) for x in maxs],
        "dimensions": [round(x, 6) for x in dims],
        "surface_area": round(area, 6), "volume": round(abs(vol6) / 6.0, 6),
        "watertight": None,
    }


def _is_float(s):
    try:
        float(s); return True
    except Exception:
        return False


def _mesh_stats(ext, data):
    # trimesh — основной путь, если установлен (см. requirements.txt, опционально).
    try:
        import trimesh  # type: ignore
        import io as _io
        loaded = trimesh.load(_io.BytesIO(data), file_type=ext, process=False)
        meshes = []
        if hasattr(loaded, "geometry"):
            meshes = list(loaded.geometry.values())
        elif isinstance(loaded, (list, tuple)):
            meshes = list(loaded)
        else:
            meshes = [loaded]
        faces = sum(len(m.faces) for m in meshes if hasattr(m, "faces"))
        verts = sum(len(m.vertices) for m in meshes if hasattr(m, "vertices"))
        if faces == 0:
            raise ValueError("нет треугольников")
        # scene bounds/volume: суммируем по мешам
        mins = [float("inf")] * 3; maxs = [float("-inf")] * 3
        area = 0.0; vol = 0.0; watertight = True
        for m in meshes:
            if not hasattr(m, "bounds"):
                continue
            for i in range(3):
                mins[i] = min(mins[i], float(m.bounds[0][i])); maxs[i] = max(maxs[i], float(m.bounds[1][i]))
            area += float(getattr(m, "area", 0.0) or 0.0)
            try:
                vol += abs(float(m.volume))
            except Exception:
                pass
            watertight = watertight and bool(getattr(m, "is_watertight", True))
        return {
            "engine": "trimesh", "triangles": int(faces), "vertices": int(verts),
            "bounds_min": [round(x, 6) for x in mins], "bounds_max": [round(x, 6) for x in maxs],
            "dimensions": [round(maxs[i]-mins[i], 6) for i in range(3)],
            "surface_area": round(area, 6), "volume": round(vol, 6),
            "watertight": bool(watertight),
        }
    except ImportError:
        return _mesh_stats_builtin(ext, data)
    except ApiError:
        raise
    except Exception:
        # trimesh не справился с файлом — пробуем встроенный парсер, иначе честная ошибка
        return _mesh_stats_builtin(ext, data)


@route("GET", r"/api/files/(?P<fid>\d+)/mesh-info")
def file_mesh_info(h, conn, fid):
    user = h.require_user(conn)
    row = _get_file_checked(conn, user, fid)
    if row["kind"] != "model3d":
        raise ApiError(400, "Анализ меша доступен только для 3D-моделей")
    ext = Path(row["name"]).suffix.lower().lstrip(".")
    data = bytes(row["data"])
    if ext in ("glb", "gltf"):
        # Честный локальный анализ GLB/GLTF без рендера: только заголовок/JSON-метаданные.
        info = {"engine": "glb-header", "format": ext.upper(), "rendered": False,
                "note": "Рендер GLB/GLTF в CRM не выполняется: файл можно скачать и открыть в BIM/3D-программе. Здесь показаны только метаданные из заголовка."}
        try:
            if ext == "glb":
                import struct as _st
                if len(data) < 20 or data[:4] != b"glTF":
                    raise ApiError(400, "Файл не похож на GLB (нет заголовка glTF)")
                _ver, _len = _st.unpack_from("<II", data, 4)
                clen, ctype = _st.unpack_from("<I4s", data, 12)
                js = json.loads(data[20:20 + clen].decode("utf-8", "ignore"))
            else:
                js = json.loads(data.decode("utf-8", "ignore"))
            asset = js.get("asset") or {}
            info.update({
                "generator": asset.get("generator", ""),
                "version": asset.get("version", ""),
                "meshes": len(js.get("meshes") or []),
                "nodes": len(js.get("nodes") or []),
                "accessors": len(js.get("accessors") or []),
                "materials": len(js.get("materials") or []),
                "scenes": len(js.get("scenes") or []),
            })
        except ApiError:
            raise
        except Exception:
            info["parse_error"] = "Не удалось прочитать JSON-метаданные GLB/GLTF"
        info.update({"file_id": row["id"], "name": row["name"], "size_bytes": row["size_bytes"]})
        h.send_json(info)
        return
    if ext == "ifc":
        # IFC: только текстовые метаданные заголовка, без BIM-рендера и без внешних библиотек.
        text = data[:2 * 1024 * 1024].decode("utf-8", "ignore")
        def _ifc_field(key):
            # В заголовке IFC поля идут без '=': FILE_NAME(...); FILE_SCHEMA(('IFC4'));
            m = re.search(rf"{key}\s*(?:=\s*)?\((.*)\)\s*;", text, re.S)
            return (m.group(1).strip()[:500] if m else "")
        entities = re.findall(r"^#\d+\s*=\s*([A-Z0-9_]+)", text, re.M)
        info = {"engine": "ifc-header", "format": "IFC", "rendered": False,
                "note": "BIM-рендер IFC в CRM не выполняется: файл можно скачать и открыть в BIM-программе. Здесь показаны только метаданные заголовка и счётчики сущностей.",
                "file_name": _ifc_field("FILE_NAME"), "file_schema": _ifc_field("FILE_SCHEMA"),
                "entities_total": len(entities),
                "ifc_wall": sum(1 for e in entities if e == "IFCWALL"),
                "ifc_slab": sum(1 for e in entities if e == "IFCSLAB"),
                "ifc_door": sum(1 for e in entities if e == "IFCDOOR"),
                "ifc_window": sum(1 for e in entities if e == "IFCWINDOW"),
                "ifc_space": sum(1 for e in entities if e == "IFCSPACE"),
                "file_id": row["id"], "name": row["name"], "size_bytes": row["size_bytes"]}
        h.send_json(info)
        return
    if ext not in ("obj", "stl", "ply"):
        raise ApiError(400, "Анализ доступен для OBJ/STL/PLY (меш), GLB/GLTF и IFC (только метаданные, без рендера)")
    stats = _mesh_stats(ext, data)
    stats.update({"file_id": row["id"], "name": row["name"], "size_bytes": row["size_bytes"]})
    h.send_json(stats)


# ---------- смены и учёт времени (идеи pyworkforce / solidtime / kimai, своя лёгкая модель) ----------

def _valid_time_str(s, field="Время"):
    s = str(s or "").strip()
    if not re.match(r"^\d{2}:\d{2}$", s):
        raise ApiError(400, f"Поле «{field}» укажите в формате ЧЧ:ММ")
    hh, mm = int(s[:2]), int(s[3:5])
    if hh > 23 or mm > 59:
        raise ApiError(400, f"Поле «{field}» не является существующим временем")
    return s


def _project_member(conn, user, pid):
    """Проверяет доступ к объекту по явному назначению прораба, а не по наличию исторической задачи."""
    p = conn.execute("SELECT * FROM projects WHERE id=? AND company_id=?",
                     (int(pid), user["company_id"])).fetchone()
    if not p:
        raise ApiError(404, "Объект не найден")
    if user["role"] == "foreman":
        assigned = conn.execute(
            "SELECT 1 FROM project_members pm JOIN users u ON u.id=pm.user_id "
            "WHERE pm.project_id=? AND pm.company_id=? AND pm.user_id=? "
            "AND u.company_id=pm.company_id AND u.role='foreman' AND u.is_active=1",
            (p["id"], user["company_id"], user["id"])).fetchone()
        if not assigned:
            raise ApiError(403, "Вы не назначены на этот объект")
    elif user["role"] != "owner":
        raise ApiError(403, "Недостаточно прав для доступа к объекту")
    return p

def _shift_user(conn, company_id, uid, field="Сотрудник"):
    u = conn.execute("SELECT * FROM users WHERE id=? AND company_id=? AND is_active=1",
                     (uid, company_id)).fetchone()
    if not u:
        raise ApiError(400, f"Выберите {field.lower()} — активного сотрудника компании")
    return u


def _ensure_project_foreman_member(conn, actor, project, target):
    """Фиксирует членство прораба, если его назначили на объект через рабочую операцию."""
    if target["role"] != "foreman":
        return False
    added = conn.execute(
        "INSERT OR IGNORE INTO project_members (company_id, project_id, user_id, assigned_by, created_at) "
        "VALUES (?,?,?,?,?)",
        (project["company_id"], project["id"], target["id"], actor["id"], now_iso())
    ).rowcount
    if added:
        log_audit(conn, actor, "project_member_assigned", "project_member", target["id"],
                  f"Прораб {target['name']} назначен на объект", project_id=project["id"])
    return bool(added)


@route("GET", r"/api/projects/(?P<pid>\d+)/members")
def list_project_members(h, conn, pid):
    user = h.require_user(conn, "owner")
    project = _project_member(conn, user, pid)
    members = conn.execute(
        "SELECT pm.user_id, u.name, u.username, u.is_active, pm.assigned_by, "
        "COALESCE(a.name, '') assigned_by_name, pm.created_at "
        "FROM project_members pm JOIN users u ON u.id=pm.user_id "
        "LEFT JOIN users a ON a.id=pm.assigned_by "
        "WHERE pm.company_id=? AND pm.project_id=? AND u.role='foreman' "
        "ORDER BY u.is_active DESC, u.name COLLATE NOCASE, u.id",
        (user["company_id"], project["id"])).fetchall()
    foremen = conn.execute(
        "SELECT id, name, username FROM users "
        "WHERE company_id=? AND role='foreman' AND is_active=1 "
        "ORDER BY name COLLATE NOCASE, id",
        (user["company_id"],)).fetchall()
    assigned_ids = {int(row["user_id"]) for row in members}
    available = [dict(row) for row in foremen if int(row["id"]) not in assigned_ids]
    h.send_json({
        "members": [dict(row) for row in members],
        "available_foremen": available,
    })


@route("POST", r"/api/projects/(?P<pid>\d+)/members")
def assign_project_member(h, conn, pid):
    user = h.require_user(conn, "owner")
    project = _project_member(conn, user, pid)
    body = h.json_body()
    try:
        foreman_id = int(body.get("user_id"))
    except (TypeError, ValueError):
        raise ApiError(400, "Выберите прораба")
    with write_transaction(conn):
        current_project = conn.execute(
            "SELECT * FROM projects WHERE id=? AND company_id=?",
            (project["id"], user["company_id"])).fetchone()
        if not current_project:
            raise ApiError(404, "Объект не найден")
        if current_project["archived_at"]:
            raise ApiError(409, "Нельзя назначить сотрудника на архивный объект")
        target = conn.execute(
            "SELECT * FROM users WHERE id=? AND company_id=? AND is_active=1 AND role='foreman'",
            (foreman_id, user["company_id"])).fetchone()
        if not target:
            raise ApiError(400, "Выберите активного прораба своей компании")
        added = conn.execute(
            "INSERT OR IGNORE INTO project_members "
            "(company_id, project_id, user_id, assigned_by, created_at) VALUES (?,?,?,?,?)",
            (user["company_id"], current_project["id"], target["id"], user["id"], now_iso())
        ).rowcount
        if added:
            log_audit(conn, user, "project_member_assigned", "project_member", target["id"],
                      f"Прораб {target['name']} назначен на объект",
                      project_id=current_project["id"])
    h.send_json({
        "ok": True, "user_id": target["id"], "already_assigned": not bool(added),
    }, status=200 if not added else 201)


@route("GET", r"/api/projects/(?P<pid>\d+)/shifts")
def list_shifts(h, conn, pid):
    user = h.require_user(conn)
    p = _project_member(conn, user, pid)
    sql = ("SELECT s.*, u.name user_name FROM shifts s JOIN users u ON u.id=s.user_id "
           "WHERE s.project_id=?")
    params = [p["id"]]
    if user["role"] == "foreman":
        sql += " AND s.user_id=?"
        params.append(user["id"])
    sql += " ORDER BY s.work_date DESC, s.start_time, s.id DESC"
    rows = conn.execute(sql, params).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            sh, sm = int(d["start_time"][:2]), int(d["start_time"][3:5])
            eh, em = int(d["end_time"][:2]), int(d["end_time"][3:5])
            mins = (eh * 60 + em) - (sh * 60 + sm)
            if mins < 0:
                mins += 24 * 60
            d["duration_minutes"] = mins
            d["is_night"] = d["end_time"] < d["start_time"]
        except Exception:
            d["duration_minutes"] = None
            d["is_night"] = False
        out.append(d)
    h.send_json({"shifts": out})

@route("POST", r"/api/projects/(?P<pid>\d+)/shifts")
def create_shift(h, conn, pid):
    user = h.require_user(conn, "owner")
    p = _project_member(conn, user, pid)
    body = h.json_body()
    work_date = valid_date_str(body.get("work_date"), "Дата смены")
    start_t = _valid_time_str(body.get("start_time") or "08:00", "Начало смены")
    end_t = _valid_time_str(body.get("end_time") or "17:00", "Конец смены")
    if end_t == start_t:
        raise ApiError(400, "Начало и конец смены совпадают: укажите длительность смены")
    note = str(body.get("note") or "").strip()[:500]
    _sm = int(start_t[:2]) * 60 + int(start_t[3:5])
    _em = int(end_t[:2]) * 60 + int(end_t[3:5])
    _dur = _em - _sm + (24 * 60 if _em < _sm else 0)

    with _write_lock:
        conn.execute("BEGIN IMMEDIATE")
        try:
            target = _shift_user(conn, p["company_id"], body.get("user_id"))
            _ensure_project_foreman_member(conn, user, p, target)
            cur = conn.execute(
                "INSERT INTO shifts (company_id, project_id, user_id, work_date, start_time, end_time, note, created_by, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (p["company_id"], p["id"], target["id"], work_date, start_t, end_t, note, user["id"], now_iso()))
            log_audit(conn, user, "shift_created", "shift", cur.lastrowid,
                      f"{target['name']}: {work_date} {start_t}–{end_t} ({_dur} мин{' , ночная' if _em < _sm else ''})",
                      project_id=p["id"])
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    h.send_json({"id": cur.lastrowid, "duration_minutes": _dur, "is_night": _em < _sm}, status=201)


@route("DELETE", r"/api/shifts/(?P<sid>\d+)")
def delete_shift(h, conn, sid):
    user = h.require_user(conn, "owner")
    row = conn.execute("SELECT * FROM shifts WHERE id=? AND company_id=?",
                       (int(sid), user["company_id"])).fetchone()
    if not row:
        raise ApiError(404, "Смена не найдена")
    with write_transaction(conn):
        current = conn.execute("SELECT * FROM shifts WHERE id=? AND company_id=?",
                               (int(sid), user["company_id"])).fetchone()
        if not current:
            raise ApiError(404, "Смена не найдена")
        conn.execute("DELETE FROM shifts WHERE id=?", (current["id"],))
        log_audit(conn, user, "shift_deleted", "shift", current["id"],
                  f"Смена {current['work_date']} удалена", project_id=current["project_id"])
    h.send_json({"ok": True})


@route("GET", r"/api/projects/(?P<pid>\d+)/time-entries")
def list_time_entries(h, conn, pid):
    user = h.require_user(conn)
    p = _project_member(conn, user, pid)
    sql = ("SELECT t.*, u.name user_name FROM time_entries t JOIN users u ON u.id=t.user_id "
           "WHERE t.project_id=?")
    params = [p["id"]]
    if user["role"] == "foreman":
        sql += " AND t.user_id=?"
        params.append(user["id"])
    sql += " ORDER BY t.work_date DESC, t.id DESC"
    rows = conn.execute(sql, params).fetchall()
    total_sql = "SELECT COALESCE(SUM(minutes),0) m FROM time_entries WHERE project_id=?"
    total_params = [p["id"]]
    if user["role"] == "foreman":
        total_sql += " AND user_id=?"
        total_params.append(user["id"])
    total = conn.execute(total_sql, total_params).fetchone()["m"]
    h.send_json({"entries": [dict(r) for r in rows], "total_minutes": int(total)})

@route("POST", r"/api/projects/(?P<pid>\d+)/time-entries")
def create_time_entry(h, conn, pid):
    user = h.require_user(conn)
    p = _project_member(conn, user, pid)
    body = h.json_body()
    work_date = valid_date_str(body.get("work_date"), "Дата")
    raw_min = body.get("minutes")
    try:
        minutes = int(str(raw_min).strip())
    except Exception:
        raise ApiError(400, "Минуты укажите целым числом больше нуля")
    if minutes <= 0 or minutes > 24 * 60:
        raise ApiError(400, "Минуты должны быть от 1 до 1440 за одну запись")
    kind = str(body.get("kind") or "work").strip()
    if kind not in ("work", "break", "travel", "other", "vacation", "sick", "dayoff"):
        raise ApiError(400, "Вид записи: работа, перерыв, дорога, прочее, отпуск, больничный или выходной")
    note = str(body.get("note") or "").strip()[:500]

    with _write_lock:
        conn.execute("BEGIN IMMEDIATE")
        try:
            # Для владельца статус сотрудника проверяется внутри транзакции.
            # Прораб уже аутентифицирован как активный пользователь.
            if user["role"] == "owner":
                target = _shift_user(conn, p["company_id"], body.get("user_id") or user["id"])
            else:
                target = conn.execute(
                    "SELECT * FROM users WHERE id=? AND company_id=? AND role='foreman' AND is_active=1",
                    (user["id"], p["company_id"])).fetchone()
                if not target:
                    raise ApiError(403, "Учётная запись прораба отключена")
            _ensure_project_foreman_member(conn, user, p, target)
            cur = conn.execute(
                "INSERT INTO time_entries (company_id, project_id, user_id, work_date, minutes, kind, note, created_by, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (p["company_id"], p["id"], target["id"], work_date, minutes, kind, note, user["id"], now_iso()))
            log_audit(conn, user, "time_entry_created", "time_entry", cur.lastrowid,
                      f"{target['name']}: {work_date}, {minutes} мин ({kind})", project_id=p["id"])
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    h.send_json({"id": cur.lastrowid, "minutes": minutes}, status=201)


@route("DELETE", r"/api/time-entries/(?P<tid>\d+)")
def delete_time_entry(h, conn, tid):
    user = h.require_user(conn, "owner")
    row = conn.execute("SELECT * FROM time_entries WHERE id=? AND company_id=?",
                       (int(tid), user["company_id"])).fetchone()
    if not row:
        raise ApiError(404, "Запись времени не найдена")
    with write_transaction(conn):
        current = conn.execute("SELECT * FROM time_entries WHERE id=? AND company_id=?",
                               (int(tid), user["company_id"])).fetchone()
        if not current:
            raise ApiError(404, "Запись времени не найдена")
        conn.execute("DELETE FROM time_entries WHERE id=?", (current["id"],))
        log_audit(conn, user, "time_entry_deleted", "time_entry", current["id"],
                  f"Запись {current['work_date']} ({current['minutes']} мин) удалена",
                  project_id=current["project_id"])
    h.send_json({"ok": True})


@route("GET", r"/api/projects/(?P<pid>\d+)/timesheet/export\.csv")
def export_timesheet(h, conn, pid):
    user = h.require_user(conn, "owner")
    p = _project_member(conn, user, pid)
    rows = conn.execute(
        "SELECT t.*, u.name user_name FROM time_entries t JOIN users u ON u.id=t.user_id "
        "WHERE t.project_id=? ORDER BY t.work_date, u.name, t.id", (p["id"],)).fetchall()
    labels = {"work": "Работа", "break": "Перерыв", "travel": "Дорога", "other": "Прочее",
              "vacation": "Отпуск", "sick": "Больничный", "dayoff": "Выходной"}
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["Дата", "Сотрудник", "Вид", "Минуты", "Часы", "Примечание"])
    for r in rows:
        w.writerow([r["work_date"], r["user_name"], labels.get(r["kind"], r["kind"]),
                    r["minutes"], f"{r['minutes'] / 60:.2f}".replace(".", ","), r["note"]])
    w.writerow([])
    w.writerow(["ИТОГО", "", "", sum(r["minutes"] for r in rows),
                f"{sum(r['minutes'] for r in rows) / 60:.2f}".replace(".", ",")])
    data = buf.getvalue().encode("utf-8-sig")
    h.send_response(200)
    h.send_header("Content-Type", "text/csv; charset=utf-8")
    h.send_header("Content-Disposition", f'attachment; filename="timesheet-{p["id"]}.csv"')
    h.send_header("Content-Length", str(len(data)))
    h.send_header("Cache-Control", "no-store")
    h.send_header("X-Content-Type-Options", "nosniff")
    h.end_headers()
    h.wfile.write(data)


# ---------- склад материалов объекта (журнал движений, остаток не перезаписывается) ----------

# ---------- заявки на закупку и приёмка поставок ----------

def _purchase_snapshot(conn, request_row):
    request = dict(request_row)
    return {
        "status": request["status"], "need_by": request["need_by"],
        "comment": request["comment"], "supplier": request["supplier"],
        "order_number": request["order_number"],
        "expected_delivery": request["expected_delivery"],
        "lines": [{
            "material_id": row["material_id"], "name": row["name_snapshot"],
            "unit": row["unit_snapshot"], "qty_milli": row["qty_milli"],
        } for row in conn.execute(
            "SELECT * FROM purchase_request_lines WHERE request_id=? ORDER BY id",
            (request["id"],)).fetchall()],
    }


def _log_purchase_history(conn, user, request_id, action, details):
    conn.execute(
        "INSERT INTO purchase_request_history "
        "(company_id, purchase_request_id, actor_id, actor_name, action, details_json, created_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (user["company_id"], request_id, user["id"], user.get("name", ""),
         action, json.dumps(details, ensure_ascii=False, sort_keys=True), now_iso()))


def _planned_material_price(conn, company_id, material):
    """Цена из справочника на момент фиксации заявки; None означает отсутствие плана."""
    row = conn.execute(
        "SELECT price_kop FROM price_book WHERE company_id=? "
        "AND name=? COLLATE NOCASE AND unit=? COLLATE NOCASE ORDER BY id DESC LIMIT 1",
        (int(company_id), material["name"], material["unit"])).fetchone()
    return int(row["price_kop"]) if row else None


def _purchase_payload(conn, request_row):
    request = dict(request_row)
    lines = [dict(r) for r in conn.execute(
        "SELECT * FROM purchase_request_lines WHERE request_id=? ORDER BY id",
        (request["id"],))]
    request["lines"] = lines
    request["requested_by_name"] = conn.execute(
        "SELECT name FROM users WHERE id=?", (request["requested_by"],)).fetchone()["name"]
    if request.get("decision_by"):
        row = conn.execute("SELECT name FROM users WHERE id=?", (request["decision_by"],)).fetchone()
        request["decision_by_name"] = row["name"] if row else ""
    history = []
    for row in conn.execute(
        "SELECT id, actor_name, action, details_json, created_at "
        "FROM purchase_request_history WHERE purchase_request_id=? ORDER BY id",
        (request["id"],)).fetchall():
        entry = dict(row)
        try:
            entry["details"] = json.loads(entry.pop("details_json") or "{}")
        except (TypeError, ValueError):
            entry["details"] = {}
        history.append(entry)
    request["history"] = history
    request["documents"] = [dict(row) for row in conn.execute(
        "SELECT pd.id, pd.doc_type, pd.purchase_receipt_id, pd.created_at, "
        "f.id file_id, f.name, f.mime, f.size_bytes "
        "FROM purchase_documents pd JOIN project_files f ON f.id=pd.file_id "
        "WHERE pd.purchase_request_id=? ORDER BY pd.id", (request["id"],)).fetchall()]
    request["deliveries"] = [dict(row) for row in conn.execute(
        "SELECT d.id, d.delivery_ref, d.transport_cost_kop, d.status, d.created_at, d.allocated_at, "
        "(SELECT COUNT(*) FROM purchase_receipts r WHERE r.delivery_id=d.id) receipt_count "
        "FROM purchase_deliveries d WHERE d.purchase_request_id=? ORDER BY d.id", (request["id"],)).fetchall()]
    return request



@route("GET", r"/api/suppliers")
def list_suppliers(h, conn):
    user = h.require_user(conn, "owner")
    rows = conn.execute(
        "SELECT s.*, COUNT(DISTINCT pr.id) order_count FROM suppliers s "
        "LEFT JOIN purchase_requests pr ON pr.supplier_id=s.id AND pr.company_id=s.company_id "
        "WHERE s.company_id=? GROUP BY s.id ORDER BY s.is_active DESC, s.name COLLATE NOCASE",
        (user["company_id"],)).fetchall()
    # Один проход по приёмкам компании вместо отдельного SQL-запроса на каждого поставщика.
    # Округление каждой строки сохраняется: суммируем уже округлённые суммы строк, а не
    # округляем общий объём поставщика (это важно при дробных количествах).
    received_by_supplier = {}
    receipt_rows = conn.execute(
        "SELECT pr.supplier_id, rc.qty_milli, rc.price_kop "
        "FROM purchase_receipts rc "
        "JOIN purchase_requests pr ON pr.id=rc.purchase_request_id "
        "WHERE pr.company_id=? AND pr.supplier_id IS NOT NULL",
        (user["company_id"],)).fetchall()
    for receipt in receipt_rows:
        supplier_id = int(receipt["supplier_id"])
        line_value = line_amount_kop(int(receipt["qty_milli"]), int(receipt["price_kop"]))
        received_by_supplier[supplier_id] = received_by_supplier.get(supplier_id, 0) + line_value

    out = []
    for row in rows:
        item = dict(row)
        item["received_value_kop"] = received_by_supplier.get(int(row["id"]), 0)
        out.append(item)
    h.send_json({"suppliers": out})


@route("POST", r"/api/suppliers")
def create_supplier(h, conn):
    user = h.require_user(conn, "owner")
    body = h.json_body()
    name = str(body.get("name") or "").strip()[:200]
    if not name:
        raise ApiError(400, "Укажите наименование поставщика")
    name_key = " ".join(name.casefold().split())
    inn = re.sub(r"\s+", "", str(body.get("inn") or ""))
    if inn and not re.fullmatch(r"\d{10}|\d{12}", inn):
        raise ApiError(400, "ИНН должен содержать 10 или 12 цифр")
    values = (name, name_key, inn, str(body.get("contact_name") or "").strip()[:160],
              str(body.get("phone") or "").strip()[:40], str(body.get("email") or "").strip()[:160],
              str(body.get("note") or "").strip()[:1000])
    with write_transaction(conn):
        existing = conn.execute("SELECT * FROM suppliers WHERE company_id=? AND name_key=?",
                                (user["company_id"], name_key)).fetchone()
        if existing:
            h.send_json({"supplier": dict(existing), "idempotent": True})
            return
        cur = conn.execute(
            "INSERT INTO suppliers (company_id,name,name_key,inn,contact_name,phone,email,note,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (user["company_id"], *values, now_iso(), now_iso()))
        row = conn.execute("SELECT * FROM suppliers WHERE id=?", (cur.lastrowid,)).fetchone()
        log_audit(conn, user, "supplier_created", "supplier", row["id"], f"Добавлен поставщик: {name}")
    h.send_json({"supplier": dict(row), "idempotent": False}, status=201)


@route("PATCH", r"/api/suppliers/(?P<sid>\d+)")
def update_supplier(h, conn, sid):
    user = h.require_user(conn, "owner")
    body = h.json_body()
    allowed = {"name", "inn", "contact_name", "phone", "email", "note", "is_active"}
    if not body or not set(body).issubset(allowed):
        raise ApiError(400, "Переданы недопустимые или пустые поля поставщика")
    if "is_active" in body and not isinstance(body["is_active"], bool):
        raise ApiError(400, "Поле is_active должно быть логическим значением true или false")
    with write_transaction(conn):
        row = conn.execute("SELECT * FROM suppliers WHERE id=? AND company_id=?",
                           (int(sid), user["company_id"])).fetchone()
        if not row:
            raise ApiError(404, "Поставщик не найден")
        name = str(body.get("name", row["name"]) or "").strip()[:200]
        if not name:
            raise ApiError(400, "Наименование поставщика не может быть пустым")
        name_key = " ".join(name.casefold().split())
        inn = re.sub(r"\s+", "", str(body.get("inn", row["inn"]) or ""))
        if inn and not re.fullmatch(r"\d{10}|\d{12}", inn):
            raise ApiError(400, "ИНН должен содержать 10 или 12 цифр")
        try:
            conn.execute(
                "UPDATE suppliers SET name=?,name_key=?,inn=?,contact_name=?,phone=?,email=?,note=?,is_active=?,updated_at=? "
                "WHERE id=? AND company_id=?",
                (name,name_key,inn,str(body.get("contact_name",row["contact_name"]) or "").strip()[:160],
                 str(body.get("phone",row["phone"]) or "").strip()[:40],
                 str(body.get("email",row["email"]) or "").strip()[:160],
                 str(body.get("note",row["note"]) or "").strip()[:1000],
                 int(bool(body.get("is_active",row["is_active"]))),now_iso(),row["id"],user["company_id"]))
        except sqlite3.IntegrityError:
            raise ApiError(409, "Поставщик с таким названием уже существует")
        updated = conn.execute("SELECT * FROM suppliers WHERE id=?", (row["id"],)).fetchone()
        log_audit(conn, user, "supplier_updated", "supplier", row["id"], f"Обновлён поставщик: {name}")
    h.send_json({"supplier": dict(updated)})


@route("GET", r"/api/suppliers/(?P<sid>\d+)/price-history")
def supplier_price_history(h, conn, sid):
    user = h.require_user(conn, "owner")
    supplier = conn.execute("SELECT * FROM suppliers WHERE id=? AND company_id=?",
                            (int(sid), user["company_id"])).fetchone()
    if not supplier:
        raise ApiError(404, "Поставщик не найден")
    rows = conn.execute(
        "SELECT rc.id receipt_id, rc.qty_milli, rc.price_kop, rc.created_at, "
        "COALESCE(a.transport_cost_kop,0) transport_cost_kop, "
        "pr.id purchase_request_id, pr.order_number, pr.project_id, p.name project_name, "
        "ln.name_snapshot material_name, ln.unit_snapshot material_unit "
        "FROM purchase_receipts rc JOIN purchase_requests pr ON pr.id=rc.purchase_request_id "
        "JOIN purchase_request_lines ln ON ln.id=rc.line_id JOIN projects p ON p.id=pr.project_id "
        "LEFT JOIN purchase_delivery_allocations a ON a.receipt_id=rc.id "
        "WHERE pr.company_id=? AND pr.supplier_id=? ORDER BY rc.id DESC LIMIT 200",
        (user["company_id"], supplier["id"])).fetchall()
    prices = []
    for row in rows:
        item = dict(row)
        qty_milli = int(item["qty_milli"])
        transport_kop = int(item["transport_cost_kop"])
        item["transport_per_unit_kop"] = (transport_kop * 1000 + qty_milli // 2) // qty_milli
        item["landed_price_kop"] = int(item["price_kop"]) + item["transport_per_unit_kop"]
        prices.append(item)
    h.send_json({"supplier": dict(supplier), "prices": prices})



@route("GET", r"/api/procurement/analytics")
def procurement_analytics(h, conn):
    user = h.require_user(conn, "owner")
    rows = conn.execute(
        "SELECT rc.id receipt_id, rc.qty_milli, rc.price_kop, rc.created_at, "
        "ln.planned_price_kop, COALESCE(a.transport_cost_kop,0) transport_cost_kop, "
        "pr.supplier_id, COALESCE(s.name, pr.supplier, 'Без поставщика') supplier_name, "
        "ln.name_snapshot material_name, ln.unit_snapshot material_unit "
        "FROM purchase_receipts rc JOIN purchase_requests pr ON pr.id=rc.purchase_request_id "
        "JOIN purchase_request_lines ln ON ln.id=rc.line_id "
        "LEFT JOIN suppliers s ON s.id=pr.supplier_id "
        "LEFT JOIN purchase_delivery_allocations a ON a.receipt_id=rc.id "
        "WHERE rc.company_id=? ORDER BY rc.id DESC",
        (user["company_id"],))
    receipts_considered = 0
    groups = {}
    for row in rows:
        receipts_considered += 1
        qty = int(row["qty_milli"])
        price = int(row["price_kop"])
        transport = int(row["transport_cost_kop"])
        goods_value = line_amount_kop(qty, price)
        transport_per_unit = (transport * 1000 + qty // 2) // qty
        landed_price = price + transport_per_unit
        key = (row["material_name"].casefold(), row["material_unit"].casefold(),
               int(row["supplier_id"]) if row["supplier_id"] is not None
               else row["supplier_name"].casefold())
        item = groups.get(key)
        if item is None:
            item = {
                "material_name": row["material_name"], "material_unit": row["material_unit"],
                "supplier_id": row["supplier_id"], "supplier_name": row["supplier_name"],
                "qty_milli": 0, "goods_value_kop": 0, "transport_cost_kop": 0,
                "receipt_count": 0, "last_received_at": row["created_at"],
                "last_supplier_price_kop": price, "last_landed_price_kop": landed_price,
                "planned_qty_milli": 0, "planned_value_kop": 0,
                "planned_actual_value_kop": 0,
            }
            groups[key] = item
        item["qty_milli"] += qty
        item["goods_value_kop"] += goods_value
        item["transport_cost_kop"] += transport
        if row["planned_price_kop"] is not None:
            planned_price = int(row["planned_price_kop"])
            item["planned_qty_milli"] += qty
            item["planned_value_kop"] += line_amount_kop(qty, planned_price)
            item["planned_actual_value_kop"] += goods_value + transport
        item["receipt_count"] += 1
    result = []
    for item in groups.values():
        qty = item["qty_milli"]
        landed_value = item["goods_value_kop"] + item["transport_cost_kop"]
        item["landed_value_kop"] = landed_value
        item["average_supplier_price_kop"] = (item["goods_value_kop"] * 1000 + qty // 2) // qty
        item["average_landed_price_kop"] = (landed_value * 1000 + qty // 2) // qty
        item["last_price_vs_average_kop"] = (
            item["last_landed_price_kop"] - item["average_landed_price_kop"])
        if item["planned_qty_milli"]:
            planned_qty = item["planned_qty_milli"]
            planned_value = item["planned_value_kop"]
            item["planned_average_price_kop"] = (planned_value * 1000 + planned_qty // 2) // planned_qty
            item["variance_kop"] = item["planned_actual_value_kop"] - planned_value
            item["variance_basis_points"] = (
                (item["variance_kop"] * 10000 + (planned_value // 2 if item["variance_kop"] >= 0 else -(planned_value // 2)))
                // planned_value if planned_value else None)
        else:
            item["planned_average_price_kop"] = None
            item["variance_kop"] = None
            item["variance_basis_points"] = None
        result.append(item)
    result.sort(key=lambda x: (x["material_name"].casefold(),
                               x["average_landed_price_kop"],
                               x["supplier_name"].casefold()))
    h.send_json({"rows": result, "truncated": False,
                 "receipts_considered": receipts_considered})


def _build_procurement_price_trends(rows):
    """Месячные цены по идентификатору материала, единице и поставщику."""
    groups = {}
    for row in rows:
        month = str(row["created_at"] or "")[:7]
        if not re.fullmatch(r"\d{4}-\d{2}", month):
            continue
        qty = int(row["qty_milli"] or 0)
        if qty <= 0:
            continue
        price = int(row["price_kop"])
        transport = int(row["transport_cost_kop"] or 0)
        material_id = row["material_id"]
        material_key = (("id", int(material_id)) if material_id is not None
                        else ("name", str(row["material_name"]).casefold().strip()))
        unit_key = str(row["material_unit"]).casefold().strip()
        supplier_key = (("id", int(row["supplier_id"])) if row["supplier_id"] is not None
                        else ("name", str(row["supplier_name"]).casefold().strip()))
        key = (material_key, unit_key, supplier_key)
        item = groups.setdefault(key, {
            "material_id": material_id, "material_name": row["material_name"],
            "material_unit": row["material_unit"], "supplier_id": row["supplier_id"],
            "supplier_name": row["supplier_name"], "months": {},
        })
        bucket = item["months"].setdefault(month, {
            "qty_milli": 0, "goods_value_kop": 0, "transport_cost_kop": 0,
            "receipt_count": 0, "order_ids": set(),
        })
        bucket["qty_milli"] += qty
        bucket["goods_value_kop"] += line_amount_kop(qty, price)
        bucket["transport_cost_kop"] += transport
        bucket["receipt_count"] += 1
        if row["purchase_request_id"] is not None:
            bucket["order_ids"].add(int(row["purchase_request_id"]))

    series, alerts = [], []
    for item in groups.values():
        months = []
        previous = None
        for month in sorted(item["months"]):
            bucket = item["months"][month]
            qty = bucket["qty_milli"]
            goods = bucket["goods_value_kop"]
            landed = goods + bucket["transport_cost_kop"]
            point = {
                "month": month, "qty_milli": qty, "goods_value_kop": goods,
                "transport_cost_kop": bucket["transport_cost_kop"],
                "receipt_count": bucket["receipt_count"],
                "order_count": len(bucket["order_ids"]),
                "average_supplier_price_kop": (goods * 1000 + qty // 2) // qty,
                "average_landed_price_kop": (landed * 1000 + qty // 2) // qty,
            }
            months.append(point)
            if previous and month == _next_calendar_month(previous["month"]):
                # Частичные приёмки одного заказа — одно независимое наблюдение.
                if previous["order_count"] >= 2 and point["order_count"] >= 2:
                    old = previous["average_landed_price_kop"]
                    new = point["average_landed_price_kop"]
                    if old > 0 and (new - old) * 100 >= old * 20:
                        alerts.append({
                            "material_id": item["material_id"],
                            "material_name": item["material_name"],
                            "material_unit": item["material_unit"],
                            "supplier_id": item["supplier_id"],
                            "supplier_name": item["supplier_name"],
                            "from_month": previous["month"], "month": month,
                            "previous_price_kop": old, "current_price_kop": new,
                            "increase_kop": new - old,
                            "increase_basis_points": ((new - old) * 10000 + old // 2) // old,
                            "previous_receipts": previous["receipt_count"],
                            "current_receipts": point["receipt_count"],
                            "previous_orders": previous["order_count"],
                            "current_orders": point["order_count"],
                        })
            previous = point
        series.append({
            "material_id": item["material_id"],
            "material_name": item["material_name"], "material_unit": item["material_unit"],
            "supplier_id": item["supplier_id"], "supplier_name": item["supplier_name"],
            "months": months,
        })
    series.sort(key=lambda x: (x["material_name"].casefold(),
                               x["material_unit"].casefold(),
                               x["supplier_name"].casefold()))
    alerts.sort(key=lambda x: (-x["increase_basis_points"],
                               x["material_name"].casefold(), x["supplier_name"].casefold()))
    return series, alerts

def _next_calendar_month(month):
    year, number = int(month[:4]), int(month[5:7])
    if number == 12:
        year, number = year + 1, 1
    else:
        number += 1
    return f"{year:04d}-{number:02d}"


@route("GET", r"/api/procurement/price-trends")
def procurement_price_trends(h, conn):
    user = h.require_user(conn, "owner")
    rows = conn.execute(
        "SELECT rc.qty_milli, rc.price_kop, rc.created_at, rc.purchase_request_id, "
        "COALESCE(a.transport_cost_kop,0) transport_cost_kop, pr.supplier_id, "
        "COALESCE(s.name, pr.supplier, 'Без поставщика') supplier_name, "
        "ln.material_id, ln.name_snapshot material_name, ln.unit_snapshot material_unit "
        "FROM purchase_receipts rc "
        "JOIN purchase_requests pr ON pr.id=rc.purchase_request_id "
        "JOIN purchase_request_lines ln ON ln.id=rc.line_id "
        "LEFT JOIN suppliers s ON s.id=pr.supplier_id "
        "LEFT JOIN purchase_delivery_allocations a ON a.receipt_id=rc.id "
        "WHERE rc.company_id=? ORDER BY rc.created_at DESC, rc.id DESC",
        (user["company_id"],))
    receipts_considered = conn.execute(
        "SELECT COUNT(*) FROM purchase_receipts WHERE company_id=?",
        (user["company_id"],)).fetchone()[0]
    series, alerts = _build_procurement_price_trends(rows)
    h.send_json({
        "series": series, "alerts": alerts, "truncated": False,
        "receipts_considered": int(receipts_considered),
        "alert_rule": {"minimum_orders_per_month": 2, "increase_percent": 20,
                       "comparison": "предыдущий календарный месяц, цена с доставкой"},
    })


@route("GET", r"/api/projects/(?P<pid>\d+)/procurement/analytics")
def project_procurement_analytics(h, conn, pid):
    user = h.require_user(conn, "owner")
    project = conn.execute(
        "SELECT id, name FROM projects WHERE id=? AND company_id=?",
        (int(pid), user["company_id"])).fetchone()
    if not project:
        raise ApiError(404, "Объект не найден")

    rows = conn.execute(
        "SELECT rc.id receipt_id, rc.qty_milli, rc.price_kop, rc.created_at, "
        "ln.planned_price_kop, COALESCE(a.transport_cost_kop,0) transport_cost_kop, "
        "ln.name_snapshot material_name, ln.unit_snapshot material_unit "
        "FROM purchase_receipts rc "
        "JOIN purchase_requests pr ON pr.id=rc.purchase_request_id "
        "JOIN purchase_request_lines ln ON ln.id=rc.line_id "
        "LEFT JOIN purchase_delivery_allocations a ON a.receipt_id=rc.id "
        "WHERE rc.company_id=? AND pr.project_id=? ORDER BY rc.id DESC",
        (user["company_id"], project["id"]))
    receipt_count = 0
    groups = {}
    total_goods = total_transport = total_planned = total_comparable_actual = 0
    planned_qty_total = comparable_qty_total = total_qty = 0
    for row in rows:
        receipt_count += 1
        qty = int(row["qty_milli"])
        goods = line_amount_kop(qty, int(row["price_kop"]))
        transport = int(row["transport_cost_kop"])
        actual = goods + transport
        total_qty += qty
        total_goods += goods
        total_transport += transport
        key = (row["material_name"].casefold(), row["material_unit"].casefold())
        item = groups.get(key)
        if item is None:
            item = {
                "material_name": row["material_name"], "material_unit": row["material_unit"],
                "qty_milli": 0, "goods_value_kop": 0, "transport_cost_kop": 0,
                "actual_value_kop": 0, "planned_qty_milli": 0,
                "planned_value_kop": 0, "comparable_actual_kop": 0,
                "receipt_count": 0, "last_received_at": row["created_at"],
            }
            groups[key] = item
        item["qty_milli"] += qty
        item["goods_value_kop"] += goods
        item["transport_cost_kop"] += transport
        item["actual_value_kop"] += actual
        item["receipt_count"] += 1
        if row["planned_price_kop"] is not None:
            planned = line_amount_kop(qty, int(row["planned_price_kop"]))
            item["planned_qty_milli"] += qty
            item["planned_value_kop"] += planned
            item["comparable_actual_kop"] += actual
            total_planned += planned
            total_comparable_actual += actual
            planned_qty_total += qty
            comparable_qty_total += qty

    result = []
    for item in groups.values():
        qty = item["qty_milli"]
        planned_qty = item["planned_qty_milli"]
        item["average_actual_price_kop"] = (
            (item["actual_value_kop"] * 1000 + qty // 2) // qty if qty else 0)
        item["planned_average_price_kop"] = (
            (item["planned_value_kop"] * 1000 + planned_qty // 2) // planned_qty
            if planned_qty else None)
        item["variance_kop"] = (
            item["comparable_actual_kop"] - item["planned_value_kop"]
            if planned_qty else None)
        item["variance_basis_points"] = (
            (item["variance_kop"] * 10000 + (item["planned_value_kop"] // 2
             if item["variance_kop"] >= 0 else -(item["planned_value_kop"] // 2)))
            // item["planned_value_kop"]
            if planned_qty and item["planned_value_kop"] else None)
        item["plan_coverage_qty_milli"] = planned_qty
        result.append(item)
    result.sort(key=lambda x: (
        x["variance_kop"] is None,
        -(abs(x["variance_kop"]) if x["variance_kop"] is not None else 0),
        x["material_name"].casefold()))
    summary = {
        "receipt_count": receipt_count,
        "qty_milli": total_qty,
        "goods_value_kop": total_goods,
        "transport_cost_kop": total_transport,
        "actual_value_kop": total_goods + total_transport,
        "planned_qty_milli": planned_qty_total,
        "planned_value_kop": total_planned,
        "comparable_actual_kop": total_comparable_actual,
        "variance_kop": (total_comparable_actual - total_planned
                         if planned_qty_total else None),
        "variance_basis_points": (
            ((total_comparable_actual - total_planned) * 10000
             + ((total_planned // 2) if total_comparable_actual >= total_planned
                else -(total_planned // 2))) // total_planned
            if total_planned else None),
        "plan_coverage_qty_milli": planned_qty_total,
    }
    h.send_json({"project": dict(project), "summary": summary,
                 "rows": result, "truncated": False})


@route("GET", r"/api/projects/(?P<pid>\d+)/purchase-requests")
def list_purchase_requests(h, conn, pid):
    user = h.require_user(conn)
    project = _project_member(conn, user, pid)
    if user["role"] == "owner":
        rows = conn.execute(
            "SELECT * FROM purchase_requests WHERE project_id=? AND company_id=? ORDER BY id DESC",
            (project["id"], user["company_id"])).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM purchase_requests WHERE project_id=? AND company_id=? AND requested_by=? ORDER BY id DESC",
            (project["id"], user["company_id"], user["id"])).fetchall()
    h.send_json({"requests": [_purchase_payload(conn, r) for r in rows]})


@route("POST", r"/api/projects/(?P<pid>\d+)/purchase-requests")
def create_purchase_request(h, conn, pid):
    user = h.require_user(conn)
    project = _project_member(conn, user, pid)
    body = h.json_body()
    need_by = valid_date_str(body.get("need_by"), "Дата необходимости")
    comment = str(body.get("comment") or "").strip()[:1000]
    request_id = str(body.get("request_id") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", request_id):
        raise ApiError(400, "Нужен request_id длиной 8–64 символа для защиты от повторной заявки")
    items = body.get("items")
    if not isinstance(items, list) or not items or len(items) > 50:
        raise ApiError(400, "Добавьте от 1 до 50 позиций материалов")
    prepared, seen = [], set()
    for item in items:
        if not isinstance(item, dict):
            raise ApiError(400, "Некорректная позиция заявки")
        try:
            material_id = int(item.get("material_id"))
        except (TypeError, ValueError):
            raise ApiError(400, "Выберите материал из склада объекта")
        if material_id in seen:
            raise ApiError(400, "Один материал нельзя указывать в заявке дважды")
        seen.add(material_id)
        material = conn.execute(
            "SELECT * FROM materials WHERE id=? AND project_id=? AND company_id=?",
            (material_id, project["id"], user["company_id"])).fetchone()
        if not material:
            raise ApiError(404, "Материал не найден на этом объекте")
        qty = qty_to_milli(item.get("qty"), "Количество")
        if qty > 10 ** 12:
            raise ApiError(400, "Количество слишком большое")
        prepared.append((material, qty))
    fingerprint = hashlib.sha256(json.dumps(
        {"project_id": project["id"], "need_by": need_by, "comment": comment,
         "items": [{"material_id": m["id"], "qty_milli": q} for m, q in prepared]},
        ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    with write_transaction(conn):
        existing = conn.execute(
            "SELECT * FROM purchase_requests WHERE company_id=? AND request_id=?",
            (user["company_id"], request_id)).fetchone()
        if existing:
            if (existing["requested_by"] != user["id"] or existing["project_id"] != project["id"]
                    or existing["request_fingerprint"] != fingerprint):
                raise ApiError(409, "Этот request_id уже использован для другой заявки")
            h.send_json({"request": _purchase_payload(conn, existing), "idempotent": True})
            return
        fresh = conn.execute(
            "SELECT * FROM projects WHERE id=? AND company_id=?",
            (project["id"], user["company_id"])).fetchone()
        if not fresh or fresh["archived_at"]:
            raise ApiError(409, "Нельзя создавать заявку для архивного объекта")
        cur = conn.execute(
            "INSERT INTO purchase_requests (company_id, project_id, requested_by, status, need_by, comment, request_id, request_fingerprint, created_at, updated_at) "
            "VALUES (?,?,?,'pending',?,?,?,?,?,?)",
            (user["company_id"], project["id"], user["id"], need_by, comment, request_id,
             fingerprint, now_iso(), now_iso()))
        request_id = cur.lastrowid
        for material, qty in prepared:
            planned_price = _planned_material_price(conn, user["company_id"], material)
            conn.execute(
                "INSERT INTO purchase_request_lines "
                "(request_id, material_id, name_snapshot, unit_snapshot, qty_milli, planned_price_kop) "
                "VALUES (?,?,?,?,?,?)",
                (request_id, material["id"], material["name"], material["unit"], qty, planned_price))
        log_audit(conn, user, "purchase_request_created", "purchase_request", request_id,
                  f"Заявка на закупку: позиций {len(prepared)}, требуется к {need_by}",
                  project_id=project["id"])
        created_row = conn.execute(
            "SELECT * FROM purchase_requests WHERE id=?", (request_id,)).fetchone()
        _log_purchase_history(conn, user, request_id, "created", {
            "summary": f"Создана заявка: позиций {len(prepared)}, требуется к {need_by}",
            "snapshot": _purchase_snapshot(conn, created_row),
        })
    row = conn.execute("SELECT * FROM purchase_requests WHERE id=?", (request_id,)).fetchone()
    h.send_json({"request": _purchase_payload(conn, row), "idempotent": False}, status=201)


@route("POST", r"/api/purchase-requests/(?P<rid>\d+)/decision")
def decide_purchase_request(h, conn, rid):
    user = h.require_user(conn, "owner")
    body = h.json_body()
    action = str(body.get("action") or "").strip()
    comment = str(body.get("comment") or "").strip()[:1000]
    if action not in ("approve", "reject"):
        raise ApiError(400, "Решение: approve или reject")
    if action == "reject" and not comment:
        raise ApiError(400, "Для отклонения укажите причину")
    with write_transaction(conn):
        request = conn.execute(
            "SELECT * FROM purchase_requests WHERE id=? AND company_id=?",
            (int(rid), user["company_id"])).fetchone()
        if not request:
            raise ApiError(404, "Заявка не найдена")
        if request["status"] != "pending":
            raise ApiError(409, "Заявка уже рассмотрена")
        before_snapshot = _purchase_snapshot(conn, request)
        adjustment_note = ""
        if action == "approve" and "items" in body:
            items = body.get("items")
            if not isinstance(items, list) or not items or len(items) > 50:
                raise ApiError(400, "Для корректировки укажите от 1 до 50 позиций")
            prepared, seen = [], set()
            for item in items:
                if not isinstance(item, dict):
                    raise ApiError(400, "Некорректная позиция заявки")
                try:
                    material_id = int(item.get("material_id"))
                except (TypeError, ValueError):
                    raise ApiError(400, "Выберите материал из склада объекта")
                if material_id in seen:
                    raise ApiError(400, "Один материал нельзя указывать в заявке дважды")
                seen.add(material_id)
                material = conn.execute(
                    "SELECT * FROM materials WHERE id=? AND project_id=? AND company_id=?",
                    (material_id, request["project_id"], user["company_id"])).fetchone()
                if not material:
                    raise ApiError(404, "Материал не найден на этом объекте")
                qty = qty_to_milli(item.get("qty"), "Количество")
                if qty > 10 ** 12:
                    raise ApiError(400, "Количество слишком большое")
                prepared.append((material, qty))
            old_lines = conn.execute(
                "SELECT * FROM purchase_request_lines WHERE request_id=? ORDER BY id",
                (request["id"],)).fetchall()
            old_plan_prices = {int(row["material_id"]): row["planned_price_kop"] for row in old_lines}
            before = [{
                "material_id": row["material_id"], "name": row["name_snapshot"],
                "qty_milli": row["qty_milli"], "planned_price_kop": row["planned_price_kop"],
            } for row in old_lines]
            after = [{
                "material_id": material["id"], "name": material["name"], "qty_milli": qty,
            } for material, qty in prepared]
            if before != after:
                conn.execute("DELETE FROM purchase_request_lines WHERE request_id=?", (request["id"],))
                for material, qty in prepared:
                    if int(material["id"]) in old_plan_prices:
                        # Существующая строка сохраняет исходный снимок, включая None
                        # для исторических заявок, созданных до появления плановой цены.
                        planned_price = old_plan_prices[int(material["id"])]
                    else:
                        planned_price = _planned_material_price(conn, user["company_id"], material)
                    conn.execute(
                        "INSERT INTO purchase_request_lines "
                        "(request_id, material_id, name_snapshot, unit_snapshot, qty_milli, planned_price_kop) "
                        "VALUES (?,?,?,?,?,?)",
                        (request["id"], material["id"], material["name"], material["unit"], qty, planned_price))
                adjustment_note = " Корректировка позиций: " + json.dumps(
                    {"before": before, "after": after}, ensure_ascii=False, separators=(",", ":"))[:2500]
        if action == "approve" and "need_by" in body:
            need_by = valid_date_str(body.get("need_by"), "Дата необходимости")
            if need_by != request["need_by"]:
                adjustment_note += f" Срок изменён: {request['need_by']} → {need_by}."
                conn.execute("UPDATE purchase_requests SET need_by=? WHERE id=?",
                             (need_by, request["id"]))
        if action == "approve" and "request_comment" in body:
            revised_comment = str(body.get("request_comment") or "").strip()[:1000]
            if revised_comment != request["comment"]:
                adjustment_note += " Комментарий заявки скорректирован."
                conn.execute("UPDATE purchase_requests SET comment=? WHERE id=?",
                             (revised_comment, request["id"]))
        status = "approved" if action == "approve" else "rejected"
        conn.execute(
            "UPDATE purchase_requests SET status=?, decision_by=?, decided_at=?, decision_comment=?, updated_at=? WHERE id=?",
            (status, user["id"], now_iso(), comment, now_iso(), request["id"]))
        log_audit(conn, user, "purchase_request_" + action, "purchase_request", request["id"],
                  ("Заявка согласована." + adjustment_note if action == "approve"
                   else "Заявка отклонена: " + comment),
                  project_id=request["project_id"])
        approved_row = conn.execute(
            "SELECT * FROM purchase_requests WHERE id=?", (request["id"],)).fetchone()
        _log_purchase_history(conn, user, request["id"], action, {
            "summary": ("Заявка согласована" if action == "approve" else "Заявка отклонена")
                       + ("; внесены корректировки" if adjustment_note else ""),
            "decision_comment": comment,
            "before": before_snapshot,
            "after": _purchase_snapshot(conn, approved_row),
        })
        response_request = _purchase_payload(conn, approved_row)
    h.send_json({"ok": True, "status": status, "request": response_request})



@route("POST", r"/api/purchase-requests/(?P<rid>\d+)/files")
def upload_purchase_document(h, conn, rid):
    user = h.require_user(conn, "owner")
    body = h.json_body()
    filename = str(body.get("filename") or "").replace("\\", "/").split("/")[-1].strip()[:200]
    ext = Path(filename).suffix.lower()
    doc_type = str(body.get("doc_type") or "other")
    if doc_type not in ("invoice", "waybill", "act", "other"):
        raise ApiError(400, "Неизвестный тип документа")
    if ext not in (".pdf", ".jpg", ".jpeg", ".png", ".webp"):
        raise ApiError(400, "Допустимы только PDF, JPG, PNG и WebP")
    try:
        data = base64.b64decode(body.get("content_b64") or "", validate=True)
    except Exception:
        raise ApiError(400, "Не удалось прочитать содержимое файла")
    if not data:
        raise ApiError(400, "Файл пуст")
    if len(data) > 25 * 1024 * 1024:
        raise ApiError(400, "Файл больше 25 МБ")
    signatures = {
        ".pdf": ("application/pdf", data.startswith(b"%PDF-")),
        ".jpg": ("image/jpeg", data.startswith(b"\xff\xd8\xff")),
        ".jpeg": ("image/jpeg", data.startswith(b"\xff\xd8\xff")),
        ".png": ("image/png", data.startswith(b"\x89PNG\r\n\x1a\n")),
        ".webp": ("image/webp", len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"),
    }
    mime, signature_ok = signatures[ext]
    if not signature_ok:
        raise ApiError(400, "Содержимое файла не соответствует его расширению")
    try:
        receipt_id = int(body["receipt_id"]) if body.get("receipt_id") not in (None, "") else None
    except (TypeError, ValueError):
        raise ApiError(400, "Некорректная ссылка на приёмку")
    with write_transaction(conn):
        request = conn.execute(
            "SELECT pr.*, p.archived_at FROM purchase_requests pr "
            "JOIN projects p ON p.id=pr.project_id "
            "WHERE pr.id=? AND pr.company_id=?",
            (int(rid), user["company_id"])).fetchone()
        if not request:
            raise ApiError(404, "Заявка на закупку не найдена")
        if request["archived_at"]:
            raise ApiError(409, "Нельзя прикреплять документы к архивному объекту")
        if receipt_id is not None:
            receipt = conn.execute(
                "SELECT id FROM purchase_receipts WHERE id=? AND purchase_request_id=? AND company_id=?",
                (receipt_id, request["id"], user["company_id"])).fetchone()
            if not receipt:
                raise ApiError(404, "Приёмка не найдена в этой заявке")
        cur = conn.execute(
            "INSERT INTO project_files (project_id, company_id, kind, name, mime, size_bytes, data, created_by, created_at) "
            "VALUES (?,?, 'doc', ?, ?, ?, ?, ?, ?)",
            (request["project_id"], user["company_id"], filename, mime, len(data), data, user["id"], now_iso()))
        file_id = cur.lastrowid
        doc = conn.execute(
            "INSERT INTO purchase_documents (company_id, purchase_request_id, purchase_receipt_id, file_id, doc_type, created_by, created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (user["company_id"], request["id"], receipt_id, file_id, doc_type, user["id"], now_iso()))
        log_audit(conn, user, "purchase_document_uploaded", "purchase_request", request["id"],
                  f"Прикреплён документ {filename} ({doc_type})", project_id=request["project_id"])
        _log_purchase_history(conn, user, request["id"], "document_attached", {
            "summary": f"Прикреплён документ: {filename}",
            "document": {"id": doc.lastrowid, "file_id": file_id, "name": filename,
                         "doc_type": doc_type, "receipt_id": receipt_id},
        })
    h.send_json({"id": doc.lastrowid, "file_id": file_id, "name": filename,
                 "mime": mime, "doc_type": doc_type}, status=201)


@route("PATCH", r"/api/purchase-requests/(?P<rid>\d+)/order")
def update_purchase_order(h, conn, rid):
    user = h.require_user(conn, "owner")
    body = h.json_body()
    supplier = str(body.get("supplier") or "").strip()[:200]
    order_number = str(body.get("order_number") or "").strip()[:100]
    expected_raw = body.get("expected_delivery")
    expected = valid_date_str(expected_raw, "Планируемая дата поставки") if expected_raw else None
    if not supplier:
        raise ApiError(400, "Укажите поставщика")
    if not order_number:
        raise ApiError(400, "Укажите номер заказа или накладной поставщика")
    with write_transaction(conn):
        request = conn.execute(
            "SELECT * FROM purchase_requests WHERE id=? AND company_id=?",
            (int(rid), user["company_id"])).fetchone()
        if not request:
            raise ApiError(404, "Заявка не найдена")
        if request["status"] not in ("approved", "ordered"):
            raise ApiError(409, "Заказ можно оформить только по согласованной заявке")
        before_snapshot = _purchase_snapshot(conn, request)
        supplier_key = " ".join(supplier.casefold().split())
        supplier_row = conn.execute("SELECT * FROM suppliers WHERE company_id=? AND name_key=?",
                                    (user["company_id"], supplier_key)).fetchone()
        if supplier_row is None:
            cur_supplier = conn.execute(
                "INSERT INTO suppliers (company_id,name,name_key,created_at,updated_at) VALUES (?,?,?,?,?)",
                (user["company_id"], supplier, supplier_key, now_iso(), now_iso()))
            supplier_id = cur_supplier.lastrowid
            log_audit(conn, user, "supplier_created_from_order", "supplier", supplier_id,
                      f"Поставщик добавлен из заказа: {supplier}")
        else:
            supplier_id = supplier_row["id"]
        if request["status"] == "approved":
            conn.execute(
                "UPDATE purchase_requests SET status='ordered', supplier=?, supplier_id=?, order_number=?, expected_delivery=?, updated_at=? WHERE id=?",
                (supplier, supplier_id, order_number, expected, now_iso(), request["id"]))
        else:
            conn.execute(
                "UPDATE purchase_requests SET supplier=?, supplier_id=?, order_number=?, expected_delivery=?, updated_at=? WHERE id=?",
                (supplier, supplier_id, order_number, expected, now_iso(), request["id"]))
        log_audit(conn, user, "purchase_order_updated", "purchase_request", request["id"],
                  f"Поставщик: {supplier}; заказ №{order_number}; поставка: {expected or 'не указана'}",
                  project_id=request["project_id"])
        ordered_row = conn.execute(
            "SELECT * FROM purchase_requests WHERE id=?", (request["id"],)).fetchone()
        _log_purchase_history(conn, user, request["id"], "order_updated", {
            "summary": f"Заказ оформлен: {supplier}, №{order_number}, поставка {expected or 'не указана'}",
            "before": before_snapshot,
            "after": _purchase_snapshot(conn, ordered_row),
        })
        response_request = _purchase_payload(conn, ordered_row)
    h.send_json({"ok": True, "status": "ordered", "request": response_request})


@route("POST", r"/api/purchase-requests/(?P<rid>\d+)/receive")
def receive_purchase_line(h, conn, rid):
    user = h.require_user(conn, "owner")
    body = h.json_body()
    try:
        line_id = int(body.get("line_id"))
    except (TypeError, ValueError):
        raise ApiError(400, "Не выбрана позиция поставки")
    qty = qty_to_milli(body.get("qty"), "Фактически принято")
    price = price_to_kop(body.get("price"), "Фактическая цена")
    request_id = str(body.get("request_id") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", request_id):
        raise ApiError(400, "Нужен request_id длиной 8–64 символа")
    delivery_ref = str(body.get("delivery_ref") or "").strip()[:100] or ("single-" + request_id)
    if any(ord(ch) < 32 for ch in delivery_ref):
        raise ApiError(400, "Номер доставки содержит недопустимые символы")
    fingerprint_payload = {"purchase_request_id": int(rid), "line_id": line_id,
                           "qty": qty, "price": price}
    fingerprint = hashlib.sha256(json.dumps(
        {**fingerprint_payload, "delivery_ref": delivery_ref},
        sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    legacy_fingerprint = hashlib.sha256(json.dumps(
        fingerprint_payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    with write_transaction(conn):
        existing = conn.execute(
            "SELECT * FROM purchase_receipts WHERE company_id=? AND request_id=?",
            (user["company_id"], request_id)).fetchone()
        if existing:
            legacy_retry = (delivery_ref == "single-" + request_id
                            and existing["fingerprint"] == legacy_fingerprint)
            if existing["fingerprint"] != fingerprint and not legacy_retry:
                raise ApiError(409, "Этот request_id уже использован для другой приёмки")
            h.send_json({"ok": True, "idempotent": True,
                         "stock_move_id": existing["stock_move_id"]})
            return
        request = conn.execute(
            "SELECT * FROM purchase_requests WHERE id=? AND company_id=?",
            (int(rid), user["company_id"])).fetchone()
        if not request:
            raise ApiError(404, "Заявка не найдена")
        if request["status"] not in ("ordered", "partially_received"):
            raise ApiError(409, "Принимать поставку можно только по оформленному заказу")
        before_snapshot = _purchase_snapshot(conn, request)
        project = conn.execute(
            "SELECT archived_at FROM projects WHERE id=? AND company_id=?",
            (request["project_id"], user["company_id"])).fetchone()
        if not project or project["archived_at"]:
            raise ApiError(409, "Архивный объект доступен только для просмотра")
        line = conn.execute(
            "SELECT * FROM purchase_request_lines WHERE id=? AND request_id=?",
            (line_id, request["id"])).fetchone()
        if not line:
            raise ApiError(404, "Позиция не найдена в этой заявке")
        remaining = int(line["qty_milli"] - line["received_milli"])
        if qty > remaining:
            raise ApiError(400, f"Нельзя принять больше остатка заказа: доступно {fmt_qty(remaining)} {line['unit_snapshot']}")
        material = conn.execute(
            "SELECT * FROM materials WHERE id=? AND project_id=? AND company_id=?",
            (line["material_id"], request["project_id"], user["company_id"])).fetchone()
        if not material:
            raise ApiError(409, "Материал склада больше не существует")
        delivery = conn.execute(
            "SELECT * FROM purchase_deliveries WHERE company_id=? AND purchase_request_id=? AND delivery_ref=?",
            (user["company_id"], request["id"], delivery_ref)).fetchone()
        if delivery and delivery["status"] != "open":
            raise ApiError(409, "Доставка уже закрыта распределением транспортных расходов")
        if delivery is None:
            delivery_cur = conn.execute(
                "INSERT INTO purchase_deliveries (company_id, purchase_request_id, delivery_ref, created_by, created_at) "
                "VALUES (?,?,?,?,?)",
                (user["company_id"], request["id"], delivery_ref, user["id"], now_iso()))
            delivery_id = delivery_cur.lastrowid
        else:
            delivery_id = delivery["id"]
        comment = f"Закупка по заявке №{request['id']}; поставщик: {request['supplier']}; заказ №{request['order_number']}"
        event_at = now_iso()
        _ensure_stock_cost_opening(
            conn, user, request["project_id"], material["id"], event_at)
        cur = conn.execute(
            "INSERT INTO stock_moves (company_id, project_id, material_id, move_type, qty_milli, price_kop, comment, created_by, created_at, request_id) "
            "VALUES (?,?,?,'in',?,?,?,?,?,?)",
            (user["company_id"], request["project_id"], material["id"], qty, price,
             comment, user["id"], event_at, "purchase-" + request_id))
        move_id = cur.lastrowid
        _append_stock_cost_event(
            conn, user, request["project_id"], material["id"], "receipt",
            qty, 0, line_amount_kop(qty, price), "stock_move", move_id,
            event_at, comment)
        received = int(line["received_milli"]) + qty
        conn.execute(
            "UPDATE purchase_request_lines SET received_milli=?, actual_price_kop=? WHERE id=?",
            (received, price, line["id"]))
        all_lines = conn.execute(
            "SELECT qty_milli, received_milli FROM purchase_request_lines WHERE request_id=?",
            (request["id"],)).fetchall()
        fully_received = all(int(x["received_milli"]) >= int(x["qty_milli"]) for x in all_lines)
        conn.execute(
            "UPDATE purchase_requests SET status=?, updated_at=? WHERE id=?",
            ("received" if fully_received else "partially_received", now_iso(), request["id"]))
        receipt = conn.execute(
            "INSERT INTO purchase_receipts (company_id, request_id, fingerprint, purchase_request_id, line_id, stock_move_id, delivery_id, qty_milli, price_kop, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (user["company_id"], request_id, fingerprint, request["id"], line["id"],
             move_id, delivery_id, qty, price, now_iso()))
        log_audit(conn, user, "purchase_received", "purchase_request", request["id"],
                  f"Принято {fmt_qty(qty)} {line['unit_snapshot']} «{line['name_snapshot']}» по {fmt_money(price)} за единицу",
                  project_id=request["project_id"])
        received_row = conn.execute(
            "SELECT * FROM purchase_requests WHERE id=?", (request["id"],)).fetchone()
        _log_purchase_history(conn, user, request["id"], "received", {
            "summary": f"Принято {fmt_qty(qty)} {line['unit_snapshot']} «{line['name_snapshot']}» по {fmt_money(price)} за единицу",
            "receipt": {"receipt_id": receipt.lastrowid, "line_id": line["id"],
                        "qty_milli": qty, "price_kop": price, "stock_move_id": move_id,
                        "delivery_id": delivery_id, "delivery_ref": delivery_ref},
            "before": before_snapshot,
            "after": _purchase_snapshot(conn, received_row),
        })
    h.send_json({"ok": True, "id": receipt.lastrowid, "stock_move_id": move_id, "delivery_id": delivery_id,
                 "received_milli": received, "status": "received" if fully_received else "partially_received"},
                status=201)



@route("POST", r"/api/purchase-deliveries/(?P<did>\d+)/allocate")
def allocate_purchase_delivery(h, conn, did):
    user = h.require_user(conn, "owner")
    body = h.json_body()
    amount_raw = body.get("transport_cost", "0")
    amount = parse_decimal(amount_raw, "Транспортные расходы")
    if amount < 0 or amount.as_tuple().exponent < -2 or amount > Decimal(MAX_PRICE_KOP) / 100:
        raise ApiError(400, "Транспортные расходы: укажите сумму от 0 до допустимого предела с точностью до копейки")
    transport_cost_kop = int(amount * 100)
    with write_transaction(conn):
        delivery = conn.execute(
            "SELECT d.*, pr.project_id, p.archived_at FROM purchase_deliveries d "
            "JOIN purchase_requests pr ON pr.id=d.purchase_request_id "
            "JOIN projects p ON p.id=pr.project_id "
            "WHERE d.id=? AND d.company_id=?",
            (int(did), user["company_id"])).fetchone()
        if not delivery:
            raise ApiError(404, "Поставка не найдена")
        if delivery["archived_at"]:
            raise ApiError(409, "Архивный объект доступен только для просмотра")
        if delivery["status"] == "allocated":
            if int(delivery["transport_cost_kop"]) == transport_cost_kop:
                h.send_json({"ok": True, "idempotent": True,
                             "transport_cost_kop": transport_cost_kop})
                return
            raise ApiError(409, "Транспортные расходы по этой доставке уже распределены; повторное изменение запрещено")
        receipts = conn.execute(
            "SELECT id, qty_milli, price_kop FROM purchase_receipts WHERE delivery_id=? ORDER BY id",
            (delivery["id"],)).fetchall()
        if not receipts:
            raise ApiError(409, "Нельзя распределить доставку без принятых материалов")
        weights = [line_amount_kop(int(row["qty_milli"]), int(row["price_kop"])) for row in receipts]
        if sum(weights) == 0:
            weights = [int(row["qty_milli"]) for row in receipts]
        total_weight = sum(weights)
        allocations = [(transport_cost_kop * weight) // total_weight for weight in weights]
        remainders = [(transport_cost_kop * weight) % total_weight for weight in weights]
        cents_left = transport_cost_kop - sum(allocations)
        order = sorted(range(len(receipts)), key=lambda idx: (-remainders[idx], int(receipts[idx]["id"])))
        for idx in order[:cents_left]:
            allocations[idx] += 1
        for receipt, allocated in zip(receipts, allocations):
            allocation_cur = conn.execute(
                "INSERT INTO purchase_delivery_allocations "
                "(company_id, purchase_request_id, delivery_id, receipt_id, transport_cost_kop, created_at) "
                "VALUES (?,?,?,?,?,?)",
                (user["company_id"], delivery["purchase_request_id"], delivery["id"],
                 receipt["id"], allocated, now_iso()))
            receipt_move = conn.execute(
                "SELECT sm.id, sm.material_id, sm.created_at FROM purchase_receipts pr "
                "JOIN stock_moves sm ON sm.id=pr.stock_move_id "
                "WHERE pr.id=? AND pr.company_id=?",
                (receipt["id"], user["company_id"])).fetchone()
            if receipt_move:
                # A late freight allocation after consumption would need to split
                # its value between remaining stock and already issued cost. Until
                # that correction ledger exists, reject rather than overstate stock.
                consumed_after_receipt = conn.execute(
                    "SELECT 1 FROM stock_moves WHERE company_id=? AND material_id=? "
                    "AND move_type='out' AND created_at>=? LIMIT 1",
                    (user["company_id"], receipt_move["material_id"],
                     receipt_move["created_at"])).fetchone()
                transferred_after_receipt = conn.execute(
                    "SELECT 1 FROM stock_transfers WHERE company_id=? AND source_material_id=? "
                    "AND created_at>=? LIMIT 1",
                    (user["company_id"], receipt_move["material_id"],
                     receipt_move["created_at"])).fetchone()
                if consumed_after_receipt or transferred_after_receipt:
                    raise ApiError(
                        409,
                        "Нельзя распределить доставку после выдачи или перемещения материала: "
                        "сначала распределите транспортные расходы")
                receipt_cost_event = conn.execute(
                    "SELECT id FROM stock_cost_events WHERE company_id=? AND material_id=? "
                    "AND source_type='stock_move' AND source_id=? AND event_type='receipt'",
                    (user["company_id"], receipt_move["material_id"],
                     receipt_move["id"])).fetchone()
                if receipt_cost_event:
                    _append_stock_cost_event(
                        conn, user, delivery["project_id"],
                        receipt_move["material_id"], "freight_adjustment",
                        0, 0, int(allocated), "purchase_delivery_allocation",
                        allocation_cur.lastrowid, receipt_move["created_at"],
                        "Распределение транспортных расходов по приёмке №" + str(receipt["id"]),
                        int(receipt_cost_event["id"]))
        conn.execute(
            "UPDATE purchase_deliveries SET transport_cost_kop=?, status='allocated', allocated_at=? WHERE id=? AND status='open'",
            (transport_cost_kop, now_iso(), delivery["id"]))
        details = [{"receipt_id": int(receipt["id"]), "transport_cost_kop": allocated}
                   for receipt, allocated in zip(receipts, allocations)]
        log_audit(conn, user, "purchase_transport_allocated", "purchase_delivery", delivery["id"],
                  f"Распределены транспортные расходы {fmt_money(transport_cost_kop)} по {len(receipts)} приёмкам",
                  project_id=delivery["project_id"])
        _log_purchase_history(conn, user, delivery["purchase_request_id"], "transport_allocated", {
            "summary": f"Транспортные расходы {fmt_money(transport_cost_kop)} распределены по {len(receipts)} приёмкам",
            "delivery_ref": delivery["delivery_ref"], "transport_cost_kop": transport_cost_kop,
            "allocations": details,
        })
    h.send_json({"ok": True, "idempotent": False, "delivery_id": int(did),
                 "transport_cost_kop": transport_cost_kop, "allocations": details})


def _material_balance(conn, material_id):
    row = conn.execute(
        "SELECT COALESCE(SUM(CASE WHEN move_type IN ('in','return') THEN qty_milli ELSE -qty_milli END),0) b "
        "FROM stock_moves WHERE material_id=?", (material_id,)).fetchone()
    sent = conn.execute(
        "SELECT COALESCE(SUM(qty_milli),0) q FROM stock_transfers "
        "WHERE source_material_id=?", (material_id,)).fetchone()["q"]
    received = conn.execute(
        "SELECT COALESCE(SUM(qty_milli),0) q FROM stock_transfers "
        "WHERE destination_material_id=? AND status='received'", (material_id,)).fetchone()["q"]
    adjustments = conn.execute(
        "SELECT COALESCE(SUM(qty_delta_milli),0) q FROM stock_inventory_adjustments "
        "WHERE material_id=?", (material_id,)).fetchone()["q"]
    return int(row["b"]) - int(sent) + int(received) + int(adjustments)


def _material_reserved(conn, material_id):
    row = conn.execute(
        "SELECT COALESCE(SUM(qty_milli-consumed_milli),0) q FROM stock_reservations "
        "WHERE material_id=? AND status='active'", (material_id,)).fetchone()
    return int(row["q"])


def _material_row(conn, m):
    balance = _material_balance(conn, m["id"])
    reserved = _material_reserved(conn, m["id"])
    # Умножение больших INTEGER в SQLite может незаметно перейти в REAL.
    # Считаем каждую приходную строку в Python целыми числами с ROUND_HALF_UP.
    purchases = conn.execute(
        "SELECT qty_milli, price_kop FROM stock_moves WHERE material_id=? AND move_type='in'",
        (m["id"],)).fetchall()
    spent = sum(line_amount_kop(int(row["qty_milli"]), int(row["price_kop"]))
                for row in purchases)
    transport = conn.execute(
        "SELECT a.transport_cost_kop FROM purchase_delivery_allocations a "
        "JOIN purchase_receipts r ON r.id=a.receipt_id "
        "JOIN stock_moves sm ON sm.id=r.stock_move_id "
        "WHERE sm.material_id=?", (m["id"],)).fetchall()
    transport_spent = sum(int(row["transport_cost_kop"]) for row in transport)
    transfer_out = conn.execute(
        "SELECT COALESCE(SUM(total_cost_kop),0) q FROM stock_transfers WHERE source_material_id=?",
        (m["id"],)).fetchone()["q"]
    transfer_in = conn.execute(
        "SELECT COALESCE(SUM(total_cost_kop),0) q FROM stock_transfers "
        "WHERE destination_material_id=? AND status='received'", (m["id"],)).fetchone()["q"]
    available = max(0, balance - reserved)
    return {**dict(m), "balance_milli": balance,
            "reserved_milli": reserved, "available_milli": available,
            "available_low_stock": bool(m["min_qty_milli"] > 0 and available <= m["min_qty_milli"]),
            "purchased_kop": int(spent + transport_spent),
            "transport_kop": int(transport_spent),
            "transferred_in_kop": int(transfer_in),
            "transferred_out_kop": int(transfer_out),
            "low_stock": bool(m["min_qty_milli"] > 0 and balance <= m["min_qty_milli"])}


# ---------- нормативы расхода материалов по сметным работам ----------

@route("GET", r"/api/projects/(?P<pid>\d+)/work-material-norms")
def list_work_material_norms(h, conn, pid):
    user = h.require_user(conn)
    project = _project_member(conn, user, pid)
    rows = conn.execute(
        "SELECT n.id, n.estimate_item_id, e.name AS work_name, e.unit AS work_unit, "
        "n.material_id, m.name AS material_name, m.unit AS material_unit, "
        "n.qty_per_unit_milli, n.updated_at "
        "FROM work_material_norms n "
        "JOIN estimate_items e ON e.id=n.estimate_item_id AND e.project_id=n.project_id "
        "JOIN materials m ON m.id=n.material_id AND m.project_id=n.project_id "
        "WHERE n.company_id=? AND n.project_id=? "
        "ORDER BY e.name, m.name, m.unit",
        (user["company_id"], project["id"])).fetchall()
    h.send_json({"norms": [dict(row) for row in rows]})


@route("POST", r"/api/projects/(?P<pid>\d+)/work-material-norms")
def upsert_work_material_norm(h, conn, pid):
    user = h.require_user(conn, "owner")
    project = _project_member(conn, user, pid)
    body = h.json_body()
    try:
        estimate_item_id = int(body.get("estimate_item_id"))
        material_id = int(body.get("material_id"))
    except (TypeError, ValueError):
        raise ApiError(400, "Выберите позицию сметы и материал")
    qty = qty_to_milli(body.get("qty_per_unit"), "Норма расхода")
    if qty > 10 ** 12:
        raise ApiError(400, "Норма расхода слишком велика")
    with write_transaction(conn):
        fresh_project = conn.execute(
            "SELECT * FROM projects WHERE id=? AND company_id=?",
            (project["id"], user["company_id"])).fetchone()
        if not fresh_project:
            raise ApiError(404, "Объект не найден")
        if fresh_project["archived_at"]:
            raise ApiError(409, "Архивный объект доступен только для чтения")
        item = conn.execute(
            "SELECT id FROM estimate_items WHERE id=? AND project_id=?",
            (estimate_item_id, project["id"])).fetchone()
        material = conn.execute(
            "SELECT id, name, unit FROM materials WHERE id=? AND project_id=? AND company_id=?",
            (material_id, project["id"], user["company_id"])).fetchone()
        if not item:
            raise ApiError(400, "Позиция сметы не относится к выбранному объекту")
        if not material:
            raise ApiError(400, "Материал не относится к выбранному объекту")
        existing = conn.execute(
            "SELECT id FROM work_material_norms WHERE estimate_item_id=? AND material_id=?",
            (estimate_item_id, material_id)).fetchone()
        stamp = now_iso()
        if existing:
            conn.execute(
                "UPDATE work_material_norms SET qty_per_unit_milli=?, updated_at=? WHERE id=?",
                (qty, stamp, existing["id"]))
            norm_id = existing["id"]
            event = "work_material_norm_updated"
        else:
            cur = conn.execute(
                "INSERT INTO work_material_norms "
                "(company_id, project_id, estimate_item_id, material_id, qty_per_unit_milli, "
                "created_by, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                (user["company_id"], project["id"], estimate_item_id, material_id,
                 qty, user["id"], stamp, stamp))
            norm_id = cur.lastrowid
            event = "work_material_norm_created"
        log_audit(conn, user, event, "work_material_norm", norm_id,
                  f"Норма: {fmt_qty(qty)} {material['unit']} на единицу сметной работы",
                  project_id=project["id"])
    h.send_json({"id": norm_id, "estimate_item_id": estimate_item_id,
                 "material_id": material_id, "qty_per_unit_milli": qty})


@route("DELETE", r"/api/projects/(?P<pid>\d+)/work-material-norms/(?P<nid>\d+)")
def delete_work_material_norm(h, conn, pid, nid):
    user = h.require_user(conn, "owner")
    project = _project_member(conn, user, pid)
    with write_transaction(conn):
        row = conn.execute(
            "SELECT id FROM work_material_norms WHERE id=? AND company_id=? AND project_id=?",
            (int(nid), user["company_id"], project["id"])).fetchone()
        if not row:
            raise ApiError(404, "Норматив не найден")
        conn.execute("DELETE FROM work_material_norms WHERE id=?", (row["id"],))
        log_audit(conn, user, "work_material_norm_deleted", "work_material_norm",
                  row["id"], "Норматив расхода удалён", project_id=project["id"])
    h.send_json({"ok": True})


@route("GET", r"/api/projects/(?P<pid>\d+)/materials")
def list_materials(h, conn, pid):
    user = h.require_user(conn)
    p = _project_member(conn, user, pid)
    rows = conn.execute("SELECT * FROM materials WHERE project_id=? ORDER BY name, unit", (p["id"],)).fetchall()
    issue_scope = " AND sm.issued_to_user_id=?" if user["role"] == "foreman" else ""
    issue_params = (p["id"], user["company_id"], user["id"]) if issue_scope else (p["id"], user["company_id"])
    issue_sql = (
        "SELECT sm.id, sm.material_id, sm.qty_milli, sm.created_at, sm.comment, "
        "sm.issued_to_user_id, sm.reservation_id, "
        "COALESCE(sm.material_name_snapshot, m.name) material_name, "
        "COALESCE(sm.unit_snapshot, m.unit) material_unit, "
        "COALESCE(sm.recipient_name_snapshot, u.name, '') recipient_name, "
        "COALESCE(sm.created_by_name_snapshot, issuer.name, '') issuer_name "
        "FROM stock_moves sm JOIN materials m ON m.id=sm.material_id AND m.company_id=sm.company_id "
        "LEFT JOIN users u ON u.id=sm.issued_to_user_id "
        "LEFT JOIN users issuer ON issuer.id=sm.created_by "
        "WHERE sm.project_id=? AND sm.company_id=? AND sm.move_type='out'"
        + issue_scope + " ORDER BY sm.id DESC LIMIT 200"
    )
    issue_rows = [dict(row) for row in conn.execute(issue_sql, issue_params)]
    issue_count_sql = (
        "SELECT COUNT(*) FROM stock_moves sm "
        "WHERE sm.project_id=? AND sm.company_id=? AND sm.move_type='out'" + issue_scope
    )
    issue_count = int(conn.execute(issue_count_sql, issue_params).fetchone()[0])
    h.send_json({
        "materials": [_material_row(conn, m) for m in rows],
        "stock_issues": issue_rows,
        "stock_issues_truncated": issue_count > len(issue_rows),
        "stock_issues_count": issue_count,
    })


@route("POST", r"/api/projects/(?P<pid>\d+)/materials")
def create_material(h, conn, pid):
    user = h.require_user(conn, "owner")
    p = _project_member(conn, user, pid)
    body = h.json_body()
    name = str(body.get("name") or "").strip()[:200]
    unit = str(body.get("unit") or "шт").strip()[:30] or "шт"
    if not name:
        raise ApiError(400, "Укажите наименование материала")
    try:
        min_qty = qty_to_milli(body.get("min_qty"), "Минимальный остаток") if body.get("min_qty") not in (None, "") else 0
    except ApiError:
        raise ApiError(400, "Минимальный остаток указан неверно: нужно положительное число с не более чем тремя знаками после запятой")
    with write_transaction(conn):
        current = conn.execute("SELECT * FROM projects WHERE id=? AND company_id=?",
                               (p["id"], user["company_id"])).fetchone()
        if not current:
            raise ApiError(404, "Объект не найден")
        dup = conn.execute("SELECT id FROM materials WHERE project_id=? AND name=? AND unit=?",
                           (current["id"], name, unit)).fetchone()
        if dup:
            raise ApiError(400, "Такой материал уже есть на этом объекте")
        cur = conn.execute("INSERT INTO materials (company_id, project_id, name, unit, min_qty_milli, created_at) "
                           "VALUES (?,?,?,?,?,?)", (current["company_id"], current["id"], name, unit, min_qty, now_iso()))
        log_audit(conn, user, "material_created", "material", cur.lastrowid,
                  f"{name}, {unit}", project_id=current["id"])
    h.send_json({"id": cur.lastrowid}, status=201)


def _ensure_stock_cost_opening(conn, user, project_id, material_id, effective_at=None):
    """Seed the cost ledger once with the pre-existing physical balance as unknown."""
    exists = conn.execute(
        "SELECT 1 FROM stock_cost_events WHERE company_id=? AND material_id=? LIMIT 1",
        (user["company_id"], material_id)).fetchone()
    if exists:
        return
    opening_qty = int(_material_balance(conn, material_id))
    if opening_qty <= 0:
        return
    event_at = effective_at or now_iso()
    conn.execute(
        "INSERT INTO stock_cost_events (company_id, project_id, material_id, event_type, "
        "qty_delta_milli, unknown_qty_delta_milli, cost_delta_kop, effective_at, recorded_at, "
        "source_type, source_id, request_key, actor_id, actor_name_snapshot, comment) "
        "VALUES (?,?,?,'opening_unknown',?,?,NULL,?,?,?,?,?,?,?,?)",
        (user["company_id"], project_id, material_id, opening_qty, opening_qty,
         event_at, now_iso(), "material_opening", material_id,
         "stock-cost-opening:" + str(material_id), user["id"],
         str(user.get("name") or ""), "Начальный остаток до включения стоимостного регистра; стоимость неизвестна"))


def _append_stock_cost_event(conn, user, project_id, material_id, event_type,
                             qty_delta_milli, unknown_qty_delta_milli, cost_delta_kop,
                             source_type, source_id, effective_at, comment="",
                             related_event_id=None):
    """Append one immutable cost event in the same transaction as its source operation."""
    request_key = "stock-cost:" + str(source_type) + ":" + str(source_id) + ":" + str(event_type)
    conn.execute(
        "INSERT INTO stock_cost_events (company_id, project_id, material_id, event_type, "
        "qty_delta_milli, unknown_qty_delta_milli, cost_delta_kop, effective_at, recorded_at, "
        "source_type, source_id, related_event_id, request_key, actor_id, actor_name_snapshot, comment) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (user["company_id"], project_id, material_id, event_type,
         int(qty_delta_milli), int(unknown_qty_delta_milli),
         None if cost_delta_kop is None else int(cost_delta_kop),
         effective_at, now_iso(), source_type, int(source_id), related_event_id,
         request_key, user["id"], str(user.get("name") or ""), str(comment or "")))


def _stock_cost_state(conn, company_id, material_id):
    events = [dict(row) for row in conn.execute(
        "SELECT id, effective_at, qty_delta_milli, unknown_qty_delta_milli, cost_delta_kop "
        "FROM stock_cost_events WHERE company_id=? AND material_id=? ORDER BY id",
        (company_id, material_id)).fetchall()]
    return replay_cost_events(events)


def _stock_issue_open_rows(conn, company_id, project_id, material_id, foreman_id=None):
    issues = [dict(row) for row in conn.execute(
        "SELECT sm.*, u.name recipient_name FROM stock_moves sm "
        "LEFT JOIN users u ON u.id=sm.issued_to_user_id "
        "WHERE sm.company_id=? AND sm.project_id=? AND sm.material_id=? AND sm.move_type='out' "
        "ORDER BY sm.id",
        (company_id, project_id, material_id))]
    linked_returns = {
        int(row["return_of_move_id"]): dict(row)
        for row in conn.execute(
            "SELECT return_of_move_id, COALESCE(SUM(qty_milli),0) qty, "
            "COALESCE(SUM(cost_total_kop),0) cost, "
            "COALESCE(SUM(CASE WHEN cost_total_kop IS NULL THEN 1 ELSE 0 END),0) unknown_count "
            "FROM stock_moves WHERE company_id=? AND project_id=? AND material_id=? "
            "AND move_type='return' AND return_of_move_id IS NOT NULL "
            "GROUP BY return_of_move_id",
            (company_id, project_id, material_id))
    }
    remaining = {
        int(issue["id"]): max(0, int(issue["qty_milli"]) - int(linked_returns.get(int(issue["id"]), {}).get("qty", 0)))
        for issue in issues
    }
    legacy_returns = conn.execute(
        "SELECT id, issued_to_user_id, qty_milli FROM stock_moves "
        "WHERE company_id=? AND project_id=? AND material_id=? "
        "AND move_type='return' AND return_of_move_id IS NULL ORDER BY id",
        (company_id, project_id, material_id)).fetchall()
    # До появления точной связи возвраты хранились только по сотруднику.
    # Для отображения доступного остатка распределяем их по прежним выдачам FIFO.
    by_recipient = {}
    for issue in issues:
        by_recipient.setdefault(issue["issued_to_user_id"], []).append(issue)
    for returned in legacy_returns:
        left = int(returned["qty_milli"])
        for issue in by_recipient.get(returned["issued_to_user_id"], []):
            if int(issue["id"]) >= int(returned["id"]):
                break
            issue_id = int(issue["id"])
            available = remaining[issue_id]
            if available <= 0:
                continue
            used = min(available, left)
            remaining[issue_id] -= used
            left -= used
            if left <= 0:
                break
    result = []
    for issue in issues:
        issue_id = int(issue["id"])
        outstanding = remaining[issue_id]
        if outstanding <= 0:
            continue
        if foreman_id is not None and issue["issued_to_user_id"] != int(foreman_id):
            continue
        result.append({
            "issue_move_id": issue_id,
            "issued_to_user_id": issue["issued_to_user_id"],
            "recipient_name": issue["recipient_name"] or "Старые выдачи без получателя",
            "legacy": issue["issued_to_user_id"] is None,
            "qty_milli": int(issue["qty_milli"]),
            "returned_milli": int(issue["qty_milli"]) - outstanding,
            "outstanding_milli": outstanding,
            "issued_at": issue["created_at"],
            "comment": issue["comment"],
            "reservation_id": issue["reservation_id"],
            "cost_total_kop": (int(issue["cost_total_kop"])
                               if issue["cost_total_kop"] is not None else None),
            "returned_cost_kop": (
                int(linked_returns.get(issue_id, {}).get("cost", 0))
                if issue["cost_total_kop"] is not None
                and int(linked_returns.get(issue_id, {}).get("unknown_count", 0)) == 0
                else None),
            "outstanding_cost_kop": (
                int(issue["cost_total_kop"]) -
                int(linked_returns.get(issue_id, {}).get("cost", 0))
                if issue["cost_total_kop"] is not None
                and int(linked_returns.get(issue_id, {}).get("unknown_count", 0)) == 0
                else None),
        })
    return result


@route("POST", r"/api/projects/(?P<pid>\d+)/materials/(?P<mid>\d+)/moves")
def add_stock_move(h, conn, pid, mid):
    user = h.require_user(conn)
    p = _project_member(conn, user, pid)
    m = conn.execute("SELECT * FROM materials WHERE id=? AND project_id=? AND company_id=?",
                     (int(mid), p["id"], user["company_id"])).fetchone()
    if not m:
        raise ApiError(404, "Материал не найден на этом объекте")
    body = h.json_body()
    move_type = str(body.get("move_type") or "").strip()
    if move_type not in ("in", "out", "return"):
        raise ApiError(400, "Вид движения: приход, расход или возврат")
    if move_type == "in" and user["role"] != "owner":
        raise ApiError(403, "Приход материала оформляет только владелец")

    # Каждая выдача и её возвраты закрепляются за получателем.
    # Старые операции без получателя остаются отдельным «наследным» пулом.
    raw_recipient = body.get("issued_to_user_id")
    issued_to_user_id = None
    recipient = None
    if move_type == "out":
        if user["role"] == "foreman":
            if raw_recipient not in (None, "") and str(raw_recipient) != str(user["id"]):
                raise ApiError(403, "Прораб может оформлять расход только на себя")
            recipient = user
        else:
            recipient_id = user["id"] if raw_recipient in (None, "") else raw_recipient
            try:
                recipient_id = int(recipient_id)
            except (TypeError, ValueError):
                raise ApiError(400, "Получатель выдачи указан неверно")
            recipient = conn.execute(
                "SELECT * FROM users WHERE id=? AND company_id=? AND is_active=1",
                (recipient_id, user["company_id"])).fetchone()
            if not recipient or recipient["role"] not in ("owner", "foreman"):
                raise ApiError(400, "Выберите активного получателя из команды компании")
        issued_to_user_id = recipient["id"]
    return_of_move_id = None
    if move_type == "return" and body.get("return_of_move_id") not in (None, ""):
        try:
            return_of_move_id = int(body.get("return_of_move_id"))
        except (TypeError, ValueError):
            raise ApiError(400, "Исходная выдача указана неверно")
        if return_of_move_id <= 0:
            raise ApiError(400, "Исходная выдача указана неверно")
    if move_type == "return" and return_of_move_id is not None:
        # Получатель будет взят из исходной выдачи внутри write-lock.
        issued_to_user_id = None
    elif move_type == "return":
        # Совместимость со старыми клиентами: возврат по сотруднику
        # сохраняется как агрегат и распределяется FIFO по его выдачам.
        if user["role"] == "foreman":
            if raw_recipient not in (None, "") and str(raw_recipient) != str(user["id"]):
                raise ApiError(403, "Прораб может возвращать только материал, выданный ему")
            recipient = user
            issued_to_user_id = user["id"]
        else:
            if raw_recipient in (None, ""):
                raise ApiError(400, "Укажите, чью выдачу возвращаете")
            if str(raw_recipient) == "legacy":
                issued_to_user_id = None
            else:
                try:
                    recipient_id = int(raw_recipient)
                except (TypeError, ValueError):
                    raise ApiError(400, "Получатель возврата указан неверно")
                recipient = conn.execute(
                    "SELECT * FROM users WHERE id=? AND company_id=?",
                    (recipient_id, user["company_id"])).fetchone()
                if not recipient or recipient["role"] not in ("owner", "foreman"):
                    raise ApiError(400, "Получатель возврата не найден в компании")
                issued_to_user_id = recipient["id"]

    qty = qty_to_milli(body.get("qty"), "Количество")
    if qty > 10 ** 12:
        raise ApiError(400, "Количество слишком большое: проверьте ввод")
    price_kop = 0
    if body.get("price") not in (None, ""):
        price_kop = price_to_kop(body["price"], "Цена закупки")
    comment = str(body.get("comment") or "").strip()[:500]
    request_id = str(body.get("request_id") or "").strip()
    if not re.match(r"^[A-Za-z0-9_-]{8,64}$", request_id):
        raise ApiError(400, "Нужен request_id длиной 8–64 символа для защиты от повторного движения")

    with _write_lock:
        conn.execute("BEGIN IMMEDIATE")
        try:
            issue_row = None
            if move_type == "return" and return_of_move_id is not None:
                issue_row = conn.execute(
                    "SELECT sm.*, u.name recipient_name FROM stock_moves sm "
                    "LEFT JOIN users u ON u.id=sm.issued_to_user_id "
                    "WHERE sm.id=? AND sm.company_id=? AND sm.project_id=? AND sm.material_id=? "
                    "AND sm.move_type='out'",
                    (return_of_move_id, user["company_id"], p["id"], m["id"])).fetchone()
                if not issue_row:
                    raise ApiError(404, "Исходная выдача не найдена на этом объекте")
                if user["role"] == "foreman" and issue_row["issued_to_user_id"] != user["id"]:
                    raise ApiError(403, "Прораб может возвращать только материал из своей выдачи")
                issued_to_user_id = issue_row["issued_to_user_id"]
                recipient = {"name": issue_row["recipient_name"] or "Получатель не указан"}
            existing = conn.execute(
                "SELECT * FROM stock_moves WHERE company_id=? AND request_id=?",
                (user["company_id"], request_id)).fetchone()
            if existing:
                same_request = (
                    existing["created_by"] == user["id"]
                    and existing["project_id"] == p["id"]
                    and existing["material_id"] == m["id"]
                    and existing["move_type"] == move_type
                    and existing["qty_milli"] == qty
                    and existing["price_kop"] == price_kop
                    and existing["comment"] == comment
                    and existing["issued_to_user_id"] == issued_to_user_id
                    and existing["return_of_move_id"] == return_of_move_id
                )
                if not same_request:
                    raise ApiError(409, "Этот request_id уже использован для другого складского движения")
                conn.execute("ROLLBACK")
                h.send_json({"id": existing["id"], "balance_milli": _material_balance(conn, m["id"]),
                             "issued_to_user_id": existing["issued_to_user_id"], "idempotent": True})
                return

            balance = _material_balance(conn, m["id"])
            if move_type == "out":
                reserved = _material_reserved(conn, m["id"])
                available = max(0, balance - reserved)
                if qty > available:
                    raise ApiError(400, f"Нельзя списать больше свободного остатка: доступно {fmt_qty(available)} {m['unit']}; зарезервировано {fmt_qty(reserved)}")

            if move_type == "return":
                if issue_row:
                    issue_open = next(
                        (row for row in _stock_issue_open_rows(
                            conn, user["company_id"], p["id"], m["id"])
                         if row["issue_move_id"] == return_of_move_id),
                        None)
                    outstanding_issued = int(issue_open["outstanding_milli"]) if issue_open else 0
                    if qty > outstanding_issued:
                        raise ApiError(400,
                            f"Нельзя вернуть больше остатка конкретной выдачи: доступно "
                            f"{fmt_qty(outstanding_issued)} {m['unit']}")
                else:
                    outstanding_issued = conn.execute(
                        "SELECT COALESCE(SUM(CASE WHEN move_type='out' THEN qty_milli "
                        "WHEN move_type='return' THEN -qty_milli ELSE 0 END),0) q "
                        "FROM stock_moves WHERE company_id=? AND project_id=? AND material_id=? "
                        "AND issued_to_user_id IS ? AND move_type IN ('out','return')",
                        (user["company_id"], p["id"], m["id"], issued_to_user_id)).fetchone()["q"]
                    outstanding_issued = max(0, int(outstanding_issued))
                    if qty > outstanding_issued:
                        if issued_to_user_id is None:
                            label = "старым выдачам без указанного получателя"
                        else:
                            label = f"выдаче сотруднику {recipient['name']}"
                        raise ApiError(400,
                            f"Нельзя вернуть больше выданного: по {label} доступно "
                            f"{fmt_qty(outstanding_issued)} {m['unit']}")

            if move_type == "out" and recipient and recipient["role"] == "foreman":
                _ensure_project_foreman_member(conn, user, p, recipient)

            event_at = now_iso()
            if move_type == "in":
                _ensure_stock_cost_opening(conn, user, p["id"], m["id"], event_at)
            cost_total_kop = None
            issue_cost_event = None
            issue_cost_allocation = None
            if move_type == "out":
                _ensure_stock_cost_opening(conn, user, p["id"], m["id"], event_at)
                state = _stock_cost_state(conn, user["company_id"], m["id"])
                try:
                    issue_cost_allocation = issue_cost_split(
                        state["known_qty_milli"], state["known_cost_kop"],
                        state["unknown_qty_milli"], qty)
                except ValueError as exc:
                    raise ApiError(409, "Не удалось оценить выдачу по стоимостному регистру: " + str(exc)) from exc
                cost_total_kop = (
                    None if issue_cost_allocation["unknown_qty_milli"] > 0
                    else issue_cost_allocation["cost_total_kop"])
            elif move_type == "return":
                if issue_row:
                    issue_cost_event = conn.execute(
                        "SELECT * FROM stock_cost_events WHERE company_id=? AND material_id=? "
                        "AND source_type='stock_move' AND source_id=? AND event_type='issue' "
                        "ORDER BY id LIMIT 1",
                        (user["company_id"], m["id"], return_of_move_id)).fetchone()
                if issue_cost_event:
                    prior = [dict(row) for row in conn.execute(
                        "SELECT qty_delta_milli, unknown_qty_delta_milli, cost_delta_kop "
                        "FROM stock_cost_events WHERE related_event_id=? AND event_type='return' ORDER BY id",
                        (issue_cost_event["id"],)).fetchall()]
                    returned_qty = sum(int(x["qty_delta_milli"]) for x in prior)
                    returned_unknown = sum(int(x["unknown_qty_delta_milli"]) for x in prior)
                    returned_known = returned_qty - returned_unknown
                    returned_cost = sum(int(x["cost_delta_kop"] or 0) for x in prior)
                    try:
                        issue_cost_allocation = allocate_return_cost(
                            abs(int(issue_cost_event["qty_delta_milli"])),
                            abs(int(issue_cost_event["unknown_qty_delta_milli"])),
                            abs(int(issue_cost_event["qty_delta_milli"]) - int(issue_cost_event["unknown_qty_delta_milli"])),
                            abs(int(issue_cost_event["cost_delta_kop"] or 0)),
                            returned_qty, returned_unknown, returned_known, returned_cost, qty)
                    except ValueError as exc:
                        raise ApiError(409, "Не удалось распределить возврат по исходной себестоимости: " + str(exc)) from exc
                    cost_total_kop = (
                        None if issue_cost_allocation["unknown_qty_milli"] > 0
                        else issue_cost_allocation["cost_total_kop"])
                else:
                    _ensure_stock_cost_opening(conn, user, p["id"], m["id"], event_at)
            cur = conn.execute(
                "INSERT INTO stock_moves (company_id, project_id, material_id, move_type, qty_milli, "
                "price_kop, comment, created_by, created_at, request_id, issued_to_user_id, "
                "return_of_move_id, cost_total_kop, material_name_snapshot, unit_snapshot, "
                "recipient_name_snapshot, created_by_name_snapshot, project_name_snapshot, project_address_snapshot) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (p["company_id"], p["id"], m["id"], move_type, qty, price_kop, comment,
                 user["id"], event_at, request_id, issued_to_user_id, return_of_move_id,
                 cost_total_kop, m["name"], m["unit"],
                 recipient["name"] if recipient and move_type == "out" else "",
                 user["name"], p["name"], p["address"]))
            if move_type == "out":
                _append_stock_cost_event(
                    conn, user, p["id"], m["id"], "issue",
                    -qty, -issue_cost_allocation["unknown_qty_milli"],
                    -issue_cost_allocation["cost_total_kop"], "stock_move",
                    cur.lastrowid, event_at, comment)
            elif move_type == "return":
                if issue_cost_event:
                    related_event_id = int(issue_cost_event["id"])
                    unknown_delta = issue_cost_allocation["unknown_qty_milli"]
                    cost_delta = issue_cost_allocation["cost_total_kop"]
                else:
                    related_event_id = None
                    unknown_delta = qty
                    cost_delta = None
                _append_stock_cost_event(
                    conn, user, p["id"], m["id"], "return",
                    qty, unknown_delta, cost_delta, "stock_move",
                    cur.lastrowid, event_at, comment, related_event_id)
            if move_type == "in":
                known_cost = line_amount_kop(qty, price_kop) if price_kop > 0 else None
                _append_stock_cost_event(
                    conn, user, p["id"], m["id"], "receipt",
                    qty, 0 if known_cost is not None else qty, known_cost,
                    "stock_move", cur.lastrowid, event_at, comment)
            recipient_label = (recipient["name"] if recipient else
                               ("старый нераспределённый остаток" if move_type == "return" and issued_to_user_id is None
                                else "не применимо"))
            issue_note = f"; исходная выдача №{return_of_move_id}" if return_of_move_id is not None else ""
            log_audit(conn, user, f"stock_{move_type}", "material", m["id"],
                      f"{move_type}: {fmt_qty(qty)} {m['unit']} — {m['name']}; получатель: {recipient_label}{issue_note}",
                      project_id=p["id"])
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    h.send_json({"id": cur.lastrowid, "balance_milli": _material_balance(conn, m["id"]),
                 "issued_to_user_id": issued_to_user_id,
                 "return_of_move_id": return_of_move_id}, status=201)


@route("GET", r"/api/projects/(?P<pid>\d+)/materials/(?P<mid>\d+)/moves")
def list_stock_moves(h, conn, pid, mid):
    user = h.require_user(conn)
    p = _project_member(conn, user, pid)
    m = conn.execute("SELECT * FROM materials WHERE id=? AND project_id=? AND company_id=?",
                     (int(mid), p["id"], user["company_id"])).fetchone()
    if not m:
        raise ApiError(404, "Материал не найден на этом объекте")
    rows = [dict(r) for r in conn.execute(
        "SELECT sm.*, u.name issued_to_user_name FROM stock_moves sm "
        "LEFT JOIN users u ON u.id=sm.issued_to_user_id "
        "WHERE sm.material_id=? ORDER BY sm.id DESC", (m["id"],))]
    open_issues = _stock_issue_open_rows(
        conn, user["company_id"], p["id"], m["id"],
        foreman_id=user["id"] if user["role"] == "foreman" else None)
    h.send_json({"moves": rows, "open_issues": open_issues, "material": _material_row(conn, m)})




@route("GET", r"/api/stock-moves/(?P<mid>\d+)/m11\.xlsx")
def export_stock_move_m11(h, conn, mid):
    user = h.require_user(conn)
    row = conn.execute(
        "SELECT sm.*, "
        "COALESCE(sm.material_name_snapshot, m.name) document_material_name, "
        "COALESCE(sm.unit_snapshot, m.unit) document_material_unit, "
        "COALESCE(sm.recipient_name_snapshot, recipient.name, '') document_recipient_name, "
        "COALESCE(sm.created_by_name_snapshot, issuer.name, '') document_issuer_name, "
        "COALESCE(sm.project_name_snapshot, p.name) document_project_name, "
        "COALESCE(sm.project_address_snapshot, p.address) document_project_address "
        "FROM stock_moves sm "
        "JOIN materials m ON m.id=sm.material_id AND m.company_id=sm.company_id "
        "JOIN projects p ON p.id=sm.project_id AND p.company_id=sm.company_id "
        "LEFT JOIN users recipient ON recipient.id=sm.issued_to_user_id "
        "LEFT JOIN users issuer ON issuer.id=sm.created_by "
        "WHERE sm.id=? AND sm.company_id=? AND sm.move_type='out'",
        (int(mid), user["company_id"])).fetchone()
    if not row:
        raise ApiError(404, "Выдача материала не найдена")
    if user["role"] == "foreman":
        _project_member(conn, user, row["project_id"])
        if row["issued_to_user_id"] != user["id"]:
            raise ApiError(404, "Выдача материала не найдена")
    elif user["role"] != "owner":
        raise ApiError(403, "Недостаточно прав для получения накладной")
    company = conn.execute(
        "SELECT name, inn FROM companies WHERE id=?",
        (user["company_id"],)).fetchone()
    snapshot_complete = all(row[key] not in (None, "") for key in (
        "material_name_snapshot", "unit_snapshot", "recipient_name_snapshot",
        "created_by_name_snapshot", "project_name_snapshot"))
    payload = _build_m11_working_xlsx({
        "move": dict(row), "company": dict(company),
        "snapshot_complete": snapshot_complete,
    })
    h.send_response(200)
    h.send_header("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    h.send_header("Content-Disposition", f'attachment; filename="M-11-working-{int(row["id"]):06d}.xlsx"')
    h.send_header("Content-Length", str(len(payload)))
    h.send_header("Cache-Control", "no-store")
    h.send_header("X-Content-Type-Options", "nosniff")
    h.end_headers()
    h.wfile.write(payload)


@route("GET", r"/api/projects/(?P<pid>\d+)/materials/(?P<mid>\d+)/cost-ledger")
def get_stock_cost_ledger(h, conn, pid, mid):
    user = h.require_user(conn, "owner")
    project = conn.execute(
        "SELECT * FROM projects WHERE id=? AND company_id=?",
        (int(pid), user["company_id"])).fetchone()
    material = conn.execute(
        "SELECT * FROM materials WHERE id=? AND project_id=? AND company_id=?",
        (int(mid), int(pid), user["company_id"])).fetchone()
    if not project or not material:
        raise ApiError(404, "Объект или материал не найден")
    state = _stock_cost_state(conn, user["company_id"], material["id"])
    physical_balance = _material_balance(conn, material["id"])
    rows = conn.execute(
        "SELECT id, event_type, qty_delta_milli, unknown_qty_delta_milli, cost_delta_kop, "
        "effective_at, recorded_at, source_type, source_id, related_event_id, "
        "actor_name_snapshot, comment FROM stock_cost_events "
        "WHERE company_id=? AND project_id=? AND material_id=? ORDER BY id DESC LIMIT 200",
        (user["company_id"], project["id"], material["id"])).fetchall()
    known_qty = int(state["known_qty_milli"])
    known_cost = int(state["known_cost_kop"])
    h.send_json({
        "material_id": material["id"],
        "physical_balance_milli": physical_balance,
        "ledger_balance_milli": int(state["total_qty_milli"]),
        "reconciliation_delta_milli": physical_balance - int(state["total_qty_milli"]),
        "is_reconciled": physical_balance == int(state["total_qty_milli"]),
        "known_qty_milli": known_qty,
        "unknown_qty_milli": int(state["unknown_qty_milli"]),
        "known_cost_kop": known_cost,
        "known_average_price_kop": (
            (known_cost * 1000 + known_qty // 2) // known_qty if known_qty > 0 else None),
        "events": [dict(row) for row in rows],
        "events_truncated": len(rows) == 200,
    })


@route("POST", r"/api/projects/(?P<pid>\d+)/materials/(?P<mid>\d+)/inventory-adjustments")
def create_stock_inventory_adjustment(h, conn, pid, mid):
    user = h.require_user(conn, "owner")
    body = h.json_body()
    counted_qty = qty_to_milli(body.get("counted_qty"), "Фактический остаток")
    if counted_qty > MAX_QTY_MILLI:
        raise ApiError(400, "Фактический остаток слишком большой")
    reason = str(body.get("reason") or "").strip()[:300]
    if len(reason) < 3:
        raise ApiError(400, "Укажите причину инвентаризационной корректировки")
    comment = str(body.get("comment") or "").strip()[:500]
    request_id = str(body.get("request_id") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", request_id):
        raise ApiError(400, "Нужен request_id длиной 8–64 символа")
    unit_cost_kop = None
    if body.get("unit_cost") not in (None, ""):
        unit_cost_kop = price_to_kop(body["unit_cost"], "Оценка единицы")
    fingerprint = hashlib.sha256(json.dumps({
        "project_id": int(pid), "material_id": int(mid),
        "counted_qty_milli": counted_qty, "reason": reason,
        "comment": comment, "unit_cost_kop": unit_cost_kop,
    }, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    with write_transaction(conn):
        project = conn.execute(
            "SELECT * FROM projects WHERE id=? AND company_id=?",
            (int(pid), user["company_id"])).fetchone()
        material = conn.execute(
            "SELECT * FROM materials WHERE id=? AND project_id=? AND company_id=?",
            (int(mid), int(pid), user["company_id"])).fetchone()
        if not project or not material:
            raise ApiError(404, "Объект или материал не найден")
        if project["archived_at"]:
            raise ApiError(409, "Нельзя корректировать склад архивного объекта")
        existing = conn.execute(
            "SELECT * FROM stock_inventory_adjustments WHERE company_id=? AND request_id=?",
            (user["company_id"], request_id)).fetchone()
        if existing:
            if existing["request_fingerprint"] != fingerprint:
                raise ApiError(409, "Этот request_id уже использован для другой инвентаризации")
            h.send_json({
                "id": existing["id"], "balance_milli": int(existing["counted_qty_milli"]),
                "qty_delta_milli": int(existing["qty_delta_milli"]), "idempotent": True,
            })
            return
        balance_before = _material_balance(conn, material["id"])
        _ensure_stock_cost_opening(conn, user, project["id"], material["id"], now_iso())
        state = _stock_cost_state(conn, user["company_id"], material["id"])
        if int(state["total_qty_milli"]) != balance_before:
            raise ApiError(409, "Стоимостной регистр не совпадает с физическим остатком; сначала выполните сверку")
        reserved = _material_reserved(conn, material["id"])
        delta = counted_qty - balance_before
        if delta == 0:
            raise ApiError(409, "Фактический остаток совпадает с учётным; корректировка не требуется")
        if counted_qty < reserved:
            raise ApiError(409, "Фактический остаток меньше уже зарезервированного количества")
        if delta > 0 and unit_cost_kop is None:
            # Surplus without source documents remains physically present but has unknown cost.
            unknown_delta = delta
            cost_delta = None
        elif delta > 0:
            unknown_delta = 0
            cost_delta = line_amount_kop(delta, unit_cost_kop)
        else:
            if unit_cost_kop is not None:
                raise ApiError(400, "Для уменьшения остатка оценка единицы не указывается: стоимость берётся из регистра")
            try:
                allocation = issue_cost_split(
                    state["known_qty_milli"], state["known_cost_kop"],
                    state["unknown_qty_milli"], -delta)
            except ValueError as exc:
                raise ApiError(409, "Нельзя скорректировать остаток по стоимостному регистру: " + str(exc)) from exc
            unknown_delta = -int(allocation["unknown_qty_milli"])
            cost_delta = (-int(allocation["cost_total_kop"])
                          if allocation["known_qty_milli"] > 0 else None)
        event_at = now_iso()
        cur = conn.execute(
            "INSERT INTO stock_inventory_adjustments "
            "(company_id, project_id, material_id, balance_before_milli, counted_qty_milli, "
            "qty_delta_milli, known_cost_delta_kop, unknown_qty_delta_milli, reason, comment, "
            "request_id, request_fingerprint, actor_id, actor_name_snapshot, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (user["company_id"], project["id"], material["id"], balance_before,
             counted_qty, delta, cost_delta, unknown_delta, reason, comment,
             request_id, fingerprint, user["id"], str(user.get("name") or ""), event_at))
        _append_stock_cost_event(
            conn, user, project["id"], material["id"], "inventory_adjustment",
            delta, unknown_delta, cost_delta, "stock_inventory_adjustment",
            cur.lastrowid, event_at, reason + (": " + comment if comment else ""))
        log_audit(
            conn, user, "stock_inventory_adjusted", "material", material["id"],
            f"{material['name']}: {fmt_qty(balance_before)} → {fmt_qty(counted_qty)} "
            f"{material['unit']}; причина: {reason}",
            project_id=project["id"])
    h.send_json({
        "id": cur.lastrowid, "balance_before_milli": balance_before,
        "counted_qty_milli": counted_qty, "qty_delta_milli": delta,
        "known_cost_delta_kop": cost_delta, "unknown_qty_delta_milli": unknown_delta,
        "balance_milli": _material_balance(conn, material["id"]),
    }, status=201)


@route("GET", r"/api/projects/(?P<pid>\d+)/materials/(?P<mid>\d+)/inventory-adjustments")
def list_stock_inventory_adjustments(h, conn, pid, mid):
    user = h.require_user(conn)
    project = _project_member(conn, user, pid)
    material = conn.execute(
        "SELECT * FROM materials WHERE id=? AND project_id=? AND company_id=?",
        (int(mid), project["id"], user["company_id"])).fetchone()
    if not material:
        raise ApiError(404, "Материал не найден на этом объекте")
    rows = conn.execute(
        "SELECT a.*, COALESCE(a.actor_name_snapshot, '') actor_name "
        "FROM stock_inventory_adjustments a WHERE a.company_id=? AND a.project_id=? "
        "AND a.material_id=? ORDER BY a.id DESC LIMIT 200",
        (user["company_id"], project["id"], material["id"])).fetchall()
    h.send_json({"adjustments": [dict(row) for row in rows],
                 "balance_milli": _material_balance(conn, material["id"])})


# ---------- межобъектные перемещения материалов ----------

def _stock_transfer_history(conn, transfer, user, event, details=""):
    conn.execute(
        "INSERT INTO stock_transfer_history "
        "(transfer_id, company_id, actor_id, actor_name, event, details, created_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (transfer["id"], user["company_id"], user["id"], user.get("name", ""),
         event, (details or "")[:500], now_iso()))


def _stock_transfer_payload(conn, row):
    history = [dict(item) for item in conn.execute(
        "SELECT event, actor_name, details, created_at FROM stock_transfer_history "
        "WHERE transfer_id=? AND company_id=? ORDER BY id",
        (row["id"], row["company_id"])).fetchall()]
    return {**dict(row), "history": history}


def _material_landed_average_price(conn, material):
    row = conn.execute(
        "SELECT COALESCE(SUM(qty_milli),0) q FROM stock_moves "
        "WHERE material_id=? AND move_type='in'", (material["id"],)).fetchone()
    transfer_row = conn.execute(
        "SELECT COALESCE(SUM(qty_milli),0) q, COALESCE(SUM(total_cost_kop),0) cost "
        "FROM stock_transfers WHERE destination_material_id=? AND status='received'",
        (material["id"],)).fetchone()
    base_qty = int(row["q"])
    total_qty = base_qty + int(transfer_row["q"])
    total_cost = int(_material_row(conn, material)["purchased_kop"]) + int(transfer_row["cost"])
    if total_qty <= 0:
        return 0
    return (total_cost * 1000 + total_qty // 2) // total_qty


@route("GET", r"/api/projects/(?P<pid>\d+)/materials/(?P<mid>\d+)/reservations")
def list_stock_reservations(h, conn, pid, mid):
    user = h.require_user(conn)
    project = _project_member(conn, user, pid)
    material = conn.execute(
        "SELECT * FROM materials WHERE id=? AND project_id=? AND company_id=?",
        (int(mid), project["id"], user["company_id"])).fetchone()
    if not material:
        raise ApiError(404, "Материал не найден на этом объекте")
    rows = conn.execute(
        "SELECT sr.*, u.name created_by_name FROM stock_reservations sr "
        "JOIN users u ON u.id=sr.created_by "
        "WHERE sr.company_id=? AND sr.project_id=? AND sr.material_id=? ORDER BY sr.id DESC",
        (user["company_id"], project["id"], material["id"])).fetchall()
    issue_rows = conn.execute(
        "SELECT sm.id, sm.reservation_id, sm.qty_milli, sm.comment, sm.created_at, "
        "recipient.name issued_to_user_name, actor.name created_by_name "
        "FROM stock_moves sm "
        "LEFT JOIN users recipient ON recipient.id=sm.issued_to_user_id "
        "LEFT JOIN users actor ON actor.id=sm.created_by "
        "WHERE sm.company_id=? AND sm.project_id=? AND sm.material_id=? "
        "AND sm.reservation_id IS NOT NULL AND sm.move_type='out' ORDER BY sm.id",
        (user["company_id"], project["id"], material["id"])).fetchall()
    issues_by_reservation = {}
    for issue in issue_rows:
        issues_by_reservation.setdefault(int(issue["reservation_id"]), []).append(dict(issue))
    reservations = []
    for row in rows:
        item = dict(row)
        item["issues"] = issues_by_reservation.get(int(row["id"]), [])
        reservations.append(item)
    h.send_json({"reservations": reservations,
                 "reserved_milli": _material_reserved(conn, material["id"]),
                 "available_milli": max(0, _material_balance(conn, material["id"]) -
                                         _material_reserved(conn, material["id"]))})


@route("POST", r"/api/projects/(?P<pid>\d+)/materials/(?P<mid>\d+)/reservations")
def create_stock_reservation(h, conn, pid, mid):
    user = h.require_user(conn, "owner")
    body = h.json_body()
    qty = qty_to_milli(body.get("qty"), "Количество")
    if qty > 10 ** 12:
        raise ApiError(400, "Количество слишком большое")
    request_id = str(body.get("request_id") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", request_id):
        raise ApiError(400, "Нужен request_id длиной 8–64 символа")
    comment = str(body.get("comment") or "").strip()[:500]
    task_id = body.get("task_id")
    if task_id not in (None, ""):
        try:
            task_id = int(task_id)
        except (TypeError, ValueError):
            raise ApiError(400, "Задача указана неверно")
    else:
        task_id = None
    fingerprint = hashlib.sha256(json.dumps({
        "project_id": int(pid), "material_id": int(mid), "qty_milli": qty,
        "task_id": task_id, "comment": comment,
    }, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    with write_transaction(conn):
        project = conn.execute("SELECT * FROM projects WHERE id=? AND company_id=?",
                               (int(pid), user["company_id"])).fetchone()
        material = conn.execute(
            "SELECT * FROM materials WHERE id=? AND project_id=? AND company_id=?",
            (int(mid), int(pid), user["company_id"])).fetchone()
        if not project or not material:
            raise ApiError(404, "Объект или материал не найден")
        if project["archived_at"]:
            raise ApiError(409, "Нельзя резервировать материалы архивного объекта")
        if task_id is not None:
            task = conn.execute(
                "SELECT id FROM tasks WHERE id=? AND project_id=?",
                (task_id, project["id"])).fetchone()
            if not task:
                raise ApiError(400, "Задача не относится к этому объекту")
        existing = conn.execute(
            "SELECT * FROM stock_reservations WHERE company_id=? AND request_id=?",
            (user["company_id"], request_id)).fetchone()
        if existing:
            if existing["request_fingerprint"] != fingerprint:
                raise ApiError(409, "Этот request_id уже использован для другого резерва")
            h.send_json({"id": existing["id"], "status": existing["status"], "duplicate": True})
            return
        balance = _material_balance(conn, material["id"])
        reserved = _material_reserved(conn, material["id"])
        available = max(0, balance - reserved)
        if qty > available:
            raise ApiError(400, f"Недостаточно свободного остатка: доступно {fmt_qty(available)} {material['unit']}")
        cur = conn.execute(
            "INSERT INTO stock_reservations (company_id, project_id, material_id, qty_milli, "
            "status, request_id, request_fingerprint, comment, created_by, created_at, task_id) "
            "VALUES (?,?,?,?, 'active',?,?,?,?,?,?)",
            (user["company_id"], project["id"], material["id"], qty,
             request_id, fingerprint, comment, user["id"], now_iso(), task_id))
        row = conn.execute("SELECT * FROM stock_reservations WHERE id=?", (cur.lastrowid,)).fetchone()
        log_audit(conn, user, "stock_reserved", "stock_reservation", row["id"],
                  f"{material['name']}: {fmt_qty(qty)} {material['unit']}; {comment}",
                  project_id=project["id"])
    h.send_json({"id": cur.lastrowid, "status": "active",
                 "reserved_milli": _material_reserved(conn, material["id"]),
                 "available_milli": max(0, _material_balance(conn, material["id"]) -
                                         _material_reserved(conn, material["id"]))}, status=201)


@route("POST", r"/api/stock-reservations/(?P<rid>\d+)/consume")
def consume_stock_reservation(h, conn, rid):
    user = h.require_user(conn, "owner")
    body = h.json_body()
    qty = qty_to_milli(body.get("qty"), "Количество")
    if qty > MAX_QTY_MILLI:
        raise ApiError(400, "Количество слишком большое")
    request_id = str(body.get("request_id") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", request_id):
        raise ApiError(400, "Нужен request_id длиной 8–64 символа")
    try:
        recipient_id = int(body.get("issued_to_user_id"))
    except (TypeError, ValueError):
        raise ApiError(400, "Укажите получателя выдачи")
    comment = str(body.get("comment") or "").strip()[:500]
    with write_transaction(conn):
        row = conn.execute(
            "SELECT sr.*, p.archived_at, m.name material_name, m.unit "
            "FROM stock_reservations sr JOIN projects p ON p.id=sr.project_id "
            "JOIN materials m ON m.id=sr.material_id "
            "WHERE sr.id=? AND sr.company_id=?",
            (int(rid), user["company_id"])).fetchone()
        if not row:
            raise ApiError(404, "Резервирование не найдено")
        if row["archived_at"]:
            raise ApiError(409, "Нельзя выдавать материал с архивного объекта")
        recipient = conn.execute(
            "SELECT * FROM users WHERE id=? AND company_id=? AND is_active=1",
            (recipient_id, user["company_id"])).fetchone()
        if not recipient or recipient["role"] not in ("owner", "foreman"):
            raise ApiError(400, "Получатель не найден среди активных сотрудников компании")
        if recipient["role"] == "foreman":
            project = conn.execute("SELECT * FROM projects WHERE id=?", (row["project_id"],)).fetchone()
            _ensure_project_foreman_member(conn, user, project, recipient)
        existing = conn.execute(
            "SELECT * FROM stock_moves WHERE company_id=? AND request_id=?",
            (user["company_id"], request_id)).fetchone()
        if existing:
            same = (existing["reservation_id"] == int(rid)
                    and existing["qty_milli"] == qty
                    and existing["issued_to_user_id"] == recipient_id
                    and existing["move_type"] == "out"
                    and existing["comment"] == comment)
            if not same:
                raise ApiError(409, "Этот request_id уже использован для другого складского движения")
            h.send_json({"id": existing["id"], "reservation_id": int(rid),
                         "status": row["status"], "duplicate": True})
            return
        remaining = int(row["qty_milli"]) - int(row["consumed_milli"])
        if row["status"] != "active" or remaining <= 0:
            raise ApiError(409, "В резерве больше нет доступного количества")
        if qty > remaining:
            raise ApiError(400, f"Нельзя выдать больше остатка резерва: доступно {fmt_qty(remaining)} {row['unit']}")
        if qty > _material_balance(conn, row["material_id"]):
            raise ApiError(409, "Физический остаток меньше количества резерва; требуется сверка склада")
        material = conn.execute(
            "SELECT * FROM materials WHERE id=? AND company_id=?",
            (row["material_id"], user["company_id"])).fetchone()
        if not material:
            raise ApiError(404, "Материал не найден")
        event_at = now_iso()
        _ensure_stock_cost_opening(
            conn, user, row["project_id"], row["material_id"], event_at)
        state = _stock_cost_state(conn, user["company_id"], row["material_id"])
        try:
            issue_allocation = issue_cost_split(
                state["known_qty_milli"], state["known_cost_kop"],
                state["unknown_qty_milli"], qty)
        except ValueError as exc:
            raise ApiError(409, "Не удалось оценить выдачу из резерва по стоимостному регистру: " + str(exc)) from exc
        issue_cost_kop = issue_allocation["cost_total_kop"]
        issue_move_cost_kop = (
            None if issue_allocation["unknown_qty_milli"] > 0 else issue_cost_kop)
        cur = conn.execute(
            "INSERT INTO stock_moves (company_id, project_id, material_id, move_type, qty_milli, "
            "price_kop, comment, created_by, created_at, request_id, issued_to_user_id, "
            "reservation_id, cost_total_kop, material_name_snapshot, unit_snapshot, "
            "recipient_name_snapshot, created_by_name_snapshot, project_name_snapshot, project_address_snapshot) "
            "VALUES (?,?,?,'out',?,0,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (user["company_id"], row["project_id"], row["material_id"], qty,
             comment, user["id"], event_at, request_id, recipient_id, int(rid),
             issue_move_cost_kop, row["material_name"], row["unit"], recipient["name"],
             user["name"],
             conn.execute("SELECT name FROM projects WHERE id=?", (row["project_id"],)).fetchone()["name"],
             conn.execute("SELECT address FROM projects WHERE id=?", (row["project_id"],)).fetchone()["address"]))
        _append_stock_cost_event(
            conn, user, row["project_id"], row["material_id"], "issue",
            -qty, -issue_allocation["unknown_qty_milli"], -issue_cost_kop,
            "stock_move", cur.lastrowid, event_at, comment)
        consumed = int(row["consumed_milli"]) + qty
        close = consumed >= int(row["qty_milli"])
        conn.execute(
            "UPDATE stock_reservations SET consumed_milli=?, "
            "status=CASE WHEN ? THEN 'released' ELSE status END, "
            "close_reason=CASE WHEN ? THEN 'consumed' ELSE close_reason END, "
            "released_by=CASE WHEN ? THEN ? ELSE released_by END, "
            "released_at=CASE WHEN ? THEN ? ELSE released_at END WHERE id=?",
            (consumed, int(close), int(close), int(close), user["id"],
             int(close), now_iso(), int(rid)))
        log_audit(conn, user, "stock_reservation_consumed", "stock_reservation", int(rid),
                  f"{row['material_name']}: выдано {fmt_qty(qty)} {row['unit']} "
                  f"получателю {recipient['name']}; использовано {fmt_qty(consumed)} из {fmt_qty(row['qty_milli'])}",
                  project_id=row["project_id"])
    balance = _material_balance(conn, row["material_id"])
    h.send_json({"id": cur.lastrowid, "reservation_id": int(rid),
                 "consumed_milli": consumed, "remaining_milli": max(0, int(row["qty_milli"]) - consumed),
                 "status": "consumed" if close else "active",
                 "balance_milli": balance,
                 "available_milli": max(0, balance - _material_reserved(conn, row["material_id"]))}, status=201)


@route("POST", r"/api/stock-reservations/(?P<rid>\d+)/release")
def release_stock_reservation(h, conn, rid):
    user = h.require_user(conn, "owner")
    with write_transaction(conn):
        row = conn.execute(
            "SELECT sr.*, p.archived_at FROM stock_reservations sr "
            "JOIN projects p ON p.id=sr.project_id "
            "WHERE sr.id=? AND sr.company_id=?",
            (int(rid), user["company_id"])).fetchone()
        if not row:
            raise ApiError(404, "Резервирование не найдено")
        if row["status"] == "released":
            h.send_json({"id": row["id"], "status": "released", "close_reason": row["close_reason"],
                         "consumed_milli": row["consumed_milli"],
                         "released_milli": max(0, row["qty_milli"] - row["consumed_milli"]),
                         "idempotent": True})
            return
        unused = max(0, int(row["qty_milli"]) - int(row["consumed_milli"]))
        conn.execute(
            "UPDATE stock_reservations SET status='released', close_reason='released', "
            "released_by=?, released_at=? WHERE id=? AND status='active'",
            (user["id"], now_iso(), row["id"]))
        log_audit(conn, user, "stock_reservation_released", "stock_reservation", row["id"],
                  f"Освобождён неиспользованный остаток {fmt_qty(unused)} из "
                  f"{fmt_qty(row['qty_milli'])}; ранее выдано {fmt_qty(row['consumed_milli'])}",
                  project_id=row["project_id"])
    h.send_json({"id": row["id"], "status": "released", "close_reason": "released",
                 "consumed_milli": int(row["consumed_milli"]), "released_milli": unused,
                 "available_milli": max(0, _material_balance(conn, row["material_id"]) -
                                         _material_reserved(conn, row["material_id"]))})


@route("GET", r"/api/projects/(?P<pid>\d+)/stock-transfers")
def list_stock_transfers(h, conn, pid):
    user = h.require_user(conn)
    project = _project_member(conn, user, pid)
    rows = conn.execute(
        "SELECT st.*, sp.name source_project_name, dp.name destination_project_name "
        "FROM stock_transfers st "
        "JOIN projects sp ON sp.id=st.source_project_id "
        "JOIN projects dp ON dp.id=st.destination_project_id "
        "WHERE st.company_id=? AND (st.source_project_id=? OR st.destination_project_id=?) "
        "ORDER BY st.id DESC LIMIT 200",
        (user["company_id"], project["id"], project["id"])).fetchall()
    h.send_json({"transfers": [_stock_transfer_payload(conn, row) for row in rows]})


@route("POST", r"/api/projects/(?P<pid>\d+)/stock-transfers")
def create_stock_transfer(h, conn, pid):
    user = h.require_user(conn, "owner")
    source = conn.execute(
        "SELECT * FROM projects WHERE id=? AND company_id=?",
        (int(pid), user["company_id"])).fetchone()
    if not source:
        raise ApiError(404, "Объект-отправитель не найден")
    body = h.json_body()
    try:
        destination_id = int(body.get("destination_project_id"))
        material_id = int(body.get("material_id"))
    except (TypeError, ValueError):
        raise ApiError(400, "Выберите объект-получатель и материал")
    qty = qty_to_milli(body.get("qty"), "Количество")
    if qty > 10 ** 12:
        raise ApiError(400, "Количество слишком большое")
    comment = str(body.get("comment") or "").strip()[:500]
    request_id = str(body.get("request_id") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", request_id):
        raise ApiError(400, "Нужен request_id длиной 8–64 символа для защиты от повторного перемещения")
    fingerprint = hashlib.sha256(json.dumps({
        "source_project_id": int(pid), "destination_project_id": destination_id,
        "material_id": material_id, "qty_milli": qty, "comment": comment,
    }, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    with write_transaction(conn):
        source = conn.execute(
            "SELECT * FROM projects WHERE id=? AND company_id=?",
            (int(pid), user["company_id"])).fetchone()
        destination = conn.execute(
            "SELECT * FROM projects WHERE id=? AND company_id=?",
            (destination_id, user["company_id"])).fetchone()
        if not source or not destination:
            raise ApiError(404, "Объект-отправитель или объект-получатель не найден")
        # Сначала разрешаем безопасный повтор уже созданной операции. Иначе
        # повтор после успешного завершения и архивации объектов ошибочно
        # возвращал бы 409 вместо подтверждения исходного результата.
        existing = conn.execute(
            "SELECT * FROM stock_transfers WHERE company_id=? AND request_id=?",
            (user["company_id"], request_id)).fetchone()
        if existing:
            if existing["request_fingerprint"] != fingerprint:
                raise ApiError(409, "Этот request_id уже использован для другого перемещения")
            h.send_json({"id": existing["id"], "status": existing["status"], "duplicate": True})
            return
        if source["id"] == destination["id"]:
            raise ApiError(400, "Нельзя переместить материал на тот же объект")
        if source["archived_at"] or destination["archived_at"]:
            raise ApiError(409, "Нельзя перемещать материалы на архивный объект или с него")
        material = conn.execute(
            "SELECT * FROM materials WHERE id=? AND project_id=? AND company_id=?",
            (material_id, source["id"], user["company_id"])).fetchone()
        if not material:
            raise ApiError(404, "Материал не найден на объекте-отправителе")
        balance = _material_balance(conn, material["id"])
        reserved = _material_reserved(conn, material["id"])
        available = max(0, balance - reserved)
        if qty > available:
            raise ApiError(400, f"Нельзя переместить больше свободного остатка: доступно {fmt_qty(available)} {material['unit']}; зарезервировано {fmt_qty(reserved)}")
        destination_material = conn.execute(
            "SELECT * FROM materials WHERE project_id=? AND company_id=? AND name=? AND unit=?",
            (destination["id"], user["company_id"], material["name"], material["unit"])).fetchone()
        if not destination_material:
            material_cur = conn.execute(
                "INSERT INTO materials (company_id, project_id, name, unit, min_qty_milli, created_at) "
                "VALUES (?,?,?,?,0,?)",
                (user["company_id"], destination["id"], material["name"], material["unit"], now_iso()))
            destination_material = conn.execute(
                "SELECT * FROM materials WHERE id=?", (material_cur.lastrowid,)).fetchone()
            log_audit(conn, user, "material_created_from_transfer", "material", destination_material["id"],
                      f"{material['name']} {material['unit']} создан при перемещении №{request_id}",
                      project_id=destination["id"])
        event_at = now_iso()
        _ensure_stock_cost_opening(
            conn, user, source["id"], material["id"], event_at)
        state = _stock_cost_state(conn, user["company_id"], material["id"])
        try:
            transfer_allocation = issue_cost_split(
                state["known_qty_milli"], state["known_cost_kop"],
                state["unknown_qty_milli"], qty)
        except ValueError as exc:
            raise ApiError(409, "Не удалось оценить перемещение по стоимостному регистру: " + str(exc)) from exc
        total_cost = transfer_allocation["cost_total_kop"]
        unit_cost = (total_cost * 1000 + qty // 2) // qty
        cur = conn.execute(
            "INSERT INTO stock_transfers (company_id, source_project_id, destination_project_id, "
            "source_material_id, destination_material_id, name_snapshot, unit_snapshot, qty_milli, "
            "unit_cost_kop, total_cost_kop, status, request_id, request_fingerprint, comment, "
            "created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,'in_transit',?,?,?,?,?)",
            (user["company_id"], source["id"], destination["id"], material["id"],
             destination_material["id"], material["name"], material["unit"], qty,
             unit_cost, total_cost, request_id, fingerprint, comment, user["id"], now_iso()))
        row = conn.execute("SELECT * FROM stock_transfers WHERE id=?", (cur.lastrowid,)).fetchone()
        _append_stock_cost_event(
            conn, user, source["id"], material["id"], "transfer_out",
            -qty, -transfer_allocation["unknown_qty_milli"], -total_cost,
            "stock_transfer", row["id"], event_at, comment)
        _stock_transfer_history(conn, row, user, "dispatched",
            f"{fmt_qty(qty)} {material['unit']} · {source['name']} → {destination['name']}")
        log_audit(conn, user, "stock_transfer_dispatched", "stock_transfer", row["id"],
                  f"{material['name']}: {fmt_qty(qty)} {material['unit']} · {source['name']} → {destination['name']}; "
                  f"оценка {fmt_money(total_cost)}",
                  project_id=source["id"])
    h.send_json({"id": cur.lastrowid, "status": "in_transit",
                 "destination_material_id": destination_material["id"],
                 "unit_cost_kop": unit_cost, "total_cost_kop": total_cost}, status=201)


@route("POST", r"/api/stock-transfers/(?P<tid>\d+)/receive")
def receive_stock_transfer(h, conn, tid):
    user = h.require_user(conn, "owner")
    with write_transaction(conn):
        row = conn.execute(
            "SELECT st.*, sp.archived_at source_archived, dp.archived_at destination_archived "
            "FROM stock_transfers st JOIN projects sp ON sp.id=st.source_project_id "
            "JOIN projects dp ON dp.id=st.destination_project_id "
            "WHERE st.id=? AND st.company_id=?",
            (int(tid), user["company_id"])).fetchone()
        if not row:
            raise ApiError(404, "Перемещение не найдено")
        if row["status"] == "received":
            h.send_json({"id": row["id"], "status": "received", "idempotent": True,
                         "destination_material_id": row["destination_material_id"],
                         "balance_milli": _material_balance(conn, row["destination_material_id"])})
            return
        if row["status"] != "in_transit":
            raise ApiError(409, "Перемещение нельзя принять в текущем статусе")
        if row["source_archived"] or row["destination_archived"]:
            raise ApiError(409, "Нельзя принять перемещение: один из объектов находится в архиве")
        event_at = now_iso()
        _ensure_stock_cost_opening(
            conn, user, row["destination_project_id"],
            row["destination_material_id"], event_at)
        source_cost_event = conn.execute(
            "SELECT * FROM stock_cost_events WHERE company_id=? AND material_id=? "
            "AND source_type='stock_transfer' AND source_id=? AND event_type='transfer_out' "
            "ORDER BY id LIMIT 1",
            (user["company_id"], row["source_material_id"], row["id"])).fetchone()
        if source_cost_event:
            incoming_unknown = abs(int(source_cost_event["unknown_qty_delta_milli"]))
            incoming_cost = abs(int(source_cost_event["cost_delta_kop"] or 0))
            related_event_id = int(source_cost_event["id"])
        else:
            # Legacy transfers have no trustworthy cost-ledger source event.
            incoming_unknown = int(row["qty_milli"])
            incoming_cost = None
            related_event_id = None
        conn.execute(
            "UPDATE stock_transfers SET status='received', received_by=?, received_at=? "
            "WHERE id=? AND status='in_transit'",
            (user["id"], event_at, row["id"]))
        _append_stock_cost_event(
            conn, user, row["destination_project_id"],
            row["destination_material_id"], "transfer_in",
            int(row["qty_milli"]), incoming_unknown, incoming_cost,
            "stock_transfer", row["id"], event_at, row["comment"],
            related_event_id)
        _stock_transfer_history(conn, row, user, "received",
            f"Принято {fmt_qty(row['qty_milli'])} {row['unit_snapshot']} на объект")
        log_audit(conn, user, "stock_transfer_received", "stock_transfer", row["id"],
                  f"{row['name_snapshot']}: {fmt_qty(row['qty_milli'])} {row['unit_snapshot']}; "
                  f"оценка {fmt_money(row['total_cost_kop'])}",
                  project_id=row["destination_project_id"])
    h.send_json({"id": row["id"], "status": "received",
                 "destination_material_id": row["destination_material_id"],
                 "balance_milli": _material_balance(conn, row["destination_material_id"])})


# ---------- справочник расценок, файлы объекта, дефекты ----------

@route("GET", r"/api/price-book")
def price_book_list(h, conn):
    user = h.require_user(conn, "owner")
    q = parse_qs(urlparse(h.path).query)
    search = (q.get("q") or [""])[0].strip().lower()
    rows = conn.execute("SELECT * FROM price_book WHERE company_id=? ORDER BY section, name",
                        (user["company_id"],)).fetchall()
    out = []
    for r in rows:
        if search and search not in r["name"].lower() and search not in (r["section"] or "").lower() \
                and search not in (r["norm_code"] or "").lower():
            continue
        out.append({**dict(r), "amount_kop": line_amount_kop(r["qty_milli"], r["price_kop"])})
    sections = sorted({r["section"] for r in rows if r["section"]})
    h.send_json({"items": out, "sections": sections})


@route("POST", r"/api/price-book")
def price_book_create(h, conn):
    user = h.require_user(conn, "owner")
    body = h.json_body()
    name = str(body.get("name") or "").strip()
    unit = str(body.get("unit") or "").strip()
    if not name:
        raise ApiError(400, "Наименование обязательно")
    if not unit:
        raise ApiError(400, "Единица обязательна")
    qty_raw = body.get("qty")
    qty = qty_to_milli(qty_raw, "Количество") if qty_raw not in (None, "") else 1000
    price = price_to_kop(body.get("price"), "Цена")
    section = str(body.get("section") or "").strip()[:100]
    note = str(body.get("note") or "").strip()[:500]
    norm_code, norm_source = clean_norm_fields(body)
    try:
        with write_transaction(conn):
            cur = conn.execute("INSERT INTO price_book (company_id, name, unit, qty_milli, price_kop,"
                               " section, note, norm_code, norm_source, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                               (user["company_id"], name, unit, qty, price, section, note,
                                norm_code, norm_source, now_iso()))
            log_audit(conn, user, "price_book_added", "price_book", cur.lastrowid,
                      f"В справочник: «{name}» {unit} × {fmt_money(price)}")
    except sqlite3.IntegrityError as exc:
        if getattr(exc, "sqlite_errorname", "") != "SQLITE_CONSTRAINT_UNIQUE":
            raise
        raise ApiError(400, "Такая позиция (наименование + единица) уже есть в справочнике")
    h.send_json({"id": cur.lastrowid}, status=201)


@route("DELETE", r"/api/price-book/(?P<bid>\d+)")
def price_book_delete(h, conn, bid):
    user = h.require_user(conn, "owner")
    with write_transaction(conn):
        row = conn.execute("SELECT * FROM price_book WHERE id=? AND company_id=?",
                           (int(bid), user["company_id"])).fetchone()
        if not row:
            raise ApiError(404, "Позиция справочника не найдена")
        conn.execute("DELETE FROM price_book WHERE id=?", (row["id"],))
        log_audit(conn, user, "price_book_deleted", "price_book", row["id"],
                  f"Удалено из справочника: «{row['name']}»")
    h.send_json({"ok": True})


@route("POST", r"/api/projects/(?P<pid>\d+)/estimate/from-price-book")
def estimate_from_price_book(h, conn, pid):
    user, p = get_project_owner(conn, h, pid)
    body = h.json_body()
    ids = body.get("ids") or []
    if not ids:
        raise ApiError(400, "Выберите хотя бы одну позицию справочника")
    with _write_lock:
        conn.execute("BEGIN IMMEDIATE")
        try:
            added = 0
            for bid in ids:
                row = conn.execute("SELECT * FROM price_book WHERE id=? AND company_id=?",
                                   (bid, user["company_id"])).fetchone()
                if not row:
                    raise ApiError(400, "Позиция справочника не найдена")
                conn.execute("INSERT INTO estimate_items (project_id, name, unit, qty_milli,"
                             " price_kop, source_row, norm_code, norm_source, created_at) VALUES (?,?,?,?,?,NULL,?,?,?)",
                             (p["id"], row["name"], row["unit"], row["qty_milli"],
                              row["price_kop"], row["norm_code"], row["norm_source"], now_iso()))
                added += 1
            log_audit(conn, user, "estimate_from_price_book", "project", p["id"],
                      f"Из справочника добавлено позиций: {added}", project_id=p["id"])
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    h.send_json({"added": added})


@route("GET", r"/api/projects/(?P<pid>\d+)/files")
def project_files(h, conn, pid):
    user = h.require_user(conn)
    p = _project_member(conn, user, pid)
    rows = conn.execute(
        "SELECT f.id, f.project_id, f.kind, f.name, f.mime, f.size_bytes, f.created_at,"
        " u.name created_by_name,"
        " (SELECT COUNT(*) FROM snags s WHERE s.file_id=f.id AND s.status='open') open_snags"
        " FROM project_files f LEFT JOIN users u ON u.id=f.created_by"
        " WHERE f.project_id=? AND f.report_id IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM purchase_documents pd WHERE pd.file_id=f.id) "
        "ORDER BY f.id DESC", (p["id"],)).fetchall()
    h.send_json({"files": [dict(r) for r in rows]})

@route("POST", r"/api/projects/(?P<pid>\d+)/files")
def upload_project_file(h, conn, pid):
    user = h.require_user(conn)
    p = _project_member(conn, user, pid)
    body = h.json_body()
    filename = str(body.get("filename") or "file").strip()[:200] or "file"
    mime = str(body.get("mime") or "").strip()[:100]
    try:
        data = base64.b64decode(body.get("content_b64") or "", validate=True)
    except Exception:
        raise ApiError(400, "Не удалось прочитать содержимое файла")
    if not data:
        raise ApiError(400, "Файл пуст")
    if len(data) > 25 * 1024 * 1024:
        raise ApiError(400, "Файл больше 25 МБ: для больших BIM-моделей используйте полевое хранилище, "
                            "а сюда загружайте план этажа (PNG/PDF) или облегчённую 3D-модель")
    kind = _file_kind(filename, mime)
    if body.get("kind") in ("plan", "model3d", "photo", "doc"):
        kind = body["kind"]
    with write_transaction(conn):
        p = _project_member(conn, user, pid)
        cur = conn.execute("INSERT INTO project_files (project_id, company_id, kind, name, mime,"
                           " size_bytes, data, created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                           (p["id"], p["company_id"], kind, filename, mime, len(data), data,
                            user["id"], now_iso()))
        log_audit(conn, user, "file_uploaded", "project_file", cur.lastrowid,
                  f"{kind}: «{filename}» ({len(data)} байт)", project_id=p["id"])
    h.send_json({"id": cur.lastrowid, "kind": kind, "name": filename, "size_bytes": len(data)},
                status=201)

def _get_file_checked(conn, user, fid):
    row = conn.execute("SELECT * FROM project_files WHERE id=? AND company_id=?",
                       (int(fid), user["company_id"])).fetchone()
    if not row:
        raise ApiError(404, "Файл не найден")
    _project_member(conn, user, row["project_id"])
    purchase_doc = conn.execute(
        "SELECT pr.requested_by FROM purchase_documents pd "
        "JOIN purchase_requests pr ON pr.id=pd.purchase_request_id "
        "WHERE pd.file_id=?", (row["id"],)).fetchone()
    if purchase_doc and user["role"] != "owner" and purchase_doc["requested_by"] != user["id"]:
        raise ApiError(404, "Файл не найден")
    return row

@route("GET", r"/api/files/(?P<fid>\d+)")
def download_project_file(h, conn, fid):
    user = h.require_user(conn)
    row = _get_file_checked(conn, user, fid)
    data = bytes(row["data"])
    # MIME берём только из белого списка по расширению, а не из клиентских данных:
    # иначе загруженный plan.html с text/html исполнился бы в origin CRM (stored XSS).
    ext = Path(row["name"]).suffix.lower()
    safe_mime = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                 ".webp": "image/webp", ".gif": "image/gif", ".pdf": "application/pdf",
                 ".obj": "text/plain", ".stl": "model/stl", ".ply": "text/plain",
                 ".glb": "model/gltf-binary", ".gltf": "model/gltf+json"}
    mime = safe_mime.get(ext, "application/octet-stream")
    inline = ext in safe_mime
    h.send_response(200)
    h.send_header("Content-Type", mime)
    h.send_header("Content-Length", str(len(data)))
    h.send_header("Content-Disposition", f'{"inline" if inline else "attachment"}; filename="file-{row["id"]}{ext}"')
    h.send_header("Cache-Control", "private, max-age=300")
    h.send_header("X-Content-Type-Options", "nosniff")
    h.send_header("Content-Security-Policy", "default-src 'none'; sandbox")
    h.end_headers()
    h.wfile.write(data)


@route("DELETE", r"/api/files/(?P<fid>\d+)")
def delete_project_file(h, conn, fid):
    user = h.require_user(conn, "owner")
    row = _get_file_checked(conn, user, fid)
    with write_transaction(conn):
        current = _get_file_checked(conn, user, fid)
        if current["report_id"] is not None:
            raise ApiError(409, "Фотографии отчёта являются частью истории приёмки и не удаляются отдельно")
        if conn.execute("SELECT 1 FROM purchase_documents WHERE file_id=?", (current["id"],)).fetchone():
            raise ApiError(409, "Документы закупки являются частью истории поставки и отдельно не удаляются")
        executive_rows = conn.execute(
            "SELECT attachments_json FROM executive_documents WHERE company_id=?",
            (user["company_id"],)).fetchall()
        if any(any(int(item.get("file_id") or 0) == int(current["id"])
                   for item in json.loads(doc["attachments_json"] or "[]"))
               for doc in executive_rows):
            raise ApiError(409, "Файл является приложением исполнительного документа и не удаляется отдельно")
        if conn.execute(
                "SELECT 1 FROM construction_journal_participants "
                "WHERE authority_file_id=? AND company_id=? LIMIT 1",
                (current["id"], user["company_id"])).fetchone():
            raise ApiError(409, "Файл основания полномочий связан с карточкой представителя и отдельно не удаляется")
        n = conn.execute("SELECT COUNT(*) c FROM snags WHERE file_id=?",
                         (current["id"],)).fetchone()["c"]
        if n:
            raise ApiError(409, "У файла есть отметки дефектов: сначала удалите отметки на вкладке «Дефекты»")
        conn.execute("DELETE FROM project_files WHERE id=?", (current["id"],))
        log_audit(conn, user, "file_deleted", "project_file", current["id"],
                  f"Удалён файл «{current['name']}»", project_id=current["project_id"])
    h.send_json({"ok": True})


@route("GET", r"/api/projects/(?P<pid>\d+)/snags")
def snag_list(h, conn, pid):
    user = h.require_user(conn)
    p = _project_member(conn, user, pid)
    rows = conn.execute("SELECT * FROM snags WHERE project_id=? ORDER BY id DESC",
                        (p["id"],)).fetchall()
    h.send_json({"snags": [_snag_public(r) for r in rows]})

@route("POST", r"/api/snags")
def snag_create(h, conn):
    user = h.require_user(conn)
    body = h.json_body()
    title = str(body.get("title") or "").strip()
    if not title:
        raise ApiError(400, "Укажите, что не так (заголовок дефекта)")
    try:
        x, y = float(body.get("x")), float(body.get("y"))
    except (TypeError, ValueError):
        raise ApiError(400, "Координаты отметки не заданы: нажмите на план")
    if not (0.0 <= x <= 1.0 and 0.0 <= y <= 1.0):
        raise ApiError(400, "Координаты отметки вне плана")
    comment = str(body.get("comment") or "").strip()[:2000]
    with write_transaction(conn):
        f = _get_file_checked(conn, user, body.get("file_id"))
        ts = now_iso()
        cur = conn.execute("INSERT INTO snags (project_id, company_id, file_id, x, y, title, comment,"
                           " status, author_id, author_name, created_at, updated_at)"
                           " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                           (f["project_id"], f["company_id"], f["id"], x, y, title, comment,
                            "open", user["id"], user.get("name", ""), ts, ts))
        log_audit(conn, user, "snag_created", "snag", cur.lastrowid,
                  f"Дефект «{title}» на файле «{f['name']}»", project_id=f["project_id"])
    h.send_json({"id": cur.lastrowid}, status=201)


@route("PATCH", r"/api/snags/(?P<sid>\d+)")
def snag_edit(h, conn, sid):
    user = h.require_user(conn)
    body = h.json_body()
    with write_transaction(conn):
        row = conn.execute("SELECT * FROM snags WHERE id=? AND company_id=?",
                           (int(sid), user["company_id"])).fetchone()
        if not row:
            raise ApiError(404, "Отметка не найдена")
        _project_member(conn, user, row["project_id"])
        if user["role"] == "foreman":
            if row["author_id"] != user["id"]:
                raise ApiError(403, "Прораб может изменять только собственные отметки дефектов")
            if row["status"] == "closed":
                raise ApiError(403, "Закрытую отметку может изменять только владелец")
        title = str(body.get("title", row["title"])).strip()
        if not title:
            raise ApiError(400, "Заголовок дефекта не может быть пустым")
        comment = str(body.get("comment", row["comment"])).strip()[:2000]
        status = body.get("status", row["status"])
        if status not in ("open", "fixed", "closed"):
            raise ApiError(400, "Статус: open (открыт), fixed (исправлен) или closed (закрыт)")
        if user["role"] == "foreman":
            if status == "closed":
                raise ApiError(403, "Окончательно закрыть дефект может только владелец")
            if row["status"] == "fixed" and status != "fixed":
                raise ApiError(403, "Прораб не может повторно открыть исправленный дефект")
        conn.execute("UPDATE snags SET title=?, comment=?, status=?, updated_at=? WHERE id=?",
                     (title, comment, status, now_iso(), row["id"]))
        log_audit(conn, user, "snag_edited", "snag", row["id"],
                  f"«{title}»: статус {status}", project_id=row["project_id"])
    h.send_json({"ok": True})

@route("DELETE", r"/api/snags/(?P<sid>\d+)")
def snag_delete(h, conn, sid):
    user = h.require_user(conn)
    with write_transaction(conn):
        row = conn.execute("SELECT * FROM snags WHERE id=? AND company_id=?",
                           (int(sid), user["company_id"])).fetchone()
        if not row:
            raise ApiError(404, "Отметка не найдена")
        _project_member(conn, user, row["project_id"])
        if user["role"] == "foreman":
            if row["author_id"] != user["id"]:
                raise ApiError(403, "Прораб может удалять только собственные отметки дефектов")
            if row["status"] == "closed":
                raise ApiError(403, "Закрытую отметку может удалить только владелец")
        conn.execute("DELETE FROM snags WHERE id=?", (row["id"],))
        log_audit(conn, user, "snag_deleted", "snag", row["id"],
                  f"Удалена отметка «{row['title']}»", project_id=row["project_id"])
    h.send_json({"ok": True})

# ---------- запуск ----------

def _backup_zip_bytes():
    """ZIP с онлайн-копией БД (sqlite backup API, безопасно при работающем сервере)."""
    import zipfile
    buf = io.BytesIO()
    tmp_fd, tmp_name = tempfile.mkstemp(suffix=".sqlite3")
    os.close(tmp_fd)
    try:
        src = sqlite3.connect(DB_PATH)
        dst = sqlite3.connect(tmp_name)
        try:
            with dst:
                src.backup(dst)
        finally:
            dst.close(); src.close()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.write(tmp_name, arcname="crm.sqlite3")
            zf.writestr("README-BACKUP.txt",
                        "CRM Прораб: резервная копия базы.\n"
                        "Восстановление: остановите сервер, замените файл базы на crm.sqlite3 из архива "
                        "и запустите сервер с --db <этот файл>.\n")
    finally:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
    return buf.getvalue()


@route("GET", r"/api/admin/backup\.zip")
def admin_backup(h, conn):
    user = h.require_user(conn, "owner")
    payload = _backup_zip_bytes()
    stamp = datetime.now().strftime("%Y-%m-%d")
    h.send_response(200)
    h.send_header("Content-Type", "application/zip")
    h.send_header("Content-Disposition", f'attachment; filename="crm-backup-{stamp}.zip"')
    h.send_header("Content-Length", str(len(payload)))
    h.send_header("Cache-Control", "no-store")
    h.send_header("X-Content-Type-Options", "nosniff")
    h.end_headers()
    h.wfile.write(payload)


def make_server(host, port, db_path):
    global DB_PATH
    DB_PATH = str(Path(db_path).resolve())
    conn = connect()
    try:
        conn.executescript(SCHEMA)
        ensure_columns(conn)
        apply_schema_migrations(conn)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS ix_project_members_user "
            "ON project_members(company_id, user_id, project_id)")
        # Переносим существующие назначения из старых задач в явную таблицу доступа.
        conn.execute(
            "INSERT OR IGNORE INTO project_members (company_id, project_id, user_id, assigned_by, created_at) "
            "SELECT p.company_id, t.project_id, t.assignee_id, NULL, MIN(t.created_at) "
            "FROM tasks t JOIN projects p ON p.id=t.project_id "
            "JOIN users u ON u.id=t.assignee_id AND u.company_id=p.company_id AND u.role='foreman' "
            "GROUP BY p.company_id, t.project_id, t.assignee_id")
        conn.commit()
        ensure_project_archive_triggers(conn)
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS ix_reports_request_id "
            "ON reports(request_id) WHERE request_id IS NOT NULL AND request_id <> ''")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS ix_stock_moves_request_id "
            "ON stock_moves(company_id, request_id) WHERE request_id IS NOT NULL AND request_id <> ''")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS ix_stock_moves_recipient "
            "ON stock_moves(material_id, issued_to_user_id, id)")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS ix_purchase_requests_request_id "
            "ON purchase_requests(company_id, request_id) WHERE request_id IS NOT NULL AND request_id <> ''")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS ix_invoice_payments_request_id "
            "ON invoice_payments(company_id, request_id) WHERE request_id IS NOT NULL AND request_id <> ''")
        seed(conn)
    finally:
        conn.close()
    return ThreadingHTTPServer((host, port), Handler)


def main():
    ap = argparse.ArgumentParser(description="Локальная строительная CRM")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--db", default="./demo.sqlite3")
    ap.add_argument("--backup", metavar="PATH",
                    help="сделать онлайн-копию базы SQLite в PATH и выйти (без запуска сервера)")
    ap.add_argument("--check-whisper", action="store_true",
                    help="проверить движок расшифровки (faster-whisper / whisper.cpp) и выйти")
    args = ap.parse_args()
    if args.backup:
        src = sqlite3.connect(str(Path(args.db).resolve()))
        dst = sqlite3.connect(str(Path(args.backup).resolve()))
        try:
            with dst:
                src.backup(dst)
        finally:
            dst.close(); src.close()
        print(f"Резервная копия базы записана: {args.backup}")
        raise SystemExit(0)
    if args.check_whisper:
        st = voice_status()
        print(json.dumps(st, ensure_ascii=False, indent=2))
        print("Расшифровка ГОТОВА (движок: %s)." % st.get("engine") if st["available"]
              else "Расшифровка НЕдоступна — ручной ввод работает полностью.")
        raise SystemExit(0 if st["available"] else 1)
    srv = make_server(args.host, args.port, args.db)
    print(f"CRM запущена: http://{args.host}:{args.port}  (база: {DB_PATH})")
    print("Демо-входы: owner / owner123 (владелец), prorab / prorab123 (прораб)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
