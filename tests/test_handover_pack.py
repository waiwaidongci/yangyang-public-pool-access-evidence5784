"""Acceptance tests for the shift-handover review pack subsystem.

These tests encode the task contract: the 12-inquiry / 60-check morning
world (40 bookable, 20 pending), the immutable draft -> next-shift preparation
-> leader signing flow around four correction materials and five transitions,
the Pareto dominance acceptance rule, reader-bound permission masking, retry
dedup and twelve-lane concurrent generation/read-back of forty packs.
"""
from concurrent.futures import ThreadPoolExecutor
import json
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest

from service.application import Application
from service.domain import workflow
from service.errors import ServiceError
from service.http_api import ApiServer
from tests.test_cycle import EvidenceCase


ANCHORS = [f"C-Q{i:02d}-1" for i in range(1, 7)]
WEAK_ANCHORS = [f"C-Q{i:02d}-1" for i in range(7, 13)]
SHELF = "willow-desk"
LEADER = "shift-leader"
NEXT = "next-clerk"
MORNING = "morning-clerk"


class HandoverPackCase(EvidenceCase):
    def seed_world(self):
        return self.call("seed-handover-shift", {})

    def draft(self, pack="P1", items=None, actor=MORNING, shift="morning"):
        return self.call("draft-review-pack", {
            "shelf": SHELF, "pack": pack, "actor": actor, "channel": "pool-desk",
            "shift": shift, "items": items if items is not None else ANCHORS})

    def corrections(self, seed):
        for material in seed["canonical_corrections"]:
            yield self.call("publish-handover-correction", {
                "shelf": SHELF, "correction": material["correction"],
                "actor": LEADER, "targets": material["targets"]})

    def sign(self, pack="P1", actor=LEADER):
        return self.call("sign-review-pack",
                         {"shelf": SHELF, "pack": pack, "actor": actor,
                          "channel": "pool-desk"})

    def narrow_next_clerk(self):
        return self.call("register-audience", {
            "shelf": SHELF, "actor": NEXT, "expected_epoch": 1, "expires": 240,
            "role": "editor", "channels": ["pool-desk"],
            "scopes": ["handover-review"], "sponsor": "willow-org"})


class SeedAndReconciliationTests(HandoverPackCase):
    def test_seed_has_twelve_inquiries_five_checks_each_40_20(self):
        seed = self.seed_world()
        self.assertEqual(seed["inquiry_count"], 12)
        self.assertEqual(seed["check_count"], 60)
        self.assertEqual(seed["bookable_count"], 40)
        self.assertEqual(seed["pending_count"], 20)
        self.assertEqual(seed["p1_items"], ANCHORS)
        self.assertEqual(seed["limited_checks"], ["C-Q01-1", "C-Q02-1"])
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute(
                "SELECT COUNT(*) c FROM handover_inquiries WHERE shelf=?", (SHELF,)).fetchone()["c"], 12)
            self.assertEqual(db.execute(
                "SELECT COUNT(*) c FROM handover_checks WHERE shelf=?", (SHELF,)).fetchone()["c"], 60)
            per_inquiry = [r["c"] for r in db.execute(
                "SELECT COUNT(*) c FROM handover_checks WHERE shelf=? GROUP BY inquiry ORDER BY inquiry",
                (SHELF,)).fetchall()]
            self.assertEqual(per_inquiry, [5] * 12)

    def test_renewal_keeps_stable_identity_but_legacy_record_reads_zero(self):
        self.seed_world()
        report = self.call("reconcile-shift-handover", {"shelf": SHELF})
        self.assertEqual(report["actual_check_count"], 60)
        self.assertEqual(report["distinct_inquiry_count"], 12)
        self.assertEqual(report["recorded_check_count"], 0)
        self.assertEqual(report["discrepancy"], 60)
        self.assertTrue(report["renewal_anomaly"])
        group = report["identity_groups"][0]
        self.assertEqual((group["actor"], group["channel"], group["scope"], group["sponsor"]),
                         (MORNING, "pool-desk", "pool-access-check", "willow-org"))
        record = report["handover_records"][0]
        self.assertEqual(record["recorded_checks"], 0)
        self.assertEqual(record["profile_epochs"], [1, 2])

    def test_seed_is_idempotent(self):
        first = self.seed_world()
        second = self.seed_world()
        self.assertFalse(first["replayed"])
        self.assertTrue(second["replayed"])
        self.assertEqual(second["check_count"], 60)
        self.assertEqual(self.call("reconcile-shift-handover", {"shelf": SHELF})["actual_check_count"], 60)


