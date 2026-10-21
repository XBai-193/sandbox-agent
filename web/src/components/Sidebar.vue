<script setup lang="ts">
import { ref } from 'vue'

import type { FileItem } from '@/types'

defineProps<{
  files: FileItem[]
  busy: boolean
  disabled: boolean
}>()

const emit = defineEmits<{
  upload: [files: File[]]
  'new-session': []
}>()

const dragging = ref(false)
const input = ref<HTMLInputElement | null>(null)

function pick(): void {
  input.value?.click()
}

function onChange(event: Event): void {
  const target = event.target as HTMLInputElement
  if (target.files?.length) emit('upload', Array.from(target.files))
  target.value = ''
}

function onDrop(event: DragEvent): void {
  dragging.value = false
  const dropped = event.dataTransfer?.files
  if (dropped?.length) emit('upload', Array.from(dropped))
}
</script>

<template>
  <aside class="sidebar">
    <div class="brand">
      <div class="brand-mark"></div>
      <div>
        <div class="brand-title">数据分析沙箱</div>
        <div class="brand-sub">Docker 隔离 · 代码即分析</div>
      </div>
    </div>

    <div class="sidebar-scroll">
      <div class="section-title">数据文件</div>
      <div
        class="dropzone"
        :class="{ dragging, disabled }"
        role="button"
        :tabindex="disabled ? -1 : 0"
        @click="disabled ? undefined : pick()"
        @keydown.enter="disabled ? undefined : pick()"
        @dragover.prevent="dragging = !disabled"
        @dragleave="dragging = false"
        @drop.prevent="disabled ? undefined : onDrop($event)"
      >
        <strong>{{ disabled ? '会话准备中…' : '上传数据文件' }}</strong>
        <span>Excel / CSV / JSON / Parquet</span>
      </div>
      <input
        ref="input"
        type="file"
        hidden
        multiple
        accept=".csv,.tsv,.xlsx,.xls,.json,.jsonl,.parquet"
        @change="onChange"
      />

      <div class="file-list" style="margin-top: 10px">
        <div v-for="file in files" :key="file.name" class="file-item">
          <span class="file-dot"></span>
          <span class="file-name" :title="file.name">{{ file.name }}</span>
          <span class="file-size">{{ file.size_human }}</span>
        </div>
        <div v-if="!files.length" class="empty-hint">还没有文件，先上传一份数据。</div>
      </div>
    </div>

    <div class="sidebar-footer">
      <button class="btn" :disabled="busy || disabled" @click="emit('new-session')">新建会话</button>
      <div class="facts">
        容器断网运行 · 每次会话独立<br />
        执行超时 90s · 变量跨轮保留
      </div>
    </div>
  </aside>
</template>
