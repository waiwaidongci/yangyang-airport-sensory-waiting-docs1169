"""Behavioral contracts for competing notice-board copy sets and shift checks."""
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest

from service.application import Application
from service.domain import board_verification as bv
from service.domain.workflow import ACTIONS, configure
from service.errors import ServiceError
from service.http_api import ApiServer
from service.scenario import load_steps, play

REPO = Path(__file__).resolve().parents[1]
FIXTURES = REPO / "fixtures"


def load_batch():
    return json.loads((FIXTURES / "board-batch.json").read_text(encoding="utf-8"))


def texts_by_set(batch):
    grouped = {}
    for copy in batch["copies"]:
        grouped.setdefault(copy["set_id"], {})[copy["board"]] = copy["text"]
    return grouped


def tradeoff_draft():
    """Six sets / three boards with the documented two-head tradeoff.

    Root A leaves three sets identifiable in one call but forces a three-call
    path for two sets: efficient points are (worst=3, average=11/6) and
    (worst=2, average=2) -- the latter is the "every shift exactly two calls"
    first-board choice.
    """
    partitions = [
        (("S0",), ("S3",), ("S4",), ("S5", "S2", "S1")),          # board A
        (("S1",), ("S4",), ("S5", "S3", "S2", "S0")),              # board B
        (("S2", "S0"), ("S4", "S3"), ("S5", "S1")),                # board C
    ]
    order = ["board-a", "board-b", "board-c"]
    vectors = {f"S{i}": {} for i in range(6)}
    for board, blocks in zip(order, partitions):
        for block_index, block in enumerate(blocks):
            for sid in block:
                vectors[sid][board] = f"{board} 说法{block_index}号原文"
    return {
        "draft_id": "tradeoff-six",
        "scope": "tradeoff-scope",
        "board_order": order,
        "board_labels": {board: f"告示{board[-1]}" for board in order},
        "sets": [{"id": sid, "boards": vectors[sid]} for sid in sorted(vectors)],
    }


