<script setup lang="ts">
import { ref } from 'vue'

import type { SessionSummary } from '@/types'

defineProps<{
  sessions: SessionSummary[]
  currentId: string
  busy: boolean
  disabled: boolean
  /** 登录用户名；登录未启用时为 null，不渲染用户行（ADR-024） */
  username: string | null
}>()

const emit = defineEmits<{
  'new-session': []
  select: [id: string]
  delete: [id: string]
  logout: []
}>()

/** 二次确认不用 window.confirm：原生弹窗在深色界面里割裂，也会被部分宿主拦掉 */
const pendingDelete = ref('')

/** 今天只显示时间，跨天的显示月/日——列表短，没必要上完整日期。 */
function timeLabel(item: SessionSummary): string {
  const raw = item.updated_at || item.created_at
  if (!raw) return ''
  const date = new Date(raw)
  if (Number.isNaN(date.getTime())) return ''
  if (date.toDateString() === new Date().toDateString()) {
    return date.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' })
  }
  return `${date.getMonth() + 1}/${date.getDate()}`
}

function metaLabel(item: SessionSummary): string {
  const parts = [timeLabel(item)]
  if (item.turns) parts.push(`${item.turns} 轮`)
  return parts.filter(Boolean).join(' · ')
}

function onKey(event: KeyboardEvent, id: string): void {
  if (event.key !== 'Enter' && event.key !== ' ') return
  event.preventDefault()
  emit('select', id)
}

function confirmDelete(): void {
  const id = pendingDelete.value
  pendingDelete.value = ''
  if (id) emit('delete', id)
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

    <button class="btn btn-block" :disabled="busy || disabled" @click="emit('new-session')">
      新建会话
    </button>

    <!-- 会话列表：标题取自首个提问，点一下回到那轮对话 -->
    <div class="session-list">
      <div
        v-for="item in sessions"
        :key="item.id"
        class="session-item"
        :class="{ active: item.id === currentId, confirming: pendingDelete === item.id }"
        role="button"
        tabindex="0"
        @click="emit('select', item.id)"
        @keydown="onKey($event, item.id)"
        @mouseleave="pendingDelete = ''"
      >
        <div v-if="pendingDelete === item.id" class="session-confirm">
          <span>删除后无法恢复</span>
          <button type="button" class="link-danger" @click.stop="confirmDelete">删除</button>
          <button type="button" class="link-muted" @click.stop="pendingDelete = ''">取消</button>
        </div>

        <template v-else>
          <div class="session-body">
            <div class="session-title" :title="item.title">{{ item.title }}</div>
            <div class="session-meta">{{ metaLabel(item) }}</div>
          </div>
          <button
            class="session-del"
            type="button"
            title="删除会话"
            :disabled="busy"
            @click.stop="pendingDelete = item.id"
          >
            ×
          </button>
        </template>
      </div>
      <div v-if="!sessions.length" class="session-empty">还没有会话，先问一句试试。</div>
    </div>

    <div v-if="username" class="user-row">
      <span class="user-name" :title="username">{{ username }}</span>
      <button type="button" class="link-muted" @click="emit('logout')">退出</button>
    </div>

    <div class="facts">
      容器断网运行 · 每个会话独立<br />
      执行超时 90s · 变量跨轮保留
    </div>
  </aside>
</template>
