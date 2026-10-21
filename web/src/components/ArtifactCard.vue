<script setup lang="ts">
import { computed, defineAsyncComponent } from 'vue'

import type { ArtifactItem } from '@/types'

// 图表组件按需加载：echarts 只在对应用户真的看图时才下载
const ChartCard = defineAsyncComponent(() => import('./ChartCard.vue'))

const props = defineProps<{ artifact: ArtifactItem }>()

const IMAGE_EXT = ['.png', '.jpg', '.jpeg', '.webp', '.svg']

const isChart = computed(
  () => props.artifact.kind === 'chart' || props.artifact.name.endsWith('.chart.json'),
)

const isImage = computed(
  () =>
    !isChart.value &&
    (props.artifact.kind === 'image' ||
      IMAGE_EXT.some((ext) => props.artifact.name.toLowerCase().endsWith(ext))),
)

const sizeText = computed(() => {
  const kb = props.artifact.size / 1024
  return kb >= 1024 ? `${(kb / 1024).toFixed(1)} MB` : `${kb.toFixed(1)} KB`
})

const displayName = computed(() => props.artifact.name.split('/').pop() ?? props.artifact.name)
</script>

<template>
  <ChartCard v-if="isChart" :artifact="artifact" />

  <div v-else class="artifact">
    <a v-if="isImage" :href="artifact.url" target="_blank" rel="noopener">
      <img :src="artifact.url" :alt="displayName" loading="lazy" />
    </a>
    <div class="artifact-meta">
      <span>{{ displayName }}</span>
      <span style="color: var(--muted-2)">{{ sizeText }}</span>
      <a :href="artifact.url" :download="displayName">下载</a>
    </div>
  </div>
</template>
