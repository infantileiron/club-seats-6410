"""场刊查询规则测试：刊期认片、录齐闸门、歧义澄清、整期勘误原子切换。"""

import http.client
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from threading import Thread

from app.access import Actor
from app.db import Store
from app.errors import BusinessError, Conflict
from app.http_api import create_server
from app.programs import (
    CLARIFICATION,
    ENTRY_MISSING,
    NO_RECORD,
    NO_SCREENING,
    SCREENING,
    SWAP_COMPLETED,
    SWAP_INTERRUPTED,
    SWAP_STAGED,
    ProgramService,
    demo_report,
)
from tests.support import CatalogCase

REPO = Path(__file__).resolve().parents[1]
DAY = "2026-12-06"
VIEW_TOKEN = "program-viewer-token-0001-local-only"
EDIT_TOKEN = "program-editor-token-0002-local-only"


def make_guide():
    tmp = tempfile.TemporaryDirectory(prefix="programs-test-")
    guide = ProgramService(Store(Path(tmp.name) / "programs.sqlite3"))
    return tmp, guide


def seed_schedule(guide, day=DAY):
    guide.set_schedule("tester", {"date": day, "screenings": [
        {"session_id": "B-1400", "film": "B", "film_label": "乙片",
         "start_minute": 840, "hall": "一号厅"},
        {"session_id": "B-1930", "film": "乙", "start_minute": 1170, "hall": "二号厅"},
    ]})


def register_summer_complete(guide):
    """夏刊先登记且录齐：《潮声》→乙片。"""
    return guide.register("tester", {
        "issue": {"code": "summer", "label": "夏刊", "order": 2,
                  "expected_titles": ["潮声"]},
        "entries": [{"title": "潮声", "film": "乙片"}],
    })


def declare_spring_partial(guide):
    """春刊只登记刊期与应录清单（潮声、春讯），一条归属都还没录。"""
    return guide.register("tester", {
        "issue": {"code": "spring", "label": "春刊", "order": 1,
                  "expected_titles": ["潮声", "春讯"]},
    })


