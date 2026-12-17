<script setup>
import DetailPager from '@/components/DetailPager.vue'
import { useVisibleTimers } from '@/composables/useVisibleTimers'
const { setTimeout, clearTimeout, setInterval, clearInterval } = useVisibleTimers()
import http from '@/api'
import ModalDialog from '@/components/ModalDialog.vue'
import UpgradePreview from '@/components/UpgradePreview.vue'
import MediaTrash from '@/components/MediaTrash.vue'
import PagePanel from '@/components/PagePanel.vue'
import { computed, onMounted, onUnmounted, ref } from 'vue'
import {
  batchDeleteMediaLinks, batchDropMediaLinkRecords, deleteMediaLink,
  dropMediaLinkRecord, fetchSubtitle, generateReview, getMediaLinkStats,
  getReview, listMediaLinkOrphans, listMediaLinks, previewMediaLinkDelete,
  pruneMediaLinks, recoverMediaLinks, registerMediaLink,
  previewMediaDuplicates, mergeMediaDuplicates,
  startGlobalMediaDuplicates, getGlobalMediaDuplicates, cancelGlobalMediaDuplicates,
} from '@/api'
import { revealDetails } from '@/utils/statNavigation'
import { useToast } from '@/composables/useToast'
import LoadingBlock from '@/components/LoadingBlock.vue'
import ScrapeMetadataDetail from '@/components/ScrapeMetadataDetail.vue'

const detailOpen = ref(false), detailRow = ref(null)
async function turnDetail(step) {
  const previous = page.value
  page.value += step
  clearPicked()
  await load()
  const next = items.value.at(step > 0 ? 0 : -1)
  if (!next) {
    page.value = previous
    await load()
  } else if (detailOpen.value) showDetail(next)
}
function showDetail(row) { detailRow.value = row; detailOpen.value = true }
defineExpose({ refresh: () => { load(); reloadStats() } })

const toast = useToast()

const washOpen = ref(false), washBusy = ref(false), washPolicy = ref(null)
const washCode = ref(''), washPlan = ref(null)
const priorities = { quality: '画质与码率', subtitle: '有字幕', edition: '版本偏好' }
function orderPreference(index, delta) {
  const list = washPolicy.value.priority
  list.splice(index + delta, 0, ...list.splice(index, 1))
}
function displayPolicy(data) {
  washPolicy.value = { ...data, protected: data.protected.join('、'), upgrade_codes: data.upgrade_codes.join('、') }
}
async function openWash(code = '') {
  if (washBusy.value) return
  washBusy.value = true
  washPlan.value = null
  washCode.value = code
  try {
    displayPolicy(await http.get('/medialinks/wash-policy'))
    washOpen.value = true
  } catch (err) { toast.error(err.message) } finally { washBusy.value = false }
  if (code && washOpen.value) await trialWash()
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
      reloadAfterTrash()
      globalDuplicateOpen.value = false
      washOpen.value = false
      toast.success('旧版已移入回收站，下载源和种子保留')
    } else washPlan.value = data
  } catch (err) { toast.error(err.message) } finally { washBusy.value = false }
}

const items = ref([])
const total = ref(0)
const page = ref(1)
// 每页条数可调：后端对当前页逐条探测文件是否存在，页越大越慢
const size = ref(20)
const SIZE_OPTIONS = [20, 50, 100]
const keyword = ref('')
const missingOnly = ref(false)
// 排序与体积/字幕筛选。都由后端下推成 SQL，翻页不碰磁盘
const sort = ref('time')
const minGb = ref('')
const maxGb = ref('')
const subtitleFilter = ref('')
const loading = ref(false)

// 视图模式：all = 全部关联，orphan = 下载侧已删但媒体库仍在的那批。
// 两者数据源不同（后者要问下载器），共用搜索框与分页，切换时重置页码
const view = ref('all')
const isOrphan = computed(() => view.value === 'orphan')
const listScope = computed(() => JSON.stringify([view.value, keyword.value.trim(), missingOnly.value, sort.value, minGb.value, maxGb.value, subtitleFilter.value, page.value, size.value]))
let loadedScope = '', listRequest = 0, listDisposed = false
onUnmounted(() => { listDisposed = true; listRequest++ })
const orphanSourceGone = ref(0)
const orphanTorrentGone = ref(0)

// 多选。按 link_path 选而不是 code —— 同一番号可能有多条链接，
// 用户勾的是具体哪一条。不复用 useCodeSelection：那个是按 code 组织的，
// 动作也写死成订阅/取消订阅。
// 两个视图共用这一套：全部关联按番号分组，多勾一层组级复选框，
// 落到底下仍是一串 link_path，批量接口不用区分是从哪个视图来的
const trash = ref(null)
function reloadAfterTrash() {
  clearPicked()
  load()
  loadStats()
  loadMissing()
}
const picked = ref(new Set())
const batching = ref(false)
// 批量删除的确认框。真删文件不可逆，必须再问一次
const batchConfirm = ref('')

const pickedCount = computed(() => picked.value.size)
// 选中记录的体积合计。按 link_path 选，同一份数据被选中多条时
// 仍要去重，否则报出的"可腾出空间"会虚高
const pickedSize = computed(() =>
  sumSize(items.value.filter((i) => picked.value.has(i.link_path))),
)
const allPicked = computed(
  () => items.value.length > 0 && items.value.every((i) => picked.value.has(i.link_path)),
)

function isPicked(path) {
  return picked.value.has(path)
}

function togglePick(path) {
  // Set 原地改动不触发响应式，得换新实例
  const next = new Set(picked.value)
  next.has(path) ? next.delete(path) : next.add(path)
  picked.value = next
}

function togglePickAll() {
  const next = new Set(picked.value)
  const paths = items.value.map((i) => i.link_path)
  if (allPicked.value) paths.forEach((p) => next.delete(p))
  else paths.forEach((p) => next.add(p))
  picked.value = next
}

// 组级勾选：整组链接一起选中或取消。全部关联视图按番号分组，
// 用户想删的通常是「这个番号的全部」，逐条勾太啰嗦
function groupPicked(group) {
  return group.links.every((l) => picked.value.has(l.link_path))
}

// 组内选中了一部分。复选框要显示成半选，否则跟"没选"看着一样
function groupPartial(group) {
  return !groupPicked(group) && group.links.some((l) => picked.value.has(l.link_path))
}

function toggleGroup(group) {
  const next = new Set(picked.value)
  const paths = group.links.map((l) => l.link_path)
  // 半选时按"补齐整组"处理 —— 点一下把剩下的也勾上，比先清空再点两下顺手
  if (groupPicked(group)) paths.forEach((p) => next.delete(p))
  else paths.forEach((p) => next.add(p))
  picked.value = next
}

function clearPicked() {
  picked.value = new Set()
}
const stats = ref(null)
// 失效数要全表探测磁盘，NAS 上可能几十秒，跟总数分开请求单独渲染
const missing = ref(null)
const missingLoading = ref(false)
const deleteEnabled = ref(false)
const libraryPath = ref('')

// 手工登记
const registerOpen = ref(false)
const registerDraft = ref({ code: '', source_path: '', link_path: '' })
const registering = ref(false)

