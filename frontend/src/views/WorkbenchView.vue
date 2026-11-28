<template>
  <section class="page" :data-module="meta.key">
    <header class="page-head">
      <div>
        <h2>{{ meta.name }}</h2>
        <p class="page-desc">{{ meta.desc }}</p>
      </div>
      <div class="page-actions">
        <button
          v-if="meta.creatable !== false"
          class="btn primary"
          data-testid="open-create"
          type="button"
          @click="openCreate"
        >
          登记{{ meta.entity }}
        </button>
        <button class="btn" data-testid="export" type="button" @click="exportRows">
          导出{{ meta.name }}清单
        </button>
      </div>
    </header>

    <div class="stat-row">
      <article v-for="item in stats" :key="item.label" class="stat-card">
        <span class="stat-label">{{ item.label }}</span>
        <strong class="stat-value">{{ item.value }}</strong>
      </article>
    </div>

    <p class="status-legend">
      <span v-for="item in statusSummary" :key="item.status" class="legend-item">
        {{ item.status }}：{{ item.count }}
      </span>
    </p>

    <form class="filter-bar" @submit.prevent="reload">
      <label v-for="field in filterFields" :key="field" class="filter-item">
        <span>{{ field }}</span>
        <input v-model="filters[field]" :data-testid="`filter-${field}`" :placeholder="`按${field}检索`" />
      </label>
      <button class="btn" data-testid="query" type="submit">查询</button>
      <button class="btn ghost" data-testid="reset" type="button" @click="resetFilters">重置条件</button>
    </form>

    <table class="data-table">
      <thead>
        <tr>
          <th v-for="column in meta.fields" :key="column">{{ column }}</th>
          <th>当前状态</th>
          <th>可执行动作</th>
        </tr>
      </thead>
      <tbody>
        <tr
          v-for="row in rows"
          :key="String(row.id)"
          :data-testid="`row-${row.id}`"
          :data-status="String(row.status)"
        >
          <td v-for="column in meta.fields" :key="column">{{ row[column] ?? '—' }}</td>
          <td>{{ row.status }}</td>
          <td class="row-actions">
            <button
              v-for="action in meta.actions"
              :key="action"
              class="link"
              type="button"
              :data-testid="`action-${row.id}-${action}`"
              @click="runAction(action, row)"
            >
              {{ action }}
            </button>
            <button
              v-if="meta.key === 'acceptance_record'"
              class="link"
              type="button"
              :data-testid="`evidence-${row.id}`"
              @click="openEvidence(row)"
            >
              签署证据
            </button>
          </td>
        </tr>
        <tr v-if="!rows.length">
          <td :colspan="meta.fields.length + 2" class="empty-state">
            暂无{{ meta.name }}数据，可先登记{{ meta.entity }}
          </td>
        </tr>
      </tbody>
    </table>

    <div v-if="showCreate" class="modal-backdrop" data-testid="create-modal">
      <form class="modal" @submit.prevent="submitCreate">
        <h3>登记{{ meta.entity }}</h3>
        <label v-for="field in createFields" :key="field" class="create-field">
          <span>{{ field }}</span>
          <input v-model="createValues[field]" :data-testid="`create-${field}`" required />
        </label>
        <div class="page-actions">
          <button class="btn" type="button" @click="showCreate = false">取消</button>
          <button class="btn primary" data-testid="submit-create" type="submit" :disabled="creating">
            {{ creating ? '提交中…' : '确认登记' }}
          </button>
        </div>
      </form>
    </div>

    <div v-if="actionPrompt" class="modal-backdrop" data-testid="action-modal">
      <form class="modal" @submit.prevent="submitAction">
        <h3>{{ actionPrompt.action }} · {{ meta.entity }} #{{ actionPrompt.rowId }}</h3>
        <label v-for="field in actionPrompt.fields" :key="field" class="create-field">
          <span>{{ field }}</span>
          <input
            v-model="actionPrompt.values[field]"
            :data-testid="`action-param-${field}`"
            :required="optionalActionParams.includes(field) === false"
            :placeholder="optionalActionParams.includes(field) ? `可留空：${field}` : ''"
          />
        </label>
        <div class="page-actions">
          <button class="btn" type="button" @click="actionPrompt = null">取消</button>
          <button class="btn primary" data-testid="submit-action" type="submit" :disabled="acting">
            {{ acting ? '提交中…' : '确认执行' }}
          </button>
        </div>
      </form>
    </div>

    <div v-if="evidencePanel" class="modal-backdrop" data-testid="evidence-modal">
      <div class="modal">
        <h3>签署证据 · {{ evidencePanel.验收工序 }}</h3>
        <dl class="evidence-list">
          <template v-for="item in evidenceItems" :key="item.label">
            <dt>{{ item.label }}</dt>
            <dd>{{ item.value || '—' }}</dd>
          </template>
        </dl>
        <h4>复检追溯</h4>
        <table class="data-table">
          <thead>
            <tr><th>复检记录</th><th>凭据</th><th>缺陷</th><th>结论</th><th>状态</th><th>核实</th></tr>
          </thead>
          <tbody>
            <tr v-for="item in evidencePanel.复检记录" :key="item.复检记录">
              <td>{{ item.复检记录 }}</td>
              <td>{{ item.复检凭据 }}</td>
              <td>{{ item.缺陷项目 }}</td>
              <td>{{ item.复检结论 || '—' }}</td>
              <td>{{ item.复检状态 }}</td>
              <td>{{ item.冲突 ? (item.冲突原因 || '待核实') : (item.核实结论 || '—') }}</td>
            </tr>
            <tr v-if="!evidencePanel.复检记录.length">
              <td colspan="6" class="empty-state">该工序没有复检记录</td>
            </tr>
          </tbody>
        </table>
        <div class="page-actions">
          <button class="btn" type="button" @click="evidencePanel = null">关闭</button>
        </div>
      </div>
    </div>

    <footer class="page-foot">
      <span>共 {{ total }} 条{{ meta.name }}记录</span>
      <span v-if="errorMessage" class="error-text">{{ errorMessage }}</span>
    </footer>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import {
  createEntry,
  downloadEntries,
  listEntries,
  moduleMeta,
  runAction as applyAction,
} from '@/api/backend-service'
import type { AcceptanceEvidence } from '@/api/backend-service'
import { fetchJson } from '@/api/client'
import type { EntryRow } from '@/data/types'