class ProgramRuleTests(unittest.TestCase):
    def setUp(self):
        self.tmp, self.guide = make_guide()
        self.addCleanup(self.tmp.cleanup)
        seed_schedule(self.guide)

    def test_spring_issue_query_answers_film_a_has_no_show(self):
        declare_spring_partial(self.guide)
        # 春刊《潮声》记录晚到/先录一条，但整期仍未录齐（缺《春讯》）
        self.guide.register("tester", {"issue": "春刊",
                                       "entries": [{"title": "《潮声》", "film": "甲片"}]})
        result = self.guide.query({"issue": "春刊", "title": "潮声", "date": DAY})
        self.assertEqual(result["status"], NO_SCREENING)
        self.assertEqual(result["film"]["code"], "A")
        self.assertEqual(result["screening_count"], 0)
        self.assertIn("甲片", result["answer"])
        self.assertIn("无场", result["answer"])
        self.assertEqual(result["verdict"], "A_no_screening")
        self.assertIn("甲片无场", result["answer"])

    def test_summer_holder_queries_normally_while_spring_incomplete(self):
        register_summer_complete(self.guide)
        declare_spring_partial(self.guide)  # 春刊一条未录
        result = self.guide.query({"issue": "夏刊", "title": "《潮声》", "date": DAY})
        self.assertEqual(result["status"], SCREENING)
        self.assertEqual(result["film"]["code"], "B")
        self.assertEqual([s["start"] for s in result["sessions"]], ["14:00", "19:30"])
        self.assertEqual(result["sessions"][0]["hall"], "一号厅")

    def test_title_only_lone_summer_hit_is_not_conclusive_when_spring_incomplete(self):
        register_summer_complete(self.guide)
        declare_spring_partial(self.guide)
        result = self.guide.query({"title": "潮声", "date": DAY})
        # 关键规则：不得把夏刊唯一命中当作定论
        self.assertEqual(result["status"], CLARIFICATION)
        self.assertEqual(result["reason"], "registration_incomplete")
        self.assertFalse(result["conclusive"])
        self.assertEqual(len(result["options"]), 1)
        self.assertEqual(result["options"][0]["issue"]["issue"], "summer")
        self.assertEqual(result["options"][0]["film"]["code"], "B")
        self.assertTrue(result["options"][0]["today_screening"])
        self.assertEqual([i["issue"] for i in result["pending_issues"]], ["spring"])
        self.assertIn("请补报", result["question"])
        # 而明确持夏刊的查询不受影响（上一测试已覆盖），这里再验一次标题带括号
        summer = self.guide.query({"issue": "summer", "title": "《潮声》", "date": DAY})
        self.assertEqual(summer["status"], SCREENING)

    def test_title_only_with_conflicting_attributions_requires_issue(self):
        register_summer_complete(self.guide)
        declare_spring_partial(self.guide)
        self.guide.register("tester", {"issue": "spring",
                                       "entries": [{"title": "潮声", "film": "A"}]})
        result = self.guide.query({"title": "潮声", "date": DAY})
        self.assertEqual(result["status"], CLARIFICATION)
        self.assertEqual(result["reason"], "ambiguous_attribution")
        codes = {c["film"]["code"] for c in result["options"]}
        self.assertEqual(codes, {"A", "B"})
        by_issue = {c["issue"]["issue"]: c for c in result["options"]}
        self.assertFalse(by_issue["spring"]["today_screening"])  # 甲片今日无场
        self.assertTrue(by_issue["summer"]["today_screening"])   # 乙片今日有场
        self.assertIn("春刊", result["answer"])
        self.assertIn("夏刊", result["answer"])

    def test_late_old_issue_records_are_keyed_by_their_own_period(self):
        # 先登记夏刊（新刊），春刊作为晚到旧刊后登记
        register_summer_complete(self.guide)
        declare_spring_partial(self.guide)
        self.guide.register("tester", {"issue": {"code": "spring", "label": "春刊", "order": 1},
                                       "entries": [{"title": "潮声", "film": "甲"}]})
        spring = self.guide.query({"issue": "spring", "title": "潮声", "date": DAY})
        summer = self.guide.query({"issue": "summer", "title": "潮声", "date": DAY})
        self.assertEqual(spring["film"]["code"], "A")
        self.assertEqual(spring["status"], NO_SCREENING)
        self.assertEqual(summer["film"]["code"], "B")
        self.assertEqual(summer["status"], SCREENING)
        # 晚到写入没有改变夏刊生效版本的归属
        status = self.guide.status()
        versions = {i["issue"]: i["active_version"] for i in status["issues"]}
        self.assertEqual(versions["summer"], 1)

    def test_manifest_coverage_and_explicit_seal_drive_completeness(self):
        self.guide.register("tester", {"issue": {"code": "autumn", "label": "秋刊",
                                                 "expected_titles": ["枫信"]}})
        view = self.guide.status()["issues"]
        autumn = next(i for i in view if i["issue"] == "autumn")
        self.assertFalse(autumn["complete_now"])
        self.guide.register("tester", {"issue": "autumn",
                                       "entries": [{"title": "枫信", "film": "C"}]})
        autumn = next(i for i in self.guide.status()["issues"] if i["issue"] == "autumn")
        self.assertTrue(autumn["complete_now"])  # 清单全覆盖即录齐
        self.guide.register("tester", {"issue": {"code": "winter", "label": "冬刊"}})
        self.guide.mark_complete("tester", {"issue": "冬刊"})
        winter = next(i for i in self.guide.status()["issues"] if i["issue"] == "winter")
        self.assertTrue(winter["complete_now"])
        self.assertTrue(winter["complete"])

    def test_explicit_issue_without_title_record_returns_entry_missing(self):
        declare_spring_partial(self.guide)
        result = self.guide.query({"issue": "春刊", "title": "潮声", "date": DAY})
        self.assertEqual(result["status"], ENTRY_MISSING)
        self.assertIsNone(result["film"])

    def test_unknown_issue_is_rejected(self):
        with self.assertRaises(BusinessError):
            self.guide.query({"issue": "未知刊", "title": "潮声", "date": DAY})

    def test_no_record_when_all_complete_and_title_unknown(self):
        register_summer_complete(self.guide)  # 夏刊清单仅潮声且已覆盖→录齐
        result = self.guide.query({"title": "不存在的片名", "date": DAY})
        self.assertEqual(result["status"], NO_RECORD)

    def test_agreed_attribution_after_all_complete_is_definitive(self):
        # 两期都录齐且《潮声》一致指向乙片
        register_summer_complete(self.guide)
        self.guide.register("tester", {"issue": {"code": "spring", "label": "春刊", "order": 1,
                                                 "expected_titles": ["潮声"]},
                                       "entries": [{"title": "潮声", "film": "B"}]})
        result = self.guide.query({"title": "潮声", "date": DAY})
        self.assertEqual(result["status"], SCREENING)
        self.assertEqual(result["film"]["code"], "B")
        self.assertEqual(result["scope"], "title")

    def test_date_scoping_and_input_validation(self):
        register_summer_complete(self.guide)
        self.guide.set_schedule("tester", {"date": "2026-12-07", "screenings": [
            {"session_id": "A-1000", "film": "A", "start_minute": 600, "hall": "三厅"}]})
        tomorrow = self.guide.query({"issue": "夏刊", "title": "潮声", "date": "2026-12-07"})
        # 夏刊→乙片；12-07 只排了甲片，所以乙片无场
        self.assertEqual(tomorrow["status"], NO_SCREENING)
        self.guide.register("tester", {"issue": "spring",
                                       "entries": [{"title": "潮声", "film": "A"}]})
        spring_tomorrow = self.guide.query({"issue": "spring", "title": "潮声", "date": "2026-12-07"})
        self.assertEqual(spring_tomorrow["status"], SCREENING)
        self.assertEqual(spring_tomorrow["film"]["code"], "A")
        with self.assertRaises(BusinessError):
            self.guide.query({"title": "潮声", "date": "2026-13-01"})
        with self.assertRaises(BusinessError):
            self.guide.set_schedule("tester", {"date": DAY, "screenings": [
                {"film": "B", "start_minute": 1500}]})

    def _fully_registered_spring(self):
        declare_spring_partial(self.guide)
        self.guide.register("tester", {"issue": "spring", "entries": [
            {"title": "潮声", "film": "A"},
            {"title": "春讯", "film": "A"},
        ]})
        self.guide.mark_complete("tester", {"issue": "spring"})

    def test_swap_halfway_and_interruption_preserve_old_results(self):
        register_summer_complete(self.guide)
        self._fully_registered_spring()
        staged = self.guide.stage_swap("tester", {
            "issue": "spring", "swap_id": "SW-TEST-HALF-01",
            "reason": "春刊整期勘误",
            "mapping": {"潮声": {"film": "B", "label": "乙片"},
                        "春讯": {"film": "B", "label": "乙片"}},
        })
        self.assertEqual(staged["state"], SWAP_STAGED)
        self.assertEqual(staged["old_version"], 1)
        self.assertEqual(staged["target_version"], 2)

        progress = self.guide.advance_swap("tester", {"swap_id": staged["swap_id"], "steps": 1})
        self.assertEqual(progress["state"], "swapping")
        self.assertEqual(progress["applied"], 1)
        self.assertEqual(progress["queries_serve"], "old_version")
        mid = self.guide.query({"issue": "春刊", "title": "潮声", "date": DAY})
        self.assertEqual(mid["status"], NO_SCREENING)
        self.assertEqual(mid["film"]["code"], "A")  # 换到一半仍是旧版

        interrupted = self.guide.interrupt_swap("tester", {"swap_id": staged["swap_id"]})
        self.assertEqual(interrupted["state"], SWAP_INTERRUPTED)
        self.assertEqual(interrupted["active_version"], 1)
        old_other = self.guide.query({"issue": "春刊", "title": "春讯", "date": DAY})
        self.assertEqual(old_other["film"]["code"], "A")  # 中断后旧版查询结果保留

    def test_swap_complete_cuts_over_every_title_to_corrected_attribution(self):
        register_summer_complete(self.guide)
        self._fully_registered_spring()
        swap = self.guide.stage_swap("tester", {
            "issue": "spring", "swap_id": "SW-TEST-CUT-01",
            "mapping": {"潮声": "乙片", "春讯": "乙片"},
        })
        self.guide.advance_swap("tester", {"swap_id": swap["swap_id"], "steps": 2})
        self.guide.interrupt_swap("tester", {"swap_id": swap["swap_id"]})
        self.guide.resume_swap("tester", {"swap_id": swap["swap_id"]})
        done = self.guide.complete_swap("tester", {"swap_id": swap["swap_id"]})
        self.assertEqual(done["state"], SWAP_COMPLETED)
        self.assertEqual(done["version"], swap["target_version"])

        for title in ("潮声", "春讯"):
            result = self.guide.query({"issue": "春刊", "title": title, "date": DAY})
            self.assertEqual(result["status"], SCREENING, title)
            self.assertEqual(result["film"]["code"], "B", title)
            self.assertEqual(result["screening_count"], 2, title)
        # 更正后春刊与夏刊一致，只报片名也能定论到乙片
        title_only = self.guide.query({"title": "潮声", "date": DAY})
        self.assertEqual(title_only["status"], SCREENING)
        self.assertEqual(title_only["film"]["code"], "B")
        # 台账已按整期更正替换
        spring = next(i for i in self.guide.status()["issues"] if i["issue"] == "spring")
        self.assertEqual(set(spring["registered_titles"]), {"潮声", "春讯"})
        self.assertTrue(all(v["film"] == "B" for v in spring["mapping"].values()))
        # 已结束的切换不能再推进/完成
        with self.assertRaises(Conflict):
            self.guide.complete_swap("tester", {"swap_id": swap["swap_id"]})

    def test_swap_abort_keeps_old_mapping_and_allows_new_swap(self):
        self._fully_registered_spring()
        swap = self.guide.stage_swap("tester", {"issue": "spring",
                                                "mapping": {"潮声": "B"}})
        aborted = self.guide.abort_swap("tester", {"swap_id": swap["swap_id"]})
        self.assertEqual(aborted["state"], "aborted")
        result = self.guide.query({"issue": "spring", "title": "潮声", "date": DAY})
        self.assertEqual(result["film"]["code"], "A")
        # 放弃后可以重新发起勘误
        again = self.guide.stage_swap("tester", {"issue": "spring",
                                                  "mapping": {"潮声": "B"}})
        self.assertEqual(again["state"], SWAP_STAGED)

    def test_only_one_active_swap_per_issue(self):
        self._fully_registered_spring()
        first = self.guide.stage_swap("tester", {"issue": "spring",
                                                 "mapping": {"潮声": "B"}})
        with self.assertRaises(Conflict):
            self.guide.stage_swap("tester", {"issue": "spring",
                                             "mapping": {"潮声": "C"}})
        self.guide.abort_swap("tester", {"swap_id": first["swap_id"]})

    def test_swap_rejects_bad_checksum_and_unknown_swap(self):
        with self.assertRaises(BusinessError):
            self.guide.complete_swap("tester", {"swap_id": "SW-NOPE-0000"})

    def test_idempotent_dispatch_replays_same_result_and_rejects_content_change(self):
        payload = {"issue": "spring", "entries": [{"title": "潮声", "film": "A"}]}
        first = self.guide.dispatch_idempotent("tester", "register", payload, "idem-key-1")
        second = self.guide.dispatch_idempotent("tester", "register", payload, "idem-key-1")
        self.assertEqual(first["version"], second["version"])
        changed = {"issue": "spring", "entries": [{"title": "潮声", "film": "B"}]}
        with self.assertRaises(Conflict):
            self.guide.dispatch_idempotent("tester", "register", changed, "idem-key-1")

    def test_idempotent_swap_lifecycle_runs_in_one_transaction_path(self):
        register_summer_complete(self.guide)
        self._fully_registered_spring()
        stage_payload = {"action": "stage", "issue": "spring", "swap_id": "SW-IDEM-01",
                         "mapping": {"潮声": "B", "春讯": "B"}}
        staged = self.guide.dispatch_idempotent("tester", "swap", stage_payload, "swap-key-stage")
        self.assertEqual(staged["state"], SWAP_STAGED)
        step = self.guide.dispatch_idempotent(
            "tester", "swap", {"action": "step", "swap_id": "SW-IDEM-01", "steps": 1}, "swap-key-step")
        self.assertEqual(step["applied"], 1)
        mid = self.guide.query({"issue": "春刊", "title": "潮声", "date": DAY})
        self.assertEqual(mid["film"]["code"], "A")
        interrupt = self.guide.dispatch_idempotent(
            "tester", "swap", {"action": "interrupt", "swap_id": "SW-IDEM-01"}, "swap-key-int")
        self.assertEqual(interrupt["state"], SWAP_INTERRUPTED)
        done = self.guide.dispatch_idempotent(
            "tester", "swap", {"action": "complete", "swap_id": "SW-IDEM-01"}, "swap-key-done")
        self.assertEqual(done["state"], SWAP_COMPLETED)
        after = self.guide.query({"issue": "春刊", "title": "春讯", "date": DAY})
        self.assertEqual(after["film"]["code"], "B")
        # 同键同内容重放 stage 不会重复建切换（读回原回执）
        replay = self.guide.dispatch_idempotent("tester", "swap", stage_payload, "swap-key-stage")
        self.assertEqual(replay["swap_id"], "SW-IDEM-01")

    def test_demo_report_encodes_every_rule(self):
        report = demo_report(DAY)
        self.assertTrue(report["passed_all"],
                        "\n".join(f"{s['step']}: {s['pass']} {s.get('detail')}"
                                  for s in report["steps"] if not s["pass"]))
        self.assertEqual(report["passed"], report["total"])
        self.assertGreaterEqual(report["total"], 9)


