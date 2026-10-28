<script setup lang="ts">
import { BarChart, FunnelChart, GaugeChart, LineChart, PieChart, RadarChart, ScatterChart } from 'echarts/charts'
import {
  AriaComponent,
  DataZoomComponent,
  GridComponent,
  LegendComponent,
  RadarComponent,
  TitleComponent,
  TooltipComponent,
} from 'echarts/components'
import { init, use } from 'echarts/core'
import { CanvasRenderer } from 'echarts/renderers'
import { onBeforeUnmount, onMounted, ref, shallowRef } from 'vue'

import type { ArtifactItem } from '@/types'

// 具名静态导入才能 tree-shaking；整个组件本身由 ArtifactCard 异步加载，
// 所以这些依赖不会进首屏包。
use([
  LineChart,
  BarChart,
  PieChart,
  ScatterChart,
  RadarChart,
  FunnelChart,
  GaugeChart,
  GridComponent,
  TooltipComponent,
  LegendComponent,
  TitleComponent,
  DataZoomComponent,
  RadarComponent,
  AriaComponent,
  CanvasRenderer,
])

const props = defineProps<{ artifact: ArtifactItem }>()

const host = ref<HTMLDivElement | null>(null)
const chart = shallowRef<ReturnType<typeof init> | null>(null)
const status = ref<'loading' | 'ready' | 'error'>('loading')
const detail = ref('')
let observer: ResizeObserver | undefined

const displayName = props.artifact.name.split('/').pop() ?? props.artifact.name

onMounted(async () => {
  try {
    const response = await fetch(props.artifact.url)
    if (!response.ok) throw new Error(`加载图表数据失败（${response.status}）`)
    const option = (await response.json()) as Record<string, unknown>
    if (!host.value) return

    chart.value = init(host.value)
    chart.value.setOption(option, { notMerge: true })
    status.value = 'ready'

    observer = new ResizeObserver(() => chart.value?.resize())
    observer.observe(host.value)
  } catch (error) {
    status.value = 'error'
    detail.value = error instanceof Error ? error.message : String(error)
  }
})

onBeforeUnmount(() => {
  observer?.disconnect()
  chart.value?.dispose()
  chart.value = null
})

function exportPng(): void {
  const url = chart.value?.getDataURL({ type: 'png', pixelRatio: 2, backgroundColor: '#0f1218' })
  if (!url) return
  const link = document.createElement('a')
  link.href = url
  link.download = displayName.replace(/\.chart\.json$/, '') + '.png'
  link.click()
}
</script>

<template>
  <div class="chart">
    <div ref="host" class="chart-canvas"></div>

    <div v-if="status === 'loading'" class="chart-cover">
      <span class="spinner"></span>
      <span>加载图表…</span>
    </div>

    <div v-if="status === 'error'" class="chart-cover chart-error">
      <div>图表渲染失败：{{ detail }}</div>
      <a :href="artifact.url" :download="displayName">下载原始 JSON</a>
    </div>

    <div class="chart-meta">
      <span class="chart-name">{{ displayName.replace(/\.chart\.json$/, '') }}</span>
      <button class="chart-action" :disabled="status !== 'ready'" @click="exportPng">导出 PNG</button>
      <a class="chart-action" :href="artifact.url" :download="displayName">JSON</a>
    </div>
  </div>
</template>
