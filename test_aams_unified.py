from contextlib import closing
import http.client
import json
from pathlib import Path
import tempfile
from threading import Thread
import unittest

import sync
from test_aams_delegations import DelegationFixture, employee
from web_server import create_server


class UnifiedEntryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.fixture = DelegationFixture(self.root)
        self.server = create_server(self.fixture.database, port=0, project_options={"task_evidence_root": self.root / "tasks"})
        self.board = self.server.projects
        self.board.loop = self.fixture.loop
        self.port = self.server.server_address[1]
        thread = Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.server.shutdown)

    def post(self, path, payload, *, auth=True, origin=True):
        headers = {"Content-Type": "application/json"}
        if auth:
            headers["Authorization"] = "Bearer " + self.server.access_token
        if origin:
            headers["Origin"] = f"http://127.0.0.1:{self.port}"
        with closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)) as conn:
            conn.request("POST", path, json.dumps(payload), headers)
            response = conn.getresponse()
            return response.status, json.loads(response.read())

    def test_distinct_new_delegations_create_bound_evidence_roots(self):
        self.board.configure({"project": {"id": "tp", "name": "潮核", "manager": {
            "id": "manager", "event_type": "test.project", "rule": "Project manager"}}, "departments": [
            {"id": "release", "name": "Release", "lead": "lead", "mainline": "New work",
             "scope_type": "test.team", "scope_rule": "Department lead", "delegation_only": True,
             "employees": [employee("pixels", "result")]}]})
        route = "/api/aams/delegations"
        base = {"project": "tp", "expected_version": 0, "instruction": "New scope", "acceptance": "Evidence"}
        first = {**base, "request_id": "request-alpha", "task_id": "new-alpha"}
        second = {**base, "request_id": "request-bravo", "task_id": "new-bravo"}
        self.assertEqual(self.post(route, first, auth=False)[0], 401)
        self.assertEqual(self.post(route, first, origin=False)[0], 403)
        self.assertEqual(self.post(route, first), (200, {"id": "request-alpha", "version": 1}))
        self.assertEqual(self.post(route, first), (200, {"id": "request-alpha", "version": 1}))
        self.assertEqual(self.post(route, second), (200, {"id": "request-bravo", "version": 1}))
        self.assertEqual(self.post(route, {**first, "request_id": "duplicate"})[0], 409)
        roots = self.root / "tasks" / "tp"
        self.assertTrue((roots / "new-alpha" / "field").is_dir())
        self.assertTrue((roots / "new-bravo" / "field").is_dir())

        def finish(run, line):
            self.fixture.finish(run, line, session=f"11111111-0000-0000-0000-{run:012d}")
            self.board.tick()
            self.board.tick()

        self.board.tick()
        finish(1, "DEPARTMENT release | Assign this department")
        first_lead = next(i for i, event in enumerate(self.fixture.sent, 1) if event["type"] == "test.team")
        finish(first_lead, 'STAFF | [["pixels","New task scope"]]')
        run = next(i for i, event in enumerate(self.fixture.sent, 1) if event["type"] == "test.pixels")
        event = json.loads(self.fixture.sent[run - 1]["detail"])
        self.assertEqual(Path(event["evidence_root"]), roots / "new-alpha")
        record = Path(event["evidence_root"]) / event["evidence_file"]
        record.write_text(json.dumps({**event["evidence_binding"], "root_id": "request-bravo", "outcome": "passed"}), encoding="utf-8")
        finish(run, "APPLIED_RESULT | wrong root | " + event["evidence_file"])
        root = next(task for task in self.board.view("tp")["delegations"] if task["id"] == "request-alpha")
        self.assertEqual(root["children"][0]["children"][0]["state"], "unverified")
        with self.assertRaises(ValueError):
            self.board.attachment(event["change_id"], event["evidence_file"])

    def test_same_cooperative_consumer_accepts_new_task_and_keeps_previous_receipts(self):
        self.board.create_project("aams", "AAMS")
        self.board.add_department("aams", "delivery", "Delivery", "aams-lead", "Team scope")
        self.board.employee("aams", "delivery", "stable", "Stable employee", "old-task", "Original work")
        db = self.fixture.database
        generation = sync.register(db, "stable", "delivery", "employee", "Original self-report", True, "aams")["generation"]
        sync.inbox(db, "stable", generation, "aams")
        route = "/api/aams/workers/tasks"
        base = {"project": "aams", "department": "delivery", "agent": "stable", "expected_version": 0,
                "instruction": "Read the current task", "acceptance": "Confirm the version"}
        original = {**base, "action": "correct", "request_id": "old-1", "task_id": "old-task"}
        new = {**base, "action": "assign", "request_id": "new-1", "task_id": "new-task"}
        correction = {**new, "action": "correct", "request_id": "new-2", "expected_version": 1}
        self.assertEqual(self.post(route, original, auth=False)[0], 401)
        receipt = self.post(route, original)
        self.assertEqual(receipt[0], 200)
        self.assertEqual(receipt, self.post(route, original))
        first = sync.claim(db, "stable", generation, "old-1", "owner", "aams")
        self.assertEqual((first["task_id"], first["task_version"]), ("old-task", 1))
        sync.ack(db, "stable", generation, "old-1", "completed", "Prior task result", "owner", first["claim_token"], "aams")
        self.assertEqual(self.post(route, new)[1]["task_version"], 1)
        self.assertEqual(sync.workers(db, project="aams")[0]["current_task"]["id"], "old-task")
        sync.claim(db, "stable", generation, "new-1", "owner", "aams")
        self.assertEqual(self.post(route, {**correction, "task_id": "old-task"})[0], 409)
        self.assertEqual(self.post(route, correction)[1]["task_version"], 2)
        second = sync.claim(db, "stable", generation, "new-2", "owner", "aams")
        self.assertEqual((second["task_id"], second["task_version"]), ("new-task", 2))
        sync.ack(db, "stable", generation, "new-2", "completed", "New task result", "owner", second["claim_token"], "aams")
        sync.initialize(db)
        commands = sync.command_list(db, "aams")
        self.assertEqual([(r["task_id"], r["task_version"], r["state"]) for r in commands],
                         [("new-task", 2, "completed"), ("new-task", 1, "acknowledged"), ("old-task", 1, "completed")])
        self.assertEqual(commands[-1]["result"], "Prior task result")
        self.assertEqual(sync.workers(db, project="aams")[0]["current_task"]["version"], 2)
