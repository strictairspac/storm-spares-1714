"""码头领料留货情景的端到端核验脚本。

按题面时间线复演三件事并输出结构化报告：

1. 17 块窗板批次：仓管按单留 1 块；四个接班岗拿同一张单（同号同量）重登，
   旧逻辑会累计成 12 块可领，本系统幂等后仍为 16 块；另开新单领同量 1 块，
   新单独立留货，余量 15。
2. 末班 4 块批次：单头报领 2，附「仓库联」签 4、「车队联」签 2；
   裁决按与报领互证的「车队联」留 2，留货结果写明依据与余量 2。
3. 8 岗各连查 24 次共 192 次查货，p95 上限 120ms；查询进行中回执丢失，
   原单重试只生效一次；另一岗新单领 2，两单登记完账实相符（2+2=4）。

``python3 -m app --db data/dock.sqlite3 dock-scenario`` 即可运行。
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from threading import Lock
from typing import Any

from app.dock import DockLedger, percentile_ms

STATIONS = 8
QUERIES_PER_STATION = 24
P95_LIMIT_MS = 120.0

PAPER_LOT = "WB-17"
PAPER_ORDER = "LY-PAPER-17"
NEW_PAPER_ORDER = "LY-NEW-17"

END_LOT = "WB-END"
DUAL_ORDER = "LY-MO-LAST"
REAR_ORDER = "LY-REAR-02"

DUAL_PAYLOAD: dict[str, Any] = {
    "order_no": DUAL_ORDER,
    "lot_id": END_LOT,
    "quantity": 2,
    "copies": {"warehouse": 4, "fleet": 2},
    "actor": "调度·末班",
}
REAR_PAYLOAD: dict[str, Any] = {
    "order_no": REAR_ORDER,
    "lot_id": END_LOT,
    "quantity": 2,
    "actor": "后车岗",
}

STATION_ACTORS = ["接班岗·甲", "接班岗·乙", "接班岗·丙", "接班岗·丁"]


def run_scenario(database: str, *, stations: int = STATIONS,
                 queries_per_station: int = QUERIES_PER_STATION,
                 p95_limit_ms: float = P95_LIMIT_MS) -> dict[str, Any]:
    ledger = DockLedger(database)
    ledger.reset()

    checks: list[dict[str, Any]] = []

    def check(name: str, passed: bool, detail: Any = None) -> None:
        checks.append({"name": name, "passed": bool(passed), "detail": detail})

    # -- 情景一：同号同量重登幂等；新单同量仍留货 -------------------------
    ledger.seed_lot(PAPER_LOT, 17, "盐堤窗板·期初可领17块")
    warehouse = ledger.register({
        "order_no": PAPER_ORDER, "lot_id": PAPER_LOT, "quantity": 1,
        "actor": "仓管·按单留货",
    })
    check(
        "仓管按单留1块，留后可领16块",
        warehouse["reserved_quantity"] == 1 and warehouse["available"] == 16,
        {"reserved": warehouse["reserved_quantity"], "available": warehouse["available"]},
    )

    replays = []
    for actor in STATION_ACTORS:
        replays.append(ledger.register({
            "order_no": PAPER_ORDER, "lot_id": PAPER_LOT, "quantity": 1, "actor": actor,
        }))
    paper_query = ledger.query(PAPER_LOT)
    paper_reconcile = ledger.reconcile(PAPER_LOT)
    check(
        "四个接班岗同号同量重登均为幂等重放，不新增占货",
        len(replays) == 4 and all(item["replayed"] for item in replays),
        [{"actor": item["actor"], "replayed": item["replayed"], "attempts": item["attempts"]}
         for item in replays],
    )
    check(
        "同号同量重登后可领仍是16块（题面旧逻辑错误结果为12块）",
        paper_query["available"] == 16 and paper_query["reserved"] == 1,
        paper_query,
    )
    check(
        "原单实际只占1块，对账各单件数之和等于账面已留",
        paper_reconcile["matched"] and paper_reconcile["orders_reserved_sum"] == 1,
        paper_reconcile,
    )

    new_order = ledger.register({
        "order_no": NEW_PAPER_ORDER, "lot_id": PAPER_LOT, "quantity": 1,
        "actor": "另开新单岗",
    })
    paper_after_new = ledger.query(PAPER_LOT)
    paper_final = ledger.reconcile(PAPER_LOT)
    check(
        "另开新单领同样1块仍独立留货，可领降为15块",
        new_order["reserved_quantity"] == 1 and paper_after_new["available"] == 15,
        {"new_order": new_order["order_no"], "available": paper_after_new["available"]},
    )
    check(
        "17块批两张单各占1块，账实相符",
        paper_final["matched"] and paper_final["orders_reserved_sum"] == 2,
        paper_final,
    )

    # -- 情景二/三/四：末班4块、双联裁决、192查货、丢回执重试、新单对账 ------
    ledger.seed_lot(END_LOT, 4, "盐堤窗板·末班仅剩4块")

    latencies_ms: list[float] = []
    observed_available: list[int] = []
    samples_lock = Lock()

    def query_worker(_index: int) -> None:
        for _ in range(queries_per_station):
            started = time.perf_counter()
            result = ledger.query(END_LOT)
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            with samples_lock:
                latencies_ms.append(elapsed_ms)
                observed_available.append(result["available"])

    with ThreadPoolExecutor(max_workers=stations) as pool:
        query_futures = [pool.submit(query_worker, index) for index in range(stations)]
        # 让查询先跑起来，使留货/重试与并发查货在时间上交叠。
        time.sleep(0.02)
        dual_first = ledger.register(DUAL_PAYLOAD)  # 回执在交接途中丢失，调用方未取得
        balance_after_dual = ledger.query(END_LOT)
        dual_retry = ledger.register({**DUAL_PAYLOAD, "actor": "接班岗·原单重试"})
        rear_order = ledger.register(REAR_PAYLOAD)
        for future in query_futures:
            future.result()

    p95_ms = percentile_ms(latencies_ms, 95)
    p50_ms = percentile_ms(latencies_ms, 50)
    max_ms = max(latencies_ms)
    performance = {
        "stations": stations,
        "queries_per_station": queries_per_station,
        "total_queries": stations * queries_per_station,
        "samples": len(latencies_ms),
        "p50_ms": round(p50_ms, 3),
        "p95_ms": round(p95_ms, 3),
        "max_ms": round(max_ms, 3),
        "p95_limit_ms": p95_limit_ms,
        "pass": p95_ms <= p95_limit_ms,
    }
    check(
        f"8岗×{queries_per_station}次共{stations * queries_per_station}次查货全部完成",
        len(latencies_ms) == stations * queries_per_station,
        {"samples": len(latencies_ms), "distinct_observed_available": sorted(set(observed_available))},
    )
    check(
        f"192次查货九十五分位耗时 {p95_ms:.3f}ms ≤ 上限 {p95_limit_ms:.0f}ms",
        p95_ms <= p95_limit_ms,
        performance,
    )

    decision = {
        "order_no": dual_first["order_no"],
        "declared_quantity": dual_first["declared_quantity"],
        "basis_copy": dual_first["basis_copy"],
        "basis_label": dual_first["basis_label"],
        "decision_rule": dual_first["decision_rule"],
        "decision_reason": dual_first["decision_reason"],
        "copy_counts": dual_first["copy_counts"],
        "reserved_quantity": dual_first["reserved_quantity"],
        "available_after_reservation": dual_first["available"],
        "summary": dual_first["summary"],
    }
    check(
        "双联冲突按「车队联」签数2留货（不按仓库联的4）",
        dual_first["basis_copy"] == "fleet"
        and dual_first["basis_label"] == "车队联"
        and dual_first["reserved_quantity"] == 2,
        decision,
    )
    check(
        "留货结果交代依据与件数，下一岗随即查到可领余量2块",
        balance_after_dual["available"] == 2 and dual_first["available"] == 2,
        {"result_available": dual_first["available"], "next_post_query": balance_after_dual},
    )

    reserve_events = [e for e in ledger.events(DUAL_ORDER) if e["kind"] == "reserve"]
    replay_events = [e for e in ledger.events(DUAL_ORDER) if e["kind"] == "replay"]
    dual_order_row = ledger.get_order(DUAL_ORDER)
    check(
        "留货回执丢失后用原单重试，留货只生效一次（1笔reserve、重试为replay）",
        dual_retry["replayed"] is True
        and len(reserve_events) == 1
        and dual_order_row["reserved_quantity"] == 2
        and dual_order_row["attempts"] == 2
        and len(replay_events) == 1,
        {"reserve_events": len(reserve_events), "replay_events": len(replay_events),
         "attempts": dual_order_row["attempts"]},
    )

    check(
        "另一岗新单（后车两扇缺板窗）领同样2块，为新单独立留货",
        rear_order["order_no"] == REAR_ORDER
        and rear_order["reserved_quantity"] == 2
        and rear_order["replayed"] is False,
        {"order_no": rear_order["order_no"], "reserved": rear_order["reserved_quantity"],
         "basis_label": rear_order["basis_label"]},
    )

    end_reconcile = ledger.reconcile(END_LOT)
    check(
        "两张单都登记完，库里对得上各单实际占件数：原单2+新单2=账面已留4，可领0",
        end_reconcile["matched"]
        and end_reconcile["orders_reserved_sum"] == 4
        and end_reconcile["reserved_column"] == 4
        and end_reconcile["available"] == 0
        and {item["order_no"]: item["reserved_quantity"] for item in end_reconcile["orders"]}
        == {DUAL_ORDER: 2, REAR_ORDER: 2},
        end_reconcile,
    )

    report = {
        "title": "码头领料留货·端到端情景核验",
        "database": str(database),
        "decision": decision,
        "performance": performance,
        "paragraph_one": {
            "initial_available": 17,
            "paper_order": PAPER_ORDER,
            "paper_occupied": paper_reconcile["orders_reserved_sum"],
            "after_four_reregisters_available": paper_query["available"],
            "new_order": NEW_PAPER_ORDER,
            "after_new_order_available": paper_after_new["available"],
            "reconcile": paper_final,
        },
        "final_lot": end_reconcile,
        "checks": checks,
        "passed": all(check["passed"] for check in checks),
        "passed_count": sum(1 for check in checks if check["passed"]),
        "total_checks": len(checks),
    }
    return report
