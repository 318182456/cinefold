<script setup>
import { computed, ref, watch } from 'vue'
import http, { listActors, proxyImage } from '@/api'
import PrivateImage from '@/components/PrivateImage.vue'

const props = defineProps({ actor: { type: Object, required: true } })
const emit = defineEmits(['changed'])
const busy = ref(false), error = ref(''), message = ref('')
const aliases = ref(''), photos = ref([]), keyword = ref(''), matches = ref([])
const preview = ref(null)
const saved = computed(() => (props.actor.editable_aliases || []).join('，'))
watch(saved, value => { aliases.value = value }, { immediate: true })
watch(keyword, () => { matches.value = []; preview.value = null })
const post = (action, body = {}) => http.post('/actors/manage', { action, name: props.actor.name, ...body })
async function run(task) {
  if (busy.value) return
  busy.value = true
  error.value = message.value = ''
  try { await task() }
  catch (err) { error.value = err.message }
  finally { busy.value = false }
}
async function save(values) {
  await post('edit', values)
  preview.value = null
  message.value = values.image ? '头像已保存并锁定' : values.unlock ? '已允许资料更新替换头像' : '别名已保存'
  emit('changed')
}
async function loadPhotos() {
  photos.value = await post('photos')
  if (!photos.value.length) message.value = '未找到精确匹配的头像，请检查来源或上传本地照片'
}
async function choose(file) {
  if (!file || file.size > 5 * 1024 * 1024) throw new Error('请选用不超过 5 MB 的图片')
  const image = await new Promise((resolve, reject) => {
    const reader = new FileReader()
    reader.onerror = () => reject(new Error('无法读取头像'))
    reader.onload = () => resolve(reader.result.split(',')[1])
    reader.readAsDataURL(file)
  })
  await save({ image })
}
function upload(event) {
  const file = event.target.files[0]
  event.target.value = ''
  if (file) run(() => choose(file))
}
async function search() {
  const result = await listActors({ keyword: keyword.value.trim(), subscribed: false, size: 24 })
  matches.value = result.items.filter(row => row.name !== props.actor.name)
  if (!matches.value.length) message.value = '未找到其他演员，请换一个姓名或别名'
}
async function inspect(action, source = '') {
  preview.value = null
  preview.value = { ...await post(action, { source }), action }
}
async function apply() {
  const { action, source, token } = preview.value
  preview.value = null
  const result = await post(action, { source, token })
  message.value = action === 'merge' ? '已合并 ' + result.codes.length + ' 部作品，更新 ' + result.files.length + ' 份 NFO' : 'Emby 同步完成 · ' + result.photo
  matches.value = []
  emit('changed')
}
</script>

<template>
  <details class="card text-sm">
    <summary class="cursor-pointer font-medium text-gray-200">管理头像、别名与 Emby <span class="ml-2 text-xs text-brand">{{ actor.photo_locked ? '头像已锁定' : '' }}</span></summary>
    <fieldset :disabled="busy" class="mt-4 min-w-0 space-y-4">
      <div class="flex flex-wrap items-center gap-2">
        <button class="btn-ghost" @click="run(loadPhotos)">查找多源头像</button>
        <button class="btn-ghost" @click="$refs.uploadInput.click()">上传并锁定头像</button>
        <input ref="uploadInput" type="file" hidden accept="image/jpeg,image/png,image/webp" aria-label="上传头像" @change="upload" />
        <button v-if="actor.photo_locked" class="btn-ghost" @click="run(() => save({ unlock: true }))">解除头像锁定</button>
        <span class="text-xs text-gray-500">JPG、PNG 或 WebP，最大 5 MB</span>
      </div>
      <div v-if="photos.length" class="flex flex-wrap gap-3">
        <button v-for="entry in photos" :key="entry.url" class="w-28 rounded-lg border border-gray-800 p-2 text-xs hover:border-brand"
                @click="run(async () => choose(await http.get(proxyImage(entry.url), { baseURL: '', responseType: 'blob' })))">
          <PrivateImage :src="proxyImage(entry.url)" :alt="entry.source" fallback-text="图片不可用" img-class="mb-2 h-28 w-full rounded object-cover" />
          {{ entry.source }} <span class="block text-brand">选用并锁定</span>
        </button>
      </div>
      <form class="flex flex-wrap items-end gap-2" @submit.prevent="run(() => save({ aliases: aliases.split(/[,，、;\n；]+/).map(v => v.trim()).filter(Boolean) }))">
        <label class="min-w-40 flex-1">别名（用逗号分隔）<input v-model="aliases" maxlength="255" class="input mt-1 w-full" /></label>
        <button class="btn-primary" :disabled="saved === aliases">保存别名</button>
      </form>
      <form class="flex flex-wrap items-end gap-2" @submit.prevent="run(search)">
        <label class="min-w-40 flex-1">合并到当前演员<input v-model="keyword" class="input mt-1 w-full" placeholder="查找待合并的姓名或别名" /></label>
        <button class="btn-ghost" :disabled="!keyword.trim()">查找记录</button>
        <button type="button" class="btn-ghost" @click="run(() => inspect('emby'))">预览 Emby 同步</button>
      </form>
      <div v-if="matches.length" class="flex max-h-36 flex-wrap gap-2 overflow-auto">
        <button v-for="row in matches" :key="row.name" class="btn-ghost" @click="run(() => inspect('merge', row.name))">预览合并 {{ row.name }}</button>
      </div>
      <section v-if="preview" class="space-y-2 rounded-lg bg-gray-800/40 p-3 text-xs">
        <template v-if="preview.action === 'merge'">
          <p>将 {{ preview.source }} 合并到 {{ preview.name }}，移除原记录，{{ preview.subscribed ? '保留追更' : '不订阅' }}。此操作无法撤销。</p>
          <p>合并后别名 · {{ preview.aliases.join(' / ') }}</p>
          <p>涉及 {{ preview.codes.length }} 部作品和 {{ preview.files.length }} 份 NFO</p>
          <div class="max-h-40 overflow-auto break-all">{{ preview.codes.join('、') }}<p v-for="path in preview.files" :key="path">{{ path }}</p></div>
        </template>
        <template v-else>
          <p class="break-all">Emby 服务器 {{ preview.server }} · 人员 {{ preview.person }}</p>
          <p>{{ preview.before }} → {{ preview.after }} · {{ preview.photo }}</p>
        </template>
        <div class="flex gap-2"><button class="btn-primary" @click="run(apply)">{{ preview.action === 'merge' ? '确认合并并更新 NFO' : '确认同步 Emby' }}</button><button class="btn-ghost" @click="preview = null">取消</button></div>
      </section>
    </fieldset>
    <p v-if="error || busy || message" role="status" class="mt-2 break-words text-xs" :class="error ? 'text-red-400' : 'text-brand'">{{ busy ? '处理中…' : error || message }}</p>
  </details>
</template>
