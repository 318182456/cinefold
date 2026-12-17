<script setup>
import { computed, onBeforeUnmount, ref, shallowRef, watch } from 'vue'
import http from '@/api'
import LoadingBlock from '@/components/LoadingBlock.vue'
import PrivateImage from '@/components/PrivateImage.vue'

const props = defineProps({ detail: { type: Object, required: true } })
const emit = defineEmits(['poster', 'editing'])
const path = ref(props.detail.links[0]), mode = ref(''), state = ref(null)
const busy = ref(''), error = ref(''), notice = ref(''), overwrite = ref(false)
watch(mode, value => emit('editing', !!value))
const options = ref([]), content = ref(''), suffix = ref(''), selected = ref(-1)
const source = shallowRef(null), turns = ref(0), zoom = ref(1), horizontal = ref(50), vertical = ref(50)
const replacing = computed(() => state.value?.existing.includes(suffix.value))
const target = computed(() => state.value?.names[suffix.value])
const file = ref(null)
let request = 0
const args = kind => ({ link_path: path.value, code: props.detail.code, kind })
const jpeg = data => 'data:image/jpeg;base64,' + data
watch([turns, zoom, horizontal, vertical], () => {
  if (notice.value.startsWith('已保存')) notice.value = ''
})
const render = computed(() => {
  const image = source.value
  if (!image) return ''
  const width = turns.value % 2 ? image.height : image.width
  const height = turns.value % 2 ? image.width : image.height
  const crop = Math.min(width / 2, height / 3) / zoom.value
  const unit = Math.min(600, Math.floor(crop))
  if (unit < 8) return ''
  const canvas = document.createElement('canvas')
  canvas.width = unit * 2
  canvas.height = unit * 3
  const ctx = canvas.getContext('2d')
  ctx.fillStyle = '#fff'
  ctx.fillRect(0, 0, canvas.width, canvas.height)
  ctx.scale(unit / crop, unit / crop)
  ctx.translate(width / 2 - (width - crop * 2) * horizontal.value / 100,
    height / 2 - (height - crop * 3) * vertical.value / 100)
  ctx.rotate(turns.value * Math.PI / 2)
  ctx.drawImage(image, -image.width / 2, -image.height / 2)
  return canvas.toDataURL('image/jpeg', 0.94)
})
function reset() {
  turns.value = 0
  zoom.value = 1
  horizontal.value = vertical.value = 50
  overwrite.value = false
}
async function imageFrom(url, id) {
  const image = new Image()
  image.src = url
  await image.decode()
  if (id !== request) return
  if (image.width * image.height > 20000000 || Math.min(image.width, image.height) < 24) throw new Error('请选择 24 像素以上且不超过 2000 万像素的图片')
  source.value = image
  reset()
}
function choose(index) {
  const item = options.value[index]
  selected.value = index
  suffix.value = item.suffix
  content.value = item.content
  overwrite.value = false
  notice.value = error.value = ''
}
async function action(label, work) {
  const id = ++request
  busy.value = label
  notice.value = error.value = ''
  overwrite.value = false
  try { await work(id) }
  catch (e) { if (id === request) error.value = e.message }
  finally { if (id === request) busy.value = '' }
}
function open(kind) {
  mode.value = kind
  state.value = source.value = null
  suffix.value = kind === 'poster' ? '.jpg' : ''
  options.value = []
  content.value = ''
  selected.value = -1
  if (!kind) return
  action('正在读取播放目录…', async id => {
    const data = await http.post('/scrape/artifacts/state', args(kind))
    if (id !== request) return
    state.value = data
    options.value = [...data.items]
    if (data.items.length) choose(0)
    notice.value = data.warnings?.join(' ') || ''
    if (data.poster) {
      emit('poster', jpeg(data.poster))
      await imageFrom(jpeg(data.poster), id)
    }
  })
}
function search() {
  action('正在检索字幕…', async id => {
    const data = await http.post('/scrape/artifacts/candidates', args('subtitle'), { timeout: 180000 })
    if (id !== request) return
    options.value = [...state.value.items, ...data.items, ...options.value.filter(i => i.site === '本地上传')]
    if (data.items.length) choose(state.value.items.length)
    else selected.value = options.value.findIndex(i => i.content === content.value)
    notice.value = [data.items.length ? '找到 ' + data.items.length + ' 个候选' : '未找到匹配字幕，可上传本地文件',
      data.failed.length ? '未能读取 ' + data.failed.join('、') : ''].filter(Boolean).join('。')
  })
}
function upload(event) {
  const item = event.target.files[0]
  event.target.value = ''
  if (!item) return
  action('正在读取本地文件…', async id => {
    if (mode.value === 'subtitle') {
      const ext = item.name.toLowerCase().match(/\.(srt|ass|ssa|vtt)$/)?.[0]
      if (!ext || item.size > 2097152) throw new Error('请选择 2 MB 以内的 SRT、ASS、SSA 或 VTT 文件')
      const buffer = await item.arrayBuffer()
      if (id !== request) return
      let text
      try { text = new TextDecoder('utf-8', { fatal: true }).decode(buffer) }
      catch { text = new TextDecoder('gb18030').decode(buffer) }
      options.value.push({ title: item.name, site: '本地上传', suffix: ext, content: text })
      choose(options.value.length - 1)
    } else {
      if (!['image/jpeg', 'image/png', 'image/webp'].includes(item.type) || item.size > 8388608) throw new Error('请选择 8 MB 以内的 JPG、PNG 或 WebP 图片')
      const url = URL.createObjectURL(item)
      try { await imageFrom(url, id) }
      finally { URL.revokeObjectURL(url) }
    }
  })
}
function save() {
  const poster = mode.value === 'poster'
  const body = { ...args(mode.value), revision: state.value.revision, suffix: suffix.value,
    overwrite: overwrite.value, content: poster ? render.value.split(',')[1] : content.value }
  action('正在保存…', async id => {
    const data = await http.post('/scrape/artifacts/save', body)
    if (id !== request) return
    Object.assign(state.value, data)
    if (poster) emit('poster', render.value)
    else {
      const item = { title: data.saved, site: '当前字幕', suffix: suffix.value, content: content.value }
      state.value.items = [item, ...state.value.items.filter(i => i.suffix !== suffix.value)]
      options.value = [...state.value.items]
      choose(0)
    }
    notice.value = ['已保存 ' + data.saved, ...data.warnings].join('。')
  })
}
// 详情的默认图片可能来自网络缓存。优先展示所选播放位置的实际海报。
watch(path, async (_, previous, onCleanup) => {
  let active = true
  onCleanup(() => { active = false })
  emit('poster', '')
  if (previous) open(mode.value)
  if (mode.value === 'poster') return
  try {
    const data = await http.post('/scrape/artifacts/state', args('poster'))
    if (active && mode.value !== 'poster' && data.poster) emit('poster', jpeg(data.poster))
  } catch { /* 未登记、文件缺失时保留原资料图。编辑入口会显示具体错误。 */ }
}, { immediate: true })
onBeforeUnmount(() => { request++ })
</script>

