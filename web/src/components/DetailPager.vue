<script setup>
import { computed, onMounted, onBeforeUnmount, ref, watch } from 'vue'
const props = defineProps({
  items: { type: Array, required: true }, current: Object, field: { type: String, required: true },
  page: Number, size: Number, total: Number, busy: Boolean, locked: Boolean,
})
const emit = defineEmits(['select', 'turn'])
const bar = ref(null)
const index = computed(() => props.items.findIndex(row => row[props.field] === props.current?.[props.field]))
const position = computed(() => (props.page - 1) * props.size + index.value + 1)
function disabled(step) {
  return props.busy || props.locked || index.value < 0 || position.value + step < 1 || position.value + step > props.total
}
function move(step) {
  if (disabled(step)) return
  const row = props.items[index.value + step]
  if (row) emit('select', row)
  else emit('turn', step)
}
function keydown(event) {
  if (event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey ||
      !['ArrowLeft', 'ArrowRight'].includes(event.key) ||
      event.target.closest('input, textarea, select, [contenteditable=true], [role=slider]') ||
      bar.value?.closest('.modal-content') !== ([...document.querySelectorAll('.modal-content')].at(-1) || null)) return
  event.preventDefault()
  move(event.key === 'ArrowLeft' ? -1 : 1)
}
watch(() => props.current, () => {
  const modal = bar.value?.closest('.modal-content')
  if (modal) modal.scrollTop = 0
})
onMounted(() => window.addEventListener('keydown', keydown))
onBeforeUnmount(() => window.removeEventListener('keydown', keydown))
</script>
<template>
  <nav ref="bar" class="flex flex-wrap items-center gap-2 text-xs" aria-label="连续浏览">
    <button type="button" class="btn-ghost !text-xs" title="键盘左键" :disabled="disabled(-1)" @click="move(-1)">上一条</button>
    <span aria-live="polite" class="tabular-nums text-gray-400">{{ busy || index < 0 ? '…' : position }} / {{ total }}</span>
    <button type="button" class="btn-ghost !text-xs" title="键盘右键" :disabled="disabled(1)" @click="move(1)">下一条</button>
    <span v-if="locked" class="text-gray-500">完成编辑后再切换</span>
  </nav>
</template>
