<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'

import {
  ApiError,
  createSession,
  deleteFile,
  deleteSession,
  getAuthState,
  listFiles,
  listSessions,
  loadTranscript,
  logout,
  openSession,
  sendMessage,
  uploadFile,
} from './api'
import ChatMessage from './components/ChatMessage.vue'
import LoginView from './components/LoginView.vue'
import Sidebar from './components/Sidebar.vue'
import type {
  ArtifactItem,
  AuthState,
  ChatMessage as ChatMessageType,
  FileItem,
  ReasoningBlock,
  SessionInfo,
  SessionSummary,
  StreamEvent,
  ToolStep,
} from './types'

const SUGGESTIONS = ['各区域销售额排名如何？', '6 月有没有异常？', '只看华南，画月度趋势图']

/** 思考正文的展示上限：只影响界面，字数统计仍按全量累加 */
const REASONING_LIMIT = 8000

const session = ref<SessionInfo | null>(null)
const sessions = ref<SessionSummary[]>([])
const files = ref<FileItem[]>([])
const messages = ref<ChatMessageType[]>([])
const busy = ref(false)
const booting = ref(true)
const bootError = ref('')
const fileError = ref('')
const input = ref('')
const elapsed = ref(0)
// 登录状态：禁用时全程不出现登录页，行为与加登录之前完全一致
const auth = ref<AuthState>({ enabled: false, username: null, register_open: false })
const showLogin = ref(false)
const scroller = ref<HTMLElement | null>(null)
const content = ref<HTMLElement | null>(null)
const composer = ref<HTMLTextAreaElement | null>(null)
// 上传入口在输入框内：拖拽高亮、隐藏的 file input、正在移除的文件名
const dragging = ref(false)
const attachInput = ref<HTMLInputElement | null>(null)
const removing = ref('')
// 切换会话期间禁用发送/上传：避免消息或文件落到切换前的会话
const switching = ref(false)
// 会话切换的请求序号：快速点 A→B 时只允许最后一次激活写状态
let activationSeq = 0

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

const ready = computed(() => Boolean(session.value) && !bootError.value && !switching.value)
const canSend = computed(() => ready.value && !busy.value && input.value.trim().length > 0)
const currentTitle = computed(
  () => sessions.value.find((item) => item.id === session.value?.id)?.title || '新会话',
)

/** 侧栏列表：当前的空会话服务端不返回，这里补一条，否则刚点"新建"就看不到自己在哪儿。 */
const sidebarSessions = computed<SessionSummary[]>(() => {
  const id = session.value?.id
  if (!id || sessions.value.some((item) => item.id === id)) return sessions.value
  return [
    {
      id,
      title: '新会话',
      turns: 0,
      files: files.value.length,
      created_at: '',
      updated_at: '',
      live: true,
    },
    ...sessions.value,
  ]
})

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

/** 401 = 未登录/登录态过期：切回登录页，而不是当业务错误展示。返回是否已处理。 */
function guardAuth(error: unknown): boolean {
  if (error instanceof ApiError && error.status === 401) {
    showLogin.value = true
    busy.value = false
    stopTimer()
    return true
  }
  return false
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
    const state = await getAuthState()
    auth.value = state
    if (state.enabled && !state.username) {
      // 登录启用且没有有效 cookie：停在登录页，不发任何会话请求
      showLogin.value = true
      return
    }
    showLogin.value = false
    await refreshSessions()
    // 接着上次：有历史就进最近一个，省得每刷一次页面就多一个空会话
    const latest = sessions.value[0]
    if (latest) await activate(latest.id)
    else await startNewSession()
  } catch (error) {
    if (guardAuth(error)) return
    bootError.value = messageOf(error)
  } finally {
    booting.value = false
    if (!showLogin.value) {
      await nextTick()
      composer.value?.focus()
    }
  }
  if (!showLogin.value) await scrollToBottom()
}

