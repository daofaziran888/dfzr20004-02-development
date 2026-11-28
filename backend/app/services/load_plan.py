"""配载方案领域服务：关联运单和航次，某船某航次如何配载。

v2: 新增舱位配重校核——在装载顺序/舱位分配之上同时核验单舱与整船承重，
    签发分舱放行签条与整船签发签条，支持驳船交接、交接班复算与派用视图。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.stowage import (
    HoldState,
    StowageBoard,
    decision_dict,
    recheck_dict,
)
from app.store import store


class LoadPlanService(BaseModuleService):
    MODULE = "load_plan"
    ENTITY = "配载计划"
    OPERATION_TERM = "确认配载"
    LIST_FIELDS = ["装载顺序", "舱位分配", "稳性校验", "积载因数", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["装载顺序", "舱位分配"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"确认配载": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = []

    REF_FIELDS = ["voyage_id", "cargo_manifest_id"]

    STOWAGE_ACTIONS = ["到货登记", "提交申请", "单舱放行", "整船离港", "驳船交接",
                       "舱口闭窗", "调整舱上限", "撤下货票", "交接复算"]

    def __init__(self) -> None:
        self._boards: dict[int, StowageBoard] = {}

    def get_cargo_manifest(self, plan_id: int) -> dict[str, Any] | None:
        """获取配载方案关联的运单。"""
        entry = store.find("load_plan", plan_id)
        if entry and entry.get("cargo_manifest_id"):
            return store.find("cargo_manifest", entry["cargo_manifest_id"])
        return None

    # ── 舱位配重校核 ─────────────────────────────────────────

    def stowage_setup(
        self,
        plan_id: int,
        *,
        ship_limit: float,
        holds: list[dict[str, Any]],
        tickets: list[dict[str, Any]],
        vessel_id: int | None = None,
    ) -> tuple[StowageBoard | None, str]:
        """初始化配重校核：整船上限、分舱上限与已配载货票。

        船舶登记关联：vessel_id 未显式给出时，沿 配载计划→航次→船舶 解析。
        """
        entry = store.find(self.MODULE, plan_id)
        if entry is None:
            return None, f"配载计划 {plan_id} 不存在或已归档"
        if plan_id in self._boards:
            return None, f"配载计划 {plan_id} 已初始化配重校核"
        if vessel_id is None and entry.get("voyage_id"):
            voyage = store.find("voyage", int(entry["voyage_id"]))
            if voyage and voyage.get("vessel_id"):
                vessel_id = int(voyage["vessel_id"])
        board = StowageBoard(
            plan_id=plan_id,
            vessel_id=vessel_id,
            ship_limit=float(ship_limit),
            holds={h["hold_id"]: HoldState(h["hold_id"], float(h["limit"])) for h in holds},
        )
        for ticket in tickets:
            decision = board.add_ticket(
                str(ticket["ticket_id"]), str(ticket["hold_id"]), float(ticket["weight"]))
            if not decision.approved:
                return None, f"初始化失败：{decision.detail}"
        self._boards[plan_id] = board
        return board, (f"配重校核已初始化：整船上限 {board.ship_limit:g}t，"
                       f"{len(board.holds)} 个舱，{len(board.tickets)} 票")

    def stowage_board(self, plan_id: int) -> StowageBoard | None:
        return self._boards.get(plan_id)

    def stowage_action(
        self, plan_id: int, action: str, params: dict[str, Any]
    ) -> tuple[bool, str, dict[str, Any]]:
        """配重校核动作分派；返回 (是否成功, 消息, 附加数据)。"""
        board = self._boards.get(plan_id)
        if board is None:
            return False, f"配载计划 {plan_id} 尚未初始化配重校核", {}
        if action == "到货登记":
            decision = board.add_ticket(
                str(params.get("ticket_id", "")), str(params.get("hold_id", "")),
                float(params.get("weight", 0) or 0))
            return decision.approved, decision.detail, {"decision": decision_dict(decision)}
        if action == "提交申请":
            decisions = board.submit(list(params.get("requests") or []))
            message = "；".join(
                f"{'批准' if d.approved else '拒绝'}[{d.reason.value}] {d.detail}"
                for d in decisions)
            return all(d.approved for d in decisions), message, {
                "decisions": [decision_dict(d) for d in decisions]}
        if action == "单舱放行":
            decision = board.request_hold_release(str(params.get("hold_id", "")))
            return decision.approved, decision.detail, {"decision": decision_dict(decision)}
        if action == "整船离港":
            decision = board.request_ship_departure()
            return decision.approved, decision.detail, {"decision": decision_dict(decision)}
        if action == "驳船交接":
            decision = board.barge_handover(str(params.get("hold_id", "")))
            return decision.approved, decision.detail, {"decision": decision_dict(decision)}
        if action == "舱口闭窗":
            decision = board.close_hold_window(str(params.get("hold_id", "")))
            return decision.approved, decision.detail, {"decision": decision_dict(decision)}
        if action == "调整舱上限":
            decision = board.change_hold_limit(
                str(params.get("hold_id", "")), float(params.get("limit", 0) or 0))
            return decision.approved, decision.detail, {"decision": decision_dict(decision)}
        if action == "撤下货票":
            decision = board.remove_ticket(str(params.get("ticket_id", "")))
            return decision.approved, decision.detail, {"decision": decision_dict(decision)}
        if action == "交接复算":
            reports = board.shift_handover_recheck()
            message = "；".join(
                f"{r.slip_id} 按放行时快照 {r.limit_snapshot:g}t 复算：占用 {r.occupied:g}t，"
                f"{'仍有效' if r.ok else '复算失效'}"
                f"（现行上限 {r.current_limit:g}t 不覆盖旧签条）"
                for r in reports) or "无有效分舱签条"
            return all(r.ok for r in reports), message, {
                "reports": [recheck_dict(r) for r in reports]}
        return False, f"动作「{action}」不属于配重校核可执行范围", {
            "available": self.STOWAGE_ACTIONS}

    def release_slips_for_vessel(self, vessel_id: int) -> list[dict[str, Any]]:
        """船舶登记关联分舱放行签条：该船所有配载计划发出的分舱/整船签条。"""
        slips: list[dict[str, Any]] = []
        for board in self._boards.values():
            if board.vessel_id != vessel_id:
                continue
            for slip in board.slips:
                slips.append({
                    "plan_id": board.plan_id,
                    "slip_id": slip.slip_id,
                    "kind": slip.kind.value,
                    "hold_id": slip.hold_id,
                    "ticket_ids": list(slip.ticket_ids),
                    "limit_snapshot": slip.limit_snapshot,
                    "status": slip.status.value,
                })
        return slips
