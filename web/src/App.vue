<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'

import { createSession, deleteSession, listFiles, sendMessage, uploadFile } from './api'
import ChatMessage from './components/ChatMessage.vue'
import Sidebar from './components/Sidebar.vue'
import type {
  ArtifactItem,
  ChatMessage as ChatMessageType,
  FileItem,
  ReasoningBlock,
  SessionInfo,
  StreamEvent,
} from './types'

const SUGGESTIONS = ['各区域销售额排名如何？', '6 月有没有异常？', '只看华南，画月度趋势图']

/** 思考正文的展示上限：只影响界面，字数统计仍按全量累加 */
const REASONING_LIMIT = 8000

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

/** 把缓冲里的 token 立刻落到正文，再清空计时器。
 *
 * 工具调用紧跟在一次生成之后到达，此时最后 ≤60ms 的 token 还在 buffer 里；
 * 直接 resetTokenBuffer() 会把它们丢掉，正文看起来就是空的。
 */
function flushTokenBuffer(target: ChatMessageType): void {
  if (tokenBuffer) {
    target.content += tokenBuffer
    tokenBuffer = ''
  }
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

/**
 * 思考按到达位置分段：工具调用会把当前段"钉"到该步骤上，之后的新思考另起一块。
 * 这样界面上看到的是"想一下 → 做一步 → 再想一下"，而不是整轮思考堆在顶部。
 */
function appendReasoning(target: ChatMessageType, text: string): void {
  target.queued = undefined
  let block = target.pendingReasoning
  if (!block) {
    block = { id: uid(), text: '', chars: 0, live: true }
    target.pendingReasoning = block
  }
  block.live = true
  block.chars += text.length
  const room = REASONING_LIMIT - block.text.length
  if (room > 0) block.text += text.slice(0, room)
}

/** 收轮时把最后一段思考从"进行中"转为"正文之前"的固定块。 */
function settleReasoning(target: ChatMessageType): void {
  const block: ReasoningBlock | undefined = target.pendingReasoning
  if (!block) return
  block.live = false
  target.pendingReasoning = undefined
  if (!target.trailingReasoning) {
    target.trailingReasoning = block
    return
  }
  const tail = target.trailingReasoning
  tail.chars += block.chars
  const room = REASONING_LIMIT - tail.text.length
  if (room > 0) tail.text += block.text.slice(0, room)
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

function hasArtifact(target: ChatMessageType, name: string): boolean {
  if (target.artifacts.some((item) => item.name === name)) return true
  return target.tools.some((step) => (step.artifacts ?? []).some((item) => item.name === name))
}

function applyEvent(target: ChatMessageType, event: StreamEvent): void {
  switch (event.type) {
    case 'queued':
      // 池满等待：只是提示，不改变消息状态机
      target.queued = { waited: event.waited_s, inUse: event.in_use, max: event.max }
      break
    case 'token':
      target.queued = undefined
      pushToken(target, event.text)
      return
    case 'reasoning':
      // 思考只作展示：服务端不写轨迹；每个连续片段独立成块，限长避免撑爆 DOM
      appendReasoning(target, event.text)
      break
    case 'code':
      target.streamingCode = event.code
      break
    case 'tool_start':
      target.queued = undefined
      // 模型调用工具前说的话要留住：直接清空会让"我先看下表结构"这类
      // 过程说明凭空消失，用户会以为内容被下一次调用吞掉了。
      // 先把缓冲刷进正文，再把这段话挂到即将插入的步骤上。
      flushTokenBuffer(target)
      if (target.pendingReasoning) target.pendingReasoning.live = false
      target.tools.push({
        id: event.id,
        name: event.name,
        code: event.code,
        sql: event.sql,
        purpose: event.purpose,
        target: event.target,
        narration: target.content.trim() || undefined,
        reasoning: target.pendingReasoning,
        running: true,
      })
      target.pendingReasoning = undefined
      target.content = ''
      target.streamingCode = undefined
      break
    case 'tool_end': {
      // 用 run_id 精确匹配：模型可能并行发起多个工具调用
      const step =
        target.tools.find((item) => item.id === event.id && item.running) ??
        [...target.tools].reverse().find((item) => item.running)
      if (step) {
        step.running = false
        step.summary = event.summary
        step.output = event.output
        step.ok = event.ok
      }
      break
    }
    case 'artifact': {
      // 即时推送与轮末补发可能重复，按 name 去重（步骤内与底部兜底一起查）
      if (hasArtifact(target, event.name)) break
      const item: ArtifactItem = {
        name: event.name,
        url: event.url,
        size: event.size,
        kind: event.kind as 'chart' | 'image' | 'file' | undefined,
      }
      // 产物是"这次执行"的副产物：artifact 事件早于 tool_end 到达，
      // 此刻还在跑的步骤就是它的生产者。挂到该步骤下，图便紧跟在
      // "代码 → 输出"之后出现，而不是被后到的正文顶到消息最末尾。
      const producer = [...target.tools].reverse().find((step) => step.running)
      if (producer) {
        if (!producer.artifacts) producer.artifacts = []
        producer.artifacts.push(item)
      } else {
        // 轮末补发或找不到归属：仍落在消息底部，至少不会丢
        target.artifacts.push(item)
      }
      break
    }
    case 'message':
      // 以服务端的最终文本为准，冲掉流式期间可能累积的偏差
      resetTokenBuffer()
      target.streamingCode = undefined
      settleReasoning(target)
      target.content = event.content
      break
    case 'error':
      resetTokenBuffer()
      target.streamingCode = undefined
      settleReasoning(target)
      target.error = event.message
      target.hint = event.hint
      break
    case 'done':
      resetTokenBuffer()
      settleReasoning(target)
      target.queued = undefined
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
