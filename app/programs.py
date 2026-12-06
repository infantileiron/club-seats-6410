"""场刊期数、片名归属与今日场次查询。

业务规则（晚汀独立影院·电影社场刊）：

1. 同一店名（如《潮声》）在不同期场刊里可能指向不同影片：春刊指甲片，夏刊指
   乙片。今天只有乙片在放，所以报春刊查《潮声》应回答“甲片无场”。
2. 只报片名时不能直接认片：必须先按刊期分清是哪一部；归属冲突或仍有刊期未
   录齐时返回 clarification，请社员补报刊期。
3. 各期场刊先登记再寄来；晚到的旧刊记录一律按其自带刊期认片，登记（写入）
   顺序不改变归属。
4. 某期（如春刊）还没录齐时，不得把另一期（夏刊）的唯一命中当作片名的定论；
   但明确拿着夏刊来查的人照常得到夏刊归属下的场次。
5. 整期勘误以“新版本快照 + 原子切换”落地：换到一半或中断时，查询始终读取旧的
   生效版本，旧版查询结果保持不变；切换完成后，每个片名都按更正后的归属找场。

存储沿用应用自带的 SQLite（WAL）与 :class:`app.db.Store`，本模块只新增
``program_*`` 表，可与既有候补/目录数据共库。
"""

from __future__ import annotations

import re
import uuid
from datetime import date
from pathlib import Path
from typing import Any

from app.db import Store
from app.errors import BusinessError, Conflict, Missing
from app.jsoncodec import digest, dump, load

# ---------------------------------------------------------------------------
# 常量与规范化
# ---------------------------------------------------------------------------

SPRING = "spring"
SUMMER = "summer"

FILM_A = "A"  # 甲片
FILM_B = "B"  # 乙片

ISSUE_LABELS: dict[str, str] = {SPRING: "春刊", SUMMER: "夏刊"}
FILM_LABELS: dict[str, str] = {FILM_A: "甲片", FILM_B: "乙片"}

_TITLE_BRACKETS = (
    ("《", "》"),
    ("〈", "〉"),
    ("「", "」"),
    ("『", "』"),
    ("“", "”"),
    ("‘", "’"),
    ('"', '"'),
    ("'", "'"),
    ("<", ">"),
)

_ISSUE_ALIASES: dict[str, str] = {
    "spring": SPRING,
    "spring-issue": SPRING,
    "spring_issue": SPRING,
    "springissue": SPRING,
    "chun": SPRING,
    "chunkan": SPRING,
    "春": SPRING,
    "春季": SPRING,
    "春刊": SPRING,
    "春季刊": SPRING,
    "春期刊": SPRING,
    "summer": SUMMER,
    "summer-issue": SUMMER,
    "summer_issue": SUMMER,
    "summerissue": SUMMER,
    "xia": SUMMER,
    "xiakan": SUMMER,
    "夏": SUMMER,
    "夏季": SUMMER,
    "夏刊": SUMMER,
    "夏季刊": SUMMER,
    "夏期刊": SUMMER,
    "autumn": "autumn",
    "qiu": "autumn",
    "秋": "autumn",
    "秋刊": "autumn",
    "秋季刊": "autumn",
    "winter": "winter",
    "dong": "winter",
    "冬": "winter",
    "冬刊": "winter",
    "冬季刊": "winter",
}

_FILM_ALIASES: dict[str, str] = {
    "a": "A", "film-a": "A", "filma": "A", "film_a": "A", "jia": "A",
    "甲": "A", "甲片": "A", "甲种片": "A",
    "b": "B", "film-b": "B", "filmb": "B", "film_b": "B", "yi": "B",
    "乙": "B", "乙片": "B", "乙种片": "B",
    "c": "C", "丙": "C", "丙片": "C",
}

_ISSUE_CODE_RE = re.compile(r"[a-z0-9_-]{1,40}")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# 查询结果状态
SCREENING = "screening"          # 归属已确定，今日有场
NO_SCREENING = "no_screening"    # 归属已确定，今日无场
CLARIFICATION = "clarification"  # 需补报刊期/无法定论
NO_RECORD = "no_record"          # 各期均无该片名登记
ENTRY_MISSING = "entry_not_registered"  # 指明刊期，但该期尚无此片名记录


