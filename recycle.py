"""回收与复投判定引擎。

引擎不联网、不落盘：喂入场地约定 site 和按 cursor 排序的班次事件，
输出每摞证据范围、每架责任状态、整车限重与到站可取性、交接单更正及复投限制。
换下一车或换架规格时新建 ``TruckSession`` 即可，会话之间互不影响。

状态口径（对应现场三种查询）：

* adjustable 可调：实际归还且空架已证实、当前可取、未再领用；
* pending 待核：证据链有缺口（底板未拆、内部身份仅靠推断、空架未证实、
  交接单被更正走、重量残差未解释、到站取不出等）；
* returned 实际归还：更正后的交接单仍指向该架，且实物证据与单据一致。

三个标志可以同时出现（例如独立空架既是 returned 又是 adjustable）。
"""

from dataclasses import dataclass


# 事件名 -> values 各位置的含义见 _handle_* 方法。
NESTED_EVENTS = ("rfid", "rfid_late")


class EvidenceError(ValueError):
    """事件与场地约定或实物位置约束冲突时抛出。"""


@dataclass(frozen=True)
class Command:
    device: str
    op: str
    slot: str | None
    reason: str

    def envelope(self):
        command = {"op": self.op, "reason": self.reason}
        if self.slot is not None:
            command["slot"] = self.slot
        return {"device": self.device, "command": command}


