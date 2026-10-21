<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'

import { createSession, deleteSession, listFiles, sendMessage, uploadFile } from './api'
import ChatMessage from './components/ChatMessage.vue'
import Sidebar from './components/Sidebar.vue'
import type { ChatMessage as ChatMessageType, FileItem, SessionInfo, StreamEvent } from './types'

const SUGGESTIONS = ['各区域销售额排名如何？', '6 月有没有异常？', '只看华南，画月度趋势图']

const session = ref<SessionInfo | null>(null)
const files = ref<FileItem[]>([])
const messages = ref<ChatMessageType[]>([])
const busy = ref(false)
const booting = ref(true)
const bootError = ref('')
const fileError = ref('')
const input = ref('')
const elapsed = ref(0)
const scroller = ref<HTMLElement | null>(null)
const content = ref<HTMLElement | null>(null)
const composer = ref<HTMLTextAreaElement | null>(null)

let timer: number | undefined
let observer: ResizeObserver | undefined
// 用户是否处在"跟随底部"状态：只有手动上滚才关闭，图片撑高时据此继续贴底
let followBottom = true

// token 冲刷：逐字更新 Markdown 会导致每个 token 重排一次，这里按 60ms 合并
let tokenBuffer = ''
let flushTimer: number | undefined

function resetTokenBuffer(): void {
  tokenBuffer = ''
  if (flushTimer !== undefined) {
    clearTimeout(flushTimer)
    flushTimer = undefined
  }
}

function pushToken(target: ChatMessageType, text: string): void {
  tokenBuffer += text
  if (flushTimer !== undefined) return
  flushTimer = window.setTimeout(() => {
    if (tokenBuffer) {
      target.content += tokenBuffer
      tokenBuffer = ''
    }
    flushTimer = undefined
    void scrollToBottom()
  }, 60)
}

const ready = computed(() => Boolean(session.value) && !bootError.value)
const canSend = computed(() => ready.value && !busy.value && input.value.trim().length > 0)

function uid(): string {
  return Math.random().toString(36).slice(2, 10)
}

function messageOf(error: unknown): string {
  return error instanceof Error ? error.message : String(error)
}

async function scrollToBottom(): Promise<void> {
  await nextTick()
  const element = scroller.value
  if (element) {
    followBottom = true
    element.scrollTop = element.scrollHeight
  }
}

function nearBottom(): boolean {
  const element = scroller.value
  if (!element) return true
  return element.scrollHeight - element.scrollTop - element.clientHeight < 140
}

function onScroll(): void {
  followBottom = nearBottom()
}

/** 图片、表格渲染完才会撑高内容，靠 observer 把视口跟到底部。 */
function watchContent(): void {
  observer?.disconnect()
  if (content.value) observer?.observe(content.value)
}

async function bootstrap(): Promise<void> {
  booting.value = true
  bootError.value = ''
  try {
    session.value = await createSession()
    await refreshFiles()
  } catch (error) {
    bootError.value = messageOf(error)
  } finally {
    booting.value = false
  }
  await scrollToBottom()
}

async function refreshFiles(): Promise<void> {
  if (!session.value) return
  const data = await listFiles(session.value.id)
  files.value = data.files
}

async function onUpload(list: File[]): Promise<void> {
  if (!session.value) return
  fileError.value = ''
  for (const file of list) {
    try {
      const item = await uploadFile(session.value.id, file)
      if (!files.value.some((existing) => existing.name === item.name)) files.value.push(item)
    } catch (error) {
      fileError.value = `${file.name}：${messageOf(error)}`
    }
  }
}

async function onNewSession(): Promise<void> {
  if (busy.value) return
  const current = session.value
  session.value = null
  messages.value = []
  files.value = []
  if (current) {
    try {
      await deleteSession(current.id)
    } catch {
      /* 会话可能已被回收，忽略 */
    }
  }
  await bootstrap()
}

function startTimer(): void {
  elapsed.value = 0
  timer = window.setInterval(() => {
    elapsed.value += 0.1
  }, 100)
}

function stopTimer(): void {
  if (timer !== undefined) {
    clearInterval(timer)
    timer = undefined
  }
}

