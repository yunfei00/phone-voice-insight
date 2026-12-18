<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import * as echarts from 'echarts'

type ChartSeries = {
  name: string
  type?: string
  data: Array<number | { name: string; value: number }>
}

export type ChartSpec = {
  type: 'chart'
  version: number
  chart_id: string
  chart_type: 'line' | 'bar' | 'donut' | 'horizontal_bar' | 'area' | 'stacked_bar'
  title: string
  description?: string
  x_axis?: { type?: string; name?: string; data?: string[] }
  y_axis?: { type?: string; name?: string }
  series: ChartSeries[]
  meta?: {
    start_date?: string | null
    end_date?: string | null
    sample_size?: number
    scope_note?: string
  }
}

const props = defineProps<{ spec: ChartSpec }>()
const host = ref<HTMLElement>()
let instance: echarts.ECharts | undefined

const validSpec = computed(() => {
  const spec = props.spec
  return (
    spec?.type === 'chart' &&
    spec.version === 1 &&
    Array.isArray(spec.series) &&
    spec.series.length > 0 &&
    spec.series.every((series) => Array.isArray(series.data))
  )
})

function buildOption(): Record<string, unknown> {
  const spec = props.spec
  const isPie = spec.chart_type === 'donut'
  const horizontal = spec.chart_type === 'horizontal_bar'
  const series = spec.series.map((item) => {
    const type = isPie
      ? 'pie'
      : spec.chart_type === 'bar' || horizontal || spec.chart_type === 'stacked_bar'
        ? 'bar'
        : 'line'

    return {
      name: item.name,
      type,
      data: item.data,
      smooth: type === 'line',
      showSymbol: type === 'line',
      areaStyle: spec.chart_type === 'area' ? {} : undefined,
      stack: spec.chart_type === 'stacked_bar' ? 'total' : undefined,
      radius: isPie ? ['42%', '68%'] : undefined,
      center: isPie ? ['50%', '54%'] : undefined,
      emphasis: isPie ? { scale: true } : undefined,
      label: isPie ? { show: true, formatter: '{b}: {d}%' } : undefined,
    }
  })

  return {
    backgroundColor: 'transparent',
    title: {
      text: spec.title,
      subtext: spec.description || '',
      left: 4,
      top: 2,
      textStyle: { color: '#edf5ff', fontSize: 14 },
      subtextStyle: { color: '#96adc6', fontSize: 11 },
    },
    color: ['#35b9f0', '#42d6c6', '#f6bd60', '#ee6c8a', '#9b8afb', '#70c1b3'],
    tooltip: { trigger: isPie ? 'item' : 'axis' },
    legend: { top: 42, textStyle: { color: '#cfe2f5' } },
    grid: isPie ? undefined : { left: 52, right: 18, top: 76, bottom: 48, containLabel: true },
    xAxis: isPie
      ? undefined
      : {
          type: horizontal ? 'value' : 'category',
          name: horizontal ? spec.y_axis?.name : spec.x_axis?.name,
          data: horizontal ? undefined : spec.x_axis?.data || [],
          axisLabel: { color: '#96adc6', hideOverlap: true },
          axisLine: { lineStyle: { color: '#49627b' } },
          splitLine: { show: horizontal, lineStyle: { color: '#29435c' } },
        },
    yAxis: isPie
      ? undefined
      : {
          type: horizontal ? 'category' : 'value',
          name: horizontal ? spec.x_axis?.name : spec.y_axis?.name,
          data: horizontal ? spec.x_axis?.data || [] : undefined,
          axisLabel: { color: '#96adc6' },
          axisLine: { lineStyle: { color: '#49627b' } },
          splitLine: { lineStyle: { color: '#29435c' } },
        },
    series: horizontal ? series.map((item) => ({ ...item, data: item.data })) : series,
  }
}

function render() {
  if (!host.value || !validSpec.value) return
  if (!instance) instance = echarts.init(host.value)
  instance.setOption(buildOption() as echarts.EChartsOption, true)
  instance.resize()
}

function resize() {
  instance?.resize()
}

onMounted(() => {
  render()
  window.addEventListener('resize', resize)
})
watch(() => props.spec, render, { deep: true })
onBeforeUnmount(() => {
  window.removeEventListener('resize', resize)
  instance?.dispose()
  instance = undefined
})
</script>

<template>
  <div v-if="validSpec" class="assistant-chart">
    <div ref="host" class="chart-canvas" role="img" :aria-label="spec.title" />
    <p v-if="spec.meta?.start_date && spec.meta?.end_date" class="chart-meta">
      时间范围：{{ spec.meta.start_date }} 至 {{ spec.meta.end_date }}
      <span v-if="spec.meta.sample_size !== undefined"> · 样本量：{{ spec.meta.sample_size }}</span>
    </p>
    <p v-if="spec.meta?.scope_note" class="chart-meta">{{ spec.meta.scope_note }}</p>
  </div>
</template>

<style scoped>
.assistant-chart {
  margin: 12px 0;
  padding: 12px;
  border: 1px solid #29435c;
  border-radius: 10px;
  background: #0a192a;
}
.chart-canvas {
  width: 100%;
  height: 320px;
}
.chart-meta {
  margin: 6px 0 0;
  color: #96adc6;
  font-size: 12px;
}
@media (max-width: 640px) {
  .chart-canvas {
    height: 280px;
  }
}
</style>
