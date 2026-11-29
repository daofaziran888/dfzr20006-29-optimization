"""物资供应领域服务：在通用物资申请之上补充设备申领的逐台审批约束。"""
from __future__ import annotations

from app.services.base import BaseModuleService


class SupplyChainService(BaseModuleService):
    MODULE = "supply_chain"
    ENTITY = "物资申请"
    OPERATION_TERM = "审批物资"
    LIST_FIELDS = ["物资名称", "规格型号", "申请数量", "紧急程度", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["物资名称", "规格型号", "申请数量"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"审批物资": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = []

    def create_entry(self, values: dict):
        """设备申领必须从检测事项生成，避免绕过唯一受理记录再建一条。"""
        from app.services import supply_claim

        if values.get("source_equip_inspect_id") not in (None, ""):
            return None, ["source_equip_inspect_id（设备申领请从检测事项发起）"]
        return super().create_entry(values)

    def run_action(self, entry_id: int, action: str):
        from app.services import supply_claim

        row = self.get_entry(entry_id)
        if row is not None and supply_claim.is_claim(row):
            state = supply_claim.derive_claim_status(row)
            if action == "审批物资":
                result = supply_claim.approve_claim(
                    supply_claim.claim_id_of(row),
                    actual_model=row.get("实际采购型号") or row.get("claim_model"),
                )
                if not result.get("ok"):
                    return None, result.get("message", "审批失败")
                return result.get("claim", row), result.get("message", "")
            if action == "提交确认" and state == supply_claim.CLAIM_MATERIAL:
                return None, "规格未核实，请先补录材料再审批"
            if action == "撤回记录":
                row = supply_claim.withdraw_claim(supply_claim.claim_id_of(row))
                if row is None:
                    return None, "该申领已审批，不能撤回"
                return row, "申领已撤回"
        return super().run_action(entry_id, action)
