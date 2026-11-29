"""设备申领领域服务：把“检测不合格 → 物资申请”收敛成一份幂等受理记录。

设计要点
--------
* 受理记录就是 ``supply_chain`` 里的一行物资申请，详情申领和批量申领都
  复用同一行，不再各自复制一份。
* 唯一键是检测事项（``source_equip_inspect_id``）；只有设备确实不同、检测
  记录也不同的两条记录才会分别受理。型号不参与唯一性判断，所以两台不同
  设备即使报相同规格，也会分别审批。
* 所有写入口都走同一把锁，“详情 + 批次”并发提交时只有第一个请求真正
  建单，后者返回同一份受理记录。
* 型号兼容关系必须显式声明（检测记录的“兼容型号”字段，或内置的提升机
  A/B 型规则）。只有已明示兼容的型号才允许回查、复用已有申领。
* 规格未核实的设备先进入“待补料”，不会拿到成功回执，也不能被审批；
  补录材料后才转为“待审批”。
"""
from __future__ import annotations

import re
import threading
import unicodedata
from datetime import datetime
from typing import Any, Iterable

from app.store import store

SUPPLY_MODULE = "supply_chain"
INSPECT_MODULE = "equip_inspect"

# 物资申请（supply_chain）的状态，沿用模块已有的四种状态。
SUPPLY_DRAFT = "草稿"
SUPPLY_PENDING = "待确认"
SUPPLY_CONFIRMED = "已确认"
SUPPLY_WITHDRAWN = "已撤回"

# 申领受理状态，独立于物资申请的页面状态，便于仓管逐台核对。
CLAIM_PENDING = "待审批"
CLAIM_MATERIAL = "待补料"
CLAIM_APPROVED = "已审批"
CLAIM_WITHDRAWN = "已撤回"
CLAIM_MERGED = "已合并"
CLAIM_FAILED = "失败"

ACTIVE_CLAIM_STATES = (CLAIM_PENDING, CLAIM_MATERIAL, CLAIM_APPROVED)
EFFECTIVE_CLAIM_STATES = (CLAIM_PENDING, CLAIM_APPROVED)

# 显式声明的兼容型号组；检测记录里的“兼容型号”字段会在此基础上追加。
DEFAULT_MODEL_COMPATIBILITY: tuple[tuple[str, set[str]], ...] = (
    ("提升机JKM-4.5x6", {"A型", "B型"}),
    ("提升机", {"A型", "B型"}),
)

MODEL_FIELDS = ("规格型号", "型号", "采购型号", "实际采购型号", "model", "spec")
MODEL_PLACEHOLDERS = {
    "", "待核实", "待确认", "待补录", "待检测", "未知", "未填写", "待定",
    "不适用", "无", "none", "null", "unknown", "待核实型号", "待补材料",
}
COMPATIBILITY_FIELDS = (
    "兼容型号", "兼容规格", "可替代型号", "可用型号",
    "compatible_models", "allowed_models",
)
UNVERIFIED_FIELDS = (
    "规格核实", "型号核实", "规格状态", "型号状态", "spec_verified",
)
UNVERIFIED_VALUES = {"未核实", "待核实", "未确认", "待确认", "否", "false", "no", "0", "n"}

_LOCK = threading.RLock()

# 批次是流程状态，不放进 store 的 18 个业务模块表，避免污染模块统计。
_BATCHES: dict[int, dict[str, Any]] = {}
_BATCH_SEQ = 0


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _text(value: Any) -> str:
    return str(value or "").strip()


def _as_int(value: Any) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def canonical_model(value: Any) -> str:
    """把“A 型备件”“a型”“A型”统一成可比较的型号文本。"""
    if isinstance(value, dict):
        for key in MODEL_FIELDS:
            if key in value:
                return canonical_model(value.get(key))
        return ""
    if isinstance(value, (list, tuple, set)):
        return "、".join(part for part in (canonical_model(v) for v in value) if part)
    text = unicodedata.normalize("NFKC", _text(value))
    text = text.replace(" ", "").replace("　", "").upper()
    text = re.sub(r"(备件|配件|零件|材料|采购|购买|规格|型号|SPEC)$", "", text)
    return text.strip("，,、;；/|")


def _model_key(value: Any) -> str:
    """比较用的型号键：允许“A”与“A型”互认。"""
    text = canonical_model(value)
    return text[:-1] if text.endswith("型") else text


def models_equal(left: Any, right: Any) -> bool:
    left_key = _model_key(left)
    right_key = _model_key(right)
    return bool(left_key and right_key and left_key == right_key)


def is_valid_model(value: Any) -> bool:
    text = canonical_model(value)
    return bool(text) and text.casefold() not in {item.casefold() for item in MODEL_PLACEHOLDERS}


def _split_models(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, dict):
        # 兼容 {型号: 数量} 的输入，只取型号本身。
        return [model for model in (canonical_model(key) for key in value) if model]
    if isinstance(value, (list, tuple, set)):
        parts: list[str] = []
        for item in value:
            parts.extend(_split_models(item))
        return dedupe(parts)
    text = unicodedata.normalize("NFKC", _text(value))
    if not text:
        return []
    raw = re.split(r"[,，、;；/|]+", text)
    return dedupe(canonical_model(part) for part in raw if canonical_model(part))


