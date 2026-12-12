"""Validate concrete source-backed decisions and case-specific degradation."""
from service.domain import decisions
from tests.test_cycle import EvidenceCase


class SharedDecisionTests(EvidenceCase):
    def test_validation_rejects_bad_fixture_document(self):
        with self.assertRaises(ValueError):
            decisions.validate(self.sample["initial"]["rows"][-1]["record"])

    def test_foreign_question_fields_are_rejected(self):
        with self.assertRaises(ValueError):
            decisions.query(self.sample["request"]["query"] | {"secret": "not-a-question"})

    def test_issued_quotes_are_exact_indexed_text(self):
        self.seed()
        result = self.find()
        originals = {entry["document"]: entry["record"] for entry in self.sample["initial"]["rows"]}
        self.assertEqual(result["decision"], self.sample["first"])
        self.assertTrue(result["citations"])
        for citation in result["citations"]:
            with self.subTest(document=citation["document"]):
                self.assertEqual(citation["quotation"], originals[citation["document"]]["quotation"])
                self.assertEqual(len(citation["reference"]), 64)
                self.assertEqual(citation["edition"], "morning-edition")

    def test_business_constraints_cannot_be_replaced_with_keywords(self):
        self.seed()
        value = self.find(words="unrelated lexical wording")
        self.assertEqual(value["decision"], self.sample["first"])
        self.action("stage", self.sample["revised"])
        self.publish(self.sample["revised"])
        current = self.find(words="unrelated lexical wording")
        self.assertEqual(current["decision"], self.sample["second"])

    def test_first_query_and_follow_up_differ_after_refinement(self):
        self.seed()
        request = self.sample["request"]
        result = self.call("compare-evidence-questions", request | {"against": request["query"] | self.sample["changes"]})
        self.assertNotEqual(result["first"], result["second"])


class PoolPermitTests(EvidenceCase):
    def test_request_uses_more_restrictive_permit_duration(self):
        self.seed()
        row = self.sample["initial"]["rows"][1]
        details = row["record"]["details"] | {"minimum_minutes": 40}
        self.patch("longer-assistance-rule", [row | {"record": row["record"] | {"details": details}}])
        result = self.find(required_minutes=15)["decision"]
        self.assertEqual(result["diagnostic"]["observed"]["longest_permitted_minutes"], 35)
        self.assertEqual(result["diagnostic"]["failed"], ["booking_window"])

    def test_permit_effective_day_is_half_open(self):
        self.seed()
        result = self.find(day=122)["decision"]
        self.assertEqual(result["diagnostic"]["failed"], ["visit_permit", "booking_window"])
        self.assertEqual(result["diagnostic"]["observed"]["clearance_in_request_minutes"], 60)

    def test_other_group_cannot_obtain_same_time_window(self):
        self.seed()
        result = self.find(visitor_group="senior-drop-in")["decision"]
        self.assertFalse(result["issuable"])
        self.assertEqual(result["diagnostic"]["observed"]["relevant_permits"], 0)

    def test_exact_contiguous_duration_meets_the_request(self):
        self.seed()
        result = self.find(required_minutes=35)["decision"]
        self.assertEqual(result["booking"], [620, 655])
        self.assertFalse(self.find(required_minutes=36)["decision"]["issuable"])