/** 登录成功后重走一遍启动流程：拉会话列表、恢复最近一个会话 */
async function onLoggedIn(username: string): Promise<void> {
  auth.value = { ...auth.value, username }
  showLogin.value = false
  bootError.value = ''
  await bootstrap()
}

async function onLogout(): Promise<void> {
  try {
    await logout()
  } catch {
    // 网络失败也继续本地登出：cookie 过期后服务端本来就认不出，界面不该卡着
  }
  auth.value = { ...auth.value, username: null }
  session.value = null
  sessions.value = []
  messages.value = []
  files.value = []
  fileError.value = ''
  bootError.value = ''
  showLogin.value = true
}

async function refreshSessions(): Promise<void> {
  const data = await listSessions()
  sessions.value = data.sessions
}

/** 新建一个空会话；旧会话原样留在列表里，不再删除。 */
async function startNewSession(): Promise<void> {
  const seq = ++activationSeq
  switching.value = true
  try {
    const info = await createSession()
    if (seq !== activationSeq) return
    session.value = info
    messages.value = []
    files.value = []
    fileError.value = ''
    await refreshSessions()
  } finally {
    if (seq === activationSeq) switching.value = false
  }
}

/** 打开一个会话：恢复服务端上下文 + 回看落盘的问答 + 取回文件与产物。 */
async function activate(id: string): Promise<void> {
  const seq = ++activationSeq
  switching.value = true
  try {
    // 先并发取完再原子赋值：失败时界面停在旧会话，不会出现“id 是新的、文件是旧的”
    const info = await openSession(id)
    const [transcript, data] = await Promise.all([loadTranscript(id), listFiles(id)])
    if (seq !== activationSeq) return

    session.value = info
    fileError.value = ''
    files.value = data.files
    messages.value = transcript.messages.map((item) => ({
      id: `${id}-${item.id}`,
      role: item.role,
      content: item.content,
      tools: (item.tools ?? []).map((step) => ({
        ...step,
        id: `${id}-${item.id}-${step.id}`,
        running: false,
      })),
      artifacts: [],
      pending: false,
    }))
    attachArtifacts(messages.value, data.artifacts)

    const missing = data.files.filter((file) => file.available === false)
    if (missing.length) {
      fileError.value = `${missing.map((file) => file.name).join('、')} 已丢失，请重新上传`
    }
    await scrollToBottom()
  } finally {
    if (seq === activationSeq) switching.value = false
  }
}

/** 还原的问答里没有产物事件，按正文里的 [[chart:名字]] 把图挂回去。 */
function attachArtifacts(list: ChatMessageType[], items: ArtifactItem[]): void {
  const used = new Set<string>()
  const key = (name: string): string =>
    (name.split('/').pop() ?? name)
      .replace(/\.chart\.json$/i, '')
      .replace(/\.[a-z0-9]+$/i, '')
      .toLowerCase()

  for (const message of list) {
    if (message.role !== 'assistant') continue
    for (const match of message.content.matchAll(/\[\[(?:chart|artifact):\s*([^\]\n]+?)\s*\]\]/gi)) {
      const found = items.find((item) => !used.has(item.url) && key(item.name) === key(match[1]))
      if (found) {
        message.artifacts.push(found)
        used.add(found.url)
      }
    }
  }
  const rest = items.filter((item) => !used.has(item.url))
  const last = [...list].reverse().find((message) => message.role === 'assistant')
  if (last) last.artifacts.push(...rest)
}

async function onSelectSession(id: string): Promise<void> {
  if (busy.value || !ready.value || id === session.value?.id) return
  try {
    await activate(id)
  } catch (error) {
    if (guardAuth(error)) return
    fileError.value = messageOf(error)
    return
  }
  composer.value?.focus()
}

async function onDeleteSession(id: string): Promise<void> {
  if (busy.value) return
  try {
    await deleteSession(id)
  } catch (error) {
    if (guardAuth(error)) return
    fileError.value = messageOf(error)
    return
  }
  const wasCurrent = session.value?.id === id
  await refreshSessions()
  if (!wasCurrent) return

  session.value = null
  messages.value = []
  files.value = []
  const next = sessions.value[0]
  if (next) await activate(next.id)
  else await startNewSession()
}