class DraftWorkflowTests(HandoverPackCase):
    def test_draft_freezes_six_items_judgments_and_dates(self):
        self.seed_world()
        draft = self.draft()
        self.assertEqual(draft["status"], "draft")
        self.assertEqual(draft["quota"], 6)
        self.assertEqual(draft["item_count"], 6)
        self.assertEqual(draft["covered_inquiry_count"], 6)
        self.assertEqual(draft["new_pending_count"], 0)
        self.assertEqual(draft["current_pending_count"], 0)
        self.assertEqual([item["check_id"] for item in draft["items"]], ANCHORS)
        self.assertTrue(all(item["draft_status"] == "bookable" for item in draft["items"]))
        self.assertTrue(all(item["date"] == "2026-12-12" for item in draft["items"]))
        self.assertTrue(all(item["draft_judgment"] for item in draft["items"]))

    def test_draft_enforces_fixed_quota_distinct_known_slots(self):
        self.seed_world()
        self.expect_error("draft-review-pack",
                          {"shelf": SHELF, "pack": "P-BAD1", "items": ANCHORS[:5]},
                          422, "pack_quota")
        self.expect_error("draft-review-pack",
                          {"shelf": SHELF, "pack": "P-BAD2", "items": ANCHORS + ["C-Q07-2"]},
                          422, "pack_quota")
        self.expect_error("draft-review-pack",
                          {"shelf": SHELF, "pack": "P-BAD3", "items": [ANCHORS[0]] * 6},
                          422, "duplicate_pack_item")
        self.expect_error("draft-review-pack",
                          {"shelf": SHELF, "pack": "P-BAD4",
                           "items": [f"C-MISSING-{i}" for i in range(6)]},
                          404, "check_unknown")

    def test_same_pack_number_keeps_immutable_selection_and_replays(self):
        self.seed_world()
        first = self.draft()
        second = self.draft()
        self.assertFalse(first["replayed"])
        self.assertTrue(second["replayed"])
        self.assertEqual(second["selection_digest"], first["selection_digest"])
        reversed_items = list(reversed(ANCHORS))
        self.expect_error("draft-review-pack",
                          {"shelf": SHELF, "pack": "P1", "items": reversed_items},
                          409, "pack_conflict")

    def test_next_shift_preparation_records_persist_through_signing(self):
        self.seed_world()
        self.draft()
        ack = self.call("acknowledge-review-draft",
                        {"shelf": SHELF, "pack": "P1", "actor": NEXT, "channel": "pool-desk"})
        self.assertEqual(ack["status"], "preparing")
        self.assertTrue(ack["changed"])
        prep = self.call("record-pack-preparation", {
            "shelf": SHELF, "pack": "P1", "actor": NEXT, "channel": "pool-desk",
            "items": [{"check": "C-Q01-1", "status": "started", "note": "调取限阅授权函"},
                      {"check": "C-Q06-1", "status": "preparing"}]})
        self.assertEqual({row["check_id"]: row["status"] for row in prep["preparation"]},
                         {"C-Q01-1": "started", "C-Q06-1": "preparing"})
        # Preparation for a check outside the pack is rejected.
        self.expect_error("record-pack-preparation", {
            "shelf": SHELF, "pack": "P1", "actor": NEXT, "channel": "pool-desk",
            "items": [{"check": "C-Q07-1", "status": "started"}]},
            404, "pack_item_unknown")
        # The records survive the leader signature.
        signed = self.sign()
        stored = {row["check_id"]: row for row in signed["preparation"]}
        self.assertEqual(stored["C-Q01-1"]["status"], "started")
        self.assertEqual(stored["C-Q06-1"]["status"], "preparing")
        history = self.call("list-pack-preparation",
                            {"shelf": SHELF, "pack": "P1", "actor": LEADER,
                             "channel": "pool-desk"})
        self.assertEqual(len(history["preparation"]), 2)
        guidance = {entry["check"]: entry for entry in signed["duty_guidance"]}
        self.assertEqual(guidance["C-Q01-1"]["prep_status"], "started")
        self.assertEqual(guidance["C-Q06-1"]["prep_status"], "preparing")


