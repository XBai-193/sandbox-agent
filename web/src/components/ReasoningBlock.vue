<script setup lang="ts">
import { computed, ref } from 'vue'

import type { ReasoningBlock } from '@/types'

const props = defineProps<{ block: ReasoningBlock; live?: boolean }>()

/** 每个思考块独立折叠：默认全部收起，用户只展开自己关心的那一段。 */
const expanded = ref(false)
const omitted = computed(() => Math.max(0, props.block.chars - props.block.text.length))
</script>

<template>
  <div class="reasoning">
    <button
      class="reasoning-head"
      type="button"
      :aria-expanded="expanded"
      @click="expanded = !expanded"
    >
      <span class="reasoning-caret">{{ expanded ? '▾' : '▸' }}</span>
      <span>思考过程</span>
      <span class="reasoning-count">{{ block.chars }} 字</span>
      <span v-if="live" class="reasoning-live">
        <span class="spinner"></span>思考中…
      </span>
    </button>
    <pre v-if="expanded" class="reasoning-body">{{ block.text }}<span
      v-if="omitted"
      class="reasoning-omitted"
    >…（另有 {{ omitted }} 字未展示）</span></pre>
  </div>
</template>