async function refreshFiles(expectedId?: string): Promise<void> {
  const id = session.value?.id
  if (!id) return
  if (expectedId !== undefined && expectedId !== id) return
  const data = await listFiles(id)
  // 请求期间可能已经切到别的会话：过期响应不能覆盖当前 chip
  if (session.value?.id !== id) return
  files.value = data.files
}

async function onUpload(list: File[]): Promise<void> {
  const target = session.value
  if (!target) return
  // 捕获发起时的会话：上传途中切走，响应也不能写进新会话的 chip
  const id = target.id
  fileError.value = ''
  for (const file of list) {
    try {
      const item = await uploadFile(id, file)
      if (session.value?.id !== id) continue
      if (!files.value.some((existing) => existing.name === item.name)) files.value.push(item)
    } catch (error) {
      if (guardAuth(error)) return
      if (session.value?.id === id) fileError.value = `${file.name}：${messageOf(error)}`
    }
  }
  if (session.value?.id === id) {
    try {
      await refreshFiles(id)
    } catch (error) {
      if (!guardAuth(error)) fileError.value = messageOf(error)
    }
  }
}

function pickFile(): void {
  attachInput.value?.click()
}

function onAttachChange(event: Event): void {
  const target = event.target as HTMLInputElement
  if (target.files?.length) void onUpload(Array.from(target.files))
  target.value = '' // 允许重复选择同一个文件
}

function onDragOver(event: DragEvent): void {
  if (!ready.value) return
  event.preventDefault()
  dragging.value = true
}

function onDragLeave(event: DragEvent): void {
  // 光标在输入框内部的子元素之间移动也会触发 dragleave，直接关掉会闪
  const next = event.relatedTarget as Node | null
  if (next && (event.currentTarget as HTMLElement).contains(next)) return
  dragging.value = false
}

function onDrop(event: DragEvent): void {
  dragging.value = false
  if (!ready.value) return
  const dropped = event.dataTransfer?.files
  if (dropped?.length) void onUpload(Array.from(dropped))
}

async function onRemoveFile(name: string): Promise<void> {
  const target = session.value
  if (!target || busy.value || removing.value) return
  const id = target.id
  fileError.value = ''
  removing.value = name
  try {
    await deleteFile(id, name)
    if (session.value?.id === id) {
      files.value = files.value.filter((item) => item.name !== name)
    }
  } catch (error) {
    if (guardAuth(error)) return
    if (session.value?.id === id) fileError.value = `${name}：${messageOf(error)}`
  } finally {
    removing.value = ''
  }
}

async function onNewSession(): Promise<void> {
  if (busy.value) return
  // 已经在一个空会话里：不重复建，避免列表被"还没有对话"的壳塞满
  if (session.value && !messages.value.length && !files.value.length) {
    composer.value?.focus()
    return
  }
  try {
    await startNewSession()
  } catch (error) {
    if (!guardAuth(error)) fileError.value = messageOf(error)
  }
  composer.value?.focus()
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
    case 'partial':
      // 撞步数上限：产物已经在 artifact 事件里推过了，这里只补"没跑完"的说明。
      // 与 error 分开渲染：网关报错是失败，任务太长撞预算只是未完成
      resetTokenBuffer()
      target.streamingCode = undefined
      settleReasoning(target)
      target.content = event.content
      target.partial = {
        reason: event.reason,
        executions: event.executions,
        files: event.files,
      }
      target.hint = event.hint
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
    assistant.error = guardAuth(error) ? '登录已过期，请重新登录' : messageOf(error)
  } finally {
    assistant.pending = false
    busy.value = false
    stopTimer()
    // 首轮结束后标题才定下来，刷新列表让侧栏显示真实标题
    if (!showLogin.value) void refreshSessions().catch(() => {})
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
  // 关标签页不再删会话：历史要留着，容器租约会由池的空闲回收处理
})
</script>

