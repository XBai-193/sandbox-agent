<script setup lang="ts">
import DOMPurify from 'dompurify'
import { marked } from 'marked'
import { computed, reactive } from 'vue'

import ArtifactCard from './ArtifactCard.vue'
import ReasoningBlock from './ReasoningBlock.vue'
import { highlightPython } from '@/highlight'
import type { ArtifactItem, ChatMessage, ToolStep } from '@/types'

marked.setOptions({ gfm: true, breaks: true })

const props = defineProps<{ message: ChatMessage }>()

const PREVIEW_LINES = 12
const OUTPUT_PREVIEW_LINES = 8

const TOOL_LABELS: Record<string, string> = {
  run_python: '执行代码',
  inspect_data_file: '查看结构',
  list_data_files: '列出文件',
  ch_list_tables: '查看库表',
  ch_query: '查询数据库',
  ch_export_query: '导出数据',
}

const expanded = reactive(new Set<string>())
const expandedOutput = reactive(new Set<string>())

function toolLabel(name: string): string {
  return TOOL_LABELS[name] ?? name
}

function lineCount(step: ToolStep): number {
  return (step.code ?? '').split('\n').length
}

function outputLines(step: ToolStep): string[] {
  return (step.output ?? '').split('\n')
}

function toggle(id: string): void {
  if (expanded.has(id)) expanded.delete(id)
  else expanded.add(id)
}

function toggleOutput(id: string): void {
  if (expandedOutput.has(id)) expandedOutput.delete(id)
  else expandedOutput.add(id)
}

function codeHtml(step: ToolStep): string {
  const code = step.code ?? ''
  const lines = code.split('\n')
  const visible =
    expanded.has(step.id) || lines.length <= PREVIEW_LINES ? code : lines.slice(0, PREVIEW_LINES).join('\n')
  return highlightPython(visible)
}

function visibleOutput(step: ToolStep): string {
  const lines = outputLines(step)
  if (expandedOutput.has(step.id) || lines.length <= OUTPUT_PREVIEW_LINES) return lines.join('\n')
  return lines.slice(0, OUTPUT_PREVIEW_LINES).join('\n')
}

function displaySummary(step: ToolStep): string {
  // 去掉 "[执行 #3]" / "[ch_query]" 这类前缀，只留状态说明
  return (step.summary ?? '').replace(/^\[[^\]]+\]\s*/, '')
}

/**
 * 正文里的图表占位符：``[[chart:文件名]]``，独占一段。
 * 已渲染成 HTML 之后再切分，这样列表、表格、引用块的结构不会被拆坏。
 */
const CHART_SLOT = /(?:<p>\s*)?\[\[(?:chart|artifact):\s*([^\]\n<]+?)\s*\]\](?:\s*<\/p>)?/gi

interface Segment {
  html?: string
  artifact?: ArtifactItem
  missing?: string
}

function baseName(name: string): string {
  return name.split('/').pop() ?? name
}

/** 模型可能写全名、只写主名或漏掉扩展名，统一按"去扩展名的小写 basename"比对。 */
function artifactKey(name: string): string {
  return baseName(name)
    .replace(/\.chart\.json$/i, '')
    .replace(/\.[a-z0-9]+$/i, '')
    .toLowerCase()
}

const allArtifacts = computed<ArtifactItem[]>(() => [
  ...props.message.tools.flatMap((step) => step.artifacts ?? []),
  ...props.message.artifacts,
])

function findArtifact(raw: string): ArtifactItem | undefined {
  const wanted = raw.trim()
  const key = artifactKey(wanted)
  return allArtifacts.value.find(
    (item) =>
      item.name === wanted || baseName(item.name) === wanted || artifactKey(item.name) === key,
  )
}