// 删除确认。必须先看过演练结果才能真删，避免误删
const confirming = ref(null)
const preview = ref(null)
const previewing = ref(false)
const deleting = ref(false)
const merging = ref(false), mergeChecking = ref(false), mergeGroup = ref(null), mergePlan = ref(null)
const mergeKeep = ref('')
const globalDuplicateOpen = ref(false), globalDuplicateState = ref(null)
const globalDuplicateHash = ref(false), globalDuplicateBusy = ref(false)
const globalDuplicatePage = ref(1), globalDuplicateKeep = ref({})
let globalDuplicateTimer = null, globalDuplicateEpoch = 0
const globalDuplicatePages = computed(() => Math.max(1, Math.ceil((globalDuplicateState.value?.group_total || 0) / 10)))
const duplicateMatchLabels = {
  hardlink: '同 inode 硬链接', same_content: '内容完全相同', different_content: '内容不同',
  different_part: '不同分段', unverified: '待内容校验', unavailable: '路径不可用', changed: '文件已变化',
}
const duplicatePhaseLabels = {
  queued: '排队中', inventory: '检查登记文件', hash: '校验视频内容', finalizing: '核对快照',
  cancelling: '正在取消', cancelled: '已取消', finished: '检索完成', failed: '检索失败', idle: '尚未检索',
}
function stopGlobalDuplicatePolling() {
  clearTimeout(globalDuplicateTimer)
  globalDuplicateTimer = null
  globalDuplicateEpoch += 1
}
async function refreshGlobalDuplicates() {
  stopGlobalDuplicatePolling()
  const epoch = globalDuplicateEpoch
  try {
    const data = await getGlobalMediaDuplicates(globalDuplicatePage.value, 10)
    if (!globalDuplicateOpen.value || epoch !== globalDuplicateEpoch) return
    globalDuplicateState.value = data
    globalDuplicatePage.value = data.page
    if (data.running) globalDuplicateHash.value = data.hashes
    if (data.running) globalDuplicateTimer = setTimeout(refreshGlobalDuplicates, 1500)
  } catch (err) {
    if (globalDuplicateOpen.value && epoch === globalDuplicateEpoch) toast.error(err.message)
  }
}
function toggleGlobalDuplicates() {
  globalDuplicateOpen.value = !globalDuplicateOpen.value
  if (globalDuplicateOpen.value) refreshGlobalDuplicates()
  else stopGlobalDuplicatePolling()
}
async function startGlobalDuplicates() {
  globalDuplicateBusy.value = true
  try {
    await startGlobalMediaDuplicates(globalDuplicateHash.value)
    globalDuplicateKeep.value = {}
    globalDuplicatePage.value = 1
    await refreshGlobalDuplicates()
  } catch (err) { toast.error(err.message) }
  finally { globalDuplicateBusy.value = false }
}
async function cancelGlobalDuplicates() {
  globalDuplicateBusy.value = true
  try {
    await cancelGlobalMediaDuplicates(globalDuplicateState.value.scan_id)
    await refreshGlobalDuplicates()
  } catch (err) { toast.error(err.message) }
  finally { globalDuplicateBusy.value = false }
}
function globalDuplicateTurnPage(direction) {
  globalDuplicatePage.value = Math.min(globalDuplicatePages.value, Math.max(1, globalDuplicatePage.value + direction))
  refreshGlobalDuplicates()
}
function openGlobalDuplicateMerge(group) {
  const keep = globalDuplicateKeep.value[group.code]
  if (!keep) return
  openMerge(group)
  mergeKeep.value = keep
}
onUnmounted(stopGlobalDuplicatePolling)
function openMerge(group) {
  mergeGroup.value = group
  mergeKeep.value = group.links.find(l => l.link_exists && l.source_path !== l.link_path)?.link_path
    || group.links.find(l => l.link_exists)?.link_path || ''
  mergePlan.value = null
}
async function checkDuplicates() {
  mergeChecking.value = true
  mergePlan.value = null
  try {
    mergePlan.value = await previewMediaDuplicates({ code: mergeGroup.value.code, keep_path: mergeKeep.value })
  } catch (err) { toast.error(err.message) }
  finally { mergeChecking.value = false }
}
async function confirmMerge() {
  const plan = mergePlan.value
  merging.value = true
  try {
    const data = await mergeMediaDuplicates({ code: plan.code, keep_path: plan.keep_path, token: plan.token })
    toast.success(`已合并 ${data.removed.length} 个重复视频，下载源和种子保留`)
    mergeGroup.value = null
    await Promise.all([load(), reloadStats()])
    if (globalDuplicateOpen.value) await refreshGlobalDuplicates()
  } catch (err) {
    toast.error(err.message)
    mergePlan.value = null
    await load()
  } finally { merging.value = false }
}

const pages = computed(() => Math.max(1, Math.ceil(total.value / size.value)))

// 当前页覆盖的区间，显示成「第 1–20 条 / 共 41 条」
const rangeStart = computed(() => (total.value ? (page.value - 1) * size.value + 1 : 0))
const rangeEnd = computed(() => Math.min(page.value * size.value, total.value))

// 同一番号的多条链接归到一起显示，转种/多集时列表才不会散开
const grouped = computed(() => {
  const map = new Map()
  items.value.forEach((item) => {
    if (!map.has(item.code)) map.set(item.code, [])
    map.get(item.code).push(item)
  })
  return [...map.entries()].map(([code, links]) => ({
    code,
    links,
    // 字幕按番号汇总：还在的链接里有几处已有字幕。
    // 部分命中要能看出来 —— 分类目录各放一份时，只有一处有字幕就该补
    subtitled: links.filter((l) => l.has_subtitle).length,
    liveCount: links.filter((l) => l.link_exists).length,
    // 这一组占多少磁盘。同 inode 的多条链接共享一份数据，去重后再加，
    // 否则分类目录各放一份会把体积算成好几倍
    size: sumSize(links),
  }))
})

function fileName(path) {
  return (path || '').split(/[\\/]/).pop() || path
}

// 字节数转可读体积。影片动辄几个 G，主力单位是 GB
function formatSize(bytes) {
  if (bytes === null || bytes === undefined) return ''
  if (!bytes) return '0 B'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  let value = bytes
  let unit = 0
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024
    unit += 1
  }
  return `${value.toFixed(value >= 10 || unit === 0 ? 0 : 1)} ${units[unit]}`
}

// 一组链接实际占用的字节数。硬链接共享 inode，同一份数据在多个分类目录
// 里各有一条记录，直接相加会算成好几倍 —— 按 inode 去重后再累加。
// inode 缺失时（跨文件系统）退回按源文件路径去重
function sumSize(links) {
  const seen = new Set()
  let total = 0
  links.forEach((l) => {
    if (l.size === null || l.size === undefined) return
    const key = l.inode ? `${l.device}:${l.inode}` : `p:${l.source_path}`
    if (seen.has(key)) return
    seen.add(key)
    total += l.size
  })
  return total
}

function shortTime(value) {
  if (!value) return ''
  return value.slice(0, 16).replace('T', ' ')
}

// 扣留中的记录还剩多久被删。与监控目录页的口径保持一致
function deleteLabel(hold) {
  const left = hold.seconds_left || 0
  if (left <= 0) return '下轮对账将删除'
  if (left >= 3600) return `${Math.ceil(left / 3600)} 小时后删除`
  if (left >= 60) return `${Math.ceil(left / 60)} 分钟后删除`
  return `${left} 秒后删除`
}

async function load() {
  const id = ++listRequest, scope = listScope.value
  if (scope !== loadedScope) { items.value = []; total.value = 0 }
  loading.value = true
  try {
    // refresh 只在用户显式点「重新扫描」时为真：默认走后端缓存，
    // 否则翻一次页就要重拉一遍下载器全量种子清单
    const data = isOrphan.value
      ? await listMediaLinkOrphans({
          keyword: keyword.value.trim(),
          page: page.value,
          size: size.value,
        })
      : await listMediaLinks({
          keyword: keyword.value.trim(),
          missing_only: missingOnly.value,
          sort: sort.value,
          // 空字符串不传，交给后端的 0（不限）默认值
          min_gb: Number(minGb.value) || 0,
          max_gb: Number(maxGb.value) || 0,
          subtitle: subtitleFilter.value,
          page: page.value,
          size: size.value,
        })
    if (listDisposed || id !== listRequest || scope !== listScope.value) return
    items.value = data.items || []
    loadedScope = scope
    total.value = data.total || 0
    deleteEnabled.value = !!data.delete_enabled
    if (isOrphan.value) {
      orphanSourceGone.value = data.source_gone || 0
      orphanTorrentGone.value = data.torrent_gone || 0
    } else {
      libraryPath.value = data.library_path || ''
    }
  } catch (err) {
    if (!listDisposed && id === listRequest) toast.error(err.message)
  } finally {
    if (!listDisposed && id === listRequest) loading.value = false
  }
}

// 重新扫描：绕过后端缓存，重新问一次下载器与磁盘
async function rescanOrphans() {
  const id = ++listRequest, scope = listScope.value
  loading.value = true
  try {
    const data = await listMediaLinkOrphans({
      keyword: keyword.value.trim(),
      page: page.value,
      size: size.value,
      refresh: true,
    })
    if (listDisposed || id !== listRequest || scope !== listScope.value) return
    items.value = data.items || []
    loadedScope = scope
    total.value = data.total || 0
    orphanSourceGone.value = data.source_gone || 0
    orphanTorrentGone.value = data.torrent_gone || 0
    // 重扫后列表内容可能整批变了，旧的选中已对不上眼前所见
    clearPicked()
    toast.success(`扫描完成，共 ${data.total || 0} 条`)
  } catch (err) {
    if (!listDisposed && id === listRequest) toast.error(err.message)
  } finally {
    if (!listDisposed && id === listRequest) loading.value = false
  }
}

function switchView(next) {
  if (view.value === next) return
  view.value = next
  page.value = 1
  // 「只看已丢失」是全部视图的筛选，切到孤儿视图后不再适用
  if (next === 'orphan') missingOnly.value = false
  clearPicked()
  load()
}

// 纯 SQL 聚合，立刻返回
async function loadStats() {
  try {
    stats.value = await getMediaLinkStats(false)
  } catch {
    // 概览拿不到不影响列表
  }
}

// 全表磁盘探测，慢。单独跑，让前三个数先出来
async function loadMissing() {
  missingLoading.value = true
  try {
    const data = await getMediaLinkStats(true)
    missing.value = data.missing
    // 占用总量也出自这一趟探测。前三个数由 loadStats 先填好，
    // 这里只补上慢的那两个，别把已显示的覆盖成 undefined
    if (stats.value) {
      stats.value.size_bytes = data.size_bytes
      stats.value.size_files = data.size_files
      stats.value.size_pending = data.size_pending
    } else {
      stats.value = data
    }
  } catch {
    missing.value = null
    if (stats.value) stats.value.size_bytes = null
  } finally {
    missingLoading.value = false
  }
}

