from app import deltas, feedback, inventory, journal, observability, policies, release_checks, releases
from app.access import Actor
from app.db import Store
from app.domain.contracts import COMMANDS, DEMOS, OTHER_POLICY, POLICY, PROFILE, RECORDS
from app.errors import BusinessError
from app.jsoncodec import integer, object_value
import platform
from app.mutations import operate
from app.programs import ProgramService, demo_report as programs_demo_report
from app.search import live_search


class CatalogService:
    def __init__(self, database):
        self.store = Store(database)
        self.store.initialize()
        self._programs = None

    @property
    def programs(self):
        """场刊查询与勘误子系统，与主目录共库（program_* 表惰性初始化）。"""
        if self._programs is None:
            self._programs = ProgramService(self.store)
        return self._programs

    def programs_query(self, actor, payload):
        actor.require("search")
        return self.programs.query(payload)

    def programs_status(self, actor):
        actor.require("search")
        return self.programs.status()

    def programs_seed(self, actor, day=None):
        actor.require("edit")
        return self.programs.seed_scenario(actor.name, day)

    def programs_command(self, actor, action, payload, key=None):
        if action == "query":
            return self.programs_query(actor, payload)
        if action == "status":
            return self.programs_status(actor)
        actor.require("edit")
        payload = payload if isinstance(payload, dict) else {}
        if action == "seed":
            # seed_scenario 自带“已存在则不覆盖”的幂等判定，且内部按事务分段提交。
            return self.programs.seed_scenario(actor.name, payload.get("date") or payload.get("day"))
        if key:
            return self.programs.dispatch_idempotent(actor.name, action, payload, key)
        return self.programs.dispatch(action, payload, actor.name)

    def programs_demo(self):
        return programs_demo_report()

    def seed(self):
        with self.store.transaction(write=True) as db:
            current = releases.active(db)
            if current is not None:
                return {"created": False, **current}
            inventory.ingest(db, [{"id": row["id"], "sequence": 1, "record": row} for row in RECORDS])
            revision = policies.stage(db, POLICY, "seed")["revision"]
            alternate = policies.stage(db, OTHER_POLICY, "seed")["revision"]
            release = releases.publish(db, revision, 0, "seed", "seed")
            journal.append(db, "seed", "seed", release["generation"], {"alternate_revision": alternate})
            return {"created": True, **release}

    def profile(self):
        return {**PROFILE, "operations": COMMANDS, "sample_queries": [item[0] for item in DEMOS]}

    def status(self):
        mode = self.store.check()
        with self.store.transaction() as db:
            release = releases.active(db)
        return {"status": "ok", "python": platform.python_version(), "journal_mode": mode, "generation": release["generation"] if release else 0}

    def info(self, actor):
        actor.require("preview")
        with self.store.transaction() as db:
            return {"current": releases.active(db), "policies": policies.inventory(db),
                    "releases": releases.all_releases(db), "input_high_water": inventory.change_number(db)}

    def search(self, actor, query, observe=False):
        actor.require("search")
        if type(observe) is not bool:
            raise BusinessError("observe must be boolean")
        with self.store.transaction(write=observe) as db:
            result = live_search(db, query, actor)
            if observe:
                result["impression_id"] = feedback.expose(db, actor.name, result["generation"], result)
            return result

    def preview(self, actor, payload):
        actor.require("preview")
        with self.store.transaction() as db:
            return release_checks.preview(db, actor, payload)

    def deltas(self, actor, after=0, ceiling=None, limit=25):
        actor.require("preview")
        with self.store.transaction() as db:
            return deltas.changes_page(db, after, ceiling, limit)

    def events(self, actor, after=0):
        actor.require("audit")
        with self.store.transaction() as db:
            return journal.recent(db, after)

    def measurements(self, actor, generation):
        actor.require("audit")
        with self.store.transaction() as db:
            return observability.measurements(db, generation)

    def add_feedback(self, actor, payload):
        actor.require("feedback")
        with self.store.transaction(write=True) as db:
            return feedback.record(db, actor.name, payload)

    def edit(self, actor, action, body, key):
        actor.require("publish" if action in {"publish", "rollback"} else
                      "workflow" if action == "operate" else "edit")
        body = object_value(body)
        with self.store.transaction(write=True) as db:
            def apply():
                if action == "ingest":
                    output = inventory.ingest(db, body.get("events"))
                elif action == "stage":
                    output = policies.stage(db, body.get("policy"), actor.name)
                elif action == "publish":
                    output = release_checks.publish(db, actor, body)
                elif action == "rollback":
                    current = releases.require_generation(db, body.get("expected_generation"))
                    if current is None:
                        raise BusinessError("No publication to roll back")
                    output = releases.publish(db, current["revision"], current["generation"], actor.name,
                                              "rollback", integer(body.get("target_generation"), "target_generation", 1))
                elif action == "operate":
                    output = operate(db, actor, body.get("command"), body.get("payload", {}),
                                     body.get("expected_generation"))
                else:
                    raise BusinessError("Unknown change operation")
                current = releases.active(db)
                journal.append(db, actor.name, action, current["generation"] if current else None,
                               {"result": {name: item for name, item in output.items() if name != "response"}})
                return output
            return journal.once(db, actor.name, key, action, body, apply)

    def demo(self):
        self.seed()
        actor = Actor("demo-viewer", "viewer")
        examples = []
        for query, expected in DEMOS:
            result = self.search(actor, query)
            actual = result["items"][0]["id"] if result["items"] else None
            examples.append({"query": query, "expected": expected, "actual": actual,
                             "pass": actual == expected, "generation": result["generation"]})
        return {"project": PROFILE["title"], "examples": examples,
                "passed": sum(example["pass"] for example in examples)}