class P1SigningScenarioTests(HandoverPackCase):
    def _run_p1_to_signing(self):
        seed = self.seed_world()
        self.draft()
        self.call("acknowledge-review-draft",
                  {"shelf": SHELF, "pack": "P1", "actor": NEXT, "channel": "pool-desk"})
        self.call("record-pack-preparation", {
            "shelf": SHELF, "pack": "P1", "actor": NEXT, "channel": "pool-desk",
            "items": [{"check": item, "status": "started"} for item in ANCHORS]})
        transition_counts = [result["transition_count"] for result in self.corrections(seed)]
        self.assertEqual(transition_counts, [1, 1, 2, 1])
        return seed

    def test_four_materials_five_transitions_then_sign_with_basis(self):
        self._run_p1_to_signing()
        entering = self.call("enter-pack-signing",
                             {"shelf": SHELF, "pack": "P1", "actor": LEADER,
                              "channel": "pool-desk"})
        self.assertEqual(entering["status"], "signing")
        signed = self.sign()
        self.assertEqual(signed["status"], "signed")
        self.assertEqual(signed["covered_inquiry_count"], 6)
        self.assertEqual(signed["new_pending_count"], 5)
        self.assertEqual(signed["current_pending_count"], 5)
        self.assertEqual(signed["actionable_count"], 1)
        self.assertEqual(signed["pending_slot_count"], 5)
        # The whole shift backlog moves 20 -> 25.
        self.assertEqual(signed["shift_pending_count"], 25)
        self.assertEqual(signed["shift_bookable_count"], 35)
        basis = signed["decision_basis"]
        self.assertEqual(basis["correction_count"], 4)
        self.assertEqual([t["correction"] for t in basis["transitions"]],
                         ["CORR-1", "CORR-2", "CORR-3", "CORR-3", "CORR-4"])
        self.assertEqual({t["to_status"] for t in basis["transitions"]}, {"pending"})
        self.assertEqual(basis["dominance"]["frontier"], ["P1"])
        # The leader-facing guidance makes the affected officer's next step explicit.
        officers = {row["duty_actor"]: row for row in signed["affected_officers"]}
        self.assertEqual(officers[NEXT]["continue_count"], 5)
        self.assertEqual(officers[NEXT]["finish_count"], 1)
        guidance = {g["check"]: g for g in signed["duty_guidance"]}
        for check in ANCHORS[:5]:
            self.assertFalse(guidance[check]["actionable"])
            self.assertTrue(guidance[check]["continue_preparing"])
            self.assertEqual(guidance[check]["recommended_action"],
                             "continue-supplement-materials")
        self.assertTrue(guidance["C-Q06-1"]["actionable"])
        self.assertFalse(guidance["C-Q06-1"]["continue_preparing"])

    def test_signed_pack_never_treats_pending_items_as_actionable(self):
        self._run_p1_to_signing()
        signed = self.sign()
        dispositions = {item["check_id"]: item for item in signed["items"]}
        for check in ANCHORS[:5]:
            self.assertEqual(dispositions[check]["current_status"], "pending")
            self.assertFalse(dispositions[check]["actionable"])
        self.assertEqual(dispositions["C-Q06-1"]["current_status"], "bookable")
        self.assertTrue(dispositions["C-Q06-1"]["actionable"])

    def test_draft_stays_replayable_with_original_judgments_and_dates_after_signing(self):
        self._run_p1_to_signing()
        self.sign()
        draft = self.call("read-review-draft",
                          {"shelf": SHELF, "pack": "P1", "actor": LEADER,
                           "channel": "pool-desk"})
        self.assertEqual(draft["view"], "draft")
        self.assertEqual(draft["status"], "signed")
        self.assertEqual(len(draft["items"]), 6)
        self.assertEqual([item["draft_status"] for item in draft["items"]],
                         ["bookable"] * 6)
        self.assertEqual([item["draft_judgment"] for item in draft["items"]],
                          [item["judgment"] for item in draft["items"]])
        self.assertEqual({item["date"] for item in draft["items"]}, {"2026-12-12"})
        # The frozen draft metrics still describe draft time (zero new pending).
        self.assertEqual(draft["metrics"]["new_pending_count"], 0)
        signed = self.call("read-signed-review-pack",
                           {"shelf": SHELF, "pack": "P1", "actor": LEADER,
                            "channel": "pool-desk"})
        self.assertEqual(signed["new_pending_count"], 5)
        # Signing again returns the same signed decision (domain replay).
        again = self.sign()
        self.assertTrue(again["replayed"])
        self.assertEqual(again["signed_at"], signed["signed_at"])

    def test_signed_endpoint_requires_signature(self):
        self.seed_world()
        self.draft()
        self.expect_error("read-signed-review-pack",
                          {"shelf": SHELF, "pack": "P1", "actor": LEADER,
                           "channel": "pool-desk"},
                          409, "pack_not_signed")
        self.expect_error("sign-review-pack",
                          {"shelf": SHELF, "pack": "MISSING", "actor": LEADER},
                          404, "review_pack_unknown")

    def test_current_list_reflects_corrections(self):
        seed = self.seed_world()
        self.draft()
        before = self.call("current-handover-list",
                           {"shelf": SHELF, "actor": LEADER, "channel": "pool-desk"})
        self.assertEqual(before["total_checks"], 60)
        self.assertEqual(before["counts"], {"bookable": 40, "pending": 20})
        for result in self.corrections(seed):
            self.assertTrue(result["transition_count"] >= 1)
        after = self.call("current-handover-list",
                          {"shelf": SHELF, "actor": LEADER, "channel": "pool-desk"})
        self.assertEqual(after["counts"], {"bookable": 35, "pending": 25})
        self.assertEqual(after["current_pending_count"], 25)


