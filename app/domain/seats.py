from hashlib import sha256
import json


def bounded(value, label):
    if not isinstance(value, str) or not value.strip() or len(value) > 80:
        raise ValueError(f"{label}须为 1–80 字")
    return value.strip()


def effective_minute(query, context):
    value = query.get("minute", context.get("minute") or 0)
    if type(value) is not int or not 0 <= value <= 10**9:
        raise ValueError("操作分钟须为非负整数")
    return value


def hold_id(actor, ref):
    return "WT-HOLD-" + sha256(json.dumps([actor, ref]).encode()).hexdigest()[:24]


def active(hold, minute):
    return hold.get("kind") == "seat" and (
        hold["status"] == "claimed" or hold["status"] == "held" and hold["expiry"] > minute
    )


def find_screening(records, identifier):
    screening = next((row for row in records if row["id"] == identifier and row.get("kind") == "screening"), None)
    if screening is None:
        raise ValueError("场次不存在")
    return screening


def capacity(screening, active_holds):
    applicable = [row for row in active_holds if row["screening"] == screening["id"]]
    total = screening["seats"] - sum(row["size"] for row in applicable)
    accessible = screening["accessible"] - sum(row["access"] for row in applicable)
    return max(0, total), min(max(0, accessible), max(0, total))
