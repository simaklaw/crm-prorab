"""Интеграционные тесты межобъектных перемещений склада."""
import concurrent.futures
import json
import sqlite3
import subprocess
import sys
import tempfile
import time
import threading
import urllib.error
import urllib.request
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class Client:
    def __init__(self, base):
        self.base, self.cookie = base, ""

    def json(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"}
        if self.cookie:
            headers["Cookie"] = self.cookie
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=20) as response:
                if response.headers.get("Set-Cookie"):
                    self.cookie = response.headers["Set-Cookie"].split(";")[0]
                raw = response.read().decode()
                return response.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as error:
            raw = error.read().decode()
            return error.code, json.loads(raw) if raw else {}


class StockTransferTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="crm_stock_transfers_")
        cls.db = Path(cls.tmp) / "transfers.sqlite3"
        cls.proc = subprocess.Popen(
            [sys.executable, "-B", "server.py", "--host", "127.0.0.1",
             "--port", "8898", "--db", str(cls.db)],
            cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cls.base = "http://127.0.0.1:8898"
        for _ in range(120):
            try:
                with urllib.request.urlopen(cls.base + "/api/health", timeout=1):
                    break
            except Exception:
                time.sleep(0.1)
        else:
            cls.proc.kill()
            raise RuntimeError("сервер не поднялся")
        cls.owner = Client(cls.base)
        cls.foreman = Client(cls.base)
        assert cls.owner.json("POST", "/api/login", {"username": "owner", "password": "owner123"})[0] == 200
        assert cls.foreman.json("POST", "/api/login", {"username": "prorab", "password": "prorab123"})[0] == 200

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(timeout=10)

    def setUp(self):
        suffix = self._testMethodName.replace("test_", "").replace("_", "-")
        status, source = self.owner.json("POST", "/api/projects", {
            "name": "Источник " + suffix, "address": "Адрес источника",
        })
        self.assertIn(status, (200, 201), source)
        self.source_id = source["id"]
        status, destination = self.owner.json("POST", "/api/projects", {
            "name": "Получатель " + suffix, "address": "Адрес получателя",
        })
        self.assertIn(status, (200, 201), destination)
        self.destination_id = destination["id"]
        status, material = self.owner.json("POST", f"/api/projects/{self.source_id}/materials", {
            "name": "Цемент М500", "unit": "меш",
        })
        self.assertEqual(status, 201, material)
        self.material_id = material["id"]
        status, receipt = self.owner.json("POST",
            f"/api/projects/{self.source_id}/materials/{self.material_id}/moves", {
                "move_type": "in", "qty": "10", "price": "100",
                "request_id": "initial-stock-" + suffix[:32],
            })
        self.assertEqual(status, 201, receipt)
        self.request_id = "transfer-" + suffix[:40]

    def dispatch(self, qty="4", request_id=None):
        return self.owner.json("POST", f"/api/projects/{self.source_id}/stock-transfers", {
            "destination_project_id": self.destination_id,
            "material_id": self.material_id, "qty": qty,
            "request_id": request_id or self.request_id,
            "comment": "Переброска остатка между объектами",
        })

    def materials(self, project_id):
        return self.owner.json("GET", f"/api/projects/{project_id}/materials")[1]["materials"]

    def test_dispatch_and_receipt_move_stock_without_double_counting_purchases(self):
        status, result = self.dispatch("4")
        self.assertEqual(status, 201, result)
        self.assertEqual(result["status"], "in_transit")
        with sqlite3.connect(self.db) as db:
            db.row_factory = sqlite3.Row
            transfer_out_event = db.execute(
                "SELECT id, qty_delta_milli, unknown_qty_delta_milli, cost_delta_kop "
                "FROM stock_cost_events WHERE source_type='stock_transfer' AND source_id=? "
                "AND event_type='transfer_out'", (result["id"],)).fetchone()
        self.assertEqual(tuple(transfer_out_event[1:]), (-4000, 0, -40000))
        source = next(m for m in self.materials(self.source_id) if m["id"] == self.material_id)
        destination = next(m for m in self.materials(self.destination_id) if m["name"] == "Цемент М500")
        self.assertEqual(source["balance_milli"], 6000)
        self.assertEqual(destination["balance_milli"], 0)
        self.assertEqual(source["transferred_out_kop"], 40000)
        self.assertEqual(destination["transferred_in_kop"], 0)
        self.assertEqual(destination["purchased_kop"], 0)
        incoming = self.owner.json("GET", f"/api/projects/{self.destination_id}/stock-transfers")
        self.assertEqual(incoming[0], 200)
        transfer = next(t for t in incoming[1]["transfers"] if t["id"] == result["id"])
        self.assertEqual(transfer["status"], "in_transit")
        self.assertEqual(transfer["history"][0]["event"], "dispatched")
        self.assertEqual(transfer["history"][0]["actor_name"], "Анна Смирнова")
        received = self.owner.json("POST", f"/api/stock-transfers/{result['id']}/receive")
        self.assertEqual(received[0], 200, received)
        self.assertEqual(received[1]["status"], "received")
        with sqlite3.connect(self.db) as db:
            db.row_factory = sqlite3.Row
            transfer_in_event = db.execute(
                "SELECT qty_delta_milli, unknown_qty_delta_milli, cost_delta_kop, related_event_id "
                "FROM stock_cost_events WHERE source_type='stock_transfer' AND source_id=? "
                "AND event_type='transfer_in'", (result["id"],)).fetchone()
        self.assertEqual(tuple(transfer_in_event[:3]), (4000, 0, 40000))
        self.assertEqual(transfer_in_event["related_event_id"], transfer_out_event["id"])
        destination = next(m for m in self.materials(self.destination_id) if m["name"] == "Цемент М500")
        self.assertEqual(destination["balance_milli"], 4000)
        self.assertEqual(destination["transferred_in_kop"], 40000)
        self.assertEqual(destination["purchased_kop"], 0)
        source = next(m for m in self.materials(self.source_id) if m["id"] == self.material_id)
        self.assertEqual(source["balance_milli"], 6000)
        self.assertEqual(source["transferred_out_kop"], 40000)
        retry_status, retry = self.owner.json(
            "POST", f"/api/stock-transfers/{result['id']}/receive")
        self.assertEqual(retry_status, 200, retry)
        self.assertTrue(retry["idempotent"])
        self.assertEqual(retry["balance_milli"], 4000)
        with sqlite3.connect(self.db) as db:
            self.assertEqual(db.execute(
                "SELECT COUNT(*) FROM stock_cost_events WHERE source_type='stock_transfer' "
                "AND source_id=? AND event_type='transfer_in'", (result["id"],)).fetchone()[0], 1)
        history = self.owner.json("GET", f"/api/projects/{self.source_id}/stock-transfers")[1]["transfers"]
        row = next(t for t in history if t["id"] == result["id"])
        self.assertEqual([x["event"] for x in row["history"]], ["dispatched", "received"])

    def test_unknown_cost_is_preserved_across_inter_site_transfer(self):
        receipt_status, receipt = self.owner.json(
            "POST", f"/api/projects/{self.source_id}/materials/{self.material_id}/moves", {
                "move_type": "in", "qty": "2",
                "request_id": "transfer-unknown-in-01",
            })
        self.assertEqual(receipt_status, 201, receipt)
        status, transfer = self.dispatch("2", "transfer-unknown-out-01")
        self.assertEqual(status, 201, transfer)
        self.assertEqual(transfer["total_cost_kop"], 0)
        received = self.owner.json("POST", f"/api/stock-transfers/{transfer['id']}/receive")
        self.assertEqual(received[0], 200, received)
        with sqlite3.connect(self.db) as db:
            db.row_factory = sqlite3.Row
            outgoing = db.execute(
                "SELECT qty_delta_milli, unknown_qty_delta_milli, cost_delta_kop "
                "FROM stock_cost_events WHERE source_id=? AND event_type='transfer_out'",
                (transfer["id"],)).fetchone()
            incoming = db.execute(
                "SELECT qty_delta_milli, unknown_qty_delta_milli, cost_delta_kop "
                "FROM stock_cost_events WHERE source_id=? AND event_type='transfer_in'",
                (transfer["id"],)).fetchone()
        self.assertEqual(tuple(outgoing), (-2000, -2000, 0))
        self.assertEqual(tuple(incoming), (2000, 2000, 0))

    def test_inventory_adjustments_preserve_unknown_cost_and_reconcile_physical_balance(self):
        status, surplus = self.owner.json(
            "POST", f"/api/projects/{self.source_id}/materials/{self.material_id}/inventory-adjustments", {
                "counted_qty": "12", "reason": "Излишек при пересчёте",
                "comment": "Обнаружены две дополнительные единицы",
                "request_id": "inventory-surplus-001",
            })
        self.assertEqual(status, 201, surplus)
        self.assertEqual(surplus["balance_before_milli"], 10000)
        self.assertEqual(surplus["balance_milli"], 12000)
        self.assertEqual(surplus["qty_delta_milli"], 2000)
        self.assertEqual(surplus["unknown_qty_delta_milli"], 2000)
        self.assertIsNone(surplus["known_cost_delta_kop"])

        # При недостаче сначала уменьшается неизвестный остаток; только остаток
        # корректировки снимается с известного пула по его текущей себестоимости.
        status, shortage = self.owner.json(
            "POST", f"/api/projects/{self.source_id}/materials/{self.material_id}/inventory-adjustments", {
                "counted_qty": "9", "reason": "Недостача при пересчёте",
                "request_id": "inventory-shortage-001",
            })
        self.assertEqual(status, 201, shortage)
        self.assertEqual(shortage["balance_before_milli"], 12000)
        self.assertEqual(shortage["balance_milli"], 9000)
        self.assertEqual(shortage["qty_delta_milli"], -3000)
        self.assertEqual(shortage["unknown_qty_delta_milli"], -2000)
        self.assertEqual(shortage["known_cost_delta_kop"], -10000)

        ledger_status, ledger = self.owner.json(
            "GET", f"/api/projects/{self.source_id}/materials/{self.material_id}/cost-ledger")
        self.assertEqual(ledger_status, 200, ledger)
        self.assertTrue(ledger["is_reconciled"])
        self.assertEqual(ledger["physical_balance_milli"], 9000)
        self.assertEqual(ledger["ledger_balance_milli"], 9000)
        self.assertEqual(ledger["known_qty_milli"], 9000)
        self.assertEqual(ledger["unknown_qty_milli"], 0)
        self.assertEqual(ledger["known_cost_kop"], 90000)
        self.assertEqual(ledger["known_average_price_kop"], 10000)

        with sqlite3.connect(self.db) as db:
            db.row_factory = sqlite3.Row
            events = db.execute(
                "SELECT event_type, qty_delta_milli, unknown_qty_delta_milli, cost_delta_kop "
                "FROM stock_cost_events WHERE source_type='stock_inventory_adjustment' "
                "ORDER BY id").fetchall()
            adjustments = db.execute(
                "SELECT COUNT(*) FROM stock_inventory_adjustments WHERE material_id=?",
                (self.material_id,)).fetchone()[0]
        self.assertEqual(
            [(x["event_type"], x["qty_delta_milli"], x["unknown_qty_delta_milli"], x["cost_delta_kop"])
             for x in events],
            [("inventory_adjustment", 2000, 2000, None),
             ("inventory_adjustment", -3000, -2000, -10000)])
        self.assertEqual(adjustments, 2)

        status, history = self.owner.json(
            "GET", f"/api/projects/{self.source_id}/materials/{self.material_id}/inventory-adjustments")
        self.assertEqual(status, 200, history)
        self.assertEqual(len(history["adjustments"]), 2)
        self.assertEqual(history["balance_milli"], 9000)

        duplicate_status, duplicate = self.owner.json(
            "POST", f"/api/projects/{self.source_id}/materials/{self.material_id}/inventory-adjustments", {
                "counted_qty": "9", "reason": "Недостача при пересчёте",
                "request_id": "inventory-shortage-001",
            })
        self.assertEqual(duplicate_status, 200, duplicate)
        self.assertTrue(duplicate["idempotent"])
        self.assertEqual(self.materials(self.source_id)[0]["balance_milli"], 9000)

    def test_inventory_adjustment_cannot_reduce_below_reserved_stock(self):
        status, reservation = self.owner.json(
            "POST", f"/api/projects/{self.source_id}/materials/{self.material_id}/reservations", {
                "qty": "8", "request_id": "inventory-reserve-001",
            })
        self.assertEqual(status, 201, reservation)
        status, response = self.owner.json(
            "POST", f"/api/projects/{self.source_id}/materials/{self.material_id}/inventory-adjustments", {
                "counted_qty": "7", "reason": "Проверка резерва",
                "request_id": "inventory-reserved-short-01",
            })
        self.assertEqual(status, 409, response)
        self.assertEqual(self.materials(self.source_id)[0]["balance_milli"], 10000)

    def test_issue_cost_is_frozen_and_partial_returns_restore_exact_original_cost(self):
        with sqlite3.connect(self.db) as db:
            db.row_factory = sqlite3.Row
            opening_receipt_event = db.execute(
                "SELECT qty_delta_milli, unknown_qty_delta_milli, cost_delta_kop "
                "FROM stock_cost_events WHERE material_id=? AND event_type='receipt' "
                "ORDER BY id LIMIT 1", (self.material_id,)).fetchone()
        self.assertEqual(tuple(opening_receipt_event), (10000, 0, 100000))
        issue_status, issue = self.owner.json(
            "POST", f"/api/projects/{self.source_id}/materials/{self.material_id}/moves", {
                "move_type": "out", "qty": "3", "issued_to_user_id": 1,
                "request_id": "cost-issue-frozen-0001",
            })
        self.assertEqual(issue_status, 201, issue)
        with sqlite3.connect(self.db) as db:
            db.row_factory = sqlite3.Row
            issue_row = db.execute(
                "SELECT cost_total_kop FROM stock_moves WHERE id=?", (issue["id"],)).fetchone()
        self.assertEqual(issue_row["cost_total_kop"], 30000)
        with sqlite3.connect(self.db) as db:
            db.row_factory = sqlite3.Row
            issue_event = db.execute(
                "SELECT * FROM stock_cost_events WHERE source_type='stock_move' "
                "AND source_id=? AND event_type='issue'", (issue["id"],)).fetchone()
        self.assertIsNotNone(issue_event)
        self.assertEqual((issue_event["qty_delta_milli"], issue_event["unknown_qty_delta_milli"],
                          issue_event["cost_delta_kop"]), (-3000, 0, -30000))

        # Поздняя закупка по другой цене не должна переписать снимок уже выданной партии.
        later_receipt_status, later_receipt = self.owner.json(
            "POST", f"/api/projects/{self.source_id}/materials/{self.material_id}/moves", {
                "move_type": "in", "qty": "10", "price": "200",
                "request_id": "cost-later-receipt-01",
            })
        self.assertEqual(later_receipt_status, 201, later_receipt)

        first_status, first = self.owner.json(
            "POST", f"/api/projects/{self.source_id}/materials/{self.material_id}/moves", {
                "move_type": "return", "qty": "1.333",
                "return_of_move_id": issue["id"],
                "request_id": "cost-return-part-0001",
            })
        self.assertEqual(first_status, 201, first)
        moves_status, moves = self.owner.json(
            "GET", f"/api/projects/{self.source_id}/materials/{self.material_id}/moves")
        self.assertEqual(moves_status, 200, moves)
        open_issue = next(row for row in moves["open_issues"]
                          if row["issue_move_id"] == issue["id"])
        self.assertEqual(open_issue["returned_cost_kop"], 13330)
        self.assertEqual(open_issue["outstanding_cost_kop"], 16670)
        second_status, second = self.owner.json(
            "POST", f"/api/projects/{self.source_id}/materials/{self.material_id}/moves", {
                "move_type": "return", "qty": "1.667",
                "return_of_move_id": issue["id"],
                "request_id": "cost-return-part-0002",
            })
        self.assertEqual(second_status, 201, second)
        with sqlite3.connect(self.db) as db:
            db.row_factory = sqlite3.Row
            returns = db.execute(
                "SELECT qty_milli, cost_total_kop FROM stock_moves "
                "WHERE return_of_move_id=? ORDER BY id", (issue["id"],)).fetchall()
        self.assertEqual([(r["qty_milli"], r["cost_total_kop"]) for r in returns],
                         [(1333, 13330), (1667, 16670)])
        self.assertEqual(sum(r["cost_total_kop"] for r in returns), issue_row["cost_total_kop"])
        with sqlite3.connect(self.db) as db:
            db.row_factory = sqlite3.Row
            return_events = db.execute(
                "SELECT qty_delta_milli, unknown_qty_delta_milli, cost_delta_kop, related_event_id "
                "FROM stock_cost_events WHERE event_type='return' AND source_type='stock_move' "
                "AND source_id IN (?,?) ORDER BY id", (first["id"], second["id"])).fetchall()
        self.assertEqual(
            [(x["qty_delta_milli"], x["unknown_qty_delta_milli"], x["cost_delta_kop"])
             for x in return_events], [(1333, 0, 13330), (1667, 0, 16670)])
        self.assertTrue(all(x["related_event_id"] == issue_event["id"] for x in return_events))
        moves_status, moves = self.owner.json(
            "GET", f"/api/projects/{self.source_id}/materials/{self.material_id}/moves")
        self.assertEqual(moves_status, 200, moves)
        self.assertFalse(any(row["issue_move_id"] == issue["id"] for row in moves["open_issues"]))

    def test_reserved_issue_freezes_cost_and_legacy_unknown_cost_stays_unknown(self):
        reserve_status, reservation = self.owner.json(
            "POST", f"/api/projects/{self.source_id}/materials/{self.material_id}/reservations", {
                "qty": "2", "request_id": "cost-reserve-00001",
                "comment": "Резерв под монтаж",
            })
        self.assertEqual(reserve_status, 201, reservation)
        consume_status, consumed = self.owner.json(
            "POST", f"/api/stock-reservations/{reservation['id']}/consume", {
                "qty": "2", "issued_to_user_id": 1,
                "request_id": "cost-reserve-out-0001",
            })
        self.assertEqual(consume_status, 201, consumed)
        with sqlite3.connect(self.db) as db:
            db.row_factory = sqlite3.Row
            reserved_issue = db.execute(
                "SELECT cost_total_kop FROM stock_moves WHERE id=?", (consumed["id"],)).fetchone()
        self.assertEqual(reserved_issue["cost_total_kop"], 20000)
        with sqlite3.connect(self.db) as db:
            db.row_factory = sqlite3.Row
            reserved_event = db.execute(
                "SELECT qty_delta_milli, unknown_qty_delta_milli, cost_delta_kop "
                "FROM stock_cost_events WHERE source_type='stock_move' AND source_id=? "
                "AND event_type='issue'", (consumed["id"],)).fetchone()
        self.assertEqual(tuple(reserved_event), (-2000, 0, -20000))

        # Emulate a genuinely pre-ledger issue: physical movement exists,
        # but there is deliberately no stock_cost_events source row.
        with sqlite3.connect(self.db) as db:
            cursor = db.execute(
                "INSERT INTO stock_moves (company_id, project_id, material_id, move_type, "
                "qty_milli, price_kop, comment, created_by, created_at, request_id, "
                "issued_to_user_id, cost_total_kop) VALUES (?,?,?,?,?,?,?,?,?,?,?,NULL)",
                (1, self.source_id, self.material_id, "out", 2000, 0,
                 "Старая выдача до стоимостного регистра", 1,
                 "2026-01-01T10:00:00+00:00", "cost-legacy-issue-01", 1))
            legacy_issue_id = cursor.lastrowid
            db.commit()
        legacy_issue = {"id": legacy_issue_id}
        return_status, returned = self.owner.json(
            "POST", f"/api/projects/{self.source_id}/materials/{self.material_id}/moves", {
                "move_type": "return", "qty": "1",
                "return_of_move_id": legacy_issue["id"],
                "request_id": "cost-legacy-return-01",
            })
        self.assertEqual(return_status, 201, returned)
        with sqlite3.connect(self.db) as db:
            db.row_factory = sqlite3.Row
            return_row = db.execute(
                "SELECT cost_total_kop FROM stock_moves WHERE id=?", (returned["id"],)).fetchone()
        self.assertIsNone(return_row["cost_total_kop"])
        moves_status, moves = self.owner.json(
            "GET", f"/api/projects/{self.source_id}/materials/{self.material_id}/moves")
        self.assertEqual(moves_status, 200, moves)
        legacy_open = next(row for row in moves["open_issues"]
                           if row["issue_move_id"] == legacy_issue["id"])
        self.assertIsNone(legacy_open["outstanding_cost_kop"])

    def test_unpriced_manual_receipt_is_unknown_and_consumed_before_known_stock(self):
        receipt_status, receipt = self.owner.json(
            "POST", f"/api/projects/{self.source_id}/materials/{self.material_id}/moves", {
                "move_type": "in", "qty": "2",
                "request_id": "unpriced-receipt-001",
            })
        self.assertEqual(receipt_status, 201, receipt)
        first_status, first = self.owner.json(
            "POST", f"/api/projects/{self.source_id}/materials/{self.material_id}/moves", {
                "move_type": "out", "qty": "2", "issued_to_user_id": 1,
                "request_id": "unknown-stock-issue-01",
            })
        self.assertEqual(first_status, 201, first)
        with sqlite3.connect(self.db) as db:
            db.row_factory = sqlite3.Row
            first_row = db.execute(
                "SELECT cost_total_kop FROM stock_moves WHERE id=?", (first["id"],)).fetchone()
            first_event = db.execute(
                "SELECT qty_delta_milli, unknown_qty_delta_milli, cost_delta_kop "
                "FROM stock_cost_events WHERE source_type='stock_move' AND source_id=?",
                (first["id"],)).fetchone()
        self.assertIsNone(first_row["cost_total_kop"])
        self.assertEqual(tuple(first_event), (-2000, -2000, 0))
        second_status, second = self.owner.json(
            "POST", f"/api/projects/{self.source_id}/materials/{self.material_id}/moves", {
                "move_type": "out", "qty": "1", "issued_to_user_id": 1,
                "request_id": "known-stock-issue-01",
            })
        self.assertEqual(second_status, 201, second)
        with sqlite3.connect(self.db) as db:
            second_row = db.execute(
                "SELECT cost_total_kop FROM stock_moves WHERE id=?", (second["id"],)).fetchone()
        self.assertEqual(second_row[0], 10000)

    def test_purchased_total_is_historical_and_not_current_stock_valuation(self):
        # purchased_kop — накопленная стоимость приходов, а не стоимость остатка.
        issue_status, issue = self.owner.json(
            "POST", f"/api/projects/{self.source_id}/materials/{self.material_id}/moves", {
                "move_type": "out", "qty": "4", "issued_to_user_id": 1,
                "request_id": "valuation-issue-0001",
            })
        self.assertEqual(issue_status, 201, issue)
        return_status, returned = self.owner.json(
            "POST", f"/api/projects/{self.source_id}/materials/{self.material_id}/moves", {
                "move_type": "return", "qty": "1",
                "return_of_move_id": issue["id"],
                "request_id": "valuation-return-01",
            })
        self.assertEqual(return_status, 201, returned)

        material = next(m for m in self.materials(self.source_id) if m["id"] == self.material_id)
        self.assertEqual(material["balance_milli"], 7000)
        self.assertEqual(material["purchased_kop"], 100000)
        self.assertEqual(material["transport_kop"], 0)

    def test_dispatch_is_idempotent_and_payload_conflict_is_rejected(self):
        first = self.dispatch("3")
        second = self.dispatch("3")
        self.assertEqual(first[0], 201, first)
        self.assertEqual(second[0], 200, second)
        self.assertTrue(second[1]["duplicate"])
        self.assertEqual(first[1]["id"], second[1]["id"])
        self.assertEqual(self.dispatch("2")[0], 409)

    def test_cannot_transfer_more_than_available_stock(self):
        status, result = self.dispatch("10.001")
        self.assertEqual(status, 400, result)
        source = next(m for m in self.materials(self.source_id) if m["id"] == self.material_id)
        self.assertEqual(source["balance_milli"], 10000)
        self.assertEqual(self.owner.json("GET", f"/api/projects/{self.destination_id}/materials")[1]["materials"], [])

    def test_in_transit_transfer_blocks_archiving_both_objects(self):
        status, transfer = self.dispatch("2")
        self.assertEqual(status, 201, transfer)
        for project_id in (self.source_id, self.destination_id):
            status, result = self.owner.json("POST", f"/api/projects/{project_id}/archive", {
                "reason": "Проверка перемещения",
            })
            self.assertEqual(status, 409, result)
            self.assertIn("in_transit_transfers", [x["code"] for x in result.get("blockers", [])])

    def test_audit_failure_rolls_back_transfer_and_destination_material_creation(self):
        conn = sqlite3.connect(self.db)
        try:
            conn.execute("""
                CREATE TRIGGER fail_stock_transfer_audit
                BEFORE INSERT ON audit_events
                WHEN NEW.action='stock_transfer_dispatched'
                BEGIN SELECT RAISE(ABORT, 'forced transfer audit failure'); END
            """)
            conn.commit()
        finally:
            conn.close()
        status, result = self.dispatch("4")
        self.assertEqual(status, 500, result)
        conn = sqlite3.connect(self.db)
        try:
            conn.execute("DROP TRIGGER fail_stock_transfer_audit")
            conn.commit()
        finally:
            conn.close()
        source = next(m for m in self.materials(self.source_id) if m["id"] == self.material_id)
        self.assertEqual(source["balance_milli"], 10000)
        self.assertEqual(self.owner.json("GET", f"/api/projects/{self.destination_id}/materials")[1]["materials"], [])
        self.assertEqual(self.owner.json("GET", f"/api/projects/{self.source_id}/stock-transfers")[1]["transfers"], [])

    def test_reservation_reduces_available_stock_and_blocks_issue_and_transfer(self):
        status, reservation = self.owner.json("POST",
            f"/api/projects/{self.source_id}/materials/{self.material_id}/reservations", {
                "qty": "6", "request_id": "reserve-stock-0001", "comment": "Для монтажной бригады",
            })
        self.assertEqual(status, 201, reservation)
        self.assertEqual(reservation["reserved_milli"], 6000)
        self.assertEqual(reservation["available_milli"], 4000)
        materials = self.materials(self.source_id)
        material = next(m for m in materials if m["id"] == self.material_id)
        self.assertEqual(material["reserved_milli"], 6000)
        self.assertEqual(material["available_milli"], 4000)
        issue = self.owner.json("POST",
            f"/api/projects/{self.source_id}/materials/{self.material_id}/moves", {
                "move_type": "out", "qty": "4.001", "issued_to_user_id": 1,
                "request_id": "issue-reserved-0001",
            })
        self.assertEqual(issue[0], 400, issue)
        transfer = self.dispatch("4.001", "transfer-reserved-0001")
        self.assertEqual(transfer[0], 400, transfer)
        release = self.owner.json("POST", f"/api/stock-reservations/{reservation['id']}/release")
        self.assertEqual(release[0], 200, release)
        self.assertEqual(release[1]["status"], "released")
        material = next(m for m in self.materials(self.source_id) if m["id"] == self.material_id)
        self.assertEqual(material["reserved_milli"], 0)
        self.assertEqual(material["available_milli"], 10000)
        transfer = self.dispatch("4.001", "transfer-released-0001")
        self.assertEqual(transfer[0], 201, transfer)

    def test_low_stock_signal_accounts_for_reserved_quantity(self):
        status, material = self.owner.json("POST", f"/api/projects/{self.source_id}/materials", {
            "name": "Арматура А500", "unit": "т", "min_qty": "6",
        })
        self.assertEqual(status, 201, material)
        mid = material["id"]
        receipt = self.owner.json("POST", f"/api/projects/{self.source_id}/materials/{mid}/moves", {
            "move_type": "in", "qty": "10", "price": "100",
            "request_id": "low-stock-receipt-01",
        })
        self.assertEqual(receipt[0], 201, receipt)
        before = next(m for m in self.materials(self.source_id) if m["id"] == mid)
        self.assertFalse(before["low_stock"])
        self.assertFalse(before["available_low_stock"])
        reserve = self.owner.json("POST",
            f"/api/projects/{self.source_id}/materials/{mid}/reservations", {
                "qty": "5", "request_id": "low-stock-reserve-01",
                "comment": "Зарезервировано под монтаж",
            })
        self.assertEqual(reserve[0], 201, reserve)
        after = next(m for m in self.materials(self.source_id) if m["id"] == mid)
        self.assertEqual(after["balance_milli"], 10000)
        self.assertEqual(after["reserved_milli"], 5000)
        self.assertEqual(after["available_milli"], 5000)
        self.assertFalse(after["low_stock"])
        self.assertTrue(after["available_low_stock"])

    def test_reservation_can_be_partially_consumed_idempotently(self):
        path = f"/api/projects/{self.source_id}/materials/{self.material_id}/reservations"
        status, reservation = self.owner.json("POST", path, {
            "qty": "6", "request_id": "reserve-consume-01",
            "comment": "Под задачу",
        })
        self.assertEqual(status, 201, reservation)
        consume_path = f"/api/stock-reservations/{reservation['id']}/consume"
        body = {"qty": "2", "issued_to_user_id": 1,
                "request_id": "consume-stock-0001", "comment": "Первая выдача"}
        first = self.owner.json("POST", consume_path, body)
        self.assertEqual(first[0], 201, first)
        self.assertEqual(first[1]["consumed_milli"], 2000)
        self.assertEqual(first[1]["remaining_milli"], 4000)
        duplicate = self.owner.json("POST", consume_path, body)
        self.assertEqual(duplicate[0], 200, duplicate)
        self.assertTrue(duplicate[1]["duplicate"])
        material = next(m for m in self.materials(self.source_id) if m["id"] == self.material_id)
        self.assertEqual(material["balance_milli"], 8000)
        self.assertEqual(material["reserved_milli"], 4000)
        self.assertEqual(material["available_milli"], 4000)
        too_much = self.owner.json("POST", consume_path, {
            "qty": "4.001", "issued_to_user_id": 1,
            "request_id": "consume-stock-0002",
        })
        self.assertEqual(too_much[0], 400, too_much)
        final = self.owner.json("POST", consume_path, {
            "qty": "4", "issued_to_user_id": 1,
            "request_id": "consume-stock-0003",
        })
        self.assertEqual(final[0], 201, final)
        self.assertEqual(final[1]["remaining_milli"], 0)
        self.assertEqual(final[1]["status"], "consumed")
        material = next(m for m in self.materials(self.source_id) if m["id"] == self.material_id)
        self.assertEqual(material["reserved_milli"], 0)
        self.assertEqual(material["balance_milli"], 4000)

    def test_reservation_is_idempotent_and_cannot_overreserve(self):
        path = f"/api/projects/{self.source_id}/materials/{self.material_id}/reservations"
        body = {"qty": "7", "request_id": "reserve-stock-0002", "comment": "Заказ"}
        first = self.owner.json("POST", path, body)
        second = self.owner.json("POST", path, body)
        self.assertEqual(first[0], 201, first)
        self.assertEqual(second[0], 200, second)
        self.assertTrue(second[1]["duplicate"])
        self.assertEqual(first[1]["id"], second[1]["id"])
        self.assertEqual(self.owner.json("POST", path, {
            "qty": "4", "request_id": "reserve-stock-0003",
        })[0], 400)
        conflict = self.owner.json("POST", path, {
            "qty": "6", "request_id": "reserve-stock-0002", "comment": "Другое назначение",
        })
        self.assertEqual(conflict[0], 409, conflict)
        self.assertEqual(self.foreman.json("POST", path, {
            "qty": "1", "request_id": "reserve-foreman-0001",
        })[0], 403)

    def test_active_reservation_blocks_archiving_until_released(self):
        status, reservation = self.owner.json("POST",
            f"/api/projects/{self.source_id}/materials/{self.material_id}/reservations", {
                "qty": "2", "request_id": "reserve-archive-0001",
            })
        self.assertEqual(status, 201, reservation)
        archived = self.owner.json("POST", f"/api/projects/{self.source_id}/archive", {
            "reason": "Проверка активного резерва",
        })
        self.assertEqual(archived[0], 409, archived)
        self.assertIn("active_stock_reservations",
                      [item["code"] for item in archived[1].get("blockers", [])])
        released = self.owner.json("POST", f"/api/stock-reservations/{reservation['id']}/release")
        self.assertEqual(released[0], 200, released)
        archived = self.owner.json("POST", f"/api/projects/{self.source_id}/archive", {
            "reason": "После освобождения резерва",
        })
        self.assertEqual(archived[0], 200, archived)

    def test_foreman_can_read_project_reservations_but_cannot_manage_them(self):
        status, reservation = self.owner.json("POST",
            f"/api/projects/{self.source_id}/materials/{self.material_id}/reservations", {
                "qty": "2", "request_id": "reserve-visible-0001", "comment": "Для бригады",
            })
        self.assertEqual(status, 201, reservation)
        assigned = self.owner.json("POST", f"/api/projects/{self.source_id}/members", {"user_id": 2})
        self.assertIn(assigned[0], (200, 201), assigned)
        status, result = self.foreman.json("GET",
            f"/api/projects/{self.source_id}/materials/{self.material_id}/reservations")
        self.assertEqual(status, 200, result)
        self.assertEqual(len(result["reservations"]), 1)
        self.assertEqual(result["reservations"][0]["id"], reservation["id"])
        self.assertEqual(result["reserved_milli"], 2000)
        self.assertEqual(self.foreman.json("POST",
            f"/api/stock-reservations/{reservation['id']}/release", {})[0], 403)

    def test_reservation_release_is_idempotent_and_company_scoped(self):
        status, reservation = self.owner.json("POST",
            f"/api/projects/{self.source_id}/materials/{self.material_id}/reservations", {
                "qty": "2", "request_id": "reserve-stock-0004",
            })
        self.assertEqual(status, 201, reservation)
        first = self.owner.json("POST", f"/api/stock-reservations/{reservation['id']}/release")
        second = self.owner.json("POST", f"/api/stock-reservations/{reservation['id']}/release")
        self.assertEqual(first[0], 200, first)
        self.assertEqual(second[0], 200, second)
        self.assertTrue(second[1]["idempotent"])

    def test_foreman_cannot_dispatch_or_receive_company_stock(self):
        body = {"destination_project_id": self.destination_id, "material_id": self.material_id,
                "qty": "1", "request_id": self.request_id}
        self.assertEqual(self.foreman.json("POST",
            f"/api/projects/{self.source_id}/stock-transfers", body)[0], 403)
        status, transfer = self.dispatch("1")
        self.assertEqual(status, 201, transfer)
        self.assertEqual(self.foreman.json("POST",
            f"/api/stock-transfers/{transfer['id']}/receive")[0], 403)


    def test_reservation_task_is_project_scoped_and_issue_history_survives_partial_release(self):
        item_status, item = self.owner.json("POST",
            f"/api/projects/{self.source_id}/estimate/manual", {
                "name": "Монтаж кабеля", "unit": "м", "qty": "10", "price": "1",
            })
        self.assertEqual(item_status, 201, item)
        task_status, task = self.owner.json("POST", f"/api/projects/{self.source_id}/tasks", {
            "estimate_item_id": item["id"], "assignee_id": 2,
            "due_date": "2030-01-01", "plan_qty": "5",
        })
        self.assertEqual(task_status, 200, task)

        foreign_item_status, foreign_item = self.owner.json("POST",
            f"/api/projects/{self.destination_id}/estimate/manual", {
                "name": "Чужая задача", "unit": "м", "qty": "10", "price": "1",
            })
        self.assertEqual(foreign_item_status, 201, foreign_item)
        foreign_task_status, foreign_task = self.owner.json("POST",
            f"/api/projects/{self.destination_id}/tasks", {
                "estimate_item_id": foreign_item["id"], "assignee_id": 2,
                "due_date": "2030-01-01", "plan_qty": "5",
            })
        self.assertEqual(foreign_task_status, 200, foreign_task)

        reservation_path = f"/api/projects/{self.source_id}/materials/{self.material_id}/reservations"
        invalid = self.owner.json("POST", reservation_path, {
            "qty": "6", "task_id": foreign_task["id"],
            "request_id": "reserve-foreign-task-01",
        })
        self.assertEqual(invalid[0], 400, invalid)

        status, reservation = self.owner.json("POST", reservation_path, {
            "qty": "6", "task_id": task["id"],
            "request_id": "reserve-linked-task-01", "comment": "На монтаж кабеля",
        })
        self.assertEqual(status, 201, reservation)
        listed_status, listed = self.owner.json("GET",
            f"/api/projects/{self.source_id}/materials/{self.material_id}/reservations")
        self.assertEqual(listed_status, 200, listed)
        saved = next(row for row in listed["reservations"] if row["id"] == reservation["id"])
        self.assertEqual(saved["task_id"], task["id"])
        self.assertEqual(saved["issues"], [])

        consume_path = f"/api/stock-reservations/{reservation['id']}/consume"
        body = {
            "qty": "2", "issued_to_user_id": 2,
            "request_id": "consume-linked-task-01", "comment": "Первая частичная выдача",
        }
        consumed_status, consumed = self.owner.json("POST", consume_path, body)
        self.assertEqual(consumed_status, 201, consumed)
        self.assertEqual(consumed["remaining_milli"], 4000)
        conflict = self.owner.json("POST", consume_path, {**body, "qty": "1"})
        self.assertEqual(conflict[0], 409, conflict)

        released_status, released = self.owner.json("POST",
            f"/api/stock-reservations/{reservation['id']}/release", {})
        self.assertEqual(released_status, 200, released)
        self.assertEqual(released["close_reason"], "released")
        self.assertEqual(released["consumed_milli"], 2000)
        self.assertEqual(released["released_milli"], 4000)
        self.assertEqual(released["available_milli"], 8000)

        listed_status, listed = self.owner.json("GET",
            f"/api/projects/{self.source_id}/materials/{self.material_id}/reservations")
        self.assertEqual(listed_status, 200, listed)
        saved = next(row for row in listed["reservations"] if row["id"] == reservation["id"])
        self.assertEqual(saved["status"], "released")
        self.assertEqual(saved["consumed_milli"], 2000)
        self.assertEqual(saved["close_reason"], "released")
        self.assertEqual(len(saved["issues"]), 1)
        self.assertEqual(saved["issues"][0]["qty_milli"], 2000)
        self.assertEqual(saved["issues"][0]["issued_to_user_name"], "Иван Петров")



    def test_return_is_limited_to_the_selected_issue_and_is_idempotent(self):
        path = f"/api/projects/{self.source_id}/materials/{self.material_id}/moves"
        first_status, first_issue = self.owner.json("POST", path, {
            "move_type": "out", "qty": "4", "issued_to_user_id": 2,
            "request_id": "issue-return-first-01", "comment": "Первая выдача",
        })
        second_status, second_issue = self.owner.json("POST", path, {
            "move_type": "out", "qty": "3", "issued_to_user_id": 2,
            "request_id": "issue-return-second-01", "comment": "Вторая выдача",
        })
        self.assertEqual(first_status, 201, first_issue)
        self.assertEqual(second_status, 201, second_issue)

        body = {
            "move_type": "return", "qty": "3",
            "return_of_move_id": first_issue["id"],
            "request_id": "return-first-issue-01", "comment": "Часть первой выдачи",
        }
        returned_status, returned = self.owner.json("POST", path, body)
        self.assertEqual(returned_status, 201, returned)
        self.assertEqual(returned["return_of_move_id"], first_issue["id"])
        duplicate_status, duplicate = self.owner.json("POST", path, body)
        self.assertEqual(duplicate_status, 200, duplicate)
        self.assertTrue(duplicate["idempotent"])

        conflict = self.owner.json("POST", path, {
            **body, "return_of_move_id": second_issue["id"],
        })
        self.assertEqual(conflict[0], 409, conflict)
        over_return = self.owner.json("POST", path, {
            "move_type": "return", "qty": "2",
            "return_of_move_id": first_issue["id"],
            "request_id": "return-first-over-01",
        })
        self.assertEqual(over_return[0], 400, over_return)

        status, movements = self.owner.json(
            "GET", f"/api/projects/{self.source_id}/materials/{self.material_id}/moves")
        self.assertEqual(status, 200, movements)
        by_issue = {row["issue_move_id"]: row for row in movements["open_issues"]}
        self.assertEqual(by_issue[first_issue["id"]]["outstanding_milli"], 1000)
        self.assertEqual(by_issue[first_issue["id"]]["returned_milli"], 3000)
        self.assertEqual(by_issue[second_issue["id"]]["outstanding_milli"], 3000)
        returned_move = next(row for row in movements["moves"] if row["id"] == returned["id"])
        self.assertEqual(returned_move["return_of_move_id"], first_issue["id"])

    def test_legacy_aggregate_return_is_allocated_fifo_and_foreman_cannot_return_other_issue(self):
        path = f"/api/projects/{self.source_id}/materials/{self.material_id}/moves"
        first_status, first_issue = self.owner.json("POST", path, {
            "move_type": "out", "qty": "2", "issued_to_user_id": 2,
            "request_id": "legacy-fifo-issue-01",
        })
        second_status, second_issue = self.owner.json("POST", path, {
            "move_type": "out", "qty": "3", "issued_to_user_id": 2,
            "request_id": "legacy-fifo-issue-02",
        })
        self.assertEqual(first_status, 201, first_issue)
        self.assertEqual(second_status, 201, second_issue)
        legacy_status, legacy_return = self.owner.json("POST", path, {
            "move_type": "return", "qty": "4", "issued_to_user_id": 2,
            "request_id": "legacy-fifo-return-01",
        })
        self.assertEqual(legacy_status, 201, legacy_return)
        status, movements = self.owner.json(
            "GET", f"/api/projects/{self.source_id}/materials/{self.material_id}/moves")
        self.assertEqual(status, 200, movements)
        self.assertEqual(
            [(row["issue_move_id"], row["outstanding_milli"]) for row in movements["open_issues"]],
            [(second_issue["id"], 1000)],
        )

        assigned = self.owner.json("POST", f"/api/projects/{self.source_id}/members", {"user_id": 2})
        self.assertIn(assigned[0], (200, 201), assigned)
        owner_issue_status, owner_issue = self.owner.json("POST", path, {
            "move_type": "out", "qty": "1", "issued_to_user_id": 1,
            "request_id": "foreman-return-guard-01",
        })
        self.assertEqual(owner_issue_status, 201, owner_issue)
        forbidden = self.foreman.json("POST", path, {
            "move_type": "return", "qty": "1",
            "return_of_move_id": owner_issue["id"],
            "request_id": "foreman-return-other-01",
        })
        self.assertEqual(forbidden[0], 403, forbidden)

        foreign_material_status, foreign_material = self.owner.json(
            "POST", f"/api/projects/{self.destination_id}/materials", {
                "name": "Чужой материал", "unit": "шт",
            })
        self.assertEqual(foreign_material_status, 201, foreign_material)
        foreign_receipt = self.owner.json("POST",
            f"/api/projects/{self.destination_id}/materials/{foreign_material['id']}/moves", {
                "move_type": "in", "qty": "2", "request_id": "foreign-return-stock-01",
            })
        self.assertEqual(foreign_receipt[0], 201, foreign_receipt)
        foreign_issue_status, foreign_issue = self.owner.json("POST",
            f"/api/projects/{self.destination_id}/materials/{foreign_material['id']}/moves", {
                "move_type": "out", "qty": "1", "issued_to_user_id": 2,
                "request_id": "foreign-return-issue-01",
            })
        self.assertEqual(foreign_issue_status, 201, foreign_issue)
        foreign_return = self.owner.json("POST", path, {
            "move_type": "return", "qty": "1",
            "return_of_move_id": foreign_issue["id"],
            "request_id": "foreign-return-guard-01",
        })
        self.assertEqual(foreign_return[0], 404, foreign_return)


    def test_transfer_uses_weighted_landed_price_and_rounds_fractional_quantity_once(self):
        # Вторая партия меняет средневзвешенную цену с 100 до 150 за единицу.
        status, receipt = self.owner.json(
            "POST", f"/api/projects/{self.source_id}/materials/{self.material_id}/moves", {
                "move_type": "in", "qty": "10", "price": "200",
                "request_id": "weighted-price-receipt-01",
                "comment": "Вторая партия по иной закупочной цене",
            })
        self.assertEqual(status, 201, receipt)

        status, transfer = self.dispatch("1.333", "weighted-price-transfer-01")
        self.assertEqual(status, 201, transfer)
        self.assertEqual(transfer["unit_cost_kop"], 15000)
        # 1,333 × 150,00 = 199,95; денежный итог рассчитывается целыми копейками.
        self.assertEqual(transfer["total_cost_kop"], 19995)

        source = next(m for m in self.materials(self.source_id) if m["id"] == self.material_id)
        self.assertEqual(source["balance_milli"], 18667)
        self.assertEqual(source["transferred_out_kop"], 19995)

        received_status, received = self.owner.json(
            "POST", f"/api/stock-transfers/{transfer['id']}/receive")
        self.assertEqual(received_status, 200, received)
        destination = next(
            m for m in self.materials(self.destination_id) if m["name"] == "Цемент М500")
        self.assertEqual(destination["balance_milli"], 1333)
        self.assertEqual(destination["transferred_in_kop"], 19995)
        self.assertEqual(destination["purchased_kop"], 0)

        # Получатель может стать отправителем: исходная полная себестоимость
        # должна сохраниться и при следующем перемещении.
        status, third_project = self.owner.json("POST", "/api/projects", {
            "name": "Третий объект для цепочки перемещений",
        })
        self.assertIn(status, (200, 201), third_project)
        status, chained = self.owner.json(
            "POST", f"/api/projects/{self.destination_id}/stock-transfers", {
                "destination_project_id": third_project["id"],
                "material_id": destination["id"], "qty": "0.333",
                "request_id": "weighted-chain-transfer-01",
                "comment": "Проверка сохранения себестоимости в цепочке",
            })
        self.assertEqual(status, 201, chained)
        self.assertEqual(chained["unit_cost_kop"], 15000)
        self.assertEqual(chained["total_cost_kop"], 4995)
        status, chained_receipt = self.owner.json(
            "POST", "/api/stock-transfers/" + str(chained["id"]) + "/receive")
        self.assertEqual(status, 200, chained_receipt)
        third_material = next(
            row for row in self.materials(third_project["id"])
            if row["name"] == "Цемент М500")
        self.assertEqual(third_material["balance_milli"], 333)
        self.assertEqual(third_material["transferred_in_kop"], 4995)
        self.assertEqual(third_material["purchased_kop"], 0)




    def test_dispatch_retry_after_successful_transfer_and_archive_is_idempotent(self):
        status, transfer = self.dispatch("4")
        self.assertEqual(status, 201, transfer)
        received_status, received = self.owner.json(
            "POST", f"/api/stock-transfers/{transfer['id']}/receive")
        self.assertEqual(received_status, 200, received)
        self.assertEqual(received["status"], "received")

        source_archive = self.owner.json(
            "POST", f"/api/projects/{self.source_id}/archive",
            {"reason": "Архивация после завершённого перемещения"})
        self.assertEqual(source_archive[0], 200, source_archive)
        destination_archive = self.owner.json(
            "POST", f"/api/projects/{self.destination_id}/archive",
            {"reason": "Архивация после завершённого перемещения"})
        self.assertEqual(destination_archive[0], 200, destination_archive)

        # Клиент мог потерять ответ исходной отправки и повторить запрос уже
        # после получения груза и последующей архивации обоих объектов.
        retry_status, retry = self.dispatch("4")
        self.assertEqual(retry_status, 200, retry)
        self.assertTrue(retry["duplicate"])
        self.assertEqual(retry["id"], transfer["id"])
        self.assertEqual(retry["status"], "received")
        with sqlite3.connect(self.db) as db:
            self.assertEqual(db.execute(
                "SELECT COUNT(*) FROM stock_transfers WHERE request_id=?",
                (self.request_id,)).fetchone()[0], 1)
            self.assertEqual(db.execute(
                "SELECT COUNT(*) FROM stock_cost_events WHERE source_type='stock_transfer' "
                "AND source_id=?", (transfer["id"],)).fetchone()[0], 2)


    def test_transfer_cannot_consume_reserved_stock_but_can_use_free_balance(self):
        reservation_status, reservation = self.owner.json(
            "POST",
            f"/api/projects/{self.source_id}/materials/{self.material_id}/reservations",
            {"qty": "8", "request_id": "transfer-reserve-guard-01",
             "comment": "Резерв под запланированные работы"},
        )
        self.assertEqual(reservation_status, 201, reservation)

        # В fixture уже могут существовать стоимостные события. Проверяем,
        # что отклонённая операция не добавляет новых событий.
        with sqlite3.connect(self.db) as db:
            cost_events_before = db.execute(
                "SELECT COUNT(*) FROM stock_cost_events WHERE source_type='stock_transfer'"
            ).fetchone()[0]

        # Из 10 единиц только 2 свободны: попытка переместить 3 не должна
        # затронуть ни физический остаток, ни резерв, ни регистры стоимости.
        blocked_status, blocked = self.dispatch("3", "transfer-reserve-block-01")
        self.assertEqual(blocked_status, 400, blocked)
        self.assertIn("свободного остатка", blocked.get("error", "").lower())

        source = next(row for row in self.materials(self.source_id)
                      if row["id"] == self.material_id)
        self.assertEqual(source["balance_milli"], 10000)
        self.assertEqual(source["reserved_milli"], 8000)
        self.assertEqual(source["available_milli"], 2000)
        self.assertEqual(self.materials(self.destination_id), [])

        with sqlite3.connect(self.db) as db:
            self.assertEqual(db.execute(
                "SELECT COUNT(*) FROM stock_transfers WHERE request_id=?",
                ("transfer-reserve-block-01",)).fetchone()[0], 0)
            self.assertEqual(db.execute(
                "SELECT COUNT(*) FROM stock_cost_events WHERE source_type='stock_transfer'"
            ).fetchone()[0], cost_events_before)

        # Перемещение ровно свободного остатка допустимо; резерв остаётся
        # обеспеченным и не превращается в отрицательный доступный остаток.
        allowed_status, allowed = self.dispatch("2", "transfer-reserve-allow-01")
        self.assertEqual(allowed_status, 201, allowed)
        source = next(row for row in self.materials(self.source_id)
                      if row["id"] == self.material_id)
        self.assertEqual(source["balance_milli"], 8000)
        self.assertEqual(source["reserved_milli"], 8000)
        self.assertEqual(source["available_milli"], 0)

        received_status, received = self.owner.json(
            "POST", f"/api/stock-transfers/{allowed['id']}/receive")
        self.assertEqual(received_status, 200, received)
        destination = next(row for row in self.materials(self.destination_id)
                           if row["name"] == "Цемент М500")
        self.assertEqual(destination["balance_milli"], 2000)



    def test_concurrent_issues_and_returns_cannot_overdraw_stock_or_issue(self):
        moves_path = f"/api/projects/{self.source_id}/materials/{self.material_id}/moves"

        def parallel_posts(requests):
            barrier = threading.Barrier(len(requests))
            def send(body):
                client = Client(self.base)
                client.cookie = self.owner.cookie
                barrier.wait(timeout=10)
                return client.json("POST", moves_path, body)
            with concurrent.futures.ThreadPoolExecutor(max_workers=len(requests)) as pool:
                futures = [pool.submit(send, body) for body in requests]
                return [future.result(timeout=30) for future in futures]

        # Two simultaneous issues of 7 against a balance of 10:
        # only one may commit, regardless of request arrival order.
        issue_results = parallel_posts([
            {"move_type": "out", "qty": "7", "issued_to_user_id": 1,
             "request_id": "concurrent-issue-a01"},
            {"move_type": "out", "qty": "7", "issued_to_user_id": 1,
             "request_id": "concurrent-issue-b01"},
        ])
        self.assertEqual(sorted(status for status, _ in issue_results), [201, 400])
        issue = next(body for status, body in issue_results if status == 201)
        material = next(m for m in self.materials(self.source_id) if m["id"] == self.material_id)
        self.assertEqual(material["balance_milli"], 3000)

        # The committed issue is 7. Two simultaneous returns of 5 must not
        # both pass the outstanding-quantity check.
        return_results = parallel_posts([
            {"move_type": "return", "qty": "5", "return_of_move_id": issue["id"],
             "request_id": "concurrent-return-a01"},
            {"move_type": "return", "qty": "5", "return_of_move_id": issue["id"],
             "request_id": "concurrent-return-b01"},
        ])
        self.assertEqual(sorted(status for status, _ in return_results), [201, 400])
        material = next(m for m in self.materials(self.source_id) if m["id"] == self.material_id)
        self.assertEqual(material["balance_milli"], 8000)

        with sqlite3.connect(self.db) as db:
            issue_qty = db.execute(
                "SELECT COALESCE(SUM(qty_milli),0) FROM stock_moves "
                "WHERE material_id=? AND move_type='out'", (self.material_id,)).fetchone()[0]
            return_qty = db.execute(
                "SELECT COALESCE(SUM(qty_milli),0) FROM stock_moves "
                "WHERE return_of_move_id=?", (issue["id"],)).fetchone()[0]
            return_events = db.execute(
                "SELECT COUNT(*) FROM stock_cost_events WHERE event_type='return' "
                "AND source_type='stock_move' AND source_id IN "
                "(SELECT id FROM stock_moves WHERE return_of_move_id=?)",
                (issue["id"],)).fetchone()[0]
        self.assertEqual(issue_qty, 7000)
        self.assertEqual(return_qty, 5000)
        self.assertEqual(return_events, 1)

    def test_return_retry_is_idempotent_and_overreturn_is_rejected(self):
        issue_status, issue = self.owner.json(
            "POST", f"/api/projects/{self.source_id}/materials/{self.material_id}/moves", {
                "move_type": "out", "qty": "4", "issued_to_user_id": 1,
                "request_id": "return-issue-idem-01",
            })
        self.assertEqual(issue_status, 201, issue)

        path = f"/api/projects/{self.source_id}/materials/{self.material_id}/moves"
        body = {
            "move_type": "return", "qty": "1.5",
            "return_of_move_id": issue["id"],
            "request_id": "return-idempotent-01",
        }
        first_status, first = self.owner.json("POST", path, body)
        self.assertEqual(first_status, 201, first)
        self.assertEqual(first["balance_milli"], 7500)

        retry_status, retry = self.owner.json("POST", path, body)
        self.assertEqual(retry_status, 200, retry)
        self.assertTrue(retry["idempotent"])
        self.assertEqual(retry["id"], first["id"])
        self.assertEqual(retry["balance_milli"], 7500)

        changed_payload = {**body, "qty": "2"}
        conflict_status, conflict = self.owner.json("POST", path, changed_payload)
        self.assertEqual(conflict_status, 409, conflict)

        excess_status, excess = self.owner.json("POST", path, {
            "move_type": "return", "qty": "2.501",
            "return_of_move_id": issue["id"],
            "request_id": "return-over-limit-01",
        })
        self.assertEqual(excess_status, 400, excess)
        self.assertIn("конкретной выдачи", excess.get("error", "").lower())

        final_status, final = self.owner.json("POST", path, {
            "move_type": "return", "qty": "2.5",
            "return_of_move_id": issue["id"],
            "request_id": "return-final-part-01",
        })
        self.assertEqual(final_status, 201, final)
        self.assertEqual(final["balance_milli"], 10000)

        with sqlite3.connect(self.db) as db:
            returns = db.execute(
                "SELECT id, qty_milli, cost_total_kop FROM stock_moves "
                "WHERE return_of_move_id=? ORDER BY id", (issue["id"],)).fetchall()
            return_events = db.execute(
                "SELECT qty_delta_milli, cost_delta_kop FROM stock_cost_events "
                "WHERE event_type='return' AND source_type='stock_move' "
                "AND source_id IN (?,?) ORDER BY id",
                (first["id"], final["id"])).fetchall()
        self.assertEqual(len(returns), 2)
        self.assertEqual(sum(row[1] for row in returns), 4000)
        self.assertEqual(len(return_events), 2)
        self.assertEqual(sum(row[0] for row in return_events), 4000)
        self.assertEqual(sum(row[1] for row in return_events), 40000)



    def test_concurrent_reservation_and_issue_cannot_both_consume_free_stock(self):
        moves_path = f"/api/projects/{self.source_id}/materials/{self.material_id}/moves"
        reservation_path = (
            f"/api/projects/{self.source_id}/materials/{self.material_id}/reservations"
        )
        barrier = threading.Barrier(2)

        def reserve():
            client = Client(self.base)
            client.cookie = self.owner.cookie
            barrier.wait(timeout=10)
            return client.json("POST", reservation_path, {
                "qty": "8", "request_id": "concurrent-reserve-a01",
                "comment": "Резерв под запланированные работы",
            })

        def issue():
            client = Client(self.base)
            client.cookie = self.owner.cookie
            barrier.wait(timeout=10)
            return client.json("POST", moves_path, {
                "move_type": "out", "qty": "7", "issued_to_user_id": 1,
                "request_id": "concurrent-issue-rsv01",
            })

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            reserve_future = pool.submit(reserve)
            issue_future = pool.submit(issue)
            reserve_result = reserve_future.result(timeout=30)
            issue_result = issue_future.result(timeout=30)

        self.assertEqual(sorted([reserve_result[0], issue_result[0]]), [201, 400])
        material = next(
            row for row in self.materials(self.source_id)
            if row["id"] == self.material_id
        )
        with sqlite3.connect(self.db) as db:
            reservation_count = db.execute(
                "SELECT COUNT(*) FROM stock_reservations WHERE material_id=?",
                (self.material_id,),
            ).fetchone()[0]
            issue_count = db.execute(
                "SELECT COUNT(*) FROM stock_moves WHERE material_id=? AND move_type='out'",
                (self.material_id,),
            ).fetchone()[0]
            issue_event_count = db.execute(
                "SELECT COUNT(*) FROM stock_cost_events "
                "WHERE material_id=? AND event_type='issue'",
                (self.material_id,),
            ).fetchone()[0]

        if reserve_result[0] == 201:
            self.assertEqual(reservation_count, 1)
            self.assertEqual(issue_count, 0)
            self.assertEqual(issue_event_count, 0)
            self.assertEqual(material["balance_milli"], 10000)
            self.assertEqual(material["reserved_milli"], 8000)
            self.assertEqual(material["available_milli"], 2000)
        else:
            self.assertEqual(reservation_count, 0)
            self.assertEqual(issue_count, 1)
            self.assertEqual(issue_event_count, 1)
            self.assertEqual(material["balance_milli"], 3000)
            self.assertEqual(material["reserved_milli"], 0)
            self.assertEqual(material["available_milli"], 3000)


    def test_concurrent_reservation_and_transfer_cannot_both_consume_free_stock(self):
        reservation_path = (
            f"/api/projects/{self.source_id}/materials/{self.material_id}/reservations"
        )
        barrier = threading.Barrier(2)

        def reserve():
            client = Client(self.base)
            client.cookie = self.owner.cookie
            barrier.wait(timeout=10)
            return client.json("POST", reservation_path, {
                "qty": "8", "request_id": "concurrent-reserve-transfer-01",
                "comment": "Резерв под запланированные работы",
            })

        def transfer():
            client = Client(self.base)
            client.cookie = self.owner.cookie
            barrier.wait(timeout=10)
            return client.json("POST", f"/api/projects/{self.source_id}/stock-transfers", {
                "destination_project_id": self.destination_id,
                "material_id": self.material_id, "qty": "7",
                "request_id": "concurrent-transfer-reserve-01",
                "comment": "Проверка конкуренции с резервом",
            })

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            reserve_future = pool.submit(reserve)
            transfer_future = pool.submit(transfer)
            reserve_result = reserve_future.result(timeout=30)
            transfer_result = transfer_future.result(timeout=30)

        self.assertEqual(sorted([reserve_result[0], transfer_result[0]]), [201, 400])
        source = next(
            row for row in self.materials(self.source_id)
            if row["id"] == self.material_id
        )
        with sqlite3.connect(self.db) as db:
            reservation_count = db.execute(
                "SELECT COUNT(*) FROM stock_reservations WHERE material_id=? AND status='active'",
                (self.material_id,),
            ).fetchone()[0]
            transfer_count = db.execute(
                "SELECT COUNT(*) FROM stock_transfers WHERE source_material_id=?",
                (self.material_id,),
            ).fetchone()[0]
            transfer_event_count = db.execute(
                "SELECT COUNT(*) FROM stock_cost_events "
                "WHERE material_id=? AND event_type='transfer_out'",
                (self.material_id,),
            ).fetchone()[0]

        if reserve_result[0] == 201:
            self.assertEqual(reservation_count, 1)
            self.assertEqual(transfer_count, 0)
            self.assertEqual(transfer_event_count, 0)
            self.assertEqual(source["balance_milli"], 10000)
            self.assertEqual(source["reserved_milli"], 8000)
            self.assertEqual(source["available_milli"], 2000)
        else:
            self.assertEqual(reservation_count, 0)
            self.assertEqual(transfer_count, 1)
            self.assertEqual(transfer_event_count, 1)
            self.assertEqual(source["balance_milli"], 3000)
            self.assertEqual(source["reserved_milli"], 0)
            self.assertEqual(source["available_milli"], 3000)


if __name__ == "__main__":
    unittest.main()
