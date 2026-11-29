"""设备申领批量办理的端到端测试。

覆盖：接口重试不重复写入、详情与批次共用受理记录、同设备只允许一份有效
申领、明示兼容型号可回查、待补料不给成功回执、逐设备审批与设备端回写、
断线续做按实际进度恢复、历史单独申领兼容。
"""
from __future__ import annotations

import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "backend"))

from app.services import supply_claim
from app.store import store


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _reload_store():
    import importlib
    import app.seed

    importlib.reload(app.seed)
    store._tables = {
        name: [dict(row) for row in rows]
        for name, rows in app.seed.SEED_ROWS.items()
    }
    supply_claim.reset_claim_state()
    return store


def add_inspect(
    inspect_id: int,
    *,
    equipment: str = "提升机JKM-4.5x6",
    asset_id: str | None = None,
    result: str = "不合格-异响",
    model: str = "",
    spec_verified: str | None = None,
) -> dict:
    row = {
        "id": inspect_id,
        "status": "已确认",
        "pending": False,
        "abnormal": True,
        "设备名称": equipment,
        "检测标准": "AQ 1035-2007",
        "检测结果": result,
        "规格型号": model,
        "下次检测日": "",
        "登记编号": f"EQUI-{inspect_id:04d}",
        "mine_id": 1,
        "负责人": "陈专家",
        "生效版本": "v1.0",
        "备注说明": "当班检测",
    }
    if asset_id:
        row["设备编号"] = asset_id
    if spec_verified:
        row["规格核实"] = spec_verified
    store.rows("equip_inspect").append(row)
    return row


def claims_for(inspect_id: int) -> list[dict]:
    return [
        row for row in store.rows("supply_chain")
        if row.get("source_equip_inspect_id") == inspect_id
        and supply_claim.derive_claim_status(row) not in (
            supply_claim.CLAIM_MERGED, supply_claim.CLAIM_WITHDRAWN)
    ]


# ---------------------------------------------------------------------------
# 幂等：接口失败重试 / 详情与批次共用受理记录
# ---------------------------------------------------------------------------