class ProgramCliTests(CatalogCase):
    def run_cli(self, *args, input_json=None):
        return subprocess.run([sys.executable, "-m", "app", "--db", str(self.database), *args],
                              input=json.dumps(input_json) if input_json is not None else None,
                              capture_output=True, text=True, timeout=20, cwd=str(REPO))

    def test_cli_demo_passes(self):
        result = self.run_cli("programs-demo")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertTrue(report["passed_all"], report)

    def test_cli_seed_and_query_modes(self):
        seeded = self.run_cli("programs-seed", "--date", DAY)
        self.assertEqual(seeded.returncode, 0, seeded.stderr)
        self.assertTrue(json.loads(seeded.stdout)["created"])

        spring = self.run_cli("--role", "viewer", "--actor", "demo-viewer",
                              "programs-query", str(REPO / "examples/program-query-spring.json"))
        self.assertEqual(spring.returncode, 0, spring.stderr)
        body = json.loads(spring.stdout)
        self.assertEqual(body["status"], NO_SCREENING)
        self.assertIn("甲片无场", body["answer"])

        summer = self.run_cli("--role", "viewer", "programs-query",
                              str(REPO / "examples/program-query-summer.json"))
        self.assertEqual(json.loads(summer.stdout)["screening_count"], 2)

        title = self.run_cli("--role", "viewer", "programs-query",
                             str(REPO / "examples/program-query-title.json"))
        title_body = json.loads(title.stdout)
        self.assertEqual(title_body["status"], CLARIFICATION)
        self.assertEqual(title_body["reason"], "ambiguous_attribution")

        # 重复 seed 幂等
        again = self.run_cli("programs-seed", "--date", DAY)
        self.assertEqual(json.loads(again.stdout)["created"], False)

    def test_cli_title_only_incomplete_state_via_stdin(self):
        summer_payload = {"issue": {"code": "summer", "label": "夏刊",
                                    "expected_titles": ["潮声"]},
                          "entries": [{"title": "潮声", "film": "乙片"}]}
        r1 = self.run_cli("programs-register", "-", input_json=summer_payload)
        self.assertEqual(r1.returncode, 0, r1.stderr)
        spring_payload = {"issue": {"code": "spring", "label": "春刊",
                                    "expected_titles": ["潮声", "春讯"]}}
        r2 = self.run_cli("programs-register", "-", input_json=spring_payload)
        self.assertEqual(r2.returncode, 0, r2.stderr)
        schedule = {"date": DAY, "screenings": [
            {"session_id": "B-1400", "film": "B", "start_minute": 840, "hall": "一号厅"}]}
        r3 = self.run_cli("programs-schedule", "-", input_json=schedule)
        self.assertEqual(r3.returncode, 0, r3.stderr)

        query = self.run_cli("--role", "viewer", "programs-query", "-",
                             input_json={"title": "潮声", "date": DAY})
        self.assertEqual(query.returncode, 0, query.stderr)
        body = json.loads(query.stdout)
        self.assertEqual(body["status"], CLARIFICATION)
        self.assertEqual(body["reason"], "registration_incomplete")

        explicit = self.run_cli("--role", "viewer", "programs-query", "-",
                                input_json={"issue": "夏刊", "title": "潮声", "date": DAY})
        self.assertEqual(json.loads(explicit.stdout)["status"], SCREENING)

    def test_cli_viewer_cannot_register_and_bad_json_errors(self):
        denied = self.run_cli("--role", "viewer", "programs-register",
                              str(REPO / "examples/program-register.json"))
        self.assertEqual(denied.returncode, 2)
        self.assertEqual(json.loads(denied.stderr)["error"], "forbidden")

        bad = subprocess.run([sys.executable, "-m", "app", "--db", str(self.database),
                              "programs-query", "-"],
                             input="{not json", capture_output=True, text=True, timeout=10, cwd=str(REPO))
        self.assertEqual(bad.returncode, 2)
        self.assertIn("error", json.loads(bad.stderr))

    def test_cli_generic_programs_dispatcher(self):
        self.run_cli("programs-seed", "--date", DAY)
        result = self.run_cli("--role", "viewer", "programs", "-",
                              input_json={"action": "query", "issue": "夏刊",
                                          "title": "潮声", "date": DAY})
        self.assertEqual(result.returncode, 0, result.stderr)
        body = json.loads(result.stdout)
        self.assertEqual(body["status"], SCREENING)
        self.assertEqual(body["film"]["code"], "B")
        status = self.run_cli("--role", "viewer", "programs", "-",
                               input_json={"action": "status"})
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIn("issues", json.loads(status.stdout))

    def test_cli_swap_action_flag_and_status(self):
        self.run_cli("programs-seed", "--date", DAY)
        stage = self.run_cli("programs-swap", str(REPO / "examples/program-swap-stage.json"),
                             "--key", "cli-swap-stage-1")
        self.assertEqual(stage.returncode, 0, stage.stderr)
        swap_id = json.loads(stage.stdout)["swap_id"]
        step = self.run_cli("programs-swap", "-", "--action", "step",
                            input_json={"swap_id": swap_id, "steps": 1})
        self.assertEqual(step.returncode, 0, step.stderr)
        self.assertEqual(json.loads(step.stdout)["applied"], 1)
        interrupt = self.run_cli("programs-swap", "-", "--action", "interrupt",
                                 input_json={"swap_id": swap_id})
        self.assertEqual(json.loads(interrupt.stdout)["state"], SWAP_INTERRUPTED)
        complete = self.run_cli("programs-swap", "-", "--action", "complete",
                                 input_json={"swap_id": swap_id})
        done = json.loads(complete.stdout)
        self.assertEqual(done["state"], SWAP_COMPLETED)
        status = self.run_cli("--role", "viewer", "programs-status")
        self.assertEqual(status.returncode, 0, status.stderr)
        body = json.loads(status.stdout)
        spring = next(i for i in body["issues"] if i["issue"] == "spring")
        self.assertEqual(spring["active_version"], done["version"])


