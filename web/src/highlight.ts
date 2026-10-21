/** 极简 Python 语法高亮：不引三方库，避免为一段代码多打包 30KB。 */

const KEYWORDS = new Set([
  'and', 'as', 'assert', 'async', 'await', 'break', 'class', 'continue', 'def', 'del',
  'elif', 'else', 'except', 'finally', 'for', 'from', 'global', 'if', 'import', 'in',
  'is', 'lambda', 'None', 'nonlocal', 'not', 'or', 'pass', 'raise', 'return', 'True',
  'False', 'try', 'while', 'with', 'yield',
  'print', 'len', 'range', 'int', 'float', 'str', 'list', 'dict', 'set', 'tuple',
  'sum', 'min', 'max', 'sorted', 'enumerate', 'zip', 'round', 'abs', 'open',
  'isinstance', 'type',
])

const TOKEN = /("""[\s\S]*?"""|'''[\s\S]*?'''|#[^\n]*|"(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*'|\b\d+(?:\.\d+)?\b|[A-Za-z_]\w*)/g

function escapeHtml(text: string): string {
  return text
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
}

export function highlightPython(code: string): string {
  let html = ''
  let cursor = 0

  for (const match of code.matchAll(TOKEN)) {
    const token = match[0]
    const index = match.index ?? 0
    html += escapeHtml(code.slice(cursor, index))

    let cls = ''
    if (token.startsWith('#')) cls = 'cm'
    else if (/^["']/.test(token)) cls = 'st'
    else if (/^\d/.test(token)) cls = 'nu'
    else if (KEYWORDS.has(token)) cls = 'kw'

    html += cls ? `<span class="tok-${cls}">${escapeHtml(token)}</span>` : escapeHtml(token)
    cursor = index + token.length
  }

  return html + escapeHtml(code.slice(cursor))
}