const props = defineProps<{ moduleKey: string }>()
const meta = moduleMeta(props.moduleKey)
const rows = ref<EntryRow[]>([])
const total = ref(0)
const errorMessage = ref('')
const filters = ref<Record<string, string>>({})
const filterFields = meta.fields.slice(0, 3)
const showCreate = ref(false)
const creating = ref(false)
const createValues = ref<Record<string, string>>({})
const createFields = meta.createFields ?? meta.fields
const actionPrompt = ref<{
  rowId: number
  action: string
  fields: string[]
  values: Record<string, string>
} | null>(null)
const acting = ref(false)
// 这些动作参数可以留空：签署时留空表示采用待办上已同步的复检结论
const optionalActionParams = ['复检记录', '复检凭据']
const evidencePanel = ref<AcceptanceEvidence | null>(null)
const evidenceItems = computed(() => {
  const e = evidencePanel.value
  if (!e) return []
  return [
    { label: '采用复检记录', value: e.签署复检记录 },
    { label: '复检凭据', value: e.签署复检凭据 },
    { label: '复检结论', value: e.签署复检结论 },
    { label: '复检人', value: e.签署复检人 },
    { label: '复检时间', value: e.签署复检时间 },
  ]
})

async function openEvidence(row: EntryRow) {
  errorMessage.value = ''
  try {
    // 直接取单条详情，确保看到的是后端冻结的签署证据而非列表缓存
    const detail = await fetchJson<{ 签署证据?: AcceptanceEvidence }>(
      `/api/acceptance_record/${row.id}`,
    )
    const evidence = detail.签署证据
    evidencePanel.value = evidence
      ? { ...evidence, 复检记录: evidence.复检记录 ?? [] }
      : { 验收工序: String(row['验收工序'] ?? ''), 签署复检凭据: '', 签署复检结论: '',
          签署复检人: '', 签署复检时间: '', 签署复检记录: '', 复检记录: [] }
  } catch (e) { errorMessage.value = e instanceof Error ? e.message : '签署证据读取失败' }
}