<template>
  <section aria-label="播放文件编辑" class="min-w-0 space-y-3 text-sm">
    <div class="grid grid-cols-2 gap-2 sm:flex sm:items-center">
      <button v-for="[key,label] in [['subtitle','字幕管理'], ['poster','编辑海报']]" :key="key"
        type="button" class="btn min-h-10 border border-brand/30 px-2 sm:px-4"
        :class="mode === key ? 'btn-primary' : 'bg-brand/10 text-brand hover:bg-brand/20'"
        :aria-expanded="mode === key" :disabled="!!busy" @click="open(mode === key ? '' : key)">
        <svg class="h-5 w-5 shrink-0" viewBox="0 0 24 24" fill="none" stroke="currentColor"
          stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
          <rect x="3" y="4" width="18" height="16" rx="3" />
          <path v-if="key === 'subtitle'" d="M7 12h3m4 0h3M7 16h10" />
          <g v-else><circle cx="9" cy="9" r="1.5" /><path d="m4 18 5-5 3 3 4-5 5 5" /></g>
        </svg>
        {{ label }}
      </button>
      <button v-if="mode" type="button" class="btn-ghost col-span-2 justify-self-end sm:ml-auto" :disabled="!!busy" @click="open(mode)">重新读取</button>
    </div>
    <template v-if="mode">
      <select v-if="detail.links.length > 1" v-model="path" aria-label="播放位置" class="input w-full" :disabled="!!busy">
        <option v-for="link in detail.links" :key="link" :value="link">{{ link }}</option>
      </select>
      <p class="break-all text-xs text-gray-400">仅修改此播放位置 · {{ path }}</p>
      <LoadingBlock v-if="busy" :rows="0" :label="busy" />
      <fieldset v-if="state" :disabled="!!busy" class="min-w-0 space-y-3">
        <div class="flex flex-wrap items-center gap-2">
          <button v-if="mode === 'subtitle'" class="btn-ghost" @click="search">{{ state.part ? '检索本地分集字幕' : '检索字幕' }}</button>
          <input ref="file" class="hidden" type="file" :accept="mode === 'subtitle' ? '.srt,.ass,.ssa,.vtt' : 'image/jpeg,image/png,image/webp'" @change="upload">
          <button class="btn-ghost" @click="file.click()">{{ mode === 'subtitle' ? '上传字幕' : '上传图片' }}</button>
          <span class="text-xs text-gray-500">{{ mode === 'subtitle' ? '简中 · SRT / ASS / SSA / VTT · 2 MB' : 'JPG / PNG / WebP · 8 MB' }}</span>
        </div>
        <template v-if="mode === 'subtitle'">
          <p v-if="state.part" class="text-xs text-gray-500">CD{{ state.part }} 仅匹配本地分集，避免使用整片字幕。</p>
          <select v-if="options.length" class="input w-full" aria-label="字幕候选" :value="selected" @change="choose(Number($event.target.value))">
            <option v-for="(item,i) in options" :key="i" :value="i">{{ item.site }} · {{ item.title }}</option>
          </select>
          <textarea v-if="suffix" v-model="content" rows="7" aria-label="字幕预览与编辑" class="input w-full font-mono text-sm" @input="overwrite = false; notice = ''" />
        </template>
        <div v-else-if="source" class="grid items-center gap-4 sm:grid-cols-[10rem_1fr]">
          <PrivateImage :src="render" img-class="mx-auto w-40 rounded-md" alt="裁剪预览" fallback-text="请降低缩放比例" />
          <div class="space-y-3">
            <div class="flex flex-wrap gap-2">
              <button class="btn-ghost" @click="turns = (turns + 1) % 4; overwrite = false">右转 90°</button>
              <button class="btn-ghost" @click="reset">重置</button>
            </div>
            <label class="block text-xs">缩放 {{ Math.round(zoom * 100) }}%<input v-model.number="zoom" type="range" class="block w-full accent-brand" min="1" max="4" step="0.01" @input="overwrite = false"></label>
            <label class="block text-xs">左右位置<input v-model.number="horizontal" type="range" class="block w-full accent-brand" @input="overwrite = false"></label>
            <label class="block text-xs">上下位置<input v-model.number="vertical" type="range" class="block w-full accent-brand" @input="overwrite = false"></label>
            <p class="text-xs text-gray-500">按 2∶3 裁剪，不更改完整封面。</p>
          </div>
        </div>
        <template v-if="target && (mode === 'subtitle' || source)">
          <label v-if="replacing" class="flex items-start gap-2 break-all text-xs"><input v-model="overwrite" type="checkbox">确认替换 {{ target }}</label>
          <p v-else class="break-all text-xs">新建 {{ target }}</p>
          <button class="btn-primary" :disabled="(replacing && !overwrite) || !(mode === 'poster' ? render : content.trim())" @click="save">
            {{ mode === 'subtitle' ? '保存字幕' : '保存海报' }}
          </button>
        </template>
      </fieldset>
      <p v-if="error" role="alert" class="break-all text-xs text-red-400">{{ error }}</p>
      <p v-if="notice" role="status" class="break-all text-xs text-gray-400">{{ notice }}</p>
    </template>
  </section>
</template>
