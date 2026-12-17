<script setup>
import { onMounted, ref } from 'vue'
import http from '@/api'
import { useToast } from '@/composables/useToast'
import UpgradePreview from '@/components/UpgradePreview.vue'

const props = defineProps({ deleteEnabled: Boolean, code: { type: String, default: '' } })
const emit = defineEmits(['changed'])
const toast = useToast()
const washBusy = ref(false), washPolicy = ref(null)
const washCode = ref(''), washPlan = ref(null)
const priorities = { quality: '画质与码率', subtitle: '有字幕', edition: '版本偏好' }
function orderPreference(index, delta) {
  const list = washPolicy.value.priority
  list.splice(index + delta, 0, ...list.splice(index, 1))
}
function displayPolicy(data) {
  washPolicy.value = { ...data, protected: data.protected.join('、'), upgrade_codes: data.upgrade_codes.join('、') }
}
async function loadPolicy() {
  if (washBusy.value) return
  washBusy.value = true
  washPlan.value = null
  washCode.value = props.code
  try {
    displayPolicy(await http.get('/medialinks/wash-policy'))
  } catch (err) { toast.error(err.message) } finally { washBusy.value = false }
  if (props.code && washPolicy.value) await trialWash()
}
async function saveWash() {
  if (washBusy.value) return
  const codes = text => text.split(/[\s、,，;；]+/).filter(Boolean)
  const data = washPolicy.value
  const upgrade_codes = codes(data.upgrade_codes), protectedCodes = codes(data.protected)
  if (upgrade_codes.length > 50 || protectedCodes.length > 500) return toast.error('自动升级最多 50 个番号，保护白名单最多 500 个')
  washBusy.value = true
  try {
    displayPolicy(await http.put('/medialinks/wash-policy', { ...data, protected: protectedCodes, upgrade_codes }))
    washPlan.value = null
    toast.success('洗版策略已保存')
  } catch (err) { toast.error(err.message) } finally { washBusy.value = false }
}
async function trialWash(token = '') {
  if (washBusy.value || !washCode.value.trim()) return
  washBusy.value = true
  washPlan.value = null
  try {
    const data = await http.post('/medialinks/wash', { code: washCode.value.trim(), token }, { timeout: 180000 })
    if (token) {
      emit('changed')
      toast.success('旧版已移入回收站，下载源和种子保留')
    } else washPlan.value = data
  } catch (err) { toast.error(err.message) } finally { washBusy.value = false }
}

onMounted(loadPolicy)
defineExpose({ busy: washBusy })
</script>

