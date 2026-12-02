"""回收复投引擎的规则测试。

每个测试对应一条现场约束：套叠层数、内部身份证据、重连补报、空架证据、
到站可取性、未知底板留余量、更正回查与资格让渡、下一车与新规格隔离。
"""

import json
import unittest

from feed import read_trace
from recycle import EvidenceError, TruckSession


def load_site():
    with open("fixtures/site.json", encoding="utf-8") as source:
        return json.load(source)


def build(site, events, truck="T"):
    session = TruckSession(truck, site)
    session.ingest(events)
    return session


def ev(cursor, kind, values):
    return {"cursor": cursor, "event": kind, "values": values}


class FixtureNarrativeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.site = load_site()
        cls.session = build(cls.site, read_trace("fixtures/shift.ndjson"), "T-1")
        cls.report = cls.session.report()

    def test_stack_geometry_and_inner_identity(self):
        slot1 = next(s for s in self.report["stacks"] if s["slot"] == "slot1")
        # 0.6m / 0.3m = 2 层，M 规格允许 3 层。
        self.assertEqual(slot1["depth_count"], 2)
        self.assertEqual(slot1["max_stack"], 3)
        # 射频+深度+顺序+重量+底板共同说明内部身份，两架都算实物已收。
        self.assertTrue(slot1["identity_complete"])
        self.assertEqual([r["rack"] for r in slot1["racks"]], ["R2", "R1"])
        self.assertTrue(all(r["physical"] == "confirmed" for r in slot1["racks"]))
        racks = self.report["racks"]
        self.assertTrue(racks["R1"]["collected"])
        self.assertTrue(racks["R2"]["collected"])

    def test_rfid_reconnect_backfills_original_round(self):
        slot1 = next(s for s in self.report["stacks"] if s["slot"] == "slot1")
        # 离线后的补报仍挂在第 1 轮（slot1），不能判给当前第 2 轮车位。
        self.assertEqual(slot1["round"], 1)
        self.assertTrue(slot1["racks"][0]["backfilled_rfid"])
        slot2 = next(s for s in self.report["stacks"] if s["slot"] == "slot2")
        self.assertEqual(slot2["round"], 2)
        self.assertEqual([r["rack"] for r in slot2["racks"]], ["R3"])
        self.assertEqual(self.session.reconnects, 1)

    def test_weight_match_does_not_prove_empty_and_plate_blocks_empty(self):
        slot1 = next(s for s in self.report["stacks"] if s["slot"] == "slot1")
        by_rack = {r["rack"]: r for r in slot1["racks"]}
        # R2 底板未拆，空架被否定；整摞 40kg 与台账吻合也不能救 R1 的空架判定。
        self.assertEqual(by_rack["R2"]["empty"], "contradicted")
        self.assertEqual(by_rack["R1"]["empty"], "unconfirmed")
        self.assertFalse(slot1["all_empty_confirmed"])
        self.assertTrue(slot1["provisional"])

    def test_independent_empty_rack_is_adjustable_while_mixed_stack_pending(self):
        racks = self.report["racks"]
        # 混摞待查不影响独立空架 R3 交回田里。
        self.assertTrue(racks["R3"]["returned"])
        self.assertTrue(racks["R3"]["adjustable"])
        self.assertFalse(racks["R3"]["pending"])
        # R1 实际归还（更正后单据指向它）但待核、不可调。
        self.assertTrue(racks["R1"]["returned"])
        self.assertTrue(racks["R1"]["pending"])
        self.assertFalse(racks["R1"]["adjustable"])
        # R2 的交接单被更正走，已不属实际归还。
        self.assertFalse(racks["R2"]["returned"])
        self.assertTrue(racks["R2"]["pending"])

    def test_nested_rack_cannot_serve_early_stop(self):
        racks = self.report["racks"]
        self.assertEqual(racks["R1"]["conflict"],
                         {"expected_stop": "early", "accessible_stop": "late"})
        early = next(p for p in self.report["drop_plan"] if p["stop"] == "early")
        feasibility = {r["rack"]: r["feasible"] for r in early["rows"]}
        self.assertFalse(feasibility["R1"])  # 被 R2 堵住
        self.assertTrue(feasibility["R3"])

    def test_load_check_keeps_margin_but_marks_provisional(self):
        load = self.report["load"]
        self.assertEqual(load["total_kg"], 62)
        self.assertTrue(load["within_limit"])
        self.assertEqual(load["margin_kg"], 6)
        self.assertTrue(load["provisional_load"])  # 不得把 slot1 先标全空

    def test_correction_audits_reused_and_releases_unused(self):
        correction = self.report["corrections"][0]
        self.assertEqual(correction["doc"], "D2")
        self.assertEqual(correction["old_rack"], "R2")
        self.assertEqual(correction["new_rack"], "R1")
        # R2 已被 field-A 再领用 -> 回查实际领用。
        self.assertEqual(correction["action"], "audit_issuance")
        # R1 未再使用 -> 资格可让给别的田。
        self.assertTrue(self.report["racks"]["R1"]["transferable"])
        # 预留早于证据齐备，不能确认给 field-A。
        reservation = self.report["reservations"][0]
        self.assertEqual(reservation["rack"], "R2")
        self.assertFalse(reservation["confirmable"])


