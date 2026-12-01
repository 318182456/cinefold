<script setup>
import { useVisibleTimers } from '@/composables/useVisibleTimers'
const { setTimeout, clearTimeout, setInterval, clearInterval } = useVisibleTimers()
import PagePanel from '@/components/PagePanel.vue'
import { computed, nextTick, onMounted, onUnmounted, ref } from 'vue'
import { listCron, previewSchedule, runTask, updateSchedule } from '@/api'
import http from '@/api'
import { useToast } from '@/composables/useToast'
import EmptyState from '@/components/EmptyState.vue'
import LoadingBlock from '@/components/LoadingBlock.vue'
import ResourceCrawlerSettings from '@/components/ResourceCrawlerSettings.vue'
import ResourceCrawlerJobs from '@/components/ResourceCrawlerJobs.vue'
import { useRoute } from 'vue-router'

const toast = useToast()
const route = useRoute()
const crawlerSettingsOpen = ref(route.query.section === 'resources')
const jobs = ref([])
const crawlerRunning = ref(false), crawlerSources = ref([]), crawlerSettingsVersion = ref(0)
const loading = ref(false)
const running = ref('')
const taskStateKnown = ref(false), taskError = ref('')
let taskRequest = 0
const taskPhases = { idle: '未执行', queued: '排队中', running: '执行中', finished: '执行结束', failed: '执行失败', interrupted: '上次中断' }
const activeJob = job => ['queued', 'running'].includes(job.execution?.phase) || (job.id === COLLECTION_JOB && collection.value.running) || (job.id === 'crawl_resources' && crawlerRunning.value)
const timeText = value => value ? new Date(value * 1000).toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai' }) : '—'
const durationText = execution => {
  const value = execution?.duration ?? (execution?.started_at ? (Date.now()/1000 - execution.started_at) : null)
  return value == null ? '—' : `${Math.max(0, value).toFixed(1)} 秒`
}
const taskSummary = computed(() => ({
  running: jobs.value.filter(job => job.execution?.phase === 'running' || (job.id === COLLECTION_JOB && collection.value.running) || (job.id === 'crawl_resources' && crawlerRunning.value)).length,
  queued: jobs.value.filter(job => job.execution?.phase === 'queued').length,
  failed: jobs.value.filter(job => ['failed', 'interrupted'].includes(job.execution?.phase)).length,
}))
let timer = null
const COLLECTION_JOB = 'auto_emby_collections'
const collection = ref({ running:false, phase:'idle', groups:[], done:0, total:0 })
const collectionKnown = ref(false), collectionError = ref(''), shownResults = ref(20)
let collectionTimer, collectionRequest = 0, disposed = false
const collectionPhases = { idle:'待执行', ready:'历史建议已保留，执行任务后自动创建', suggesting:'分析影片', publishing:'创建 Emby 合集', published:'已完成', partial:'部分合集失败', failed:'任务失败', interrupted:'已中断，可继续' }
const collectionSuccess = computed(() => (collection.value.groups || []).filter(row => row.publish_status==='published').length)
const collectionFailed = computed(() => (collection.value.groups || []).filter(row => row.publish_status==='failed').length)
const collectionElapsed = computed(() => {
  const state = collection.value
  if (!state.started_at) return ''
  const seconds = Math.max(0,Math.floor((state.running ? Date.now()/1000 : state.finished_at || state.updated_at || state.started_at)-state.started_at))
  return `${Math.floor(seconds/60)} 分 ${seconds%60} 秒`
})

function acceptCollection(state) {
  collection.value = state
  collectionKnown.value = true
  collectionError.value = ''
}
async function pollCollection() {
  clearTimeout(collectionTimer)
  const request = ++collectionRequest
  try {
    const state = await http.get('/emby/collections/current')
    if (!disposed && request===collectionRequest) acceptCollection(state)
  } catch (err) {
    if (!disposed && request===collectionRequest) { collectionKnown.value=false; collectionError.value=err.message }
  } finally {
    if (!disposed && request===collectionRequest) collectionTimer=setTimeout(pollCollection,collection.value.running ? 1800 : 15000)
  }
}

// 正在改排班的任务，以及输入框里的说法
const editing = ref('')
const draft = ref('')
const saving = ref(false)
// 输入的实时回读：「每天 04:00」。翻不出来时存错误提示
const preview = ref({ text: '', error: '' })
let previewTimer = null
const inputEl = ref(null)

