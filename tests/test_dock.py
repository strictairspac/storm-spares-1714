"""码头领料单留货台账的业务规则、并发与性能验收测试。

对应题面四段要求：
1. 同号同量重登幂等、新单同量仍留货（17→16，而非错误的 12）；
2. 双联签数冲突时的裁决与留货结果交代（按车队联留 2，余量 2）；
3. 8 岗 × 24 次 = 192 次查货 p95 ≤ 120ms；
4. 丢回执原单重试只生效一次；新单并发登记后账实相符、不超卖。
"""

import json
import math
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from pathlib import Path
from threading import Barrier, Lock, Thread

from app.access import Actor
from app.dock import (
    DockLedger,
    InsufficientStock,
    normalize_copies,
    percentile_ms,
    resolve_decision,
)
from app.errors import Conflict
from app.http_api import create_server

ROOT = Path(__file__).resolve().parents[1]

VIEW_TOKEN = "dock-fixture-viewer-token-0001"
EDIT_TOKEN = "dock-fixture-editor-token-0002"


class CopyDecisionTests(unittest.TestCase):
    def test_story_conflict_governed_by_fleet_copy_matching_declared(self):
        decision = resolve_decision(2, {"warehouse": 4, "fleet": 2})
        self.assertEqual(decision.reserved_quantity, 2)
        self.assertEqual(decision.basis_copy, "fleet")
        self.assertEqual(decision.basis_label, "车队联")
        self.assertEqual(decision.rule, "copy_matches_declared")
        self.assertFalse(decision.conflict)
        self.assertIn("车队联", decision.reason)

    def test_chinese_copy_labels_and_list_form_equivalent(self):
        via_dict = resolve_decision(2, {"仓库联": 4, "车队联": 2})
        via_list = resolve_decision(
            2, [{"copy": "仓库联", "signed": 4}, {"copy": "车队联", "signed": 2}]
        )
        self.assertEqual(via_dict.basis_copy, "fleet")
        self.assertEqual(via_list.basis_copy, "fleet")
        self.assertEqual(via_list.reserved_quantity, 2)
        self.assertEqual(normalize_copies({"仓库联": 4, "车队联": 2}),
                         {"warehouse": 4, "fleet": 2})

    def test_no_copies_uses_declared_quantity(self):
        decision = resolve_decision(3, None)
        self.assertEqual(decision.reserved_quantity, 3)
        self.assertEqual(decision.basis_copy, "order")
        self.assertEqual(decision.basis_label, "领料单")

    def test_unanimous_copies(self):
        decision = resolve_decision(3, {"warehouse": 3, "fleet": 3})
        self.assertEqual(decision.reserved_quantity, 3)
        self.assertEqual(decision.rule, "copies_agree")
        self.assertFalse(decision.conflict)

    def test_neither_copy_matches_header_uses_conservative_min(self):
        decision = resolve_decision(5, {"warehouse": 9, "fleet": 7})
        self.assertEqual(decision.reserved_quantity, 7)
        self.assertEqual(decision.basis_copy, "fleet")
        self.assertEqual(decision.rule, "conservative_min_conflict")
        self.assertTrue(decision.conflict)

    def test_boolean_and_non_positive_quantities_rejected(self):
        with self.assertRaises(Exception):
            resolve_decision(True, None)  # type: ignore[arg-type]
        with self.assertRaises(Exception):
            normalize_copies({"车队联": 0})
        with self.assertRaises(Exception):
            normalize_copies({"车队联": -2})


class DockStoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="dock-tests-")
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "dock.sqlite3"
        self.ledger = DockLedger(self.db)

    # -- 第一段：17 块与四个接班岗的重登 ------------------------------------

    def test_same_order_same_quantity_reregister_never_reoccupies(self):
        self.ledger.seed_lot("WB-17", 17, "窗板批")
        first = self.ledger.register({
            "order_no": "LY-PAPER", "lot_id": "WB-17", "quantity": 1, "actor": "仓管",
        })
        self.assertFalse(first["replayed"])
        self.assertEqual(first["reserved_quantity"], 1)
        self.assertEqual(first["available"], 16)

        # 四个接班岗各拿同一张纸上的单号、按同量重登。
        for station in ("甲岗", "乙岗", "丙岗", "丁岗"):
            replay = self.ledger.register({
                "order_no": "LY-PAPER", "lot_id": "WB-17", "quantity": 1, "actor": station,
            })
            self.assertTrue(replay["replayed"])
            self.assertEqual(replay["reserved_quantity"], 1)
            self.assertEqual(replay["available"], 16)

        queried = self.ledger.query("WB-17")
        self.assertEqual(queried["on_hand"], 17)
        self.assertEqual(queried["reserved"], 1)
        self.assertEqual(queried["available"], 16)  # 错误的累计重登会得到 12

        reconciliation = self.ledger.reconcile("WB-17")
        self.assertTrue(reconciliation["matched"])
        self.assertEqual(reconciliation["orders_reserved_sum"], 1)
        self.assertEqual(
            {item["order_no"]: item["reserved_quantity"] for item in reconciliation["orders"]},
            {"LY-PAPER": 1},
        )

        # 另开新单，即使件数同样是 1，也要为新单留货。
        new_order = self.ledger.register({
            "order_no": "LY-NEW", "lot_id": "WB-17", "quantity": 1, "actor": "新单岗",
        })
        self.assertFalse(new_order["replayed"])
        self.assertEqual(new_order["reserved_quantity"], 1)
        self.assertEqual(self.ledger.query("WB-17")["available"], 15)
        final = self.ledger.reconcile("WB-17")
        self.assertTrue(final["matched"])
        self.assertEqual(final["orders_reserved_sum"], 2)
        self.assertEqual(
            {item["order_no"]: item["reserved_quantity"] for item in final["orders"]},
            {"LY-PAPER": 1, "LY-NEW": 1},
        )

    def test_reregister_from_another_ledger_instance_is_still_idempotent(self):
        self.ledger.seed_lot("WB-17", 17)
        payload = {"order_no": "LY-CROSS", "lot_id": "WB-17", "quantity": 1}
        self.ledger.register(payload)
        other_post = DockLedger(self.db)  # 模拟另一个岗位进程/连接
        replay = other_post.register({**payload, "actor": "接班岗"})
        self.assertTrue(replay["replayed"])
        self.assertEqual(other_post.query("WB-17")["available"], 16)

    def test_same_order_number_with_different_quantity_conflicts(self):
        self.ledger.seed_lot("WB-17", 17)
        self.ledger.register({"order_no": "LY-X", "lot_id": "WB-17", "quantity": 1})
        with self.assertRaises(Conflict):
            self.ledger.register({"order_no": "LY-X", "lot_id": "WB-17", "quantity": 2})
        # 冲突调用不得改变库存与台账。
        self.assertEqual(self.ledger.query("WB-17")["available"], 16)
        self.assertEqual(self.ledger.get_order("LY-X")["reserved_quantity"], 1)

    # -- 第二段：末班双联裁决与留货结果 ------------------------------------

    def test_dual_copy_reservation_result_states_basis_and_balance(self):
        self.ledger.seed_lot("WB-END", 4, "末班窗板")
        result = self.ledger.register({
            "order_no": "LY-LAST", "lot_id": "WB-END", "quantity": 2,
            "copies": {"warehouse": 4, "fleet": 2}, "actor": "调度",
        })
        # 留货结果必须交代按哪一联、留多少、留后余量。
        self.assertEqual(result["basis_copy"], "fleet")
        self.assertEqual(result["basis_label"], "车队联")
        self.assertEqual(result["reserved_quantity"], 2)
        self.assertEqual(result["available"], 2)
        self.assertIn("车队联", result["summary"])
        self.assertIn("2", result["summary"])
        # 下一岗查到的可领余量与结果一致。
        self.assertEqual(self.ledger.query("WB-END")["available"], 2)
        order = self.ledger.get_order("LY-LAST")
        self.assertEqual(order["basis_label"], "车队联")
        self.assertEqual(order["reserved_quantity"], 2)

    def test_reservation_beyond_available_is_atomically_rejected(self):
        self.ledger.seed_lot("WB-S", 3)
        with self.assertRaises(InsufficientStock):
            self.ledger.register({
                "order_no": "LY-BIG", "lot_id": "WB-S", "quantity": 5,
                "copies": {"仓库联": 5, "车队联": 5},
            })
        self.assertEqual(self.ledger.query("WB-S")["available"], 3)
        self.assertEqual(self.ledger.orders("WB-S"), [])
        reconciliation = self.ledger.reconcile("WB-S")
        self.assertTrue(reconciliation["matched"])
        self.assertEqual(reconciliation["orders_reserved_sum"], 0)

    # -- 第四段：丢回执重试 exactly-once 与并发对账 --------------------------

    def test_lost_receipt_retry_with_original_order_takes_effect_once(self):
        self.ledger.seed_lot("WB-END", 4)
        payload = {
            "order_no": "LY-RETRY", "lot_id": "WB-END", "quantity": 2,
            "copies": {"仓库联": 4, "车队联": 2}, "actor": "调度",
        }
        first = self.ledger.register(payload)  # 回执在途中丢失，调用方未使用
        self.assertEqual(first["reserved_quantity"], 2)

        retry = self.ledger.register({**payload, "actor": "接班岗"})  # 原单重试
        self.assertTrue(retry["replayed"])
        self.assertEqual(retry["reserved_quantity"], 2)
        self.assertEqual(retry["available"], 2)

        reserve_events = [e for e in self.ledger.events("LY-RETRY") if e["kind"] == "reserve"]
        replay_events = [e for e in self.ledger.events("LY-RETRY") if e["kind"] == "replay"]
        self.assertEqual(len(reserve_events), 1)
        self.assertEqual(len(replay_events), 1)
        self.assertEqual(self.ledger.get_order("LY-RETRY")["attempts"], 2)
        self.assertEqual(self.ledger.reconcile("WB-END")["orders_reserved_sum"], 2)

    def test_concurrent_identical_retries_share_one_reservation_and_new_order_reconciles(self):
        self.ledger.seed_lot("WB-C", 4)
        same_payload = {
            "order_no": "LY-CONC", "lot_id": "WB-C", "quantity": 2,
            "copies": {"仓库联": 4, "车队联": 2},
        }
        new_payload = {"order_no": "LY-NEW-C", "lot_id": "WB-C", "quantity": 2}
        same_workers = 8
        gate = Barrier(same_workers + 1)

        def register_same(_index):
            gate.wait(timeout=10)
            return self.ledger.register({**same_payload, "actor": f"岗{_index}"})

        def register_new():
            gate.wait(timeout=10)
            return self.ledger.register(new_payload)

        with ThreadPoolExecutor(max_workers=same_workers + 1) as pool:
            same_futures = [pool.submit(register_same, i) for i in range(same_workers)]
            new_future = pool.submit(register_new)
            same_results = [future.result() for future in same_futures]
            new_result = new_future.result()

        created = [r for r in same_results if not r["replayed"]]
        self.assertEqual(len(created), 1)
        self.assertTrue(all(r["reserved_quantity"] == 2 for r in same_results))
        self.assertFalse(new_result["replayed"])
        self.assertEqual(new_result["reserved_quantity"], 2)

        reserve_events = [e for e in self.ledger.events("LY-CONC") if e["kind"] == "reserve"]
        self.assertEqual(len(reserve_events), 1)
        reconciliation = self.ledger.reconcile("WB-C")
        self.assertTrue(reconciliation["matched"])
        self.assertEqual(reconciliation["reserved_column"], 4)
        self.assertEqual(reconciliation["orders_reserved_sum"], 4)
        self.assertEqual(reconciliation["available"], 0)
        self.assertEqual(
            {item["order_no"]: item["reserved_quantity"] for item in reconciliation["orders"]},
            {"LY-CONC": 2, "LY-NEW-C": 2},
        )

    def test_concurrent_orders_never_oversell(self):
        self.ledger.seed_lot("WB-RACE", 5)
        outcomes = []
        outcomes_lock = Lock()
        gate = Barrier(10)

        def grab(index):
            gate.wait(timeout=10)
            try:
                self.ledger.register({
                    "order_no": f"LY-RACE-{index:02d}", "lot_id": "WB-RACE", "quantity": 2,
                })
                with outcomes_lock:
                    outcomes.append("won")
            except InsufficientStock:
                with outcomes_lock:
                    outcomes.append("sold_out")

        with ThreadPoolExecutor(max_workers=10) as pool:
            list(pool.map(grab, range(10)))

        self.assertEqual(outcomes.count("won"), 2)  # 5 块最多满足两单 2 块
        self.assertEqual(outcomes.count("sold_out"), 8)
        reconciliation = self.ledger.reconcile("WB-RACE")
        self.assertTrue(reconciliation["matched"])
        self.assertEqual(reconciliation["orders_reserved_sum"], 4)
        self.assertEqual(reconciliation["available"], 1)

    # -- 第三段：192 次并发查货的 p95 --------------------------------------

    def test_192_concurrent_queries_p95_within_120ms(self):
        self.ledger.seed_lot("WB-P", 4)
        self.ledger.register({
            "order_no": "LY-P", "lot_id": "WB-P", "quantity": 2,
            "copies": {"仓库联": 4, "车队联": 2},
        })
        latencies_ms = []
        lock = Lock()
        gate = Barrier(9)  # 8 个查询岗 + 1 个写入者同时放行

        def query_station(_index):
            gate.wait(timeout=10)
            for _ in range(24):
                started = time.perf_counter()
                result = self.ledger.query("WB-P")
                elapsed = (time.perf_counter() - started) * 1000.0
                self.assertGreaterEqual(result["available"], 0)
                with lock:
                    latencies_ms.append(elapsed)

        def writer():
            gate.wait(timeout=10)
            # 查询进行期间发生丢回执重试与新单登记。
            self.ledger.register({"order_no": "LY-P", "lot_id": "WB-P", "quantity": 2,
                                 "copies": {"仓库联": 4, "车队联": 2}, "actor": "重试岗"})
            self.ledger.register({"order_no": "LY-P-NEW", "lot_id": "WB-P", "quantity": 2})

        with ThreadPoolExecutor(max_workers=9) as pool:
            readers = [pool.submit(query_station, i) for i in range(8)]
            writer_future = pool.submit(writer)
            for future in readers:
                future.result()
            writer_future.result()

        self.assertEqual(len(latencies_ms), 192)
        p95 = percentile_ms(latencies_ms, 95)
        self.assertLessEqual(
            p95, 120.0,
            msg=f"192 queries p95={p95:.3f}ms exceeded 120ms; max={max(latencies_ms):.3f}ms",
        )
        reconciliation = self.ledger.reconcile("WB-P")
        self.assertTrue(reconciliation["matched"])
        self.assertEqual(reconciliation["orders_reserved_sum"], 4)


class DockScenarioCliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="dock-cli-tests-")
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "dock-cli.sqlite3"

    def run_cli(self, *args, input_json=None):
        import os

        env = {**os.environ, "PYTHONPATH": str(ROOT)}
        return subprocess.run(
            [sys.executable, "-m", "app", "--db", str(self.db), *args],
            input=json.dumps(input_json) if input_json is not None else None,
            capture_output=True, text=True, timeout=30, cwd=str(ROOT), env=env,
        )

    def test_dock_scenario_command_reports_all_invariants(self):
        result = self.run_cli("dock-scenario")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertTrue(report["passed"], json.dumps(report["checks"], ensure_ascii=False))
        self.assertEqual(report["total_checks"], report["passed_count"])
        decision = report["decision"]
        self.assertEqual(decision["basis_copy"], "fleet")
        self.assertEqual(decision["basis_label"], "车队联")
        self.assertEqual(decision["reserved_quantity"], 2)
        self.assertEqual(decision["available_after_reservation"], 2)
        self.assertEqual(report["performance"]["total_queries"], 192)
        self.assertLessEqual(report["performance"]["p95_ms"], 120.0)
        self.assertEqual(report["paragraph_one"]["after_four_reregisters_available"], 16)
        self.assertEqual(report["final_lot"]["available"], 0)
        # 情景命令落库后，独立台账仍能对账。
        ledger = DockLedger(self.db)
        self.assertTrue(ledger.reconcile("WB-END")["matched"])

    def test_cli_register_query_reconcile_and_structured_conflict(self):
        seeded = self.run_cli("dock-lot", "-",
                              input_json={"lot_id": "WB-CLI", "on_hand": 4, "name": "CLI批"})
        self.assertEqual(seeded.returncode, 0, seeded.stderr)
        registered = self.run_cli("dock-register", "-", input_json={
            "order_no": "LY-CLI", "lot_id": "WB-CLI", "quantity": 2,
            "copies": {"仓库联": 4, "车队联": 2},
        })
        self.assertEqual(registered.returncode, 0, registered.stderr)
        receipt = json.loads(registered.stdout)
        self.assertEqual(receipt["basis_label"], "车队联")
        self.assertEqual(receipt["available"], 2)

        replay = self.run_cli("dock-register", "-",
                              input_json={"order_no": "LY-CLI", "lot_id": "WB-CLI", "quantity": 2})
        self.assertEqual(replay.returncode, 0, replay.stderr)
        self.assertTrue(json.loads(replay.stdout)["replayed"])

        queried = self.run_cli("dock-query", "WB-CLI")
        self.assertEqual(queried.returncode, 0, queried.stderr)
        self.assertEqual(json.loads(queried.stdout)["available"], 2)

        reconciled = self.run_cli("dock-reconcile", "WB-CLI")
        self.assertEqual(reconciled.returncode, 0, reconciled.stderr)
        body = json.loads(reconciled.stdout)
        self.assertTrue(body["matched"])
        self.assertEqual(body["orders_reserved_sum"], 2)

        conflict = self.run_cli("dock-register", "-",
                                input_json={"order_no": "LY-CLI", "lot_id": "WB-CLI", "quantity": 9})
        self.assertEqual(conflict.returncode, 2)
        error_body = json.loads(conflict.stderr)
        self.assertEqual(error_body["error"], "conflict")


class DockHttpTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="dock-http-tests-")
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "dock-http.sqlite3"
        # 走完整 CatalogService 初始化，验证 dock 表与既有表共存于同一库。
        from app.service import CatalogService

        self.service = CatalogService(self.db)
        tokens = {
            VIEW_TOKEN: Actor("dock-viewer", "viewer"),
            EDIT_TOKEN: Actor("dock-editor", "editor"),
        }
        self.server = create_server(("127.0.0.1", 0), self.service, tokens)
        self.thread = Thread(target=self.server.serve_forever,
                             kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)
        self.port = self.server.server_port
        self.service.dock_ledger().seed_lot("WB-H", 4)

    def close_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)

    def request(self, method, path, token=VIEW_TOKEN, body=None):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        if body is not None:
            headers["Content-Type"] = "application/json"
        connection = HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            connection.request(method, path, json.dumps(body) if body is not None else None, headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def test_http_role_gates_and_dual_decision(self):
        status, body = self.request("POST", "/v1/dock/register", VIEW_TOKEN, {
            "order_no": "LY-HTTP", "lot_id": "WB-H", "quantity": 2,
            "copies": {"仓库联": 4, "车队联": 2},
        })
        self.assertEqual(status, 403)
        status, body = self.request("POST", "/v1/dock/register", EDIT_TOKEN, {
            "order_no": "LY-HTTP", "lot_id": "WB-H", "quantity": 2,
            "copies": {"仓库联": 4, "车队联": 2},
        })
        self.assertEqual(status, 200, body)
        self.assertEqual(body["basis_copy"], "fleet")
        self.assertEqual(body["reserved_quantity"], 2)
        status, body = self.request("GET", "/v1/dock/query?lot_id=WB-H")
        self.assertEqual(status, 200)
        self.assertEqual(body["available"], 2)
        status, body = self.request("GET", "/v1/dock/reconcile?lot_id=WB-H")
        self.assertEqual(status, 200)
        self.assertTrue(body["matched"])

    def test_http_192_queries_p95_within_120ms(self):
        latencies = []
        lock = Lock()

        def station(_index):
            for _ in range(24):
                started = time.perf_counter()
                status, _body = self.request("GET", "/v1/dock/query?lot_id=WB-H")
                elapsed = (time.perf_counter() - started) * 1000.0
                self.assertEqual(status, 200)
                with lock:
                    latencies.append(elapsed)

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(station, range(8)))
        self.assertEqual(len(latencies), 192)
        p95 = percentile_ms(latencies, 95)
        self.assertLessEqual(p95, 120.0,
                             msg=f"HTTP 192 queries p95={p95:.3f}ms max={max(latencies):.3f}ms")


