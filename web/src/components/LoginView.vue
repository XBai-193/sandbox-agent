<script setup lang="ts">
import { ref } from 'vue'

import { login, register } from '../api'

defineProps<{ registerOpen: boolean }>()
const emit = defineEmits<{ 'logged-in': [username: string] }>()

const mode = ref<'login' | 'register'>('login')
const username = ref('')
const password = ref('')
const confirm = ref('')
const busy = ref(false)
const error = ref('')

function switchMode(next: 'login' | 'register'): void {
  mode.value = next
  error.value = ''
}

async function submit(): Promise<void> {
  if (busy.value) return
  error.value = ''
  const name = username.value.trim()
  if (!name || !password.value) {
    error.value = '请输入用户名和密码'
    return
  }
  if (mode.value === 'register') {
    // 前端先挡一道，服务端（pydantic）仍是最终裁判
    if (!/^[A-Za-z0-9_-]{2,32}$/.test(name)) {
      error.value = '用户名需为 2~32 位字母、数字、下划线或连字符'
      return
    }
    if (password.value.length < 8) {
      error.value = '密码至少 8 位'
      return
    }
    if (password.value !== confirm.value) {
      error.value = '两次输入的密码不一致'
      return
    }
  }
  busy.value = true
  try {
    if (mode.value === 'register') {
      // 注册成功直接登录，省掉再输一遍
      await register(name, password.value)
    }
    const data = await login(name, password.value)
    emit('logged-in', data.username)
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <div class="login-wrap">
    <div class="login-card">
      <div class="brand login-brand">
        <div class="brand-mark"></div>
        <div>
          <div class="brand-title">数据分析沙箱</div>
          <div class="brand-sub">Docker 隔离 · 代码即分析</div>
        </div>
      </div>

      <!-- 注册关闭时只留登录表单（服务端 auth_allow_registration=0） -->
      <div v-if="registerOpen" class="login-tabs">
        <button type="button" :class="{ active: mode === 'login' }" @click="switchMode('login')">
          登录
        </button>
        <button type="button" :class="{ active: mode === 'register' }" @click="switchMode('register')">
          注册
        </button>
      </div>

      <label class="login-field">
        <span>用户名</span>
        <input v-model="username" autocomplete="username" autofocus @keydown.enter.prevent="submit" />
      </label>
      <label class="login-field">
        <span>密码</span>
        <input
          v-model="password"
          type="password"
          :autocomplete="mode === 'register' ? 'new-password' : 'current-password'"
          @keydown.enter.prevent="submit"
        />
      </label>
      <label v-if="mode === 'register'" class="login-field">
        <span>确认密码</span>
        <input
          v-model="confirm"
          type="password"
          autocomplete="new-password"
          @keydown.enter.prevent="submit"
        />
      </label>

      <div v-if="error" class="error-box login-error">{{ error }}</div>

      <button class="btn btn-primary btn-block" :disabled="busy" @click="submit">
        {{ busy ? '请稍候…' : mode === 'login' ? '登录' : '注册并登录' }}
      </button>
      <p class="login-note">登录后只能看到自己的会话、上传文件与产物。</p>
    </div>
  </div>
</template>
