<template>
  <section class="page" data-module="supply_chain">
    <header class="page-head">
      <div>
        <h2>物资供应</h2>
        <p class="page-desc">
          勾选不合格设备后逐台办理申领；批次与详情共用同一份受理记录，仓管按逐设备回执审批。
        </p>
      </div>
      <div class="page-actions">
        <button class="btn" data-testid="load-candidates" type="button" @click="loadCandidates">
          刷新待申领设备
        </button>
        <button
          class="btn primary"
          data-testid="submit-batch"
          type="button"
          :disabled="loading || !selected.length"
          @click="submitBatch"
        >
          {{ loading ? '办理中…' : `批量申领（已选 ${selected.length} 台）` }}
        </button>
      </div>
    </header>

    <p v-if="errorMessage" class="error-text" data-testid="error">{{ errorMessage }}</p>
    <p v-if="notice" class="notice-text" data-testid="notice">{{ notice }}</p>

    <h3 class="section-title">不合格设备</h3>
    <table class="data-table">
      <thead>
        <tr>
          <th>选择</th>
          <th>设备名称</th>
          <th>设备编号</th>
          <th>检测结果</th>
          <th>规格型号（可留空待补料）</th>
          <th>申领状态</th>
        </tr>
      </thead>
      <tbody>
        <tr
          v-for="row in candidates"
          :key="String(row.id)"
          :data-testid="`candidate-${row.id}`"
        >
          <td>
            <input
              v-model="selected"
              type="checkbox"
              :value="Number(row.id)"
              :data-testid="`select-${row.id}`"
            />
          </td>
          <td>{{ row['设备名称'] }}</td>
          <td>{{ row['设备编号'] ?? '—' }}</td>
          <td>{{ row['检测结果'] }}</td>
          <td>
            <input
              v-model="models[Number(row.id)]"
              :data-testid="`model-${row.id}`"
              placeholder="A型 / B型"
            />
          </td>
          <td>{{ row['申领状态'] ?? '未申领' }}</td>
        </tr>
        <tr v-if="!candidates.length">
          <td colspan="6" class="empty-state">暂无待申领的不合格设备</td>
        </tr>
      </tbody>
    </table>

    <template v-if="batch">
      <h3 class="section-title">
        批次 {{ batch.batch_id }} · {{ batch.status }}
        <span class="muted">
          受理 {{ batch.summary.effective }}/{{ batch.summary.total }}，已审批
          {{ batch.summary.approved }}，待补料 {{ batch.summary.pending_materials }}
        </span>
      </h3>
      <p :class="batch.success ? 'notice-text' : 'status-text'" data-testid="batch-message">
        {{ batch.message }}
      </p>
      <table class="data-table">
        <thead>
          <tr>
            <th>回执号</th>
            <th>设备</th>
            <th>申领状态</th>
            <th>申领型号</th>
            <th>实际采购型号</th>
            <th>下一步</th>
            <th>办理</th>
          </tr>
        </thead>
        <tbody>
          <tr
            v-for="item in batch.receipts"
            :key="`${item.claim_id}-${item.inspect_id}`"
            :data-testid="`receipt-${item.claim_id}`"
          >
            <td>{{ item.receipt_no || '—' }}</td>
            <td>{{ item.equipment }}</td>
            <td>{{ item.state }}</td>
            <td>{{ item.requested_model || '待核实' }}</td>
            <td>{{ item.approved_model || '—' }}</td>
            <td>{{ item.next_action }}</td>
            <td class="row-actions">
              <input
                v-model="approvalModels[item.claim_id]"
                :data-testid="`approve-model-${item.claim_id}`"
                placeholder="实际型号"
              />
              <button
                v-if="item.can_supplement"
                class="link"
                type="button"
                :data-testid="`supplement-${item.claim_id}`"
                @click="supplement(item)"
              >
                补录材料
              </button>
              <button
                v-if="item.can_approve"
                class="link"
                type="button"
                :data-testid="`approve-${item.claim_id}`"
                @click="approve(item)"
              >
                审批
              </button>
            </td>
          </tr>
        </tbody>
      </table>
      <div class="page-actions">
        <button
          class="btn"
          data-testid="resume-batch"
          type="button"
          :disabled="loading"
          @click="resume"
        >
          断线续做（按实际进度）
        </button>
      </div>
    </template>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import {
  approveClaim,
  createClaimBatch,
  listClaimCandidates,
  resumeClaimBatch,
  supplementClaim,
} from '@/api/backend-service'
import type { ClaimBatch, ClaimReceipt, EntryRow } from '@/data/types'

const candidates = ref<EntryRow[]>([])
const selected = ref<number[]>([])
const models = ref<Record<number, string>>({})
const approvalModels = ref<Record<number, string>>({})
const batch = ref<ClaimBatch | null>(null)
const errorMessage = ref('')
const notice = ref('')
const loading = ref(false)

const selectedCount = computed(() => selected.value.length)

function fail(error: unknown, fallback: string) {
  errorMessage.value = error instanceof Error ? error.message : fallback
}

async function loadCandidates() {
  errorMessage.value = ''
  try {
    candidates.value = await listClaimCandidates()
  } catch (error) {
    fail(error, '待申领设备读取失败')
  }
}

async function submitBatch() {
  loading.value = true
  errorMessage.value = ''
  notice.value = ''
  try {
    const modelMap: Record<string, string> = {}
    for (const id of selected.value) {
      const value = String(models.value[id] ?? '').trim()
      if (value) modelMap[String(id)] = value
    }
    // 每台单独办理，服务端按检测事项收敛为同一份受理记录。
    const result = await createClaimBatch(selected.value, modelMap)
    batch.value = result
    notice.value = result.message
    await loadCandidates()
  } catch (error) {
    fail(error, '批量申领失败')
  } finally {
    loading.value = false
  }
}

async function resume() {
  if (!batch.value?.batch_id) return
  loading.value = true
  errorMessage.value = ''
  try {
    batch.value = await resumeClaimBatch(batch.value.batch_id)
    notice.value = batch.value.message
    await loadCandidates()
  } catch (error) {
    fail(error, '续做失败')
  } finally {
    loading.value = false
  }
}

async function supplement(item: ClaimReceipt) {
  const model = String(approvalModels.value[item.claim_id] ?? '').trim()
  if (!model) {
    errorMessage.value = '补料需要先填写已核实的规格型号'
    return
  }
  try {
    const result = await supplementClaim(item.claim_id, model)
    if (!result.ok) throw new Error(result.message)
    notice.value = result.message
    await refreshBatch()
  } catch (error) {
    fail(error, '补料失败')
  }
}

async function approve(item: ClaimReceipt) {
  const model = String(approvalModels.value[item.claim_id] ?? item.requested_model ?? '').trim()
  if (!model) {
    errorMessage.value = '审批前请核对并填写实际采购型号'
    return
  }
  try {
    const result = await approveClaim(item.claim_id, model)
    if (!result.ok) throw new Error(result.message)
    notice.value = result.message
    await refreshBatch()
  } catch (error) {
    fail(error, '审批失败')
  }
}

async function refreshBatch() {
  if (batch.value?.batch_id) {
    // 续做接口只补未完成项，已受理/已审批的记录原样返回，用于刷新实际进度。
    batch.value = await resumeClaimBatch(batch.value.batch_id)
  }
}

onMounted(loadCandidates)
</script>