<template>
  <p v-if="!washPolicy && washBusy" role="status">正在读取洗版策略…</p>
  <button v-else-if="!washPolicy" class="btn-ghost" @click="loadPolicy">重新读取洗版策略</button>
  <div v-else class="space-y-4 text-sm">
    <fieldset class="min-w-0 space-y-3" :disabled="washBusy" @input="washPlan = null">
      <div class="flex flex-wrap gap-x-5 gap-y-2">
        <label><input v-model="washPolicy.enabled" type="checkbox"> 启用洗版</label>
        <label><input v-model="washPolicy.simulate" type="checkbox"> 模拟试算</label>
        <label><input v-model="washPolicy.dual" type="checkbox"> 双版本收藏</label>
      </div>
      <p class="text-xs text-gray-400">启用后接管入库重复策略。模拟时新文件另存版本，不回收、不自动下载。双版本收藏会分别保留原版和无码版。分集、片长不明或剪辑差异大的影片保留。</p>
      <div class="grid items-start gap-4 sm:grid-cols-2">
        <div class="space-y-2">
          <p class="font-medium">保留顺序（从高到低）</p>
          <div v-for="(key, index) in washPolicy.priority" :key="key" class="flex items-center gap-2 rounded-lg bg-gray-900 px-3 py-1 text-xs">
            <span class="flex-1">{{ index + 1 }}　{{ priorities[key] }}</span>
            <button v-for="delta in [-1, 1]" :key="delta" class="btn-ghost text-xs"
              :disabled="index + delta < 0 || index + delta > 2"
              :aria-label="priorities[key] + (delta < 0 ? '上移' : '下移')"
              @click="orderPreference(index, delta); washPlan = null">{{ delta < 0 ? '上移' : '下移' }}</button>
          </div>
          <label class="block">版本偏好
            <select v-model="washPolicy.edition" class="input mt-1 w-full" :disabled="washPolicy.dual">
              <option value="neutral">不同版本分别保留</option>
              <option value="original">优先原版</option>
              <option value="uncensored">优先无码版</option>
            </select>
          </label>
        </div>
        <div class="space-y-2">
          <label class="block">保护白名单
            <textarea v-model="washPolicy.protected" class="input mt-1 w-full" rows="2" placeholder="填写番号，以逗号或换行分隔"></textarea>
          </label>
          <label><input v-model="washPolicy.auto_download" type="checkbox"> 允许 PT 自动下载升级版本</label>
          <label class="block">自动升级番号（最多 50 个）
            <textarea v-model="washPolicy.upgrade_codes" class="input mt-1 w-full" rows="2" placeholder="仅处理名单中的番号，保护白名单优先"></textarea>
          </label>
        </div>
      </div>
      <div class="flex flex-wrap items-center justify-between gap-2">
        <p v-if="washPolicy.enabled && !washPolicy.simulate" class="text-xs text-amber-400">保存后会在新版入库成功时自动回收旧版播放链接。</p>
        <button class="btn-primary ml-auto" @click="saveWash">保存洗版策略</button>
      </div>
    </fieldset>
    <section class="space-y-2 border-t border-gray-800 pt-3">
      <p class="font-medium">存量影片试算</p>
      <p class="text-xs text-gray-400">使用已保存策略，每次核对一对版本。只补缺失的元数据和图片，冲突字幕另存。回收后保留下载源和种子。</p>
      <form class="flex flex-wrap gap-2" @submit.prevent="trialWash()">
        <input v-model="washCode" class="input min-w-0 flex-1" :disabled="washBusy" placeholder="输入已入库番号" aria-label="存量试算番号" @input="washPlan = null">
        <button class="btn-ghost" :disabled="washBusy || !washCode.trim()">{{ washBusy ? '处理中…' : '按已保存策略试算' }}</button>
      </form>
      <div v-if="washPlan" class="space-y-2 break-all text-xs">
        <p class="text-brand">{{ washPlan.reason }}</p>
        <div v-for="row in washPlan.candidates" :key="row.path" class="rounded-lg bg-gray-900 p-3">
          <strong :class="row.path === washPlan.remove_path ? 'text-amber-400' : 'text-brand'">{{ row.path === washPlan.remove_path ? '拟回收' : '保留' }}</strong>
          · {{ row.quality ? row.quality + 'p' : '画质未知' }} · {{ (row.bitrate / 1000000).toFixed(1) }} Mbps · {{ row.subtitle ? '有字幕' : '未检测到字幕' }} · {{ row.uncensored ? '无码版' : '原版' }}
          <p class="mt-1 text-gray-400">{{ row.path }}</p>
        </div>
        <details v-if="washPlan.token"><summary class="cursor-pointer">回收附属文件 {{ washPlan.sidecars.length }} 个，继承 {{ washPlan.inherit.length }} 个</summary>
          <p v-for="file in washPlan.sidecars" :key="file">回收　{{ file }}</p>
          <p v-for="pair in washPlan.inherit" :key="pair[1]">继承到　{{ pair[1] }}</p>
        </details>
        <p v-if="washPlan.token && (!washPlan.enabled || washPlan.simulate || !deleteEnabled)" class="text-amber-400">执行需要启用联动删除、启用洗版并关闭模拟，保存后重新试算。</p>
        <button v-else-if="washPlan.token" class="btn-primary" :disabled="washBusy" @click="trialWash(washPlan.token)">确认回收较低优先级版本</button>
      </div>
    </section>
    <UpgradePreview />
  </div>
</template>