// 任务说明，后端只返回 id/name，这里补充用途
const DESCRIPTIONS = {
  run_codes_task: '把已订阅但未下载的番号推送到下载器',
  run_actors: '将订阅演员的新作品加入订阅队列',
  sub_rank: '抓取排行榜并自动订阅',
  sub_brands: '抓取厂牌新片并自动订阅',
  sync_hot: '同步热门榜单到本地库',
  sync_brands: '抓取厂牌官网新片',
  sync_actors: '补全演员头像等信息',
  sync_news: '同步最想看榜单',
  fill_empty_banner: '补全缺少详情与封面的番号',
  warm_page_cache: '提前抓好推荐/榜单/厂牌页，打开即命中缓存',
  fill_subtitles: '给媒体库里没字幕的影片补抓',
  fill_reviews: '给媒体库里没影评的影片补生成 AI 影评',
  crawl_avbase_date: '按抓取设置中的日期补充影片与演员资料，留空取今天，不自动订阅',
  crawl_resources: '抓取已启用的论坛资源，支持暂停继续与失败冷却',
  crawl_resource_metadata: '抓取 Avbase 新片、JavDB 和 JavLibrary 榜单及演员资料',
  pt_wait: '同步下载器任务状态',
  translate_titles: '翻译缺中文标题的番号',
  cache_photos: '把封面图缓存到本地',
  sync_download_history: '读取下载器状态并保留历史，移除种子后仍可查看最后快照',
  transfer_seeds: '把 qB 已下载完的种子转给 Transmission 做种',
  sync_watch_dirs: '监控目录全量对账，兜底 inotify 丢失的事件',
  scan_orphans: '扫描下载侧已删、媒体库仍在的关联',
  refresh_link_sizes: '核验源文件与播放硬链接并回填存储身份，同时补全文件体积和字幕状态',
  auto_update: '检查并安装新版本',
  auto_emby_collections: '全库分批分析系列、主题、续作、演员与风格，自动创建或补充 Emby 合集；无需填写影片数量',
}

// 输入框下方的例子。放在界面上而不是等出错再说 —— 用户第一次点开就该
// 知道这里能填什么，而不是先猜一次、被拒一次才学会
const CRON_HINTS = ['每小时', '每 2 小时', '每天凌晨 4 点', '每周一早上 9 点', '工作日中午']
const INTERVAL_HINTS = ['每 5 分钟', '每 30 分钟', '每小时', '每 2 小时']

const hints = computed(() => {
  const job = jobs.value.find((j) => j.id === editing.value)
  return job?.kind === 'interval' ? INTERVAL_HINTS : CRON_HINTS
})

async function load() {
  clearTimeout(timer)
  const request = ++taskRequest
  loading.value = true
  try {
    const data = await listCron()
    if (disposed || request !== taskRequest) return
    jobs.value = data.jobs || []
    taskStateKnown.value = true; taskError.value = ''
  } catch (err) {
    if (!disposed && request === taskRequest) { taskStateKnown.value = false; taskError.value = err.message }
  } finally {
    if (!disposed && request === taskRequest) {
      loading.value = false
      timer = setTimeout(load, jobs.value.some(activeJob) ? 2000 : 10000)
    }
  }
}

async function trigger(jobId, restart = false) {
  if (!taskStateKnown.value || running.value || jobs.value.some(job => job.id === jobId && activeJob(job))) return
  if (jobId===COLLECTION_JOB && (!collectionKnown.value || collection.value.running)) return
  running.value = jobId
  if (jobId===COLLECTION_JOB) { clearTimeout(collectionTimer); collectionRequest++ }
  try {
    const state = await runTask(jobId, restart)
    if (jobId===COLLECTION_JOB) {
      if (!disposed) acceptCollection(state)
      toast.success('AI 全库合集任务已在后台启动')
    } else toast.success('任务已提交，执行状态将在此页更新')
    if (!disposed) await load()
  } catch (err) {
    toast.error(err.message)
  } finally {
    running.value = ''
    if (jobId===COLLECTION_JOB && !disposed) pollCollection()
  }
}

async function doTranslate() {
  await trigger('translate_titles')
}