class DominanceTests(HandoverPackCase):
    def _two_packs_with_transitions(self):
        seed = self.seed_world()
        self.draft("P1", ANCHORS)
        self.draft("P2", WEAK_ANCHORS)
        for material in seed["canonical_corrections"]:
            self.call("publish-handover-correction", {
                "shelf": SHELF, "correction": material["correction"],
                "actor": LEADER, "targets": material["targets"]})
        return seed

    def test_dominated_poorer_pack_cannot_be_accepted(self):
        self._two_packs_with_transitions()
        # P1 covers 6 inquiries with 5 newly pending; P2 covers 6 with 0.
        comparison = self.call("compare-review-packs",
                               {"shelf": SHELF, "pack": "P2"})
        self.assertFalse(comparison["acceptable"])
        self.assertEqual(comparison["dominating_packs"], ["P1"])
        self.assertIn("P1", comparison["frontier"])
        with self.assertRaises(ServiceError) as caught:
            self.sign("P2")
        self.assertEqual((caught.exception.status, caught.exception.code), (409, "pack_dominated"))
        details = caught.exception.details
        self.assertEqual([p["pack"] for p in details["dominating_packs"]], ["P1"])
        # The better pack is accepted.
        signed = self.sign("P1")
        self.assertEqual(signed["status"], "signed")

    def test_equal_metrics_are_ties_and_both_may_sign(self):
        self.seed_world()
        self.draft("PA", ANCHORS)
        self.draft("PB", ANCHORS)
        comparison = self.call("compare-review-packs", {"shelf": SHELF})
        pa = next(p for p in comparison["packs"] if p["pack"] == "PA")
        pb = next(p for p in comparison["packs"] if p["pack"] == "PB")
        self.assertFalse(pa["dominated"])
        self.assertFalse(pb["dominated"])
        self.assertEqual(self.sign("PA")["status"], "signed")
        self.assertEqual(self.sign("PB")["status"], "signed")

    def test_partial_strict_dimension_still_dominates(self):
        # P-A covers six inquiries / three new pending; P-B covers five
        # inquiries / three new pending: equal new dimension, coverage stricter.
        self.seed_world()
        pa_items = ANCHORS  # Q-01..Q-06, six distinct inquiries
        # Six slots but only five inquiries: C-Q01 appears twice (seq 1 and 2).
        pb_items = ["C-Q01-1", "C-Q02-1", "C-Q03-1", "C-Q04-1", "C-Q05-1", "C-Q01-2"]
        self.draft("PA", pa_items)
        self.draft("PB", pb_items)
        for check in ANCHORS[:3]:
            self.call("publish-handover-correction", {
                "shelf": SHELF, "correction": f"C-{check}", "actor": LEADER,
                "targets": [check]})
        report = self.call("compare-review-packs", {"shelf": SHELF, "pack": "PB"})
        self.assertFalse(report["acceptable"])
        self.assertEqual(report["dominating_packs"], ["PA"])
        self.expect_error("sign-review-pack",
                          {"shelf": SHELF, "pack": "PB", "actor": LEADER},
                          409, "pack_dominated")


