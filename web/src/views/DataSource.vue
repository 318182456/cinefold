<script setup>
import { useRoute } from 'vue-router'
import PagePanel from '@/components/PagePanel.vue'
import { computed, onMounted, ref } from 'vue'
import {
  checkAllDataSources, checkDataSource, createDataSource, deleteDataSource,
  listDataSources, reorderDataSources, restoreDataSource, updateDataSource,
} from '@/api'
import { useToast } from '@/composables/useToast'
import LoadingBlock from '@/components/LoadingBlock.vue'

const route = useRoute()
const actorTab = computed(() => route.query.tab === 'actors')
const toast = useToast()
const items = ref([])
const removed = ref([])
const loading = ref(false)
const hasLoaded = ref(false)
const checking = ref(new Set())
const checkingAll = ref(false)
const editing = ref(null)
const draft = ref({})
// 显式清除 Cookie。不能靠「输入框留空」表达 —— 框里从不回显已有值，
// 留空是常态，那样每次只改间隔都会把 cookie 误清
const clearCookie = ref(false)
const clearProxy = ref(false)
const creating = ref(false)
const newSource = ref({})
const removingKey = ref('')

const STATUS = {
  ok: { dot: 'bg-emerald-500', text: '正常' },
  blocked: { dot: 'bg-amber-500', text: '被拦截' },
  fail: { dot: 'bg-red-500', text: '不通' },
  '': { dot: 'bg-gray-600', text: '未测试' },
}

// 只有参与详情抓取的源才进可排序组 —— javlibrary 有解析器但只用于榜单，
// 混进来会让用户以为拖它的顺序能影响检索。
// 按 priority 排：这一组的次序就是抓取顺序，页面上要能看出来
const byPriority = (a, b) => a.priority - b.priority || a.key.localeCompare(b.key)
// 自定义源没有 kind 字段，按番号源处理
const isSubtitle = (i) => i.kind === 'subtitle'
const usable = computed(
  () => items.value
    .filter((i) => i.has_parser && i.in_detail && !isSubtitle(i))
    .sort(byPriority),
)
// 字幕源单列一区：它们不参与番号检索，混在一起会让人误解
const subtitles = computed(() => items.value.filter(isSubtitle).sort(byPriority))
const actors = computed(() => items.value.filter(i => i.kind === 'actor').sort(byPriority))
const portraits = computed(() => actors.value.filter(i => i.key !== 'wikidata'))
const registered = computed(
  () => items.value.filter(
    (i) => !isSubtitle(i) && i.kind !== 'actor' && (!i.has_parser || !i.in_detail),
  ),
)

// 番号规则的影章文案。后端把不带 only:/skip: 前缀的裸规则当 only 处理
// （见 sources.parse_code_rule），这里的判定必须与之同向，
// 用 startsWith('only') 会把裸规则标成"排除"，正好说反
function ruleLabel(rule) {
  const hasSkip = /(^|[;\n])\s*skip\s*:/i.test(rule)
  const hasOnly = rule.replace(/(^|[;\n])\s*skip\s*:[^;\n]*/gi, '').trim() !== ''
  if (hasSkip && hasOnly) return '番号规则'
  return hasSkip ? '排除番号' : '限定番号'
}

async function load() {
  loading.value = true
  try {
    const data = await listDataSources()
    items.value = data.items || []
    removed.value = data.removed || []
    hasLoaded.value = true
  } catch (err) {
    toast.error(err.message)
  } finally {
    loading.value = false
  }
}

function openCreate() {
  newSource.value = {
    key: '', name: '', host: '', interval: 0, priority: 100, bypass_first: false,
    parser: '', options_text: '{}', proxy: '',
  }
  creating.value = true
}

async function create() {
  const payload = { ...newSource.value }
  try { payload.options = JSON.parse(payload.options_text || '{}') } catch { toast.error('解析规则需要合法 JSON'); return }
  delete payload.options_text
  payload.interval = Number(payload.interval) || 0
  payload.priority = Number(payload.priority) || 100

  try {
    await createDataSource(payload)
    toast.success('已添加')
    creating.value = false
    await load()
  } catch (err) {
    toast.error(err.message)
  }
}

