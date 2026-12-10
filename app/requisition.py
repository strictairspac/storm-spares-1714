"""领料单留货台账的语义命名入口。

实现位于 :mod:`app.dock`；本模块提供与业务词汇更贴近的别名，
便于按 ``requisition``（领料单）命名接入。
"""

from app.dock import (
    COPY_LABELS,
    CopyDecision,
    DockLedger,
    InsufficientStock,
    normalize_copies,
    percentile_ms,
    query_lot,
    reconcile_lot,
    register_order,
    resolve_decision,
    seed_lot,
)

#: 主流类名别名。
RequisitionLedger = DockLedger
RequisitionStore = DockLedger
RequisitionService = DockLedger
ReservationLedger = DockLedger
DockReservationService = DockLedger

#: 语义化函数别名。
register_requisition = register_order
reserve_requisition = register_order
submit_requisition = register_order
get_lot_availability = query_lot
check_lot = query_lot
reconcile_orders = reconcile_lot
create_lot = seed_lot

__all__ = [
    "COPY_LABELS",
    "CopyDecision",
    "DockLedger",
    "InsufficientStock",
    "RequisitionLedger",
    "RequisitionStore",
    "RequisitionService",
    "ReservationLedger",
    "DockReservationService",
    "normalize_copies",
    "percentile_ms",
    "query_lot",
    "reconcile_lot",
    "register_order",
    "register_requisition",
    "reserve_requisition",
    "submit_requisition",
    "get_lot_availability",
    "check_lot",
    "reconcile_orders",
    "resolve_decision",
    "seed_lot",
    "create_lot",
]
