<script setup lang="ts">
import { onMounted, ref, watch } from 'vue'

import { getProducts, getSources } from '@/api'
import type { DashboardFilters, DataSource, Product } from '@/types/api'

const props = withDefaults(
  defineProps<{ modelValue: DashboardFilters; compact?: boolean; showProduct?: boolean }>(),
  { compact: false, showProduct: true },
)
const emit = defineEmits<{
  'update:modelValue': [value: DashboardFilters]
  change: [value: DashboardFilters]
}>()
const products = ref<Product[]>([])
const productOptionsReady = ref(false)
const sources = ref<DataSource[]>([])
const dateRange = ref<[Date, Date] | null>(null)
const preset = ref('30')
const customStart = ref('')
const customEnd = ref(iso(new Date()))

function iso(date: Date): string {
  const year = date.getFullYear()
  const month = String(date.getMonth() + 1).padStart(2, '0')
  const day = String(date.getDate()).padStart(2, '0')
  return `${year}-${month}-${day}`
}

function dates(days: number): [Date, Date] {
  const end = new Date()
  const start = new Date()
  start.setDate(end.getDate() - days + 1)
  return [start, end]
}

function inferPreset(start: string, end: string): string {
  for (const days of [7, 30, 90]) {
    const [expectedStart, expectedEnd] = dates(days)
    if (start === iso(expectedStart) && end === iso(expectedEnd)) return String(days)
  }
  if (start === 'all') return 'all'
  return 'custom'
}

function update(values: Partial<DashboardFilters>): void {
  const next = { ...props.modelValue, ...values }
  emit('update:modelValue', next)
  emit('change', next)
}

function applyPreset(value: string): void {
  if (value === 'custom') return
  if (value === 'all') {
    dateRange.value = null
    update({ start_date: 'all', end_date: '' })
    return
  }
  const [start, end] = dates(Number(value))
  dateRange.value = [start, end]
  update({ start_date: iso(start), end_date: iso(end) })
}

function applyCustomDates(): void {
  if (!customStart.value) return
  const end = customEnd.value || iso(new Date())
  if (customStart.value > end) return
  preset.value = 'custom'
  update({ start_date: customStart.value, end_date: end })
}

watch(
  () => [props.modelValue.start_date, props.modelValue.end_date],
  ([start, end]) => {
    if (start === 'all') {
      dateRange.value = null
      preset.value = 'all'
    } else if (start && end) {
      dateRange.value = [new Date(`${start}T00:00:00`), new Date(`${end}T00:00:00`)]
      preset.value = inferPreset(start, end)
      customStart.value = start
      customEnd.value = end
    }
  },
  { immediate: true },
)

watch(
  () => [productOptionsReady.value, props.modelValue.product_id] as const,
  ([ready, id]) => {
    if (ready && props.showProduct && id && !products.value.some((item) => item.id === id)) {
      update({ product_id: undefined })
    }
  },
)

onMounted(async () => {
  const [productPage, sourcePage] = await Promise.all([
    getProducts({ page_size: 100, is_active: true, show_in_dashboard: true }),
    getSources({ page_size: 100, dashboard_scope: true }),
  ])
  products.value = productPage.results
  productOptionsReady.value = true
  sources.value = sourcePage.results
  if (!dateRange.value && preset.value !== 'all') applyPreset('30')
})
</script>

<template>
  <div class="dashboard-filters" :class="{ compact }">
    <el-select
      v-if="showProduct"
      :model-value="modelValue.product_id"
      placeholder="全部关注产品"
      clearable
      @change="update({ product_id: $event || undefined })"
    >
      <el-option v-for="item in products" :key="item.id" :label="item.name" :value="item.id" />
    </el-select>
    <el-select
      :model-value="modelValue.source_id"
      placeholder="全部来源"
      clearable
      @change="update({ source_id: $event || undefined })"
    >
      <el-option v-for="item in sources" :key="item.id" :label="item.name" :value="item.id" />
    </el-select>
    <el-select v-model="preset" class="range-select" @change="applyPreset">
      <el-option label="全部时间" value="all" />
      <el-option label="最近 7 天" value="7" />
      <el-option label="最近 30 天" value="30" />
      <el-option label="最近 90 天" value="90" />
      <el-option label="自定义" value="custom" />
    </el-select>
    <div v-if="preset === 'custom'" class="custom-range">
      <el-date-picker
        v-model="customStart"
        type="date"
        value-format="YYYY-MM-DD"
        placeholder="开始日期"
        :clearable="false"
        @change="applyCustomDates"
      />
      <span>至</span>
      <el-date-picker
        v-model="customEnd"
        type="date"
        value-format="YYYY-MM-DD"
        placeholder="截止日期（默认今天）"
        :clearable="false"
        @change="applyCustomDates"
      />
    </div>
  </div>
</template>

<style scoped>
.custom-range {
  display: flex;
  align-items: center;
  gap: 8px;
}
.dashboard-filters {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
}

.dashboard-filters :deep(.el-select) {
  width: 170px;
}

.dashboard-filters.compact :deep(.el-select) {
  width: 145px;
}

@media (max-width: 720px) {
  .custom-range {
    flex-wrap: wrap;
    width: 100%;
  }
  .dashboard-filters,
  .dashboard-filters :deep(.el-select),
  .dashboard-filters :deep(.el-date-editor) {
    width: 100%;
  }
}
</style>
