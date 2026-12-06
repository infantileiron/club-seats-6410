import argparse
import os

from app.domain.contracts import PROFILE


def parser():
    root = argparse.ArgumentParser(prog="python3 -m app", description=PROFILE["summary"])
    root.add_argument("--db", default=os.environ.get("CATALOG_DB", "data/catalog.sqlite3"),
                      help="SQLite state file")
    root.add_argument("--actor", default="local-operator")
    root.add_argument("--role", choices=("editor", "publisher", "viewer"), default="publisher")
    commands = root.add_subparsers(dest="command", required=True)
    for name, help_text in {
        "seed": "Load the local sample data", "profile": "Print fields and operation names",
        "demo": "Run the sample catalog and query cases", "status": "Check database and active generation",
        "releases": "Inspect release and policy history",
    }.items():
        commands.add_parser(name, help=help_text)
    search = commands.add_parser("search", help="Run a query from JSON")
    search.add_argument("input")
    search.add_argument("--observe", action="store_true")
    preview = commands.add_parser("preview", help="Preview a staged policy on a draft snapshot")
    preview.add_argument("input")
    for name in ("ingest", "stage", "publish", "rollback", "operate"):
        edit = commands.add_parser(name, help="Apply a versioned JSON change")
        edit.add_argument("input")
        edit.add_argument("--key", required=True, help="Retry key, unique per actor")
    responses = commands.add_parser("feedback", help="Record feedback on a visible result")
    responses.add_argument("input")
    metrics = commands.add_parser("measurements", help="Read indicators for a released version")
    metrics.add_argument("generation", type=int)
    changes = commands.add_parser("deltas", help="Page through staged change metadata")
    changes.add_argument("--after", type=int, default=0)
    changes.add_argument("--ceiling", type=int)
    changes.add_argument("--limit", type=int, default=25)
    events = commands.add_parser("audit", help="Read the mutation trail")
    events.add_argument("--after", type=int, default=0)
    serve = commands.add_parser("serve", help="Start the standard-library HTTP service")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", default=8000, type=int)
    serve.add_argument("--seed", action="store_true")

    # 场刊（期数→片名→影片归属→今日场次）子命令
    programs = commands.add_parser("programs", help="场刊查询/登记/勘误统一入口（JSON 内 action 选择）")
    programs.add_argument("input", nargs="?", help="JSON 文件，或 - 从标准输入读取")
    programs.add_argument("--key", help="幂等键（变更重放）")
    program_commands = {
        "programs-demo": ("在临时库演练全部场刊规则并输出判定报告", False, False),
        "programs-status": ("查看刊期录齐状态、生效版本与勘误切换", False, False),
        "programs-seed": ("载入《潮声》春刊甲片/夏刊乙片标准样例", True, False),
        "programs-query": ("查询今日场次：{issue?, title?, date?}", True, False),
        "programs-register": ("登记刊期声明与片名归属：{issue, entries[]}", True, True),
        "programs-schedule": ("录入某日各片场次：{date?, screenings[]}", True, True),
        "programs-complete": ("标记某期场刊录齐：{issue}", True, False),
        "programs-swap": ("整期勘误切换：JSON 内 action=stage/step/interrupt/resume/complete/abort", True, True),
    }
    for name, (help_text, needs_input, needs_key) in program_commands.items():
        parser_cmd = commands.add_parser(name, help=help_text)
        if needs_input:
            parser_cmd.add_argument("input", nargs="?", help="JSON 文件，或 - 从标准输入读取")
        if needs_key:
            parser_cmd.add_argument("--key", help="幂等键（同键同内容读回原结果）")
        if name == "programs-seed":
            parser_cmd.add_argument("--date", default=None, help="样例场次日期 YYYY-MM-DD（默认今天）")
        if name == "programs-swap":
            parser_cmd.add_argument(
                "--action", dest="swap_action",
                choices=("stage", "step", "interrupt", "resume", "complete", "abort"),
                help="勘误切换动作；也可在 JSON 的 action 字段给出")
    return root