function applyEvent(target: ChatMessageType, event: StreamEvent): void {
  switch (event.type) {
    case 'token':
      pushToken(target, event.text)
      return
    case 'code':
      target.streamingCode = event.code
      break
    case 'tool_start':
      // 工具调用前的"我先看看数据"属于过程旁白，最终消息不含它；
      // 这里清掉，避免收尾时正文突然回退一截。
      resetTokenBuffer()
      target.content = ''
      target.streamingCode = undefined
      target.tools.push({
        id: event.id,
        name: event.name,
        code: event.code,
        purpose: event.purpose,
        target: event.target,
        running: true,
      })
      break
    case 'tool_end': {
      // 用 run_id 精确匹配：模型可能并行发起多个工具调用
      const step =
        target.tools.find((item) => item.id === event.id && item.running) ??
        [...target.tools].reverse().find((item) => item.running)
      if (step) {
        step.running = false
        step.summary = event.summary
        step.ok = event.ok
      }
      break
    }
    case 'artifact':
      // 即时推送与轮末补发可能重复，按 name 去重
      if (!target.artifacts.some((item) => item.name === event.name)) {
        target.artifacts.push({
          name: event.name,
          url: event.url,
          size: event.size,
          kind: event.kind as 'chart' | 'image' | 'file' | undefined,
        })
      }
      break
    case 'message':
      // 以服务端的最终文本为准，冲掉流式期间可能累积的偏差
      resetTokenBuffer()
      target.streamingCode = undefined
      target.content = event.content
      break
    case 'error':
      resetTokenBuffer()
      target.streamingCode = undefined
      target.error = event.message
      target.hint = event.hint
      break
    case 'done':
      resetTokenBuffer()
      target.executions = event.executions
      target.elapsed = event.elapsed_s
      break
  }
  void scrollToBottom()
}

async function send(): Promise<void> {
  if (!canSend.value || !session.value) return
  const question = input.value.trim()
  input.value = ''
  resize()

  messages.value.push({
    id: uid(),
    role: 'user',
    content: question,
    tools: [],
    artifacts: [],
    pending: false,
  })
  const assistant = reactive<ChatMessageType>({
    id: uid(),
    role: 'assistant',
    content: '',
    tools: [],
    artifacts: [],
    pending: true,
  })
  messages.value.push(assistant)

  busy.value = true
  startTimer()
  await scrollToBottom()

  try {
    await sendMessage(session.value.id, question, (event) => applyEvent(assistant, event))
  } catch (error) {
    assistant.error = messageOf(error)
  } finally {
    assistant.pending = false
    busy.value = false
    stopTimer()
    void scrollToBottom()
  }
}

function useSuggestion(text: string): void {
  input.value = text
  composer.value?.focus()
  resize()
}

function resize(): void {
  const element = composer.value
  if (!element) return
  element.style.height = 'auto'
  element.style.height = `${Math.min(element.scrollHeight, 160)}px`
}

onMounted(async () => {
  observer = new ResizeObserver(() => {
    if (followBottom) void scrollToBottom()
  })
  watchContent()
  await bootstrap()
  watchContent()
  composer.value?.focus()
})

watch(
  () => messages.value.length,
  async () => {
    await nextTick()
    watchContent()
  },
)

onBeforeUnmount(() => {
  stopTimer()
  observer?.disconnect()
  const current = session.value
  if (current) {
    void fetch(`/api/sessions/${current.id}`, { method: 'DELETE', keepalive: true }).catch(() => {})
  }
})
</script>

<template>
  <div class="app">
    <Sidebar
      :files="files"
      :busy="busy"
      :disabled="!ready"
      @upload="onUpload"
      @new-session="onNewSession"
    />

    <div class="main">
      <header class="topbar">
        <span class="status-dot" :class="{ off: !ready }"></span>
        <span class="topbar-title">数据分析</span>
        <span class="chip">{{ booting ? '连接中…' : session?.model ?? '未连接' }}</span>
        <span class="topbar-spacer"></span>
        <span v-if="session" class="chip" :title="session.id">{{ session.id }}</span>
      </header>

      <div v-if="bootError" class="banner">
        <span>无法连接后端：{{ bootError }}</span>
        <button class="btn" @click="bootstrap">重试</button>
      </div>
      <div v-if="fileError" class="banner">{{ fileError }}</div>

      <div ref="scroller" class="messages" @scroll.passive="onScroll">
        <div v-if="!messages.length" ref="content" class="empty">
          <div class="empty-mark">∑</div>
          <h2>把数据交给沙箱，让模型算给你看</h2>
          <p>上传 Excel / CSV / JSON，用自然语言提问；每个数字都能追到一段可复现的代码。</p>
          <div class="suggestions">
            <button v-for="text in SUGGESTIONS" :key="text" class="suggestion" @click="useSuggestion(text)">
              {{ text }}
            </button>
          </div>
        </div>

        <div v-else ref="content" class="thread">
          <ChatMessage v-for="message in messages" :key="message.id" :message="message" />
        </div>
      </div>

      <div class="composer">
        <div class="composer-inner">
          <textarea
            ref="composer"
            v-model="input"
            rows="2"
            placeholder="问点什么，比如：各区域销售额排名如何？"
            :disabled="!ready"
            @input="resize"
            @keydown.enter.exact.prevent="send"
          ></textarea>
          <div class="composer-actions">
            <span class="composer-hint">Enter 发送 · Shift + Enter 换行</span>
            <span v-if="busy" class="timer">{{ elapsed.toFixed(1) }}s</span>
            <button class="btn btn-primary" :disabled="!canSend" @click="send">
              {{ busy ? '分析中…' : '发送' }}
            </button>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>