// 增删之后两份都要刷新
function reloadStats() {
  return Promise.all([loadStats(), loadMissing()])
}

function search() {
  page.value = 1
  // 选中的多半已被筛掉，留着就成了「删掉屏幕上看不见的东西」
  clearPicked()
  load()
}

function openStat(kind) {
  view.value = 'all'; keyword.value = ''; sort.value = kind === 'size' ? 'size_desc' : 'time'
  minGb.value = ''; maxGb.value = ''; subtitleFilter.value = ''; missingOnly.value = kind === 'missing'
  search()
  revealDetails('media-link-results')
}
function toggleMissing() {
  missingOnly.value = !missingOnly.value
  page.value = 1
  // 同 search()：换了筛选条件，选中的多半已被筛掉，留着就成了
  // 「删掉屏幕上看不见的东西」
  clearPicked()
  load()
}

// 排序或筛选变了都要回到第一页：还停在第 5 页很可能已经越界，
// 看到的会是空列表
function applyFilters() {
  page.value = 1
  clearPicked()
  load()
}

function resetFilters() {
  sort.value = 'time'
  minGb.value = ''
  maxGb.value = ''
  subtitleFilter.value = ''
  missingOnly.value = false
  applyFilters()
}

// 有没有正在生效的筛选。决定「清除筛选」按钮是否出现
const filtering = computed(() =>
  sort.value !== 'time' || !!minGb.value || !!maxGb.value
  || !!subtitleFilter.value || missingOnly.value,
)

function go(next) {
  if (next < 1 || next > pages.value || next === page.value) return
  page.value = next
  // 跨页保留选中很危险：点「批量删除」时删的是屏幕上看不到的记录。
  // 全选按钮也只作用于当前页，跨页累积会让「已选 N」与眼前所见对不上
  clearPicked()
  load()
}

function changeSize(next) {
  const value = Number(next)
  if (!value || value === size.value) return
  size.value = value
  page.value = 1
  clearPicked()
  load()
}

// ---------------------------------------------------------------- 登记
async function submitRegister() {
  const payload = {
    code: registerDraft.value.code.trim(),
    source_path: registerDraft.value.source_path.trim(),
    link_path: registerDraft.value.link_path.trim(),
  }
  if (!payload.code || !payload.source_path) {
    toast.error('番号与源文件路径不能为空')
    return
  }
  registering.value = true
  try {
    const data = await registerMediaLink(payload)
    toast.success(`已登记 ${(data.links || []).length} 条`)
    registerOpen.value = false
    registerDraft.value = { code: '', source_path: '', link_path: '' }
    await Promise.all([load(), reloadStats()])
  } catch (err) {
    toast.error(err.message)
  } finally {
    registering.value = false
  }
}

// ---------------------------------------------------------------- 删除
// 打开确认框时立刻跑一次演练，让用户看到确切的删除范围再决定
async function askDelete(group) {
  confirming.value = group
  preview.value = null
  previewing.value = true
  try {
    preview.value = await previewMediaLinkDelete({ code: group.code })
  } catch (err) {
    toast.error(err.message)
    confirming.value = null
  } finally {
    previewing.value = false
  }
}

async function confirmDelete() {
  const group = confirming.value
  deleting.value = true
  try {
    const data = await deleteMediaLink({ code: group.code, dry_run: false })
    if (data.dry_run) {
      // 后端因全局开关未启用降级成了演练
      toast.error('联动删除未启用，本次仅演练。请先在设置中开启')
    } else {
      const n =
        (data.files_deleted || []).length +
        (data.links_deleted || []).length +
        (data.sidecars_deleted || []).length
      const dirs = (data.dirs_deleted || []).length
      toast.success(
        `已删除 ${n} 个文件、${(data.torrents_deleted || []).length} 个种子` +
          (dirs ? `，清理 ${dirs} 个空目录` : ''),
      )
    }
    if ((data.errors || []).length) toast.error(data.errors.join('; '))
    confirming.value = null
    await Promise.all([load(), reloadStats()])
  } catch (err) {
    toast.error(err.message)
  } finally {
    deleting.value = false
  }
}

// ---------------------------------------------------------------- 批量
// 批量联动删除：删种 + 删源文件 + 删硬链接（Emby 里的那份）+ 清记录
async function runBatchDelete() {
  if (!pickedCount.value) return
  batching.value = true
  try {
    const data = await batchDeleteMediaLinks({
      link_paths: [...picked.value],
      dry_run: false,
    })
    if (data.dry_run) {
      toast.error('联动删除未启用，本次仅演练。请先在设置中开启')
    } else {
      toast.success(`已删除 ${data.deleted} / ${data.total} 条`)
    }
    // 部分失败照常展示明细，不掩盖
    if ((data.errors || []).length) {
      toast.error(`${data.errors.length} 条出错：${data.errors.slice(0, 2).join('; ')}`)
    }
    batchConfirm.value = ''
    clearPicked()
    await Promise.all([load(), reloadStats()])
  } catch (err) {
    toast.error(err.message)
  } finally {
    batching.value = false
  }
}

// 批量只删记录，不碰文件
async function runBatchDropRecords() {
  if (!pickedCount.value) return
  batching.value = true
  try {
    const data = await batchDropMediaLinkRecords([...picked.value])
    const missing = (data.missing || []).length
    toast.success(
      `已删除 ${(data.removed || []).length} 条记录` +
        (missing ? `，${missing} 条已不在库中` : ''),
    )
    batchConfirm.value = ''
    clearPicked()
    await Promise.all([load(), reloadStats()])
  } catch (err) {
    toast.error(err.message)
  } finally {
    batching.value = false
  }
}

async function dropRecord(item) {
  try {
    await dropMediaLinkRecord(item.link_path)
    toast.success('已删除记录')
    await Promise.all([load(), reloadStats()])
  } catch (err) {
    toast.error(err.message)
  }
}

// ---------------------------------------------------------------- 字幕
// 自动抓漏了、或想换一版时的手动入口。不看 SUBTITLE_ENABLED 开关 ——
// 那个管的是自动行为，人点了按钮就是明确要抓
const subtitleBusy = ref('')

async function grabSubtitle(group) {
  // 已有字幕时按钮显示的是「重抓」，那就得真的覆盖 —— 否则服务端会因为
  // 已有字幕直接跳过，回一个「未找到」，跟按钮写的对不上
  const force = group.subtitled > 0
  if (force && !window.confirm(`重抓会覆盖 ${group.code} 现有的字幕，继续？`)) {
    return
  }

  subtitleBusy.value = group.code
  try {
    const data = await fetchSubtitle(group.code, force)
    toast.success(`已写入 ${data.written} 处字幕`)
    // 重新拉列表，让「有字幕」标记跟上
    await load()
  } catch (err) {
    // 找不到字幕是常态（站点收录有滞后），不当报错刷红
    toast.error(err.message || '未找到简体中文字幕')
  } finally {
    subtitleBusy.value = ''
  }
}

// ---------------------------------------------------------------- AI 影评
// 与抓字幕同理，不看 REVIEW_ENABLED 开关：人点了按钮就是明确要生成。
// 生成结果同时写进 NFO 与 Emby 简介，这里只负责展示与重生成
const reviewBusy = ref('')
const reviewPanel = ref(null)

async function showReview(group) {
  reviewBusy.value = group.code
  try {
    const data = await getReview(group.code)
    // 还没生成过时后端回空对象，直接生成一版，省得用户再点一次
    if (!data || !data.code) {
      await makeReview(group, false)
      return
    }
    reviewPanel.value = data
  } catch (err) {
    toast.error(err.message)
  } finally {
    reviewBusy.value = ''
  }
}

async function makeReview(group, force = true) {
  if (force && !window.confirm(`重新生成会覆盖 ${group.code} 现有的影评，继续？`)) {
    return
  }

  reviewBusy.value = group.code
  try {
    await generateReview(group.code, force)
    reviewPanel.value = await getReview(group.code)
    toast.success('已生成影评')
  } catch (err) {
    toast.error(err.message || '生成失败')
  } finally {
    reviewBusy.value = ''
  }
}

// ---------------------------------------------------------------- 记录重建
// 误删记录后的补救：按 History.save_path 把关联配回来。
// 先演练看配对结果，确认无误再落库 —— 重建的是反向删除的依据
const recoverPreview = ref(null)
const recovering = ref(false)

async function askRecover() {
  recovering.value = true
  try {
    recoverPreview.value = await recoverMediaLinks(true)
  } catch (err) {
    toast.error(err.message)
  } finally {
    recovering.value = false
  }
}

async function confirmRecover() {
  recovering.value = true
  try {
    const data = await recoverMediaLinks(false)
    toast.success(`已重建 ${(data.recovered || []).length} 条关联`)
    recoverPreview.value = null
    await Promise.all([load(), reloadStats()])
  } catch (err) {
    toast.error(err.message)
  } finally {
    recovering.value = false
  }
}

