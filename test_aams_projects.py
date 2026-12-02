import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
import hashlib
from pathlib import Path
import sqlite3
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

from aams_projects import ProjectBoard, ProjectLoop
from cas_loop_flow import Conflict
from test_aams_orders import Fixture


def manifest():
    return {"project":{"id":"tp","name":"潮核","reviewers":{"independent":{}}},"departments":[{"id":"combat","name":"战斗池","lead":"boss","mainline":"基线",
        "scope_type":"test.scope","scope_rule":"负责人","employees":[
        {"id":"boss","name":"负责人","task_id":"scope-task","task_title":"部门判断"},
        {"id":"player","name":"试玩","task_id":"fish","task_title":"鱼摊","event_type":"test.play","rule":"试玩"},
        {"id":"reviewer","name":"旁单","task_id":"other","task_title":"历史核对","event_type":"test.review","rule":"旁单"},
        {"id":"observer","name":"观察","task_id":"view","task_title":"观察"}]}]}


class ProjectFixture(Fixture):
    roles={"test.scope":("负责人","boss"),"test.play":("试玩","player"),"test.review":("旁单","reviewer")}

    def __init__(self,root):
        super().__init__(root)
        self.loop=ProjectLoop(root,self.request,codex_home=root/"codex")
        self.online=True
        self.posted = []
        self.put("config",1,{"value":{"agents":{a:{"use":"codex","worker":"test-machine"} for _,a in self.roles.values()}}})
        self.board=ProjectBoard(self.database,self.loop,root)
        self.board.configure(manifest())

    def request(self,key,method,path,body=None,port=None):
        if path=="/v1/state":
            return {"lines":[{"name":r,"agent":a,"source":"local","types":[t],"paused":None} for t,(r,a) in self.roles.items()],
                    "agents":[{"id":a,"use":"codex","worker":"test-machine","online":self.online} for _,a in self.roles.values()],
                    "runs":[]}
        assert (method,path)==("POST","/v1/events")
        self.posted.append(body["id"])
        if body["id"] in [e["id"] for e in self.sent]:
            n=next(i for i,e in enumerate(self.sent,1) if e["id"]==body["id"])
            return {"event":n,"routed":[self.roles[body["type"]][0]]}
        n=len(self.sent)+1
        rule,agent=self.roles[body["type"]]
        self.sent.append(body)
        self.put("events",n,{**body,"id":n,"key":body["id"],"source":"local","routed":json.dumps([rule])})
        self.put("run_events",f"{n}:{n}",{"event_id":n,"run_id":n})
        self.put("runs",n,{"id":n,"rule":rule,"agent":agent,"state":"queued","rules_version":1})
        if self.lose_reply:
            self.lose_reply=False
            raise TimeoutError()
        return {"event":n,"routed":[rule]}

    def finish(self,n,receipt,token=None,session=None):
        event=self.sent[n-1]
        rule,agent=self.roles[event["type"]]
        self.put("runs",n,{"id":n,"agent":agent,"rule":rule,"rules_version":1,"state":"done",
             "claimed_at":"2026-11-26T10:00:00Z","finished_at":"2026-11-26T10:10:00Z",
             "session":session,"summary":"AAMS/2 "+(token or event["id"])+" "+receipt})

    def record_fact(self, seq, operation, time, *rows):
        stamp = int(datetime.fromisoformat(time.replace("Z", "+00:00")).timestamp() * 1000)
        changes = [{"table": table, "key": str(key), "row": row} for table, key, row in rows]
        fact = {"version": 1, "seq": seq, "type": operation, "at": stamp, "changes": changes}
        references = {(entry["table"], entry["key"], seq) for entry in changes
                      if entry["table"] in ("cards", "runs", "events")}
        with closing(sqlite3.connect(self.hub)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS facts(seq INTEGER PRIMARY KEY,fact TEXT)")
            db.execute("""CREATE TABLE IF NOT EXISTS projection_refs(collection TEXT,key TEXT,seq INTEGER,
                        PRIMARY KEY(collection,key,seq))""")
            db.execute("INSERT INTO facts VALUES(?,?)", (seq, json.dumps(fact)))
            db.executemany("INSERT INTO projection_refs VALUES(?,?,?)", references)


class ProjectTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.f=ProjectFixture(self.root)
        self.board=self.f.board

    def issue(self,id,scope="mainline",version=0,agent=None,task=None):
        return self.board.issue(id,"tp","combat",scope,agent,task,version,"主管要求 "+id,"实际结果")

    def dept(self):
        return self.board.view("tp")["departments"][0]

    def test_cancelled_decision_releases_only_the_bound_original_blocked_receipt(self):
        completed = ("valid", "retried", "unknown_after_stop", "stop_before_start")
        incomplete = ("claimed", "unknown", "no_finish", "separate_session", "merged", "two_answers",
                      "multiple_runs", "wrong_answer", "wrong_original", "closed_without_answer", "unbound_receipt",
                      "failed_cancel", "wrong_execution_issue", "no_prior_cancel", "unreproducible_usage",
                      "missing_opening", "missing_claim", "missing_start", "missing_stop", "partial_finish")
        for case in (*completed, *incomplete):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as path:
                fixture = ProjectFixture(Path(path))
                board = fixture.board
                issue = lambda request, version: board.issue(request, "tp", "combat", "person", "player", "fish", version, request, "evidence")
                issue("original", 0)
                board.tick()
                token = fixture.sent[0]["id"]
                sibling = next(staff for staff in board.view("tp")["departments"][0]["employees"]
                               if staff["id"] == "reviewer")
                opened, answered = "2026-11-26T10:10:00.000Z", "2026-11-26T10:11:00.000Z"
                claimed, finished = "2026-11-26T10:12:00.000Z", "2026-11-26T10:13:00.000Z"
                session = "11111111-0000-0000-0000-000000000007"
                owner = {"agent": "player", "rule": "试玩", "lane": "", "grp": "playtest"}
                receipt = f"AAMS/2 {token} BLOCKED | missing host | field/first.json"
                if case == "unbound_receipt":
                    receipt = receipt.replace(token, "unbound-token")
                original = {**owner, "id": 1, "state": "done", "summary": receipt, "session": session,
                            "rules_version": 1, "claimed_at": "2026-11-26T10:00:00.000Z", "finished_at": opened}
                question = {**owner, "id": 4, "run_id": 1, "kind": "ask", "state": "open", "source": "local",
                            "session": session, "title": "choose", "created_at": opened, "version": 1,
                            "answer_event": None, "decided_at": None, "answer": None, "by": None, "choice": None}
                fixture.put("runs", 1, original)
                fixture.put("cards", 4, question)
                if case != "missing_opening":
                    fixture.record_fact(1, "finish", opened, ("runs", 1, original), ("cards", 4, question))
                board.tick()
                issue("revised", 1)
                card = {**question, "state": "decided", "answer_event": 20, "decided_at": answered,
                        "answer": "continue", "version": 2}
                if case == "closed_without_answer":
                    card.update(state="closed", answer_event=None)
                answer = {"id": 20, "key": "card:99" if case == "wrong_answer" else "card:4", "source": "local",
                          "type": "card.answered", "subject": "", "summary": question["title"],
                          "routed": '["试玩"]', "received_at": answered}
                link = {"event_id": 20, "run_id": 2}
                queued = {**owner, "id": 2, "resume": session, "session": None, "created_at": answered,
                          "state": "queued", "rules_version": 1, "attempts": 0, "claim": None, "issued": None,
                          "claimed_at": None, "seen_at": None, "cancel_at": None, "finished_at": None, "link": None,
                          "last_issued": None, "last_result": None, "last_answer": None}
                fixture.record_fact(2, "answer", answered, ("cards", 4, card), ("events", 20, answer),
                                    ("runs", 2, queued), ("run_events", "2:20", link))
                if case == "retried":
                    earlier_claim, earlier_start, retry = ("2026-11-26T10:11:10.000Z", "2026-11-26T10:11:12.000Z",
                                                           "2026-11-26T10:11:15.000Z")
                    attempt = {**queued, "state": "claimed", "claim": "earlier-attempt", "issued": 3,
                               "claimed_at": earlier_claim, "seen_at": earlier_claim}
                    fixture.record_fact(3, "claimNext", earlier_claim, ("runs", 2, attempt))
                    fixture.record_fact(4, "started", earlier_start,
                                        ("runs", 2, {**attempt, "session": session, "seen_at": earlier_start}))
                    fixture.record_fact(5, "finish", retry,
                                        ("runs", 2, {**queued, "session": session, "attempts": 1, "last_issued": 3}))
                active = {**queued, "state": "claimed", "claim": "current-attempt", "issued": 6,
                          "claimed_at": claimed, "seen_at": claimed}
                if case == "retried":
                    active.update(session=session, attempts=1)
                if case != "missing_claim":
                    fixture.record_fact(6, "claimNext", claimed, ("runs", 2, active))
                start, stopped_at, seen = ("2026-11-26T10:12:05.000Z", "2026-11-26T10:12:30.000Z",
                                          "2026-11-26T10:12:32.000Z")
                running = {**active, "session": session, "seen_at": start}
                if case == "separate_session":
                    running["session"] = "different-session"
                if case == "stop_before_start":
                    early_stop = "2026-11-26T10:12:02.000Z"
                    fixture.record_fact(7, "cancel", early_stop, ("runs", 2, {**active, "cancel_at": early_stop}))
                    stopping = {**running, "cancel_at": early_stop}
                    fixture.record_fact(8, "started", start, ("runs", 2, stopping))
                else:
                    if case != "missing_start":
                        fixture.record_fact(7, "started", start, ("runs", 2, running))
                    stopping = {**running, "cancel_at": None if case == "no_prior_cancel" else stopped_at}
                    if case != "missing_stop":
                        fixture.record_fact(8, "cancel", stopped_at, ("runs", 2, stopping))
                before_finish = {**stopping, "seen_at": seen}
                fixture.record_fact(9, "heartbeat", seen, ("runs", 2, before_finish))
                if case == "unknown_after_stop":
                    before_finish = {**before_finish, "state": "unknown"}
                    fixture.record_fact(10, "tick", "2026-11-26T10:12:40.000Z", ("runs", 2, before_finish))
                result = {"outcome": "cancelled", "summary": "已停止", "session": session}
                if case == "failed_cancel":
                    result = {"outcome": "failed", "error": "无法确认进程组退出", "summary": "已停止", "session": session}
                if case == "unreproducible_usage":
                    result["usage"] = {"inputTokens": 123}
                result_digest = hashlib.sha256(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
                result_row = {**before_finish, "issued": None, "last_issued": 3 if case == "wrong_execution_issue" else 6,
                              "last_result": result_digest}
                stopped = {**result_row, "state": case if case in ("claimed", "unknown") else "cancelled",
                           "finished_at": finished, "cancel_at": None, "summary": "已停止"}
                terminal = {**stopped, "last_answer": "[]"}
                ending = [("runs", 2, result_row), ("runs", 2, stopped), ("runs", 2, terminal)]
                fixture.record_fact(11, "heartbeat" if case == "no_finish" else "finish", finished,
                                    *(ending[2:] if case == "partial_finish" else ending))
                for collection, key, data in (("cards", 4, card), ("events", 20, answer), ("runs", 2, terminal), ("run_events", "2:20", link)):
                    fixture.put(collection, key, data)
                if case == "two_answers":
                    fixture.put("events", 21, {**answer, "id": 21, "key": "card:4:1"})
                if case == "merged":
                    fixture.put("run_events", "2:21", {"event_id": 21, "run_id": 2})
                if case == "multiple_runs":
                    fixture.put("run_events", "3:20", {"event_id": 20, "run_id": 3})
                    fixture.put("runs", 3, {**active, "id": 3})
                if case == "wrong_original":
                    fixture.put("events", 1, {**fixture.sent[0], "id": 1, "key": token, "source": "local",
                                              "routed": '["试玩"]', "detail": "{}"})
                if case == "valid":
                    other = ProjectBoard(fixture.database, fixture.loop, fixture.root)
                    both_observed = Barrier(2)
                    observe = fixture.loop.observe

                    def observe_together(row):
                        outcome = observe(row)
                        if row["change_id"] == "original":
                            both_observed.wait(timeout=5)
                        return outcome

                    with patch.object(fixture.loop, "observe", side_effect=observe_together):
                        with ThreadPoolExecutor(max_workers=2) as pool:
                            ticks = (pool.submit(board.tick), pool.submit(other.tick))
                            for tick in ticks:
                                tick.result(timeout=10)
                else:
                    board.tick()
                department = board.view("tp")["departments"][0]
                self.assertEqual(next(staff for staff in department["employees"] if staff["id"] == "reviewer"), sibling)
                deliveries = {c["id"]: c["deliveries"][0] for c in department["changes"]}
                if case in completed:
                    old = deliveries["original"]
                    self.assertEqual((old["state"], old["run_id"], old["decision_run_id"], old["result"], old["evidence"]),
                                     ("blocked", 1, 2, "missing host", "field/first.json"))
                    for _ in range(2):
                        ProjectBoard(fixture.database, fixture.loop, fixture.root).tick()
                    self.assertEqual([json.loads(event["detail"])["change_id"] for event in fixture.sent], ["original", "revised"])
                    self.assertEqual(fixture.posted, [event["id"] for event in fixture.sent])
                else:
                    self.assertEqual(deliveries["original"]["state"], "decision")
                    self.assertIsNone(deliveries["original"]["decision_run_id"])
                    self.assertEqual(deliveries["revised"]["state"], "ready")
                    self.assertEqual(len(fixture.sent), 1)
                    self.assertEqual(fixture.posted, [token])

    def test_manager_scope_and_personal_change_preserve_sibling_and_mainline(self):
        self.issue("main")
        self.assertEqual(self.dept()["changes"][0]["deliveries"][0]["state"],"ready")
        self.board.tick()
        self.f.finish(1,"SCOPE player | 只影响鱼摊")
        self.board.tick()
        self.board.tick()
        self.assertEqual([e["type"] for e in self.f.sent],["test.scope","test.play"])
        self.f.finish(2,"APPLIED_RESULT | 核对完成 | field/candidate.json")
        self.board.tick()
        before=self.dept()
        self.issue("solo","person",0,"player","fish")
        self.assertEqual(self.issue("solo","person",0,"player","fish"),{"id":"solo","version":1})
        self.f.lose_reply=True
        self.board.tick()
        self.board.tick()
        self.f.finish(3,"APPLIED | 已采用新指令 | field/first.json")
        self.board.tick()
        self.board.continue_change("solo","player",3)
        self.board.continue_change("solo","player",3)
        self.board.tick()
        self.f.finish(4,"APPLIED_RESULT | 两线实测结论 | field/record-solo.json")
        self.board.tick()
        after=self.dept()
        self.assertEqual(len(self.f.sent),4)
        self.assertEqual(after["mainline"],before["mainline"])
        sibling=lambda d:next(a for a in d["employees"] if a["id"]=="reviewer")
        self.assertEqual(sibling(after),sibling(before))
        last=after["changes"][0]["deliveries"][-1]
        self.assertEqual((last["agent"],last["state"],last["run_id"]),("player","reported",4))
        self.assertTrue(last["claimed_at"] and last["applied_at"] and last["finished_at"])
        self.assertEqual(next(a for a in after["employees"] if a["id"]=="player")["task"]["version"],1)

    def test_invalid_targets_offline_pause_and_bounded_runtime_metadata(self):
        self.f.online=False
        self.issue("adjust")
        self.board.tick()
        self.assertEqual(len(self.f.sent),0)
        self.assertEqual(self.dept()["status"],"offline")
        self.f.online=True
        self.board.pause("tp","combat",True)
        self.board.tick()
        self.assertEqual(len(self.f.sent),0)
        self.board.pause("tp","combat",False)
        self.board.tick()
        self.f.finish(1,"SCOPE observer | 试派")
        self.board.tick()
        self.assertEqual(self.dept()["changes"][0]["deliveries"][0]["state"],"unverified")
        with self.assertRaises(Conflict):self.issue("wrong","person",0,"reviewer","fish")
        with self.assertRaises(Conflict):self.issue("obs","person",0,"observer","view")
        self.issue("p","person",0,"player","fish")
        self.board.tick()
        self.board.pause("tp","combat",True)
        sid="11111111-0000-0000-0000-000000000007"
        repo=self.root/"codex"/"sessions"/"2026"/"11"/"26"
        repo.mkdir(parents=True)
        events=[{"timestamp":t,"type":"turn_context","payload":{"model":m,"effort":"max"}} for t,m in
                [("2026-11-26T09:58:00Z","stale-model"),("2026-11-26T10:01:00Z","actual-model")]]
        (repo/("rollout-test-"+sid+".jsonl")).write_text("\n".join(json.dumps(v,separators=(",",":")) for v in events),encoding="utf-8")
        self.f.finish(2,"APPLIED_RESULT | 穿过鱼摊 | field/record-p.json",session=sid)
        self.board.tick()
        player=next(a for a in self.dept()["employees"] if a["id"]=="player")
        self.assertEqual((player["model"],player["effort"],player["work_status"]),("actual-model","max","reported"))

    def test_revisions_no_cross_scope_replay_and_atomic_bootstrap(self):
        self.issue("m1")
        self.issue("m2",version=1)
        self.board.tick()
        self.assertEqual(len(self.f.sent),1)
        with self.assertRaises(Conflict):self.issue("m3",version=0)
        self.f.finish(1,"SCOPE NONE | 本单均不涉及")
        self.board.tick()
        self.assertEqual(self.dept()["changes"][0]["deliveries"][0]["targets"],[])
        other=manifest()
        other["project"]={"id":"bad","name":"回滚验证"}
        other["departments"][0]["employees"][-1]["task_id"]="other"
        with self.assertRaises(sqlite3.IntegrityError):self.board.configure(other)
        self.assertEqual([p["id"] for p in self.board.projects()["projects"]],["tp"])

    def test_reviews_require_bound_artifacts_and_remain_across_reopen(self):
        self.issue("local","person",0,"player","fish")
        self.board.tick()
        self.f.finish(1,"APPLIED_RESULT | 实测 | field/record-local.json")
        self.board.tick()
        folder=self.root/"field";folder.mkdir()
        ref="field/record-local.json"
        (folder/"record-local.json").write_text('{"change_id":"local","routes":2}')
        fields=dict(change_id="local",reviewer="independent",review_run=None,conclusion="两线核对",candidate="a"*64,
                    commit="b"*40,pr="https://github.com/example/product/pull/2",evidence=ref)
        first=self.board.review(**fields)
        self.assertEqual(self.board.review(**fields),first)
        with self.assertRaises(ValueError):self.board.review(**{**fields,"review_run":9})
        with self.assertRaises(ValueError):self.board.review(**{**fields,"review_run":1,"reviewer":"player"})
        again=ProjectBoard(self.f.database,None,self.root)
        self.assertEqual(again.view("tp")["departments"][0]["changes"][0]["reviews"][0]["id"],first["id"])
        self.assertEqual(again.attachment("local",ref)["routes"],2)
        with self.assertRaises(ValueError):again.attachment("no-such-change",ref)
        (folder/"record-local.json").write_text('{"change_id":"another","task_id":"other"}')
        with self.assertRaises(ValueError):again.attachment("local",ref)
        self.assertFalse(again.view("tp")["departments"][0]["changes"][0]["deliveries"][0]["evidence_available"])

    def test_unknown_unsent_stale_revision_is_only_observed_while_newer_advances(self):
        self.issue("old","person",0,"player","fish")
        import sync
        with sync.connect(self.f.database) as db:
            db.execute("UPDATE aams_dispatch SET state='sending',retry_at=0 WHERE change_id='old'")
        self.issue("newer","person",1,"player","fish")
        self.board.tick()
        self.board.tick()
        self.board.tick()
        self.assertEqual([json.loads(e["detail"])["change_id"] for e in self.f.sent],["newer"])
        rows=self.dept()["changes"]
        self.assertEqual(rows[1]["deliveries"][0]["state"],"reconciling")
