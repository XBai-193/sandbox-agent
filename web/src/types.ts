export interface SessionInfo {
  id: string
  model: string
  image: string
  timeout_s: number
}

export interface FileItem {
  name: string
  size: number
  size_human: string
}

export interface ArtifactItem {
  name: string
  url: string
  size: number
  /** 后端按文件名判定：交互图表 / 位图 / 其他文件 */
  kind?: 'chart' | 'image' | 'file'
  title?: string
}

export interface ToolStep {
  id: string
  name: string
  purpose?: string
  code?: string
  /** ch_* 工具的 SQL 原文 */
  sql?: string
  target?: string
  summary?: string
  /** 工具返回的完整文本（表格等）；只展示，不参与后续推理 */
  output?: string
  /** 调用这个工具之前模型说的话，避免被下一次工具调用吞掉 */
  narration?: string
  ok?: boolean
  running: boolean
  /** 这次执行产出的图/文件：渲染在本步骤内，跟着"代码 → 输出"走 */
  artifacts?: ArtifactItem[]
}

export interface ChatMessage {
  id: string
  role: 'user' | 'assistant'
  content: string
  tools: ToolStep[]
  artifacts: ArtifactItem[]
  pending: boolean
  /** 模型正在生成的代码（还没落到工具调用上） */
  streamingCode?: string
  error?: string
  hint?: string
  executions?: number
  elapsed?: number
  /** 池满排队信息（等到容器后清空） */
  queued?: { waited: number; inUse: number; max: number }
}

export type StreamEvent =
  | { type: 'token'; text: string }
  | { type: 'queued'; waited_s: number; timeout_s: number; in_use: number; idle: number; max: number }
  | { type: 'code'; index: number; code: string }
  | { type: 'tool_start'; id: string; name: string; code?: string; sql?: string; purpose?: string; target?: string }
  | { type: 'tool_end'; id: string; summary: string; output?: string; ok: boolean }
  | { type: 'artifact'; name: string; url: string; size: number; kind?: string }
  | { type: 'message'; content: string }
  | { type: 'error'; message: string; hint: string }
  | { type: 'done'; executions: number; elapsed_s: number }
