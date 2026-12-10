"""码头领料单留货台账。

业务约定（盐堤门窗·暴雨备件配货的码头交接场景）：

* 纸上的 ``order_no``（领料单号）是留货凭据，各接班岗交接时沿用同一个号码。
* 同一 ``order_no`` 且同批次、同报领件数的重登（包括留货回执丢失后的原单重试）
  必须幂等：只产生一笔实际占货，重复调用读回同一张留货结果，不再多占。
* 另开新单（新的 ``order_no``）即使件数完全相同，也要为新单独立留货。
* 一张单随附多栏联签数（如「仓库联」4、「车队联」2）且互不一致时，
  由 :func:`resolve_decision` 给出确定性裁决，并在留货结果中写明按哪一联、
  留了多少块，下一岗据此查询可领余量。
* 并发登记用 SQLite ``BEGIN IMMEDIATE`` + 条件更新保证不超卖；
  对账以各单实际占用件数之和核对批次 ``reserved`` 列。

模块只依赖标准库，状态保存在 SQLite（WAL）。每个公开方法都可以被多线程、
多进程（多个 ``DockLedger`` 实例指向同一文件）并发调用。
"""

from __future__ import annotations

import math
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from app.errors import BusinessError, Conflict, Missing, Unavailable
from app.jsoncodec import dump, integer, load, text

# ---------------------------------------------------------------------------
# 联签凭据的规范化与裁决
# ---------------------------------------------------------------------------

#: 规范联键 -> 中文联名。
COPY_LABELS: dict[str, str] = {
    "order": "领料单",
    "warehouse": "仓库联",
    "fleet": "车队联",
}

#: 各种写法（中文联名、英文键、常见别名）到规范联键的映射。
COPY_ALIASES: dict[str, str] = {
    "order": "order",
    "领料单": "order",
    "order_copy": "order",
    # 仓库联
    "warehouse": "warehouse",
    "wh": "warehouse",
    "warehouse_copy": "warehouse",
    "warehouse_sheet": "warehouse",
    "warehouse-sheet": "warehouse",
    "store": "warehouse",
    "keeper": "warehouse",
    "仓库": "warehouse",
    "仓库联": "warehouse",
    "仓管联": "warehouse",
    "库房联": "warehouse",
    "仓方联": "warehouse",
    # 车队联
    "fleet": "fleet",
    "flt": "fleet",
    "truck": "fleet",
    "truck_copy": "fleet",
    "convoy": "fleet",
    "vehicle": "fleet",
    "driver": "fleet",
    "车队": "fleet",
    "车队联": "fleet",
    "车联": "fleet",
    "车辆联": "fleet",
    "运输联": "fleet",
    "司机联": "fleet",
}

#: 凭据冲突且需要平分秋色时的优先次序：发车叫车以车队联（装车侧凭据）为准。
COPY_PRECEDENCE: tuple[str, ...] = ("fleet", "warehouse", "order")

#: 裁决规则码，同时写进留货结果，便于审计与下一岗理解。
RULE_DECLARED_ONLY = "declared_quantity"
RULE_COPIES_AGREE = "copies_agree"
RULE_COPIES_AGREE_OVER_HEADER = "copies_agree_over_header"
RULE_COPY_MATCHES_DECLARED = "copy_matches_declared"
RULE_CONSERVATIVE_MIN = "conservative_min_conflict"


class InsufficientStock(BusinessError):
    """可领余量不足，整笔留货不生效（原子失败）。"""

    status = 409
    code = "insufficient_stock"


@dataclass(frozen=True)
class CopyDecision:
    """一联签数冲突的裁决结果。"""

    reserved_quantity: int
    basis_copy: str
    basis_label: str
    rule: str
    reason: str
    copies: dict[str, int]
    conflict: bool

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def copy_label(key: str) -> str:
    return COPY_LABELS.get(key, key)


