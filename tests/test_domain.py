import unittest

from app.domain.contracts import DEMOS, OTHER_POLICY, POLICY, RECORDS
from app.domain.engine import evaluate
from app.domain.workflow import apply


STAFF = {"actor": "staff", "role": "editor"}
MEMBER = {"actor": "demo-viewer", "role": "viewer"}
DEFAULT = {"screening": "WT-noon", "minute": 414, "reference": "box-office-1"}


class CinemaWaitlist(unittest.TestCase):
    def test_demo(self):
        for query, expected in DEMOS:
            result = evaluate(query, RECORDS, POLICY, {})
            self.assertEqual(result["items"][0]["id"] if result["items"] else None, expected)

    def test_affinity_can_move_a_recent_joiner(self):
        result = evaluate(DEFAULT, RECORDS, OTHER_POLICY, {})["items"]
        self.assertEqual(result[0]["id"], "WT-Q02")

    def test_reject_previously_seen_film(self):
        result = evaluate(DEFAULT, RECORDS, POLICY, {})["items"]
        self.assertNotIn("WT-Q03", {row["id"] for row in result})

    def test_mutual_exclusion_across_same_film(self):
        chosen = apply("allocate_hold", DEFAULT, RECORDS, POLICY, STAFF)["changes"][0]
        self.assertEqual(chosen["member"], "demo-viewer")
        later = evaluate({"screening": "WT-evening", "minute": 419}, RECORDS + [chosen], POLICY, {})
        self.assertNotIn("WT-Q01", {row["id"] for row in later["items"]})

    def test_claim_ownership_and_persistence(self):
        hold = apply("allocate_hold", DEFAULT, RECORDS, POLICY, STAFF)["changes"][0]
        rows = RECORDS + [hold]
        request = {"id": hold["id"], "minute": 417}
        with self.assertRaises(ValueError):
            apply("claim_hold", request, rows, POLICY, {"actor": "lin-club"})
        claim = apply("claim_hold", request, rows, POLICY, MEMBER)["changes"][0]
        out = evaluate(dict(DEFAULT, minute=437), RECORDS + [claim], POLICY, {})
        self.assertEqual(out["available"], 1)
        self.assertEqual(out["items"], [])

    def test_expiry_releases(self):
        hold = apply("allocate_hold", DEFAULT, RECORDS, POLICY, STAFF)["changes"][0]
        rows = RECORDS + [hold]
        with self.assertRaises(ValueError):
            apply("claim_hold", {"id": hold["id"], "minute": 426}, rows, POLICY, MEMBER)
        self.assertEqual(evaluate(dict(DEFAULT, minute=426), rows, POLICY, {})["available"], 2)

    def test_no_accessible_seats(self):
        result = evaluate({"screening": "WT-roof", "minute": 421}, RECORDS, POLICY, {})
        self.assertEqual(result["accessible_available"], 0)
        self.assertNotIn("WT-Q01", {row["id"] for row in result["items"]})
