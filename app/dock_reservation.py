"""码头留货（dock reservation）的另一命名入口，实现见 :mod:`app.dock`。"""

from app.dock import (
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

DockReservation = DockLedger
DockReservationStore = DockLedger
DockReservationService = DockLedger
ReservationService = DockLedger

reserve_dock_order = register_order
query_dock_lot = query_lot
reconcile_dock_lot = reconcile_lot
create_dock_lot = seed_lot

__all__ = [
    "CopyDecision",
    "DockLedger",
    "DockReservation",
    "DockReservationStore",
    "DockReservationService",
    "ReservationService",
    "InsufficientStock",
    "normalize_copies",
    "percentile_ms",
    "query_lot",
    "reconcile_lot",
    "register_order",
    "reserve_dock_order",
    "query_dock_lot",
    "reconcile_dock_lot",
    "resolve_decision",
    "seed_lot",
    "create_dock_lot",
]
