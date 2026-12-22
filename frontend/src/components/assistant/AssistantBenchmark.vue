<script setup lang="ts">
import { ref, onBeforeUnmount } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import api from '@/api/client'
type Run = {
  id: string
  model: string
  created: string
  status: string
  done: number
  total: number
  passed: number
  failed: number
  empty: number
  metrics: Record<string, [number, number]>
  elapsed: number
  tokens: number
  reported: number
}
type Detail = Run & {
  cases: {
    question: string
    group: string
    tool: string
    days: number
    products: number[]
    category: string
    high: boolean
  }[]
  results: {
    state: string
    error?: string
    checks: Record<string, boolean>
    actual?: Record<string, unknown>
    answer?: string
    elapsed: number
    tokens: number | null
    tools?: string[]
  }[]
}
type Catalog = {
  models: { id: number; name: string; model: string }[]
  products: { id: number; name: string }[]
  runs: Run[]
  ratings: { rating: { value: string; reason: string }; count: number }[]
}
const endpoint = '/assistant/conversations/evaluations/'
const open = ref(false),
  busy = ref(false),
  paused = ref(false),
  catalog = ref<Catalog>(),
  detail = ref<Detail>(),
  profile = ref<number>(),
  products = ref<number[]>([]),
  size = ref(5)
