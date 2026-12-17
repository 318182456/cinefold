<script setup>
import { onMounted, ref } from 'vue'
import { useRoute } from 'vue-router'
import { getMediaLinkStats } from '@/api'
import MediaWash from '@/components/MediaWash.vue'
import MediaTrash from '@/components/MediaTrash.vue'
import PagePanel from '@/components/PagePanel.vue'

const route = useRoute()
const deleteEnabled = ref(false)
const error = ref('')
async function loadPermissions() {
  error.value = ''
  try {
    deleteEnabled.value = !!(await getMediaLinkStats(false)).delete_enabled
  } catch (err) {
    error.value = err.message
  }
}
onMounted(loadPermissions)
</script>

<template>
  <PagePanel :key="route.name" :collapse-header="false">
    <template #header>
      <div class="flex flex-wrap items-center justify-between gap-2">
        <h2 class="text-xl font-semibold">{{ route.name === 'Wash' ? '版本保留策略' : '已回收影片' }}</h2>
        <div class="flex gap-3 text-xs text-brand">
          <RouterLink :to="{ name: 'Scrape', query: { tab: 'links' } }">媒体库关联</RouterLink>
          <RouterLink v-if="route.name === 'Wash'" :to="{ name: 'Trash' }">查看回收站 →</RouterLink>
          <RouterLink v-else :to="{ name: 'Wash' }">智能洗版 →</RouterLink>
        </div>
      </div>
    </template>
    <div v-if="error" role="alert" class="text-sm">无法读取联动删除状态，回收与清空暂不可用。<button class="btn-ghost" @click="loadPermissions">重试</button></div>
    <div class="card mx-auto max-w-5xl">
      <MediaWash v-if="route.name === 'Wash'" :delete-enabled="deleteEnabled" />
      <MediaTrash v-else standalone :enabled="deleteEnabled" />
    </div>
  </PagePanel>
</template>