async function remove(item) {
  const tip = item.builtin
    ? `删除内置源「${item.name}」？之后可在页面底部恢复。`
    : `删除自定义源「${item.name}」？此操作不可恢复。`
  // eslint-disable-next-line no-alert
  if (!window.confirm(tip)) return

  removingKey.value = item.key
  try {
    await deleteDataSource(item.key)
    toast.success(`已删除 ${item.name}`)
    editing.value = null
    await load()
  } catch (err) {
    toast.error(err.message)
  } finally {
    removingKey.value = ''
  }
}

async function restore(entry) {
  try {
    await restoreDataSource(entry.key)
    toast.success(`已恢复 ${entry.name}`)
    await load()
  } catch (err) {
    toast.error(err.message)
  }
}

async function toggle(item) {
  const next = !item.enabled
  try {
    await updateDataSource(item.key, { enabled: next })
    item.enabled = next
  } catch (err) {
    toast.error(err.message)
  }
}

function isChecking(item) {
  return checking.value.has(item.key) || (checkingAll.value && item.enabled)
}

async function check(item) {
  if (isChecking(item)) return
  checking.value.add(item.key)
  try {
    const data = await checkDataSource(item.key)
    // 保存设置可能刷新列表，按源标识更新当前卡片。
    const current = items.value.find(row => row.key === item.key)
    if (!current || current.host !== item.host) return
    current.status = data.status
    current.status_message = data.message
    if (data.status === 'ok') toast.success(`${item.name} 连通正常`)
    else toast.error(`${item.name}：${data.message}`)
  } catch (err) {
    const current = items.value.find(row => row.key === item.key)
    if (current && current.host === item.host) {
      current.status = ''
      current.status_message = '测试请求未完成，请重试'
    }
    toast.error(item.name + '：' + err.message)
  } finally {
    checking.value.delete(item.key)
  }
}

async function checkAll() {
  if (checkingAll.value || checking.value.size) return
  checkingAll.value = true
  try {
    const data = await checkAllDataSources()
    const byKey = Object.fromEntries((data.items || []).map((i) => [i.key, i]))
    items.value.forEach((item) => {
      const result = byKey[item.key]
      if (!result) return
      item.status = result.status
      item.status_message = result.message
    })
    const ok = (data.items || []).filter((i) => i.status === 'ok').length
    toast.success(`测试完成，${ok} / ${(data.items || []).length} 个正常`)
  } catch (err) {
    toast.error(err.message)
  } finally {
    checkingAll.value = false
  }
}

// 抓取时多个源并发跑、取最先返回的结果，排在前面的源先拿到并发额度，
// 所以顺序影响最终用哪个源的数据。这里只排「已接入抓取」那一组 ——
// 未接入解析的源不参与抓取，给它们排序没有意义
const reordering = ref(false)
// 正在拖的源，以及当前悬停到哪个源上（用来画插入位置的提示线）
const dragKey = ref('')
const dropKey = ref('')

/** 把 keys 的顺序写进本地 priority 并同步到后端。 */
async function applyOrder(keys, list = usable.value) {
  // 先在本地改 priority，usable 是按它排序的计算属性，页面立刻响应；
  // 失败时 load() 拉回真实顺序。起点沿用这一组现有的最小值，
  // 与后端一致，避免把整组顶到其他源前面
  const base = Math.min(...list.map((i) => i.priority))
  keys.forEach((key, index) => {
    const target = items.value.find((i) => i.key === key)
    if (target) target.priority = base + index
  })

  reordering.value = true
  try {
    await reorderDataSources(keys)
  } catch (err) {
    toast.error(err.message)
    await load()
  } finally {
    reordering.value = false
  }
}

