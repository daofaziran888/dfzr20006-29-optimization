/** 纯前端数据层的公共类型：与全栈版后端返回的结构保持一致，换回后端时页面不用改。 */

export type EntryRow = {
  id: number
  status: string
  pending: boolean
  abnormal: boolean
  [field: string]: string | number | boolean
}

export type ModuleMeta = {
  key: string
  name: string
  entity: string
  desc: string
  fields: string[]
  statuses: string[]
  actions: string[]
  actionTargets: Record<string, string>
  metrics: string[]
}

export type PageResult = {
  items: EntryRow[]
  total: number
  page: number
  size: number
}

export type ActionResult = {
  ok: boolean
  message: string
}

/** 逐设备申领回执：仓管按这张回执审批，不按整批的提示审批。 */
export type ClaimReceipt = {
  ok: boolean
  success: boolean
  effective: boolean
  reused: boolean
  claim_id: number
  receipt_no: string
  inspect_id: number
  requested_inspect_id?: number
  claimed_inspect_id?: number
  equipment: string
  equipment_asset_id?: string
  state: string
  claim_status: string
  supply_status: string
  requested_model: string
  claim_model: string
  approved_model: string
  actual_model: string
  compatible_models: string[]
  needs_material: boolean
  can_supplement: boolean
  can_approve: boolean
  quantity: number
  batch_id: number | null
  message: string
  next_action: string
}

export type ClaimBatch = {
  ok: boolean
  success: boolean
  complete: boolean
  partial: boolean
  message: string
  batch_id: number | null
  status: string
  operator?: string
  created_at?: string
  updated_at?: string
  items: ClaimReceipt[]
  receipts: ClaimReceipt[]
  summary: {
    total: number
    effective: number
    approved: number
    pending_materials: number
    failed: number
    waiting: number
  }
  next_actions: {
    claim_id: number
    inspect_id: number
    equipment: string
    state: string
    next_action: string
    operator?: string
  }[]
  remaining: ClaimReceipt[]
}

export type OverviewResult = {
  cards: { label: string; value: number }[]
  modules: { name: string; created: number; pending: number; abnormal: number }[]
}
