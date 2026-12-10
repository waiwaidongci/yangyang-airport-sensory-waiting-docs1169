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


class WaitingWindowTests(EvidenceCase):
    def test_adjacent_public_windows_coalesce_without_double_count(self):
        self.assertEqual(decisions._availability([[10, 30], [25, 40], [40, 50]], [[18, 20], [19, 22]]), [[10, 18], [22, 50]])

    def test_route_scope_remains_in_the_same_terminal(self):
        self.seed()
        answer = self.find(terminal="terminal-a")
        self.assertEqual(answer["decision"]["state"], "evidence_unavailable")
        self.assertEqual(answer["citations"], [])

    def test_non_stepfree_routes_do_not_satisfy_a_stepfree_query(self):
        self.seed()
        route = self.sample["initial"]["rows"][1]
        current = route | {"record": route["record"] | {"stepfree": False}}
        self.patch("manual-assistance-route", [current])
        metrics = self.find()["decision"]["diagnostic"]
        self.assertIn("route_evidence", metrics["failed"])
        self.assertEqual(metrics["observed"]["route_minutes"], 0)
        self.assertTrue(self.find(stepfree=False)["decision"]["issuable"])

    def test_sum_of_separate_intervals_does_not_equal_longest(self):
        self.seed()
        result = self.find(required_minutes=55)["decision"]
        observed = result["diagnostic"]["observed"]
        self.assertGreater(observed["shared_minutes"] - observed["closure_minutes"], 55)
        self.assertEqual(observed["longest_contiguous_minutes"], 50)
        self.assertFalse(result["issuable"])
