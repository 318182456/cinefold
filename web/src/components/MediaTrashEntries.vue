<script setup>
defineProps({ rows: { type: Array, required: true } })
const emit = defineEmits(['select'])
const phases = { moving: '转移未完成', restoring: '恢复未完成', purging: '清空未完成', trashed: '已回收' }
</script>

<template>
  <p v-if="!rows.length" class="py-6 text-center text-gray-500">回收站为空</p>
  <template v-else>
    <article v-for="row in rows" :key="row.id" class="space-y-2 border-t border-gray-800 pt-3">
      <div class="flex flex-wrap items-center gap-2">
        <strong class="font-mono text-brand">{{ row.code }}</strong>
        <span class="text-xs text-gray-500">{{ phases[row.status] }}</span>
        <button v-if="row.status !== 'purging'" class="btn-ghost ml-auto !text-xs" @click="emit('select', row, 'restore')">恢复</button>
        <button v-if="['purging', 'trashed'].includes(row.status)" class="btn-ghost !text-xs text-red-400" @click="emit('select', row, 'purge')">清空此项</button>
      </div>
      <p class="break-all text-xs text-gray-400">{{ row.link_path }}</p>
    </article>
  </template>
</template>