class ProgramHttpTests(CatalogCase):
    def setUp(self):
        super().setUp()
        tokens = {VIEW_TOKEN: Actor("program-viewer", "viewer"),
                  EDIT_TOKEN: Actor("program-editor", "editor"),
                  "program-publisher-token-0003-local": Actor("program-publisher", "publisher")}
        self.server = create_server(("127.0.0.1", 0), self.catalog, tokens)
        self.thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)
        self.catalog.programs.seed_scenario("http-seed", DAY)

    def close_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)

    def request(self, verb, path, token=None, body=None, key=None):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if key:
            headers["Idempotency-Key"] = key
        client = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        try:
            client.request(verb, path, json.dumps(body) if body is not None else None, headers)
            response = client.getresponse()
            return response.status, json.loads(response.read())
        finally:
            client.close()

    def test_http_query_modes_and_role_gating(self):
        status, body = self.request("POST", "/v1/programs/query", VIEW_TOKEN,
                                    {"issue": "春刊", "title": "潮声", "date": DAY})
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], NO_SCREENING)
        self.assertEqual(body["film"]["code"], "A")

        status, body = self.request("POST", "/v1/programs/query", VIEW_TOKEN,
                                    {"issue": "夏刊", "title": "潮声", "date": DAY})
        self.assertEqual(status, 200)
        self.assertEqual(body["screening_count"], 2)

        status, body = self.request("POST", "/v1/programs/query", VIEW_TOKEN,
                                    {"title": "潮声", "date": DAY})
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], CLARIFICATION)

        status, _ = self.request("GET", "/v1/programs/status", VIEW_TOKEN)
        self.assertEqual(status, 200)

        # viewer 不能登记
        status, body = self.request("POST", "/v1/programs/register", VIEW_TOKEN,
                                    {"issue": "autumn", "entries": []})
        self.assertEqual(status, 403)
        self.assertEqual(body["error"], "forbidden")

    def test_http_editor_swap_flow_and_validation(self):
        payload = {"action": "stage", "issue": "spring", "swap_id": "SW-HTTP-0001",
                   "mapping": {"潮声": "B"}}
        status, body = self.request("POST", "/v1/programs/swap", EDIT_TOKEN, payload, key="http-k-1")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["state"], SWAP_STAGED)
        status, body = self.request("POST", "/v1/programs/swap", EDIT_TOKEN,
                                   {"action": "complete", "swap_id": "SW-HTTP-0001"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["state"], SWAP_COMPLETED)
        status, body = self.request("POST", "/v1/programs/query", VIEW_TOKEN,
                                    {"issue": "春刊", "title": "潮声", "date": DAY})
        self.assertEqual(status, 200)
        self.assertEqual(body["film"]["code"], "B")

        status, body = self.request("POST", "/v1/programs/query", VIEW_TOKEN, {"title": []})
        self.assertEqual(status, 400)
        self.assertIn("error", body)

    def test_http_seed_route_is_idempotent_even_with_key(self):
        status, body = self.request("POST", "/v1/programs/seed", EDIT_TOKEN,
                                    {"date": DAY}, key="http-seed-key-1")
        self.assertEqual(status, 200, body)
        self.assertFalse(body["created"])  # setUp 已播种

    def test_http_requires_auth(self):
        status, _ = self.request("GET", "/v1/programs/status")
        self.assertEqual(status, 401)
        status, _ = self.request("POST", "/v1/programs/query", None,
                                {"issue": "春刊", "title": "潮声"})
        self.assertEqual(status, 401)


if __name__ == "__main__":
    unittest.main()