class EvidenceChainTests(unittest.TestCase):
    def setUp(self):
        self.site = load_site()

    def test_depth_without_rfid_cannot_identify_inner_rack(self):
        events = [
            ev(1, "expected", ["A", "M", "early"]),
            ev(2, "expected", ["B", "M", "early"]),
            ev(3, "depth", ["s", 1, "outer_only", 0.6]),
            ev(4, "weigh", ["s", 1, 36]),
            ev(5, "stack_order", ["s", ["A", "B"]]),
        ]
        report = build(self.site, events).report()
        stack = report["stacks"][0]
        self.assertFalse(stack["identity_complete"])
        self.assertFalse(report["racks"]["A"]["collected"])
        self.assertFalse(report["racks"]["B"]["collected"])
        self.assertTrue(any("射频" in a for a in stack["anomalies"]))
        # 证据不足要产生复读指令。
        self.assertTrue(any(c["command"]["op"] == "reread" for c in report["commands"]))

    def test_depth_count_mismatch_refuses_identity(self):
        events = [
            ev(1, "expected", ["A", "M", "early"]),
            ev(2, "rfid", ["reader", 1, ["A"]]),
            ev(3, "depth", ["s", 1, "outer_only", 0.6]),  # 深度说有 2 架
            ev(4, "weigh", ["s", 1, 18]),
            ev(5, "stack_order", ["s", ["A"]]),
        ]
        stack = build(self.site, events).report()["stacks"][0]
        self.assertFalse(stack["identity_complete"])

    def test_depth_that_is_not_integer_multiple_is_anomaly(self):
        events = [
            ev(1, "expected", ["A", "M", "early"]),
            ev(2, "rfid", ["reader", 1, ["A"]]),
            ev(3, "depth", ["s", 1, "outer_only", 0.47]),
            ev(4, "scan", ["s", 1, "A", 18]),
        ]
        stack = build(self.site, events).report()["stacks"][0]
        self.assertTrue(any("整数倍" in a for a in stack["anomalies"]))
        self.assertFalse(stack["identity_complete"])

    def test_stack_exceeding_spec_max_stack_is_flagged(self):
        events = [
            ev(1, "expected", ["A", "L", "early"]),
            ev(2, "expected", ["B", "L", "early"]),
            ev(3, "expected", ["C", "L", "early"]),
            ev(4, "rfid", ["reader", 1, ["A", "B", "C"]]),
            ev(5, "depth", ["s", 1, "outer_only", 1.2]),  # L 单架 0.4 -> 3 层
            ev(6, "weigh", ["s", 1, 66]),
            ev(7, "stack_order", ["s", ["A", "B", "C"]]),
        ]
        stack = build(self.site, events).report()["stacks"][0]
        self.assertEqual(stack["depth_count"], 3)
        self.assertTrue(any("上限" in a for a in stack["anomalies"]))
        self.assertFalse(stack["identity_complete"])

    def test_mixed_specs_in_one_slot_rejected(self):
        events = [
            ev(1, "expected", ["A", "M", "early"]),
            ev(2, "expected", ["B", "L", "early"]),
            ev(3, "rfid", ["reader", 1, ["A", "B"]]),
            ev(4, "depth", ["s", 1, "outer_only", 0.6]),
            ev(5, "stack_order", ["s", ["A", "B"]]),
        ]
        with self.assertRaises(EvidenceError):
            build(self.site, events).report()

    def test_late_rfid_keeps_historical_round_not_current_slot(self):
        events = [
            ev(1, "expected", ["A", "M", "early"]),
            ev(2, "expected", ["B", "M", "late"]),
            ev(3, "rfid", ["reader", 1, ["A", "B"]]),
            ev(4, "depth", ["s1", 1, "outer_only", 0.6]),
            ev(5, "weigh", ["s1", 1, 36]),
            ev(6, "offline", ["reader", 1]),
            ev(7, "scan", ["s2", 2, "A", 18]),  # 另一车/轮的现场活动
            ev(8, "online", ["reader", 2]),
            ev(9, "rfid_late", ["reader", 1, ["A", "B"]]),  # 补的是第 1 轮
            ev(10, "stack_order", ["s1", ["A", "B"]]),
        ]
        report = build(self.site, events).report()
        s1 = next(s for s in report["stacks"] if s["slot"] == "s1")
        s2 = next(s for s in report["stacks"] if s["slot"] == "s2")
        self.assertEqual({r["rack"] for r in s1["racks"]}, {"A", "B"})
        self.assertEqual([r["rack"] for r in s2["racks"]], ["A"])

    def test_unknown_residual_load_keeps_margin_and_provisional(self):
        # 两架 M 皮重 36kg，实秤 45kg，多出的 9kg 无法用已知底板解释。
        events = [
            ev(1, "expected", ["A", "M", "early"]),
            ev(2, "expected", ["B", "M", "early"]),
            ev(3, "rfid", ["reader", 1, ["A", "B"]]),
            ev(4, "depth", ["s", 1, "outer_only", 0.6]),
            ev(5, "weigh", ["s", 1, 45]),
            ev(6, "stack_order", ["s", ["A", "B"]]),
        ]
        stack = build(self.site, events).report()["stacks"][0]
        self.assertTrue(stack["unknown_residual"])
        self.assertTrue(stack["provisional"])
        self.assertFalse(stack["all_empty_confirmed"])
        self.assertFalse(stack["identity_complete"])

    def test_single_scan_matching_tare_confirms_empty(self):
        events = [
            ev(1, "expected", ["A", "L", "early"]),
            ev(2, "scan", ["s", 1, "A", 22]),
        ]
        report = build(self.site, events).report()
        self.assertTrue(report["racks"]["A"]["collected"])
        self.assertTrue(report["stacks"][0]["all_empty_confirmed"])

    def test_scan_weight_unequal_tare_not_empty(self):
        events = [
            ev(1, "expected", ["A", "L", "early"]),
            ev(2, "scan", ["s", 1, "A", 30]),
        ]
        row = build(self.site, events).report()["stacks"][0]["racks"][0]
        self.assertEqual(row["empty"], "contradicted")


