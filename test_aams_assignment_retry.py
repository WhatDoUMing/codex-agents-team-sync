import hashlib
import http.client
import json
from pathlib import Path
import tempfile
from threading import Thread
import unittest

import sync
from cas_loop_flow import Conflict
from test_aams_delegations import DelegationFixture, employee
from web_server import create_server


MANIFEST = {"project": {"id": "tp", "name": "潮核", "manager": {"id": "manager", "event_type": "test.project", "rule": "Project manager"}},
            "departments": [{"id": "release", "name": "Release", "lead": "lead", "mainline": "Check evidence",
                             "scope_type": "test.team", "scope_rule": "Department lead", "delegation_only": True,
                             "employees": [employee("lead"), employee("pixels", "result"), employee("publish", "pr"),
                                           employee("audit", "review")]}]}


class AssignmentRetryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.fixture = DelegationFixture(self.root)
        self.board = self.fixture.board
        self.board.configure(MANIFEST)
        self.board.issue_delegation("parent", "tp", "delivery", 0, "Verified objective", "Verified acceptance")
        self.board.tick()

    def finish(self, run, words, session_run=None):
        session = f"11111111-0000-0000-0000-{(session_run or run):012d}"
        self.fixture.finish(run, words, session=session)
        self.board.tick()
        return session

    def corrupt_assignment(self, run, words):
        prefix = "AAMS/2 " + self.fixture.sent[run-1]["id"] + " "
        final = prefix + words
        first = final.encode("utf-16-le")[:1000].decode("utf-16-le")
        session = self.finish(run, first[len(prefix):])
        folder = self.fixture.loop.codex_home / "sessions/2026/11/26"
        folder.mkdir(parents=True)
        self.rollout = folder / ("rollout-test-" + session + ".jsonl")
        self.rollout.write_text(json.dumps({"type": "response_item", "timestamp": "2026-11-26T10:05:00Z",
                                            "payload": {"type": "message", "role": "assistant", "phase": "final_answer",
                                                        "content": [{"type": "output_text", "text": final}]}}) + "\n", encoding="utf-8")
        self.assertGreater(len(final.encode("utf-16-le")) // 2, 500)
        return final, session

    def failed_lead(self):
        self.finish(1, "DEPARTMENT release | Own decision")
        self.board.tick()
        words = 'STAFF | ' + json.dumps([["pixels", "像"*300], ["publish", "交"*180], ["audit", "审"*180]], ensure_ascii=False)
        final, session = self.corrupt_assignment(2, words)
        department, = self.board.view("tp")["delegations"][0]["children"]
        self.assertEqual((department["state"], department["children"]), ("unverified", []))
        return {"id": department["id"], "project": "tp", "root_id": "parent", "expected_version": 1,
                "agent": "lead", "after_run": 2}, final, session

    def http(self, body, *, authenticated=True):
        port = self.server.server_address[1]
        headers = {"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}"}
        if authenticated:
            headers["Authorization"] = "Bearer " + self.server.access_token
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=4)
        try:
            connection.request("POST", "/api/aams/changes/retry-assignment", json.dumps(body), headers)
            with connection.getresponse() as response:
                return response.status, json.loads(response.read())
        finally:
            connection.close()

    def old_dispatch(self):
        with sync.connect(self.fixture.database, readonly=True) as db:
            return dict(db.execute("SELECT * FROM aams_dispatch WHERE run_id=2").fetchone())

    def test_failed_staff_retry_via_http_preserves_origin_and_assigns_distinct_round(self):
        request, final, session = self.failed_lead()
        original = self.old_dispatch()
        # Reopen a ledger with the pre-retry schema and all previously accepted receipts.
        with sync.connect(self.fixture.database) as db:
            db.execute("ALTER TABLE aams_dispatch DROP COLUMN assignment_retry")
        with create_server(self.fixture.database, port=0, project_loop=self.fixture.loop) as server:
            self.server = server
            self.board = server.projects
            self.board.close()  # Drive this disposable reconciliation explicitly.
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                self.assertEqual(self.http(request, authenticated=False)[0], 401)
                self.assertEqual(self.http({**request, "instruction": "override the lead"})[0], 400)
                for change in ({"root_id": "unknown"}, {"agent": "manager"}, {"expected_version": 2}, {"after_run": 3}):
                    self.assertEqual(self.http({**request, **change})[0], 409)
                self.board.pause_delegations("tp", True)
                self.assertEqual(self.http(request)[0], 409)
                self.board.pause_delegations("tp", False)
                self.board.pause("tp", "release", True)
                self.assertEqual(self.http(request)[0], 409)
                self.board.pause("tp", "release", False)
                first = self.http(request)
                self.assertEqual(first[0], 200)
                self.assertEqual(self.http(request), first)
                self.board.tick()
                self.assertEqual(len(self.fixture.sent), 3)
                retry_event = self.fixture.sent[-1]
                detail = json.loads(retry_event["detail"])
                source = detail["assignment_retry"]
                self.assertEqual((detail["parent_id"], detail["stage"], detail["version"], detail["agent"]),
                                 ("parent", "assign-staff", 1, "lead"))
                self.assertEqual((source["run_id"], source["event_id"], source["session"], source["original_final"]), (2, 2, session, final))
                self.assertEqual(source["original_final_sha256"], hashlib.sha256(final.encode()).hexdigest())
                self.assertEqual(len(source["original_hub_summary"].encode("utf-16-le")) // 2, 500)
                self.assertIn("499", detail["continuation"])
                self.assertEqual(dict(self.old_dispatch()), original)
                proof = 'STAFF | [["pixels","Check A | B"],["publish","Publish fixture"],["audit","Review fixture"]]'
                new_session = self.finish(3, proof)
                self.assertNotEqual(new_session, session)
                self.assertEqual(self.http(request), first)
                department, = self.board.view("tp")["delegations"][0]["children"]
                self.assertEqual(len(department["children"]), 3)
                self.assertEqual([child["assigned_run_id"] for child in department["children"]], [3, 3, 3])
                self.assertEqual([delivery["state"] for delivery in department["deliveries"]], ["unverified", "assigned"])
                self.assertEqual(department["deliveries"][1]["retry_from"]["session"], session)
                with self.assertRaises(Conflict):
                    self.board.retry_assignment(**{**request, "id": department["children"][0]["id"], "agent": "pixels"})
                self.assertEqual(dict(self.old_dispatch()), original)
            finally:
                server.shutdown()
                thread.join(5)
                server.demos.close()

    def test_reject_missing_or_nonmatching_final(self):
        request, _, _ = self.failed_lead()
        original = self.rollout.read_text(encoding="utf-8")
        self.rollout.write_text(original.replace("STAFF", "DEPTX"), encoding="utf-8")
        with self.assertRaisesRegex(Conflict, "终稿"):
            self.board.retry_assignment(**request)
        self.rollout.write_text(original, encoding="utf-8")
        with sync.connect(self.fixture.database) as db:
            db.execute("""INSERT INTO aams_changes(id,project,department,scope,lane,task_id,version,instruction,acceptance,
                          roster,created,parent_id,context) SELECT 'existing-child',project,department,'employee-delegation',
                          'delegation/existing-child',task_id,version,instruction,acceptance,roster,created,id,context
                          FROM aams_changes WHERE id=?""", (request["id"],))
        with self.assertRaisesRegex(Conflict, "已有后续分派"):
            self.board.retry_assignment(**request)
        self.assertEqual(len(self.fixture.sent), 2)

    def test_retry_project_manager_keeps_one_department_child(self):
        self.corrupt_assignment(1, "DEPARTMENT release | " + "x"*500)
        request = {"id": "parent", "project": "tp", "root_id": "parent", "expected_version": 1,
                   "agent": "manager", "after_run": 1}
        self.board.retry_assignment(**request)
        self.board.tick()
        self.finish(2, "DEPARTMENT release | Short final")
        parent, = self.board.view("tp")["delegations"]
        department, = parent["children"]
        self.assertEqual(department["assigned_run_id"], 2)
        self.assertEqual([entry["state"] for entry in parent["deliveries"]], ["unverified", "assigned"])


if __name__ == "__main__":
    unittest.main()