function pushText(out: Segment[], chunk: string): void {
  if (!chunk.trim()) return
  const clean = DOMPurify.sanitize(chunk)
  const text = clean.replace(/<[^>]*>/g, '').trim()
  if (text || /<(img|table|pre|hr|svg)/i.test(clean)) out.push({ html: clean })
}

/** 把正文切成"文字 / 图"交替的片段：图就落在它支撑的那段结论后面。 */
const segments = computed<Segment[]>(() => {
  const source = props.message.content
  if (!source) return []
  const html = marked.parse(source, { async: false }) as string
  const out: Segment[] = []
  let cursor = 0
  for (const match of html.matchAll(CHART_SLOT)) {
    const start = match.index ?? 0
    pushText(out, html.slice(cursor, start))
    const artifact = findArtifact(match[1])
    out.push(artifact ? { artifact } : { missing: match[1].trim() })
    cursor = start + match[0].length
  }
  pushText(out, html.slice(cursor))
  return out
})

/** 正文已经引用过的图，不再重复出现在工具步骤或消息底部。 */
const cited = computed(
  () =>
    new Set(
      segments.value
        .map((segment) => segment.artifact?.url)
        .filter((url): url is string => Boolean(url)),
    ),
)

function stepArtifacts(step: ToolStep): ArtifactItem[] {
  return (step.artifacts ?? []).filter((item) => !cited.value.has(item.url))
}

const looseArtifacts = computed(() =>
  props.message.artifacts.filter((item) => !cited.value.has(item.url)),
)

const streamingHtml = computed(() => highlightPython(props.message.streamingCode ?? ''))

const hasRunningTool = computed(() => props.message.tools.some((step) => step.running))

// 有代码在生成/执行时，代码块自己会显示状态，不再重复一句"正在分析"
// 有思考内容时由思考面板承担"正在想"的反馈，避免两个转圈叠在一起
const showThinking = computed(
  () =>
    props.message.pending &&
    !props.message.content &&
    !props.message.streamingCode &&
    !hasRunningTool.value &&
    !props.message.pendingReasoning &&
    !props.message.trailingReasoning,
)
</script>