function onDragStart(item, event) {
  // 上一次重排还在保存时不接受新的拖动：两次请求的顺序无法保证，
  // 后到的那个会把先到的覆盖掉
  if (reordering.value) {
    event.preventDefault()
    return
  }
  dragKey.value = item.key
  // 不设 dataTransfer 的话 Firefox 不会启动拖拽
  event.dataTransfer.effectAllowed = 'move'
  event.dataTransfer.setData('text/plain', item.key)
}

function onDragOver(item, event) {
  if (!dragKey.value || item.key === dragKey.value) return
  // 阻止默认行为才会触发 drop
  event.preventDefault()
  event.dataTransfer.dropEffect = 'move'
  dropKey.value = item.key
}

function onDragLeave(item, event) {
  // dragleave 在指针移到卡片内部的子元素上时也会触发，直接清会让提示线闪。
  // relatedTarget 是即将进入的元素，仍在卡内就不算离开
  if (event.currentTarget.contains(event.relatedTarget)) return
  if (dropKey.value === item.key) dropKey.value = ''
}

function onDragEnd() {
  dragKey.value = ''
  dropKey.value = ''
}

async function onDrop(target) {
  const from = usable.value.findIndex((i) => i.key === dragKey.value)
  const to = usable.value.findIndex((i) => i.key === target.key)
  onDragEnd()
  if (from < 0 || to < 0 || from === to) return

  const keys = usable.value.map((i) => i.key)
  keys.splice(to, 0, ...keys.splice(from, 1))
  await applyOrder(keys)
}

/** 键盘挪动。拖拽对键盘与读屏用户不可达，保留一条等价路径。 */
async function move(item, offset) {
  if (reordering.value) return
  const list = item.kind === 'actor' ? portraits.value : usable.value
  const from = list.findIndex((i) => i.key === item.key)
  const to = from + offset
  if (from < 0 || to < 0 || to >= list.length) return

  const keys = list.map((i) => i.key)
  keys.splice(to, 0, ...keys.splice(from, 1))
  await applyOrder(keys, list)
}

const editingItem = computed(
  () => items.value.find((i) => i.key === editing.value) || null,
)

function open(item) {
  editing.value = item.key
  clearCookie.value = false
  clearProxy.value = false
  draft.value = {
    javdb_api_enabled: !!item.options?.api_enabled, javdb_api_host: item.options?.api_host || 'https://api.btyjscl.com',
    host: item.host,
    interval: item.interval,
    priority: item.priority,
    cookie: '',
    bypass_first: item.bypass_first,
    code_rule: item.code_rule || '',
    parser: item.parser || '', options_text: JSON.stringify(item.options || {}, null, 2), proxy: '',
  }
}

async function save() {
  const key = editing.value
  const payload = { ...draft.value }
  if (!editingItem.value?.builtin) {
    try { payload.options = JSON.parse(payload.options_text || '{}') } catch { toast.error('解析规则需要合法 JSON'); return }
  } else { delete payload.parser }
  if (key === 'javdb') payload.options = { ...(editingItem.value?.options || {}), api_enabled: !!payload.javdb_api_enabled, api_host: payload.javdb_api_host }
  delete payload.javdb_api_enabled; delete payload.javdb_api_host
  delete payload.options_text
  if (clearProxy.value) payload.proxy = null
  else if (!payload.proxy) delete payload.proxy
  // Cookie 框打开时不回显已有值（避免泄露到页面上），所以「留空」只能
  // 表示「不修改」—— 否则每次只改间隔都会把 cookie 误清掉。
  // 想真的清除得走 clearCookie 这个显式开关
  if (clearCookie.value) {
    payload.cookie = ''
  } else if (!payload.cookie) {
    delete payload.cookie
  }
  payload.interval = Number(payload.interval) || 0
  payload.priority = Number(payload.priority) || 0

  try {
    await updateDataSource(key, payload)
    toast.success(clearCookie.value ? '已保存，Cookie 已清除' : '已保存')
    editing.value = null
    await load()
  } catch (err) {
    toast.error(err.message)
  }
}