def dedupe(items: Iterable[Any]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        text = _text(item)
        if text and text not in seen:
            seen.add(text)
            result.append(text)
    return result


def _row_value(row: dict[str, Any], keys: Iterable[str]) -> Any:
    for key in keys:
        if key in row and row.get(key) not in (None, ""):
            return row.get(key)
    return None


def _inspect(inspect_id: Any) -> dict[str, Any] | None:
    return store.find(INSPECT_MODULE, int(inspect_id))


def _inspect_equipment(inspect: dict[str, Any]) -> str:
    return _text(_row_value(inspect, ("设备名称", "设备", "equipment_name", "equipment")))


def _inspect_mine_id(inspect: dict[str, Any]) -> Any:
    return inspect.get("mine_id")


def _inspect_asset_id(inspect: dict[str, Any]) -> str:
    return _text(_row_value(inspect, ("设备编号", "固定资产编号", "asset_id", "equipment_code")))


def equipment_key(inspect: dict[str, Any] | None) -> tuple[Any, ...] | None:
    """设备身份：只有固定资产编号才能跨检测记录认定“同一台设备”。

    没有编号时不能凭名称猜同一台设备，否则两台确实不同、同名同规格的设备
    会被错误合并；此时唯一键退化为检测事项本身。
    """
    if not inspect:
        return None
    asset_id = _inspect_asset_id(inspect)
    if asset_id:
        return ("asset", asset_id)
    return None


def _inspect_model(inspect: dict[str, Any]) -> str:
    value = _row_value(inspect, MODEL_FIELDS)
    return canonical_model(value) if is_valid_model(value) else ""


def declared_models(inspect: dict[str, Any]) -> list[str]:
    """检测记录上明示的兼容型号；没有声明就返回空列表。"""
    models: list[str] = []
    for field in COMPATIBILITY_FIELDS:
        if field in inspect:
            models.extend(_split_models(inspect.get(field)))
    own_model = _inspect_model(inspect)
    if own_model:
        models.append(own_model)
    equipment = _inspect_equipment(inspect)
    for pattern, group in DEFAULT_MODEL_COMPATIBILITY:
        if pattern and (pattern in equipment or equipment in pattern):
            models.extend(canonical_model(item) for item in group)
            break
    return dedupe(models)


def models_compatible(left: Any, right: Any, inspect: dict[str, Any] | None = None) -> bool:
    """判断两个型号能否视为同一台设备的可替代申领。"""
    if not is_valid_model(left) or not is_valid_model(right):
        # 型号一方未核实：允许并入同一份受理记录，后续补料再核对。
        return True
    if models_equal(left, right):
        return True
    if inspect is None:
        return False
    allowed = declared_models(inspect)
    left_key = _model_key(left)
    right_key = _model_key(right)
    allowed_keys = {_model_key(item) for item in allowed}
    return left_key in allowed_keys and right_key in allowed_keys


def model_outside_declared(inspect: dict[str, Any], model: Any) -> bool:
    """型号是否超出检测记录明示的兼容范围；没有明示范围时不限制。"""
    if not is_valid_model(model):
        return False
    allowed = declared_models(inspect)
    if not allowed:
        return False
    return _model_key(model) not in {_model_key(item) for item in allowed}


def _inspect_unverified(inspect: dict[str, Any]) -> bool:
    for field in UNVERIFIED_FIELDS:
        value = _text(inspect.get(field)).casefold()
        if value and value in UNVERIFIED_VALUES:
            return True
    result = _text(inspect.get("检测结果"))
    return any(token in result for token in ("规格待核实", "型号待核实", "规格未核实", "型号未核实"))


def _fails_inspection(inspect: dict[str, Any]) -> bool:
    result = _text(inspect.get("检测结果"))
    if not result:
        return True
    if "不合格" in result:
        return True
    return not ("合格" in result)


# ---------------------------------------------------------------------------
# 受理记录识别与兼容历史数据
# ---------------------------------------------------------------------------

def is_claim(row: dict[str, Any] | None) -> bool:
    if not row:
        return False
    if row.get("source_equip_inspect_id") is not None:
        return True
    if row.get("claim_id") is not None or row.get("claim_status"):
        return True
    # 兼容旧版自动生成的单独申领：登记编号形如 SUPP-E{检测记录}。
    return bool(re.fullmatch(r"SUPP-E\d+", _text(row.get("登记编号"))))


def claim_id_of(row: dict[str, Any]) -> int:
    value = _as_int(row.get("claim_id"))
    return value if value is not None else int(row.get("id", 0))


def _model_from_supply_row(row: dict[str, Any]) -> str:
    if is_valid_model(row.get("claim_model")):
        return canonical_model(row.get("claim_model"))
    if is_valid_model(row.get("requested_model")):
        return canonical_model(row.get("requested_model"))
    if is_valid_model(row.get("approved_model")):
        return canonical_model(row.get("approved_model"))
    return _inspect_model_from_row(row)


def _inspect_model_from_row(row: dict[str, Any]) -> str:
    value = row.get("规格型号")
    if not is_valid_model(value):
        return ""
    text = canonical_model(value)
    # 旧版自动生成的申请把“检测问题: ...”写进了规格型号，不是真正型号。
    if text.startswith("检测问题") or text.startswith("检测問題"):
        return ""
    return text


def derive_claim_status(row: dict[str, Any]) -> str:
    explicit = _text(row.get("claim_status"))
    if explicit:
        return explicit
    if row.get("merged_into"):
        return CLAIM_MERGED
    status = _text(row.get("status"))
    if status == SUPPLY_CONFIRMED:
        return CLAIM_APPROVED
    if status == SUPPLY_WITHDRAWN:
        return CLAIM_WITHDRAWN
    if row.get("material_required"):
        return CLAIM_MATERIAL
    if status == SUPPLY_PENDING:
        return CLAIM_PENDING
    # 历史单独申领：草稿状态视为待补料，等仓管补录后再审批。
    return CLAIM_MATERIAL if not _model_from_supply_row(row) else CLAIM_PENDING


def _adopt_history(row: dict[str, Any]) -> dict[str, Any]:
    """把历史上已经受理的单独申领纳入统一受理记录，不另建一条。"""
    row.setdefault("claim_id", int(row.get("id", 0)))
    if row.get("source_equip_inspect_id") is None:
        # 旧版自动生成的申请用“SUPP-E{检测记录}”登记，据此回查检测事项。
        match = re.fullmatch(r"SUPP-E(\d+)", _text(row.get("登记编号")))
        if match:
            row["source_equip_inspect_id"] = int(match.group(1))
    row.setdefault("claim_status", derive_claim_status(row))
    model = _model_from_supply_row(row)
    if model:
        row.setdefault("claim_model", model)
        row.setdefault("requested_model", model)
    row.setdefault("receipt_no", f"RC-{int(row.get('id', 0)):04d}")
    row.setdefault("material_required", derive_claim_status(row) == CLAIM_MATERIAL)
    row.setdefault("created_at", _now())
    row.setdefault("updated_at", row.get("created_at"))
    row.setdefault("history", [{"at": _now(), "action": "adopt_history"}])
    return row


def _all_claims() -> list[dict[str, Any]]:
    return [_adopt_history(row) for row in store.rows(SUPPLY_MODULE) if is_claim(row)]


def _canonical_claims() -> list[dict[str, Any]]:
    """每个检测事项只返回一份有效申领；重复办理合并到最早一条有效记录。"""
    rows = sorted(_all_claims(), key=lambda item: int(item.get("id", 0)))
    by_inspect: dict[int, dict[str, Any]] = {}
    for row in rows:
        inspect_id = _as_int(row.get("source_equip_inspect_id"))
        if inspect_id is None:
            continue
        by_inspect.setdefault(inspect_id, row)

    result: list[dict[str, Any]] = []
    canonical_by_inspect: dict[int, dict[str, Any]] = {}
    for inspect_id, first in by_inspect.items():
        actives = [
            row for row in rows
            if _as_int(row.get("source_equip_inspect_id")) == inspect_id
            and derive_claim_status(row) in ACTIVE_CLAIM_STATES
        ]
        canonical = actives[0] if actives else first
        canonical_by_inspect[inspect_id] = canonical
        for row in rows:
            if row is canonical:
                continue
            if _as_int(row.get("source_equip_inspect_id")) != inspect_id:
                continue
            if derive_claim_status(row) not in ACTIVE_CLAIM_STATES:
                continue
            row["claim_status"] = CLAIM_MERGED
            row["merged_into"] = claim_id_of(canonical)
            row["status"] = SUPPLY_WITHDRAWN
            row["pending"] = False
            row["updated_at"] = _now()
            row.setdefault("history", []).append(
                {"at": _now(), "action": "merged", "into": claim_id_of(canonical)}
            )
    for row in rows:
        inspect_id = _as_int(row.get("source_equip_inspect_id"))
        if inspect_id is None:
            result.append(row)
        elif canonical_by_inspect.get(inspect_id) is row:
            result.append(row)
    return result


def _active_claims_for(inspect_id: int) -> list[dict[str, Any]]:
    claims = []
    for row in _all_claims():
        if _as_int(row.get("source_equip_inspect_id")) != int(inspect_id):
            continue
        _adopt_history(row)
        if derive_claim_status(row) in ACTIVE_CLAIM_STATES:
            claims.append(row)
    claims.sort(key=lambda row: int(row.get("id", 0)))
    return claims


def _canonical_active_claim(inspect_id: int) -> dict[str, Any] | None:
    """同一检测事项只保留一份有效申领；历史重复记录合并到最早一条。"""
    claims = _active_claims_for(inspect_id)
    if not claims:
        return None
    canonical = claims[0]
    for duplicate in claims[1:]:
        duplicate["claim_status"] = CLAIM_MERGED
        duplicate["merged_into"] = int(canonical.get("id", 0))
        duplicate["status"] = SUPPLY_WITHDRAWN
        duplicate["pending"] = False
        duplicate["updated_at"] = _now()
        duplicate.setdefault("history", []).append(
            {"at": _now(), "action": "merged", "into": int(canonical.get("id", 0))}
        )
    return canonical


def _claim_equipment_key(row: dict[str, Any]) -> tuple[Any, ...] | None:
    inspect_id = _as_int(row.get("source_equip_inspect_id"))
    return equipment_key(_inspect(inspect_id)) if inspect_id is not None else None


def _active_claim_for_equipment(
    inspect: dict[str, Any],
    *,
    exclude_inspect_id: int | None = None,
) -> dict[str, Any] | None:
    """同一台设备只允许一份有效申领，跨检测记录也会命中。"""
    key = equipment_key(inspect)
    if key is None:
        return None
    for row in sorted(_all_claims(), key=lambda item: int(item.get("id", 0))):
        if _as_int(row.get("source_equip_inspect_id")) == exclude_inspect_id:
            continue
        if _claim_equipment_key(row) != key:
            continue
        _adopt_history(row)
        if derive_claim_status(row) in ACTIVE_CLAIM_STATES:
            return row
    return None


def find_active_claim(inspect_id: int, model: Any = None) -> dict[str, Any] | None:
    """回查指定检测事项的受理记录；型号不相容时不返回。"""
    with _LOCK:
        claim = _canonical_active_claim(inspect_id)
        if claim is None:
            inspect = _inspect(inspect_id)
            claim = _active_claim_for_equipment(inspect, exclude_inspect_id=int(inspect_id)) if inspect else None
        if claim is None:
            return None
        inspect = _inspect(inspect_id)
        if model and inspect is not None:
            existing = _model_from_supply_row(claim)
            if not models_compatible(existing, model, inspect):
                return None
        return claim


def _claim_by_id(claim_id: Any) -> dict[str, Any] | None:
    value = _as_int(claim_id)
    if value is None:
        return None
    row = store.find(SUPPLY_MODULE, value)
    if row is None:
        # claim_id 与物资申请 id 相同；再按 claim_id 字段兜底。
        for candidate in _all_claims():
            if claim_id_of(candidate) == value:
                row = candidate
                break
    return _adopt_history(row) if is_claim(row) else None


# ---------------------------------------------------------------------------
# 回执与设备端待办
# ---------------------------------------------------------------------------

def _next_supply_id() -> int:
    return max((int(row.get("id", 0)) for row in store.rows(SUPPLY_MODULE)), default=0) + 1


def _receipt_no(claim_id: Any) -> str:
    return f"RC-{int(claim_id or 0):04d}"


def _claim_model_of(row: dict[str, Any]) -> str:
    return _model_from_supply_row(row)


def _approved_model_of(row: dict[str, Any]) -> str:
    for key in ("approved_model", "actual_model", "实际采购型号", "采购型号"):
        value = row.get(key)
        if is_valid_model(value):
            return canonical_model(value)
    return ""


def claim_receipt(
    row: dict[str, Any],
    *,
    reused: bool = False,
    message: str = "",
    requested_inspect_id: Any = None,
) -> dict[str, Any]:
    """逐设备回执：仓管按这张回执审批，不按整批的成功提示审批。"""
    inspect_id = _as_int(row.get("source_equip_inspect_id"))
    inspect = _inspect(inspect_id) if inspect_id is not None else None
    state = derive_claim_status(row)
    effective = state in EFFECTIVE_CLAIM_STATES
    needs_material = state == CLAIM_MATERIAL
    approved_model = _approved_model_of(row)
    claim_model = _claim_model_of(row)
    compatible = declared_models(inspect) if inspect else []
    claimed_inspect = _as_int(row.get("source_equip_inspect_id"))
    receipt = {
        "ok": effective,
        "success": effective,
        "effective": effective,
        "reused": reused,
        "claim_id": claim_id_of(row),
        "receipt_no": _text(row.get("receipt_no")) or _receipt_no(row.get("id")),
        "inspect_id": claimed_inspect,
        "requested_inspect_id": _as_int(requested_inspect_id) if requested_inspect_id is not None else claimed_inspect,
        "equipment": _inspect_equipment(inspect) if inspect else _text(row.get("物资名称")),
        "equipment_asset_id": _inspect_asset_id(inspect) if inspect else "",
        "state": state,
        "claim_status": state,
        "supply_status": _text(row.get("status")),
        "requested_model": claim_model,
        "claim_model": claim_model,
        "approved_model": approved_model,
        "actual_model": approved_model,
        "compatible_models": compatible,
        "needs_material": needs_material,
        "can_supplement": needs_material or (state == CLAIM_PENDING and not claim_model),
        "can_approve": state == CLAIM_PENDING and bool(claim_model),
        "quantity": row.get("申请数量", 1),
        "batch_id": row.get("batch_id"),
        "message": message or _receipt_message(state, claim_model),
    }
    if needs_material:
        receipt["next_action"] = "补录规格型号与申请数量"
    elif state == CLAIM_PENDING:
        receipt["next_action"] = "核对实际采购型号后审批"
    elif state == CLAIM_APPROVED:
        receipt["next_action"] = "已完成"
    else:
        receipt["next_action"] = "重新申领"
    return receipt


def _receipt_message(state: str, model: str) -> str:
    if state == CLAIM_MATERIAL:
        return "规格型号未核实，待补录材料后再审批"
    if state == CLAIM_PENDING:
        return f"已受理{('（' + model + '）') if model else ''}，待审批"
    if state == CLAIM_APPROVED:
        return "已审批"
    if state == CLAIM_MERGED:
        return "已合并到同一检测事项的有效申领"
    if state == CLAIM_WITHDRAWN:
        return "申领已撤回"
    return ""


def _writeback_equipment(row: dict[str, Any], *, batch_id: Any = None) -> None:
    """把受理状态回写到设备端，形成设备侧的批次待办。

    同一台设备的其它检测记录也能看到这条待办，避免第二个仓管从另一条
    检测记录再开一份申领。
    """
    inspect_id = _as_int(row.get("source_equip_inspect_id"))
    inspect = _inspect(inspect_id) if inspect_id is not None else None
    if inspect is None:
        return
    state = derive_claim_status(row)
    key = equipment_key(inspect)
    targets = [inspect]
    if key is not None:
        targets = [
            candidate for candidate in store.rows(INSPECT_MODULE)
            if equipment_key(candidate) == key
        ] or [inspect]
    for target in targets:
        target["申领状态"] = state
        target["申领记录"] = claim_id_of(row)
        target["申领回执"] = _text(row.get("receipt_no")) or _receipt_no(row.get("id"))
        target["批次待办"] = state
        if batch_id is not None:
            target["申领批次"] = batch_id
        elif row.get("batch_id") is not None:
            target["申领批次"] = row.get("batch_id")
        if state == CLAIM_APPROVED:
            target["实际采购型号"] = _approved_model_of(row)
        target["申领更新时间"] = _now()


def _append_history(row: dict[str, Any], action: str, **extra: Any) -> None:
    row.setdefault("history", []).append({"at": _now(), "action": action, **extra})


def _request_model_from(inspect: dict[str, Any], model: Any) -> str:
    if is_valid_model(model):
        return canonical_model(model)
    return _inspect_model(inspect)


def _material_note(inspect: dict[str, Any]) -> str:
    if _inspect_unverified(inspect):
        return "检测记录标注规格未核实，需补录材料"
    return "未提供规格型号，需补录材料"


# ---------------------------------------------------------------------------
# 申领受理（详情与批次共用）
# ---------------------------------------------------------------------------

def ensure_claim(
    inspect_id: Any,
    *,
    model: Any = None,
    operator: str = "",
    batch_id: Any = None,
    source: str = "detail",
    quantity: Any = None,
    remark: str = "",
    approve_model: Any = None,
) -> dict[str, Any]:
    """获取或创建检测事项的受理记录。

    返回结构同时兼容旧调用（``supply``）和新调用（``claim`` / ``receipt``）。
    """
    with _LOCK:
        inspect_id_int = _as_int(inspect_id)
        if inspect_id_int is None:
            return _failure("检测记录编号无效", inspect_id=inspect_id)
        inspect = _inspect(inspect_id_int)
        if inspect is None:
            return _failure(f"检测记录 {inspect_id_int} 不存在", inspect_id=inspect_id_int)
        if _text(inspect.get("status")) != SUPPLY_CONFIRMED:
            return _failure("检测记录未确认", inspect_id=inspect_id_int, inspect=inspect)
        if not _fails_inspection(inspect):
            return _failure("设备检测合格，无需补充物资", inspect_id=inspect_id_int, inspect=inspect)

        requested = _request_model_from(inspect, model)
        if requested and model_outside_declared(inspect, requested):
            existing_claim = _canonical_active_claim(inspect_id_int) or _active_claim_for_equipment(
                inspect, exclude_inspect_id=inspect_id_int)
            failure = _failure(
                f"型号 {requested} 不在该设备的明示兼容范围："
                f"{'、'.join(declared_models(inspect))}",
                inspect_id=inspect_id_int,
                inspect=inspect,
            )
            failure["conflict"] = existing_claim is not None
            if existing_claim is not None:
                failure["claim"] = existing_claim
                failure["supply"] = existing_claim
                failure["reused"] = True
                failure["receipt"] = claim_receipt(existing_claim, message="型号不在明示兼容范围")
            return failure
        existing = _canonical_active_claim(inspect_id_int)
        if existing is None:
            existing = _active_claim_for_equipment(inspect, exclude_inspect_id=inspect_id_int)

        if existing is not None:
            existing_model = _claim_model_of(existing)
            if requested and existing_model and not models_compatible(existing_model, requested, inspect):
                receipt = claim_receipt(existing, message="该设备已有有效申领，且型号不兼容")
                return {
                    "ok": False,
                    "created": False,
                    "reused": True,
                    "conflict": True,
                    "message": (
                        f"检测事项 {inspect_id_int} 所属设备已有有效申领 {claim_id_of(existing)}"
                        f"（{existing_model}），与本次型号 {requested} 不兼容；"
                        "当班审批只允许一份有效申领"
                    ),
                    "inspect_id": inspect_id_int,
                    "claim": existing,
                    "supply": existing,
                    "receipt": receipt,
                }

            changed = False
            if requested and not is_valid_model(existing_model):
                # 先前是待补料，详情或批次这次带了型号：补进同一份受理记录。
                _fill_claim_model(existing, requested, operator=operator, note="详情/批次补录型号")
                changed = True
            elif requested and existing_model and not models_equal(requested, existing_model):
                # 兼容的另一种型号：只做回查记录，不另计一件。
                alternatives = dedupe([*(existing.get("compatible_requests") or []), requested])
                existing["compatible_requests"] = alternatives
                existing["last_requested_model"] = requested
                changed = True

            if batch_id is not None and existing.get("batch_id") is None:
                existing["batch_id"] = batch_id
                changed = True
            if operator and not existing.get("claim_operator"):
                existing["claim_operator"] = operator
                changed = True
            if changed:
                existing["updated_at"] = _now()
                _append_history(
                    existing, "reuse",
                    source=source, requested_model=requested, batch_id=batch_id,
                    inspect_id=inspect_id_int,
                )
            _writeback_equipment(existing, batch_id=batch_id)
            receipt = claim_receipt(
                existing, reused=True, message="复用已有有效申领",
                requested_inspect_id=inspect_id_int,
            )
            return {
                "ok": True,
                "created": False,
                "reused": True,
                "conflict": False,
                "message": f"已存在有效申领 {claim_id_of(existing)}，本次复用同一份受理记录",
                "inspect_id": inspect_id_int,
                "claim": existing,
                "supply": existing,
                "receipt": receipt,
                "inspect": inspect,
            }

        # 新建受理记录。
        new_id = _next_supply_id()
        material_required = not bool(requested)
        status = SUPPLY_DRAFT if material_required else SUPPLY_PENDING
        claim_status = CLAIM_MATERIAL if material_required else CLAIM_PENDING
        equipment = _inspect_equipment(inspect) or f"设备{inspect_id_int}"
        requested_quantity = _as_int(quantity)
        if requested_quantity is None or requested_quantity < 1:
            requested_quantity = 1
        note = _text(inspect.get("备注说明"))
        row: dict[str, Any] = {
            "id": new_id,
            "status": status,
            "pending": True,
            "abnormal": bool(inspect.get("abnormal")),
            "物资名称": f"{equipment} 备件及维修材料",
            "规格型号": requested or "待核实",
            "申请数量": requested_quantity,
            "紧急程度": "紧急" if inspect.get("abnormal") else "普通",
            "登记编号": f"SUPP-E{inspect_id_int}",
            "mine_id": _inspect_mine_id(inspect),
            "负责人": inspect.get("负责人", "矿长"),
            "生效版本": "v1",
            "备注说明": f"由设备检测记录 {inspect_id_int} 自动生成" + (f"；{note}" if note else ""),
            "source_equip_inspect_id": inspect_id_int,
            "claim_id": new_id,
            "claim_status": claim_status,
            "claim_model": requested,
            "requested_model": requested,
            "material_required": material_required,
            "material_note": _material_note(inspect) if material_required else "",
            "receipt_no": _receipt_no(new_id),
            "claim_operator": operator,
            "claim_source": source,
            "batch_id": batch_id,
            "compatible_models": declared_models(inspect),
            "compatible_requests": [],
            "created_at": _now(),
            "updated_at": _now(),
            "history": [{"at": _now(), "action": "created", "source": source, "operator": operator}],
        }
        if remark:
            row["备注说明"] += f"；{remark}"
        store.rows(SUPPLY_MODULE).append(row)
        _writeback_equipment(row, batch_id=batch_id)

        receipt = claim_receipt(row, reused=False, message=(
            "已自动生成物资申请，规格未核实，待补录材料"
            if material_required
            else "已自动生成物资申请，待审批"
        ))
        result = {
            "ok": True,
            "created": True,
            "reused": False,
            "conflict": False,
            "message": f"已自动生成物资申请 {new_id}" + (
                "（待补料，规格型号未核实）" if material_required else "，已受理待审批"
            ),
            "inspect_id": inspect_id_int,
            "claim": row,
            "supply": row,
            "receipt": receipt,
            "inspect": inspect,
        }
        if approve_model is not None:
            approved = approve_claim(new_id, actual_model=approve_model, approver=operator)
            if approved.get("ok"):
                result["claim"] = approved.get("claim", row)
                result["supply"] = result["claim"]
                result["receipt"] = approved.get("receipt", receipt)
                result["approval"] = approved
        return result


def _failure(message: str, **extra: Any) -> dict[str, Any]:
    return {
        "ok": False,
        "created": False,
        "reused": False,
        "conflict": False,
        "message": message,
        "claim": None,
        "supply": None,
        "receipt": None,
        **extra,
    }


def _fill_claim_model(row: dict[str, Any], model: str, *, operator: str = "", note: str = "") -> None:
    row["claim_model"] = canonical_model(model)
    row["requested_model"] = canonical_model(model)
    row["规格型号"] = canonical_model(model)
    row["material_required"] = False
    row["material_note"] = ""
    row["claim_status"] = CLAIM_PENDING
    row["status"] = SUPPLY_PENDING
    row["pending"] = True
    row["updated_at"] = _now()
    if operator:
        row.setdefault("material_operator", operator)
    _append_history(row, "model_filled", model=canonical_model(model), note=note)


# ---------------------------------------------------------------------------
# 批次
# ---------------------------------------------------------------------------

def _normalise_batch_request(
    inspect_ids: Any = None,
    items: Any = None,
    models: Any = None,
) -> tuple[list[int], dict[int, Any]]:
    """兼容 inspect_ids / items / models 几种入参形态。"""
    ordered: list[int] = []
    overrides: dict[int, Any] = {}

    def add(raw: Any, model: Any = None) -> None:
        if isinstance(raw, dict):
            ident = _as_int(
                raw.get("inspect_id")
                or raw.get("inspectId")
                or raw.get("检测记录")
                or raw.get("id")
            )
            item_model = _row_value(raw, MODEL_FIELDS + ("model_name",))
            if ident is not None:
                if ident not in ordered:
                    ordered.append(ident)
                if is_valid_model(item_model):
                    overrides[ident] = canonical_model(item_model)
                elif model is not None:
                    overrides[ident] = model
            return
        ident = _as_int(raw)
        if ident is not None:
            if ident not in ordered:
                ordered.append(ident)
            if model is not None:
                overrides[ident] = model

    if isinstance(items, (list, tuple)):
        for item in items:
            add(item)
    if isinstance(inspect_ids, (list, tuple, set)):
        for item in inspect_ids:
            add(item)
    elif inspect_ids not in (None, ""):
        for part in re.split(r"[,，、;；\s]+", _text(inspect_ids)):
            add(part)

    if isinstance(models, dict):
        for key, value in models.items():
            ident = _as_int(key)
            if ident is not None and is_valid_model(value):
                overrides[ident] = canonical_model(value)
    elif isinstance(models, (list, tuple)):
        for index, value in enumerate(models):
            if index < len(ordered) and is_valid_model(value):
                overrides[ordered[index]] = canonical_model(value)
    elif models is not None and len(ordered) == 1 and is_valid_model(models):
        overrides[ordered[0]] = canonical_model(models)

    return ordered, overrides


def _collapse_same_equipment(ordered: list[int]) -> list[int]:
    """同一台设备的多条检测记录在批次里只算一台，避免按检测条数重复计数。"""
    seen: set[tuple[Any, ...]] = set()
    result: list[int] = []
    for inspect_id in ordered:
        inspect = _inspect(inspect_id)
        key = equipment_key(inspect) if inspect else None
        if key is not None:
            if key in seen:
                continue
            seen.add(key)
        result.append(inspect_id)
    return result


def _batch_summary(batch: dict[str, Any]) -> dict[str, Any]:
    receipts = [_item_receipt(item) for item in batch.get("items", [])]
    states = [item.get("state") for item in receipts]
    effective = sum(1 for item in receipts if item.get("effective"))
    pending_materials = sum(1 for item in receipts if item.get("needs_material"))
    failed = sum(1 for item in receipts if item.get("state") == CLAIM_FAILED)
    approved = sum(1 for item in receipts if item.get("state") == CLAIM_APPROVED)
    return {
        "total": len(receipts),
        "effective": effective,
        "approved": approved,
        "pending_materials": pending_materials,
        "failed": failed,
        "waiting": len(receipts) - effective - failed,
    }


def _batch_status(batch: dict[str, Any]) -> str:
    summary = _batch_summary(batch)
    if summary["total"] == 0:
        return "空批次"
    if summary["approved"] == summary["total"]:
        return "已完成"
    if summary["pending_materials"]:
        return "待补料" if not summary["effective"] else "部分完成"
    if summary["failed"] == summary["total"]:
        return "失败"
    if summary["failed"]:
        return "部分完成"
    if summary["effective"] == summary["total"]:
        return "待审批"
    if summary["effective"] > 0:
        return "部分完成"
    return "处理中"


def _item_receipt(item: dict[str, Any]) -> dict[str, Any]:
    claim = _claim_by_id(item.get("claim_id")) if item.get("claim_id") is not None else None
    if claim is None:
        inspect_id = item.get("inspect_id")
        claim = find_active_claim(inspect_id) if inspect_id is not None else None
    if claim is not None:
        receipt = claim_receipt(claim, reused=bool(item.get("reused")))
        receipt["inspect_id"] = _as_int(item.get("inspect_id"))
        receipt["requested_inspect_id"] = _as_int(item.get("inspect_id"))
        receipt["claimed_inspect_id"] = _as_int(claim.get("source_equip_inspect_id"))
        receipt["batch_item_state"] = receipt.get("state")
        receipt["message"] = item.get("message") or receipt.get("message")
        return receipt
    return {
        "ok": False,
        "success": False,
        "effective": False,
        "reused": bool(item.get("reused")),
        "claim_id": None,
        "receipt_no": "",
        "inspect_id": item.get("inspect_id"),
        "equipment": item.get("equipment", ""),
        "state": item.get("state") or "待处理",
        "claim_status": item.get("state") or "待处理",
        "supply_status": "",
        "requested_model": item.get("requested_model", ""),
        "approved_model": "",
        "compatible_models": [],
        "needs_material": False,
        "can_supplement": False,
        "can_approve": False,
        "quantity": None,
        "batch_id": item.get("batch_id"),
        "message": item.get("message", ""),
        "next_action": item.get("next_action", "重试本设备"),
    }


def _batch_view(batch: dict[str, Any], *, message: str = "") -> dict[str, Any]:
    receipts = [_item_receipt(item) for item in batch.get("items", [])]
    summary = _batch_summary(batch)
    status = _batch_status(batch)
    complete = bool(summary["total"]) and summary["approved"] == summary["total"]
    # 部分成功只表示“有设备没拿到有效回执”（失败或待补料），不等于尚未审批。
    partial = (
        bool(summary["total"])
        and summary["effective"] > 0
        and summary["effective"] < summary["total"]
    ) or (summary["failed"] > 0 and summary["effective"] > 0)
    if not message:
        if complete:
            message = "批次全部设备已审批完成"
        elif summary["pending_materials"]:
            message = "批次已受理，仍有设备待补录材料，未给出成功回执"
        elif summary["failed"]:
            message = "批次部分设备处理失败，可续做重试"
        else:
            message = "批次已受理，待逐设备审批"
    next_actions = [
        {
            "claim_id": item.get("claim_id"),
            "inspect_id": item.get("inspect_id"),
            "equipment": item.get("equipment"),
            "state": item.get("state"),
            "next_action": item.get("next_action"),
            "operator": (item.get("operator") or ""),
        }
        for item in receipts
        if item.get("state") != CLAIM_APPROVED
    ]
    return {
        "ok": summary["failed"] == 0,
        "success": complete,
        "complete": complete,
        "partial": partial,
        "message": message,
        "batch_id": batch.get("id"),
        "status": status,
        "operator": batch.get("operator", ""),
        "created_at": batch.get("created_at"),
        "updated_at": batch.get("updated_at"),
        "items": receipts,
        "receipts": receipts,
        "summary": summary,
        "next_actions": next_actions,
        "remaining": [item for item in receipts if item.get("state") != CLAIM_APPROVED],
    }


def create_batch(
    inspect_ids: Any = None,
    *,
    items: Any = None,
    models: Any = None,
    operator: str = "",
    source: str = "batch",
    remark: str = "",
    stop_after: Any = None,
    pause_on_material: bool = False,
) -> dict[str, Any]:
    """多选设备后逐台办理；每台单独受理、单独回执，单台失败不影响其他设备。

    ``stop_after`` / ``pause_on_material`` 用来在等待补料或客户端断线时保留
    已办进度，之后可通过 ``resume_batch`` 按实际受理记录继续。
    """
    global _BATCH_SEQ
    ordered, overrides = _normalise_batch_request(inspect_ids, items, models)
    ordered = _collapse_same_equipment(ordered)
    if not ordered:
        return {
            "ok": False, "success": False, "complete": False, "partial": False,
            "message": "未选择设备", "batch_id": None, "status": "空批次",
            "items": [], "receipts": [], "summary": _batch_summary({"items": []}),
            "next_actions": [], "remaining": [],
        }
    with _LOCK:
        _BATCH_SEQ += 1
        batch_id = _BATCH_SEQ
        batch: dict[str, Any] = {
            "id": batch_id,
            "operator": operator,
            "source": source,
            "remark": remark,
            "created_at": _now(),
            "updated_at": _now(),
            "items": [],
        }
        _BATCHES[batch_id] = batch
        for inspect_id in ordered:
            inspect = _inspect(inspect_id)
            batch["items"].append({
                "inspect_id": inspect_id,
                "claim_id": None,
                "state": "待处理",
                "equipment": _inspect_equipment(inspect) if inspect else "",
                "requested_model": overrides.get(inspect_id, ""),
                "operator": operator,
                "reused": False,
                "message": "",
                "batch_id": batch_id,
            })
        _BATCHES[batch_id]["updated_at"] = _now()

    # 逐台办理时每处理一台就落一次进度，客户端断线后可按批次号续做。
    _process_batch(
        batch, overrides, operator=operator, source=source,
        stop_after=_as_int(stop_after), pause_on_material=pause_on_material,
    )
    with _LOCK:
        batch["updated_at"] = _now()
        view = _batch_view(batch)
    return view


def _process_batch(
    batch: dict[str, Any],
    overrides: dict[int, Any],
    *,
    operator: str = "",
    source: str = "batch",
    only_unfinished: bool = True,
    stop_after: int | None = None,
    pause_on_material: bool = False,
) -> None:
    processed = 0
    for item in batch.get("items", []):
        with _LOCK:
            current = _item_receipt(item)
            override = overrides.get(int(item.get("inspect_id")), None)
            if only_unfinished and current.get("state") == CLAIM_APPROVED:
                continue
            processable = current.get("state") in ("待处理", CLAIM_FAILED)
            # 等待补料的设备只有在本次带了已核实型号时才继续办理。
            if current.get("state") == CLAIM_MATERIAL and is_valid_model(override):
                processable = True
            if not processable:
                continue
            item["operator"] = operator or item.get("operator", "")
            if is_valid_model(override):
                item["requested_model"] = canonical_model(override)
        if stop_after is not None and processed >= max(stop_after, 0):
            with _LOCK:
                item["message"] = item.get("message") or "等待续做"
            break
        try:
            result = ensure_claim(
                item.get("inspect_id"),
                model=overrides.get(int(item.get("inspect_id")), None),
                operator=operator,
                batch_id=batch.get("id"),
                source=source,
            )
        except Exception as exc:  # 单台异常只影响这一台，批次进度保留。
            with _LOCK:
                item["state"] = CLAIM_FAILED
                item["message"] = f"处理失败：{exc}"
                item["ok"] = False
                item["batch_id"] = batch.get("id")
                batch["updated_at"] = _now()
            processed += 1
            continue
        with _LOCK:
            receipt = result.get("receipt") or {}
            claim = result.get("claim")
            item["claim_id"] = claim_id_of(claim) if claim else receipt.get("claim_id")
            item["state"] = receipt.get("state") or (CLAIM_FAILED if not result.get("ok") else "待处理")
            item["equipment"] = receipt.get("equipment") or item.get("equipment", "")
            item["requested_model"] = receipt.get("requested_model") or item.get("requested_model", "")
            item["reused"] = bool(result.get("reused"))
            item["ok"] = bool(result.get("ok"))
            item["effective"] = bool(receipt.get("effective"))
            item["needs_material"] = bool(receipt.get("needs_material"))
            item["message"] = result.get("message", "")
            item["next_action"] = receipt.get("next_action", "")
            item["batch_id"] = batch.get("id")
            if claim is not None and claim.get("batch_id") is None:
                claim["batch_id"] = batch.get("id")
            batch["updated_at"] = _now()
            processed += 1
            if pause_on_material and item.get("needs_material"):
                break


def get_batch(batch_id: Any) -> dict[str, Any] | None:
    ident = _as_int(batch_id)
    if ident is None:
        return None
    with _LOCK:
        batch = _BATCHES.get(ident)
        if batch is None:
            return None
        return _batch_view(batch)


def list_batches() -> list[dict[str, Any]]:
    with _LOCK:
        return [_batch_view(batch) for _, batch in sorted(_BATCHES.items())]


def resume_batch(
    batch_id: Any,
    *,
    models: Any = None,
    inspect_ids: Any = None,
    items: Any = None,
    operator: str = "",
) -> dict[str, Any] | None:
    """断线续做：按实际受理记录恢复进度，已受理的设备不会再次建单。"""
    ident = _as_int(batch_id)
    if ident is None:
        return None
    with _LOCK:
        batch = _BATCHES.get(ident)
        if batch is None:
            return None
        ordered, overrides = _normalise_batch_request(inspect_ids, items, models)
        if ordered:
            existing_ids = [int(item.get("inspect_id")) for item in batch.get("items", [])]
            for inspect_id in ordered:
                if inspect_id not in existing_ids:
                    inspect = _inspect(inspect_id)
                    batch["items"].append({
                        "inspect_id": inspect_id,
                        "claim_id": None,
                        "state": "待处理",
                        "equipment": _inspect_equipment(inspect) if inspect else "",
                        "requested_model": overrides.get(inspect_id, ""),
                        "operator": operator,
                        "reused": False,
                        "message": "",
                        "batch_id": batch.get("id"),
                    })
        if operator:
            batch["operator"] = operator
        batch["updated_at"] = _now()
    _process_batch(batch, overrides, operator=operator, source="batch_resume", only_unfinished=True)
    with _LOCK:
        batch["updated_at"] = _now()
        return _batch_view(batch, message="已按实际受理进度续做批次")


# ---------------------------------------------------------------------------
# 补料与审批
# ---------------------------------------------------------------------------

def supplement_claim(
    claim_id: Any,
    *,
    model: Any = None,
    quantity: Any = None,
    operator: str = "",
    note: str = "",
    material_note: str = "",
) -> dict[str, Any]:
    """规格未核实的设备单独补材料；补录后仍要逐设备审批。"""
    with _LOCK:
        row = _claim_by_id(claim_id)
        if row is None:
            return {"ok": False, "message": f"申领 {claim_id} 不存在", "claim": None, "receipt": None}
        state = derive_claim_status(row)
        if state == CLAIM_APPROVED:
            receipt = claim_receipt(row, message="已审批，无需补料")
            return {"ok": False, "message": "该申领已审批，不能重复补料", "claim": row, "receipt": receipt}
        if state in (CLAIM_WITHDRAWN, CLAIM_MERGED):
            return {"ok": False, "message": "该申领已失效，不能补料", "claim": row, "receipt": claim_receipt(row)}
        if not is_valid_model(model):
            return {
                "ok": False,
                "message": "补料必须填写已核实的规格型号",
                "claim": row,
                "receipt": claim_receipt(row, message="待补录规格型号"),
            }
        requested = canonical_model(model)
        inspect = _inspect(row.get("source_equip_inspect_id"))
        existing = _claim_model_of(row)
        if inspect is not None:
            if existing and not models_compatible(existing, requested, inspect):
                return {
                    "ok": False,
                    "message": f"补录型号 {requested} 与已受理型号 {existing} 不兼容",
                    "claim": row,
                    "receipt": claim_receipt(row),
                }
            allowed = declared_models(inspect)
            if allowed and _model_key(requested) not in {_model_key(item) for item in allowed}:
                return {
                    "ok": False,
                    "message": f"补录型号 {requested} 不在明示兼容范围：{'、'.join(allowed)}",
                    "claim": row,
                    "receipt": claim_receipt(row),
                }
        _fill_claim_model(row, requested, operator=operator, note=note or "补录材料")
        if quantity is not None:
            quantity_int = _as_int(quantity)
            if quantity_int is not None and quantity_int > 0:
                row["申请数量"] = quantity_int
        if material_note:
            row["material_note"] = material_note
        row["material_supplied_at"] = _now()
        row["material_operator"] = operator
        if note:
            row["备注说明"] = f"{_text(row.get('备注说明'))}；补料：{note}".strip("；")
        _writeback_equipment(row)
        _sync_batch_item(row)
        receipt = claim_receipt(row, message="材料已补录，待逐设备审批")
        return {
            "ok": True,
            "message": f"申领 {claim_id_of(row)} 已补录型号 {requested}，待审批",
            "claim": row,
            "receipt": receipt,
            "next": _next_material_claim(exclude=claim_id_of(row)),
        }


def _next_material_claim(exclude: Any = None) -> dict[str, Any] | None:
    for row in sorted(_all_claims(), key=lambda item: int(item.get("id", 0))):
        if claim_id_of(row) == exclude:
            continue
        if derive_claim_status(row) == CLAIM_MATERIAL:
            return claim_receipt(row)
    return None


def approve_claim(
    claim_id: Any,
    *,
    actual_model: Any = None,
    approver: str = "",
    note: str = "",
    batch_id: Any = None,
) -> dict[str, Any]:
    """按逐设备回执实际审批，并把状态回写到设备端批次待办。"""
    with _LOCK:
        row = _claim_by_id(claim_id)
        if row is None:
            return {"ok": False, "message": f"申领 {claim_id} 不存在", "claim": None, "receipt": None}
        state = derive_claim_status(row)
        if state == CLAIM_APPROVED:
            receipt = claim_receipt(row, message="已审批，重复提交不重复计数")
            return {
                "ok": True,
                "already_approved": True,
                "message": "该申领已审批，本次为幂等回查，不重复计数",
                "claim": row,
                "receipt": receipt,
                "remaining": _remaining_receipts(exclude=claim_id_of(row)),
                "open_claims": _other_open_receipts(exclude=claim_id_of(row)),
                "next": _next_material_claim(exclude=claim_id_of(row)),
            }
        if state in (CLAIM_WITHDRAWN, CLAIM_MERGED):
            return {"ok": False, "message": "该申领已失效，不能审批", "claim": row, "receipt": claim_receipt(row)}
        if state == CLAIM_MATERIAL:
            receipt = claim_receipt(row, message="规格未核实，先补材料再审批")
            return {
                "ok": False,
                "needs_material": True,
                "message": "该设备规格未核实，不能审批；请先补录材料",
                "claim": row,
                "receipt": receipt,
                "next": receipt,
            }

        claim_model = _claim_model_of(row)
        inspect = _inspect(row.get("source_equip_inspect_id"))
        requested = canonical_model(actual_model) if is_valid_model(actual_model) else claim_model
        if not is_valid_model(requested):
            return {
                "ok": False,
                "needs_material": True,
                "message": "未填写实际采购型号，无法审批",
                "claim": row,
                "receipt": claim_receipt(row, message="待补录实际采购型号"),
            }
        if claim_model and not models_compatible(claim_model, requested, inspect):
            receipt = claim_receipt(row, message="实际采购型号与受理型号不兼容")
            return {
                "ok": False,
                "success": False,
                "model_conflict": True,
                "message": (
                    f"实际采购型号 {requested} 与受理型号 {claim_model} 不兼容；"
                    f"明示兼容型号：{'、'.join(declared_models(inspect)) or '无'}"
                ),
                "claim": row,
                "receipt": receipt,
                "compatible_models": declared_models(inspect) if inspect else [],
                "remaining": _remaining_receipts(),
                "open_claims": _other_open_receipts(exclude=claim_id_of(row)),
                "next": _next_material_claim(exclude=claim_id_of(row)),
                "can_continue": bool(_other_open_receipts(exclude=claim_id_of(row))),
            }

        row["approved_model"] = requested
        row["actual_model"] = requested
        row["实际采购型号"] = requested
        row["approved_by"] = approver
        row["approved_at"] = _now()
        row["claim_status"] = CLAIM_APPROVED
        row["status"] = SUPPLY_CONFIRMED
        row["pending"] = False
        row["abnormal"] = False
        row["updated_at"] = _now()
        if note:
            row["approval_note"] = note
        if batch_id is not None:
            row["batch_id"] = batch_id
        _append_history(row, "approved", model=requested, approver=approver)
        _writeback_equipment(row)
        _sync_batch_item(row)
        receipt = claim_receipt(row, message="已审批")
        remaining = _remaining_receipts(exclude=claim_id_of(row))
        open_claims = _other_open_receipts(exclude=claim_id_of(row))
        return {
            "ok": True,
            "already_approved": False,
            "message": f"申领 {claim_id_of(row)} 已按实际型号 {requested} 审批",
            "claim": row,
            "receipt": receipt,
            "approved_model": requested,
            "remaining": remaining,
            "open_claims": open_claims,
            "next": _next_material_claim(exclude=claim_id_of(row)),
            "can_continue": bool(open_claims),
        }


def approve_claims(approvals: Any, *, approver: str = "", note: str = "") -> dict[str, Any]:
    """按逐设备回执批量审批；每张回执单独核对实际型号。"""
    if isinstance(approvals, dict):
        entries = []
        for key, value in approvals.items():
            if isinstance(value, dict):
                entries.append({"claim_id": key, **value})
            else:
                entries.append({"claim_id": key, "actual_model": value})
    elif isinstance(approvals, (list, tuple)):
        entries = list(approvals)
    else:
        entries = [{"claim_id": approvals}]
    results = []
    for entry in entries:
        if not isinstance(entry, dict):
            results.append({"ok": False, "message": "审批项格式无效"})
            continue
        result = approve_claim(
            entry.get("claim_id") or entry.get("id") or entry.get("申领记录"),
            actual_model=entry.get("actual_model") or entry.get("model") or entry.get("采购型号"),
            approver=approver or _text(entry.get("approver")),
            note=note or _text(entry.get("note")),
        )
        results.append(result)
    effective = sum(1 for item in results if item.get("ok"))
    return {
        "ok": effective == len(results) and bool(results),
        "partial": 0 < effective < len(results),
        "message": f"已审批 {effective}/{len(results)} 台设备",
        "results": results,
        "receipts": [item.get("receipt") for item in results if item.get("receipt")],
        "remaining": _remaining_receipts(),
        "open_claims": _other_open_receipts(),
        "next": _next_material_claim(),
        "can_continue": bool(_other_open_receipts()),
    }


def _remaining_receipts(exclude: Any = None) -> list[dict[str, Any]]:
    result = []
    for row in _canonical_claims():
        if claim_id_of(row) == exclude:
            continue
        state = derive_claim_status(row)
        if state in ACTIVE_CLAIM_STATES:
            receipt = claim_receipt(row)
            receipt["operator"] = row.get("claim_operator") or row.get("负责人", "")
            result.append(receipt)
    return result


def _other_open_receipts(exclude: Any = None) -> list[dict[str, Any]]:
    """除本设备外，仍可由本班仓管继续办理的申领。"""
    return [
        item for item in _remaining_receipts()
        if item.get("claim_id") != exclude and item.get("state") in (CLAIM_PENDING, CLAIM_MATERIAL)
    ]


def _sync_batch_item(row: dict[str, Any]) -> None:
    claim_id = claim_id_of(row)
    inspect_id = _as_int(row.get("source_equip_inspect_id"))
    state = derive_claim_status(row)
    for batch in _BATCHES.values():
        for item in batch.get("items", []):
            if item.get("claim_id") == claim_id or (
                item.get("claim_id") is None and _as_int(item.get("inspect_id")) == inspect_id
            ):
                item["claim_id"] = claim_id
                item["state"] = state
                item["ok"] = state in EFFECTIVE_CLAIM_STATES
                item["effective"] = state in EFFECTIVE_CLAIM_STATES
                item["needs_material"] = state == CLAIM_MATERIAL
                item["requested_model"] = _claim_model_of(row)
                if state == CLAIM_APPROVED:
                    item["message"] = "已审批"
                    item["next_action"] = "已完成"
                elif state == CLAIM_WITHDRAWN:
                    item["message"] = "申领已撤回"
                    item["next_action"] = "重新申领"
                batch["updated_at"] = _now()


def withdraw_claim(claim_id: Any, *, operator: str = "") -> dict[str, Any] | None:
    """撤回申领；已审批的申领不能撤回，撤回后同一设备可以重新申领。"""
    with _LOCK:
        row = _claim_by_id(claim_id)
        if row is None:
            return None
        if derive_claim_status(row) == CLAIM_APPROVED:
            # 已审批的申领不允许靠“撤回”变成另一份成功回执。
            return None
        row["claim_status"] = CLAIM_WITHDRAWN
        row["status"] = SUPPLY_WITHDRAWN
        row["pending"] = False
        row["updated_at"] = _now()
        _append_history(row, "withdrawn", operator=operator)
        _writeback_equipment(row)
        _sync_batch_item(row)
        return row


def pending_claims() -> list[dict[str, Any]]:
    result = []
    for row in _canonical_claims():
        state = derive_claim_status(row)
        if state in ACTIVE_CLAIM_STATES:
            result.append(claim_receipt(row))
    return result


def claim_detail(claim_id: Any) -> dict[str, Any] | None:
    with _LOCK:
        row = _claim_by_id(claim_id)
        if row is None:
            return None
        return {"claim": row, "receipt": claim_receipt(row)}


def list_claims(
    *,
    inspect_id: Any = None,
    batch_id: Any = None,
    state: str | None = None,
) -> list[dict[str, Any]]:
    with _LOCK:
        rows = _canonical_claims()
        receipts = []
        for row in rows:
            if inspect_id is not None and _as_int(row.get("source_equip_inspect_id")) != _as_int(inspect_id):
                continue
            if batch_id is not None and _as_int(row.get("batch_id")) != _as_int(batch_id):
                continue
            receipt = claim_receipt(row)
            if state and receipt.get("state") != state:
                continue
            receipts.append(receipt)
        return receipts


def reconcile_claims() -> dict[str, Any]:
    """回查并合并历史重复申领，返回实际有效的逐设备回执。"""
    with _LOCK:
        inspect_ids = sorted({
            _as_int(row.get("source_equip_inspect_id"))
            for row in _all_claims()
            if _as_int(row.get("source_equip_inspect_id")) is not None
        })
        merged = 0
        for inspect_id in inspect_ids:
            before = len(_active_claims_for(inspect_id))
            _canonical_active_claim(inspect_id)
            merged += max(before - 1, 0)
        receipts = [
            claim_receipt(row)
            for row in _canonical_claims()
            if derive_claim_status(row) in ACTIVE_CLAIM_STATES
        ]
        return {
            "ok": True,
            "message": f"已核对 {len(inspect_ids)} 个检测事项，合并重复申领 {merged} 条",
            "merged": merged,
            "claims": receipts,
            "receipts": receipts,
        }


def reset_claim_state() -> None:
    """测试辅助：清空批次并移除受理字段，保留业务种子数据。"""
    global _BATCHES, _BATCH_SEQ
    writeback_keys = ("申领状态", "申领记录", "申领回执", "批次待办", "申领批次", "实际采购型号", "申领更新时间")
    with _LOCK:
        _BATCHES = {}
        _BATCH_SEQ = 0
        for row in store.rows(SUPPLY_MODULE):
            for key in list(row):
                if key.startswith((
                    "claim_", "material_", "approved_", "actual_", "requested_",
                    "compatible_", "receipt_", "batch_", "merged_",
                )):
                    row.pop(key, None)
        for row in store.rows(INSPECT_MODULE):
            for key in writeback_keys:
                row.pop(key, None)
