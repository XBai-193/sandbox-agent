/** 登录状态（GET /api/auth/me）：enabled=false 时前端完全不显示登录入口 */
export interface AuthState {
  enabled: boolean
  username: string | null
  /** 是否开放自助注册：false 时登录页隐藏注册表单 */
  register_open: boolean
}

export interface SessionInfo {
  id: string
  model: string
  image: string
  timeout_s: number
}

/** 左侧栏的一行：来自 state.json，重启后仍在 */
export interface SessionSummary {
  id: string
  title: string
  turns: number
  files: number
  created_at: string
  updated_at: string
  /** 是否正在服务端内存里（能直接接着聊） */
  live: boolean
}

/** 回看用的问答：只有落盘的历史，没有思考正文 */
export interface TranscriptMessage {
  id: string
  role: 'user' | 'assistant'
  content: string
  tools?: ToolStep[]
}

export interface FileItem {
  name: string
  size: number
  size_human: string
  /** 宿主耐久副本是否存在；false 时容器里也不会再有，需要重新上传 */
  available?: boolean
}

export interface ArtifactItem {
  name: string
  url: string
  size: number
  /** 后端按文件名判定：交互图表 / 位图 / 其他文件 */
  kind?: 'chart' | 'image' | 'file'
  title?: string
}

/** 一段连续的思考。按到达位置拆分，不再把整轮思考拼成一个字符串。 */
export interface ReasoningBlock {
  id: string
  /** 展示文本（有上限） */
  text: string
  /** 实际累计字数，超过展示上限后仍继续增长 */
  chars: number
  /** 这一段是否仍在生成（只在当前进行中的块上为 true） */
  live?: boolean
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
  /** 调用这个工具之前的思考：渲染在本步骤顶部，默认收起 */
  reasoning?: ReasoningBlock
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
  /** 当前正在生成、还没归属到工具步骤的思考块 */
  pendingReasoning?: ReasoningBlock
  /** 所有工具结束后的思考块：落在最终正文之前 */
  trailingReasoning?: ReasoningBlock
  error?: string
  hint?: string
  /** 撞单轮步数上限：正文是宿主拼的收尾说明，不是模型回答，所以单独标记 */
  partial?: { reason: string; executions: number; files: number }
  executions?: number
  elapsed?: number
  /** 池满排队信息（等到容器后清空） */
  queued?: { waited: number; inUse: number; max: number }
}

export type StreamEvent =
  | { type: 'token'; text: string }
  | { type: 'reasoning'; text: string }
  | { type: 'queued'; waited_s: number; timeout_s: number; in_use: number; idle: number; max: number }
  | { type: 'code'; index: number; code: string }
  | { type: 'tool_start'; id: string; name: string; code?: string; sql?: string; purpose?: string; target?: string }
  | { type: 'tool_end'; id: string; summary: string; output?: string; ok: boolean }
  | { type: 'artifact'; name: string; url: string; size: number; kind?: string }
  | { type: 'message'; content: string }
  | { type: 'partial'; content: string; reason: string; executions: number; files: number; hint: string }
  | { type: 'error'; message: string; hint: string }
  | { type: 'done'; executions: number; elapsed_s: number }