class BoardVerificationCase(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "boards.sqlite3"
        self.app = Application(self.path, configure, ACTIONS)
        self.batch = load_batch()
        self.scope = self.batch["scope"]
        self.texts = texts_by_set(self.batch)

    def call(self, action, data):
        return self.app.dispatch(action, data)[0]

    def expect_error(self, action, data, status, code):
        with self.assertRaises(ServiceError) as caught:
            self.call(action, data)
        self.assertEqual((caught.exception.status, caught.exception.code), (status, code))
        return caught.exception

    def stage_main(self, draft_id="board-batch-12", **changes):
        payload = {k: self.batch[k] for k in
                   ("scope", "board_order", "board_labels", "copies")}
        payload["draft_id"] = draft_id
        payload.update(changes)
        return self.call("stage-board-copy-draft", payload)

    def drive_truth(self, shift_id, truth_id, texts):
        """Follow every returned next question with one guaranteed true set."""
        current = self.call("next-board-question", {"shift_id": shift_id})
        asked = []
        while current.get("status") != "identified":
            board = current["board"]
            answer = texts[truth_id][board]
            asked.append(board)
            current = self.call("submit-board-report",
                                {"shift_id": shift_id, "board": board, "text": answer})
        return asked, current

    # -- intake / normalization ---------------------------------------------

    def test_canonical_batch_is_twelve_sheets_four_complete_sets(self):
        staged = self.stage_main()
        self.assertEqual(staged["copy_count"], 12)
        self.assertEqual(staged["set_count"], 4)
        self.assertEqual({s["id"] for s in staged["sets"]}, set(self.texts))
        self.assertTrue(all(len(s["boards"]) == 3 for s in staged["sets"]))
        # Replaying the identical draft identifier and content is idempotent.
        replay = self.stage_main()
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["signature"], staged["signature"])
        conflict = dict(self.batch)
        conflict["draft_id"] = "board-batch-12"
        conflict["copies"] = [dict(self.batch["copies"][0], text="被改过的原文")]
        self.expect_error("stage-board-copy-draft", conflict, 409, "board_draft_conflict")

    def test_shuffle_and_extra_printing_yield_identical_plan_and_questions(self):
        original = self.stage_main("board-canonical")
        plan_a = self.call("plan-board-verification", {"draft_id": "board-canonical"})

        doubled = [dict(c) for c in self.batch["copies"]] + \
                  [dict(c, copy_id=c["copy_id"] + "-dup") for c in self.batch["copies"]]
        import random
        random.Random(99).shuffle(doubled)
        variant = {k: self.batch[k] for k in ("scope", "board_order", "board_labels")}
        variant.update({"draft_id": "board-doubled-shuffled", "copies": doubled})
        staged_b = self.call("stage-board-copy-draft", variant)
        self.assertEqual(staged_b["copy_count"], 24)  # every sheet printed once more
        plan_b = self.call("plan-board-verification", {"draft_id": "board-doubled-shuffled"})
        self.assertEqual(plan_b["signature"], original["signature"])
        self.assertEqual(plan_b["worst_calls"], plan_a["worst_calls"])
        self.assertEqual(plan_b["average_calls"], plan_a["average_calls"])
        self.assertEqual(plan_b["selected"]["tree"], plan_a["selected"]["tree"])

        shift_a = self.call("schedule-board-verification",
                            {"draft_id": "board-canonical", "shift_id": "sha"})
        shift_b = self.call("schedule-board-verification",
                            {"draft_id": "board-doubled-shuffled", "shift_id": "shb"})
        self.assertEqual(shift_a["next_board"], shift_b["next_board"])
        asked_a, done_a = self.drive_truth("sha", "set-alpha", self.texts)
        asked_b, done_b = self.drive_truth("shb", "set-alpha", self.texts)
        self.assertEqual(asked_a, asked_b)
        self.assertEqual(done_a["set_id"], done_b["set_id"], "set-alpha")
        self.assertEqual(done_a["call_number"], done_b["call_number"], 2)

    def test_every_copy_claim_must_name_a_set_and_board(self):
        bad = {"draft_id": "bad-intake",
               "copies": [{"copy_id": "x1", "board": "hours", "text": "无所属套"}]}
        self.expect_error("stage-board-copy-draft", bad, 422, "invalid_action_input")

    # -- the two scheduler numbers and realization --------------------------

    def test_two_headline_numbers_for_canonical_batch(self):
        self.stage_main()
        plan = self.call("plan-board-verification", {"draft_id": "board-batch-12"})
        self.assertEqual(plan["worst_calls"], 2)
        self.assertEqual(plan["average_calls"], 1.5)
        self.assertEqual(plan["average_calls_exact"], {"numerator": 3, "denominator": 2})
        self.assertEqual(plan["first_board"], "closure")
        # The reported numbers are the metrics of a Pareto-optimal method.
        chosen = plan["selected"]
        self.assertTrue(chosen["pareto"])
        self.assertIn(chosen["strategy_id"], {e["strategy_id"] for e in plan["frontier"]})
        # Every frontier point is genuinely non-dominated on exact rationals.
        for entry in plan["frontier"]:
            avg = bv.fraction_from_json(entry["average_calls_exact"])
            for other in plan["frontier"]:
                oavg = bv.fraction_from_json(other["average_calls_exact"])
                if other["strategy_id"] == entry["strategy_id"]:
                    continue
                self.assertFalse(other["worst_calls"] <= entry["worst_calls"] and
                                 oavg <= avg and
                                 (other["worst_calls"] < entry["worst_calls"] or oavg < avg))

    def test_every_candidate_set_path_realizes_the_planned_numbers(self):
        self.stage_main()
        plan = self.call("plan-board-verification", {"draft_id": "board-batch-12"})
        expected = {item["set_id"]: item["calls"] for item in plan["selected"]["per_set"]}
        simulation = self.call("simulate-board-verification", {"draft_id": "board-batch-12"})
        self.assertTrue(simulation["metrics_are_realized"])
        self.assertEqual({item["set_id"]: item["calls"] for item in simulation["simulations"]},
                         expected)
        for index, truth_id in enumerate(self.texts):
            shift_id = f"realize-{index}"
            opened = self.call("schedule-board-verification",
                               {"draft_id": "board-batch-12", "shift_id": shift_id})
            self.assertEqual((opened["worst_calls"], opened["average_calls"]),
                             (plan["worst_calls"], plan["average_calls"]))
            asked, done = self.drive_truth(shift_id, truth_id, self.texts)
            self.assertEqual(done["set_id"], truth_id)
            self.assertEqual(done["call_number"], expected[truth_id],
                             f"path for {truth_id} must match the planned tree")
            self.assertEqual(len(asked), expected[truth_id])

    def test_pareto_tradeoff_and_both_caps_select_the_method(self):
        draft = tradeoff_draft()
        plan = self.call("plan-board-verification", draft)
        pairs = {(e["worst_calls"], bv.fraction_from_json(e["average_calls_exact"]))
                 for e in plan["frontier"]}
        self.assertIn((2, bv.Fraction(2)), pairs)
        self.assertIn((3, bv.Fraction(11, 6)), pairs)
        # Default minimax-first recommendation occupies the two-call head.
        self.assertEqual((plan["worst_calls"], plan["average_calls"]), (2, 2.0))

        # Caps that only the three-call / 11/6-average method can hold.
        chosen = self.call("schedule-board-verification", {
            **draft, "shift_id": "trade-hard",
            "max_worst_calls": 3, "max_average_calls": 1.85, "prefer": "worst"})
        self.assertTrue(chosen["accepted"])
        self.assertEqual(chosen["worst_calls"], 3)
        self.assertEqual(chosen["average_calls_exact"], {"numerator": 11, "denominator": 6})
        self.assertEqual(chosen["next_board"], "board-a")
        hard_id = chosen["strategy_id"]
        simulation = self.call("simulate-board-verification", {**draft, "strategy_id": hard_id})
        deep = max(simulation["simulations"], key=lambda item: item["calls"])
        self.assertEqual(deep["calls"], 3)
        texts6 = {s["id"]: s["boards"] for s in draft["sets"]}
        asked, done = self.drive_truth("trade-hard", deep["set_id"], texts6)
        self.assertEqual(done["set_id"], deep["set_id"])
        self.assertEqual(done["call_number"], 3)
        self.assertEqual(len(asked), 3)
        self.assertEqual(asked[0], "board-a")
        self.assertIn("board-c", asked)

        # Caps comfortably holding the uniform two-call method select that one.
        uniform = self.call("schedule-board-verification", {
            **draft, "shift_id": "trade-uniform",
            "max_worst_calls": 2, "max_average_calls": 2})
        self.assertTrue(uniform["accepted"])
        self.assertEqual(uniform["worst_calls"], 2)
        self.assertEqual(uniform["average_calls"], 2.0)

        # Average-first preference picks the lower-mean frontier method.
        avg_first = self.call("schedule-board-verification", {
            **draft, "shift_id": "trade-avg", "prefer": "average",
            "max_worst_calls": 9, "max_average_calls": 9})
        self.assertEqual((avg_first["worst_calls"], avg_first["average_calls_exact"]),
                         (3, {"numerator": 11, "denominator": 6}))

        # Caps no method can hold -> return the draft, no shift row created.
        rejected = self.call("schedule-board-verification", {
            **draft, "max_worst_calls": 1, "max_average_calls": 9})
        self.assertFalse(rejected["accepted"])
        self.assertEqual(rejected["decision"], "return_to_draft")
        self.assertEqual(rejected["reason"], "caps_exceeded")
        with self.app.storage.connection() as db:
            count = db.execute("SELECT COUNT(*) FROM bv_shifts").fetchone()[0]
        self.assertEqual(count, 3)  # the three accepted shifts above only

        # Work-hour caps expressed in minutes with a per-call duration.
        time_ok = self.call("schedule-board-verification", {
            **draft, "shift_id": "trade-time",
            "worst_time_cap_minutes": 6, "minutes_per_call": 3,
            "average_time_cap_minutes": 6})
        self.assertTrue(time_ok["accepted"])
        self.assertEqual(time_ok["worst_calls"], 2)  # 2 calls * 3 min <= 6
        time_bad = self.call("schedule-board-verification", {
            **draft, "worst_time_cap_minutes": 4, "minutes_per_call": 3})
        self.assertFalse(time_bad["accepted"])

    # -- publication, counter reads and late callbacks ---------------------

    def test_counter_keeps_previous_edition_until_identified_set_publishes(self):
        previous = self.batch["previous"]
        self.call("stage-board-copy-draft", previous)
        old_shift = self.call("schedule-board-verification",
                              {"draft_id": previous["draft_id"], "shift_id": "old-shift"})
        self.assertEqual(old_shift["next_board"], "hours")
        self.call("submit-board-report",
                  {"shift_id": "old-shift", "board": "hours",
                   "text": previous["sets"][0]["boards"]["hours"]})
        published_old = self.call("publish-verified-board-set", {"shift_id": "old-shift"})
        self.assertEqual(published_old["set_id"], "prev-correct")
        before = self.call("query-current-board-notices", {"scope": self.scope})
        self.assertEqual(before["set_id"], "prev-correct")
        self.assertEqual(len(before["citations"]), 3)

        self.stage_main()
        new_shift = self.call("schedule-board-verification",
                              {"draft_id": "board-batch-12", "shift_id": "new-shift",
                               "max_worst_calls": 3, "max_average_calls": 2})
        # Mid-verification the counter still quotes the previous edition.
        mid = self.call("query-current-board-notices", {"scope": self.scope})
        self.assertEqual(mid["set_id"], "prev-correct")
        self.call("submit-board-report", {"shift_id": "new-shift", "board": "closure",
                                          "text": self.texts["set-alpha"]["closure"]})
        mid2 = self.call("query-current-board-notices", {"scope": self.scope})
        self.assertEqual(mid2["set_id"], "prev-correct")
        identified = self.call("submit-board-report",
                               {"shift_id": "new-shift", "board": "hours",
                                "text": self.texts["set-alpha"]["hours"]})
        self.assertEqual(identified["set_id"], "set-alpha")
        # Publishing before identification is impossible on another fresh shift.
        early = self.call("schedule-board-verification",
                          {"draft_id": "board-batch-12", "shift_id": "early-shift"})
        self.expect_error("publish-verified-board-set", {"shift_id": "early-shift"},
                          409, "shift_not_complete")
        published = self.call("publish-verified-board-set", {"shift_id": "new-shift"})
        self.assertEqual(published["generation"], 2)
        self.assertEqual(published["set_id"], "set-alpha")
        self.assertTrue(published["consistent"])
        self.assertEqual({c["set_id"] for c in published["citations"]}, {"set-alpha"})
        self.assertEqual({b["board"] for b in published["boards"]},
                         {"hours", "stepfree", "closure"})
        # A single counter query now returns every quotation from the one set.
        current = self.call("find-board-notices", {"scope": self.scope})
        self.assertEqual(current["set_id"], "set-alpha")
        self.assertEqual({c["set_id"] for c in current["citations"]}, {"set-alpha"})
        self.assertEqual(current["proof"], published["proof"])
        # Republishing the same shift is an idempotent no-cut.
        again = self.call("publish-board-notices", {"shift_id": "new-shift"})
        self.assertFalse(again["changed"])
        self.assertEqual(again["generation"], 2)

    def test_late_conflicting_callback_is_visible_by_shift_number_and_keeps_version(self):
        previous = self.batch["previous"]
        self.call("stage-board-copy-draft", previous)
        self.call("schedule-board-verification",
                  {"draft_id": previous["draft_id"], "shift_id": "cb-old"})
        self.call("submit-board-report",
                  {"shift_id": "cb-old", "board": "hours",
                   "text": previous["sets"][0]["boards"]["hours"]})
        self.call("publish-verified-board-set", {"shift_id": "cb-old"})

        self.stage_main()
        self.call("schedule-board-verification",
                  {"draft_id": "board-batch-12", "shift_id": "cb-new",
                   "max_worst_calls": 3, "max_average_calls": 2})
        # set-delta is a one-call leaf under the recommended tree (its closure
        # wording is unique), so the closure report already identifies it.
        done = self.call("submit-board-report", {"shift_id": "cb-new", "board": "closure",
                                                 "text": self.texts["set-delta"]["closure"]})
        self.assertEqual(done["status"], "identified")
        self.assertEqual(done["set_id"], "set-delta")
        self.call("publish-verified-board-set", {"shift_id": "cb-new"})

        accepted_text = self.texts["set-delta"]["closure"]
        late_text = "B4 通道 99:99–99:99 临时关闭（迟到回电）"
        conflict = self.call("record-late-callback", {
            "shift_no": 2, "board": "closure", "text": late_text, "source": "late-line"})
        self.assertTrue(conflict["conflict"])
        self.assertEqual(conflict["accepted_text"], accepted_text)
        self.assertEqual(conflict["late_text"], late_text)
        # A non-contradictory late record is stored without a conflict.
        same = self.call("record-late-board-report",
                         {"shift_id": "cb-new", "board": "closure", "text": accepted_text})
        self.assertFalse(same["conflict"])
        # Lookup by 班号 returns both sides' original wording.
        record = self.call("get-verification-shift", {"班号": 2})
        self.assertEqual(record["shift_no"], 2)
        self.assertEqual(record["status"], "published")
        self.assertEqual(record["conflict_count"], 1)
        pair = record["conflicts"][0]
        self.assertEqual(pair["accepted_text"], accepted_text)
        self.assertEqual(pair["late_text"], late_text)
        self.assertTrue(any(r["board"] == "closure" and r["text"] == accepted_text
                            for r in record["accepted_reports"]))
        # The counter keeps serving the latest verified-clear edition.
        current = self.call("query-current-board-notices", {"scope": self.scope})
        self.assertEqual(current["set_id"], "set-delta")

    def test_unknown_and_out_of_sequence_answers_are_rejected(self):
        self.stage_main()
        self.call("schedule-board-verification",
                  {"draft_id": "board-batch-12", "shift_id": "err-shift"})
        self.expect_error("next-board-question", {"shift_id": "missing-shift"},
                          404, "board_shift_unknown")
        self.expect_error("submit-board-report",
                          {"shift_id": "err-shift", "board": "stepfree",
                           "text": self.texts["set-alpha"]["stepfree"]},
                          409, "question_moved")
        self.expect_error("submit-board-report",
                          {"shift_id": "err-shift", "board": "closure",
                           "text": "这份原文不属于任何候选整套"},
                          422, "answer_not_in_draft")
        self.expect_error("query-current-board-notices", {"scope": "never-published-scope"},
                          404, "board_edition_unpublished")
        self.expect_error("plan-board-verification", {"draft_id": "does-not-exist"},
                          404, "board_draft_unknown")

    def test_demo_scenario_file_plays_end_to_end(self):
        app = Application(self.path, configure, ACTIONS)
        result = play(app, load_steps(FIXTURES / "boards-demo.json"))
        self.assertEqual(result["passed"], 18)


class ConcurrentCounterTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "concurrent.sqlite3"
        self.app = Application(self.path, configure, ACTIONS)
        self.batch = load_batch()
        payload = {k: self.batch[k] for k in
                   ("draft_id", "scope", "board_order", "board_labels", "copies")}
        self.app.dispatch("stage-board-copy-draft", payload)
        self.texts = texts_by_set(self.batch)
        for counter, shift_id in (("counter-a", "conc-a"), ("counter-b", "conc-b")):
            self.app.dispatch("schedule-board-verification",
                              {"draft_id": "board-batch-12", "shift_id": shift_id,
                               "counter": counter, "max_worst_calls": 3,
                               "max_average_calls": 2})
        self.server = ApiServer(("127.0.0.1", 0), self.app)
        self.addCleanup(self.server.server_close)
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()
        self.addCleanup(self.thread.join, 2)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_address[1]

    def http_post(self, path, body):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            started = time.perf_counter()
            conn.request("POST", path, raw, {"Content-Type": "application/json"})
            response = conn.getresponse()
            payload = json.loads(response.read().decode("utf-8"))
            elapsed = time.perf_counter() - started
            return response.status, payload, elapsed
        finally:
            conn.close()

    def test_each_next_question_responds_within_180ms_for_two_counters(self):
        latencies = []
        first_questions = {}

        def poll(shift_id):
            local = []
            for _ in range(25):
                status, body, elapsed = self.http_post(
                    "/v1/actions/next-board-question", {"shift_id": shift_id})
                self.assertEqual(status, 200, body)
                result = body["result"]
                local.append(elapsed)
                first_questions.setdefault(shift_id, result["next_board"])
                self.assertEqual(result["next_board"], "closure")
            return local

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(poll, ("conc-a", "conc-b")))
        latencies = [value for bucket in results for value in bucket]
        self.assertEqual(len(latencies), 50)
        worst = max(latencies)
        self.assertLess(worst, 0.18, f"next-question took {worst*1000:.1f}ms")
        # Same answers (none recorded yet) -> identical first question on both counters.
        self.assertEqual(first_questions["conc-a"], first_questions["conc-b"], "closure")

        # Explicit alias routing over HTTP and action discovery.
        status, body, _ = self.http_post("/v1/actions/get-next-board-question",
                                         {"shift_id": "conc-a"})
        self.assertEqual(status, 200)
        self.assertEqual(body["result"]["board"], "closure")
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request("GET", "/v1/actions")
            response = conn.getresponse()
            actions = json.loads(response.read())["actions"]
        finally:
            conn.close()
        for name in ("stage-board-copy-draft", "plan-board-verification",
                     "schedule-board-verification", "next-board-question",
                     "submit-board-report", "publish-verified-board-set",
                     "query-current-board-notices", "record-late-board-callback",
                     "get-verification-shift"):
            self.assertIn(name, actions)

    def test_two_counters_concurrently_walk_complete_paths(self):
        def walk(shift_id, truth_id):
            current = self.app.dispatch("next-board-question", {"shift_id": shift_id})[0]
            calls = 0
            while current["status"] != "identified":
                board = current["board"]
                current = self.app.dispatch("submit-board-report", {
                    "shift_id": shift_id, "board": board,
                    "text": self.texts[truth_id][board]})[0]
                calls += 1
            return shift_id, current["set_id"], calls
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(lambda args: walk(*args),
                                     (("conc-a", "set-alpha"), ("conc-b", "set-delta"))))
        self.assertEqual({sid: (set_id, calls) for sid, set_id, calls in outcomes},
                         {"conc-a": ("set-alpha", 2), "conc-b": ("set-delta", 1)})


class CliAndResolverTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name) / "cli.sqlite3"

    def test_cli_stages_fixture_and_reports_numbers_through_alias(self):
        import subprocess
        import sys
        staged = subprocess.run(
            [sys.executable, "-m", "service", "--db", str(self.db),
             "stage-board-copy-draft", "--input", str(FIXTURES / "board-batch.json")],
            cwd=REPO, check=True, capture_output=True, text=True)
        body = json.loads(staged.stdout)["result"]
        self.assertEqual(body["copy_count"], 12)
        planned = subprocess.run(
            [sys.executable, "-m", "service", "--db", str(self.db),
             "plan-copy-verification", "--json",
             json.dumps({"draft_id": "board-batch-12"})],
            cwd=REPO, check=True, capture_output=True, text=True)
        result = json.loads(planned.stdout)["result"]
        self.assertEqual((result["worst_calls"], result["average_calls"]), (2, 1.5))

    def test_fuzzy_resolver_is_conservative(self):
        self.assertIs(bv.resolve_action("stage-board-copies"),
                      ACTIONS["stage-board-copy-draft"])
        self.assertIsNotNone(bv.resolve_action("board-copy-plan"))
        self.assertIsNone(bv.resolve_action("totally-unrelated-action"))


if __name__ == "__main__":
    unittest.main()