class TruckSession:
    """一班车一次回收复投判定的完整状态。"""

    def __init__(self, truck_id, site):
        self.truck_id = truck_id
        self.site = site
        self.rack_specs = site["rack"]
        self.truck_spec = site["truck"]
        self.drops = list(self.truck_spec["drops"])
        self.tolerance = float(site.get("tolerance_kg", 0.0))

        # 交接台账：rack -> {"spec", "drop", "cursor"}
        self.ledger = {}
        # 射频读码：[{"round", "ids", "backfilled", "cursor"}]
        self.reads = []
        # 车位原始证据：slot -> dict
        self.slots = {}
        # 交接单：doc -> {"drop", "rack", "cursor"}
        self.docs = {}
        self.corrections = []
        # 预留与实际领用：rack -> {"field", "cursor"}
        self.reserves = {}
        self.reuses = {}

        self.seen = set()
        self.reconnects = 0
        self._reader_offline = False

    # ------------------------------------------------------------------ 录入

    def ingest(self, events):
        """按序录入事件，按 cursor 去重；返回本次新接受的 cursor。"""
        accepted = []
        for event in events:
            cursor = event["cursor"]
            if cursor in self.seen:
                continue
            self.seen.add(cursor)
            accepted.append(cursor)
            self._handle(event)
        return accepted

    def _slot(self, name):
        return self.slots.setdefault(name, {
            "round": None, "depth_m": None, "weight_kg": None,
            "scans": {}, "plates": {}, "order": None,
            "unstow": {}, "evidence": [],
        })

    def _handle(self, event):
        kind, values, cursor = event["event"], event["values"], event["cursor"]
        handler = getattr(self, "_handle_" + kind, None)
        if handler is None:
            raise EvidenceError(f"cursor {cursor} 出现未知事件 {kind}")
        handler(values, cursor)

    def _handle_expected(self, values, cursor):
        rack, spec, drop = values
        if spec not in self.rack_specs:
            raise EvidenceError(f"台账架 {rack} 使用未登记规格 {spec}")
        if drop not in self.drops:
            raise EvidenceError(f"台账架 {rack} 指向未知站点 {drop}")
        self.ledger[rack] = {"spec": spec, "drop": drop, "cursor": cursor}

    def _handle_rfid(self, values, cursor):
        self._record_read(values, cursor, backfilled=False)

    def _handle_rfid_late(self, values, cursor):
        # 重连补报：携带的是历史轮次，仍按原轮次挂证据，不能挂到当前车位。
        self._record_read(values, cursor, backfilled=True)

    def _record_read(self, values, cursor, backfilled):
        _, round_no, ids = values
        self.reads.append({
            "round": round_no, "ids": list(ids),
            "backfilled": backfilled, "cursor": cursor,
        })
        if backfilled and self._reader_offline:
            # 补报到达即视为本轮握手完成。
            self._reader_offline = False
            self.reconnects += 1

    def _handle_offline(self, values, cursor):
        self._reader_offline = True

    def _handle_online(self, values, cursor):
        if self._reader_offline:
            self._reader_offline = False
            self.reconnects += 1

    def _handle_depth(self, values, cursor):
        slot_name, round_no, _mode, depth_m = values
        slot = self._slot(slot_name)
        slot["round"] = round_no
        slot["depth_m"] = depth_m
        slot["evidence"].append(f"depth#{cursor}")

    def _handle_weigh(self, values, cursor):
        slot_name, round_no, weight_kg = values
        slot = self._slot(slot_name)
        slot["round"] = round_no
        slot["weight_kg"] = weight_kg
        slot["evidence"].append(f"weigh#{cursor}")

    def _handle_scan(self, values, cursor):
        slot_name, round_no, rack, weight_kg = values
        slot = self._slot(slot_name)
        slot["round"] = round_no
        slot["scans"][rack] = weight_kg
        slot["evidence"].append(f"scan#{cursor}")

    def _handle_plate(self, values, cursor):
        slot_name, rack, state = values
        slot = self._slot(slot_name)
        slot["plates"][rack] = state
        slot["evidence"].append(f"plate#{cursor}")

    def _handle_stack_order(self, values, cursor):
        slot_name, order = values
        slot = self._slot(slot_name)
        slot["order"] = list(order)
        slot["evidence"].append(f"order#{cursor}")

    def _handle_unstow(self, values, cursor):
        slot_name, rack, marker = values
        self._slot(slot_name)["unstow"][rack] = marker
        self.slots[slot_name]["evidence"].append(f"unstow#{cursor}")

    def _handle_receive(self, values, cursor):
        drop, rack, doc = values
        self.docs[doc] = {"drop": drop, "rack": rack, "cursor": cursor}

    def _handle_correction(self, values, cursor):
        doc, new_rack = values
        if doc not in self.docs:
            raise EvidenceError(f"更正单指向不存在的交接单 {doc}")
        old_rack = self.docs[doc]["rack"]
        self.docs[doc]["rack"] = new_rack
        self.corrections.append({
            "doc": doc, "old": old_rack, "new": new_rack, "cursor": cursor,
        })

    def _handle_reserve(self, values, cursor):
        field, rack = values
        self.reserves[rack] = {"field": field, "cursor": cursor}

    def _handle_reuse(self, values, cursor):
        field, rack = values
        self.reuses[rack] = {"field": field, "cursor": cursor}

    # ------------------------------------------------------------------ 分析

    def _stop_index(self, marker):
        """after_early 一类标记 -> 最早可取的站点下标。"""
        if marker in self.drops:
            return self.drops.index(marker)
        if marker.startswith("after_"):
            stop = marker[len("after_"):]
            if stop in self.drops:
                return min(len(self.drops) - 1, self.drops.index(stop) + 1)
        raise EvidenceError(f"无法解释的取架时机 {marker}")

    def _reads_for_round(self, round_no):
        return [read for read in self.reads if read["round"] == round_no]

    def _slot_spec(self, slot):
        """根据直接扫码、嵌套顺序和射频集合反查车位规格，混规格即异常。"""
        candidates = set()
        candidates.update(self.ledger[rack]["spec"]
                          for rack in slot["scans"] if rack in self.ledger)
        if slot["order"]:
            candidates.update(self.ledger[rack]["spec"]
                              for rack in slot["order"] if rack in self.ledger)
        for read in self._reads_for_round(slot["round"]):
            candidates.update(self.ledger[rack]["spec"]
                              for rack in read["ids"] if rack in self.ledger)
        if len(candidates) > 1:
            return None, "同一车位出现多种架规格，不能共摞嵌套"
        if not candidates:
            return None, "缺少可判定规格的读码"
        spec_id = candidates.pop()
        return spec_id, None

    @staticmethod
    def _depth_count(depth_m, per_rack):
        count = round(depth_m / per_rack, 6)
        rounded = round(count)
        if abs(count - rounded) > 0.02 or rounded < 1:
            return None, f"深度 {depth_m}m 不是单架 {per_rack}m 的整数倍"
        return rounded, None

    def _build_stack(self, slot_name, slot):
        spec_id, spec_problem = self._slot_spec(slot)
        if spec_problem:
            # 混规格无法共摞，属于实物位置约束冲突，直接拒绝整次判定。
            raise EvidenceError(f"车位 {slot_name}：{spec_problem}")
        spec = self.rack_specs.get(spec_id) if spec_id else None
        anomalies = []

        depth_count = None
        if slot["depth_m"] is not None and spec is not None:
            depth_count, problem = self._depth_count(
                slot["depth_m"], spec["depth"])
            if problem:
                anomalies.append(problem)
            elif depth_count > spec["max_stack"]:
                anomalies.append(
                    f"深度推出 {depth_count} 层，超过 {spec_id} 规格上限 "
                    f"{spec['max_stack']} 层")

        reads = self._reads_for_round(slot["round"]) if slot["round"] is not None else []
        rfid_ids, backfilled = set(), any(r["backfilled"] for r in reads)
        for read in reads:
            rfid_ids.update(read["ids"])
        scan_ids = set(slot["scans"])
        ordered = slot["order"]

        if ordered is not None:
            members = list(ordered)
            order_known = True
        else:
            members = sorted(scan_ids | rfid_ids)
            order_known = False

        # 重量账：空架皮重 + 仍挂着的底板。
        attached_plates = [rack for rack, state in slot["plates"].items()
                           if state not in ("removed", "none")]
        residual_kg = None
        weight_explained = slot["weight_kg"] is None
        if spec is not None and slot["weight_kg"] is not None:
            known_racks = [r for r in members if r in self.ledger]
            expected = len(known_racks) * spec["tare"]
            expected += len(attached_plates) * spec["plates"]
            residual_kg = round(slot["weight_kg"] - expected, 6)
            weight_explained = abs(residual_kg) <= self.tolerance
            if not weight_explained and residual_kg < 0:
                anomalies.append(
                    f"整摞 {slot['weight_kg']}kg 轻于已知皮重合计 {expected}kg")

        # 身份证据是否足以认定内部架：射频人数=深度层数、顺序齐全、重量可解释。
        identity_complete = bool(members)
        if len(members) > 1 and not rfid_ids:
            identity_complete = False
            anomalies.append("嵌套摞缺少射频读码，深度只能看到最外一架")
        if depth_count is not None and len(members) != depth_count:
            identity_complete = False
        if rfid_ids and rfid_ids != set(members):
            identity_complete = False
        if len(members) > 1 and not order_known:
            identity_complete = False
        if not weight_explained:
            identity_complete = False
        if spec is None or anomalies:
            identity_complete = False

        rows = []
        for position, rack in enumerate(members):
            blocked_by = ordered[:position] if order_known else []
            earliest = 0
            for constrained in (rack, *blocked_by):
                marker = slot["unstow"].get(constrained)
                if marker is not None:
                    earliest = max(earliest, self._stop_index(marker))

            if rack in scan_ids:
                physical = "confirmed"
                evidence = []
            elif identity_complete:
                # 射频 + 深度 + 已知底板 + 位置约束共同说明内部身份。
                physical = "confirmed"
                evidence = []
            else:
                physical = "inferred" if rack in rfid_ids or rack in scan_ids else "unseen"
                evidence = []

            evidence.extend(slot["evidence"])
            for read in reads:
                tag = "rfid_late#" if read["backfilled"] else "rfid#"
                evidence.append(f"{tag}{read['cursor']}")

            if rack in slot["plates"] and rack in attached_plates:
                empty = "contradicted"
                empty_reason = "可拆底板仍未拆除"
            elif rack in slot["scans"] and spec is not None:
                empty = "confirmed" if slot["scans"][rack] == spec["tare"] else "contradicted"
                empty_reason = None if empty == "confirmed" else "单架读数与空架皮重不符"
            else:
                # 整秤重量与台账相同不足以确认内部架空架。
                empty = "unconfirmed"
                empty_reason = "没有单架读码或称量，整摞重量不能证实空架"

            rows.append({
                "rack": rack,
                "spec": spec_id,
                "position": "outer" if position == 0 else f"inner_{position}",
                "blocked_by": blocked_by,
                "earliest_stop_index": earliest,
                "earliest_stop": self.drops[earliest],
                "physical": physical,
                "empty": empty,
                "empty_reason": empty_reason,
                "plate": slot["plates"].get(rack),
                "backfilled_rfid": backfilled,
                "evidence": sorted(set(evidence)),
            })

        return {
            "slot": slot_name,
            "round": slot["round"],
            "spec": spec_id,
            "depth_count": depth_count,
            "max_stack": spec["max_stack"] if spec else None,
            "depth_m": slot["depth_m"],
            "weight_kg": slot["weight_kg"],
            "attached_plates": attached_plates,
            "residual_kg": residual_kg,
            "weight_explained": weight_explained,
            "unknown_residual": (residual_kg is not None and not weight_explained
                                 and residual_kg > self.tolerance),
            "identity_complete": identity_complete,
            "all_empty_confirmed": bool(rows) and all(
                row["empty"] == "confirmed" for row in rows),
            "provisional": bool(attached_plates) or (
                residual_kg is not None and not weight_explained),
            "anomalies": anomalies,
            "racks": rows,
        }

    def _effective_receipts(self):
        """更正后的交接单：doc -> 当前有效架。"""
        receipts = {}
        for doc, record in self.docs.items():
            receipts.setdefault(record["rack"], []).append(
                {"doc": doc, "drop": record["drop"], "cursor": record["cursor"]})
        return receipts

    def report(self):
        stacks = [self._build_stack(name, slot)
                  for name, slot in sorted(self.slots.items())]
        receipts = self._effective_receipts()
        corrected_news = {item["new"] for item in self.corrections}

        # rack -> 所在摞行，便于汇总。
        located = {}
        for stack in stacks:
            for row in stack["racks"]:
                located[row["rack"]] = (stack, row)

        racks = {}
        for rack, entry in sorted(self.ledger.items()):
            reasons, evidence = [], []
            stack, row = located.get(rack, (None, None))
            collected = bool(row and row["physical"] == "confirmed"
                             and stack["identity_complete"])
            if row:
                evidence.extend(row["evidence"])
            else:
                reasons.append("班次中没有任何实物读码")

            rack_receipts = receipts.get(rack, [])
            returned = bool(rack_receipts) and collected
            if rack_receipts and not collected:
                reasons.append("交接单存在但实物证据不足，不能认定归还")

            if row and row["empty"] == "contradicted":
                reasons.append(row["empty_reason"] or "空架状态被否定")
            elif row and row["empty"] == "unconfirmed":
                reasons.append(row["empty_reason"])
            if stack and stack["unknown_residual"]:
                reasons.append(
                    f"整摞重量残差 {stack['residual_kg']}kg 未解释，按未知底板留余量")
            if stack and stack["anomalies"]:
                reasons.extend(stack["anomalies"])
            if row and row["blocked_by"]:
                reasons.append(
                    f"嵌套在内层，被 {','.join(row['blocked_by'])} 堵住，"
                    f"最早 {row['earliest_stop']} 站可取")

            expected_index = self.drops.index(entry["drop"])
            conflict = None
            if row and row["earliest_stop_index"] > expected_index:
                conflict = {
                    "expected_stop": entry["drop"],
                    "accessible_stop": row["earliest_stop"],
                }
                reasons.append(
                    f"台账要求 {entry['drop']} 站交付，实际最早 "
                    f"{row['earliest_stop']} 站才能取出")

            reuse = self.reuses.get(rack)
            reservation = self.reserves.get(rack)
            if reuse:
                evidence.append(f"reuse#{reuse['cursor']}")
                reasons.append(f"已由 {reuse['field']} 实际领用，责任随复投转移")
            if reservation:
                evidence.append(f"reserve#{reservation['cursor']}")

            adjustable = (returned
                          and bool(row) and row["empty"] == "confirmed"
                          and reuse is None
                          and not (stack and stack["provisional"]))
            transferable = rack in corrected_news and reuse is None
            pending = bool(reasons) or not returned or not adjustable

            flags = []
            if adjustable:
                flags.append("adjustable")
            if pending:
                flags.append("pending")
            if returned:
                flags.append("returned")

            racks[rack] = {
                "spec": entry["spec"],
                "expected_stop": entry["drop"],
                "slot": stack["slot"] if stack else None,
                "collected": collected,
                "returned": returned,
                "adjustable": adjustable,
                "pending": pending,
                "transferable": transferable,
                "flags": flags,
                "receipts": rack_receipts,
                "reservation": reservation,
                "reuse": reuse,
                "conflict": conflict,
                "reasons": [r for r in reasons if r],
                "evidence": sorted(set(evidence)),
            }

        load = self._load_report(stacks)
        corrections = self._correction_report(receipts)
        reservations = self._reservation_report(racks)
        return {
            "truck": self.truck_id,
            "drops": list(self.drops),
            "stacks": stacks,
            "racks": racks,
            "load": load,
            "drop_plan": self._drop_plan(racks),
            "corrections": corrections,
            "reservations": reservations,
            "commands": self._commands(stacks),
        }

    def _load_report(self, stacks):
        total = 0
        for stack in stacks:
            if stack["weight_kg"] is not None:
                total += stack["weight_kg"]
            else:
                weights = [w for slot in self.slots.values()
                           for w in slot["scans"].values()]
                total += sum(weights)
        max_kg = self.truck_spec["max_kg"]
        provisional = any(stack["provisional"] for stack in stacks)
        return {
            "total_kg": total,
            "max_kg": max_kg,
            "margin_kg": max_kg - total,
            "within_limit": total <= max_kg,
            "slots_used": len(stacks),
            "slots_max": self.truck_spec["slots"],
            "provisional_load": provisional,
            "note": ("存在未拆底板或重量残差，不得把整摞标为空架"
                     if provisional else "装载重量均可由皮重与底板解释"),
        }

    def _drop_plan(self, racks):
        plan = []
        for index, stop in enumerate(self.drops):
            rows = []
            for rack, view in racks.items():
                if view["expected_stop"] != stop:
                    continue
                row = {
                    "rack": rack,
                    "feasible": view["conflict"] is None,
                    "conflict": view["conflict"],
                    "receipts": view["receipts"],
                }
                rows.append(row)
            plan.append({"stop": stop, "index": index, "rows": rows})
        return plan

    def _correction_report(self, receipts):
        out = []
        for item in self.corrections:
            old, new = item["old"], item["new"]
            old_reuse = self.reuses.get(old)
            if old_reuse:
                action = "audit_issuance"
                note = (f"{old} 的交接单被更正走，但已在 cursor "
                        f"{old_reuse['cursor']} 由 {old_reuse['field']} 领用，"
                        "必须回查实际领用记录")
            else:
                action = "release_qualification"
                note = f"{old} 未再次使用，复投资格可让给其他田"
            out.append({
                "doc": item["doc"],
                "old_rack": old,
                "new_rack": new,
                "cursor": item["cursor"],
                "action": action,
                "note": note,
                "new_rack_unused": new not in self.reuses,
            })
        return out

    def _reservation_report(self, racks):
        out = []
        for rack, reservation in sorted(self.reserves.items()):
            view = racks.get(rack)
            confirmable = bool(view and view["adjustable"])
            out.append({
                "field": reservation["field"],
                "rack": rack,
                "cursor": reservation["cursor"],
                "confirmable": confirmable,
                "reasons": view["reasons"] if view else ["台账外架号"],
            })
        return out

    def _commands(self, stacks):
        commands = set()
        if self.reconnects:
            commands.add(Command("reader", "status", None,
                                 "读码器重新上线，核对握手与补报轮次"))
        for stack in stacks:
            if not stack["identity_complete"]:
                commands.add(Command(
                    "reader", "reread", stack["slot"],
                    "证据链不足以认定内部身份：" + "；".join(stack["anomalies"])
                    if stack["anomalies"] else "射频、深度或顺序证据不齐"))
            elif stack["provisional"]:
                commands.add(Command(
                    "reader", "reread", stack["slot"],
                    "底板未拆或重量残差未解释，需要现场复核"))
        return [command.envelope() for command in sorted(
            commands, key=lambda c: (c.device, c.op, c.slot or ""))]