<template>
  <div class="msg" :class="message.role === 'user' ? 'msg-user' : ''">
    <template v-if="message.role === 'user'">
      <div class="bubble-user">{{ message.content }}</div>
    </template>

    <template v-else>
      <div class="msg-head">
        <span>分析助手</span>
        <span v-if="message.partial" class="badge-partial" title="撞单轮步数上限，本轮没跑完">
          本轮未完成
        </span>
        <span v-if="message.executions !== undefined">· {{ message.executions }} 次执行</span>
        <span v-if="message.elapsed">· {{ message.elapsed.toFixed(1) }}s</span>
      </div>

      <div class="assistant-body" :class="{ 'is-error': message.error }">
        <div v-if="message.tools.length" class="toolbar-steps">
          <div
            v-for="step in message.tools"
            :key="step.id"
            class="tool-step"
            :class="{
              running: step.running,
              done: !step.running && step.ok,
              failed: !step.running && step.ok === false,
            }"
          >
            <!-- 模型为什么走这一步：贴在该步骤顶部，默认收起 -->
            <ReasoningBlock v-if="step.reasoning" :block="step.reasoning" />

            <div v-if="step.narration" class="tool-narration">{{ step.narration }}</div>

            <div class="tool-line">
              <span class="dot"></span>
              <span class="name">{{ toolLabel(step.name) }}</span>
              <span v-if="step.purpose" class="purpose">{{ step.purpose }}</span>
              <span v-else-if="step.target" class="purpose">{{ step.target }}</span>
              <span class="status">{{ step.running ? '运行中…' : displaySummary(step) }}</span>
            </div>

            <div v-if="step.sql" class="code">
              <div class="code-head"><span>sql</span></div>
              <pre><code class="plain">{{ step.sql }}</code></pre>
            </div>

            <div v-if="step.code" class="code">
              <div class="code-head">
                <span>python</span>
                <button v-if="lineCount(step) > PREVIEW_LINES" class="link" @click="toggle(step.id)">
                  {{ expanded.has(step.id) ? '收起' : `展开 ${lineCount(step)} 行` }}
                </button>
              </div>
              <pre><code v-html="codeHtml(step)"></code></pre>
              <div v-if="step.running" class="code-running">
                <span class="spinner"></span>
                <span>沙箱执行中</span>
              </div>
            </div>

            <!-- 工具返回的完整文本：每个步骤保留自己的输出，下一次调用不会覆盖它 -->
            <div v-if="step.output" class="code tool-output">
              <div class="code-head">
                <span>输出</span>
                <button
                  v-if="outputLines(step).length > OUTPUT_PREVIEW_LINES"
                  class="link"
                  @click="toggleOutput(step.id)"
                >
                  {{
                    expandedOutput.has(step.id)
                      ? '收起'
                      : `展开 ${outputLines(step).length} 行`
                  }}
                </button>
              </div>
              <pre><code class="plain">{{ visibleOutput(step) }}</code></pre>
            </div>

            <!-- 这次执行产出的图/文件：正文没引用时才在这里兜底显示 -->
            <div v-if="stepArtifacts(step).length" class="step-artifacts">
              <ArtifactCard
                v-for="artifact in stepArtifacts(step)"
                :key="artifact.url"
                :artifact="artifact"
              />
            </div>
          </div>
        </div>

        <!-- 工具之间的新思考：先显示在上一段执行之后，下一次工具调用时再归入该步骤 -->
        <ReasoningBlock
          v-if="message.pendingReasoning"
          :block="message.pendingReasoning"
          :live="
            message.pendingReasoning.live &&
            !message.content &&
            !message.streamingCode &&
            !hasRunningTool
          "
        />

        <!-- 模型正在生成下一个工具调用的代码：排在已有步骤之后，保持时间顺序 -->
        <div v-if="message.streamingCode" class="tool-step running">
          <div class="tool-line">
            <span class="dot"></span>
            <span class="name">生成代码</span>
            <span class="status">生成中…</span>
          </div>
          <div class="code">
            <div class="code-head"><span>python</span></div>
            <pre><code v-html="streamingHtml"></code></pre>
          </div>
        </div>

        <div v-if="showThinking" class="thinking">
          <span class="spinner"></span>
          <span v-if="message.queued">
            沙箱排队中（已等 {{ Math.round(message.queued.waited) }}s，{{ message.queued.inUse }}/{{ message.queued.max }} 占用）…
          </span>
          <span v-else>正在分析数据，模型会先看结构再计算…</span>
        </div>

        <!-- 最后一段思考：落在最终回答之前，而不是回到消息顶部 -->
        <ReasoningBlock v-if="message.trailingReasoning" :block="message.trailingReasoning" />

        <!-- 正文按 [[chart:...]] 占位符切成片段：图紧跟它支撑的那段结论 -->
        <template v-if="message.content">
          <template v-for="(segment, index) in segments" :key="index">
            <div v-if="segment.html" class="md" v-html="segment.html"></div>
            <div v-else-if="segment.artifact" class="md-artifact">
              <ArtifactCard :artifact="segment.artifact" />
            </div>
            <div v-else class="md-missing">图表「{{ segment.missing }}」未找到</div>
          </template>
        </template>

        <div v-if="message.error" class="error-box" :style="message.content ? 'margin-top: 10px' : ''">
          {{ message.error }}
          <div v-if="message.hint" class="error-hint">{{ message.hint }}</div>
        </div>

        <!-- 正文没引用的产物（含轮末补发）落在这里，避免丢失 -->
        <div v-if="looseArtifacts.length" class="artifacts">
          <ArtifactCard v-for="artifact in looseArtifacts" :key="artifact.url" :artifact="artifact" />
        </div>
      </div>
    </template>
  </div>
</template>