onMounted(load)
</script>

<template>
  <PagePanel header-label="数据源选项" content-class="space-y-4">
    <template #navigation>
      <nav class="flex gap-2" aria-label="数据源类型">
        <RouterLink v-for="tab in [{ name: '影片与其他', key: '' }, { name: '演员数据源', key: 'actors' }]"
          :key="tab.key" :to="{ name: 'DataSource', query: tab.key ? { tab: tab.key } : {} }"
          :class="actorTab === !!tab.key ? 'btn-primary' : 'btn-ghost'">{{ tab.name }}</RouterLink>
      </nav>
    </template>
    <template v-if="!actorTab" #header>

    <div class="flex flex-wrap items-center gap-2">
      <p class="text-xs text-gray-500">点击卡片可改地址、请求间隔与 Cookie</p>
      <button class="btn-ghost ml-auto px-3 py-1.5 text-xs" @click="openCreate">
        添加数据源
      </button>
      <button
        class="btn-ghost px-3 py-1.5 text-xs"
        :disabled="checkingAll || checking.size > 0"
        @click="checkAll"
      >
        {{ checkingAll ? '测试中…' : '测试全部' }}
      </button>
    </div>
    </template>


    <LoadingBlock v-if="loading && hasLoaded" :rows="0" label="正在更新数据源，保留当前内容…" />
    <LoadingBlock v-if="loading && !hasLoaded" :rows="4" />

    <template v-else>
      <section v-if="actorTab" class="space-y-4">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <h2 class="text-lg font-medium">演员数据源</h2>
          <RouterLink :to="{ name: 'Actors' }" class="text-xs text-brand">前往演员管理 →</RouterLink>
        </div>
        <p class="text-xs text-gray-500">补头像时按顺序查找，未命中再尝试影片站点。补齐资料只填缺项，保留已锁定头像。</p>
        <article v-for="item in [...portraits, ...actors.filter(i => i.key === 'wikidata')]" :key="item.key" class="card space-y-2">
          <div class="flex flex-wrap items-center gap-3">
            <h3 class="font-medium">{{ item.name }}</h3>
            <span class="text-xs text-gray-500">{{ item.key === 'wikidata' ? '生日、身高和简介' : '头像 · 第 ' + (portraits.indexOf(item) + 1) + ' 顺位' }}</span>
            <button role="switch" :aria-checked="item.enabled" :aria-label="item.name" class="btn-ghost ml-auto" @click="toggle(item)">{{ item.enabled ? '已启用' : '已停用' }}</button>
          </div>
          <p class="break-all text-xs text-gray-500">{{ item.host }}</p>
          <div class="flex flex-wrap items-center gap-2">
            <button class="btn-ghost" @click="open(item)">设置</button>
            <button class="btn-ghost" :disabled="isChecking(item)" @click="check(item)">{{ isChecking(item) ? '测试中…' : '测试连接' }}</button>
            <button v-if="item.key !== 'wikidata' && portraits.length > 1" class="btn-ghost" :disabled="reordering"
              @click="move(item, portraits.indexOf(item) ? -1 : 1)">{{ portraits.indexOf(item) ? '上移' : '下移' }}</button>
            <span v-if="!isChecking(item)" role="status" class="text-xs text-gray-500">{{ STATUS[item.status].text }} {{ item.status_message }}</span>
          </div>
        </article>
        <p v-if="!actors.length" class="text-sm text-gray-500">暂无演员源，请检查服务版本或恢复已移除的源。</p>
      </section>
      <template v-else>
      <!-- 已接入抓取的源 -->
      <div class="space-y-2">
        <p class="text-xs text-gray-500">
          已接入抓取
          <span class="text-gray-600">
            · 拖左侧手柄调整顺序（也可选中后按 ↑ ↓），靠前的源优先出结果
          </span>
        </p>
        <div class="grid gap-3 sm:grid-cols-2 xl:grid-cols-3 2xl:grid-cols-4">
          <div
            v-for="(item, index) in usable"
            :key="item.key"
            class="card cursor-pointer space-y-2 transition-colors hover:border-gray-700"
            :class="[
              dragKey === item.key ? 'opacity-40' : '',
              dropKey === item.key ? 'border-brand' : '',
            ]"
            @click="open(item)"
            @dragover="onDragOver(item, $event)"
            @dragleave="onDragLeave(item, $event)"
            @drop.prevent="onDrop(item)"
          >
            <div class="flex items-center gap-2">
              <!-- 手柄单独可拖：整卡可拖会吃掉点击（卡片点开设置）与文本选择 -->
              <button
                class="-ml-1 shrink-0 cursor-grab px-1 text-[11px] tabular-nums text-gray-600 hover:text-gray-300 active:cursor-grabbing"
                draggable="true"
                :title="`抓取顺序第 ${index + 1} 位，拖动可调整；也可用 ↑ ↓ 键`"
                @click.stop
                @dragstart="onDragStart(item, $event)"
                @dragend="onDragEnd"
                @keydown.up.prevent="move(item, -1)"
                @keydown.down.prevent="move(item, 1)"
              >
                <span class="mr-0.5 tracking-tighter text-gray-700">⠿</span>{{ index + 1 }}
              </button>
              <span class="h-2 w-2 shrink-0 rounded-full" :class="STATUS[item.status].dot" />
              <span class="truncate text-sm font-medium text-gray-200">{{ item.name }}</span>
              <span
                v-if="item.protected"
                class="badge shrink-0 bg-sky-950 text-sky-300"
                title="核心数据源，不可删除"
              >
                核心
              </span>
              <button
                class="ml-auto shrink-0"
                :title="item.enabled ? '已启用' : '已停用'"
                @click.stop="toggle(item)"
              >
                <span
                  class="flex h-4 w-8 items-center rounded-full px-0.5 transition-colors"
                  :class="item.enabled ? 'bg-brand' : 'bg-gray-700'"
                >
                  <span
                    class="h-3 w-3 rounded-full bg-white transition-transform"
                    :class="item.enabled ? 'translate-x-4' : ''"
                  />
                </span>
              </button>
            </div>

            <p class="truncate text-[11px] text-gray-500">{{ item.host }}</p>

            <div class="flex flex-wrap items-center gap-1.5">
              <span v-if="item.interval" class="badge bg-gray-800 text-gray-400">
                CD {{ item.interval }}s
              </span>
              <span v-if="item.bypass_first" class="badge bg-amber-950 text-amber-300">
                需过盾
              </span>
              <span v-if="item.has_cookie" class="badge bg-gray-800 text-gray-400">
                已配 Cookie
              </span>
              <span
                v-if="item.code_rule"
                class="badge max-w-[9rem] truncate bg-indigo-950 text-indigo-300"
                :title="`番号规则：${item.code_rule}`"
              >
                {{ ruleLabel(item.code_rule) }}
              </span>
              <button
                class="btn-ghost ml-auto px-2 py-0.5 text-[11px]"
                :disabled="isChecking(item)"
                @click.stop="check(item)"
              >
                {{ isChecking(item) ? '测试中' : '测试' }}
              </button>
              <button
                v-if="!item.protected"
                class="btn-ghost px-2 py-0.5 text-[11px] text-red-400 hover:bg-red-950"
                :disabled="removingKey === item.key"
                @click.stop="remove(item)"
              >
                删除
              </button>
            </div>

            <p v-if="!isChecking(item) && item.status_message" class="text-[11px] text-gray-600">
              {{ item.status_message }}
            </p>
          </div>
        </div>
      </div>

      <!-- 字幕源。按顺序尝试，命中简体中文即停 -->
      <div v-if="subtitles.length" class="space-y-2 border-t border-gray-800 pt-4">
        <p class="text-xs text-gray-500">
          字幕源（按顺序尝试，命中简体中文即停。抓取开关在「设置 › 字幕」）
        </p>
        <div class="grid gap-3 sm:grid-cols-2 xl:grid-cols-3 2xl:grid-cols-4">
          <div
            v-for="item in subtitles"
            :key="item.key"
            class="card cursor-pointer space-y-2 transition-colors hover:border-gray-700"
            @click="open(item)"
          >
            <div class="flex items-center gap-2">
              <span class="h-2 w-2 shrink-0 rounded-full" :class="STATUS[item.status].dot" />
              <span class="truncate text-sm text-gray-300">{{ item.name }}</span>
              <span
                v-if="!item.enabled"
                class="badge shrink-0 bg-gray-800 text-gray-500"
              >
                已停用
              </span>
              <button
                class="ml-auto shrink-0"
                :aria-label="`${item.enabled ? '停用' : '启用'}${item.name}`"
                :title="item.enabled ? '已启用' : '已停用'"
                @click.stop="toggle(item)"
              >
                <span class="flex h-4 w-8 items-center rounded-full px-0.5 transition-colors" :class="item.enabled ? 'bg-brand' : 'bg-gray-700'">
                  <span class="h-3 w-3 rounded-full bg-white transition-transform" :class="item.enabled ? 'translate-x-4' : ''" />
                </span>
              </button>
              <button
                class="btn-ghost ml-auto shrink-0 px-2 py-0.5 text-[11px]"
                :disabled="isChecking(item)"
                @click.stop="check(item)"
              >
                {{ isChecking(item) ? '测试中' : '测试' }}
              </button>
            </div>
            <p class="truncate text-[11px] text-gray-500">{{ item.host }}</p>
            <p v-if="!isChecking(item) && item.status_message" class="text-[11px] text-gray-600">
              {{ item.status_message }}
            </p>
          </div>
        </div>
      </div>

      <!-- 不参与详情抓取：榜单专用源（javlibrary）与自定义源 -->
      <div v-if="registered.length" class="space-y-2 border-t border-gray-800 pt-4">
        <p class="text-xs text-gray-500">
          不参与详情抓取（可测连通性，因此不排序）
          · 资源爬虫在「发现 → 资源库」运行
        </p>
        <div class="grid gap-3 sm:grid-cols-2 xl:grid-cols-3 2xl:grid-cols-4">
          <div
            v-for="item in registered"
            :key="item.key"
            class="card cursor-pointer space-y-2 opacity-70 transition-colors hover:border-gray-700 hover:opacity-100"
            @click="open(item)"
          >
            <div class="flex items-center gap-2">
              <span class="h-2 w-2 shrink-0 rounded-full" :class="STATUS[item.status].dot" />
              <span class="truncate text-sm text-gray-300">{{ item.name }}</span>
              <span v-if="item.kind === 'resource'" class="badge bg-emerald-950 text-emerald-300">资源爬虫</span>
              <span
                v-if="!item.builtin"
                class="badge shrink-0 bg-gray-800 text-gray-400"
              >
                自定义
              </span>
              <span
                v-if="item.has_parser"
                class="badge shrink-0 bg-sky-950 text-sky-300"
                title="用于榜单抓取（最想看/女优榜），不参与番号详情检索"
              >
                榜单源
              </span>
              <button
                class="btn-ghost ml-auto shrink-0 px-2 py-0.5 text-[11px]"
                :disabled="isChecking(item)"
                @click.stop="check(item)"
              >
                {{ isChecking(item) ? '测试中' : '测试' }}
              </button>
              <button
                v-if="!item.protected"
                class="btn-ghost shrink-0 px-2 py-0.5 text-[11px] text-red-400 hover:bg-red-950"
                :disabled="removingKey === item.key"
                @click.stop="remove(item)"
              >
                删除
              </button>
            </div>
            <p class="truncate text-[11px] text-gray-500">{{ item.host }}</p>
            <div v-if="item.bypass_first">
              <span class="badge bg-amber-950 text-amber-300">需过盾</span>
            </div>
            <p v-if="!isChecking(item) && item.status_message" class="text-[11px] text-gray-600">
              {{ item.status_message }}
            </p>
          </div>
        </div>
      </div>

      <!-- 已删除的内置源，随时可以找回来 -->
      </template>
      <div v-if="removed.length" class="space-y-2 border-t border-gray-800 pt-4">
        <p class="text-xs text-gray-500">已删除的内置源（恢复会重置为默认配置）</p>
        <div class="flex flex-wrap gap-2">
          <button
            v-for="entry in removed"
            :key="entry.key"
            class="btn-ghost px-3 py-1 text-xs text-gray-400"
            @click="restore(entry)"
          >
            {{ entry.name }} <span class="text-gray-600">· 恢复</span>
          </button>
        </div>
      </div>
    </template>

    <!-- 详细设置 -->
    <div
      v-if="editing"
      class="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4"
      @click.self="editing = null"
    >
      <div class="card max-h-[calc(100dvh-2rem)] w-full max-w-md space-y-3 overflow-y-auto">
        <p class="text-sm font-medium text-gray-200">{{ editing }} 设置</p>
        <template v-if="!editingItem?.builtin">
          <label class="label">解析方式</label>
          <select v-model="draft.parser" class="input"><option value="">仅检查连通性</option><option value="http_json">JSON 接口</option><option value="http_html">网页 CSS 规则</option></select>
          <textarea v-if="draft.parser" v-model="draft.options_text" class="input font-mono text-xs" rows="7" aria-label="自定义解析规则" />
        </template>
        <template v-if="editing === 'javdb'"><label class="flex items-center gap-2 text-xs"><input v-model="draft.javdb_api_enabled" type="checkbox" />启用备用 API（含无码、FC2 榜单及影片详情）</label><input v-if="draft.javdb_api_enabled" v-model="draft.javdb_api_host" class="input" aria-label="JavDB 备用 API 地址" /></template>
        <label class="label">独立代理（留空不修改）</label>
        <input v-model="draft.proxy" class="input" type="password" autocomplete="new-password" placeholder="http://proxy:port" />
        <label v-if="editingItem?.has_proxy" class="flex items-center gap-2 text-xs text-gray-400"><input v-model="clearProxy" type="checkbox" />清除独立代理，使用全局代理</label>

        <div>
          <label class="label">地址</label>
          <input v-model="draft.host" class="input" placeholder="https://example.com" />
        </div>

        <div class="grid gap-3 sm:grid-cols-2">
          <div>
            <label class="label">请求间隔（秒）</label>
            <input v-model="draft.interval" class="input" placeholder="0 表示用默认" />
          </div>
          <div>
            <label class="label">优先级</label>
            <input v-model="draft.priority" class="input" placeholder="越小越优先" />
          </div>
        </div>

        <div>
          <label class="label">Cookie</label>
          <textarea
            v-model="draft.cookie"
            class="input font-mono text-xs"
            :disabled="clearCookie"
            rows="2"
            placeholder="留空表示不修改"
          />
          <!-- 输入框不回显已有值，所以「留空」只能表示不修改。
               清除得有个显式开关，否则配错的 cookie 永远删不掉 -->
          <label
            v-if="editingItem?.has_cookie"
            class="mt-1.5 flex items-center gap-2 text-[11px] text-gray-400"
          >
            <input
              v-model="clearCookie"
              type="checkbox"
              class="h-3.5 w-3.5 accent-red-500"
            />
            清除已配置的 Cookie
          </label>
        </div>

        <div v-if="editingItem?.kind !== 'actor'">
          <label class="label">番号规则</label>
          <input
            v-model="draft.code_rule"
            class="input font-mono text-xs"
            placeholder="留空表示不限制"
          />
          <!-- 抓取时多个源并发跑，拿 SSIS-001 去问只收 FC2 的站是必然的
               404，白占一个并发位。规则就是用来剪掉这些组合的 -->
          <p class="mt-1 text-[11px] leading-relaxed text-gray-600">
            控制哪些番号会问这个源。<code class="text-gray-500">only:FC2,SIRO</code>
            只问这些前缀；<code class="text-gray-500">skip:MD,MDX</code> 排除这些前缀；
            <code class="text-gray-500">date</code> 指日期型番号（032416_267）。
            两条可用 <code class="text-gray-500">;</code> 分隔。
          </p>
        </div>

        <label class="flex items-center gap-2">
          <input v-model="draft.bypass_first" type="checkbox" class="h-4 w-4 accent-emerald-500" />
          <span class="text-sm text-gray-400">直接走反爬绕过服务</span>
        </label>

        <div class="flex items-center gap-2 pt-1">
          <button
            v-if="editingItem && !editingItem.protected"
            class="btn-ghost px-3 py-1.5 text-xs text-red-400 hover:bg-red-950"
            :disabled="removingKey === editing"
            @click="remove(editingItem)"
          >
            删除
          </button>
          <span v-else-if="editingItem" class="text-[11px] text-gray-600">
            核心数据源不可删除
          </span>
          <button class="btn-ghost ml-auto px-3 py-1.5 text-xs" @click="editing = null">
            取消
          </button>
          <button class="btn-primary px-3 py-1.5 text-xs" @click="save">保存</button>
        </div>
      </div>
    </div>

    <!-- 新增自定义源 -->
    <div
      v-if="creating"
      class="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4"
      @click.self="creating = false"
    >
      <div class="card max-h-[calc(100dvh-2rem)] w-full max-w-md space-y-3 overflow-y-auto">
        <p class="text-sm font-medium text-gray-200">添加数据源</p>
        <p class="text-[11px] text-gray-600">
          可接入 JSON 接口或按 CSS 规则抓取网页，返回番号必须与目标一致。
        </p>
        <label class="label">解析方式</label>
        <select v-model="newSource.parser" class="input"><option value="">仅检查连通性</option><option value="http_json">JSON 接口</option><option value="http_html">网页 CSS 规则</option></select>
        <template v-if="newSource.parser">
          <label class="label">解析规则（JSON）</label>
          <p class="text-xs text-gray-500">detail_url 包含 {code}；fields 填 JSON 字段路径，selectors 填 CSS 选择器。必须配置 code 和 title。</p>
          <textarea v-model="newSource.options_text" class="input font-mono text-xs" rows="7" aria-label="新增源解析规则" />
        </template>

        <div class="grid gap-3 sm:grid-cols-2">
          <div>
            <label class="label">标识</label>
            <input v-model="newSource.key" class="input" placeholder="如 mysite" />
          </div>
          <div>
            <label class="label">显示名</label>
            <input v-model="newSource.name" class="input" placeholder="留空则用标识" />
          </div>
        </div>

        <div>
          <label class="label">地址</label>
          <input v-model="newSource.host" class="input" placeholder="https://example.com" />
        </div>

        <div class="grid gap-3 sm:grid-cols-2">
          <div>
            <label class="label">请求间隔（秒）</label>
            <input v-model="newSource.interval" class="input" placeholder="0 表示用默认" />
          </div>
          <div>
            <label class="label">优先级</label>
            <input v-model="newSource.priority" class="input" placeholder="越小越优先" />
          </div>
        </div>

        <label class="flex items-center gap-2">
          <input
            v-model="newSource.bypass_first"
            type="checkbox"
            class="h-4 w-4 accent-emerald-500"
          />
          <span class="text-sm text-gray-400">直接走反爬绕过服务</span>
        </label>

        <div class="flex justify-end gap-2 pt-1">
          <button class="btn-ghost px-3 py-1.5 text-xs" @click="creating = false">取消</button>
          <button class="btn-primary px-3 py-1.5 text-xs" @click="create">添加</button>
        </div>
      </div>
    </div>
  </PagePanel>
</template>
