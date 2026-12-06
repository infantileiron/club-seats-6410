from .engine import evaluate
from .seats import bounded, effective_minute, find_screening, hold_id


def _allocate(payload, records, policy, context, minute):
    if context.get("role") not in {"editor", "publisher"}:
        raise ValueError("配座仅限当班场务")
    ref = bounded(payload.get("reference"), "配座流水")
    actor = bounded(context.get("actor", "staff"), "场务")
    key = hold_id(actor, ref)
    old = next((row for row in records if row["id"] == key), None)
    if old:
        return {"response": old}
    result = evaluate(payload, records, policy, context)
    if not result["items"]:
        raise ValueError("当前放映没有合适候补或可配座位")
    head = result["items"][0]
    member = next(row for row in records if row["id"] == head["id"])["member"]
    screening = find_screening(records, payload["screening"].strip())
    hold_minutes = policy.get("hold_minutes")
    if type(hold_minutes) is not int or not 1 <= hold_minutes <= 120:
        raise ValueError("席位暂留期限须为 1–120 分钟")
    new = {"id": key, "kind": "seat", "status": "held", "reference": ref, "member": member,
           "screening": screening["id"], "film": screening["film"],
           "expiry": min(screening["start"], minute + hold_minutes),
           "size": head["seats"], "access": head["accessible_seats"], "queue_id": head["id"]}
    return {"changes": [new], "response": new}


def _act(command, payload, records, context, minute):
    key = bounded(payload.get("id"), "席位占用单")
    actor = bounded(context.get("actor", "demo-viewer"), "社员")
    old = next((row for row in records if row["id"] == key and row.get("kind") == "seat"), None)
    if not old or actor != old["member"]:
        raise ValueError("仅候补社员本人能处理本暂留席位")
    target = "claimed" if command == "claim_hold" else "declined"
    if old["status"] == target:
        return {"response": old}
    if old["status"] != "held" or old["expiry"] <= minute:
        raise ValueError("暂留席位已处理或超时")
    change = {**old, "status": target, "change_minute": minute}
    return {"changes": [change], "response": change}


def apply(command, payload, records, policy, context):
    minute = effective_minute(payload, context)
    if command == "allocate_hold":
        return _allocate(payload, records, policy, context, minute)
    if command in {"claim_hold", "decline_hold"}:
        return _act(command, payload, records, context, minute)
    raise ValueError("未知候补配座操作")
