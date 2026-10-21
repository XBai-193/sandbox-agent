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
  target?: string
  summary?: string
  ok?: boolean
  running: boolean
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
}

export type StreamEvent =
  | { type: 'token'; text: string }
  | { type: 'code'; index: number; code: string }
  | { type: 'tool_start'; id: string; name: string; code?: string; purpose?: string; target?: string }
  | { type: 'tool_end'; id: string; summary: string; ok: boolean }
  | { type: 'artifact'; name: string; url: string; size: number; kind?: string }
  | { type: 'message'; content: string }
  | { type: 'error'; message: string; hint: string }
  | { type: 'done'; executions: number; elapsed_s: number }
