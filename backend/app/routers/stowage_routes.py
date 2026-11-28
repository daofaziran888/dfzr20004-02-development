"""舱位配重校核路由：配载计划的单舱/整船承重核验、分舱放行签条与驳船交接。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.schemas import ActionResult
from app.services import service_for
from app.services.load_plan import LoadPlanService

router = APIRouter(prefix="/api/load-plan", tags=["舱位配重校核"])


class HoldSetup(BaseModel):
    hold_id: str
    limit: float


class TicketSetup(BaseModel):
    ticket_id: str
    hold_id: str
    weight: float


class StowageSetupPayload(BaseModel):
    ship_limit: float
    holds: list[HoldSetup]
    tickets: list[TicketSetup] = Field(default_factory=list)
    vessel_id: int | None = None


class StowageActionPayload(BaseModel):
    action: str
    params: dict[str, Any] = Field(default_factory=dict)


def _service() -> LoadPlanService:
    service = service_for("load_plan")
    assert isinstance(service, LoadPlanService)
    return service


@router.get("/{plan_id}/stowage")
def stowage_status(plan_id: int) -> dict[str, Any]:
    """配重校核状态：各舱/整船已占重量、货票状态、已发签条与派用视图。"""
    board = _service().stowage_board(plan_id)
    if board is None:
        raise HTTPException(status_code=404, detail=f"配载计划 {plan_id} 尚未初始化配重校核")
    return board.status_snapshot()


@router.post("/{plan_id}/stowage/setup", response_model=ActionResult)
def stowage_setup(plan_id: int, payload: StowageSetupPayload) -> ActionResult:
    """初始化配重校核：整船上限、分舱上限与已配载货票。"""
    board, message = _service().stowage_setup(
        plan_id,
        ship_limit=payload.ship_limit,
        holds=[h.model_dump() for h in payload.holds],
        tickets=[t.model_dump() for t in payload.tickets],
        vessel_id=payload.vessel_id,
    )
    return ActionResult(
        ok=board is not None, message=message,
        entry=board.status_snapshot() if board else None)


@router.post("/{plan_id}/stowage/actions", response_model=ActionResult)
def stowage_action(plan_id: int, payload: StowageActionPayload) -> ActionResult:
    """配重校核动作：到货登记/提交申请/单舱放行/整船离港/驳船交接/舱口闭窗/调整舱上限/撤下货票/交接复算。"""
    ok, message, extra = _service().stowage_action(
        plan_id, payload.action.strip(), payload.params)
    return ActionResult(ok=ok, message=message, entry=extra or None)
