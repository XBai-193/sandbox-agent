import type {
  ArtifactItem,
  AuthState,
  FileItem,
  SessionInfo,
  SessionSummary,
  StreamEvent,
  TranscriptMessage,
} from './types'

/** 带 HTTP 状态码的错误：401 要切回登录页，不能只当普通业务错误展示（ADR-024） */
export class ApiError extends Error {
  readonly status: number

  constructor(message: string, status: number) {
    super(message)
    this.name = 'ApiError'
    this.status = status
  }
}

async function request<T>(url: string, init?: RequestInit): Promise<T> {
  const response = await fetch(url, init)
  if (!response.ok) {
    const text = await response.text()
    let message = text
    try {
      const parsed = JSON.parse(text) as { detail?: string }
      message = parsed.detail ?? text
    } catch {
      /* 保留原始文本 */
    }
    throw new ApiError(message || `请求失败（${response.status}）`, response.status)
  }
  return (await response.json()) as T
}

/** 登录状态：启动时先问这个，决定渲染登录页还是主界面 */
export function getAuthState(): Promise<AuthState> {
  return request<AuthState>('/api/auth/me')
}

export function login(username: string, password: string): Promise<{ username: string }> {
  return request('/api/auth/login', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ username, password }),
  })
}

export function register(username: string, password: string): Promise<{ ok: boolean; username: string }> {
  return request('/api/auth/register', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ username, password }),
  })
}

export function logout(): Promise<{ ok: boolean }> {
  return request('/api/auth/logout', { method: 'POST' })
}

export function createSession(): Promise<SessionInfo> {
  return request<SessionInfo>('/api/sessions', { method: 'POST' })
}

/** 左侧栏列表：落盘的 + 正在内存里的，按最近活动倒序。 */
export function listSessions(): Promise<{ sessions: SessionSummary[] }> {
  return request('/api/sessions')
}

/** 打开历史会话：服务端按需恢复上下文与文件清单。 */
export function openSession(id: string): Promise<SessionInfo> {
  return request<SessionInfo>(`/api/sessions/${id}/open`, { method: 'POST' })
}

/** 落盘历史的回看视图（问答 + 工具步骤）。 */
export function loadTranscript(
  id: string,
): Promise<{ id: string; title: string; messages: TranscriptMessage[] }> {
  return request(`/api/sessions/${id}/transcript`)
}

export function deleteSession(id: string): Promise<{ ok: boolean }> {
  return request(`/api/sessions/${id}`, { method: 'DELETE' })
}

export function listFiles(id: string): Promise<{ files: FileItem[]; artifacts: ArtifactItem[] }> {
  return request(`/api/sessions/${id}/files`)
}

export async function uploadFile(id: string, file: File): Promise<FileItem> {
  const body = new FormData()
  body.append('file', file)
  return request<FileItem>(`/api/sessions/${id}/files`, { method: 'POST', body })
}

/** 从会话里移除文件：只解除登记，宿主 data/ 的副本保留（跨会话去重）。 */
export function deleteFile(id: string, name: string): Promise<{ ok: boolean }> {
  return request(`/api/sessions/${id}/files/${encodeURIComponent(name)}`, { method: 'DELETE' })
}

/** 解析 SSE：按空行切块，逐行取 event/data。 */
function consumeChunk(chunk: string, onEvent: (event: StreamEvent) => void): void {
  let name = ''
  let data = ''
  for (const line of chunk.split('\n')) {
    if (line.startsWith(':')) continue
    if (line.startsWith('event:')) name = line.slice(6).trim()
    else if (line.startsWith('data:')) data += line.slice(5).trim()
  }
  if (!name || !data) return
  try {
    const payload = JSON.parse(data) as Record<string, unknown>
    onEvent({ type: name, ...payload } as StreamEvent)
  } catch {
    /* 心跳或半包，忽略 */
  }
}

export async function sendMessage(
  sessionId: string,
  content: string,
  onEvent: (event: StreamEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  const response = await fetch(`/api/sessions/${sessionId}/messages`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ content }),
    signal,
  })

  if (!response.ok || !response.body) {
    const text = await response.text()
    let message = text
    try {
      message = (JSON.parse(text) as { detail?: string }).detail ?? text
    } catch {
      /* 保留原始文本 */
    }
    throw new ApiError(message || `请求失败（${response.status}）`, response.status)
  }

  const reader = response.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''

  while (true) {
    const { value, done } = await reader.read()
    if (done) break
    buffer += decoder.decode(value, { stream: true })
    let boundary = buffer.indexOf('\n\n')
    while (boundary >= 0) {
      const chunk = buffer.slice(0, boundary)
      buffer = buffer.slice(boundary + 2)
      consumeChunk(chunk, onEvent)
      boundary = buffer.indexOf('\n\n')
    }
  }
  if (buffer.trim()) consumeChunk(buffer, onEvent)
}
