<script setup lang="ts">
import DOMPurify from 'dompurify'
import { marked } from 'marked'
import { computed, reactive } from 'vue'

import ArtifactCard from './ArtifactCard.vue'
import { highlightPython } from '@/highlight'
import type { ChatMessage, ToolStep } from '@/types'

marked.setOptions({ gfm: true, breaks: true })

const props = defineProps<{ message: ChatMessage }>()

const PREVIEW_LINES = 12

const TOOL_LABELS: Record<string, string> = {
  run_python: '执行代码',
  inspect_data_file: '查看结构',
  list_data_files: '列出文件',
}

const expanded = reactive(new Set<string>())

function toolLabel(name: string): string {
  return TOOL_LABELS[name] ?? name
}

function lineCount(step: ToolStep): number {
  return (step.code ?? '').split('\n').length
}

function toggle(id: string): void {
  if (expanded.has(id)) expanded.delete(id)
  else expanded.add(id)
}

function codeHtml(step: ToolStep): string {
  const code = step.code ?? ''
  const lines = code.split('\n')
  const visible =
    expanded.has(step.id) || lines.length <= PREVIEW_LINES ? code : lines.slice(0, PREVIEW_LINES).join('\n')
  return highlightPython(visible)
}

function displaySummary(step: ToolStep): string {
  return (step.summary ?? '').replace(/^\[执行 #\d+\]\s*/, '')
}

const html = computed(() =>
  DOMPurify.sanitize(marked.parse(props.message.content, { async: false }) as string),
)

const streamingHtml = computed(() => highlightPython(props.message.streamingCode ?? ''))

const hasRunningTool = computed(() => props.message.tools.some((step) => step.running))

// 有代码在生成/执行时，代码块自己会显示状态，不再重复一句"正在分析"
const showThinking = computed(
  () =>
    props.message.pending &&
    !props.message.content &&
    !props.message.streamingCode &&
    !hasRunningTool.value,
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
            <div class="tool-line">
              <span class="dot"></span>
              <span class="name">{{ toolLabel(step.name) }}</span>
              <span v-if="step.purpose" class="purpose">{{ step.purpose }}</span>
              <span v-else-if="step.target" class="purpose">{{ step.target }}</span>
              <span class="status">{{ step.running ? '运行中…' : displaySummary(step) }}</span>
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
          </div>
        </div>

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
          <span>正在分析数据，模型会先看结构再计算…</span>
        </div>

        <div v-else-if="message.content" class="md" v-html="html"></div>

        <div v-if="message.error" class="error-box" :style="message.content ? 'margin-top: 10px' : ''">
          {{ message.error }}
          <div v-if="message.hint" class="error-hint">{{ message.hint }}</div>
        </div>

        <div v-if="message.artifacts.length" class="artifacts">
          <ArtifactCard v-for="artifact in message.artifacts" :key="artifact.url" :artifact="artifact" />
        </div>
      </div>
    </template>
  </div>
</template>