function startEdit(job) {
  editing.value = job.id
  // 预填当前说法而不是留空：多数改动是微调（每小时 → 每 2 小时），
  // 有个起点比从头打一遍省事
  draft.value = job.schedule_text || ''
  preview.value = { text: '', error: '' }
  nextTick(() => inputEl.value?.[0]?.select?.() ?? inputEl.value?.select?.())
}

function cancelEdit() {
  editing.value = ''
  draft.value = ''
  preview.value = { text: '', error: '' }
  clearTimeout(previewTimer)
}

// 边打边翻。防抖 400ms —— 规则命中的说法是本地正则，很快；
// 规则没命中才会走到 AI，那一跳有网络往返，不防抖会边打边发一串请求
function onInput() {
  clearTimeout(previewTimer)
  preview.value = { text: '', error: '' }
  const text = draft.value.trim()
  if (!text) return
  previewTimer = setTimeout(async () => {
    const jobId = editing.value
    try {
      const data = await previewSchedule(jobId, text)
      // 等回包的这段时间里用户可能已经切走了，回来的结果就不该再显示
      if (editing.value !== jobId || draft.value.trim() !== text) return
      preview.value = { text: data.schedule_text, error: '' }
    } catch (err) {
      if (editing.value !== jobId || draft.value.trim() !== text) return
      preview.value = { text: '', error: err.message }
    }
  }, 400)
}

async function save(job) {
  const text = draft.value.trim()
  if (!text) return
  saving.value = true
  try {
    const data = await updateSchedule(job.id, text)
    toast.success(`「${job.name}」已改为${data.schedule_text}`)
    cancelEdit()
    await load()
  } catch (err) {
    toast.error(err.message)
  } finally {
    saving.value = false
  }
}

onMounted(() => {
  load()
  pollCollection()
})
onUnmounted(() => {
  disposed=true; taskRequest++; collectionRequest++; clearTimeout(collectionTimer)
  clearTimeout(timer)
  clearTimeout(previewTimer)
})
</script>

