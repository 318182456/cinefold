<script setup>
import { ref } from 'vue'
import http from '@/api'
import ModalDialog from '@/components/ModalDialog.vue'
import { useToast } from '@/composables/useToast'

defineProps({ enabled: Boolean })
const emit = defineEmits(['changed'])
const toast = useToast()
const open = ref(false), busy = ref(false), rows = ref([])
const selected = ref(null), action = ref('')
const labels = { move: '移入回收站', restore: '恢复到原位置', purge: '永久清空此项' }
const phases = { moving: '转移未完成', restoring: '恢复未完成', purging: '清空未完成', trashed: '已回收' }
const base = '/medialinks/trash'
function choose(row, mode) {
  action.value = mode
  selected.value = row
}
async function show(link) {
  if (busy.value) return
  busy.value = true
  selected.value = null
  try {
    if (link) choose(await http.post(base, { link_path: link.link_path, dry_run: true }), 'move')
    else rows.value = (await http.get(base)).items
    open.value = true
  } catch (err) { toast.error(err.message) } finally { busy.value = false }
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
    emit('changed')
  } catch (err) { toast.error(err.message) } finally { busy.value = false }
}
defineExpose({ show })
</script>

<template>
  <button type="button" class="btn-ghost" :disabled="busy" @click="show()">回收站</button>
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
          <button class="btn-ghost" :disabled="busy" @click="action === 'move' ? open = false : selected = null">取消</button>
          <button class="btn-primary" :disabled="busy || (!enabled && action !== 'restore')" @click="confirm">{{ busy ? '正在处理…' : '确认' + labels[action] }}</button>
        </div>
      </template>
      <p v-else-if="!rows.length" class="py-6 text-center text-gray-500">回收站为空</p>
      <template v-else>
        <article v-for="row in rows" :key="row.id" class="space-y-2 border-t border-gray-800 pt-3">
          <div class="flex flex-wrap items-center gap-2">
            <strong class="font-mono text-brand">{{ row.code }}</strong>
            <span class="text-xs text-gray-500">{{ phases[row.status] }}</span>
            <button v-if="row.status !== 'purging'" class="btn-ghost ml-auto !text-xs" @click="choose(row, 'restore')">恢复</button>
            <button v-if="['purging', 'trashed'].includes(row.status)" class="btn-ghost !text-xs text-red-400" @click="choose(row, 'purge')">清空此项</button>
          </div>
          <p class="break-all text-xs text-gray-400">{{ row.link_path }}</p>
        </article>
      </template>
    </div>
  </ModalDialog>
</template>
