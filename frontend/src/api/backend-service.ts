import { request } from './client'
import { moduleMeta } from '@/data/modules'
import type {
  ActionResult,
  ClaimBatch,
  ClaimReceipt,
  EntryRow,
  OverviewResult,
  PageResult,
} from '@/data/types'

export { moduleMeta }

export async function listEntries(
  key: string,
  filters: Record<string, string> = {},
): Promise<PageResult> {
  const query = new URLSearchParams(filters).toString()
  const response = await request(`/api/${key}?${query}`)
  if (!response.ok) throw new Error('业务数据读取失败')
  return await response.json()
}

export async function createEntry(
  key: string,
  values: Record<string, string>,
): Promise<ActionResult> {
  const response = await request(`/api/${key}`, {
    method: 'POST',
    body: JSON.stringify({ values }),
  })
  return await response.json()
}

export async function runAction(
  key: string,
  id: number,
  action: string,
): Promise<ActionResult> {
  const response = await request(`/api/${key}/${id}/actions`, {
    method: 'POST',
    body: JSON.stringify({ action }),
  })
  return await response.json()
}

export async function downloadEntries(
  key: string,
  filters: Record<string, string> = {},
): Promise<void> {
  const query = new URLSearchParams(filters).toString()
  const response = await request(`/api/${key}/export?${query}`)
  if (!response.ok) throw new Error('业务数据导出失败')
  const url = URL.createObjectURL(await response.blob())
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = `${key}.csv`
  document.body.appendChild(anchor)
  anchor.click()
  document.body.removeChild(anchor)
  URL.revokeObjectURL(url)
}

export async function loadOverview(): Promise<OverviewResult> {
  const response = await request('/api/overview')
  if (!response.ok) throw new Error('运营概览读取失败')
  return await response.json()
}

/** 读取设备检测中不合格、可发起申领的记录，供多选逐台办理。 */
export async function listClaimCandidates(): Promise<EntryRow[]> {
  const response = await request('/api/equip_inspect?size=200')
  if (!response.ok) throw new Error('设备检测记录读取失败')
  const payload: PageResult = await response.json()
  return payload.items.filter((row) => {
    const result = String(row['检测结果'] ?? '')
    return String(row.status) === '已确认' && result.includes('不合格')
  })
}

export async function createClaimBatch(
  inspectIds: number[],
  models: Record<string, string> = {},
  operator = '',
): Promise<ClaimBatch> {
  const response = await request('/api/cross/equip-claim-batches', {
    method: 'POST',
    body: JSON.stringify({ inspect_ids: inspectIds, models, operator }),
  })
  return await response.json()
}

export async function resumeClaimBatch(batchId: number): Promise<ClaimBatch> {
  const response = await request(`/api/cross/equip-claim-batches/${batchId}/resume`, {
    method: 'POST',
    body: JSON.stringify({}),
  })
  return await response.json()
}

export async function supplementClaim(
  claimId: number,
  model: string,
  quantity?: number,
): Promise<{ ok: boolean; message: string; receipt?: ClaimReceipt; next?: ClaimReceipt | null }> {
  const response = await request(`/api/cross/equip-claims/${claimId}/supplement`, {
    method: 'POST',
    body: JSON.stringify({ model, quantity }),
  })
  return await response.json()
}

export async function approveClaim(
  claimId: number,
  actualModel: string,
  approver = '',
): Promise<{
  ok: boolean
  message: string
  receipt?: ClaimReceipt
  next?: ClaimReceipt | null
  remaining?: ClaimReceipt[]
  can_continue?: boolean
}> {
  const response = await request(`/api/cross/equip-claims/${claimId}/approve`, {
    method: 'POST',
    body: JSON.stringify({ actual_model: actualModel, approver }),
  })
  return await response.json()
}

export async function listPendingClaims(): Promise<ClaimReceipt[]> {
  const response = await request('/api/cross/equip-claims/pending')
  if (!response.ok) throw new Error('申领回执读取失败')
  const payload: { receipts: ClaimReceipt[] } = await response.json()
  return payload.receipts
}
