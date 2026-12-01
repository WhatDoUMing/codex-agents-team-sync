from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from aams_orders import EVENT_BINDING_CONFLICT
from aams_projects import ProjectBoard
from cas_loop_flow import Conflict
import sync
from test_aams_projects import ProjectFixture


def employee(id, proof=None):
    row = {"id": id, "name": id, "task_id": "task-" + id, "task_title": "Scope for " + id}
    if proof:
        row.update(event_type="test." + id, rule="Route " + id, proof_kind=proof)
    return row


class DelegationFixture(ProjectFixture):
    roles = {
        **ProjectFixture.roles,
        "test.project": ("Project manager", "manager"),
        "test.team": ("Department lead", "lead"),
        "test.other": ("Other department lead", "alternate"),
        "test.pixels": ("Route pixels", "pixels"),
        "test.publish": ("Route publish", "publish"),
        "test.audit": ("Route audit", "audit"),
    }


class DelegationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.f = DelegationFixture(self.root)
        self.board = self.f.board
        self.board.configure({
            "project": {"id": "tp", "name": "潮核",
                        "manager": {"id": "manager", "event_type": "test.project", "rule": "Project manager"}},
            "departments": [
                {"id": "other", "name": "Other", "lead": "alternate", "mainline": "Other work",
                 "scope_type": "test.other", "scope_rule": "Other department lead", "delegation_only": True,
                 "employees": [employee("alternate")]},
                {"id": "release", "name": "Release", "lead": "lead", "mainline": "Pixel regression and release",
                 "scope_type": "test.team", "scope_rule": "Department lead", "delegation_only": True,
                 "employees": [employee("lead"), employee("pixels", "result"),
                               employee("publish", "pr"), employee("audit", "review"), employee("observer")]},
            ],
        })
        (self.root / "field").mkdir()

    def issue(self, id="parent", version=0):
        return self.board.issue_delegation(id, "tp", "delivery-task", version, "Check candidate", "Compare pixels and deliver PR")

    def finish(self, run, receipt, *, which_session=None, token=None):
        session = f"11111111-0000-0000-0000-{(which_session or run):012d}"
        self.f.finish(run, receipt, token=token, session=session)
        self.board.tick()
        return session

    def delegation(self):
        return self.board.view("tp")["delegations"][0]

    def detail(self, run):
        return json.loads(self.f.sent[run-1]["detail"])

    def record(self, run, outcome="passed", **proof):
        data = self.detail(run)
        path = self.root / data["evidence_file"]
        record = {"change_id": data["change_id"], "task_id": data["task_id"],
                  "version": data["version"], "outcome": outcome, **proof}
        path.write_text(json.dumps(record), encoding="utf-8")
        return data["evidence_file"], path

    def choose(self, order=None):
        self.issue()
        self.board.tick()
        self.finish(1, "DEPARTMENT release | This pool owns the regression and delivery")
        self.board.tick()
        order = order or [["pixels", "Compare the rendered sole in columns A | B"],
                          ["publish", "Open the permitted candidate pull request"],
                          ["audit", "Independently compare the actual candidate and PR"]]
        self.finish(2, "STAFF | " + json.dumps(order))
        self.board.tick()

    def test_delegation_matches_only_both_actual_decisions_and_orders_verified_staff(self):
        self.choose()
        self.assertEqual([event["type"] for event in self.f.sent], ["test.project", "test.team", "test.pixels"])
        self.assertNotIn("department", {k for k, v in self.detail(1).items() if v})
        self.assertEqual(self.detail(2)["parent_id"], "parent")
        self.assertEqual(self.detail(3)["instruction"], "Compare the rendered sole in columns A | B")
        root = self.delegation()
        department, = root["children"]
        pixels, publish, audit = department["children"]
        self.assertEqual((department["assigned_run_id"], department["delegated_by"]), (1, "manager"))
        self.assertEqual((pixels["assigned_run_id"], pixels["delegated_by"]), (2, "lead"))
        self.assertEqual((publish["state"], audit["state"]), ("waiting", "waiting"))
        self.assertEqual((publish["predecessor_id"], audit["predecessor_id"]), (pixels["id"], publish["id"]))
        candidate, commit = "a"*40, "b"*40
        pr = "https://github.com/example/private/pull/3"
        ref, _ = self.record(3, candidate=candidate, pixel_offset=0)
        self.finish(3, f"APPLIED_RESULT | 18 grounded poses compared | {ref}")
        self.board.tick()
        self.assertEqual(self.detail(4)["previous"]["candidate"], candidate)
        ref, _ = self.record(4, candidate=candidate, commit=commit, pr=pr)
        self.finish(4, f"APPLIED_RESULT | Opened verified private PR | {ref}")
        self.board.tick()
        self.assertEqual(self.detail(5)["previous"]["pr"], pr)
        ref, _ = self.record(5, candidate=candidate, commit=commit, pr=pr)
        audit_session = self.finish(5, f"APPLIED_RESULT | Confirmed the same head and capture | {ref}")
        self.assertEqual(len(self.f.sent), 5)
        board = ProjectBoard(self.f.database, None, self.root)
        item = board.view("tp")["delegations"][0]
        self.assertEqual(item["state"], "reported")
        review = item["children"][0]["children"][2]
        self.assertEqual(review["deliveries"][0]["session"], audit_session)
        self.assertEqual(review["deliveries"][0]["rules_version"], 1)
        self.assertEqual(board.attachment(review["id"], ref)["pr"], pr)

    def test_pause_supersede_same_key_and_reconcile_lost_post(self):
        self.board.pause_delegations("tp", True)
        self.assertEqual(self.issue(), self.issue())
        self.board.tick()
        self.assertFalse(self.f.sent)
        self.board.pause_delegations("tp", False)
        self.f.lose_reply = True
        self.board.tick()
        self.board.tick()
        self.assertEqual(len(self.f.sent), 1)
        self.issue("revision", 1)
        self.finish(1, "DEPARTMENT release | First decision came in late")
        self.board.tick()
        self.assertEqual(len(self.f.sent), 2)
        historical = self.board.view("tp")["delegations"][1]
        self.assertFalse(historical["current"])
        self.assertFalse(historical["children"])
        self.board.pause("tp", "release", True)
        self.finish(2, "DEPARTMENT release | Current decision")
        self.board.tick()
        self.assertEqual(len(self.f.sent), 2)
        self.board.pause("tp", "release", False)
        self.board.tick()
        self.assertEqual(self.detail(3)["version"], 2)

    def test_scope_and_independent_session_cannot_be_bypassed(self):
        with self.assertRaises(Conflict):
            self.board.issue("manual", "tp", "release", "person", "publish", "task-publish", 0, "Publish", "PR")
        self.issue()
        self.board.tick()
        self.finish(1, "DEPARTMENT release | Bound test")
        self.board.tick()
        self.finish(2, 'STAFF | [["pixels","Compare soles"]]', which_session=1)
        department = self.delegation()["children"][0]
        self.assertEqual(department["state"], "unverified")
        self.assertIn("同一 Codex 会话", department["deliveries"][0]["note"])
        self.assertFalse(department["children"])
        self.assertEqual(len(self.f.sent), 2)

    def test_personal_correction_revises_one_current_employee_and_keeps_existing_run(self):
        self.choose()
        original, publish, audit = self.delegation()["children"][0]["children"]
        command = ("correct-pixels", "tp", "release", "person", "pixels", original["task_id"], 1,
                   "Also verify stopping", "Include both headings", original["id"])
        self.assertEqual(self.board.issue(*command), {"id": "correct-pixels", "version": 2})
        self.assertEqual(self.board.issue(*command), {"id": "correct-pixels", "version": 2})
        with self.assertRaises(Conflict):
            self.board.issue("stale", *command[1:])
        self.finish(3, "APPLIED | Started the original version | field/original.json")
        self.board.tick()
        correction = self.detail(4)
        self.assertEqual((correction["agent"], correction["task_id"], correction["version"],
                          correction["root_id"], correction["corrects_change_id"]),
                         ("pixels", original["task_id"], 2, "parent", original["id"]))
        old, retained_publish, retained_audit, revised = self.delegation()["children"][0]["children"]
        self.assertEqual((old["deliveries"][0]["state"], old["deliveries"][0]["run_id"]), ("applied", 3))
        self.assertFalse(old["current"])
        self.assertEqual((retained_publish, retained_audit), (publish, audit))
        self.assertEqual((revised["version"], revised["current"]), (2, True))
        pixels = next(item for dep in self.board.view("tp")["departments"]
                      for item in dep["employees"] if item["id"] == "pixels")
        self.assertEqual((pixels["task"]["change_id"], pixels["task"]["version"]), ("correct-pixels", 2))
        ref, _ = self.record(4, candidate="a"*40)
        self.finish(4, f"APPLIED_RESULT | v2 verified | {ref}")
        self.board.tick()
        self.assertEqual((self.detail(5)["previous"]["id"], self.detail(5)["version"]), ("correct-pixels", 1))
        self.assertEqual(self.board.attachment("correct-pixels", ref)["version"], 2)

    def test_in_flight_sibling_keeps_actual_predecessor_receipt(self):
        self.choose()
        original = self.delegation()["children"][0]["children"][0]
        ref, _ = self.record(3, candidate="a"*40)
        self.finish(3, f"APPLIED_RESULT | v1 verified | {ref}")
        self.board.tick()
        self.assertEqual(self.detail(4)["previous"]["id"], original["id"])
        self.board.issue("correct-pixels", "tp", "release", "person", "pixels", original["task_id"], 1,
                         "Independent v2 check", "Document the result", original["id"])
        self.board.tick()
        new_ref, _ = self.record(5, candidate="b"*40)
        self.finish(5, f"APPLIED_RESULT | v2 verified | {new_ref}")
        sha, pr = "c"*40, "https://github.com/example/private/pull/3"
        published, _ = self.record(4, candidate="a"*40, commit=sha, pr=pr)
        self.finish(4, f"APPLIED_RESULT | Bound to the actual v1 dispatch | {published}")
        publisher = self.delegation()["children"][0]["children"][1]
        self.assertEqual((publisher["version"], publisher["state"]), (1, "reported"))

    def test_mapped_task_recovers_exact_pre_mapping_event_behind_current_revision(self):
        self.choose()
        ref, _ = self.record(3, candidate="a"*40)
        self.finish(3, f"APPLIED_RESULT | Prior result | {ref}")
        self.board.tick()
        rollover = "11111111-0000-0000-0000-000000000004"
        claimed = "2026-11-26T10:00:00Z"
        self.f.put("runs", 4, {"id": 4, "agent": "publish", "rule": "Route publish", "rules_version": 1,
                                "state": "claimed", "claimed_at": claimed, "session": rollover})
        self.board.tick()
        first_dispatch = self.f.sent[3]
        original = self.detail(4)
        original_ref = original["evidence_file"]
        self.assertNotIn("evidence_root", original)
        self.assertNotIn("evidence_binding", original)
        snapshot = self.root / "before-mapping.sqlite3"
        with sync.connect(self.f.database, readonly=True) as source, closing(sqlite3.connect(snapshot)) as target:
            source.backup(target)
        snapshot_contents = snapshot.read_bytes()

        with sync.connect(self.f.database) as db:
            db.execute("UPDATE aams_changes SET context=json_set(context,'$.evidence_root',?) WHERE id='parent'",
                       (str(self.root),))
            db.execute("UPDATE aams_dispatch SET state='unverified',note=? WHERE token=?",
                       (EVENT_BINDING_CONFLICT, first_dispatch["id"]))
        self.board.issue("correct-publish", "tp", "release", "person", "publish", original["task_id"], 1,
                         "Revised publishing scope", "Verify v2 independently", original["change_id"])
        self.board = ProjectBoard(self.f.database, self.f.loop, self.root, legacy_event_db=snapshot)
        self.assertEqual(snapshot.read_bytes(), snapshot_contents)
        self.board = ProjectBoard(self.f.database, self.f.loop, self.root)

        event = {**first_dispatch, "id": 4, "key": first_dispatch["id"], "source": "local", "routed": '["Route publish"]'}
        for key, value in [("version", 2), ("root_task_id", "another-job"), ("instruction", "Different order"),
                           ("evidence_file", original_ref.replace("field/", "field/../field/"))]:
            with self.subTest(legacy_field=key):
                alter = json.dumps({**original, key: value}, ensure_ascii=False, separators=(",", ":"))
                self.f.put("events", 4, {**event, "detail": alter})
                self.board.pause("tp", "release", True)
                self.board.tick()
                publisher = self.delegation()["children"][0]["children"][1]
                self.assertEqual(publisher["state"], "unverified")
                self.assertEqual(len(self.f.sent), 4)
        self.f.put("events", 4, event)
        self.board.pause("tp", "release", False)
        self.board.tick()
        _, publisher, audit, revision = self.delegation()["children"][0]["children"]
        self.assertFalse(publisher["current"])
        delivery, = publisher["deliveries"]
        self.assertEqual((delivery["state"], delivery["run_id"], delivery["claimed_at"], delivery["session"]),
                         ("running", 4, claimed, rollover))
        self.assertEqual((audit["state"], audit["version"], revision["state"], revision["version"]), ("waiting", 1, "ready", 2))
        self.assertEqual(len(self.f.sent), 4)

        pr = "https://github.com/example/fixture/pull/3"
        old_ref, _ = self.record(4, candidate="a"*40, commit="b"*40, pr=pr)
        self.assertEqual(old_ref, original_ref)
        self.finish(4, f"APPLIED_RESULT | Actual old result | {old_ref}")
        self.board.tick()
        _, publisher, audit, revision = self.delegation()["children"][0]["children"]
        self.assertEqual((publisher["state"], audit["state"], revision["version"]), ("reported", "waiting", 2))
        self.assertEqual(self.board.attachment(original["change_id"], old_ref)["pr"], pr)
        self.assertEqual(len(self.f.sent), 5)
        current_event = self.f.sent[-1]
        current = self.detail(5)
        self.assertEqual(current["evidence_binding"]["version"], 2)
        self.assertEqual(Path(current["evidence_root"]), self.root)
        current.pop("evidence_root")
        current.pop("evidence_binding")
        self.f.put("events", 5, {**current_event, "id": 5, "key": current_event["id"], "source": "local",
                                 "routed": '["Route publish"]', "detail": json.dumps(current, ensure_ascii=False, separators=(",", ":"))})
        self.board.tick()
        _, publisher, audit, revision = self.delegation()["children"][0]["children"]
        self.assertEqual((publisher["state"], audit["state"], revision["state"]), ("reported", "waiting", "unverified"))

    def test_initial_mapping_keeps_dispatched_event_if_original_post_reply_was_lost(self):
        self.issue()
        self.board.tick()
        self.finish(1, "DEPARTMENT release | First assignment")
        self.board.tick()
        self.finish(2, 'STAFF | [["pixels","Check the fixture"]]')
        self.f.lose_reply = True
        self.board.tick()
        original = self.detail(3)
        self.assertNotIn("evidence_root", original)
        before = self.delegation()["children"][0]["children"][0]["deliveries"][0]
        self.assertEqual((before["state"], before["event_id"]), ("sending", None))
        self.board = ProjectBoard(self.f.database, self.f.loop, self.root,
                                  task_evidence_paths={"tp": {"delivery-task": str(self.root)}})
        self.board.tick()
        current = self.delegation()["children"][0]["children"][0]["deliveries"][0]
        self.assertEqual((current["state"], current["event_id"], current["run_id"]), ("queued", 3, 3))
        self.assertEqual(len(self.f.sent), 3)

    def test_invalid_staff_order_does_not_persist_any_partial_subtask(self):
        self.choose([["pixels", "Measure"], ["audit", "Review without a PR"]])
        department = self.delegation()["children"][0]
        self.assertEqual(department["state"], "unverified")
        self.assertFalse(department["children"])
        self.assertEqual(len(self.f.sent), 2)

    def test_failed_evidence_waits_and_continuation_preserves_original_attachment(self):
        self.choose()
        ref, path = self.record(3, outcome="failed", pixel_offset=15)
        self.finish(3, f"APPLIED_RESULT | Sole moves 15 px right | {ref}")
        pixels, publish, _ = self.delegation()["children"][0]["children"]
        self.assertEqual((pixels["state"], publish["state"]), ("blocked", "waiting"))
        self.board.continue_change(pixels["id"], "pixels", 3)
        self.board.continue_change(pixels["id"], "pixels", 3)
        self.board.tick()
        next_ref, _ = self.record(4, candidate="a"*40, pixel_offset=0)
        self.assertNotEqual(ref, next_ref)
        self.finish(4, f"APPLIED_RESULT | Sole stays within tolerance | {next_ref}")
        self.board.tick()
        self.assertEqual(self.detail(5)["previous"]["candidate"], "a"*40)
        self.assertEqual(self.board.attachment(pixels["id"], ref)["pixel_offset"], 15)
        path.write_text(path.read_text(encoding="utf-8").replace("15", "0"), encoding="utf-8")
        with self.assertRaises(ValueError):
            self.board.attachment(pixels["id"], ref)

    def test_different_candidate_or_replaced_evidence_cannot_release_a_followup(self):
        self.choose()
        ref, path = self.record(3, candidate="a"*40, pixel_offset=0)
        self.finish(3, f"APPLIED_RESULT | Verified capture | {ref}")
        original = path.read_bytes()
        path.write_bytes(original.replace(b'pixel_offset": 0', b'pixel_offset": 15'))
        self.board.tick()
        self.assertEqual(len(self.f.sent), 3)
        path.write_bytes(original)
        self.board.tick()
        wrong, _ = self.record(4, candidate="c"*40, commit="b"*40, pr="https://github.com/example/private/pull/2")
        self.finish(4, f"APPLIED_RESULT | Candidate changed | {wrong}")
        self.board.tick()
        _, publish, audit = self.delegation()["children"][0]["children"]
        self.assertEqual((publish["state"], audit["state"]), ("unverified", "waiting"))
        self.assertEqual(len(self.f.sent), 4)
