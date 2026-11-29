"""跨模块业务流程API端点。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Query

from app import business_rules as br
from app.services import supply_claim
from app.store import store

router = APIRouter(prefix="/api/cross", tags=["跨模块流程"])


# ---- Flow 1: 矿山登记 → 证照管理 → 井巷设计 ----

@router.get("/mine-to-license/{mine_id}")
def mine_to_license(mine_id: int) -> dict:
    """检查矿山登记状态以供证照审批。"""
    return br.flow_mine_to_license(mine_id)


@router.get("/license-to-shaft/{mine_id}")
def license_to_shaft(mine_id: int) -> dict:
    """检查井巷设计前置条件（矿山确认+有效证照）。"""
    return br.flow_license_to_shaft(mine_id)


# ---- Flow 2: 井巷设计 → 通风系统 → 瓦斯监测 ----

@router.get("/shaft-to-ventilation/{shaft_id}")
def shaft_to_ventilation(shaft_id: int) -> dict:
    return br.flow_shaft_to_ventilation(shaft_id)


@router.get("/ventilation-to-gas/{vent_id}")
def ventilation_to_gas(vent_id: int) -> dict:
    return br.flow_ventilation_to_gas(vent_id)


# ---- Flow 3: 瓦斯监测 → 巡检计划 → 巡检记录 ----

@router.get("/gas-thresholds")
def gas_thresholds() -> dict:
    """获取所有超阈值的瓦斯监测记录。"""
    alerts = br.check_gas_thresholds()
    return {"count": len(alerts), "alerts": alerts}


@router.post("/gas-trigger-inspect/{gas_id}")
def gas_trigger_inspect(gas_id: int) -> dict:
    """瓦斯超阈值时自动生成巡检计划。"""
    return br.gas_trigger_inspect_plan(gas_id)


# ---- Flow 4: 巡检记录 → 隐患整改 ----

@router.post("/inspect-to-hazard/{log_id}")
def inspect_to_hazard(log_id: int) -> dict:
    """巡检不合格时自动生成隐患整改记录。"""
    return br.inspect_log_to_hazard(log_id)


# ---- Flow 5: 隐患整改 → 整改验收 ----

@router.get("/hazard-verify/{hazard_id}")
def hazard_verify(hazard_id: int) -> dict:
    """检查整改验收条件。"""
    return br.verify_hazard_rectify(hazard_id)


# ---- Flow 6: 应急预案 → 演练记录 → 安全培训 ----

@router.get("/plan-to-drill/{plan_id}")
def plan_to_drill(plan_id: int) -> dict:
    return br.flow_plan_to_drill(plan_id)


@router.get("/drill-to-training/{drill_id}")
def drill_to_training(drill_id: int) -> dict:
    return br.drill_to_training(drill_id)


# ---- Flow 7: 设备检测 → 物资供应 ----

@router.post("/equip-to-supply/{inspect_id}")
def equip_to_supply(
    inspect_id: int,
    payload: dict[str, Any] | None = Body(default=None),
) -> dict:
    """设备检测不合格时生成/复用物资申领（详情入口，幂等）。"""
    body = payload or {}
    return br.equip_inspect_to_supply(
        inspect_id,
        model=body.get("model") or body.get("规格型号") or body.get("claim_model"),
        operator=str(body.get("operator") or ""),
        source=str(body.get("source") or "detail"),
    )


@router.get("/equip-inspect/{inspect_id}/claim")
def equip_claim_for_inspect(inspect_id: int, model: str | None = Query(default=None)) -> dict:
    """回查检测事项的有效申领；型号必须明示兼容才能回查。"""
    claim = supply_claim.find_active_claim(inspect_id, model)
    if claim is None:
        return {"ok": False, "message": "该检测事项暂无有效申领", "claim": None, "receipt": None}
    return {
        "ok": True,
        "message": "已找到有效申领",
        "claim": claim,
        "receipt": supply_claim.claim_receipt(claim, reused=True),
    }


@router.post("/equip-claim-batches")
def create_equip_claim_batch(payload: dict[str, Any] = Body(...)) -> dict:
    """多选设备后逐台办理，返回逐设备申领回执。"""
    return supply_claim.create_batch(
        payload.get("inspect_ids") or payload.get("ids"),
        items=payload.get("items"),
        models=payload.get("models"),
        operator=str(payload.get("operator") or ""),
        remark=str(payload.get("remark") or ""),
        stop_after=payload.get("stop_after"),
        pause_on_material=bool(payload.get("pause_on_material")),
    )


@router.get("/equip-claim-batches")
def list_equip_claim_batches() -> dict:
    batches = supply_claim.list_batches()
    return {"ok": True, "batches": batches, "count": len(batches)}


@router.get("/equip-claim-batches/{batch_id}")
def get_equip_claim_batch(batch_id: int) -> dict:
    batch = supply_claim.get_batch(batch_id)
    if batch is None:
        return {"ok": False, "message": f"批次 {batch_id} 不存在", "batch_id": batch_id}
    return batch


@router.post("/equip-claim-batches/{batch_id}/resume")
def resume_equip_claim_batch(
    batch_id: int,
    payload: dict[str, Any] | None = Body(default=None),
) -> dict:
    """断线续做：按已落库的受理记录恢复实际进度，不重复建单。"""
    body = payload or {}
    batch = supply_claim.resume_batch(
        batch_id,
        models=body.get("models"),
        inspect_ids=body.get("inspect_ids") or body.get("ids"),
        items=body.get("items"),
        operator=str(body.get("operator") or ""),
    )
    if batch is None:
        return {"ok": False, "message": f"批次 {batch_id} 不存在", "batch_id": batch_id}
    return batch


@router.get("/equip-claims")
def list_equip_claims(
    inspect_id: int | None = Query(default=None),
    batch_id: int | None = Query(default=None),
    state: str | None = Query(default=None),
) -> dict:
    receipts = supply_claim.list_claims(inspect_id=inspect_id, batch_id=batch_id, state=state)
    return {"ok": True, "claims": receipts, "receipts": receipts, "count": len(receipts)}


@router.get("/equip-claims/pending")
def pending_equip_claims() -> dict:
    receipts = supply_claim.pending_claims()
    return {"ok": True, "claims": receipts, "receipts": receipts, "count": len(receipts)}


@router.get("/equip-inspect/{inspect_id}/todos")
def equip_claim_todos(inspect_id: int, batch_id: int | None = Query(default=None)) -> dict:
    """设备端批次待办：读取受理状态回写后的设备记录。"""
    inspect = store.find("equip_inspect", inspect_id)
    if inspect is None:
        return {"ok": False, "message": f"检测记录 {inspect_id} 不存在"}
    receipts = supply_claim.list_claims(inspect_id=inspect_id)
    if batch_id is not None:
        receipts = [item for item in receipts if item.get("batch_id") == batch_id]
    return {
        "ok": True,
        "inspect_id": inspect_id,
        "equipment": inspect.get("设备名称"),
        "claim_state": inspect.get("申领状态", ""),
        "batch_todo": inspect.get("批次待办", ""),
        "claim_id": inspect.get("申领记录"),
        "receipt_no": inspect.get("申领回执", ""),
        "batch_id": inspect.get("申领批次"),
        "actual_model": inspect.get("实际采购型号", ""),
        "claims": receipts,
    }


@router.get("/equip-claims/{claim_id}")
def get_equip_claim(claim_id: int) -> dict:
    detail = supply_claim.claim_detail(claim_id)
    if detail is None:
        return {"ok": False, "message": f"申领 {claim_id} 不存在"}
    return {"ok": True, **detail}


@router.post("/equip-claims/{claim_id}/supplement")
def supplement_equip_claim(claim_id: int, payload: dict[str, Any] = Body(...)) -> dict:
    """给规格未核实的设备单独补录材料，补录后仍需逐设备审批。"""
    return supply_claim.supplement_claim(
        claim_id,
        model=payload.get("model") or payload.get("规格型号"),
        quantity=payload.get("quantity") or payload.get("申请数量"),
        operator=str(payload.get("operator") or ""),
        note=str(payload.get("note") or ""),
        material_note=str(payload.get("material_note") or ""),
    )


@router.post("/equip-claims/{claim_id}/approve")
def approve_equip_claim(claim_id: int, payload: dict[str, Any] | None = Body(default=None)) -> dict:
    """按逐设备申领回执实际审批，核对买 A 型还是 B 型，并回写设备端待办。"""
    body = payload or {}
    return supply_claim.approve_claim(
        claim_id,
        actual_model=body.get("model") or body.get("actual_model") or body.get("规格型号"),
        approver=str(body.get("approver") or body.get("operator") or ""),
        note=str(body.get("note") or ""),
    )


@router.post("/equip-claim-approvals")
def approve_equip_claims(payload: dict[str, Any] = Body(...)) -> dict:
    """物资供应批量审批：逐张回执核对实际型号，返回谁还能继续办理。"""
    return supply_claim.approve_claims(
        payload.get("approvals") or payload.get("items") or [],
        approver=str(payload.get("approver") or ""),
        note=str(payload.get("note") or ""),
    )


@router.post("/equip-claims-reconcile")
def reconcile_equip_claims() -> dict:
    """回查兼容历史已受理的单独申领，合并重复记录并给出实际进度。"""
    return supply_claim.reconcile_claims()


# ---- Flow 8: 事故上报 → 隐患整改 → 闭坑审查 ----

@router.post("/accident-to-hazard/{accident_id}")
def accident_to_hazard(accident_id: int) -> dict:
    """事故上报后自动创建隐患整改。"""
    return br.accident_to_hazard(accident_id)


@router.get("/closure-prerequisites")
def closure_prerequisites() -> dict:
    """闭坑审查前置条件检查。"""
    return br.check_closure_prerequisites()


# ---- Flow 9: 环境影响 → 闭坑审查 ----

@router.get("/env-for-closure/{mine_id}")
def env_for_closure(mine_id: int) -> dict:
    """获取指定矿山环评数据供闭坑审查。"""
    return br.env_for_closure(mine_id)


# ---- Flow 10: 班前会管理 → 巡检计划 ----

@router.post("/foreman-to-inspect/{foreman_id}")
def foreman_to_inspect(foreman_id: int) -> dict:
    """根据班前会出勤自动分配巡检任务。"""
    return br.foreman_to_inspect(foreman_id)


# ---- Business rules ----

@router.get("/license-expiry")
def license_expiry() -> dict:
    """检查即将过期的证照。"""
    expiring = br.check_license_expiry()
    return {"count": len(expiring), "expiring": expiring}


@router.get("/rectify-overdue")
def rectify_overdue() -> dict:
    """检查逾期的隐患整改项。"""
    return {"overdue": br.check_rectify_overdue()}


@router.get("/rectify-overview")
def rectify_overview() -> dict:
    """隐患整改概览。"""
    return br.get_rectify_overview()


# ---- Dashboard ----

@router.get("/dashboard")
def cross_dashboard() -> dict:
    """跨模块综合看板。"""
    return br.cross_module_dashboard()


# ---- Persona ----

@router.get("/persona-modules")
def persona_modules(persona: str = Query(..., description="安监员|矿长|技术专家组")):
    modules = br.persona_modules(persona)
    return {
        "persona": persona,
        "desc": br.PERSONA_DESC.get(persona, ""),
        "modules": modules,
        "count": len(modules),
    }


@router.get("/persona-check")
def persona_check(persona: str = Query(...), module: str = Query(...)):
    has_access = br.check_persona_access(persona, module)
    return {"persona": persona, "module": module, "access": has_access}


# ---- Snapshot ----

@router.get("/all-snapshots")
def all_snapshots() -> dict:
    """获取所有模块的领域快照。"""
    from app.services import SERVICES
    return {name: svc.domain_snapshot() for name, svc in SERVICES.items()}