class TestIdempotentClaim:
    def test_retry_does_not_write_twice(self):
        _reload_store()
        add_inspect(9001, asset_id="H-9001")
        first = supply_claim.ensure_claim(9001, model="A型")
        second = supply_claim.ensure_claim(9001, model="A型")
        assert first["created"] is True
        assert second["created"] is False and second["reused"] is True
        assert first["claim"]["id"] == second["claim"]["id"]
        assert len(claims_for(9001)) == 1

    def test_detail_and_batch_share_one_record(self):
        _reload_store()
        add_inspect(9002, asset_id="H-9002")
        detail = supply_claim.ensure_claim(9002, model="A型", source="detail")
        batch = supply_claim.create_batch([9002], models={"9002": "B型"})
        receipt = batch["items"][0]
        assert receipt["claim_id"] == detail["claim"]["id"]
        assert len(claims_for(9002)) == 1

    def test_concurrent_detail_and_batch_create_once(self):
        _reload_store()
        add_inspect(9003, asset_id="H-9003")
        barrier = threading.Barrier(2)
        results: list = []

        def detail():
            barrier.wait()
            results.append(supply_claim.ensure_claim(9003, model="A型", source="detail"))

        def batch():
            barrier.wait()
            results.append(supply_claim.create_batch([9003], models={"9003": "B型"}))

        threads = [threading.Thread(target=detail), threading.Thread(target=batch)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert len(claims_for(9003)) == 1

    def test_later_inspect_of_same_asset_reuses_claim(self):
        _reload_store()
        add_inspect(9004, asset_id="HOIST-X", result="不合格-钢丝绳磨损")
        add_inspect(9005, asset_id="HOIST-X", result="不合格-复查仍有异响")
        first = supply_claim.ensure_claim(9004, model="A型")
        second = supply_claim.ensure_claim(9005, model="A型")
        assert second["reused"] is True
        assert second["claim"]["id"] == first["claim"]["id"]
        assert len(claims_for(9004)) == 1 and len(claims_for(9005)) == 0


# ---------------------------------------------------------------------------
# 型号兼容：A/B 型只算一件，非兼容型号不允许第二份
# ---------------------------------------------------------------------------

class TestModelCompatibility:
    def test_declared_compatible_model_returns_same_claim(self):
        _reload_store()
        add_inspect(9100, asset_id="H-9100")
        first = supply_claim.ensure_claim(9100, model="A型备件")
        retry = supply_claim.ensure_claim(9100, model="B型")
        assert first["claim"]["id"] == retry["claim"]["id"]
        assert len(claims_for(9100)) == 1
        # 回查：已明示兼容的 B 型能查到，未声明兼容的 C 型查不到。
        assert supply_claim.find_active_claim(9100, "B型")["id"] == first["claim"]["id"]
        assert supply_claim.find_active_claim(9100, "C型") is None

    def test_incompatible_model_is_rejected(self):
        _reload_store()
        add_inspect(9101, asset_id="H-9101")
        supply_claim.ensure_claim(9101, model="A型")
        conflict = supply_claim.ensure_claim(9101, model="C型")
        assert conflict["ok"] is False and conflict["conflict"] is True
        assert len(claims_for(9101)) == 1

    def test_retry_does_not_count_a_and_b_twice(self):
        _reload_store()
        add_inspect(9102, asset_id="H-9102")
        supply_claim.ensure_claim(9102, model="A型")
        supply_claim.ensure_claim(9102, model="B型")
        supply_claim.ensure_claim(9102, model="A型")
        assert len(claims_for(9102)) == 1

    def test_two_distinct_devices_with_same_spec_are_separate(self):
        _reload_store()
        add_inspect(9103, asset_id="HOIST-1")
        add_inspect(9104, asset_id="HOIST-2")
        one = supply_claim.ensure_claim(9103, model="A型")
        two = supply_claim.ensure_claim(9104, model="A型")
        assert one["claim"]["id"] != two["claim"]["id"]
        approved_one = supply_claim.approve_claim(one["claim"]["id"], actual_model="A型")
        approved_two = supply_claim.approve_claim(two["claim"]["id"], actual_model="A型")
        assert approved_one["ok"] and approved_two["ok"]
        assert approved_one["claim"]["id"] != approved_two["claim"]["id"]


# ---------------------------------------------------------------------------
# 待补料：不给成功回执，补录后才审批
# ---------------------------------------------------------------------------

class TestMaterialPending:
    def test_unverified_spec_gets_no_success_receipt(self):
        _reload_store()
        add_inspect(
            9200, equipment="瓦斯抽放泵2BEA-353", asset_id="PUMP-1",
            result="不合格-轴承异响", spec_verified="未核实",
        )
        result = supply_claim.ensure_claim(9200)
        receipt = result["receipt"]
        assert receipt["success"] is False
        assert receipt["effective"] is False
        assert receipt["needs_material"] is True
        assert receipt["state"] == supply_claim.CLAIM_MATERIAL
        # 待补料不能审批
        blocked = supply_claim.approve_claim(result["claim"]["id"], actual_model="A型")
        assert blocked["ok"] is False and blocked["needs_material"] is True

    def test_supplement_then_approve(self):
        _reload_store()
        add_inspect(9201, equipment="瓦斯抽放泵2BEA-353", asset_id="PUMP-2",
                    result="不合格-轴承异响", spec_verified="未核实")
        created = supply_claim.ensure_claim(9201)
        filled = supply_claim.supplement_claim(
            created["claim"]["id"], model="B型", quantity=2, operator="王矿长")
        assert filled["ok"] is True
        assert filled["receipt"]["state"] == supply_claim.CLAIM_PENDING
        approved = supply_claim.approve_claim(
            created["claim"]["id"], actual_model="B型", approver="王矿长")
        assert approved["ok"] is True
        assert approved["receipt"]["approved_model"] == "B型"

    def test_partial_batch_does_not_report_success(self):
        _reload_store()
        add_inspect(9202, asset_id="H-9202")
        add_inspect(9203, equipment="瓦斯抽放泵2BEA-353", asset_id="PUMP-3",
                    result="不合格-轴承异响", spec_verified="未核实")
        batch = supply_claim.create_batch([9202, 9203], models={"9202": "A型"})
        assert batch["success"] is False
        assert batch["partial"] is True
        ok_receipt, pending_receipt = batch["items"]
        assert ok_receipt["success"] is True
        assert pending_receipt["success"] is False
        assert pending_receipt["needs_material"] is True


# ---------------------------------------------------------------------------
# 逐设备回执审批 + 设备端回写 + 谁还能继续办理
# ---------------------------------------------------------------------------

class TestPerDeviceApproval:
    def test_approval_writes_back_to_equipment_todo(self):
        _reload_store()
        inspect = add_inspect(9300, asset_id="H-9300")
        created = supply_claim.ensure_claim(9300, model="A型", batch_id=1)
        supply_claim.approve_claim(
            created["claim"]["id"], actual_model="B型", approver="王矿长")
        refreshed = store.find("equip_inspect", 9300)
        assert refreshed["申领状态"] == supply_claim.CLAIM_APPROVED
        assert refreshed["批次待办"] == supply_claim.CLAIM_APPROVED
        assert refreshed["实际采购型号"] == "B型"
        assert refreshed["申领记录"] == created["claim"]["id"]

    def test_approval_checks_a_or_b_and_returns_next(self):
        _reload_store()
        add_inspect(9301, asset_id="H-9301")
        add_inspect(9302, equipment="瓦斯抽放泵2BEA-353", asset_id="PUMP-4",
                    result="不合格-轴承异响", spec_verified="未核实")
        hoist = supply_claim.ensure_claim(9301, model="A型")
        pump = supply_claim.ensure_claim(9302)
        rejected = supply_claim.approve_claim(
            hoist["claim"]["id"], actual_model="C型")
        assert rejected["ok"] is False and rejected["model_conflict"] is True
        result = supply_claim.approve_claim(
            hoist["claim"]["id"], actual_model="B型", approver="王矿长")
        assert result["ok"] is True
        assert result["approved_model"] == "B型"
        assert result["can_continue"] is True
        assert [item["claim_id"] for item in result["open_claims"]] == [pump["claim"]["id"]]
        assert result["next"]["claim_id"] == pump["claim"]["id"]
        assert result["next"]["next_action"].startswith("补录")

    def test_approval_is_idempotent(self):
        _reload_store()
        add_inspect(9303, asset_id="H-9303")
        created = supply_claim.ensure_claim(9303, model="A型")
        first = supply_claim.approve_claim(created["claim"]["id"], actual_model="B型")
        second = supply_claim.approve_claim(created["claim"]["id"], actual_model="B型")
        assert first["ok"] and second["ok"]
        assert second["already_approved"] is True
        assert len(claims_for(9303)) == 1


# ---------------------------------------------------------------------------
# 断线续做 / 实际进度 / 历史兼容
# ---------------------------------------------------------------------------

class TestResumeAndHistory:
    def test_resume_restores_actual_progress(self):
        _reload_store()
        add_inspect(9400, asset_id="H-9400")
        add_inspect(9401, equipment="瓦斯抽放泵2BEA-353", asset_id="PUMP-5",
                    result="不合格-轴承异响")
        batch = supply_claim.create_batch([9400, 9401], models={"9400": "A型"}, stop_after=1)
        batch_id = batch["batch_id"]
        assert batch["items"][0]["claim_id"]
        assert batch["items"][1]["state"] == "待处理"
        resumed = supply_claim.resume_batch(batch_id, models={"9401": "B型"})
        assert resumed["summary"]["effective"] == 2
        assert resumed["items"][0]["claim_id"] == batch["items"][0]["claim_id"]
        assert len(claims_for(9400)) == 1 and len(claims_for(9401)) == 1

    def test_resume_does_not_recreate_accepted_claims(self):
        _reload_store()
        add_inspect(9402, asset_id="H-9402")
        add_inspect(9403, asset_id="H-9403")
        batch = supply_claim.create_batch([9402, 9403], models={"9402": "A型", "9403": "A型"})
        before = len(store.rows("supply_chain"))
        resumed = supply_claim.resume_batch(batch["batch_id"])
        assert len(store.rows("supply_chain")) == before
        assert resumed["summary"]["effective"] == 2

    def test_paused_batch_then_detail_and_resume_concurrently(self):
        _reload_store()
        add_inspect(9404, asset_id="H-9404")
        add_inspect(9405, equipment="瓦斯抽放泵2BEA-353", asset_id="PUMP-6",
                    result="不合格-轴承异响", spec_verified="未核实")
        batch = supply_claim.create_batch([9404, 9405], models={"9404": "A型"}, stop_after=1)
        assert batch["status"] == "部分完成"
        assert batch["items"][1]["state"] in ("待处理", supply_claim.CLAIM_MATERIAL)
        barrier = threading.Barrier(2)
        results: list = []

        def detail():
            barrier.wait()
            results.append(supply_claim.ensure_claim(9404, model="B型"))

        def resume():
            barrier.wait()
            results.append(supply_claim.resume_batch(batch["batch_id"], models={"9405": "B型"}))

        threads = [threading.Thread(target=detail), threading.Thread(target=resume)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert len(claims_for(9404)) == 1
        assert len(claims_for(9405)) == 1

    def test_legacy_accepted_claim_is_adopted(self):
        _reload_store()
        add_inspect(9406, asset_id="H-9406")
        store.rows("supply_chain").append({
            "id": 4, "status": "待确认", "pending": True, "abnormal": True,
            "物资名称": "提升机JKM-4.5x6 备件及维修材料",
            "规格型号": "A型备件", "申请数量": 1, "紧急程度": "紧急",
            "登记编号": "SUPP-E9406", "mine_id": 1, "负责人": "陈专家",
            "生效版本": "v1", "备注说明": "旧版自动生成",
        })
        result = supply_claim.ensure_claim(9406, model="B型")
        assert result["reused"] is True
        assert result["claim"]["id"] == 4
        assert len(claims_for(9406)) == 1
        # 旧版“检测问题: ...”占位的历史草稿也要能恢复实际进度。
        store.rows("supply_chain").append({
            "id": 5, "status": "草稿", "pending": True, "abnormal": True,
            "物资名称": "瓦斯抽放泵2BEA-353 备件及维修材料",
            "规格型号": "检测问题: 不合格-轴承异响", "申请数量": 1,
            "紧急程度": "紧急", "登记编号": "SUPP-E9407", "mine_id": 1,
        })
        add_inspect(9407, equipment="瓦斯抽放泵2BEA-353", asset_id="PUMP-7",
                    result="不合格-轴承异响")
        old = supply_claim.find_active_claim(9407)
        assert old is not None and old["id"] == 5
        assert supply_claim.derive_claim_status(old) == supply_claim.CLAIM_MATERIAL

    def test_duplicate_legacy_claims_are_merged(self):
        _reload_store()
        add_inspect(9408, asset_id="H-9408")
        for legacy_id, model in ((4, "A型"), (5, "A型")):
            store.rows("supply_chain").append({
                "id": legacy_id, "status": "待确认", "pending": True,
                "物资名称": "提升机JKM-4.5x6 备件及维修材料",
                "规格型号": model, "申请数量": 1, "登记编号": "SUPP-E9408",
                "mine_id": 1,
            })
        result = supply_claim.reconcile_claims()
        assert result["merged"] == 1
        assert len(result["receipts"]) == 1
        assert len([row for row in store.rows("supply_chain")
                    if row.get("source_equip_inspect_id") == 9408
                    and row.get("claim_status") != supply_claim.CLAIM_MERGED]) == 1


# ---------------------------------------------------------------------------
# API 层：批量和回执接口
# ---------------------------------------------------------------------------

class TestClaimApi:
    @pytest.fixture(autouse=True)
    def client(self):
        from fastapi.testclient import TestClient
        import app.main
        _reload_store()
        self.client = TestClient(app.main.app)

    def test_batch_endpoint_returns_per_device_receipts(self):
        add_inspect(9500, asset_id="H-9500")
        add_inspect(9501, equipment="瓦斯抽放泵2BEA-353", asset_id="PUMP-8",
                    result="不合格-轴承异响", spec_verified="未核实")
        response = self.client.post("/api/cross/equip-claim-batches", json={
            "inspect_ids": [9500, 9501],
            "models": {"9500": "A型"},
            "operator": "王矿长",
        })
        data = response.json()
        assert data["success"] is False and data["partial"] is True
        assert {item["inspect_id"] for item in data["receipts"]} == {9500, 9501}
        pump = next(item for item in data["receipts"] if item["inspect_id"] == 9501)
        assert pump["success"] is False and pump["needs_material"] is True

    def test_detail_retry_endpoint_is_idempotent(self):
        add_inspect(9502, asset_id="H-9502")
        first = self.client.post("/api/cross/equip-to-supply/9502", json={"model": "A型"}).json()
        second = self.client.post("/api/cross/equip-to-supply/9502", json={"model": "B型"}).json()
        assert first["claim"]["id"] == second["claim"]["id"]
        assert second["reused"] is True
        assert len(claims_for(9502)) == 1

    def test_claim_lookup_requires_compatible_model(self):
        add_inspect(9503, asset_id="H-9503")
        supply_claim.ensure_claim(9503, model="A型")
        ok = self.client.get("/api/cross/equip-inspect/9503/claim?model=B型").json()
        bad = self.client.get("/api/cross/equip-inspect/9503/claim?model=C型").json()
        assert ok["ok"] is True
        assert bad["ok"] is False

    def test_supplement_and_approve_endpoints(self):
        add_inspect(9504, equipment="瓦斯抽放泵2BEA-353", asset_id="PUMP-9",
                    result="不合格-轴承异响", spec_verified="未核实")
        created = self.client.post("/api/cross/equip-to-supply/9504").json()
        claim_id = created["claim"]["id"]
        blocked = self.client.post(
            f"/api/cross/equip-claims/{claim_id}/approve", json={"model": "A型"}).json()
        assert blocked["ok"] is False and blocked["needs_material"] is True
        filled = self.client.post(
            f"/api/cross/equip-claims/{claim_id}/supplement",
            json={"model": "B型", "quantity": 2}).json()
        assert filled["ok"] is True
        approved = self.client.post(
            f"/api/cross/equip-claims/{claim_id}/approve",
            json={"actual_model": "B型", "approver": "王矿长"}).json()
        assert approved["ok"] is True
        todo = self.client.get("/api/cross/equip-inspect/9504/todos").json()
        assert todo["batch_todo"] == supply_claim.CLAIM_APPROVED
        assert todo["actual_model"] == "B型"

    def test_batch_resume_endpoint(self):
        add_inspect(9505, asset_id="H-9505")
        add_inspect(9506, asset_id="H-9506")
        created = self.client.post("/api/cross/equip-claim-batches", json={
            "inspect_ids": [9505, 9506], "models": {"9505": "A型"}, "stop_after": 1}).json()
        resumed = self.client.post(
            f"/api/cross/equip-claim-batches/{created['batch_id']}/resume",
            json={"models": {"9506": "B型"}}).json()
        assert resumed["summary"]["effective"] == 2
        assert len(claims_for(9505)) == 1 and len(claims_for(9506)) == 1


# ---------------------------------------------------------------------------
# 设备端待办的可见范围与撤回约束
# ---------------------------------------------------------------------------

class TestEquipmentTodoVisibility:
    def test_other_inspect_of_same_asset_sees_todo(self):
        _reload_store()
        first = add_inspect(9600, asset_id="H-9600")
        second = add_inspect(9601, asset_id="H-9600", result="不合格-复查")
        supply_claim.ensure_claim(9600, model="A型")
        refreshed = store.find("equip_inspect", 9601)
        assert refreshed["申领状态"] == supply_claim.CLAIM_PENDING
        assert refreshed["申领记录"] == store.find("equip_inspect", 9600)["申领记录"]
        assert first["id"] != second["id"]

    def test_approved_claim_cannot_be_withdrawn(self):
        _reload_store()
        add_inspect(9602, asset_id="H-9602")
        created = supply_claim.ensure_claim(9602, model="A型")
        supply_claim.approve_claim(created["claim"]["id"], actual_model="A型")
        assert supply_claim.withdraw_claim(created["claim"]["id"]) is None
        refreshed = store.find("equip_inspect", 9602)
        assert refreshed["申领状态"] == supply_claim.CLAIM_APPROVED

    def test_withdrawn_claim_allows_new_claim(self):
        _reload_store()
        add_inspect(9603, asset_id="H-9603")
        created = supply_claim.ensure_claim(9603, model="A型")
        assert supply_claim.withdraw_claim(created["claim"]["id"]) is not None
        again = supply_claim.ensure_claim(9603, model="A型")
        assert again["created"] is True
        assert again["claim"]["id"] != created["claim"]["id"]


# ---------------------------------------------------------------------------
# 型号范围与批次状态
# ---------------------------------------------------------------------------

class TestBatchStatusAndScope:
    def test_unknown_model_outside_declared_scope_is_rejected(self):
        _reload_store()
        add_inspect(9700, asset_id="H-9700")
        supply_claim.ensure_claim(9700, model="A型")
        rejected = supply_claim.ensure_claim(9700, model="C型")
        assert rejected["ok"] is False
        assert rejected["conflict"] is True
        assert len(claims_for(9700)) == 1

    def test_model_scope_not_applied_to_non_hoist_equipment(self):
        _reload_store()
        add_inspect(9701, equipment="液压支架ZY10000/28/62", asset_id="Z-9701",
                    result="不合格-液压缸渗漏")
        result = supply_claim.ensure_claim(9701, model="D型")
        assert result["ok"] is True

    def test_batch_with_failed_item_reports_partial_not_success(self):
        _reload_store()
        add_inspect(9702, asset_id="H-9702")
        add_inspect(9703, asset_id="H-9703")
        batch = supply_claim.create_batch(
            [9702, 9703], models={"9702": "A型", "9703": "C型"})
        assert batch["success"] is False
        assert batch["partial"] is True
        assert batch["status"] == "部分完成"
        assert batch["summary"]["failed"] == 1
        assert 9703 in [item["inspect_id"] for item in batch["next_actions"]]

    def test_all_waiting_for_approval_is_not_partial(self):
        _reload_store()
        add_inspect(9704, asset_id="H-9704")
        add_inspect(9705, asset_id="H-9705")
        batch = supply_claim.create_batch(
            [9704, 9705], models={"9704": "A型", "9705": "B型"})
        assert batch["success"] is False
        assert batch["partial"] is False
        assert batch["status"] == "待审批"
        assert batch["summary"]["effective"] == 2

    def test_supplement_refreshes_batch_item_state(self):
        _reload_store()
        add_inspect(9706, equipment="瓦斯抽放泵2BEA-353", asset_id="PUMP-9706",
                    result="不合格-轴承异响", spec_verified="未核实")
        batch = supply_claim.create_batch([9706])
        claim_id = batch["items"][0]["claim_id"]
        assert batch["items"][0]["state"] == supply_claim.CLAIM_MATERIAL
        supply_claim.supplement_claim(claim_id, model="B型")
        view = supply_claim.get_batch(batch["batch_id"])
        assert view["items"][0]["state"] == supply_claim.CLAIM_PENDING
        assert view["items"][0]["requested_model"] == "B型"


class TestBatchDedupesSameEquipment:
    def test_same_equipment_two_inspections_counts_once(self):
        _reload_store()
        add_inspect(9800, asset_id="H-9800")
        add_inspect(9801, asset_id="H-9800", result="不合格-复查")
        batch = supply_claim.create_batch([9800, 9801], models={"9800": "A型"})
        assert batch["summary"]["total"] == 1
        assert len(batch["items"]) == 1
        assert _claim_count(9800) + _claim_count(9801) == 1


def _claim_count(inspect_id: int) -> int:
    return len(claims_for(inspect_id))
