<script setup>
import { onMounted, ref } from 'vue'
import http from '@/api'
import MediaTrashEntries from './MediaTrashEntries.vue'
import ModalDialog from '@/components/ModalDialog.vue'
import { useToast } from '@/composables/useToast'

const props = defineProps({ enabled: Boolean, standalone: Boolean })
const emit = defineEmits(['changed'])
const toast = useToast()
const open = ref(false), busy = ref(false), rows = ref([])
const selected = ref(null), action = ref('')
const labels = { move: '移入回收站', restore: '恢复到原位置', purge: '永久清空此项' }
const loadError = ref('')
const base = '/medialinks/trash'
function choose(row, mode) {
  action.value = mode
  selected.value = row
  open.value = true
}
async function show(link) {
  if (busy.value) return
  busy.value = true
  selected.value = null
  loadError.value = ''
  try {
    if (link) choose(await http.post(base, { link_path: link.link_path, dry_run: true }), 'move')
    else rows.value = (await http.get(base)).items
    if (!link) open.value = !props.standalone
  } catch (err) {
    loadError.value = err.message
    toast.error(err.message)
  } finally { busy.value = false }
}
async function confirm() {
  if (busy.value || !selected.value) return
  busy.value = true
  const entry = selected.value
  try {
    if (action.value === 'move') await http.post(base, { link_path: entry.link_path, preview_id: entry.id, dry_run: false })
    else await http.post(base + '/' + entry.id + '/' + action.value)
    toast.success(labels[action.value] + '成功')
    open.value = false
  } catch (err) {
    toast.error(err.message)
    return
  } finally { busy.value = false }
  emit('changed')
  if (props.standalone) await show()
}
onMounted(() => { if (props.standalone) show() })
defineExpose({ show })
</script>

<template>
  <div v-if="standalone" class="space-y-4 text-sm">
    <div class="flex items-center justify-between gap-3">
      <p class="text-xs text-gray-400">回收后保留下载源和种子，停止自动入库。恢复后可在原播放位置访问影片。</p>
      <button class="btn-ghost shrink-0" :disabled="busy" @click="show()">刷新</button>
    </div>
    <p v-if="busy && !selected" role="status">正在读取回收站…</p>
    <p v-else-if="loadError" role="alert">{{ loadError }}</p>
    <MediaTrashEntries v-else :rows="rows" @select="choose" />
  </div>
  <button v-else type="button" class="btn-ghost" :disabled="busy" @click="show()">回收站</button>
  <ModalDialog v-model:open="open" :title="selected ? labels[action] : '媒体回收站'" scrollable size="2xl">
    <div class="space-y-4 text-sm">
      <p class="text-xs text-gray-400">只处理播放硬链接及本片附属文件。下载源和种子会保留，回收后停止自动入库。</p>
      <template v-if="selected">
        <p class="font-mono text-brand">{{ selected.code }}</p>
        <div class="space-y-2 break-all text-xs">
          <p>播放位置　{{ selected.link_path }}</p>
          <p>回收位置　{{ selected.trash_path }}</p>
          <p>保留源文件　{{ selected.source_path }}</p>
          <details v-if="selected.sidecars.length"><summary class="cursor-pointer">附属文件 · {{ selected.sidecars.length }}</summary>
            <p v-for="file in selected.sidecars" :key="file" class="mt-1">{{ file }}</p>
          </details>
        </div>
        <p v-if="action === 'purge'" class="text-amber-400">清空后无法恢复此项，仍会阻止该源文件自动入库。</p>
        <p v-if="action !== 'restore' && !enabled" class="text-amber-400">请先在设置中启用联动删除。</p>
        <div class="flex flex-wrap justify-end gap-2">
          <button class="btn-ghost" :disabled="busy" @click="standalone || action === 'move' ? open = false : selected = null">取消</button>
          <button class="btn-primary" :disabled="busy || (!enabled && action !== 'restore')" @click="confirm">{{ busy ? '正在处理…' : '确认' + labels[action] }}</button>
        </div>
      </template>
      <MediaTrashEntries v-else :rows="rows" @select="choose" />
    </div>
  </ModalDialog>
</template>