<template>
  <LoginView
    v-if="showLogin"
    :register-open="auth.register_open"
    @logged-in="onLoggedIn"
  />
  <div v-else class="app">
    <Sidebar
      :sessions="sidebarSessions"
      :current-id="session?.id ?? ''"
      :busy="busy"
      :disabled="!ready"
      :username="auth.username"
      @new-session="onNewSession"
      @select="onSelectSession"
      @delete="onDeleteSession"
      @logout="onLogout"
    />

    <div class="main">
      <header class="topbar">
        <span class="status-dot" :class="{ off: !ready }"></span>
        <span class="topbar-title" :title="currentTitle">{{ currentTitle }}</span>
        <span class="chip">{{ booting ? '连接中…' : session?.model ?? '未连接' }}</span>
        <span class="topbar-spacer"></span>
        <span v-if="session" class="chip" :title="session.id">{{ session.id }}</span>
      </header>

      <div v-if="bootError" class="banner">
        <span>无法连接后端：{{ bootError }}</span>
        <button class="btn" @click="bootstrap">重试</button>
      </div>

      <div ref="scroller" class="messages" @scroll.passive="onScroll">
        <div v-if="!messages.length" ref="content" class="empty">
          <div class="empty-mark">∑</div>
          <h2>把数据交给沙箱，让模型算给你看</h2>
          <p>在下方输入框上传 Excel / CSV / JSON，用自然语言提问；每个数字都能追到一段可复现的代码。</p>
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
        <div v-if="fileError" class="error-box composer-error">{{ fileError }}</div>
        <div
          class="composer-inner"
          :class="{ dragging }"
          @dragover="onDragOver"
          @dragleave="onDragLeave"
          @drop.prevent="onDrop"
        >
          <!-- 附件行：文件清单跟着这次提问走，不再占侧栏 -->
          <div v-if="files.length" class="attach-row">
            <div
              v-for="file in files"
              :key="file.name"
              :class="['attach-chip', { missing: file.available === false }]"
            >
              <svg
                class="attach-icon"
                viewBox="0 0 24 24"
                fill="none"
                stroke="currentColor"
                stroke-width="1.8"
                stroke-linecap="round"
                stroke-linejoin="round"
                aria-hidden="true"
              >
                <path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z" />
                <path d="M14 3v5h5" />
              </svg>
              <span class="attach-name" :title="file.name">{{ file.name }}</span>
              <span class="attach-size">{{ file.size_human }}</span>
              <span
                v-if="file.available === false"
                class="attach-missing"
                title="服务器上的副本已丢失，请重新上传"
              >
                已丢失
              </span>
              <button
                class="attach-remove"
                type="button"
                title="移除"
                :disabled="busy || !ready || removing === file.name"
                @click="onRemoveFile(file.name)"
              >
                ×
              </button>
            </div>
          </div>
          <input
            ref="attachInput"
            type="file"
            hidden
            multiple
            accept=".csv,.tsv,.xlsx,.xls,.json,.jsonl,.parquet"
            @change="onAttachChange"
          />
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
            <button
              class="icon-btn"
              type="button"
              title="上传数据文件（Excel / CSV / JSON / Parquet）"
              aria-label="上传数据文件"
              :disabled="!ready"
              @click="pickFile"
            >
              <svg
                viewBox="0 0 24 24"
                fill="none"
                stroke="currentColor"
                stroke-width="1.7"
                stroke-linecap="round"
                stroke-linejoin="round"
                aria-hidden="true"
              >
                <path
                  d="M21.4 11.05 12.25 20.2a5.5 5.5 0 0 1-7.78-7.78l9.19-9.19a3.67 3.67 0 1 1 5.19 5.19l-9.2 9.19a1.83 1.83 0 1 1-2.59-2.59l8.49-8.48"
                />
              </svg>
            </button>
            <span class="composer-hint">
              <template v-if="!files.length">支持 Excel / CSV / JSON / Parquet · </template>Enter 发送 · Shift + Enter
              换行
            </span>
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
