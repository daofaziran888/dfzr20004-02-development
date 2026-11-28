"""舱位配重校核引擎。

配载方案已有装载顺序与舱位分配，本模块在其上增加"单舱 + 整船"同时承重的核验层：

* 分舱放行签条：单舱占用 ≤ 舱上限且整船 ≤ 船上限时签发；装载员凭签条交接
  已具备确认条件的货票；已达标的舱可在靠泊窗口（闭窗）前先交驳船。
* 整船签发签条：每个舱都不超上限（已放行舱按签条快照）、整船不超载才签发；
  即使整船未超载，单舱超限也一律不准。
* 载重只占用一次：已签发放行的货票再参加整船配载，按票去重计重，不重复占用。
* 值班交接复算：按放行时采用的舱上限快照复算，后改的上限不覆盖旧签条。
* 约定：货票交驳船只改变交接状态，重量仍计入整船占用（每票一次）。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from itertools import count
from typing import Any, Iterator


class TicketStatus(Enum):
    MANIFESTED = "已配载待核"      # 已有装载顺序与舱位，尚未核验
    HOLD_RELEASED = "条件放行"     # 已有分舱放行签条
    BARGE_HANDED = "已交驳船"      # 凭分舱签条在窗口内交驳船
    SHIP_CLEARED = "整船签发"      # 整船派用签发
    REMOVED = "已撤下"             # 改配撤下，不再占载重


class SlipKind(Enum):
    HOLD_RELEASE = "分舱放行签条"
    SHIP_DEPARTURE = "整船签发签条"


class SlipStatus(Enum):
    ACTIVE = "有效"
    RECHECK_FAILED = "复算失效"


class Reason(Enum):
    OK = "OK"
    HOLD_OVER_LIMIT = "HOLD_OVER_LIMIT"              # 单舱超上限
    SHIP_OVER_LIMIT = "SHIP_OVER_LIMIT"              # 整船超上限
    HOLD_WINDOW_CLOSED = "HOLD_WINDOW_CLOSED"        # 舱口已闭窗
    NO_ACTIVE_SLIP = "NO_ACTIVE_SLIP"                # 无有效分舱签条
    TICKET_LOCKED_BY_SLIP = "TICKET_LOCKED_BY_SLIP"  # 已签发，须先作废签条
    DUPLICATE = "DUPLICATE"                          # 货票重复
    NOT_FOUND = "NOT_FOUND"


@dataclass
class HoldState:
    hold_id: str
    limit: float
    window_open: bool = True   # 靠泊窗口；闭窗后驳船不再接收


@dataclass
class TicketState:
    ticket_id: str
    hold_id: str
    weight: float
    status: TicketStatus = TicketStatus.MANIFESTED


@dataclass
class ReleaseSlip:
    slip_id: str
    kind: SlipKind
    hold_id: str | None                 # 分舱签条为舱位，整船签条为 None
    ticket_ids: tuple[str, ...]
    limit_snapshot: float               # 签发时采用的上限（分舱=舱上限，整船=船上限）
    status: SlipStatus = SlipStatus.ACTIVE


@dataclass
class Decision:
    approved: bool
    reason: Reason
    detail: str = ""
    slip: ReleaseSlip | None = None


@dataclass
class RecheckReport:
    slip_id: str
    hold_id: str
    limit_snapshot: float
    current_limit: float
    occupied: float
    ok: bool


def decision_dict(decision: Decision) -> dict[str, Any]:
    """决定结果的通用字典形态，供接口返回。"""
    return {
        "approved": decision.approved,
        "reason": decision.reason.value,
        "detail": decision.detail,
        "slip_id": decision.slip.slip_id if decision.slip else None,
    }


@dataclass
class StowageBoard:
    """一条配载计划的配重校核会话：舱位、货票、签条的全量状态。"""

    plan_id: int
    ship_limit: float
    holds: dict[str, HoldState]
    vessel_id: int | None = None
    tickets: dict[str, TicketState] = field(default_factory=dict)
    slips: list[ReleaseSlip] = field(default_factory=list)
    _seq: dict[SlipKind, Iterator[int]] = field(default_factory=lambda: {
        SlipKind.HOLD_RELEASE: count(1), SlipKind.SHIP_DEPARTURE: count(1)})

    # ── 载重占用：按票去重，每票只计一次 ─────────────────────────
    def _active_tickets(self) -> list[TicketState]:
        return [t for t in self.tickets.values() if t.status is not TicketStatus.REMOVED]

    def hold_occupied(self, hold_id: str) -> float:
        return sum(t.weight for t in self._active_tickets() if t.hold_id == hold_id)

    def ship_occupied(self) -> float:
        # 已签发过的货票再参加整船配载，也只在这里出现一次
        return sum(t.weight for t in self._active_tickets())

    def _occupied_map(self) -> tuple[dict[str, float], float]:
        occ = {hold_id: self.hold_occupied(hold_id) for hold_id in self.holds}
        return occ, sum(occ.values())

    # ── 签条 ─────────────────────────────────────────────────
    def active_hold_slip(self, hold_id: str) -> ReleaseSlip | None:
        for slip in self.slips:
            if (slip.kind is SlipKind.HOLD_RELEASE and slip.hold_id == hold_id
                    and slip.status is SlipStatus.ACTIVE):
                return slip
        return None

    def effective_hold_limit(self, hold_id: str) -> float:
        """已放行舱按签条快照，未放行舱按现行上限。"""
        slip = self.active_hold_slip(hold_id)
        return slip.limit_snapshot if slip else self.holds[hold_id].limit

    def _issue(self, kind: SlipKind, hold_id: str | None,
               ticket_ids: list[str], snapshot: float) -> ReleaseSlip:
        prefix = "HR" if kind is SlipKind.HOLD_RELEASE else "SD"
        slip = ReleaseSlip(
            slip_id=f"{prefix}-{next(self._seq[kind]):03d}",
            kind=kind, hold_id=hold_id,
            ticket_ids=tuple(ticket_ids), limit_snapshot=snapshot)
        self.slips.append(slip)
        return slip

    # ── 校核：单舱与整船同时承重（对同一占用快照评估，无副作用） ──
    def _evaluate_hold_release(self, hold_id: str,
                               occ: dict[str, float], occ_ship: float) -> Decision:
        hold = self.holds.get(hold_id)
        if hold is None:
            return Decision(False, Reason.NOT_FOUND, f"未知舱位 {hold_id}")
        if occ[hold_id] > hold.limit:
            return Decision(
                False, Reason.HOLD_OVER_LIMIT,
                f"{hold_id} 占用 {occ[hold_id]:g}t 超舱上限 {hold.limit:g}t"
                f"（整船 {occ_ship:g}t/{self.ship_limit:g}t；即使整船未超载，单舱超限也不准）")
        if occ_ship > self.ship_limit:
            return Decision(
                False, Reason.SHIP_OVER_LIMIT,
                f"整船占用 {occ_ship:g}t 超船上限 {self.ship_limit:g}t")
        return Decision(
            True, Reason.OK,
            f"{hold_id} 占用 {occ[hold_id]:g}t ≤ 舱上限 {hold.limit:g}t，"
            f"整船 {occ_ship:g}t ≤ {self.ship_limit:g}t")

    def _evaluate_ship_departure(self, occ: dict[str, float], occ_ship: float) -> Decision:
        for hold_id in self.holds:
            effective = self.effective_hold_limit(hold_id)
            if occ[hold_id] > effective:
                return Decision(
                    False, Reason.HOLD_OVER_LIMIT,
                    f"{hold_id} 占用 {occ[hold_id]:g}t 超上限 {effective:g}t，整船不得签发")
        if occ_ship > self.ship_limit:
            return Decision(
                False, Reason.SHIP_OVER_LIMIT,
                f"整船占用 {occ_ship:g}t 超船上限 {self.ship_limit:g}t")
        return Decision(True, Reason.OK, "各舱与整船均未超载")

    # ── 到货与改配 ───────────────────────────────────────────
    def add_ticket(self, ticket_id: str, hold_id: str, weight: float) -> Decision:
        if hold_id not in self.holds:
            return Decision(False, Reason.NOT_FOUND, f"未知舱位 {hold_id}")
        existing = self.tickets.get(ticket_id)
        if existing is not None and existing.status is not TicketStatus.REMOVED:
            return Decision(False, Reason.DUPLICATE, f"货票 {ticket_id} 已在 {existing.hold_id}")
        self.tickets[ticket_id] = TicketState(ticket_id, hold_id, float(weight))
        return Decision(
            True, Reason.OK,
            f"货票 {ticket_id}（{float(weight):g}t）装入 {hold_id}，"
            f"该舱占用 {self.hold_occupied(hold_id):g}t")

    def remove_ticket(self, ticket_id: str) -> Decision:
        ticket = self.tickets.get(ticket_id)
        if ticket is None or ticket.status is TicketStatus.REMOVED:
            return Decision(False, Reason.NOT_FOUND, f"未知货票 {ticket_id}")
        for slip in self.slips:
            if slip.status is SlipStatus.ACTIVE and ticket_id in slip.ticket_ids:
                return Decision(
                    False, Reason.TICKET_LOCKED_BY_SLIP,
                    f"{ticket_id} 已被 {slip.slip_id} 签发，须先作废签条才能撤下")
        ticket.status = TicketStatus.REMOVED
        return Decision(
            True, Reason.OK,
            f"{ticket_id}（{ticket.weight:g}t）已撤下，{ticket.hold_id} 可继续改配")

    def change_hold_limit(self, hold_id: str, new_limit: float) -> Decision:
        """调整舱上限：只影响未签发舱，不覆盖已发出签条的快照。"""
        hold = self.holds.get(hold_id)
        if hold is None:
            return Decision(False, Reason.NOT_FOUND, f"未知舱位 {hold_id}")
        hold.limit = float(new_limit)
        return Decision(
            True, Reason.OK,
            f"{hold_id} 上限调整为 {float(new_limit):g}t（已发签条仍按各自快照复算）")

    def close_hold_window(self, hold_id: str) -> Decision:
        hold = self.holds.get(hold_id)
        if hold is None:
            return Decision(False, Reason.NOT_FOUND, f"未知舱位 {hold_id}")
        hold.window_open = False
        return Decision(True, Reason.OK, f"{hold_id} 已闭窗")

    # ── 放行申请 ─────────────────────────────────────────────
    def request_hold_release(self, hold_id: str) -> Decision:
        occ, occ_ship = self._occupied_map()
        decision = self._evaluate_hold_release(hold_id, occ, occ_ship)
        if not decision.approved:
            return decision
        existing = self.active_hold_slip(hold_id)
        if existing:
            return Decision(True, Reason.OK, f"{hold_id} 已有有效签条 {existing.slip_id}", existing)
        ids = [t.ticket_id for t in self._active_tickets() if t.hold_id == hold_id]
        slip = self._issue(SlipKind.HOLD_RELEASE, hold_id, ids, self.holds[hold_id].limit)
        for tid in ids:
            self.tickets[tid].status = TicketStatus.HOLD_RELEASED
        return Decision(
            True, Reason.OK,
            f"{hold_id} 条件放行 {len(ids)} 票（{', '.join(ids)}），"
            f"签条 {slip.slip_id} 快照上限 {slip.limit_snapshot:g}t", slip)

    def request_ship_departure(self) -> Decision:
        occ, occ_ship = self._occupied_map()
        decision = self._evaluate_ship_departure(occ, occ_ship)
        if not decision.approved:
            return decision
        for slip in self.slips:
            if slip.kind is SlipKind.SHIP_DEPARTURE and slip.status is SlipStatus.ACTIVE:
                return Decision(True, Reason.OK, f"整船已签发 {slip.slip_id}", slip)
        ids = [t.ticket_id for t in self._active_tickets()]
        slip = self._issue(SlipKind.SHIP_DEPARTURE, None, ids, self.ship_limit)
        for tid in ids:
            ticket = self.tickets[tid]
            if ticket.status is not TicketStatus.BARGE_HANDED:
                ticket.status = TicketStatus.SHIP_CLEARED
        return Decision(
            True, Reason.OK,
            f"整船签发 {slip.slip_id}：{len(ids)} 票，"
            f"占重 {self.ship_occupied():g}t（每票只计一次）", slip)

    def submit(self, requests: list[dict[str, Any]]) -> list[Decision]:
        """同时提交的一批申请：按同一载重快照评估，再统一生效。"""
        occ, occ_ship = self._occupied_map()
        evaluated: list[Decision] = []
        for req in requests:
            req_type = req.get("type")
            if req_type == "hold_release":
                evaluated.append(
                    self._evaluate_hold_release(str(req.get("hold_id", "")), occ, occ_ship))
            elif req_type == "ship_departure":
                evaluated.append(self._evaluate_ship_departure(occ, occ_ship))
            else:
                evaluated.append(Decision(False, Reason.NOT_FOUND, f"未知申请类型 {req_type}"))
        results: list[Decision] = []
        for req, decision in zip(requests, evaluated):
            if decision.approved:
                decision = (self.request_hold_release(str(req.get("hold_id", "")))
                            if req.get("type") == "hold_release"
                            else self.request_ship_departure())
            results.append(decision)
        return results

    # ── 驳船交接 ─────────────────────────────────────────────
    def handover_manifest(self, hold_id: str) -> tuple[str, ...]:
        """装载员凭分舱放行签条得到的可交接货票清单。"""
        slip = self.active_hold_slip(hold_id)
        return slip.ticket_ids if slip else ()

    def barge_handover(self, hold_id: str) -> Decision:
        hold = self.holds.get(hold_id)
        if hold is None:
            return Decision(False, Reason.NOT_FOUND, f"未知舱位 {hold_id}")
        if not hold.window_open:
            return Decision(False, Reason.HOLD_WINDOW_CLOSED, f"{hold_id} 已闭窗，驳船不再接收")
        slip = self.active_hold_slip(hold_id)
        if slip is None:
            return Decision(
                False, Reason.NO_ACTIVE_SLIP,
                f"{hold_id} 无有效分舱签条，货票须等整船签发")
        for tid in slip.ticket_ids:
            self.tickets[tid].status = TicketStatus.BARGE_HANDED
        return Decision(
            True, Reason.OK,
            f"{hold_id} {len(slip.ticket_ids)} 票凭 {slip.slip_id} 交驳船："
            f"{', '.join(slip.ticket_ids)}", slip)

    # ── 值班交接复算 ─────────────────────────────────────────
    def shift_handover_recheck(self) -> list[RecheckReport]:
        """按放行时采用的舱上限快照复算；后改的上限不覆盖旧签条。"""
        reports: list[RecheckReport] = []
        for slip in self.slips:
            if slip.kind is not SlipKind.HOLD_RELEASE or slip.status is not SlipStatus.ACTIVE:
                continue
            assert slip.hold_id is not None
            occupied = self.hold_occupied(slip.hold_id)
            ok = occupied <= slip.limit_snapshot
            if not ok:
                slip.status = SlipStatus.RECHECK_FAILED
                for tid in slip.ticket_ids:
                    ticket = self.tickets[tid]
                    if ticket.status is TicketStatus.HOLD_RELEASED:
                        ticket.status = TicketStatus.MANIFESTED
            reports.append(RecheckReport(
                slip_id=slip.slip_id, hold_id=slip.hold_id,
                limit_snapshot=slip.limit_snapshot,
                current_limit=self.holds[slip.hold_id].limit,
                occupied=occupied, ok=ok))
        return reports

    # ── 派用视图与状态 ───────────────────────────────────────
    def assignment_view(self) -> dict[str, list[str]]:
        """派用请求视图：分清已有签条的货票和必须等整船签发的货票。"""
        hold_slipped = {tid for slip in self.slips
                        if slip.kind is SlipKind.HOLD_RELEASE and slip.status is SlipStatus.ACTIVE
                        for tid in slip.ticket_ids}
        ship_issued = any(slip.kind is SlipKind.SHIP_DEPARTURE
                          and slip.status is SlipStatus.ACTIVE
                          for slip in self.slips)
        ids = [t.ticket_id for t in self._active_tickets()]
        return {
            "with_hold_slip": [i for i in ids if i in hold_slipped],
            "awaiting_ship_slip": ([] if ship_issued
                                   else [i for i in ids if i not in hold_slipped]),
        }

    def status_snapshot(self) -> dict[str, Any]:
        occ, occ_ship = self._occupied_map()
        return {
            "plan_id": self.plan_id,
            "vessel_id": self.vessel_id,
            "ship_limit": self.ship_limit,
            "ship_occupied": occ_ship,
            "holds": [{
                "hold_id": hold.hold_id,
                "limit": hold.limit,
                "effective_limit": self.effective_hold_limit(hold.hold_id),
                "occupied": occ[hold.hold_id],
                "window_open": hold.window_open,
                "released": self.active_hold_slip(hold.hold_id) is not None,
                "handover_manifest": list(self.handover_manifest(hold.hold_id)),
            } for hold in self.holds.values()],
            "tickets": [{
                "ticket_id": t.ticket_id,
                "hold_id": t.hold_id,
                "weight": t.weight,
                "status": t.status.value,
            } for t in self.tickets.values()],
            "slips": [{
                "slip_id": s.slip_id,
                "kind": s.kind.value,
                "hold_id": s.hold_id,
                "ticket_ids": list(s.ticket_ids),
                "limit_snapshot": s.limit_snapshot,
                "status": s.status.value,
            } for s in self.slips],
            "assignment": self.assignment_view(),
        }


def recheck_dict(report: RecheckReport) -> dict[str, Any]:
    return asdict(report)
