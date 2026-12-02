"""服务 HTTP 层与轮询客户端的端到端测试。

用临时端口同时拉起 feed 回放、回收复投服务，用 Poller 续读并把指令
信封打回 /outbox，验证重连续报、按车隔离和三类货架查询。
"""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
import urllib.error
from urllib.request import Request, urlopen

from feed import Replay, read_trace
from poller import Poller
from service import Service


def get(url):
    try:
        with urlopen(url, timeout=3) as reply:
            return reply.status, json.load(reply)
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def post(url, body):
    request = Request(
        url, data=json.dumps(body).encode(), method="POST",
        headers={"Content-Type": "application/json"})
    try:
        with urlopen(request, timeout=3) as reply:
            return reply.status, json.load(reply)
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        outbox = Path(self.tmp.name) / "outbox.ndjson"
        self.replay = Replay(0, read_trace("fixtures/shift.ndjson"), outbox)
        self.service = Service(0, "fixtures/site.json")
        for server in (self.replay, self.service):
            thread = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
            thread.start()
            self.addCleanup(server.shutdown)
        self.source = f"http://127.0.0.1:{self.replay.server_port}"
        self.target = f"http://127.0.0.1:{self.service.server_port}"

    def test_poll_end_to_end_and_outbox_capture(self):
        state = Path(self.tmp.name) / "state.json"
        poller = Poller(self.source, self.target, "T-1", state)
        summary = poller.run()
        self.assertEqual(summary["events"], 18)
        self.assertGreaterEqual(summary["commands"], 1)

        # 指令信封确实写进了回放服务的 outbox。
        outbox = Path(self.tmp.name) / "outbox.ndjson"
        envelopes = [json.loads(line) for line in outbox.read_text(encoding="utf-8").splitlines()]
        self.assertTrue(any(e["command"]["op"] == "reread" for e in envelopes))

        # 再跑一轮：游标持久化，不重复录入；指令不重复发送。
        again = poller.run()
        self.assertEqual(again["events"], 0)
        lines_after = len(outbox.read_text(encoding="utf-8").splitlines())
        self.assertEqual(lines_after, len(envelopes))

    def test_rack_state_buckets_and_report(self):
        poller = Poller(self.source, self.target, "T-9",
                        Path(self.tmp.name) / "s9.json")
        poller.run()
        _, adjustable = get(self.target + "/trucks/T-9/racks?state=adjustable")
        _, pending = get(self.target + "/trucks/T-9/racks?state=pending")
        _, returned = get(self.target + "/trucks/T-9/racks?state=returned")
        self.assertEqual(set(adjustable["racks"]), {"R3"})
        self.assertEqual(set(pending["racks"]), {"R1", "R2"})
        self.assertEqual(set(returned["racks"]), {"R1", "R3"})

        _, load = get(self.target + "/trucks/T-9/load")
        self.assertTrue(load["within_limit"])
        self.assertTrue(load["provisional_load"])

        _, stacks = get(self.target + "/trucks/T-9/stacks")
        self.assertEqual(len(stacks["stacks"]), 2)

        _, corrections = get(self.target + "/trucks/T-9/corrections")
        self.assertEqual(corrections["corrections"][0]["action"], "audit_issuance")

        _, reservations = get(self.target + "/trucks/T-9/reservations")
        self.assertFalse(reservations["reservations"][0]["confirmable"])

    def test_truck_isolation_and_custom_site(self):
        custom_site = {
            "rack": {"S": {"tare": 10, "plates": 2, "depth": 0.25, "max_stack": 4}},
            "truck": {"slots": 1, "max_kg": 50, "drops": ["farm"]},
        }
        status, _ = post(self.target + "/trucks",
                         {"truck": "T-2", "site": custom_site})
        self.assertEqual(status, 201)
        # 重复建档冲突。
        status, reply = post(self.target + "/trucks",
                             {"truck": "T-2", "site": custom_site})
        self.assertEqual(status, 409)

        events = [
            {"cursor": 1, "event": "expected", "values": ["Z", "S", "farm"]},
            {"cursor": 2, "event": "scan", "values": ["s", 1, "Z", 10]},
            {"cursor": 3, "event": "receive", "values": ["farm", "Z", "D9"]},
        ]
        status, reply = post(self.target + "/trucks/T-2/events", {"events": events})
        self.assertEqual(status, 202)
        self.assertEqual(reply["accepted_cursors"], [1, 2, 3])
        # 幂等：再投同样的 cursor 不接受。
        status, reply = post(self.target + "/trucks/T-2/events", {"events": events[:1]})
        self.assertEqual(reply["accepted_cursors"], [])

        _, listing = get(self.target + "/trucks")
        self.assertIn("T-2", listing["trucks"])
        _, racks = get(self.target + "/trucks/T-2/racks?state=adjustable")
        self.assertEqual(set(racks["racks"]), {"Z"})

    def test_bad_event_returns_422_and_unknown_truck_404(self):
        post(self.target + "/trucks", {"truck": "T-3"})
        bad = [{"cursor": 1, "event": "expected", "values": ["X", "UNKNOWN", "early"]}]
        status, reply = post(self.target + "/trucks/T-3/events", {"events": bad})
        self.assertEqual(status, 422)
        self.assertIn("冲突", reply["error"])
        status, _ = get(self.target + "/trucks/nope/report")
        self.assertEqual(status, 404)


if __name__ == "__main__":
    unittest.main()