async function refresh() {
  const data = (await api.get<Catalog>(endpoint)).data
  catalog.value = data
  if (!profile.value) profile.value = data.models[0]?.id
}
async function show() {
  open.value = true
  await refresh()
}
async function inspect(id: string) {
  detail.value = (await api.get<Detail>(endpoint, { params: { id } })).data
}
async function run(resume: boolean) {
  if (busy.value) return
  const n = resume && detail.value ? detail.value.total - detail.value.done : size.value
  try {
    await ElMessageBox.confirm(
      '将向所选模型发送 ' + n + ' 道问题及相关业务数据，每题可能多次调用模型并产生费用。',
      '确认启动评测',
      { confirmButtonText: '开始评测', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  if (busy.value) return
  busy.value = true
  paused.value = false
  try {
    if (!resume)
      detail.value = (
        await api.post<Detail>(endpoint, {
          op: 'create',
          profile: profile.value,
          products: products.value,
          size: size.value,
        })
      ).data
    while (detail.value && detail.value.done < detail.value.total && !paused.value) {
      const current: Detail = detail.value
      detail.value = (
        await api.post<Detail>(
          endpoint,
          { op: 'step', id: current.id, index: current.done },
          { timeout: 330000 },
        )
      ).data
      if (
        detail.value.results.slice(-3).length === 3 &&
        detail.value.results.slice(-3).every((row) => row.state === '失败')
      ) {
        ElMessage.warning('连续三题执行失败，已暂停，请检查模型服务')
        break
      }
    }
  } catch {
    ElMessage.warning('评测已暂停，请刷新记录核对进度后继续')
  } finally {
    busy.value = false
    await refresh()
  }
}
onBeforeUnmount(() => {
  paused.value = true
})
</script>
<template>
  <el-button size="small" @click="show">评测中心</el-button>
  <el-drawer
    v-model="open"
    title="助手评测中心"
    size="min(820px, 96vw)"
    append-to-body
    @close="paused = true"
  >
    <template v-if="catalog">
      <h3>回答反馈</h3>
      <p v-if="!catalog.ratings.length">暂无评价</p>
      <el-tag
        v-for="r in catalog.ratings"
        :key="r.rating.reason"
        :type="r.rating.value === 'up' ? 'success' : 'warning'"
        >{{ r.rating.reason || '满意' }} · {{ r.count }}</el-tag
      >
      <h3>新建评测</h3>
      <div class="controls">
        <el-select v-model="profile" :disabled="busy" placeholder="选择助手模型"
          ><el-option
            v-for="m in catalog.models"
            :key="m.id"
            :value="m.id"
            :label="m.name + ' · ' + m.model"
        /></el-select>
        <el-select
          v-model="products"
          multiple
          :multiple-limit="2"
          filterable
          :disabled="busy"
          placeholder="依次选择主产品和对比产品"
          ><el-option v-for="p in catalog.products" :key="p.id" :value="p.id" :label="p.name"
        /></el-select>
        <el-radio-group v-model="size" :disabled="busy"
          ><el-radio :value="5">快速 5 题</el-radio
          ><el-radio :value="100">完整 100 题</el-radio></el-radio-group
        >
        <el-button
          type="primary"
          :disabled="busy || !profile || products.length !== 2"
          @click="run(false)"
          >开始评测</el-button
        >
      </div>
      <p>
        逐题调用真实模型。关闭面板后本题执行完即暂停，可从历史记录继续。评分检查查询条件与结果结构，文字结论需人工复核。
      </p>
      <section v-if="detail">
        <h3>{{ detail.model }} · {{ detail.done }} / {{ detail.total }} 题</h3>
        <el-progress :percentage="Math.round((100 * detail.done) / detail.total)" />
        <el-button v-if="busy" :disabled="paused" @click="paused = true">{{
          paused ? '本题后暂停' : '暂停'
        }}</el-button>
        <el-button v-else-if="detail.done < detail.total" @click="run(true)">继续评测</el-button>
        <p>
          通过 {{ detail.passed }} · 不符
          {{ detail.done - detail.failed - detail.empty - detail.passed }} · 无样本
          {{ detail.empty }} · 执行失败 {{ detail.failed }}（{{
            detail.done ? ((100 * detail.failed) / detail.done).toFixed(1) : '—'
          }}%）
        </p>
        <p>
          平均耗时 {{ detail.done ? (detail.elapsed / detail.done / 1000).toFixed(1) : '—' }} 秒 ·
          已报告 {{ detail.tokens }} Token（{{ detail.reported }} 题，仅汇总生成阶段）
        </p>
        <el-tag v-for="(v, k) in detail.metrics" :key="k"
          >{{ k }} {{ v[0] }}/{{ v[1] }} · {{ Math.round((100 * v[0]) / v[1]) }}%</el-tag
        >
        <details v-for="(r, i) in detail.results" :key="i">
          <summary>
            {{ r.state }} · {{ detail.cases[i]?.group }} · {{ detail.cases[i]?.question }}
          </summary>
          <p>
            预期 {{ detail.cases[i]?.tool }} · {{ detail.cases[i]?.days || '全部历史' }}
            {{ detail.cases[i]?.days ? '天' : '' }} · 产品 ID
            {{ detail.cases[i]?.products.join(', ') }} {{ detail.cases[i]?.category }}
            {{ detail.cases[i]?.high ? '高及以上' : '' }}
          </p>
          <el-tag v-for="(ok, label) in r.checks" :key="label" :type="ok ? 'success' : 'danger'"
            >{{ label }} · {{ ok ? '通过' : '不符' }}</el-tag
          >
          <p>实际 {{ r.tools?.join(' → ') }} {{ r.actual }} {{ r.error }}</p>
          <p>{{ r.elapsed }} ms · {{ r.tokens ?? '未报告' }} Token</p>
          <p class="answer">{{ r.answer }}</p>
        </details>
      </section>
      <h3>最近评测</h3>
      <button
        v-for="item in catalog.runs"
        :key="item.id"
        class="history"
        :disabled="busy"
        @click="inspect(item.id)"
      >
        {{ new Date(item.created).toLocaleString() }} · {{ item.model }} · {{ item.done }}/{{
          item.total
        }}
        题 · 通过 {{ item.passed }} 题
      </button>
    </template>
  </el-drawer>
</template>
<style scoped>
.controls {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(225px, 1fr));
  gap: 12px;
}
p,
details,
.history {
  font-size: 14px;
  line-height: 1.65;
  overflow-wrap: anywhere;
}
.history,
details {
  display: block;
  border: 0;
  border-bottom: 1px solid var(--el-border-color);
  padding: 10px 0;
  background: none;
  color: inherit;
  text-align: left;
  width: 100%;
}
summary,
.history {
  cursor: pointer;
}
.answer {
  white-space: pre-wrap;
}
.el-tag {
  margin: 3px;
}
</style>