class RequisitionAliasModuleTests(unittest.TestCase):
    def test_alias_module_exposes_ledger(self):
        from app.requisition import RequisitionLedger, register_requisition

        self.assertIs(RequisitionLedger, DockLedger)
        with tempfile.TemporaryDirectory(prefix="dock-alias-") as directory:
            db = Path(directory) / "r.sqlite3"
            ledger = RequisitionLedger(db)
            ledger.seed_lot("WB-A", 2)
            receipt = register_requisition(db, {
                "order_no": "LY-A", "lot_id": "WB-A", "quantity": 2,
            })
            self.assertEqual(receipt["available"], 0)

    def test_memory_ledger_accepts_keyword_calls_and_aliases(self):
        from app.dock_reservation import DockReservation

        ledger = DockReservation(":memory:")
        ledger.seed_lot(lot_id="WB-M", on_hand=4, name="内存批")
        first = ledger.register(
            order_no="LY-M", lot_id="WB-M", quantity=2,
            copies={"仓库联": 4, "车队联": 2},
        )
        self.assertEqual(first["basis_label"], "车队联")
        self.assertEqual(first["available"], 2)
        replay = ledger.register(order_no="LY-M", lot_id="WB-M", quantity=2)
        self.assertTrue(replay["replayed"])
        self.assertEqual(ledger.stock("WB-M")["available"], 2)
        self.assertTrue(ledger.reconciliation("WB-M")["matched"])


if __name__ == "__main__":
    unittest.main()