const stats = computed(() => [
  { label: meta.metrics[0], value: total.value },
  { label: meta.metrics[1], value: rows.value.filter((r) => r.status === meta.statuses[1]).length },
  { label: meta.metrics[2], value: rows.value.filter((r) => r.status === meta.statuses[meta.statuses.length - 1]).length },
])

const statusSummary = computed(() =>
  meta.statuses.map((s) => ({ status: s, count: rows.value.filter((r) => String(r.status) === s).length })),
)

function resetFilters() { filters.value = {}; void reload() }

async function exportRows() {
  errorMessage.value = ''
  try { await downloadEntries(meta.key, filters.value) }
  catch (e) { errorMessage.value = e instanceof Error ? e.message : '导出失败' }
}

function openCreate() {
  createValues.value = Object.fromEntries(createFields.map((f) => [f, '']))
  errorMessage.value = ''
  showCreate.value = true
}

async function submitCreate() {
  creating.value = true; errorMessage.value = ''
  try {
    const r = await createEntry(meta.key, createValues.value)
    if (!r.ok) throw new Error(r.message)
    showCreate.value = false; await reload()
  } catch (e) { errorMessage.value = e instanceof Error ? e.message : '登记失败' }
  finally { creating.value = false }
}

async function runAction(action: string, row: EntryRow) {
  errorMessage.value = ''
  const params = meta.actionParams?.[action]
  if (params?.length) {
    // 需要参数的动作先弹窗收集（如复检结论、核实理由），避免直接把空参数送到后端
    actionPrompt.value = {
      rowId: Number(row.id),
      action,
      fields: params,
      values: Object.fromEntries(params.map((f) => [f, ''])),
    }
    return
  }
  await performAction(Number(row.id), action, {})
}

async function submitAction() {
  if (!actionPrompt.value) return
  acting.value = true
  try {
    const { rowId, action, values } = actionPrompt.value
    await performAction(rowId, action, values)
    actionPrompt.value = null
  } finally { acting.value = false }
}

async function performAction(rowId: number, action: string, params: Record<string, string>) {
  errorMessage.value = ''
  try {
    const r = await applyAction(meta.key, rowId, action, params)
    if (!r.ok) throw new Error(r.message)
    await reload()
  } catch (e) { errorMessage.value = e instanceof Error ? e.message : '操作失败' }
}

async function reload() {
  errorMessage.value = ''
  try {
    const payload = await listEntries(meta.key, filters.value)
    rows.value = payload.items; total.value = payload.total
  } catch (e) { errorMessage.value = e instanceof Error ? e.message : '业务列表读取失败' }
}

onMounted(reload)
</script>

<style scoped>
.modal-backdrop { position:fixed; inset:0; background:rgba(0,0,0,.35); display:flex; align-items:center; justify-content:center; z-index:100; }
.modal { background:#fff; border-radius:8px; padding:24px; width:480px; max-height:80vh; overflow-y:auto; }
.create-field { display:flex; flex-direction:column; gap:4px; margin-bottom:12px; }
.create-field span { font-size:13px; color:var(--text-secondary,#4a5568); }
.create-field input { padding:6px 8px; border:1px solid var(--border-color,#e2e8f0); border-radius:4px; font-size:13px; }
.evidence-list { display:grid; grid-template-columns:120px 1fr; gap:6px 12px; margin:12px 0 20px; font-size:13px; }
.evidence-list dt { color:var(--text-secondary,#4a5568); }
.evidence-list dd { margin:0; }
</style>