class PermissionMaskingTests(HandoverPackCase):
    def test_narrowed_reader_sees_draft_skeletons_but_masked_signed_and_roster(self):
        self.seed_world()
        self.draft()
        # Leader signs while holding the limited scope (full fidelity basis).
        signed_leader = self.sign()
        self.assertIn("decision_basis", signed_leader)
        self.assertEqual(signed_leader["restricted_item_count"], 0)
        # The next-shift officer initially holds the limited scope.
        before = self.call("read-signed-review-pack",
                            {"shelf": SHELF, "pack": "P1", "actor": NEXT,
                             "channel": "pool-desk"})
        self.assertIn("decision_basis", before)
        # Permission is narrowed after the draft due to a rejected access path:
        # the new epoch drops handover-limited while keeping the desk channel.
        narrowed = self.narrow_next_clerk()
        self.assertEqual(narrowed["epoch"], 2)
        export = self.call("check-audience-export", {
            "shelf": SHELF, "actor": NEXT, "channel": "pool-desk",
            "required_scopes": ["handover-limited"]})
        self.assertFalse(export["ready"])
        self.assertEqual(export["missing"], ["handover-limited"])

        draft_view = self.call("read-review-draft",
                               {"shelf": SHELF, "pack": "P1", "actor": NEXT,
                                "channel": "pool-desk"})
        self.assertEqual(len(draft_view["items"]), 6)
        self.assertEqual(draft_view["visible_item_count"], 4)
        self.assertEqual(draft_view["restricted_item_count"], 2)
        self.assertEqual(draft_view["covered_inquiry_count"], 4)
        restricted = [item for item in draft_view["items"] if item["restricted"]]
        self.assertEqual([item["check_id"] for item in restricted],
                         ["C-Q01-1", "C-Q02-1"])
        for item in restricted:
            self.assertIsNone(item["text"])
            self.assertTrue(item["draft_judgment"])
            self.assertEqual(item["date"], "2026-12-12")
        visible_texts = [item["text"] for item in draft_view["items"] if not item["restricted"]]
        self.assertTrue(all("核对" in text for text in visible_texts))

        signed_view = self.call("read-signed-review-pack",
                                {"shelf": SHELF, "pack": "P1", "actor": NEXT,
                                 "channel": "pool-desk"})
        self.assertTrue(signed_view.get("basis_redacted"))
        self.assertNotIn("decision_basis", signed_view)
        stubs = [item for item in signed_view["items"] if item.get("restricted")]
        self.assertEqual([item["check_id"] for item in stubs], ["C-Q01-1", "C-Q02-1"])
        for stub in stubs:
            self.assertNotIn("status", stub)
            self.assertNotIn("text", stub)
            self.assertNotIn("actionable", stub)
        self.assertEqual(signed_view["covered_inquiry_count"], 4)

        roster = self.call("current-handover-list",
                           {"shelf": SHELF, "actor": NEXT, "channel": "pool-desk"})
        self.assertEqual(roster["visible_checks"], 58)
        self.assertEqual(roster["restricted_checks"], 2)
        # The two limited checks are still bookable in this no-correction run.
        self.assertEqual(roster["visible_counts"], {"bookable": 38, "pending": 20})
        self.assertNotIn("counts", roster)
        q1 = next(inq for inq in roster["inquiries"] if inq["inquiry"] == "Q-01")
        self.assertEqual(q1["visible_counts"], {"bookable": 2, "pending": 2})
        self.assertEqual([c["check"] for c in q1["checks"] if c.get("restricted")],
                         ["C-Q01-1"])
        # A channel the profile no longer carries is refused.
        self.expect_error("current-handover-list",
                          {"shelf": SHELF, "actor": NEXT, "channel": "handover-desk"},
                          403, "channel_denied")

    def test_leader_keeps_full_fidelity_after_other_reader_narrowing(self):
        self.seed_world()
        self.draft()
        self.sign()
        self.narrow_next_clerk()
        leader_draft = self.call("read-review-draft",
                                 {"shelf": SHELF, "pack": "P1", "actor": LEADER,
                                  "channel": "pool-desk"})
        self.assertEqual(leader_draft["restricted_item_count"], 0)
        self.assertEqual(leader_draft["covered_inquiry_count"], 6)
        self.assertTrue(all(item["text"] for item in leader_draft["items"]))
        leader_list = self.call("current-handover-list",
                                {"shelf": SHELF, "actor": LEADER, "channel": "pool-desk"})
        self.assertEqual(leader_list["counts"], {"bookable": 40, "pending": 20})