def normalize_copy_key(raw: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise BusinessError("联签名称不能为空")
    key = raw.strip()
    return COPY_ALIASES.get(key, key)


def normalize_copies(raw: Any) -> dict[str, int]:
    """把多种联签输入规范化为 ``{规范联键: 签数}``。

    接受：``{"仓库联": 4, "车队联": 2}``、
    ``{"warehouse": 4, "fleet": 2}``、
    ``[{"copy": "仓库联", "quantity": 4}, ...]``、
    以及 ``[("仓库联", 4), ("车队联", 2)]``。
    """
    if raw is None:
        return {}
    items: Iterable[tuple[Any, Any]]
    if isinstance(raw, dict):
        items = list(raw.items())
    elif isinstance(raw, (list, tuple)):
        normalized_items: list[tuple[Any, Any]] = []
        for item in raw:
            if isinstance(item, dict):
                key = item.get("copy", item.get("label", item.get("name", item.get("copy_name"))))
                value = item.get(
                    "quantity",
                    item.get("count", item.get("signed", item.get("signed_quantity", item.get("value")))),
                )
                normalized_items.append((key, value))
            elif isinstance(item, (list, tuple)) and len(item) == 2:
                normalized_items.append((item[0], item[1]))
            else:
                raise BusinessError("联签栏须为对象或 [联名, 签数] 对")
        items = normalized_items
    else:
        raise BusinessError("copies 必须是联签对象或数组")

    result: dict[str, int] = {}
    for raw_key, raw_value in items:
        if not isinstance(raw_key, str) or not raw_key.strip():
            raise BusinessError("联签名称必须是非空字符串")
        key = normalize_copy_key(raw_key)
        amount = integer(raw_value, f"联签件数({raw_key.strip()})", 1, 10_000_000)
        if key in result and result[key] != amount:
            raise Conflict(
                f"同一联栏出现冲突签数：{raw_key.strip()}={result[key]} 与 {amount}",
                details={"copy": key, "first": result[key], "second": amount},
            )
        result[key] = amount
    return result


def _preferred_key(keys: Iterable[str]) -> str:
    keys = list(keys)
    for preferred in COPY_PRECEDENCE:
        if preferred in keys:
            return preferred
    return keys[0]


def resolve_decision(declared_quantity: int, copies: dict[str, int] | None) -> CopyDecision:
    """决定一张单按哪一联留货、留多少块。

    裁决顺序（规则显式、可复算）：

    1. 没有随附联签：按单头报领数留货（凭据即领料单本身）。
    2. 各联签数完全一致：按该一致数留货；若同时等于报领数，属互证。
    3. 联间不一致时，优先采用签数与单头报领数一致的那一联——
       单头报领是领料主张，与它互证的联签是最可靠的留货依据。
       末班情景中报领 2、车队联签 2、仓库联签 4（含头车可不带的 2 块备板），
       因此按车队联留 2，而不是按仓库联的 4 把余量占满。
    4. 没有任何一联与报领数一致（凭据互相冲突且发车前来不及复点）：
       按最小有效签数保守留货，标记 ``conflict=True`` 交调度/下一岗复核，
       绝不按大数多占。
    """
    quantity = integer(declared_quantity, "报领件数", 1, 10_000_000)
    signed = normalize_copies(copies)
    if not signed:
        return CopyDecision(
            reserved_quantity=quantity,
            basis_copy="order",
            basis_label=COPY_LABELS["order"],
            rule=RULE_DECLARED_ONLY,
            reason="未随附分联签数，按领料单单头报领数留货。",
            copies={},
            conflict=False,
        )

    values = list(signed.values())
    if len(set(values)) == 1:
        agreed = values[0]
        key = _preferred_key(signed)
        label = copy_label(key)
        if agreed == quantity:
            reason = f"各联签数一致为 {agreed} 块，且与单头报领 {quantity} 块互证，按{label}留 {agreed} 块。"
            rule = RULE_COPIES_AGREE
            conflict = False
        else:
            reason = (
                f"各联签数一致为 {agreed} 块，但与单头报领 {quantity} 块不一致；"
                f"联签互相印证，按{label}签数留 {agreed} 块并标记复核。"
            )
            rule = RULE_COPIES_AGREE_OVER_HEADER
            conflict = True
        return CopyDecision(agreed, key, label, rule, reason, dict(signed), conflict)

    matching = [key for key, amount in signed.items() if amount == quantity]
    if matching:
        key = _preferred_key(matching)
        label = copy_label(key)
        others = "、".join(f"{copy_label(k)}{v}块" for k, v in signed.items() if k != key)
        reason = (
            f"两联签数不一致（"
            + "、".join(f"{copy_label(k)}{v}块" for k, v in signed.items())
            + f"）；{label}签数 {signed[key]} 与单头报领 {quantity} 块互证，"
            f"按{label}留 {quantity} 块。其余联栏的较大签数（{others}）含可缓需求，"
            "不能据此在发车前多占稀缺窗板。"
        )
        return CopyDecision(quantity, key, label, RULE_COPY_MATCHES_DECLARED, reason,
                             dict(signed), False)

    key = min(signed, key=lambda k: (signed[k], COPY_PRECEDENCE.index(k) if k in COPY_PRECEDENCE else 99))
    minimum = signed[key]
    label = copy_label(key)
    breakdown = "、".join(f"{copy_label(k)}{v}块" for k, v in signed.items())
    reason = (
        f"联签冲突（{breakdown}）且均与单头报领 {quantity} 块不符，发车前来不及复点；"
        f"按最小有效签数 {minimum} 块（{label}）保守留货，差额挂起待复核，不多占。"
    )
    return CopyDecision(minimum, key, label, RULE_CONSERVATIVE_MIN, reason,
                        dict(signed), True)


# ---------------------------------------------------------------------------
# 持久化台账
# ---------------------------------------------------------------------------

DOCK_SCHEMA = """
CREATE TABLE IF NOT EXISTS dock_lots (
    lot_id TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    on_hand INTEGER NOT NULL CHECK(on_hand >= 0),
    reserved INTEGER NOT NULL DEFAULT 0 CHECK(reserved >= 0),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS dock_orders (
    order_no TEXT PRIMARY KEY,
    lot_id TEXT NOT NULL REFERENCES dock_lots(lot_id),
    declared_quantity INTEGER NOT NULL CHECK(declared_quantity > 0),
    reserved_quantity INTEGER NOT NULL CHECK(reserved_quantity > 0),
    basis_copy TEXT NOT NULL,
    basis_label TEXT NOT NULL,
    decision_rule TEXT NOT NULL,
    decision_reason TEXT NOT NULL,
    copies TEXT NOT NULL,
    receipt TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','released','cancelled')),
    actor TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 1 CHECK(attempts >= 1),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS dock_orders_lot_status ON dock_orders(lot_id, status);
CREATE TABLE IF NOT EXISTS dock_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_no TEXT,
    lot_id TEXT,
    kind TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS dock_events_order ON dock_events(order_no, event_id);
CREATE INDEX IF NOT EXISTS dock_events_lot ON dock_events(lot_id, event_id);
"""


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class DockLedger:
    """领料留货台账。

    参数 ``database`` 为 SQLite 文件路径；传 ``":memory:"`` 时使用实例内
    共享内存库（仅同一进程内有效，适合单元测试）。
    """

    def __init__(self, database: str | Path = "data/dock.sqlite3"):
        self.database = str(database)
        self._memory = self.database == ":memory:"
        self._mem_db: sqlite3.Connection | None = None
        self._mem_lock = threading.RLock()
        if self._memory:
            self._mem_db = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
            self._mem_db.row_factory = sqlite3.Row
            self._mem_db.execute("PRAGMA foreign_keys=ON")
            self._create_schema(self._mem_db)
        else:
            self.path = Path(self.database)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            db = sqlite3.connect(self.path, isolation_level=None, timeout=4)
            try:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("PRAGMA busy_timeout=4000")
                db.execute("PRAGMA journal_mode=WAL")
                self._create_schema(db)
            finally:
                db.close()

    # -- 连接与事务 ---------------------------------------------------------

    @contextmanager
    def _transaction(self, write: bool = False):
        if self._memory and self._mem_db is not None:
            with self._mem_lock:
                db = self._mem_db
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                try:
                    yield db
                    db.execute("COMMIT")
                except BaseException:
                    db.execute("ROLLBACK")
                    raise
            return

        db = sqlite3.connect(self.path, isolation_level=None, timeout=4)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA busy_timeout=4000")
        try:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.execute("COMMIT")
        except sqlite3.OperationalError as error:
            try:
                db.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise Unavailable("留货台账数据库繁忙，请重试") from error
        except BaseException:
            try:
                db.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            db.close()

    @staticmethod
    def _create_schema(db: sqlite3.Connection) -> None:
        db.executescript(DOCK_SCHEMA)

    # -- 批次建档与查询 -----------------------------------------------------

    def seed_lot(self, lot_id: str, on_hand: int, name: str = "") -> dict[str, Any]:
        """建档一个窗板批次；已存在则原样返回（幂等，不覆盖实存）。"""
        lot = text(lot_id, "lot_id", 64)
        stock = integer(on_hand, "on_hand", 0, 10_000_000_000)
        label = text(name, "name", 120) if name else ""
        with self._transaction(write=True) as db:
            cursor = db.execute(
                "INSERT INTO dock_lots(lot_id, name, on_hand, reserved) VALUES (?,?,?,0) "
                "ON CONFLICT(lot_id) DO NOTHING",
                (lot, label, stock),
            )
            created = cursor.rowcount == 1
            row = db.execute("SELECT * FROM dock_lots WHERE lot_id=?", (lot,)).fetchone()
            if created:
                self._event(db, None, lot, "lot_seed", "seed",
                            {"lot_id": lot, "on_hand": row["on_hand"], "name": row["name"]})
            return {"created": created, **self._lot_dict(row)}

    def reset(self) -> None:
        """清空全部 dock_* 台账数据（仅用于可重复的情景演示/测试）。"""
        with self._transaction(write=True) as db:
            db.execute("DELETE FROM dock_events")
            db.execute("DELETE FROM dock_orders")
            db.execute("DELETE FROM dock_lots")

    def get_lot(self, lot_id: str) -> dict[str, Any] | None:
        lot = text(lot_id, "lot_id", 64)
        with self._transaction() as db:
            row = db.execute("SELECT * FROM dock_lots WHERE lot_id=?", (lot,)).fetchone()
            return self._lot_dict(row) if row else None

    def query(self, lot_id: str) -> dict[str, Any]:
        """查货：返回批次实存、已留货与可领余量。热读路径，单条索引查询。"""
        lot = text(lot_id, "lot_id", 64)
        with self._transaction() as db:
            row = db.execute("SELECT * FROM dock_lots WHERE lot_id=?", (lot,)).fetchone()
            if row is None:
                raise Missing(f"未知库存批：{lot}")
            return self._lot_dict(row)

    # 查货语义别名。
    query_lot = query
    stock = query
    get_available = query
    available_of = query

    @staticmethod
    def _lot_dict(row: sqlite3.Row) -> dict[str, Any]:
        on_hand = row["on_hand"]
        reserved = row["reserved"]
        available = on_hand - reserved
        return {
            "lot_id": row["lot_id"],
            "lot": row["lot_id"],
            "name": row["name"],
            "on_hand": on_hand,
            "on_hand_quantity": on_hand,
            "reserved": reserved,
            "reserved_total": reserved,
            "held": reserved,
            "available": available,
            "available_quantity": available,
            "remaining": available,
        }

    # -- 领料单登记（幂等留货） --------------------------------------------

    def register(self, payload: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        """按领料单号登记并留货。

        接受一个 JSON 风格的 payload 映射，或直接以关键字传参
        （``ledger.register(order_no=..., lot_id=..., quantity=...)``）。
        同一 ``order_no`` + 同批次 + 同报领件数的重复调用读回首张留货结果
        （``replayed=True``），不新增占货；同号不同量/不同批返回 409。
        """
        if payload is None:
            payload = dict(kwargs)
        elif isinstance(payload, dict) and kwargs:
            payload = {**payload, **kwargs}
        if not isinstance(payload, dict):
            raise BusinessError("登记内容必须是对象")
        order_no = text(
            payload.get("order_no") or payload.get("requisition_no")
            or payload.get("pickup_no") or payload.get("order"),
            "order_no", 96,
        )
        lot_id = text(
            payload.get("lot_id") or payload.get("lot") or payload.get("batch")
            or payload.get("lot_id_value"),
            "lot_id", 64,
        )
        quantity = integer(
            payload.get("quantity", payload.get("units", payload.get("qty", payload.get("amount")))),
            "quantity", 1, 10_000_000,
        )
        copies = normalize_copies(
            payload.get("copies", payload.get("copy_counts", payload.get("signed_counts",
                                                                       payload.get("copies_detail"))))
        )
        actor = str(payload.get("actor") or payload.get("station") or payload.get("operator") or "")
        actor = actor.strip()[:80]
        if any(ord(ch) < 32 for ch in actor):
            raise BusinessError("actor 含有控制字符")

        decision = resolve_decision(quantity, copies)

        with self._transaction(write=True) as db:
            lot_row = db.execute("SELECT * FROM dock_lots WHERE lot_id=?", (lot_id,)).fetchone()
            if lot_row is None:
                raise Missing(f"未知库存批：{lot_id}，请先建档")

            existing = db.execute(
                "SELECT * FROM dock_orders WHERE order_no=?", (order_no,)
            ).fetchone()
            if existing is not None:
                return self._replay(db, existing, quantity, lot_id, copies, actor)

            # 新单：条件更新原子占货，available 不足则 rowcount=0，整笔回滚。
            cursor = db.execute(
                "UPDATE dock_lots SET reserved = reserved + ? "
                "WHERE lot_id=? AND on_hand - reserved >= ?",
                (decision.reserved_quantity, lot_id, decision.reserved_quantity),
            )
            if cursor.rowcount != 1:
                current = self._lot_dict(lot_row)
                raise InsufficientStock(
                    f"批次 {lot_id} 可领余量 {current['available']} 块，"
                    f"无法按{decision.basis_label}留 {decision.reserved_quantity} 块",
                    details={
                        "lot_id": lot_id,
                        "available": current["available"],
                        "requested": decision.reserved_quantity,
                        "basis_copy": decision.basis_copy,
                    },
                )

            lot_row = db.execute("SELECT * FROM dock_lots WHERE lot_id=?", (lot_id,)).fetchone()
            lot_view = self._lot_dict(lot_row)
            receipt = self._build_receipt(order_no, lot_view, quantity, decision, actor)

            db.execute(
                "INSERT INTO dock_orders(order_no, lot_id, declared_quantity, reserved_quantity, "
                "basis_copy, basis_label, decision_rule, decision_reason, copies, receipt, "
                "status, actor, attempts) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,1)",
                (
                    order_no, lot_id, quantity, decision.reserved_quantity,
                    decision.basis_copy, decision.basis_label, decision.rule, decision.reason,
                    dump(decision.copies), dump(receipt), "active", actor,
                ),
            )
            self._event(db, order_no, lot_id, "reserve", actor, {
                "reserved_quantity": decision.reserved_quantity,
                "basis_copy": decision.basis_copy,
                "basis_label": decision.basis_label,
                "available": receipt["available"],
                "rule": decision.rule,
            })
            return {**receipt, "replayed": False, "attempts": 1}

    # 语义别名：不同调用方可能使用的自然命名。
    reserve = register
    register_order = register
    create_order = register
    submit_requisition = register
    reregister = register

    def _replay(self, db: sqlite3.Connection, row: sqlite3.Row, quantity: int,
                lot_id: str, copies: dict[str, int], actor: str) -> dict[str, Any]:
        if row["lot_id"] != lot_id or row["declared_quantity"] != quantity:
            raise Conflict(
                f"领料单号 {row['order_no']} 已用于另一批次/件数，不能按不同内容重登",
                details={
                    "order_no": row["order_no"],
                    "previous": {"lot_id": row["lot_id"], "quantity": row["declared_quantity"]},
                    "incoming": {"lot_id": lot_id, "quantity": quantity},
                },
            )
        db.execute(
            "UPDATE dock_orders SET attempts = attempts + 1, "
            "updated_at = CURRENT_TIMESTAMP WHERE order_no=?",
            (row["order_no"],),
        )
        self._event(db, row["order_no"], row["lot_id"], "replay", actor, {
            "attempt": row["attempts"] + 1,
            "incoming_copies": copies,
        })
        receipt = load(row["receipt"])
        return {**receipt, "replayed": True, "attempts": row["attempts"] + 1}

    @staticmethod
    def _build_receipt(order_no: str, lot: dict[str, Any], declared: int,
                       decision: CopyDecision, actor: str) -> dict[str, Any]:
        available = lot["available"]
        summary = (
            f"领料单 {order_no} 按{decision.basis_label}留货 {decision.reserved_quantity} 块"
            f"（报领 {declared} 块）；批次 {lot['lot_id']} 留货后可领余量 {available} 块。"
        )
        return {
            # 主字段（规范命名）
            "order_no": order_no,
            "lot_id": lot["lot_id"],
            "declared_quantity": declared,
            "reserved_quantity": decision.reserved_quantity,
            "basis_copy": decision.basis_copy,
            "basis_label": decision.basis_label,
            "decision_rule": decision.rule,
            "decision_reason": decision.reason,
            "copy_counts": decision.copies,
            "copy_conflict": decision.conflict,
            "on_hand": lot["on_hand"],
            "reserved_total": lot["reserved"],
            "available": available,
            "status": "active",
            "actor": actor,
            "issued_at": _now_iso(),
            "summary": summary,
            # 兼容别名，便于下一岗/不同接入方按既有字段名读取
            "order": order_no,
            "requisition_no": order_no,
            "lot": lot["lot_id"],
            "quantity": declared,
            "reserved": decision.reserved_quantity,
            "held": decision.reserved_quantity,
            "copy": decision.basis_copy,
            "basis": decision.basis_copy,
            "copy_label": decision.basis_label,
            "copy_name": decision.basis_label,
            "rule": decision.rule,
            "reason": decision.reason,
            "copies": decision.copies,
            "signed_counts": decision.copies,
            "conflict": decision.conflict,
            "on_hand_quantity": lot["on_hand"],
            "reserved": lot["reserved"],
            "available_quantity": available,
            "remaining": available,
        }

    # -- 查询台账 -----------------------------------------------------------

    def get_order(self, order_no: str) -> dict[str, Any] | None:
        order = text(order_no, "order_no", 96)
        with self._transaction() as db:
            row = db.execute("SELECT * FROM dock_orders WHERE order_no=?", (order,)).fetchone()
            return self._order_dict(row) if row else None

    def orders(self, lot_id: str | None = None) -> list[dict[str, Any]]:
        with self._transaction() as db:
            if lot_id is None:
                rows = db.execute("SELECT * FROM dock_orders ORDER BY rowid").fetchall()
            else:
                lot = text(lot_id, "lot_id", 64)
                rows = db.execute(
                    "SELECT * FROM dock_orders WHERE lot_id=? ORDER BY rowid", (lot,)
                ).fetchall()
            return [self._order_dict(row) for row in rows]

    @staticmethod
    def _order_dict(row: sqlite3.Row) -> dict[str, Any]:
        receipt = load(row["receipt"])
        return {
            "order_no": row["order_no"],
            "lot_id": row["lot_id"],
            "declared_quantity": row["declared_quantity"],
            "reserved_quantity": row["reserved_quantity"],
            "basis_copy": row["basis_copy"],
            "basis_label": row["basis_label"],
            "decision_rule": row["decision_rule"],
            "decision_reason": row["decision_reason"],
            "copies": load(row["copies"]),
            "status": row["status"],
            "actor": row["actor"],
            "attempts": row["attempts"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "receipt": receipt,
        }

    def events(self, order_no: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        limit = integer(limit, "limit", 1, 1000)
        with self._transaction() as db:
            if order_no is None:
                rows = db.execute(
                    "SELECT * FROM dock_events ORDER BY event_id LIMIT ?", (limit,)
                ).fetchall()
            else:
                order = text(order_no, "order_no", 96)
                rows = db.execute(
                    "SELECT * FROM dock_events WHERE order_no=? ORDER BY event_id LIMIT ?",
                    (order, limit),
                ).fetchall()
            return [
                {
                    "event_id": row["event_id"],
                    "order_no": row["order_no"],
                    "lot_id": row["lot_id"],
                    "kind": row["kind"],
                    "actor": row["actor"],
                    "detail": load(row["detail"]),
                    "created_at": row["created_at"],
                }
                for row in rows
            ]

    def reconcile(self, lot_id: str) -> dict[str, Any]:
        """核对批次账面 reserved 与各单实际占用件数之和。"""
        lot = text(lot_id, "lot_id", 64)
        with self._transaction() as db:
            lot_row = db.execute("SELECT * FROM dock_lots WHERE lot_id=?", (lot,)).fetchone()
            if lot_row is None:
                raise Missing(f"未知库存批：{lot}")
            rows = db.execute(
                "SELECT order_no, reserved_quantity, basis_copy, basis_label, status "
                "FROM dock_orders WHERE lot_id=? ORDER BY rowid",
                (lot,),
            ).fetchall()
            order_items = [dict(row) for row in rows]
            active_sum = sum(
                item["reserved_quantity"] for item in order_items if item["status"] == "active"
            )
            lot_view = self._lot_dict(lot_row)
            matched = active_sum == lot_row["reserved"]
            return {
                "lot_id": lot,
                "on_hand": lot_row["on_hand"],
                "reserved_column": lot_row["reserved"],
                "orders_reserved_sum": active_sum,
                "all_orders_reserved_sum": sum(item["reserved_quantity"] for item in order_items),
                "available": lot_view["available"],
                "matched": matched,
                "orders": order_items,
            }

    reconcile_lot = reconcile
    reconciliation = reconcile

    @staticmethod
    def _event(db: sqlite3.Connection, order_no: str | None, lot_id: str | None,
               kind: str, actor: str, detail: dict[str, Any]) -> None:
        db.execute(
            "INSERT INTO dock_events(order_no, lot_id, kind, actor, detail) VALUES (?,?,?,?,?)",
            (order_no, lot_id, kind, actor or "", dump(detail)),
        )


# ---------------------------------------------------------------------------
# 模块级便捷函数（每次调用独立开库，等价于不同岗位/进程接入）
# ---------------------------------------------------------------------------

def register_order(database: str | Path, payload: dict[str, Any]) -> dict[str, Any]:
    return DockLedger(database).register(payload)


def query_lot(database: str | Path, lot_id: str) -> dict[str, Any]:
    return DockLedger(database).query(lot_id)


def reconcile_lot(database: str | Path, lot_id: str) -> dict[str, Any]:
    return DockLedger(database).reconcile(lot_id)


def seed_lot(database: str | Path, lot_id: str, on_hand: int, name: str = "") -> dict[str, Any]:
    return DockLedger(database).seed_lot(lot_id, on_hand, name)


def percentile_ms(samples_ms: list[float], p: float = 95) -> float:
    """最近秩百分位（与常见 p95 验收口径一致），输入为毫秒样本。"""
    if not samples_ms:
        raise BusinessError("没有耗时样本")
    ordered = sorted(samples_ms)
    rank = math.ceil(p / 100.0 * len(ordered))
    return ordered[max(0, rank - 1)]