<template>
  <PagePanel :collapse-header="false" content-class="space-y-4">
    <template #header>

    <div class="flex flex-wrap gap-2">
      <button class="btn-ghost px-3 py-1.5 text-xs" @click="load">刷新</button>
      <button class="btn-ghost px-3 py-1.5 text-xs" @click="crawlerSettingsOpen = !crawlerSettingsOpen">资源抓取设置</button>
      <button class="btn-ghost px-3 py-1.5 text-xs" :disabled="!taskStateKnown || !!running || jobs.some(job => job.id === 'translate_titles' && activeJob(job))" @click="doTranslate">立即翻译标题</button>
    </div>
    </template>


    <LoadingBlock v-if="loading && !jobs.length" :rows="4" />

    <details class="card" :open="crawlerSettingsOpen" @toggle="crawlerSettingsOpen = $event.target.open">
      <summary class="cursor-pointer text-sm font-medium">原生资源爬虫设置</summary>
      <ResourceCrawlerSettings :jobs="jobs" :sources="crawlerSources" @saved="crawlerSettingsVersion++; load()" />
    </details>

    <p v-if="taskError" class="rounded-lg border border-amber-700/30 p-3 text-xs text-amber-300">状态读取失败：{{ taskError }}。保留上次结果，恢复连接前暂停手动触发。</p>
    <div v-if="jobs.length" class="flex flex-wrap gap-4 text-xs text-gray-400" aria-label="任务状态概览">
      <span>共 {{ jobs.length }} 项</span><span class="text-brand">执行中 {{ taskSummary.running }}</span><span>排队 {{ taskSummary.queued }}</span><span class="text-amber-300">最近失败 / 中断 {{ taskSummary.failed }}</span>
    </div>

    <div v-if="jobs.length" class="space-y-2">
      <div v-for="job in jobs" :key="job.id" class="card task-row" :data-phase="job.execution?.phase || 'idle'">
        <div class="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
          <div class="min-w-0">
            <p class="text-sm font-medium text-gray-200">{{ job.name }}</p>
            <p v-if="job.id !== COLLECTION_JOB" class="mt-1 text-xs" :class="activeJob(job) ? 'text-brand' : ['failed','interrupted'].includes(job.execution?.phase) ? 'text-red-400' : 'text-gray-500'">
              {{ job.id === 'crawl_resources' && crawlerRunning ? '抓取中' : taskPhases[job.execution?.phase || 'idle'] }}<span v-if="job.execution?.source"> · {{ job.execution.source === 'manual' ? '手动触发' : '定时触发' }}</span>
            </p>
            <p class="mt-0.5 text-xs text-gray-500">
              {{ DESCRIPTIONS[job.id] || job.id }}
            </p>
            <div class="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1">
              <!-- 排班用人话显示，cron 原文收进 title 里，需要时才看 -->
              <span
                class="text-[11px] text-gray-400"
                :title="job.kind === 'cron' ? job.schedule : `${job.schedule} 分钟`"
              >
                {{ job.schedule_text }}
              </span>
              <span v-if="job.next_run" class="text-[11px] tabular-nums text-gray-600">
                下次执行 {{ job.next_run }}
              </span>
            </div>
          </div>

          <div class="flex shrink-0 gap-2">
            <button
              v-if="job.editable && editing !== job.id"
              class="btn-ghost px-3 py-1.5 text-xs"
              @click="startEdit(job)"
            >
              改周期
            </button>
            <button
              class="btn-primary px-3 py-1.5 text-xs"
              :disabled="!!running || !taskStateKnown || activeJob(job) || (job.id === COLLECTION_JOB && (!collectionKnown || collection.running))"
              @click="trigger(job.id)"
            >
              {{ job.id === 'crawl_resources' && crawlerRunning ? '抓取中' : running === job.id ? '触发中…' : job.id === COLLECTION_JOB && collection.running ? '运行中' : activeJob(job) ? taskPhases[job.execution?.phase] : job.id === COLLECTION_JOB && collection.can_resume ? '继续任务 / 重试失败' : '立即执行' }}
            </button>
          </div>
        </div>

        <ResourceCrawlerJobs v-if="job.id === 'crawl_resources'" :settings-version="crawlerSettingsVersion" @running="crawlerRunning = $event" @sources="crawlerSources = $event" />

        <div v-if="job.id !== COLLECTION_JOB && job.execution?.phase !== 'idle' && job.execution?.phase" class="mt-3 space-y-2 border-t border-gray-800 pt-3 text-xs text-gray-500">
          <p>提交 {{ timeText(job.execution.queued_at) }} · 开始 {{ timeText(job.execution.started_at) }} · 耗时 {{ durationText(job.execution) }}<span v-if="job.execution.processed != null"> · 返回数量 {{ job.execution.processed }}</span></p>
          <p v-if="job.execution.error" class="break-all text-red-400">{{ job.execution.error }}</p>
          <p v-if="job.execution.progress" class="break-all">{{job.execution.progress.message}} · 已处理 {{job.execution.progress.processed}}</p>
          <RouterLink v-if="job.id === 'crawl_resources'" class="inline-block text-brand" :to="{name:'Resources'}">查看已抓取资源</RouterLink>
          <p v-if="job.execution.process_memory_after?.rss != null">进程 RSS：执行前 {{ ((job.execution.process_memory_before?.rss || 0) / 1048576).toFixed(1) }} → 执行后 {{ (job.execution.process_memory_after.rss / 1048576).toFixed(1) }} MiB（包含同时运行的其他任务）</p>
          <p v-if="activeJob(job)" class="text-gray-400">任务在后台执行，可以离开此页，稍后回来查看结果。</p>
          <RouterLink :to="{name:'Logs',query:{keyword:job.id}}" class="text-brand">查看任务日志 ↗</RouterLink>
          <details v-if="job.execution.history?.length"><summary class="cursor-pointer">最近 {{ job.execution.history.length }} 次执行</summary><p v-for="run in [...job.execution.history].reverse()" :key="run.run_id" class="mt-2 break-all">{{ timeText(run.started_at || run.queued_at) }} · {{ taskPhases[run.phase] }} · {{ durationText(run) }}<span v-if="run.error" class="text-red-400"> · {{ run.error }}</span></p></details>
        </div>

        <div v-if="job.id === COLLECTION_JOB" class="mt-3 space-y-2 border-t border-gray-800 pt-3 text-xs">
          <p class="text-gray-300">{{ collectionPhases[collection.phase] || collection.phase }}<span v-if="collection.total"> · {{ collection.done || 0 }} / {{ collection.total }} {{ collection.phase === 'suggesting' ? '部影片' : '个合集' }}</span></p>
          <p v-if="collection.current" class="text-brand">{{ collection.current }}</p>
          <div v-if="collection.running && collection.total" class="h-1.5 overflow-hidden rounded-full bg-gray-800" role="progressbar" aria-label="AI 合集任务进度" :aria-valuenow="collection.done || 0" :aria-valuemin="0" :aria-valuemax="collection.total"><div class="h-full bg-brand" :style="{ width: `${Math.min(100,(collection.done || 0)/collection.total*100)}%` }"></div></div>
          <p v-if="collection.scope" class="text-gray-400">本次覆盖 {{ collection.scope.included }} 部影片 · 已分析 {{ collection.analyzed || 0 }} 部<span v-if="collection.scope.unmapped" class="text-amber-400"> · {{ collection.scope.unmapped }} 部缺少 Emby 关联，请先同步</span></p>
          <p v-if="collectionElapsed" class="text-gray-500">耗时 {{ collectionElapsed }}<span v-if="collection.updated_at"> · 最后更新 {{ new Date(collection.updated_at*1000).toLocaleTimeString('zh-CN', { timeZone:'Asia/Shanghai' }) }}</span></p>
          <p v-if="collection.running" class="text-gray-500">后台任务持续执行，可以离开此页。</p>
          <p v-if="collection.error || collectionError" class="break-all text-red-400">{{ collection.error || collectionError }}</p>
          <div class="flex items-center gap-3"><button class="text-brand" @click="pollCollection">刷新合集状态</button><button v-if="collection.can_resume" class="text-gray-400 disabled:opacity-40" :disabled="!collectionKnown || collection.running || running === job.id" @click="trigger(job.id, true)">重新分析全库</button></div>
          <details v-if="collection.groups?.length" class="space-y-2"><summary class="cursor-pointer text-gray-400">{{ collection.groups.length }} 个合集 · 成功 {{ collectionSuccess }} · 失败 {{ collectionFailed }} · 查看明细</summary><div v-for="row in collection.groups.slice(0,shownResults)" :key="row.id" class="space-y-1 border-t border-gray-800 pt-2"><p :class="row.publish_status==='published' ? 'text-emerald-400' : row.publish_status==='failed' ? 'text-red-400' : 'text-gray-300'">{{ row.name }} · {{ row.codes?.length || 0 }} 部 · {{ row.publish_status==='published' ? '已发布' : row.publish_status==='failed' ? '失败' : '待处理' }}</p><p v-if="row.publish_error" class="break-all text-red-400">{{ row.publish_error }}</p><p v-if="row.reason" class="text-gray-500">{{ row.reason }}</p></div><button v-if="shownResults < collection.groups.length" class="text-brand" @click="shownResults += 20">再显示 20 条</button></details>
        </div>

        <!-- 改周期：直接说人话，不用会 cron -->
        <div v-if="editing === job.id" class="mt-3 border-t border-gray-800 pt-3">
          <div class="flex flex-col gap-2 sm:flex-row">
            <input
              ref="inputEl"
              v-model="draft"
              class="input flex-1 text-sm"
              placeholder="用大白话写，例如：每天凌晨 4 点"
              @input="onInput"
              @keyup.enter="save(job)"
              @keyup.esc="cancelEdit"
            />
            <div class="flex gap-2">
              <button
                class="btn-primary px-3 py-1.5 text-xs"
                :disabled="saving || !draft.trim()"
                @click="save(job)"
              >
                {{ saving ? '保存中…' : '保存' }}
              </button>
              <button class="btn-ghost px-3 py-1.5 text-xs" @click="cancelEdit">取消</button>
            </div>
          </div>

          <!-- 回读：存进去之前先让用户确认理解得对不对 -->
          <p v-if="preview.text" class="mt-2 text-xs text-emerald-400">
            将改为：{{ preview.text }}
          </p>
          <p v-else-if="preview.error" class="mt-2 text-xs text-amber-400">
            {{ preview.error }}
          </p>
          <div v-else class="mt-2 flex flex-wrap items-center gap-1.5">
            <span class="text-[11px] text-gray-600">可以这样写：</span>
            <button
              v-for="h in hints"
              :key="h"
              class="rounded bg-gray-800 px-1.5 py-0.5 text-[11px] text-gray-400 transition-colors hover:bg-gray-700 hover:text-gray-200"
              @click="((draft = h), onInput())"
            >
              {{ h }}
            </button>
          </div>
        </div>
      </div>
    </div>

    <EmptyState v-else-if="!loading" text="没有已注册的任务" hint="调度器可能未正常启动" />
  </PagePanel>
</template>