async function prune() {
  try {
    const data = await pruneMediaLinks()
    toast.success(`已清理 ${(data.removed || []).length} 条失效记录`)
    await Promise.all([load(), reloadStats()])
  } catch (err) {
    toast.error(err.message)
  }
}

onMounted(() => {
  load()
  loadStats()
  loadMissing()
})
</script>

<template>
  <PagePanel :mobile-summary="`${total} 条${filtering || keyword ? ' · 已筛选' : ''}`" header-label="关联筛选与统计" content-class="space-y-4">
    <template #header>

    <!-- 概览 -->
    <div class="mobile-stat-grid grid gap-3 sm:grid-cols-2 lg:grid-cols-5">
      <button type="button" class="card text-left transition hover:border-brand/60 focus-visible:outline focus-visible:outline-brand" aria-label="查看关联总数明细" @click="openStat('all')">
        <p class="text-xs text-gray-500">关联总数</p>
        <p class="mt-1 text-xl font-semibold text-gray-200">{{ stats?.total ?? '—' }}</p>
      </button>
      <button type="button" class="card text-left transition hover:border-brand/60 focus-visible:outline focus-visible:outline-brand" aria-label="查看涉及番号明细" @click="openStat('all')">
        <p class="text-xs text-gray-500">涉及番号</p>
        <p class="mt-1 text-xl font-semibold text-gray-200">{{ stats?.codes ?? '—' }}</p>
      </button>
      <button type="button" class="card text-left transition hover:border-brand/60 focus-visible:outline focus-visible:outline-brand" aria-label="查看占用空间明细" @click="openStat('size')">
        <p class="text-xs text-gray-500">占用空间</p>
        <!-- 大小已落库，这个数由纯 SQL 聚合得出，跟着第一批一起到，
             不必等磁盘探测 -->
        <p
          v-if="stats?.size_bytes === null || stats?.size_bytes === undefined"
          class="mt-1 text-xl font-semibold text-gray-200"
        >
          —
        </p>
        <p
          v-else
          class="mt-1 text-xl font-semibold text-gray-200"
          :title="`按 inode 去重后的实际占用，已统计 ${stats.size_files} 个文件。`
            + '硬链接与源文件共享同一份数据，不重复计算'"
        >
          {{ formatSize(stats.size_bytes) }}
        </p>
        <!-- 存量记录的回填还没跑完，总量是不完整的，得说清楚 -->
        <p v-if="stats?.size_pending" class="mt-0.5 text-[11px] text-amber-500">
          还有 {{ stats.size_pending }} 条未统计
        </p>
      </button>
      <button type="button" class="card text-left transition hover:border-brand/60 focus-visible:outline focus-visible:outline-brand" aria-label="查看文件已丢失明细" @click="openStat('missing')">
        <p class="text-xs text-gray-500">文件已丢失</p>
        <!-- 探测中显示占位，别让用户以为是 0 -->
        <p v-if="missingLoading" class="mt-1 text-xl font-semibold text-gray-500">检测中…</p>
        <p
          v-else
          class="mt-1 text-xl font-semibold"
          :class="missing ? 'text-amber-400' : 'text-gray-200'"
        >
          {{ missing ?? '—' }}
        </p>
      </button>
      <div class="card">
        <p class="text-xs text-gray-500">联动删除</p>
        <p
          class="mt-1 text-xl font-semibold"
          :class="deleteEnabled ? 'text-emerald-400' : 'text-gray-500'"
        >
          {{ deleteEnabled ? '已启用' : '未启用' }}
        </p>
      </div>
    </div>
    </template>


    <!-- 未启用时说清楚删除按钮的实际行为，免得以为删了其实没删 -->
    <p v-if="!deleteEnabled" class="rounded-lg bg-amber-950/40 px-3 py-2 text-xs text-amber-300">
      联动删除未启用（MEDIALINK_DELETE_ENABLED=false），删除操作只会演练不会真的删文件。
      需要真删请先在设置中开启。
    </p>
    <p v-if="!libraryPath" class="rounded-lg bg-gray-800/60 px-3 py-2 text-xs text-gray-400">
      未配置媒体库根目录（MEDIALINK_LIBRARY_PATH），无法按 inode 反查硬链接，登记会失败。
    </p>

    <!-- 工具条 -->
    <div id="media-link-results" class="scroll-mt-4"></div>
    <div class="flex flex-wrap items-center gap-2">
      <button class="btn-ghost" :disabled="washBusy" @click="openWash()">智能洗版</button>
      <MediaTrash ref="trash" :enabled="deleteEnabled" @changed="reloadAfterTrash" />
      <input
        v-model="keyword"
        class="input max-w-xs"
        placeholder="搜番号或路径"
        @keyup.enter="search"
      />
      <button class="btn-ghost px-3 py-1.5 text-xs" @click="search">搜索</button>

      <!-- 排序与筛选。孤儿一览是另一套数据源，这些不适用 -->
      <template v-if="!isOrphan">
        <select
          v-model="sort"
          class="input w-auto py-1.5 text-xs"
          title="排序方式"
          @change="applyFilters"
        >
          <option value="time">最近登记</option>
          <option value="time_asc">最早登记</option>
          <option value="size_desc">体积从大到小</option>
          <option value="size_asc">体积从小到大</option>
          <option value="code_asc">番号 A→Z</option>
          <option value="code_desc">番号 Z→A</option>
        </select>

        <!-- 体积区间。单位固定 GB，填一侧就是单边限制 -->
        <div class="flex items-center gap-1 text-xs text-gray-500">
          <input
            v-model="minGb"
            type="number"
            min="0"
            step="0.5"
            class="input w-16 py-1.5 text-xs"
            placeholder="最小"
            @keyup.enter="applyFilters"
          />
          <span>–</span>
          <input
            v-model="maxGb"
            type="number"
            min="0"
            step="0.5"
            class="input w-16 py-1.5 text-xs"
            placeholder="最大"
            @keyup.enter="applyFilters"
          />
          <span>GB</span>
          <button class="btn-ghost px-2 py-1 text-xs" @click="applyFilters">
            应用
          </button>
          <!-- 首次筛选要先把没探过的补上（存量记录的大小是空的），
               库大又挂在 NAS 上时这一趟会慢，说一声免得以为卡死 -->
          <span
            v-if="stats?.size_pending"
            class="text-[11px] text-amber-500"
            :title="`还有 ${stats.size_pending} 条没探测过大小。`
              + '首次按体积筛选会先补探，可能要等一会儿，之后就快了'"
          >
            首次筛选需补探 {{ stats.size_pending }} 条
          </span>
        </div>

        <select
          v-model="subtitleFilter"
          class="input w-auto py-1.5 text-xs"
          title="按字幕筛选"
          @change="applyFilters"
        >
          <option value="">字幕不限</option>
          <option value="with">已有字幕</option>
          <option value="without">缺字幕</option>
        </select>

        <button
          v-if="filtering"
          class="btn-ghost px-3 py-1.5 text-xs text-gray-400"
          @click="resetFilters"
        >
          清除筛选
        </button>
      </template>
      <button
        v-if="!isOrphan"
        class="btn-ghost px-3 py-1.5 text-xs"
        :class="missingOnly ? 'text-amber-300' : ''"
        @click="toggleMissing"
      >
        {{ missingOnly ? '显示全部' : '只看已丢失' }}
      </button>
      <button
        v-if="isOrphan"
        class="btn-ghost px-3 py-1.5 text-xs"
        @click="rescanOrphans"
      >
        重新扫描
      </button>
      <button
        v-if="!isOrphan"
        class="btn-ghost ml-auto px-3 py-1.5 text-xs"
        :disabled="recovering"
        @click="askRecover"
      >
        {{ recovering ? '扫描中…' : '重建缺失记录' }}
      </button>
      <button v-if="!isOrphan" class="btn-ghost px-3 py-1.5 text-xs" @click="prune">
        清理失效记录
      </button>
      <button class="btn-ghost px-3 py-1.5 text-xs" :class="globalDuplicateOpen ? 'text-brand' : ''" @click="toggleGlobalDuplicates">
        全局重复检索
      </button>
      <button
        v-if="!isOrphan"
        class="btn-primary px-3 py-1.5 text-xs"
        @click="registerOpen = true"
      >
        手工登记
      </button>
    </div>

    <section v-if="globalDuplicateOpen" class="card space-y-4 border border-brand/20">
      <div class="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h3 class="text-sm font-medium text-gray-200">全局重复影片</h3>
          <p class="mt-1 text-xs text-gray-400">检索全部已登记媒体库关联，不受当前分页和筛选影响；未登记磁盘文件不在范围内。仅列候选，选择保留位置后进入合并预览。</p>
        </div>
        <button class="btn-ghost text-xs" @click="toggleGlobalDuplicates">收起</button>
      </div>
      <div class="flex flex-wrap items-center gap-3 text-xs">
        <label class="flex items-center gap-2 text-gray-300">
          <input v-model="globalDuplicateHash" type="checkbox" :disabled="globalDuplicateState?.running || globalDuplicateBusy" class="accent-brand" />
          完整内容校验（仅同大小的独立文件，可能读取大量视频数据）
        </label>
        <button class="btn-primary text-xs" :disabled="globalDuplicateState?.running || globalDuplicateBusy" @click="startGlobalDuplicates">开始检索</button>
        <button v-if="globalDuplicateState?.running" class="btn-ghost text-xs" :disabled="globalDuplicateBusy || globalDuplicateState.phase === 'cancelling'" @click="cancelGlobalDuplicates">取消检索</button>
        <button class="btn-ghost text-xs" :disabled="globalDuplicateBusy" @click="refreshGlobalDuplicates">刷新结果</button>
      </div>
      <div v-if="globalDuplicateState" class="space-y-2 text-xs">
        <p class="text-gray-300">
          {{ duplicatePhaseLabels[globalDuplicateState.phase] || globalDuplicateState.phase }}
          <span v-if="globalDuplicateState.total"> · 文件 {{ globalDuplicateState.done }} / {{ globalDuplicateState.total }}</span>
          <span v-if="globalDuplicateState.hashes"> · 内容校验 {{ globalDuplicateState.hashed_files }} / {{ globalDuplicateState.hash_candidates }} · 本次读取 {{ formatSize(globalDuplicateState.hash_bytes) }}</span>
        </p>
        <p v-if="globalDuplicateState.cancelled" class="text-amber-400">检索已取消，本次未生成完整结果。</p>
        <p v-if="globalDuplicateState.error" class="text-red-400">{{ globalDuplicateState.error }}</p>
        <template v-if="globalDuplicateState.summary">
          <p class="text-gray-400">已检查 {{ globalDuplicateState.summary.registered }} 条关联、{{ globalDuplicateState.summary.physical_files }} 个物理文件；{{ globalDuplicateState.group_total }} 组候选，{{ globalDuplicateState.summary.unavailable }} 个路径不可用，{{ globalDuplicateState.summary.read_errors }} 个读取或校验失败。{{ globalDuplicateState.summary.hashes ? '已按需校验完整内容。' : '快速检索尚未确认独立文件的内容是否相同。' }}</p>
          <p v-if="globalDuplicateState.summary.registry_changed || globalDuplicateState.summary.file_changes" class="text-amber-400">关联或文件已变化，结果为旧快照，请重新检索；合并前仍会重新校验。</p>
          <p v-if="!globalDuplicateState.group_total" class="text-gray-400">本次检索未发现重复候选。</p>
        </template>
      </div>
      <article v-for="group in globalDuplicateState?.groups || []" :key="group.id" class="space-y-3 rounded-lg border border-white/10 p-3">
        <div class="flex flex-wrap items-center gap-2 text-xs">
          <strong class="text-brand">{{ group.code || `跨番号 · ${group.codes.join(' / ')}` }}</strong>
          <span class="text-gray-400">{{ group.count }} 条关联 · {{ group.hardlink_groups }} 组同 inode · {{ group.same_content_groups }} 组相同内容</span>
          <button v-if="group.code" class="btn-ghost text-xs" :disabled="washBusy" @click="openWash(group.code)">洗版试算</button>
          <span v-if="group.parts.length > 1" class="text-amber-400">包含不同分段</span>
        </div>
        <div v-for="link in group.links" :key="link.link_path" class="space-y-1 border-t border-white/5 pt-2 text-xs">
          <div class="flex flex-wrap items-center gap-2">
            <span :class="['hardlink', 'same_content'].includes(link.match_type) ? 'text-brand' : 'text-amber-400'">{{ duplicateMatchLabels[link.match_type] }}</span>
            <span class="text-gray-400">{{ link.part ? `CD${link.part}` : '单文件' }} · {{ link.version }} · {{ formatSize(link.size) }}</span>
          </div>
          <p class="break-all text-gray-300">{{ link.link_path }}</p>
          <p v-if="link.error" class="break-all text-amber-400">{{ link.error }}</p>
        </div>
        <div v-if="group.merge_available" class="flex flex-wrap items-center gap-2">
          <select v-model="globalDuplicateKeep[group.code]" class="input min-w-0 flex-1 text-xs">
            <option :value="undefined" disabled>选择保留位置</option>
            <option v-for="link in group.links.filter(l => l.link_exists && !l.error)" :key="link.link_path" :value="link.link_path">{{ link.link_path }}</option>
          </select>
          <button class="btn-primary text-xs" :disabled="!globalDuplicateKeep[group.code]" @click="openGlobalDuplicateMerge(group)">进入合并预览</button>
        </div>
        <p v-else class="text-xs text-gray-400">{{ group.kind === 'cross_code' ? '相同文件登记为不同番号，请先核对番号；现有合并仅处理同基础番号。' : '不同分段或可用文件不足，保留并人工核对。' }}</p>
      </article>
      <div v-if="globalDuplicateState?.group_total" class="flex items-center justify-end gap-3 text-xs text-gray-400">
        <button class="btn-ghost text-xs" :disabled="globalDuplicatePage <= 1" @click="globalDuplicateTurnPage(-1)">上一页</button>
        <span>{{ globalDuplicatePage }} / {{ globalDuplicatePages }} 页 · {{ globalDuplicateState.group_total }} 组</span>
        <button class="btn-ghost text-xs" :disabled="globalDuplicatePage >= globalDuplicatePages" @click="globalDuplicateTurnPage(1)">下一页</button>
      </div>
    </section>

    <!-- 视图切换。孤儿一览的数据源与全部关联不同（要问下载器），
         做成两个视图而不是一个筛选项 -->
    <div class="flex flex-wrap items-center gap-2">
      <button
        class="btn-ghost px-3 py-1.5 text-xs"
        :class="!isOrphan ? 'border-brand text-brand' : ''"
        @click="switchView('all')"
      >
        全部关联
      </button>
      <button
        class="btn-ghost px-3 py-1.5 text-xs"
        :class="isOrphan ? 'border-amber-400 text-amber-300' : ''"
        @click="switchView('orphan')"
      >
        下载侧已删 / Emby 仍在
      </button>
      <template v-if="isOrphan">
        <span v-if="orphanSourceGone" class="badge bg-red-950/60 text-red-300">
          源文件已删 {{ orphanSourceGone }}
        </span>
        <span v-if="orphanTorrentGone" class="badge bg-amber-950/60 text-amber-300">
          种子已删 {{ orphanTorrentGone }}
        </span>
      </template>
    </div>

    <!-- 多选工具条。两个视图共用：全选只作用于当前页，翻页会清空选中 -->
    <div v-if="!loading && items.length" class="flex flex-wrap items-center gap-2">
      <button class="btn-ghost px-3 py-1 text-xs" @click="togglePickAll">
        {{ allPicked ? '取消本页全选' : '本页全选' }}
      </button>
      <span class="text-xs tabular-nums text-gray-500">
        已选 {{ pickedCount }}
        <!-- 删掉能腾出多少空间。批量删除前最想确认的就是这个数 -->
        <span v-if="pickedSize" class="text-gray-400">· {{ formatSize(pickedSize) }}</span>
      </span>
      <button
        v-if="pickedCount"
        class="btn-ghost px-3 py-1 text-xs"
        :disabled="batching"
        @click="clearPicked"
      >
        清空选择
      </button>

      <button
        class="btn px-3 py-1 text-xs"
        :class="!pickedCount || batching ? 'btn-ghost' : 'bg-red-900 text-red-200'"
        :disabled="!pickedCount || batching"
        @click="batchConfirm = 'delete'"
      >
        批量联动删除
      </button>
      <button
        class="btn-ghost px-3 py-1 text-xs"
        :disabled="!pickedCount || batching"
        @click="batchConfirm = 'record'"
      >
        批量删记录
      </button>
    </div>

    <LoadingBlock v-if="loading && items.length" :rows="0" label="正在更新关联记录，保留当前内容…" />
    <LoadingBlock v-if="loading && !items.length" :rows="5" />

    <!-- 孤儿一览：下载侧已删、媒体库侧仍在。
         不按番号分组 —— 每条都是要单独处置的问题记录，分组会把它藏起来 -->
    <template v-else-if="isOrphan">
      <p v-if="!items.length" class="card text-center text-sm text-gray-500">
        没有发现下载侧已删、媒体库侧仍在的关联。
      </p>

      <div v-if="items.length" class="space-y-2">
        <div
          v-for="item in items"
          :key="item.link_path"
          class="card space-y-2"
          :class="isPicked(item.link_path) ? 'border-brand' : ''"
        >
          <div class="flex flex-wrap items-center gap-2">
            <input
              type="checkbox"
              class="h-3.5 w-3.5 shrink-0 cursor-pointer accent-brand"
              :checked="isPicked(item.link_path)"
              @change="togglePick(item.link_path)"
            />
            <button class="font-mono text-sm font-medium text-brand hover:underline" :aria-label="`查看 ${item.code} 的刮削资料`" @click="showDetail(item)">{{ item.code }}</button>
            <span v-if="item.source_gone" class="badge bg-red-950/60 text-red-300">
              源文件已删
            </span>
            <span v-if="item.torrent_gone" class="badge bg-amber-950/60 text-amber-300">
              种子已删
            </span>
            <span
              v-if="item.size !== null && item.size !== undefined"
              class="badge bg-gray-800 text-gray-400"
              title="媒体库侧文件大小"
            >
              {{ formatSize(item.size) }}
            </span>
            <button
              class="btn-ghost ml-auto px-2 py-0.5 text-[11px] text-red-400 hover:bg-red-950/40"
              @click="askDelete({ code: item.code, links: [item] })"
            >
              联动删除
            </button>
            <button
              class="btn-ghost px-2 py-0.5 text-[11px]"
              @click="dropRecord(item)"
            >
              删记录
            </button>
          </div>

          <div class="space-y-1 rounded-lg bg-gray-900/60 px-3 py-2">
            <!-- 媒体库侧：还在，所以 Emby 里仍看得到这个条目 -->
            <div class="flex items-start gap-2">
              <span
                class="mt-1.5 h-1.5 w-1.5 shrink-0 rounded-full bg-emerald-500"
                title="媒体库文件仍在，Emby 里仍可见"
              />
              <div class="min-w-0 flex-1">
                <button class="block max-w-full truncate text-left text-xs text-gray-300 hover:text-brand" :title="item.link_path" @click="showDetail(item)">
                  {{ fileName(item.link_path) }}
                </button>
                <p class="truncate text-[11px] text-gray-600" :title="item.link_path">
                  {{ item.link_path }}
                </p>
              </div>
            </div>

            <div class="mt-1 border-t border-gray-800 pt-1">
              <div class="flex items-start gap-2">
                <span
                  class="mt-1.5 h-1.5 w-1.5 shrink-0 rounded-full"
                  :class="item.source_gone ? 'bg-red-500' : 'bg-emerald-500'"
                  :title="item.source_gone ? '源文件已删除' : '源文件仍在'"
                />
                <p
                  class="min-w-0 flex-1 truncate text-[11px] text-gray-600"
                  :title="item.source_path"
                >
                  {{ item.source_path }}
                </p>
              </div>
            </div>
          </div>

          <div class="flex flex-wrap gap-x-4 gap-y-1 text-[11px] text-gray-600">
            <span>创建 {{ shortTime(item.create_time) || '未知' }}</span>
            <!-- 只删种未删文件时源文件还在，没有删除时刻可言 -->
            <span :class="item.delete_time ? 'text-red-400' : ''">
              删除 {{ shortTime(item.delete_time) || '—' }}
            </span>
            <span v-if="item.torrent_hashes && item.torrent_hashes.length">
              种子 {{ item.torrent_hashes.length }} 个
            </span>
          </div>
        </div>
      </div>
    </template>

    <p v-else-if="!grouped.length" class="card text-center text-sm text-gray-500">
      暂无硬链接关联。刮削工具回调 /webhook/scrape 后会自动登记。
    </p>

    <!-- 列表：按番号分组 -->
    <div v-else class="space-y-3">
      <div
        v-for="group in grouped"
        :key="group.code"
        class="card space-y-2"
        :class="groupPicked(group) ? 'border-brand' : ''"
      >
        <div class="flex flex-wrap items-center gap-2">
          <!-- 组级勾选：一次选中这个番号下的全部链接。组内只勾了一部分时
               显示半选，跟"整组都选中"区分开 -->
          <input
            type="checkbox"
            class="h-3.5 w-3.5 shrink-0 cursor-pointer accent-brand"
            :checked="groupPicked(group)"
            :indeterminate.prop="groupPartial(group)"
            :title="`选中 ${group.code} 的全部 ${group.links.length} 条链接`"
            @change="toggleGroup(group)"
          />
          <button class="font-mono text-sm font-medium text-brand hover:underline" :aria-label="`查看 ${group.code} 的刮削资料`" @click="showDetail(group.links[0])">{{ group.code }}</button>
          <!-- 长片名放不进 code 列，code 是哈希 —— 把原文件名显示出来，
               否则这一组根本认不出是哪部片子 -->
          <span
            v-if="group.links[0].filename"
            class="min-w-0 max-w-full truncate text-xs text-gray-400"
            :title="group.links[0].filename"
          >
            {{ group.links[0].filename }}
          </span>
          <span class="badge bg-gray-800 text-gray-400">
            {{ group.links.length }} 条链接
          </span>
          <!-- 这一组占多少空间。多条链接指向同一份数据时只算一次 -->
          <span
            v-if="group.size"
            class="badge bg-gray-800 text-gray-400"
            :title="group.links.length > 1
              ? '去重后的实际占用：多条硬链接指向同一份数据，只算一次'
              : '文件大小'"
          >
            {{ formatSize(group.size) }}
          </span>
          <span
            v-if="group.links[0].torrent_count"
            class="badge bg-gray-800 text-gray-400"
          >
            {{ group.links[0].torrent_count }} 个种子
          </span>
          <span class="text-[11px] text-gray-600">
            {{ shortTime(group.links[0].create_time) }}
          </span>
          <!-- 字幕状态。部分命中单独标出来 —— 多个位置只有一处有字幕时，
               换个入口播放就没有，得能看出来还要补 -->
          <span
            v-if="group.liveCount && group.subtitled >= group.liveCount"
            class="badge bg-emerald-950 text-emerald-300"
            title="影片旁边已有字幕"
          >
            有字幕
          </span>
          <span
            v-else-if="group.subtitled"
            class="badge bg-amber-950 text-amber-300"
            :title="`${group.liveCount} 处链接里只有 ${group.subtitled} 处有字幕`"
          >
            字幕 {{ group.subtitled }}/{{ group.liveCount }}
          </span>
          <button
            class="btn-ghost ml-auto px-2 py-0.5 text-[11px]"
            :disabled="subtitleBusy === group.code"
            :title="group.subtitled
              ? '已有字幕。重抓会覆盖现有的那份'
              : '按番号搜简体中文字幕，放到影片旁边'"
            @click="grabSubtitle(group)"
          >
            {{ subtitleBusy === group.code
              ? '抓取中…'
              : (group.subtitled ? '重抓字幕' : '抓字幕') }}
          </button>
          <button
            class="btn-ghost px-2 py-0.5 text-[11px]"
            :disabled="reviewBusy === group.code"
            title="按元数据生成看点，写进 NFO 与 Emby 简介"
            @click="showReview(group)"
          >
            {{ reviewBusy === group.code ? '生成中…' : 'AI 影评' }}
          </button>
          <button
            class="btn-ghost px-2 py-0.5 text-[11px] text-red-400 hover:bg-red-950/40"
            @click="askDelete(group)"
          >
            联动删除
          </button>
          <button v-if="group.liveCount > 1" class="btn-ghost px-2 py-0.5 text-[11px]" :disabled="washBusy" @click="openWash(group.code)">洗版试算</button>
          <button v-if="group.liveCount > 1" class="btn-ghost px-2 py-0.5 text-[11px] text-brand" @click="openMerge(group)">
            合并重复
          </button>
        </div>

        <div
          v-for="link in group.links"
          :key="link.link_path"
          class="space-y-1 rounded-lg px-3 py-2"
          :class="isPicked(link.link_path) ? 'bg-gray-800/80 ring-1 ring-brand/40' : 'bg-gray-900/60'"
        >
          <div class="flex items-start gap-2">
            <!-- 单条勾选。同一番号下多条链接分属不同分类目录，
                 用户可能只想删其中一处 -->
            <input
              type="checkbox"
              class="mt-0.5 h-3.5 w-3.5 shrink-0 cursor-pointer accent-brand"
              :checked="isPicked(link.link_path)"
              @change="togglePick(link.link_path)"
            />
            <span
              class="mt-1.5 h-1.5 w-1.5 shrink-0 rounded-full"
              :class="link.link_exists ? 'bg-emerald-500' : 'bg-red-500'"
              :title="link.link_exists ? '硬链接存在' : '硬链接已丢失'"
            />
            <div class="min-w-0 flex-1">
              <p class="flex items-baseline gap-2 text-xs text-gray-300">
                <button class="truncate text-left hover:text-brand" :title="link.link_path" @click="showDetail(link)">
                  {{ fileName(link.link_path) }}
                </button>
                <button v-if="link.link_exists && !link.source_gone" class="shrink-0 text-brand" @click="trash.show(link)">移入回收站</button>
                <span
                  v-if="link.size !== null && link.size !== undefined"
                  class="shrink-0 font-mono text-[11px] text-gray-500"
                >
                  {{ formatSize(link.size) }}
                </span>
              </p>
              <p class="truncate text-[11px] text-gray-600" :title="link.link_path">
                {{ link.link_path }}
              </p>
              <!-- 扣留观察中：文件已消失但还没删，说清楚什么时候删 -->
              <p
                v-if="link.pending_delete"
                class="text-[11px] text-amber-400"
                :title="`发现消失 ${shortTime(link.pending_delete.detected_time)}`"
              >
                ⏳ {{ deleteLabel(link.pending_delete) }} ·
                {{ shortTime(link.pending_delete.delete_at) }}
                <span class="text-gray-600">
                  （{{ link.pending_delete.side === 'source' ? '源文件消失' : '媒体库文件消失' }}）
                </span>
              </p>
            </div>
            <button
              class="btn-ghost shrink-0 px-2 py-0.5 text-[11px]"
              title="只删这条记录，不碰文件"
              @click="dropRecord(link)"
            >
              删记录
            </button>
          </div>

          <div class="flex items-start gap-2 border-t border-gray-800 pt-1.5">
            <span
              class="mt-1.5 h-1.5 w-1.5 shrink-0 rounded-full"
              :class="link.source_exists ? 'bg-emerald-500' : 'bg-red-500'"
              :title="link.source_exists ? '源文件存在' : '源文件已丢失'"
            />
            <div class="min-w-0 flex-1">
              <p class="text-[11px] text-gray-500">源文件</p>
              <p class="truncate text-[11px] text-gray-600" :title="link.source_path">
                {{ link.source_path }}
              </p>
            </div>
            <span v-if="link.inode" class="shrink-0 font-mono text-[11px] text-gray-700">
              inode {{ link.inode }}
            </span>
          </div>
        </div>
      </div>
    </div>

    <!-- 分页 -->
    <div v-if="total" class="flex flex-wrap items-center justify-center gap-2">
      <span class="mr-auto text-xs text-gray-500">
        第 {{ rangeStart }}–{{ rangeEnd }} 条 / 共 {{ total }} 条
      </span>

      <button class="btn-ghost px-3 py-1.5 text-xs" :disabled="page <= 1" @click="go(1)">
        首页
      </button>
      <button class="btn-ghost px-3 py-1.5 text-xs" :disabled="page <= 1" @click="go(page - 1)">
        上一页
      </button>
      <span class="text-xs text-gray-500">{{ page }} / {{ pages }}</span>
      <button
        class="btn-ghost px-3 py-1.5 text-xs"
        :disabled="page >= pages"
        @click="go(page + 1)"
      >
        下一页
      </button>
      <button
        class="btn-ghost px-3 py-1.5 text-xs"
        :disabled="page >= pages"
        @click="go(pages)"
      >
        末页
      </button>

      <select
        class="input ml-2 w-auto py-1.5 text-xs"
        :value="size"
        @change="changeSize($event.target.value)"
      >
        <option v-for="n in SIZE_OPTIONS" :key="n" :value="n">{{ n }} 条/页</option>
      </select>
    </div>

    <!-- 手工登记 -->
    <div
      v-if="registerOpen"
      class="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4"
      @click.self="registerOpen = false"
    >
      <div class="card w-full max-w-md space-y-3">
        <p class="text-sm font-medium text-gray-200">手工登记硬链接</p>
        <p class="text-[11px] text-gray-500">
          按源文件的 inode 在媒体库里扫描硬链接。源文件必须存在，且与刮削产物在同一挂载卷。
        </p>

        <div>
          <label class="label">番号</label>
          <input v-model="registerDraft.code" class="input" placeholder="ABC-123" />
        </div>
        <div>
          <label class="label">源文件路径</label>
          <input
            v-model="registerDraft.source_path"
            class="input font-mono text-xs"
            placeholder="/downloads/ABC-123/ABC-123.mp4"
          />
        </div>
        <div>
          <label class="label">硬链接路径（可选）</label>
          <input
            v-model="registerDraft.link_path"
            class="input font-mono text-xs"
            placeholder="留空则自动扫描媒体库"
          />
        </div>

        <div class="flex justify-end gap-2 pt-1">
          <button class="btn-ghost px-3 py-1.5 text-xs" @click="registerOpen = false">
            取消
          </button>
          <button
            class="btn-primary px-3 py-1.5 text-xs"
            :disabled="registering"
            @click="submitRegister"
          >
            {{ registering ? '登记中…' : '登记' }}
          </button>
        </div>
      </div>
    </div>

    <Teleport to="body">
      <div v-if="mergeGroup" class="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-4">
        <div class="card max-h-[90vh] w-full max-w-3xl space-y-4 overflow-auto">
          <h3 class="text-sm font-medium">合并重复影片 · {{ mergeGroup.code }}</h3>
          <p class="text-xs text-gray-400">选择保留位置，再校验完整视频内容。不同内容和不同分段会保留。只移除重复的库内视频及关联，下载源和种子不删除；旧图片、NFO 和字幕保留，缺少的字幕会补到保留位置。</p>
          <label class="block space-y-2 text-xs">
            <span>保留的媒体库文件</span>
            <select v-model="mergeKeep" class="input w-full" :disabled="mergeChecking || merging" @change="mergePlan = null">
              <option v-for="link in mergeGroup.links.filter(l => l.link_exists)" :key="link.link_path" :value="link.link_path">{{ link.link_path }}</option>
            </select>
          </label>
          <button class="btn-ghost text-xs" :disabled="mergeChecking || merging || !mergeKeep" @click="checkDuplicates">
            {{ mergeChecking ? '正在读取并校验视频，大文件可能需要几分钟…' : '检查重复内容' }}
          </button>
          <div v-if="mergePlan" class="space-y-3 text-xs">
            <p class="text-brand">将移除 {{ mergePlan.duplicates.length }} 个内容完全相同的库内视频入口：</p>
            <p v-for="item in mergePlan.duplicates" :key="item.path" class="break-all text-gray-300">{{ item.path }}</p>
            <p v-if="!mergePlan.duplicates.length" class="text-gray-400">没有可合并的重复视频。</p>
            <div v-for="item in mergePlan.skipped" :key="item.path" class="break-all text-amber-400">保留：{{ item.path }} · {{ item.reason }}</div>
          </div>
          <div class="flex justify-end gap-2">
            <button class="btn-ghost text-xs" :disabled="mergeChecking || merging" @click="mergeGroup = null">关闭</button>
            <button class="btn-primary text-xs" :disabled="mergeChecking || merging || !mergePlan?.duplicates.length" @click="confirmMerge">{{ merging ? '重新校验并合并中…' : '确认合并重复视频' }}</button>
          </div>
        </div>
      </div>
    </Teleport>

    <!-- 删除确认：先演练，看清范围再动手 -->
    <div
      v-if="confirming"
      class="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4"
      @click.self="confirming = null"
    >
      <div class="card max-h-[80dvh] w-full max-w-lg space-y-3 overflow-y-auto">
        <p class="text-sm font-medium text-gray-200">
          联动删除 <span class="font-mono text-brand">{{ confirming.code }}</span>
        </p>

        <p v-if="previewing" class="text-xs text-gray-500">正在演练，查询会删除的内容…</p>

        <template v-else-if="preview">
          <p class="text-xs text-gray-400">以下内容将被删除：</p>

          <div class="space-y-2 text-[11px]">
            <div>
              <p class="text-gray-500">
                种子（{{ (preview.torrents_deleted || []).length }} 个，仅删任务不删文件）
              </p>
              <p
                v-for="h in preview.torrents_deleted"
                :key="h"
                class="truncate font-mono text-gray-400"
              >
                {{ h }}
              </p>
              <p v-if="!(preview.torrents_deleted || []).length" class="text-gray-600">无</p>
            </div>

            <div>
              <p class="text-gray-500">
                源文件（{{ (preview.files_deleted || []).length }} 个）
              </p>
              <p
                v-for="p in preview.files_deleted"
                :key="p"
                class="truncate text-red-400"
                :title="p"
              >
                {{ p }}
              </p>
              <p v-if="!(preview.files_deleted || []).length" class="text-gray-600">无</p>
            </div>

            <div>
              <p class="text-gray-500">
                硬链接（{{ (preview.links_deleted || []).length }} 个）
              </p>
              <p
                v-for="p in preview.links_deleted"
                :key="p"
                class="truncate text-red-400"
                :title="p"
              >
                {{ p }}
              </p>
            </div>

            <div v-if="(preview.sidecars_deleted || []).length">
              <p class="text-gray-500">
                刮削附属（{{ preview.sidecars_deleted.length }} 个，配置/图片/字幕）
              </p>
              <p
                v-for="p in preview.sidecars_deleted"
                :key="p"
                class="truncate text-red-400"
                :title="p"
              >
                {{ p }}
              </p>
            </div>

            <div v-if="(preview.dirs_deleted || []).length">
              <p class="text-gray-500">
                空目录（{{ preview.dirs_deleted.length }} 个）
              </p>
              <p
                v-for="p in preview.dirs_deleted"
                :key="p"
                class="truncate text-red-400"
                :title="p"
              >
                {{ p }}
              </p>
            </div>

            <p v-if="(preview.errors || []).length" class="text-amber-400">
              {{ preview.errors.join('; ') }}
            </p>
          </div>

          <p class="rounded-lg bg-red-950/40 px-3 py-2 text-[11px] text-red-300">
            文件删除不可撤销。有效下载关联会清除，删除前的信息和处理结果保留在删除历史中，之后可重新订阅。
          </p>
        </template>

        <div class="flex justify-end gap-2 pt-1">
          <button class="btn-ghost px-3 py-1.5 text-xs" @click="confirming = null">取消</button>
          <button
            class="rounded-lg bg-red-600 px-3 py-1.5 text-xs text-white transition-colors hover:bg-red-500 disabled:opacity-50"
            :disabled="deleting || previewing || !preview"
            @click="confirmDelete"
          >
            {{ deleting ? '删除中…' : deleteEnabled ? '确认删除' : '执行（仅演练）' }}
          </button>
        </div>
      </div>
    </div>

    <!-- 批量操作确认。选中多条时不逐条演练 —— 几十次演练要几十轮下载器
         往返，把要删什么说清楚比逐条列出来更实际 -->
    <div
      v-if="batchConfirm"
      class="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4"
      @click.self="batchConfirm = ''"
    >
      <div class="card w-full max-w-md space-y-3">
        <p class="text-sm font-medium text-gray-200">
          {{ batchConfirm === 'delete' ? '批量联动删除' : '批量删除记录' }}
          <span class="font-mono text-brand">{{ pickedCount }}</span> 条
        </p>

        <template v-if="batchConfirm === 'delete'">
          <p class="text-[11px] text-gray-400">
            对选中的每条关联执行：删种 → 删源文件 → 删媒体库里的硬链接 →
            清理刮削附属与空目录 → 清记录。Emby 里对应的影片会消失。
          </p>
          <p class="rounded-lg bg-red-950/40 px-3 py-2 text-[11px] text-red-300">
            文件删除不可撤销。有效下载关联会清除，删除前的信息和处理结果保留在删除历史中，之后可重新订阅。
          </p>
          <p v-if="!deleteEnabled" class="text-[11px] text-amber-300">
            联动删除未启用，本次只会演练，不会真的删除任何文件。
          </p>
        </template>

        <template v-else>
          <p class="text-[11px] text-gray-400">
            只删掉库里的关联记录，磁盘上的文件与下载器里的种子都不动。
            记录清掉后这些文件就不再受联动删除管，Emby 里照旧能看。
          </p>
        </template>

        <div class="flex justify-end gap-2 pt-1">
          <button
            class="btn-ghost px-3 py-1.5 text-xs"
            :disabled="batching"
            @click="batchConfirm = ''"
          >
            取消
          </button>
          <button
            v-if="batchConfirm === 'delete'"
            class="rounded-lg bg-red-600 px-3 py-1.5 text-xs text-white transition-colors hover:bg-red-500 disabled:opacity-50"
            :disabled="batching"
            @click="runBatchDelete"
          >
            {{ batching ? '删除中…' : deleteEnabled ? `确认删除 ${pickedCount} 条` : '执行（仅演练）' }}
          </button>
          <button
            v-else
            class="btn-primary px-3 py-1.5 text-xs"
            :disabled="batching"
            @click="runBatchDropRecords"
          >
            {{ batching ? '处理中…' : `确认删除 ${pickedCount} 条记录` }}
          </button>
        </div>
      </div>
    </div>

    <!-- AI 影评 -->
    <div
      v-if="reviewPanel"
      class="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4"
      @click.self="reviewPanel = null"
    >
      <div class="card max-h-[80dvh] w-full max-w-lg space-y-3 overflow-y-auto">
        <p class="text-sm font-medium text-gray-200">
          {{ reviewPanel.code }} 的 AI 看点
        </p>
        <p class="text-[11px] text-gray-500">
          按类别标签、演员与厂牌的历史作品归纳而来 —— AI 没看过影片，
          依据不足的项会留空。已写进影片旁的 NFO 与 Emby 简介
        </p>

        <div class="flex flex-wrap gap-2 text-[11px]">
          <span v-if="reviewPanel.cast_count" class="badge bg-gray-800 text-gray-300">
            出演 {{ reviewPanel.cast_count }} 人
          </span>
          <span v-if="reviewPanel.body_type" class="badge bg-gray-800 text-gray-300">
            {{ reviewPanel.body_type }}
          </span>
          <span v-if="reviewPanel.style" class="badge bg-gray-800 text-gray-300">
            {{ reviewPanel.style }}
          </span>
          <span
            v-if="!reviewPanel.nfo_time"
            class="badge bg-amber-950 text-amber-300"
            title="影片旁没有 NFO，或写入时失败。定时任务会再试"
          >
            未写入 NFO
          </span>
        </div>

        <ul
          v-if="(reviewPanel.highlights || []).length"
          class="space-y-1 text-[12px] text-gray-300"
        >
          <li v-for="(item, i) in reviewPanel.highlights" :key="i">· {{ item }}</li>
        </ul>

        <p v-if="reviewPanel.summary" class="text-[12px] leading-relaxed text-gray-400">
          {{ reviewPanel.summary }}
        </p>

        <div class="flex justify-end gap-2 pt-1">
          <button class="btn-ghost text-xs" @click="reviewPanel = null">关闭</button>
          <button
            class="btn-primary text-xs"
            :disabled="reviewBusy === reviewPanel.code"
            @click="makeReview({ code: reviewPanel.code })"
          >
            {{ reviewBusy === reviewPanel.code ? '生成中…' : '重新生成' }}
          </button>
        </div>
      </div>
    </div>

    <!-- 记录重建的配对结果 -->
    <div
      v-if="recoverPreview"
      class="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4"
      @click.self="recoverPreview = null"
    >
      <div class="card max-h-[80dvh] w-full max-w-lg space-y-3 overflow-y-auto">
        <p class="text-sm font-medium text-gray-200">重建缺失的关联记录</p>
        <p class="text-[11px] text-gray-500">
          按番号从下载历史里找回源文件路径。补的是「纳入管理」配不上的那批 ——
          那个要求源文件当前还在下载器里，这个源文件已删也能重建。
        </p>

        <div class="flex flex-wrap gap-2 text-[11px]">
          <span class="badge bg-gray-800 text-gray-400">
            未登记 {{ recoverPreview.total }}
          </span>
          <span class="badge bg-emerald-950/60 text-emerald-300">
            可重建 {{ (recoverPreview.recovered || []).length }}
          </span>
          <span class="badge bg-gray-800 text-gray-500">
            配不上 {{ (recoverPreview.unmatched || []).length }}
          </span>
        </div>

        <div v-if="(recoverPreview.recovered || []).length" class="space-y-1">
          <p class="text-[11px] text-gray-400">将重建（显示前 10 条）</p>
          <div
            v-for="row in recoverPreview.recovered.slice(0, 10)"
            :key="row.link_path"
            class="rounded bg-gray-900/60 px-2 py-1.5"
          >
            <p class="font-mono text-[11px] text-brand">
              {{ row.code }}
              <span v-if="!row.source_exists" class="text-red-400">（源文件已删）</span>
            </p>
            <p class="truncate text-[11px] text-gray-500" :title="row.link_path">
              {{ fileName(row.link_path) }}
            </p>
            <p class="truncate text-[11px] text-gray-600" :title="row.source_path">
              → {{ row.source_path }}
            </p>
          </div>
          <p
            v-if="recoverPreview.recovered.length > 10"
            class="text-[11px] text-gray-600"
          >
            还有 {{ recoverPreview.recovered.length - 10 }} 条…
          </p>
        </div>

        <p
          v-if="(recoverPreview.errors || []).length"
          class="rounded-lg bg-red-950/40 px-3 py-2 text-[11px] text-red-300"
        >
          {{ recoverPreview.errors.join('; ') }}
        </p>

        <div class="flex justify-end gap-2 pt-1">
          <button class="btn-ghost px-3 py-1.5 text-xs" @click="recoverPreview = null">
            取消
          </button>
          <button
            class="btn-primary px-3 py-1.5 text-xs"
            :disabled="recovering || !(recoverPreview.recovered || []).length"
            @click="confirmRecover"
          >
            {{ recovering ? '重建中…' : `确认重建 ${(recoverPreview.recovered || []).length} 条` }}
          </button>
        </div>
      </div>
    </div>
    <ScrapeMetadataDetail v-model:open="detailOpen" :row="detailRow" kind="link" :status-label="detailRow ? (detailRow.link_exists ? '硬链接存在' : '硬链接缺失') + ' · ' + (detailRow.source_exists === false || detailRow.source_gone ? '源文件已删' : '源文件存在') : ''">
      <template #pager="{ locked }">
        <DetailPager :items="items" :current="detailRow" field="link_path" :page="page" :size="size"
          :total="total" :busy="loading" :locked="locked" @select="showDetail" @turn="turnDetail" />
      </template>
    </ScrapeMetadataDetail>
  </PagePanel>
  <ModalDialog v-model:open="washOpen" title="智能洗版" size="2xl" scrollable :close-on-backdrop="!washBusy">
    <div v-if="washPolicy" class="space-y-4 text-sm">
      <fieldset class="space-y-3" :disabled="washBusy" @input="washPlan = null">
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
      <section class="space-y-2 border-t border-white/10 pt-3">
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
  </ModalDialog>
</template>