class CorrectionTests(unittest.TestCase):
    def setUp(self):
        self.site = load_site()

    def test_unused_rack_releases_qualification(self):
        events = [
            ev(1, "expected", ["A", "M", "early"]),
            ev(2, "expected", ["B", "M", "early"]),
            ev(3, "scan", ["s1", 1, "A", 18]),
            ev(4, "scan", ["s2", 1, "B", 18]),
            ev(5, "receive", ["early", "A", "D1"]),
            ev(6, "correction", ["D1", "B"]),
        ]
        report = build(self.site, events).report()
        correction = report["corrections"][0]
        self.assertEqual(correction["action"], "release_qualification")
        self.assertTrue(report["racks"]["B"]["transferable"])
        self.assertFalse(report["racks"]["A"]["returned"])
        self.assertTrue(report["racks"]["B"]["returned"])

    def test_reused_rack_requires_issuance_audit(self):
        events = [
            ev(1, "expected", ["A", "M", "early"]),
            ev(2, "expected", ["B", "M", "early"]),
            ev(3, "scan", ["s", 1, "A", 18]),
            ev(4, "scan", ["s", 1, "B", 18]),
            ev(5, "receive", ["early", "A", "D1"]),
            ev(6, "correction", ["D1", "B"]),
            ev(7, "reuse", ["field-X", "A"]),
        ]
        report = build(self.site, events).report()
        self.assertEqual(report["corrections"][0]["action"], "audit_issuance")
        self.assertTrue(any("领用" in r for r in report["racks"]["A"]["reasons"]))


class SessionIsolationTests(unittest.TestCase):
    def test_next_truck_and_new_spec_are_independent(self):
        site = load_site()
        first = build(site, [ev(1, "expected", ["A", "M", "early"])])
        other_site = {
            "rack": {"S": {"tare": 10, "plates": 2, "depth": 0.25, "max_stack": 4}},
            "truck": {"slots": 1, "max_kg": 50, "drops": ["farm"]},
        }
        second = TruckSession("T-2", other_site)
        second.ingest([
            ev(1, "expected", ["Z", "S", "farm"]),
            ev(2, "scan", ["s", 1, "Z", 10]),
            ev(3, "receive", ["farm", "Z", "D9"]),
        ])
        self.assertEqual(set(first.report()["racks"]), {"A"})
        report2 = second.report()
        self.assertEqual(set(report2["racks"]), {"Z"})
        self.assertEqual(report2["stacks"][0]["spec"], "S")
        self.assertEqual(report2["stacks"][0]["max_stack"], 4)
        self.assertTrue(report2["racks"]["Z"]["adjustable"])

    def test_ingest_is_idempotent_by_cursor(self):
        session = TruckSession("T", load_site())
        events = [ev(1, "expected", ["A", "M", "early"])]
        self.assertEqual(session.ingest(events), [1])
        self.assertEqual(session.ingest(events * 2), [])
        self.assertEqual(set(session.report()["racks"]), {"A"})

    def test_overweight_load_fails_limit(self):
        site = load_site()
        site["truck"]["max_kg"] = 15
        events = [
            ev(1, "expected", ["A", "M", "early"]),
            ev(2, "scan", ["s", 1, "A", 18]),
        ]
        load = build(site, events).report()["load"]
        self.assertFalse(load["within_limit"])
        self.assertEqual(load["margin_kg"], -3)


if __name__ == "__main__":
    unittest.main()