def _pick(payload: dict[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        if key in payload and payload[key] is not None:
            return payload[key]
    return default


def normalize_title(value: Any) -> str:
    if not isinstance(value, str):
        raise BusinessError("片名必须是字符串")
    text = value.strip()
    for _ in range(4):
        stripped = False
        for left, right in _TITLE_BRACKETS:
            if len(text) >= 2 and text[0] == left and text[-1] == right:
                text = text[1:-1].strip()
                stripped = True
                break
        if not stripped:
            break
    if not text or len(text) > 120 or any(ord(ch) < 32 for ch in text):
        raise BusinessError("片名需为 1–120 个字符")
    return text


def normalize_issue(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise BusinessError("刊期必须是非空字符串，如 spring / 春刊")
    raw = value.strip()
    key = raw.lower()
    if key in _ISSUE_ALIASES:
        return _ISSUE_ALIASES[key]
    if raw.endswith("刊") and raw[:-1] in _ISSUE_ALIASES:
        return _ISSUE_ALIASES[raw[:-1].lower()]
    if _ISSUE_CODE_RE.fullmatch(key):
        return key
    raise BusinessError(f"无法识别的刊期：{raw!r}（可用 春刊/夏刊 或 spring/summer）")


def normalize_film(value: Any, label: Any = None) -> tuple[str, str]:
    """把甲片/乙片、A/B 或 {code,label} 规范为 (code, label)。"""
    if isinstance(value, dict):
        code = value.get("code") or value.get("film") or value.get("id")
        label = value.get("label") or value.get("name") or label
    else:
        code = value
    if not isinstance(code, str) or not code.strip():
        raise BusinessError("影片归属必须是非空字符串，如 A / 甲片")
    code = code.strip()
    canonical = _FILM_ALIASES.get(code.lower(), _FILM_ALIASES.get(code, code.upper()))
    if label is None or not isinstance(label, str) or not label.strip():
        label = FILM_LABELS.get(canonical, canonical)
    label = label.strip()
    if len(label) > 40 or any(ord(ch) < 32 for ch in label):
        raise BusinessError("影片名需为 1–40 个字符")
    return canonical, label


def normalize_date(value: Any) -> str:
    if value is None:
        return date.today().isoformat()
    if not isinstance(value, str) or not _DATE_RE.match(value.strip()):
        raise BusinessError("日期必须是 YYYY-MM-DD 形式")
    try:
        return date.fromisoformat(value.strip()).isoformat()
    except ValueError as error:
        raise BusinessError("日期不是有效的日历日") from error


def minutes_label(start_minute: int) -> str:
    return f"{start_minute // 60:02d}:{start_minute % 60:02d}"


# ---------------------------------------------------------------------------
# 存储结构
# ---------------------------------------------------------------------------

PROGRAM_SCHEMA = """
CREATE TABLE IF NOT EXISTS program_issues (
    issue_code TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    period_order INTEGER NOT NULL DEFAULT 0,
    expected_titles TEXT NOT NULL DEFAULT '[]',
    complete INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS program_entries (
    issue_code TEXT NOT NULL REFERENCES program_issues(issue_code),
    title TEXT NOT NULL,
    film_code TEXT NOT NULL,
    film_label TEXT NOT NULL,
    sequence INTEGER NOT NULL,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (issue_code, title)
);
CREATE TABLE IF NOT EXISTS program_issue_versions (
    issue_code TEXT NOT NULL REFERENCES program_issues(issue_code),
    version INTEGER NOT NULL,
    kind TEXT NOT NULL,
    mapping TEXT NOT NULL,
    checksum TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (issue_code, version)
);
CREATE TABLE IF NOT EXISTS program_issue_active (
    issue_code TEXT PRIMARY KEY REFERENCES program_issues(issue_code),
    version INTEGER NOT NULL,
    swap_id TEXT
);
CREATE TABLE IF NOT EXISTS program_swaps (
    swap_id TEXT PRIMARY KEY,
    issue_code TEXT NOT NULL REFERENCES program_issues(issue_code),
    old_version INTEGER NOT NULL,
    target_version INTEGER NOT NULL,
    state TEXT NOT NULL,
    total INTEGER NOT NULL,
    applied INTEGER NOT NULL DEFAULT 0,
    actor TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS program_screenings (
    date TEXT NOT NULL,
    session_id TEXT NOT NULL,
    film_code TEXT NOT NULL,
    film_label TEXT NOT NULL,
    start_minute INTEGER NOT NULL CHECK(start_minute BETWEEN 0 AND 1439),
    hall TEXT NOT NULL DEFAULT '',
    film_title TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (date, session_id)
);
CREATE INDEX IF NOT EXISTS program_entries_issue ON program_entries(issue_code);
CREATE INDEX IF NOT EXISTS program_screenings_film ON program_screenings(date, film_code);
CREATE INDEX IF NOT EXISTS program_swaps_issue ON program_swaps(issue_code, state);
"""

SWAP_STAGED = "staged"
SWAP_SWAPPING = "swapping"
SWAP_INTERRUPTED = "interrupted"
SWAP_COMPLETED = "completed"
SWAP_ABORTED = "aborted"
SWAP_TERMINAL = {SWAP_COMPLETED, SWAP_ABORTED}
SWAP_NON_TERMINAL = {SWAP_STAGED, SWAP_SWAPPING, SWAP_INTERRUPTED}


# ---------------------------------------------------------------------------
# 行视图与读取助手
# ---------------------------------------------------------------------------

def _issue_view(row: Any) -> dict[str, Any]:
    expected = load(row["expected_titles"]) if row["expected_titles"] else []
    return {
        "issue": row["issue_code"],
        "label": row["label"],
        "period_order": row["period_order"],
        "expected_titles": expected,
        "complete": bool(row["complete"]),
    }


def _effective_issue_view(db: Any, row: Any) -> dict[str, Any]:
    """查询/回执里的刊期视图：complete 表示实际录齐（封期或清单全覆盖）。"""
    view = _issue_view(row)
    view["sealed"] = bool(row["complete"])
    view["complete"] = is_issue_complete(db, row)
    return view


def _session_view(row: Any) -> dict[str, Any]:
    return {
        "session_id": row["session_id"],
        "film": {"code": row["film_code"], "label": row["film_label"]},
        "start_minute": row["start_minute"],
        "start": minutes_label(row["start_minute"]),
        "hall": row["hall"],
        "film_title": row["film_title"],
    }


def get_issue(db: Any, issue_code: str) -> Any:
    return db.execute("SELECT * FROM program_issues WHERE issue_code=?", (issue_code,)).fetchone()


def list_issues(db: Any) -> list[Any]:
    return db.execute(
        "SELECT * FROM program_issues ORDER BY period_order ASC, issue_code ASC"
    ).fetchall()


def ledger_titles(db: Any, issue_code: str) -> set[str]:
    return {
        row["title"]
        for row in db.execute(
            "SELECT title FROM program_entries WHERE issue_code=?", (issue_code,)
        ).fetchall()
    }


def is_issue_complete(db: Any, issue: Any) -> bool:
    """录齐判定：显式封期，或登记条目覆盖了声明的应录片名清单。"""
    if issue["complete"]:
        return True
    expected = load(issue["expected_titles"]) if issue["expected_titles"] else []
    if expected and all(title in ledger_titles(db, issue["issue_code"]) for title in expected):
        return True
    return False


def issue_can_contain(issue: Any, title: str) -> bool:
    """未录齐的刊期是否仍可能包含该片名（清单未知或清单含该片名）。"""
    expected = load(issue["expected_titles"]) if issue["expected_titles"] else []
    return not expected or title in expected


def active_mapping(db: Any, issue_code: str) -> tuple[dict[str, dict[str, str]], int]:
    """返回查询时刻生效（已切换）的整期归属快照。

    勘误切换只在 ``program_issue_active`` 指针上做原子推进；切换未完成时这里
    始终返回旧版本，因此“换到一半/中断”不会读出半套更正。
    """
    active = db.execute(
        "SELECT version FROM program_issue_active WHERE issue_code=?", (issue_code,)
    ).fetchone()
    if active is None:
        return {}, 0
    row = db.execute(
        "SELECT mapping FROM program_issue_versions WHERE issue_code=? AND version=?",
        (issue_code, active["version"]),
    ).fetchone()
    if row is None:  # 理论不可达：指针总是指向已写入的快照
        return {}, active["version"]
    return load(row["mapping"]), active["version"]


def film_sessions(db: Any, day: str, film_code: str) -> list[dict[str, Any]]:
    rows = db.execute(
        "SELECT * FROM program_screenings WHERE date=? AND film_code=? "
        "ORDER BY start_minute ASC, session_id ASC",
        (day, film_code),
    ).fetchall()
    return [_session_view(row) for row in rows]


def _film_view(code: str, label: str | None = None) -> dict[str, str]:
    return {"code": code, "label": label or FILM_LABELS.get(code, code)}


# ---------------------------------------------------------------------------
# 查询决策（纯业务规则）
# ---------------------------------------------------------------------------

def _attribution_result(
    db: Any,
    day: str,
    title: str,
    attr: dict[str, str],
    *,
    scope: str,
    issue: dict[str, Any] | None = None,
    issues: list[dict[str, Any]] | None = None,
    version: int = 0,
) -> dict[str, Any]:
    film = _film_view(attr["film"], attr.get("label"))
    sessions = film_sessions(db, day, film["code"])
    n = len(sessions)
    if scope == "issue" and issue is not None:
        source = f"{issue['label']}（{issue['issue']}）"
        if n:
            times = "、".join(f"{s['start']}{('·' + s['hall']) if s['hall'] else ''}" for s in sessions)
            answer = f"按{source}刊期认片，《{title}》指{film['label']}；{film['label']}今日有 {n} 场（{times}）。"
        else:
            answer = f"按{source}刊期认片，《{title}》指{film['label']}；今日{film['label']}无场。"
    else:
        source = "、".join(f"{i['label']}" for i in (issues or [])) or "各期场刊"
        if n:
            times = "、".join(f"{s['start']}{('·' + s['hall']) if s['hall'] else ''}" for s in sessions)
            answer = f"各期已录记录一致：《{title}》指{film['label']}（{source}）；{film['label']}今日有 {n} 场（{times}）。"
        else:
            answer = f"各期已录记录一致：《{title}》指{film['label']}（{source}）；今日{film['label']}无场。"
    result: dict[str, Any] = {
        "status": SCREENING if n else NO_SCREENING,
        "scope": scope,
        "date": day,
        "title": title,
        "film": film,
        "sessions": sessions,
        "screening_count": n,
        "answer": answer,
        "mapping_version": version,
        "verdict": f"{film['code']}_{'screening' if n else 'no_screening'}",
    }
    if issue is not None:
        result["issue"] = issue
    if issues is not None:
        result["issues"] = issues
    return result


def _candidate(db: Any, day: str, issue_row: Any, attr: dict[str, str], version: int) -> dict[str, Any]:
    issue = _effective_issue_view(db, issue_row)
    film = _film_view(attr["film"], attr.get("label"))
    sessions = film_sessions(db, day, film["code"])
    return {
        "issue": issue,
        "mapping_version": version,
        "film": film,
        "sessions": sessions,
        "screening_count": len(sessions),
        "today_screening": bool(sessions),
    }


def evaluate_query(db: Any, payload: dict[str, Any]) -> dict[str, Any]:
    """按场刊规则解释一次查场请求。

    ``payload`` 支持::

        {"issue": "春刊", "title": "潮声", "date": "2026-12-06"}  # 报明刊期
        {"title": "潮声", "date": "2026-12-06"}                  # 只报片名
    """
    if not isinstance(payload, dict):
        raise BusinessError("查询必须是 JSON 对象")
    title_raw = _pick(payload, "title", "name", "film_title", "片名")
    issue_raw = _pick(payload, "issue", "issue_code", "period", "magazine", "刊期", "期数")
    day = normalize_date(_pick(payload, "date", "day", "日期"))

    if title_raw is None and issue_raw is None:
        raise BusinessError("查询至少需要 title（片名）或 issue（刊期）")
    title = normalize_title(title_raw) if title_raw is not None else None
    specified = normalize_issue(issue_raw) if issue_raw is not None else None

    # ---- 模式一：报明刊期。严格按该期生效快照认片，不受其他期录齐与否影响。
    if specified is not None:
        issue_row = get_issue(db, specified)
        if issue_row is None:
            raise Missing(f"尚未登记的场刊期数：{issue_raw}（请先登记该期场刊）")
        issue_view = _effective_issue_view(db, issue_row)
        mapping, version = active_mapping(db, specified)
        if title is None:
            items = []
            for name in sorted(mapping):
                attr = mapping[name]
                items.append(_candidate(db, day, issue_row, attr, version))
            return {
                "status": SCREENING if any(c["screening_count"] for c in items) else NO_SCREENING,
                "scope": "issue-overview",
                "date": day,
                "issue": issue_view,
                "titles": items,
                "answer": f"{issue_view['label']}已登记 {len(mapping)} 个片名归属。",
                "mapping_version": version,
            }
        if title not in mapping:
            return {
                "status": ENTRY_MISSING,
                "scope": "issue",
                "date": day,
                "title": title,
                "issue": issue_view,
                "film": None,
                "sessions": [],
                "screening_count": 0,
                "mapping_version": version,
                "answer": f"{issue_view['label']}已登记，但《{title}》在该期的归属记录尚未录入，"
                          "请先完成该期登记或核对片名。",
            }
        return _attribution_result(
            db, day, title, mapping[title], scope="issue",
            issue=issue_view, version=version,
        )

    # ---- 模式二：只报片名。先收集各期生效归属与录齐覆盖情况。
    assert title is not None
    hits: list[dict[str, Any]] = []
    for issue_row in list_issues(db):
        mapping, version = active_mapping(db, issue_row["issue_code"])
        if title in mapping:
            hits.append({"issue_row": issue_row, "version": version, "attr": mapping[title]})

    film_codes: dict[str, dict[str, str]] = {}
    for hit in hits:
        film_codes.setdefault(hit["attr"]["film"], hit["attr"])
    candidates = [_candidate(db, day, hit["issue_row"], hit["attr"], hit["version"]) for hit in hits]

    pending_issues = [
        _effective_issue_view(db, row)
        for row in list_issues(db)
        if not is_issue_complete(db, row) and issue_can_contain(row, title)
    ]

    # 归属冲突：《潮声》春刊指甲片、夏刊指乙片，必须先分清是哪部。
    if len(film_codes) >= 2:
        description = "；".join(
            f"{c['issue']['label']}《{title}》指{c['film']['label']}"
            f"（今日{'有场' if c['today_screening'] else '无场'}）"
            for c in candidates
        )
        return {
            "status": CLARIFICATION,
            "reason": "ambiguous_attribution",
            "date": day,
            "title": title,
            "conclusive": False,
            "question": "只报片名无法确定是哪一部，请补报你手里场刊的刊期（如：春刊 / 夏刊）。",
            "options": candidates,
            "pending_issues": pending_issues,
            "answer": f"《{title}》在不同期场刊中归属不同：{description}。请说明所查刊期。",
        }

    # 仍有应覆盖该片名的刊期未录齐：唯一命中也不能当作定论。
    if pending_issues:
        lone = candidates[0] if candidates else None
        if lone is not None and len(film_codes) == 1:
            answer = (
                f"{pending_issues[0]['label']}等刊期尚未录齐，《{title}》可能另有归属；"
                f"现有唯一命中是{lone['issue']['label']}→{lone['film']['label']}，"
                "不能据此对只报片名的查询下定论。请补报刊期；持该期场刊者可直接按期查询。"
            )
        else:
            names = "、".join(i["label"] for i in pending_issues)
            answer = f"{names}尚未录齐，《{title}》的归属可能尚未登记，请补报刊期或待录齐后再查。"
        return {
            "status": CLARIFICATION,
            "reason": "registration_incomplete",
            "date": day,
            "title": title,
            "conclusive": False,
            "question": "刊期未录齐，无法仅凭片名定论，请补报场刊刊期（如：春刊 / 夏刊）。",
            "options": candidates,
            "pending_issues": pending_issues,
            "answer": answer,
        }

    # 所有可能覆盖该片名的刊期均已录齐，且已录归属一致：可以定论。
    if len(film_codes) == 1:
        code = next(iter(film_codes))
        agreeing_issues = [_effective_issue_view(db, hit["issue_row"]) for hit in hits]
        return _attribution_result(
            db, day, title, film_codes[code], scope="title",
            issues=agreeing_issues, version=max((h["version"] for h in hits), default=0),
        )

    return {
        "status": NO_RECORD,
        "reason": "no_attribution",
        "date": day,
        "title": title,
        "conclusive": False,
        "options": [],
        "pending_issues": [],
        "answer": f"各期已录齐的场刊中均未登记《{title}》的归属，请核对片名或先登记该期记录。",
    }


# ---------------------------------------------------------------------------
# 服务
# ---------------------------------------------------------------------------

class ProgramService:
    """场刊登记、今日场次、查询与整期勘误切换。"""

    def __init__(self, store: Store | str | Path):
        if isinstance(store, (str, Path)):
            store = Store(str(store))
        self.store = store
        # 确保主 schema（journal/requests 等）与 WAL 就绪；CatalogService 已初始化时为幂等空操作。
        self.store.initialize()
        with self.store.transaction(write=True) as db:
            for statement in PROGRAM_SCHEMA.split(";"):
                if statement.strip():
                    db.execute(statement)

    # -- 通用小工具 ---------------------------------------------------------

    def _journal(self, db: Any, actor: str, action: str, details: dict[str, Any]) -> None:
        db.execute(
            "INSERT INTO journal(actor,action,generation,details) VALUES (?,?,NULL,?)",
            (actor or "local-operator", f"programs.{action}", dump(details)),
        )

    def status(self) -> dict[str, Any]:
        with self.store.transaction() as db:
            issues = []
            for row in list_issues(db):
                mapping, version = active_mapping(db, row["issue_code"])
                active_swap = db.execute(
                    "SELECT * FROM program_swaps WHERE issue_code=? AND state IN (?,?,?) "
                    "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                    (row["issue_code"], *SWAP_NON_TERMINAL),
                ).fetchone()
                issues.append({
                    **_issue_view(row),
                    "registered_titles": sorted(ledger_titles(db, row["issue_code"])),
                    "complete_now": is_issue_complete(db, row),
                    "active_version": version,
                    "mapping": mapping,
                    "active_swap": dict(active_swap) if active_swap else None,
                })
            swaps = [dict(row) for row in db.execute(
                "SELECT * FROM program_swaps ORDER BY rowid DESC LIMIT 50"
            ).fetchall()]
            days = [row["date"] for row in db.execute(
                "SELECT DISTINCT date FROM program_screenings ORDER BY date DESC LIMIT 30"
            ).fetchall()]
            return {"issues": issues, "swaps": swaps, "screening_dates": days}

    # -- 刊期与条目登记 -----------------------------------------------------

    def register(self, actor: str, payload: dict[str, Any]) -> dict[str, Any]:
        payload = payload if isinstance(payload, dict) else {}
        with self.store.transaction(write=True) as db:
            return self._register_tx(db, actor or "local-operator", payload)

    def _register_tx(self, db: Any, actor: str, payload: dict[str, Any]) -> dict[str, Any]:
        declaration = payload.get("issue")
        if isinstance(declaration, dict):
            code_raw = declaration.get("code") or declaration.get("issue") or declaration.get("刊期")
            label_given = declaration.get("label") or declaration.get("name")
            order_given = declaration.get("order") or declaration.get("period_order")
            expected_given = declaration.get("expected_titles") or declaration.get("expected")
            declared_complete = declaration.get("complete")
        else:
            code_raw = declaration if declaration is not None else _pick(
                payload, "issue_code", "period", "刊期"
            )
            label_given = _pick(payload, "label", "issue_label")
            order_given = _pick(payload, "order", "period_order")
            expected_given = _pick(payload, "expected_titles", "expected")
            declared_complete = payload.get("complete")

        if code_raw is None:
            raise BusinessError("register 需要 issue（刊期，如 spring/春刊）")
        code = normalize_issue(code_raw)
        existing = get_issue(db, code)

        if label_given is None or not isinstance(label_given, str) or not label_given.strip():
            label = existing["label"] if existing is not None else ISSUE_LABELS.get(code, code)
        else:
            label = label_given.strip()[:40]

        if order_given is None:
            order = existing["period_order"] if existing is not None else 0
        else:
            order = order_given
            if type(order) is not int or order < 0 or order > 10000:
                raise BusinessError("order 必须是 0–10000 的整数")

        if expected_given is None:
            expected_titles: list[str] = (
                load(existing["expected_titles"]) if existing is not None and existing["expected_titles"] else []
            )
        elif isinstance(expected_given, list):
            expected_titles = []
            for item in expected_given:
                name = normalize_title(item)
                if name not in expected_titles:
                    expected_titles.append(name)
        else:
            raise BusinessError("expected_titles 必须是片名数组")

        if declared_complete is None:
            complete_value = existing["complete"] if existing is not None else 0
        elif type(declared_complete) is bool:
            complete_value = 1 if declared_complete else 0
        else:
            raise BusinessError("complete 必须是布尔值")

        if existing is None:
            db.execute(
                "INSERT INTO program_issues(issue_code,label,period_order,expected_titles,complete) "
                "VALUES (?,?,?,?,?)",
                (code, label, order, dump(expected_titles), complete_value),
            )
            created_issue = True
        else:
            db.execute(
                "UPDATE program_issues SET label=?, period_order=?, expected_titles=?, complete=?, "
                "updated_at=CURRENT_TIMESTAMP WHERE issue_code=?",
                (label, order, dump(expected_titles), complete_value, code),
            )
            created_issue = False

        entries = _pick(payload, "entries", "records", "items", "条目") or []
        if not isinstance(entries, list) or not entries:
            self._journal(db, actor, "register_issue",
                          {"issue": code, "created": created_issue, "entries": 0})
            return {"issue": _issue_view(get_issue(db, code)), "created_issue": created_issue,
                    "registered": 0, "version": active_mapping(db, code)[1]}

        registered = self._put_entries(db, code, entries, actor, kind="registration")
        if declared_complete is True:
            db.execute("UPDATE program_issues SET complete=1, updated_at=CURRENT_TIMESTAMP WHERE issue_code=?",
                       (code,))
        issue_row = get_issue(db, code)
        mapping, version = active_mapping(db, code)
        self._journal(db, actor, "register_entries",
                     {"issue": code, "created_issue": created_issue,
                      "registered": registered, "version": version,
                      "complete": is_issue_complete(db, issue_row)})
        return {
            "issue": _issue_view(issue_row),
            "created_issue": created_issue,
            "registered": registered,
            "version": version,
            "complete": is_issue_complete(db, issue_row),
            "mapping": mapping,
        }

    def _put_entries(self, db: Any, issue_code: str, entries: list[Any], actor: str,
                     kind: str = "registration") -> int:
        if len(entries) > 2000:
            raise BusinessError("单批最多登记 2000 条归属")
        next_sequence = db.execute(
            "SELECT COALESCE(MAX(sequence),0)+1 AS n FROM program_entries"
        ).fetchone()["n"]
        normalized: dict[str, dict[str, str]] = {}
        for index, entry in enumerate(entries):
            if not isinstance(entry, dict):
                raise BusinessError("每条归属必须是对象：{title, film}")
            title = normalize_title(_pick(entry, "title", "name", "片名"))
            film_code, film_label = normalize_film(
                _pick(entry, "film", "movie", "影片", "归属"),
                _pick(entry, "film_label", "film_name", "label"),
            )
            if title in normalized:
                raise BusinessError(f"同一批中片名重复：{title}")
            normalized[title] = {"film": film_code, "label": film_label}
            db.execute(
                "INSERT INTO program_entries(issue_code,title,film_code,film_label,sequence) "
                "VALUES (?,?,?,?,?) ON CONFLICT(issue_code,title) DO UPDATE SET "
                "film_code=excluded.film_code, film_label=excluded.film_label, "
                "sequence=excluded.sequence, updated_at=CURRENT_TIMESTAMP",
                (issue_code, title, film_code, film_label, next_sequence + index),
            )
        # 以登记台账重建整期快照并立即推进生效指针（普通登记即登记即生效）。
        mapping = {
            row["title"]: {"film": row["film_code"], "label": row["film_label"]}
            for row in db.execute(
                "SELECT title,film_code,film_label FROM program_entries WHERE issue_code=? ORDER BY title",
                (issue_code,),
            ).fetchall()
        }
        version = self._snapshot(db, issue_code, mapping, kind, actor,
                                 reason=f"登记 {len(normalized)} 条")
        db.execute(
            "INSERT INTO program_issue_active(issue_code,version,swap_id) VALUES (?,?,NULL) "
            "ON CONFLICT(issue_code) DO UPDATE SET version=excluded.version, swap_id=NULL",
            (issue_code, version),
        )
        return len(normalized)

    def _snapshot(self, db: Any, issue_code: str, mapping: dict[str, dict[str, str]],
                  kind: str, actor: str, reason: str) -> int:
        version = db.execute(
            "SELECT COALESCE(MAX(version),0)+1 AS n FROM program_issue_versions WHERE issue_code=?",
            (issue_code,),
        ).fetchone()["n"]
        db.execute(
            "INSERT INTO program_issue_versions(issue_code,version,kind,mapping,checksum,actor,reason) "
            "VALUES (?,?,?,?,?,?,?)",
            (issue_code, version, kind, dump(mapping), digest(mapping), actor or "", reason),
        )
        return version

    def mark_complete(self, actor: str, payload: dict[str, Any]) -> dict[str, Any]:
        code = normalize_issue(_pick(payload or {}, "issue", "issue_code", "刊期"))
        with self.store.transaction(write=True) as db:
            issue = get_issue(db, code)
            if issue is None:
                raise Missing(f"尚未登记的场刊期数：{code}")
            db.execute("UPDATE program_issues SET complete=1, updated_at=CURRENT_TIMESTAMP WHERE issue_code=?",
                       (code,))
            issue = get_issue(db, code)
            self._journal(db, actor or "local-operator", "mark_complete", {"issue": code})
            return {"issue": _issue_view(issue), "complete": True,
                    "registered_titles": sorted(ledger_titles(db, code))}

    # -- 今日场次 -----------------------------------------------------------

    def set_schedule(self, actor: str, payload: dict[str, Any]) -> dict[str, Any]:
        payload = payload if isinstance(payload, dict) else {}
        day = normalize_date(_pick(payload, "date", "day", "日期"))
        rows = _pick(payload, "screenings", "sessions", "场次")
        if not isinstance(rows, list) or not rows:
            raise BusinessError("screenings 必须是非空数组")
        if len(rows) > 2000:
            raise BusinessError("单日场次最多 2000 条")
        with self.store.transaction(write=True) as db:
            if payload.get("replace") is True:
                db.execute("DELETE FROM program_screenings WHERE date=?", (day,))
            written = 0
            for index, row in enumerate(rows):
                if not isinstance(row, dict):
                    raise BusinessError("每条场次必须是对象")
                film_code, film_label = normalize_film(
                    _pick(row, "film", "movie", "影片"), _pick(row, "film_label", "film_name")
                )
                start = _pick(row, "start_minute", "start", "开场分钟")
                if type(start) is not int or not 0 <= start <= 1439:
                    raise BusinessError("start_minute 必须是 0–1439 的整数")
                session_id = _pick(row, "session_id", "id", "场次号") or f"{film_code}-{start:04d}-{index}"
                if not isinstance(session_id, str) or not session_id.strip() or len(session_id) > 80:
                    raise BusinessError("session_id 需为 1–80 字符")
                hall = _pick(row, "hall", "厅", "放映厅") or ""
                if not isinstance(hall, str) or len(hall) > 40:
                    raise BusinessError("hall 需为不超过 40 字符的字符串")
                film_title = _pick(row, "film_title", "title_film") or ""
                db.execute(
                    "INSERT INTO program_screenings(date,session_id,film_code,film_label,"
                    "start_minute,hall,film_title) VALUES (?,?,?,?,?,?,?) "
                    "ON CONFLICT(date,session_id) DO UPDATE SET film_code=excluded.film_code,"
                    "film_label=excluded.film_label,start_minute=excluded.start_minute,"
                    "hall=excluded.hall,film_title=excluded.film_title",
                    (day, session_id.strip(), film_code, film_label, start, hall.strip(), film_title),
                )
                written += 1
            self._journal(db, actor or "local-operator", "set_schedule",
                          {"date": day, "screenings": written})
            return {"date": day, "written": written}

    # -- 查询 ---------------------------------------------------------------

    def query(self, payload: dict[str, Any], actor: Any = None) -> dict[str, Any]:
        with self.store.transaction() as db:
            return evaluate_query(db, payload)

    # -- 整期勘误切换 -------------------------------------------------------

    def _active_swap(self, db: Any, issue_code: str) -> Any:
        return db.execute(
            "SELECT * FROM program_swaps WHERE issue_code=? AND state IN (?,?,?) "
            "ORDER BY rowid DESC LIMIT 1",
            (issue_code, *SWAP_NON_TERMINAL),
        ).fetchone()

    def stage_swap(self, actor: str, payload: dict[str, Any]) -> dict[str, Any]:
        payload = payload if isinstance(payload, dict) else {}
        code = normalize_issue(_pick(payload, "issue", "issue_code", "刊期"))
        reason = str(_pick(payload, "reason", "note", "原因") or "")[:300]
        with self.store.transaction(write=True) as db:
            issue = get_issue(db, code)
            if issue is None:
                raise Missing(f"尚未登记的场刊期数：{code}；整期勘误前请先登记该期")
            if self._active_swap(db, code) is not None:
                raise Conflict(f"{code} 已有未完成的勘误切换，请先完成、中断恢复或放弃")
            current, old_version = active_mapping(db, code)

            full = payload.get("mapping")
            corrections = payload.get("corrections")
            target: dict[str, dict[str, str]]
            if full is not None:
                if not isinstance(full, dict) or not full:
                    raise BusinessError("mapping 必须是非空的 {片名: 归属} 对象")
                target = {}
                for raw_title, raw_attr in full.items():
                    title = normalize_title(raw_title)
                    fcode, flabel = normalize_film(
                        raw_attr if not isinstance(raw_attr, dict)
                        else _pick(raw_attr, "film", "code"),
                        raw_attr.get("label") if isinstance(raw_attr, dict) else None,
                    )
                    target[title] = {"film": fcode, "label": flabel}
            elif corrections is not None:
                if not isinstance(corrections, dict) or not corrections:
                    raise BusinessError("corrections 必须是非空的 {片名: 新归属} 对象")
                target = {k: dict(v) for k, v in current.items()}
                for raw_title, raw_attr in corrections.items():
                    title = normalize_title(raw_title)
                    fcode, flabel = normalize_film(
                        raw_attr if not isinstance(raw_attr, dict)
                        else _pick(raw_attr, "film", "code"),
                        raw_attr.get("label") if isinstance(raw_attr, dict) else None,
                    )
                    target[title] = {"film": fcode, "label": flabel}
            else:
                raise BusinessError("勘误需要 mapping（更正后整期归属）或 corrections（局部更正）")

            removals = payload.get("remove") or []
            if isinstance(removals, list):
                for raw_title in removals:
                    target.pop(normalize_title(raw_title), None)
            if not target:
                raise BusinessError("更正后的整期归属不能为空")

            swap_id = payload.get("swap_id")
            if swap_id is not None:
                swap_id = str(swap_id).strip()
                if not re.fullmatch(r"[A-Za-z0-9_-]{4,80}", swap_id):
                    raise BusinessError("swap_id 需为 4–80 位字母、数字、_-")
                if db.execute("SELECT 1 FROM program_swaps WHERE swap_id=?", (swap_id,)).fetchone():
                    raise Conflict(f"swap_id 已存在：{swap_id}")
            else:
                swap_id = f"SW-{uuid.uuid4().hex[:12]}"

            target_version = self._snapshot(db, code, target, "erratum", actor or "", reason)
            db.execute(
                "INSERT INTO program_swaps(swap_id,issue_code,old_version,target_version,state,"
                "total,applied,actor,reason) VALUES (?,?,?,?,?,?,?,?,?)",
                (swap_id, code, old_version, target_version, SWAP_STAGED,
                 len(target), 0, actor or "", reason),
            )
            self._journal(db, actor or "local-operator", "swap_stage",
                          {"swap_id": swap_id, "issue": code, "old_version": old_version,
                           "target_version": target_version, "titles": sorted(target)})
            return {"swap_id": swap_id, "issue": code, "state": SWAP_STAGED,
                    "old_version": old_version, "target_version": target_version,
                    "total": len(target), "applied": 0, "mapping": target}

    def advance_swap(self, actor: str, payload: dict[str, Any]) -> dict[str, Any]:
        swap_id = _require_swap_id(payload)
        steps = _pick(payload, "steps", "step", default=1)
        if type(steps) is not int or not 0 <= steps <= 10000:
            raise BusinessError("steps 必须是 0–10000 的整数")
        with self.store.transaction(write=True) as db:
            swap = _get_swap(db, swap_id)
            if swap["state"] in SWAP_TERMINAL:
                raise Conflict(f"切换已结束（{swap['state']}），不能推进")
            increment = max(1, steps) if steps else 0
            applied = min(swap["total"], swap["applied"] + increment)
            db.execute(
                "UPDATE program_swaps SET state=?, applied=?, updated_at=CURRENT_TIMESTAMP WHERE swap_id=?",
                (SWAP_SWAPPING, applied, swap_id),
            )
            active = db.execute(
                "SELECT version FROM program_issue_active WHERE issue_code=?", (swap["issue_code"],)
            ).fetchone()
            self._journal(db, actor or "local-operator", "swap_step",
                          {"swap_id": swap_id, "applied": applied, "total": swap["total"]})
            return self._swap_progress(db, swap_id, active_version=active["version"] if active else 0)

    def interrupt_swap(self, actor: str, payload: dict[str, Any]) -> dict[str, Any]:
        swap_id = _require_swap_id(payload)
        with self.store.transaction(write=True) as db:
            swap = _get_swap(db, swap_id)
            if swap["state"] in SWAP_TERMINAL:
                raise Conflict(f"切换已结束（{swap['state']}），无需中断")
            db.execute(
                "UPDATE program_swaps SET state=?, updated_at=CURRENT_TIMESTAMP WHERE swap_id=?",
                (SWAP_INTERRUPTED, swap_id),
            )
            active = db.execute(
                "SELECT version FROM program_issue_active WHERE issue_code=?", (swap["issue_code"],)
            ).fetchone()
            self._journal(db, actor or "local-operator", "swap_interrupt",
                          {"swap_id": swap_id, "issue": swap["issue_code"],
                           "applied": swap["applied"], "active_version": active["version"] if active else 0})
            return self._swap_progress(db, swap_id, active_version=active["version"] if active else 0)

    def resume_swap(self, actor: str, payload: dict[str, Any]) -> dict[str, Any]:
        swap_id = _require_swap_id(payload)
        with self.store.transaction(write=True) as db:
            swap = _get_swap(db, swap_id)
            if swap["state"] != SWAP_INTERRUPTED:
                raise Conflict(f"只有中断中的切换可以恢复，当前状态：{swap['state']}")
            db.execute(
                "UPDATE program_swaps SET state=?, updated_at=CURRENT_TIMESTAMP WHERE swap_id=?",
                (SWAP_SWAPPING, swap_id),
            )
            self._journal(db, actor or "local-operator", "swap_resume", {"swap_id": swap_id})
            return self._swap_progress(db, swap_id)

    def complete_swap(self, actor: str, payload: dict[str, Any]) -> dict[str, Any]:
        swap_id = _require_swap_id(payload)
        with self.store.transaction(write=True) as db:
            swap = _get_swap(db, swap_id)
            if swap["state"] in SWAP_TERMINAL:
                raise Conflict(f"切换已结束（{swap['state']}）")
            target_row = db.execute(
                "SELECT mapping,checksum FROM program_issue_versions "
                "WHERE issue_code=? AND version=?",
                (swap["issue_code"], swap["target_version"]),
            ).fetchone()
            if target_row is None or digest(load(target_row["mapping"])) != target_row["checksum"]:
                raise Conflict("勘误快照校验失败，拒绝切换")
            target = load(target_row["mapping"])

            # 整期归属以更正快照为准：替换台账全部条目（历史版本仍可审计）。
            db.execute("DELETE FROM program_entries WHERE issue_code=?", (swap["issue_code"],))
            next_sequence = db.execute(
                "SELECT COALESCE(MAX(sequence),0)+1 AS n FROM program_entries"
            ).fetchone()["n"]
            for index, (title, attr) in enumerate(sorted(target.items())):
                db.execute(
                    "INSERT INTO program_entries(issue_code,title,film_code,film_label,sequence) "
                    "VALUES (?,?,?,?,?)",
                    (swap["issue_code"], title, attr["film"], attr.get("label", attr["film"]),
                     next_sequence + index),
                )
            # 唯一的查询可见性切换点：原子推进生效指针。
            db.execute(
                "INSERT INTO program_issue_active(issue_code,version,swap_id) VALUES (?,?,?) "
                "ON CONFLICT(issue_code) DO UPDATE SET version=excluded.version, swap_id=excluded.swap_id",
                (swap["issue_code"], swap["target_version"], swap_id),
            )
            db.execute(
                "UPDATE program_swaps SET state=?, applied=total, updated_at=CURRENT_TIMESTAMP WHERE swap_id=?",
                (SWAP_COMPLETED, swap_id),
            )
            self._journal(db, actor or "local-operator", "swap_complete",
                          {"swap_id": swap_id, "issue": swap["issue_code"],
                           "old_version": swap["old_version"], "target_version": swap["target_version"],
                           "titles": sorted(target)})
            return {"swap_id": swap_id, "issue": swap["issue_code"], "state": SWAP_COMPLETED,
                    "old_version": swap["old_version"], "version": swap["target_version"],
                    "mapping": target}

    def abort_swap(self, actor: str, payload: dict[str, Any]) -> dict[str, Any]:
        swap_id = _require_swap_id(payload)
        with self.store.transaction(write=True) as db:
            swap = _get_swap(db, swap_id)
            if swap["state"] in SWAP_TERMINAL:
                raise Conflict(f"切换已结束（{swap['state']}），不能放弃")
            db.execute(
                "UPDATE program_swaps SET state=?, updated_at=CURRENT_TIMESTAMP WHERE swap_id=?",
                (SWAP_ABORTED, swap_id),
            )
            self._journal(db, actor or "local-operator", "swap_abort",
                          {"swap_id": swap_id, "issue": swap["issue_code"],
                           "old_version": swap["old_version"]})
            return self._swap_progress(db, swap_id)

    def _swap_progress(self, db: Any, swap_id: str, active_version: int | None = None) -> dict[str, Any]:
        swap = _get_swap(db, swap_id)
        if active_version is None:
            active = db.execute(
                "SELECT version FROM program_issue_active WHERE issue_code=?", (swap["issue_code"],)
            ).fetchone()
            active_version = active["version"] if active else 0
        return {
            "swap_id": swap_id,
            "issue": swap["issue_code"],
            "state": swap["state"],
            "applied": swap["applied"],
            "total": swap["total"],
            "old_version": swap["old_version"],
            "target_version": swap["target_version"],
            "active_version": active_version,
            "queries_serve": "old_version" if active_version == swap["old_version"] else "new_version",
        }

    # -- 统一分派（CLI / HTTP） --------------------------------------------

    def dispatch(self, action: str, payload: dict[str, Any], actor: str = "local-operator") -> dict[str, Any]:
        action = (action or "").strip().lower()
        if action == "query":
            return self.query(payload)
        if action == "register":
            return self.register(actor, payload)
        if action == "schedule":
            return self.set_schedule(actor, payload)
        if action == "complete":
            return self.mark_complete(actor, payload)
        if action == "seed":
            return self.seed_scenario(actor, _pick(payload or {}, "date", "day"))
        if action == "status":
            return self.status()
        if action == "swap":
            kind = str((payload or {}).get("action", "stage")).strip().lower()
            table = {
                "stage": self.stage_swap,
                "step": self.advance_swap,
                "advance": self.advance_swap,
                "interrupt": self.interrupt_swap,
                "resume": self.resume_swap,
                "complete": self.complete_swap,
                "abort": self.abort_swap,
            }
            if kind not in table:
                raise BusinessError(f"未知勘误动作：{kind}（stage/step/interrupt/resume/complete/abort）")
            return table[kind](actor, payload)
        raise BusinessError(f"未知场刊动作：{action}")

    def dispatch_idempotent(self, actor: str, action: str, payload: dict[str, Any], key: str) -> dict[str, Any]:
        """带幂等键的变更分派（复用 requests 回执表）。"""
        from app.journal import once

        with self.store.transaction(write=True) as db:
            def apply() -> dict[str, Any]:
                action_norm = action.strip().lower()
                if action_norm == "register":
                    return self._register_tx(db, actor, payload)
                if action_norm == "schedule":
                    return self._schedule_tx(db, actor, payload)
                if action_norm == "complete":
                    code = normalize_issue(_pick(payload, "issue", "issue_code", "刊期"))
                    issue = get_issue(db, code)
                    if issue is None:
                        raise Missing(f"尚未登记的场刊期数：{code}")
                    db.execute("UPDATE program_issues SET complete=1 WHERE issue_code=?", (code,))
                    self._journal(db, actor, "mark_complete", {"issue": code})
                    return {"issue": _issue_view(get_issue(db, code)), "complete": True}
                if action_norm == "swap":
                    kind = str(payload.get("action", "stage")).strip().lower()
                    return self._swap_dispatch_tx(db, actor, kind, payload)
                raise BusinessError(f"未知场刊变更动作：{action}")

            return once(db, actor, key, f"programs.{action}", payload, apply)

    def _schedule_tx(self, db: Any, actor: str, payload: dict[str, Any]) -> dict[str, Any]:
        # 与 set_schedule 相同的校验与写入，但复用调用方事务。
        day = normalize_date(_pick(payload, "date", "day", "日期"))
        rows = _pick(payload, "screenings", "sessions", "场次")
        if not isinstance(rows, list) or not rows:
            raise BusinessError("screenings 必须是非空数组")
        if payload.get("replace") is True:
            db.execute("DELETE FROM program_screenings WHERE date=?", (day,))
        written = 0
        for index, row in enumerate(rows):
            if not isinstance(row, dict):
                raise BusinessError("每条场次必须是对象")
            film_code, film_label = normalize_film(
                _pick(row, "film", "movie", "影片"), _pick(row, "film_label", "film_name"))
            start = _pick(row, "start_minute", "start", "开场分钟")
            if type(start) is not int or not 0 <= start <= 1439:
                raise BusinessError("start_minute 必须是 0–1439 的整数")
            session_id = _pick(row, "session_id", "id", "场次号") or f"{film_code}-{start:04d}-{index}"
            hall = _pick(row, "hall", "厅", "放映厅") or ""
            film_title = _pick(row, "film_title", "title_film") or ""
            db.execute(
                "INSERT INTO program_screenings(date,session_id,film_code,film_label,"
                "start_minute,hall,film_title) VALUES (?,?,?,?,?,?,?) "
                "ON CONFLICT(date,session_id) DO UPDATE SET film_code=excluded.film_code,"
                "film_label=excluded.film_label,start_minute=excluded.start_minute,"
                "hall=excluded.hall,film_title=excluded.film_title",
                (day, str(session_id).strip(), film_code, film_label, start, str(hall).strip(), film_title),
            )
            written += 1
        self._journal(db, actor, "set_schedule", {"date": day, "screenings": written})
        return {"date": day, "written": written}

    def _swap_dispatch_tx(self, db: Any, actor: str, kind: str, payload: dict[str, Any]) -> dict[str, Any]:
        # 幂等包装内复用同一事务；各 swap 方法本身开事务，故这里内联核心状态机。
        swap_id = _require_swap_id(payload) if kind != "stage" else str(
            payload.get("swap_id") or f"SW-{uuid.uuid4().hex[:12]}")
        if kind == "stage":
            return self._stage_swap_tx(db, actor, payload)
        swap = _get_swap(db, swap_id)
        if kind == "step":
            steps = _pick(payload, "steps", "step", default=1)
            if type(steps) is not int or not 0 <= steps <= 10000:
                raise BusinessError("steps 必须是 0–10000 的整数")
            if swap["state"] in SWAP_TERMINAL:
                raise Conflict(f"切换已结束（{swap['state']}），不能推进")
            increment = max(1, steps) if steps else 0
            applied = min(swap["total"], swap["applied"] + increment)
            db.execute("UPDATE program_swaps SET state=?, applied=?, updated_at=CURRENT_TIMESTAMP WHERE swap_id=?",
                       (SWAP_SWAPPING, applied, swap_id))
        elif kind == "interrupt":
            if swap["state"] in SWAP_TERMINAL:
                raise Conflict(f"切换已结束（{swap['state']}），无需中断")
            db.execute("UPDATE program_swaps SET state=?, updated_at=CURRENT_TIMESTAMP WHERE swap_id=?",
                       (SWAP_INTERRUPTED, swap_id))
        elif kind == "resume":
            if swap["state"] != SWAP_INTERRUPTED:
                raise Conflict(f"只有中断中的切换可以恢复，当前状态：{swap['state']}")
            db.execute("UPDATE program_swaps SET state=?, updated_at=CURRENT_TIMESTAMP WHERE swap_id=?",
                       (SWAP_SWAPPING, swap_id))
        elif kind == "complete":
            if swap["state"] in SWAP_TERMINAL:
                raise Conflict(f"切换已结束（{swap['state']}）")
            target_row = db.execute(
                "SELECT mapping,checksum FROM program_issue_versions WHERE issue_code=? AND version=?",
                (swap["issue_code"], swap["target_version"])).fetchone()
            if target_row is None or digest(load(target_row["mapping"])) != target_row["checksum"]:
                raise Conflict("勘误快照校验失败，拒绝切换")
            target = load(target_row["mapping"])
            db.execute("DELETE FROM program_entries WHERE issue_code=?", (swap["issue_code"],))
            next_sequence = db.execute("SELECT COALESCE(MAX(sequence),0)+1 AS n FROM program_entries").fetchone()["n"]
            for index, (title, attr) in enumerate(sorted(target.items())):
                db.execute(
                    "INSERT INTO program_entries(issue_code,title,film_code,film_label,sequence) "
                    "VALUES (?,?,?,?,?)",
                    (swap["issue_code"], title, attr["film"], attr.get("label", attr["film"]),
                     next_sequence + index))
            db.execute(
                "INSERT INTO program_issue_active(issue_code,version,swap_id) VALUES (?,?,?) "
                "ON CONFLICT(issue_code) DO UPDATE SET version=excluded.version, swap_id=excluded.swap_id",
                (swap["issue_code"], swap["target_version"], swap_id))
            db.execute("UPDATE program_swaps SET state=?, applied=total, updated_at=CURRENT_TIMESTAMP WHERE swap_id=?",
                       (SWAP_COMPLETED, swap_id))
            self._journal(db, actor, "swap_complete",
                          {"swap_id": swap_id, "issue": swap["issue_code"],
                           "old_version": swap["old_version"], "target_version": swap["target_version"]})
            return {"swap_id": swap_id, "issue": swap["issue_code"], "state": SWAP_COMPLETED,
                    "old_version": swap["old_version"], "version": swap["target_version"], "mapping": target}
        elif kind == "abort":
            if swap["state"] in SWAP_TERMINAL:
                raise Conflict(f"切换已结束（{swap['state']}），不能放弃")
            db.execute("UPDATE program_swaps SET state=?, updated_at=CURRENT_TIMESTAMP WHERE swap_id=?",
                       (SWAP_ABORTED, swap_id))
        else:
            raise BusinessError(f"未知勘误动作：{kind}")
        self._journal(db, actor, f"swap_{kind}", {"swap_id": swap_id, "issue": swap["issue_code"]})
        active = db.execute("SELECT version FROM program_issue_active WHERE issue_code=?",
                            (swap["issue_code"],)).fetchone()
        return self._swap_progress(db, swap_id, active_version=active["version"] if active else 0)

    def _stage_swap_tx(self, db: Any, actor: str, payload: dict[str, Any]) -> dict[str, Any]:
        # 与 stage_swap 同逻辑但复用调用方事务（幂等路径）。
        code = normalize_issue(_pick(payload, "issue", "issue_code", "刊期"))
        reason = str(_pick(payload, "reason", "note", "原因") or "")[:300]
        issue = get_issue(db, code)
        if issue is None:
            raise Missing(f"尚未登记的场刊期数：{code}；整期勘误前请先登记该期")
        if self._active_swap(db, code) is not None:
            raise Conflict(f"{code} 已有未完成的勘误切换，请先完成、中断恢复或放弃")
        current, old_version = active_mapping(db, code)
        full = payload.get("mapping")
        corrections = payload.get("corrections")
        if full is not None:
            if not isinstance(full, dict) or not full:
                raise BusinessError("mapping 必须是非空的 {片名: 归属} 对象")
            target = {}
            for raw_title, raw_attr in full.items():
                title = normalize_title(raw_title)
                fcode, flabel = normalize_film(
                    raw_attr if not isinstance(raw_attr, dict) else _pick(raw_attr, "film", "code"),
                    raw_attr.get("label") if isinstance(raw_attr, dict) else None)
                target[title] = {"film": fcode, "label": flabel}
        elif corrections is not None:
            if not isinstance(corrections, dict) or not corrections:
                raise BusinessError("corrections 必须是非空的 {片名: 新归属} 对象")
            target = {k: dict(v) for k, v in current.items()}
            for raw_title, raw_attr in corrections.items():
                title = normalize_title(raw_title)
                fcode, flabel = normalize_film(
                    raw_attr if not isinstance(raw_attr, dict) else _pick(raw_attr, "film", "code"),
                    raw_attr.get("label") if isinstance(raw_attr, dict) else None)
                target[title] = {"film": fcode, "label": flabel}
        else:
            raise BusinessError("勘误需要 mapping（更正后整期归属）或 corrections（局部更正）")
        for raw_title in payload.get("remove") or []:
            target.pop(normalize_title(raw_title), None)
        if not target:
            raise BusinessError("更正后的整期归属不能为空")
        swap_id = str(payload.get("swap_id") or f"SW-{uuid.uuid4().hex[:12]}").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{4,80}", swap_id):
            raise BusinessError("swap_id 需为 4–80 位字母、数字、_-")
        if db.execute("SELECT 1 FROM program_swaps WHERE swap_id=?", (swap_id,)).fetchone():
            raise Conflict(f"swap_id 已存在：{swap_id}")
        target_version = self._snapshot(db, code, target, "erratum", actor or "", reason)
        db.execute(
            "INSERT INTO program_swaps(swap_id,issue_code,old_version,target_version,state,"
            "total,applied,actor,reason) VALUES (?,?,?,?,?,?,?,?,?)",
            (swap_id, code, old_version, target_version, SWAP_STAGED, len(target), 0, actor or "", reason))
        self._journal(db, actor or "local-operator", "swap_stage",
                      {"swap_id": swap_id, "issue": code, "old_version": old_version,
                       "target_version": target_version, "titles": sorted(target)})
        return {"swap_id": swap_id, "issue": code, "state": SWAP_STAGED,
                "old_version": old_version, "target_version": target_version,
                "total": len(target), "applied": 0, "mapping": target}

    # -- 标准样例与叙事自检 --------------------------------------------------

    def seed_scenario(self, actor: str = "seed", day: str | None = None) -> dict[str, Any]:
        """载入《潮声》春刊→甲片、夏刊→乙片、今日仅乙片有场的标准基线。"""
        day = normalize_date(day)
        with self.store.transaction(write=True) as db:
            if get_issue(db, SPRING) is not None and get_issue(db, SUMMER) is not None:
                return {"created": False, "date": day,
                        "message": "场刊样例已存在，未覆盖既有登记或勘误"}
        self.set_schedule(actor, {
            "date": day,
            "screenings": [
                {"session_id": "B-1400", "film": "B", "film_label": "乙片",
                 "start_minute": 840, "hall": "一号厅", "film_title": "乙片"},
                {"session_id": "B-1930", "film": "B", "film_label": "乙片",
                 "start_minute": 1170, "hall": "二号厅", "film_title": "乙片"},
            ],
        })
        self.register(actor, {
            "issue": {"code": SPRING, "label": "春刊", "order": 1,
                      "expected_titles": ["潮声"]},
            "entries": [{"title": "《潮声》", "film": "甲片"}],
        })
        self.register(actor, {
            "issue": {"code": SUMMER, "label": "夏刊", "order": 2,
                      "expected_titles": ["潮声"]},
            "entries": [{"title": "潮声", "film": "乙"}],
        })
        return {"created": True, "date": day,
                "issue_mapping": {"spring": {"潮声": "甲片"}, "summer": {"潮声": "乙片"}},
                "screenings_today": ["乙片 14:00 一号厅", "乙片 19:30 二号厅"],
                "note": "今日甲片无场；只报片名会要求补报刊期。"}


def _require_swap_id(payload: dict[str, Any]) -> str:
    swap_id = (payload or {}).get("swap_id")
    if not isinstance(swap_id, str) or not swap_id.strip():
        raise BusinessError("swap_id 不能为空")
    return swap_id.strip()


def _get_swap(db: Any, swap_id: str) -> Any:
    swap = db.execute("SELECT * FROM program_swaps WHERE swap_id=?", (swap_id,)).fetchone()
    if swap is None:
        raise Missing(f"找不到勘误切换：{swap_id}")
    return swap


# 便于不同导入习惯使用的别名
ProgramGuide = ProgramService
ProgramCatalog = ProgramService
Programs = ProgramService


def demo_report(day: str = "2026-12-06") -> dict[str, Any]:
    """在临时库中完整演练题面五条规则，返回逐步判定报告（CLI programs-demo）。"""
    import tempfile

    steps: list[dict[str, Any]] = []

    def record(step: str, rule: str, result: dict[str, Any], ok: bool, detail: str = "") -> None:
        steps.append({"step": step, "rule": rule, "pass": bool(ok), "detail": detail,
                      "status": result.get("status"), "reason": result.get("reason"),
                      "answer": result.get("answer")})

    with tempfile.TemporaryDirectory(prefix="program-demo-") as tmp:
        guide = ProgramService(Store(Path(tmp) / "programs.sqlite3"))
        guide.set_schedule("demo", {"date": day, "screenings": [
            {"session_id": "B-1400", "film": "B", "start_minute": 840, "hall": "一号厅"},
            {"session_id": "B-1930", "film": "B", "start_minute": 1170, "hall": "二号厅"},
        ]})

        # 夏刊先登记、录齐；春刊仅登记刊期与应录清单，尚未录入条目。
        guide.register("demo", {"issue": {"code": SUMMER, "label": "夏刊", "order": 2,
                                          "expected_titles": ["潮声"]},
                               "entries": [{"title": "潮声", "film": "乙片"}]})
        guide.register("demo", {"issue": {"code": SPRING, "label": "春刊", "order": 1,
                                          "expected_titles": ["潮声", "春讯"]}})

        r1 = guide.query({"title": "潮声", "date": day})
        record("1. 春刊未录齐时只报片名", "不得把夏刊唯一命中当定论", r1,
               r1["status"] == CLARIFICATION and r1["reason"] == "registration_incomplete"
               and len(r1["options"]) == 1 and r1["options"][0]["film"]["code"] == "B",
               "唯一命中为夏刊→乙片，但返回澄清而非乙片有场")

        r2 = guide.query({"issue": "夏刊", "title": "《潮声》", "date": day})
        record("2. 持夏刊照常查询", "明确刊期按该期归属找场", r2,
               r2["status"] == SCREENING and r2["film"]["code"] == "B"
               and r2["screening_count"] == 2,
               "夏刊《潮声》→乙片，今日两场")

        # 晚到的春刊记录照刊期认片：此时录入春刊《潮声》→甲片（整期仍差《春讯》）。
        guide.register("demo", {"issue": SPRING, "entries": [{"title": "《潮声》", "film": "甲片"}]})
        r3 = guide.query({"issue": "春刊", "title": "潮声", "date": day})
        record("3. 报春刊查《潮声》", "春刊指甲片；今日只有乙片放映→甲片无场", r3,
               r3["status"] == NO_SCREENING and r3["film"]["code"] == "A"
               and "甲片" in r3["answer"] and "无场" in r3["answer"],
               r3["answer"])

        r4 = guide.query({"title": "潮声", "date": day})
        record("4. 只报片名（两期归属已现冲突）", "先分清是哪部", r4,
               r4["status"] == CLARIFICATION and r4["reason"] == "ambiguous_attribution"
               and {c["film"]["code"] for c in r4["options"]} == {"A", "B"},
               "澄清并列出春刊甲片/夏刊乙片两个选项")

        guide.register("demo", {"issue": SPRING,
                                 "entries": [{"title": "春讯", "film": "甲片"}]})
        r5 = guide.query({"title": "潮声", "date": day})
        record("5. 春刊录齐后只报片名", "归属冲突仍需分清刊期", r5,
               r5["status"] == CLARIFICATION and r5["reason"] == "ambiguous_attribution",
               "录齐只解决覆盖完整性，不消除跨期归属冲突")

        swap = guide.stage_swap("demo", {
            "issue": SPRING, "swap_id": "SW-DEMO-ERRATUM-01",
            "reason": "春刊整期勘误：《潮声》《春讯》更正为乙片归属",
            "mapping": {"潮声": {"film": "B", "label": "乙片"},
                        "春讯": {"film": "B", "label": "乙片"}},
        })
        guide.advance_swap("demo", {"swap_id": swap["swap_id"], "steps": 1})
        r6 = guide.query({"issue": SPRING, "title": "潮声", "date": day})
        prog = guide.status()["swaps"][0]
        record("6. 勘误换到一半", "旧版查询结果保留", r6,
               r6["status"] == NO_SCREENING and r6["film"]["code"] == "A"
               and prog["state"] == SWAP_SWAPPING and prog["applied"] == 1,
               "切换进度 1/2，生效指针仍指向旧版本")

        guide.interrupt_swap("demo", {"swap_id": swap["swap_id"]})
        r7 = guide.query({"issue": SPRING, "title": "春讯", "date": day})
        record("7. 勘误中断后", "旧版查询结果不变", r7,
               r7["status"] == NO_SCREENING and r7["film"]["code"] == "A",
               "中断状态下查询仍读旧快照（春讯→甲片无场）")

        done = guide.complete_swap("demo", {"swap_id": swap["swap_id"]})
        r8 = guide.query({"issue": SPRING, "title": "潮声", "date": day})
        r9 = guide.query({"issue": SPRING, "title": "春讯", "date": day})
        r10 = guide.query({"title": "潮声", "date": day})
        record("8. 换完后春刊每个片名按更正归属找场", "原子切换完成", r8,
               done["state"] == SWAP_COMPLETED and r8["status"] == SCREENING
               and r8["film"]["code"] == "B" and r9["status"] == SCREENING
               and r9["film"]["code"] == "B",
               "春刊《潮声》《春讯》均改按乙片，各有两场")
        record("9. 换完后只报片名", "两期更正后归属一致→可定论", r10,
               r10["status"] == SCREENING and r10["film"]["code"] == "B",
               "春刊勘误后与夏刊一致，片名查询直接给出乙片场")

    passed = sum(1 for step in steps if step["pass"])
    return {"date": day, "total": len(steps), "passed": passed,
            "passed_all": passed == len(steps), "steps": steps}