class RetryDeduplicationTests(HandoverPackCase):
    def test_retry_registration_never_double_counts(self):
        self.seed_world()
        self.draft()
        before_list = self.call("current-handover-list",
                                {"shelf": SHELF, "actor": LEADER, "channel": "pool-desk"})
        before_draft = self.call("read-review-draft",
                                 {"shelf": SHELF, "pack": "P1", "actor": LEADER,
                                  "channel": "pool-desk"})
        first = self.call("register-handover-retry",
                          {"shelf": SHELF, "check": "C-Q01-1", "retry": "retry-001",
                           "actor": NEXT})
        second = self.call("register-handover-retry",
                           {"shelf": SHELF, "check": "C-Q01-1", "retry": "retry-002",
                           "actor": NEXT})
        duplicate = self.call("register-handover-retry",
                              {"shelf": SHELF, "check": "C-Q01-1", "retry": "retry-001",
                               "actor": NEXT})
        self.assertTrue(first["registered"])
        self.assertTrue(second["registered"])
        self.assertFalse(duplicate["registered"])
        self.assertEqual(second["retry_count"], 2)
        self.assertEqual(second["check_count"], 60)
        after_list = self.call("current-handover-list",
                               {"shelf": SHELF, "actor": LEADER, "channel": "pool-desk"})
        after_draft = self.call("read-review-draft",
                                {"shelf": SHELF, "pack": "P1", "actor": LEADER,
                                 "channel": "pool-desk"})
        self.assertEqual(after_list["total_checks"], before_list["total_checks"])
        self.assertEqual(after_list["counts"], before_list["counts"])
        self.assertEqual(after_draft["item_count"], before_draft["item_count"])
        self.assertEqual(after_draft["metrics"], before_draft["metrics"])
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute(
                "SELECT COUNT(*) c FROM handover_checks WHERE shelf=?", (SHELF,)).fetchone()["c"], 60)
            self.assertEqual(db.execute(
                "SELECT COUNT(*) c FROM handover_check_retries").fetchone()["c"], 2)
        self.expect_error("register-handover-retry",
                          {"shelf": SHELF, "check": "C-UNKNOWN", "retry": "r-x"},
                          404, "check_unknown")


class ConcurrencyAndHttpTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db = Path(self.directory.name) / "handover.sqlite3"
        self.app = Application(self.db, workflow.configure, workflow.ACTIONS,
                               workflow.REPLAY_ACTIONS)
        self.seed = self.app.dispatch("seed-handover-shift", {})[0]

    def call(self, action, body):
        return self.app.dispatch(action, body)[0]

    def test_twelve_lanes_concurrently_generate_and_read_back_forty_packs(self):
        check_ids = [f"C-Q{i:02d}-{k}" for i in range(1, 13) for k in range(1, 6)]

        def items_for(number):
            return [check_ids[(number * 7 + j * 11) % 60] for j in range(6)]

        def create(number):
            self.app.dispatch("draft-review-pack", {
                "shelf": SHELF, "pack": f"LP-{number:02d}", "actor": "load-duty",
                "channel": "pool-desk", "shift": "soak", "items": items_for(number)})

        with ThreadPoolExecutor(max_workers=12) as pool:
            list(pool.map(create, range(1, 41)))
        listed = self.call("list-review-packs", {"shelf": SHELF, "shift": "soak", "limit": 100})
        self.assertEqual(listed["count"], 40)

        errors = []
        latencies = []
        lock = threading.Lock()

        def lane(lane_id):
            for number in range(1, 41):
                pack = f"LP-{number:02d}"
                common = {"shelf": SHELF, "pack": pack, "actor": "load-duty",
                          "channel": "pool-desk"}
                started = time.perf_counter()
                try:
                    self.app.dispatch("draft-review-pack",
                                      dict(common, shift="soak", items=items_for(number)))
                    readback = self.app.dispatch("get-review-pack", common)[0]
                    self.assertEqual(readback["pack"], pack)
                    self.assertEqual(readback["item_count"], 6)
                except Exception as exc:  # noqa: BLE001
                    with lock:
                        errors.append(repr(exc))
                finally:
                    with lock:
                        latencies.append((time.perf_counter() - started) * 1000)

        with ThreadPoolExecutor(max_workers=12) as pool:
            list(pool.map(lane, range(12)))
        self.assertEqual(errors, [])
        latencies.sort()
        self.assertLess(latencies[-1], 2000, latencies[-1])
        self.assertLess(latencies[int(len(latencies) * 0.99)], 250)

    def test_http_stack_serves_seed_draft_and_readback(self):
        api = ApiServer(("127.0.0.1", 0), self.app)
        self.addCleanup(api.server_close)
        worker = threading.Thread(target=api.serve_forever,
                                  kwargs={"poll_interval": 0.02}, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(api.shutdown)
        host, port = api.server_address

        def post(action, body):
            conn = HTTPConnection(host, port, timeout=5)
            self.addCleanup(conn.close)
            raw = json.dumps(body).encode("utf-8")
            conn.request("POST", f"/v1/actions/{action}", body=raw,
                         headers={"Content-Type": "application/json",
                                  "Content-Length": str(len(raw))})
            response = conn.getresponse()
            payload = json.loads(response.read().decode("utf-8"))
            return response.status, payload

        status, actions = self._get_actions(host, port)
        self.assertEqual(status, 200)
        for name in ("seed-handover-shift", "draft-review-pack", "sign-review-pack",
                     "read-review-draft", "current-handover-list", "register-handover-retry"):
            self.assertIn(name, actions["actions"])
        status, body = post("draft-review-pack", {
            "shelf": SHELF, "pack": "HTTP-P1", "actor": LEADER, "channel": "pool-desk",
            "items": ANCHORS})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["result"]["covered_inquiry_count"], 6)
        status, body = post("read-review-pack",
                            {"shelf": SHELF, "pack": "HTTP-P1", "actor": LEADER,
                             "channel": "pool-desk"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["result"]["status"], "draft")

    @staticmethod
    def _get_actions(host, port):
        conn = HTTPConnection(host, port, timeout=5)
        try:
            conn.request("GET", "/v1/actions")
            response = conn.getresponse()
            return response.status, json.loads(response.read().decode("utf-8"))
        finally:
            conn.close()


class ScenarioFixtureTests(unittest.TestCase):
    def test_handover_scenario_fixture_plays_end_to_end(self):
        from service.scenario import load_steps, play
        fixture = Path(__file__).resolve().parents[1] / "fixtures" / "handover-pack.json"
        with TemporaryDirectory() as directory:
            app = Application(Path(directory) / "handover-scenario.sqlite3",
                              workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)
            result = play(app, load_steps(fixture))
            self.assertEqual(result["passed"], len(result["steps"]))
            error_steps = [s for s in result["steps"] if s["action"] == "sign-review-pack"
                           and s["result"].get("error", {}).get("code") == "pack_dominated"]
            self.assertTrue(error_steps, "expected the dominated P2 signing to be rejected")


if __name__ == "__main__":
    unittest.main()
