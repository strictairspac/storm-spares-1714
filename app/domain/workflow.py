from .compatibility import code, count
from .engine import evaluate


def apply(command, payload, records, policy, context):
    key = code(payload.get("lot"))
    row = next((item for item in records if item["id"] == key), None)
    if row is None:
        raise ValueError("未知库存批")
    version = count(payload.get("version"), 1, 10000000)
    if version != row["version"]:
        raise ValueError("库存版本已变化")
    updated = {**row, "version": version + 1}
    if command == "quarantine_lot":
        report = code(payload.get("report"))
        if row["hold"] or report == row["report"]:
            raise ValueError("停发须使用新的核查凭证")
        updated.update({"hold": True, "report": report})
    elif command == "confirm_pick":
        query = payload.get("request")
        if not isinstance(query, dict):
            raise ValueError("须附可重算的配货需求")
        choices = evaluate(query, [row], policy, context)["items"]
        if len(choices) != 1:
            raise ValueError("现在无法为该需求配货")
        updated["reserved"] += query["units"]
    elif command == "audit_stock":
        actual = count(payload.get("counted"), 0, 500)
        if actual < row["reserved"]:
            raise ValueError("实点件数低于已留货数")
        updated["on_hand"] = actual
    else:
        raise ValueError("未知配货操作")
    return {"changes": [updated], "response": {"lot": key, "version": updated["version"], "hold": updated["hold"],
            "available": updated["on_hand"] - updated["reserved"], "report": updated["report"]}}
