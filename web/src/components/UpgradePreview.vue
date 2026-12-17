<script setup>
import { ref } from 'vue'
import http from '@/api'
const code = ref(''), loading = ref(false), result = ref(null), error = ref('')
function describe(item) {
  return [item.quality + 'p', item.subtitle ? '有字幕' : '未标字幕', item.uncensored ? '无码版' : '普通版'].join(' · ')
}
async function compare() {
  if (!code.value.trim() || loading.value) return
  loading.value = true
  error.value = ''
  result.value = null
  try {
    result.value = await http.get('/torrents/upgrade-preview', { params: { code: code.value.trim() }, timeout: 150000 })
  } catch (e) { error.value = e.message } finally { loading.value = false }
}
</script>

<template>
  <section class="space-y-2 border-t border-gray-800 pt-3 text-xs">
    <h4 class="font-medium text-gray-200">下载前比较</h4>
    <div class="flex flex-wrap items-center gap-2">
      <input v-model="code" class="input !w-44" maxlength="64" aria-label="试算升级番号" placeholder="已入库番号" :disabled="loading" @input="result = null; error = ''" @keydown.enter.prevent="compare" />
      <button type="button" class="btn-ghost !text-xs" :disabled="loading || !code.trim()" @click="compare">{{ loading ? '正在搜种…' : '试算 PT 升级' }}</button>
    </div>
    <p class="text-gray-500">按已保存的策略和站点过滤条件比较，试算不会推送下载。画质按种子标记估算，实际入库时再核验。</p>
    <p v-if="error" role="alert" class="text-amber-400">{{ error }}</p>
    <div v-if="result" class="space-y-1 break-all rounded-lg bg-gray-800/50 p-3" role="status">
      <p v-for="(item, i) in result.existing" :key="i">已有版本 · {{ describe(item) }}</p>
      <p v-if="result.candidate">{{ result.candidate.site }} · {{ result.candidate.title }} · {{ describe(result.candidate.features) }}</p>
      <p class="text-brand">{{ result.reason }}</p>
    </div>
  </section>
</template>
