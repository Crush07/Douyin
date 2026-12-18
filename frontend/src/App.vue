<script setup>
import { computed, onMounted, onBeforeUnmount, ref, watch } from 'vue'

const data = ref({ authors: [] })
const loading = ref(true)
const loadError = ref('')
const keyword = ref('')
const activeAuthor = ref('all')
const sortOrder = ref('newest')
const pageSize = 24
const visibleCount = ref(pageSize)
const selectedVideo = ref(null)

// 播放器 DOM
const videoStage = ref(null)
const videoElement = ref(null)

// 弹幕状态
const danmakuEnabled = ref(true)
const currentVideoTime = ref(0)
// 弹幕滚动动画时长（秒），需与 style.css 中 .danmaku-item 的 animation-duration 保持一致
const DANMAKU_DURATION = 18

// 当前视频弹幕
const danmakuList = computed(() => {
  const list = selectedVideo.value?.danmaku
  return Array.isArray(list) ? list : []
})

// 是否有弹幕
const hasDanmaku = computed(() => danmakuList.value.length > 0)

const authors = computed(() => Array.isArray(data.value?.authors) ? data.value.authors : [])
const allVideos = computed(() => authors.value.flatMap(author =>
  (Array.isArray(author.videos) ? author.videos : []).map(video => ({
    ...video,
    author,
    authorInfo: author.author_info || {},
  }))
))
const totalVideos = computed(() => allVideos.value.length)
const filteredVideos = computed(() => {
  const q = keyword.value.trim().toLocaleLowerCase()
  let list = allVideos.value.filter(video => {
    const authorUrl = video.author?.author_url || ''
    const authorName = video.authorInfo?.nickname || ''
    if (activeAuthor.value !== 'all' && authorUrl !== activeAuthor.value) return false
    if (!q) return true
    return [video.desc, authorName, video.aweme_id, video.authorInfo?.douyin_id]
      .some(value => String(value || '').toLocaleLowerCase().includes(q))
  })
  list = [...list].sort((a, b) => {
    const diff = Number(a.create_time || 0) - Number(b.create_time || 0)
    return sortOrder.value === 'newest' ? -diff : diff
  })
  return list
})
const displayedVideos = computed(() => filteredVideos.value.slice(0, visibleCount.value))
const totalAuthors = computed(() => authors.value.length)
const latestTime = computed(() => {
  const times = allVideos.value.map(v => Number(v.create_time || 0)).filter(Boolean)
  return times.length ? formatDate(Math.max(...times)) : '--'
})

function formatDate(timestamp) {
  if (!timestamp) return '时间未知'
  const date = new Date(Number(timestamp) * 1000)
  if (Number.isNaN(date.getTime())) return '时间未知'
  return new Intl.DateTimeFormat('zh-CN', {
    year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', hour12: false,
  }).format(date)
}
function coverOf(video) {
  const covers = Array.isArray(video.cover) ? video.cover : []
  return covers.find(Boolean) || ''
}
function videoUrlOf(video) {
  const urls = Array.isArray(video?.video_url) ? video.video_url.filter(Boolean) : []
  return urls.find((url) => /^https:\/\/www\.douyin\.com\/aweme\/v1\/play\//.test(url)) || urls[0] || ''
}
function proxiedVideoUrl(video) {
  const source = videoUrlOf(video)
  if (!source) return ''
  // 设置了 VITE_VIDEO_PROXY_URL 时使用独立后端（如 http://localhost:8000/api/video），
  // 否则继续使用 vite.config.js 内置的 __douyin_video 代理。
  const endpoint = import.meta.env.VITE_VIDEO_PROXY_URL || `${import.meta.env.BASE_URL}__douyin_video`
  return `${endpoint}?url=${encodeURIComponent(source)}`
}
function openVideo(video) {
  if (!videoUrlOf(video)) return
  currentVideoTime.value = 0
  visibleMap.clear()
  visibleDanmaku.value = []
  selectedVideo.value = video
}
// 解析弹幕时间：支持 00:05、01:23、01:02:03 和数字秒数
function parseDanmakuTime(value) {
  if (typeof value === 'number') return value

  const text = String(value || '').trim()

  if (/^\d+(\.\d+)?$/.test(text)) {
    return Number(text)
  }

  const parts = text.split(':').map(Number)

  if (!parts.length || parts.some(Number.isNaN)) return -1

  return parts.reduce((total, part) => total * 60 + part, 0)
}
// 预解析弹幕：只在弹幕列表变化时执行，避免每次 timeupdate 重复解析时间
const parsedDanmaku = computed(() =>
  danmakuList.value.map((item, index) => {
    const start = parseDanmakuTime(item.time)

    return {
      ...item,
      index,
      start,
      key: `${index}-${start}-${item.content || ''}`,
    }
  })
)
// 当前显示中的弹幕：timeupdate 只负责进出时间窗口，移动完全交给 CSS 动画
const visibleDanmaku = ref([])
let visibleMap = new Map()

function syncDanmaku() {
  if (!danmakuEnabled.value) {
    visibleMap.clear()
    if (visibleDanmaku.value.length) visibleDanmaku.value = []
    return
  }

  const now = currentVideoTime.value
  const next = []

  for (const item of parsedDanmaku.value) {
    if (!item.content || item.start < 0) continue

    const elapsed = now - item.start
    if (elapsed < 0 || elapsed >= DANMAKU_DURATION) continue

    let entry = visibleMap.get(item.key)
    if (!entry) {
      // 首次进入时间窗口时固定动画进度，之后不再随 timeupdate 改动
      entry = { ...item, delay: elapsed }
      visibleMap.set(item.key, entry)
    }
    next.push(entry)
  }

  const alive = new Set(next.map(item => item.key))
  for (const key of visibleMap.keys()) {
    if (!alive.has(key)) visibleMap.delete(key)
  }

  // 成员没变化就不更新引用，避免每个 timeupdate 都触发重新渲染
  const current = visibleDanmaku.value
  if (next.length !== current.length || next.some((item, i) => item !== current[i])) {
    visibleDanmaku.value = next
  }
}
// 视频时间更新
function updateVideoTime() {
  if (!videoElement.value) return
  currentVideoTime.value = videoElement.value.currentTime || 0
  syncDanmaku()
}
// 跳转后重新对齐弹幕动画进度
function handleSeeked() {
  visibleMap = new Map()
  updateVideoTime()
}
watch(danmakuEnabled, syncDanmaku)
// 全屏切换
async function toggleFullscreen() {
  const element = videoStage.value
  if (!element) return

  try {
    if (document.fullscreenElement) {
      await document.exitFullscreen()
    } else if (element.requestFullscreen) {
      await element.requestFullscreen()
    } else if (element.webkitRequestFullscreen) {
      element.webkitRequestFullscreen()
    }
  } catch (error) {
    console.error('全屏切换失败：', error)
  }
}
// 关闭视频时重置播放器状态
function closeVideo() {
  selectedVideo.value = null
  currentVideoTime.value = 0
  visibleMap.clear()
  visibleDanmaku.value = []
  danmakuEnabled.value = true
}
function onKeydown(event) {
  // 全屏时 Esc 交给浏览器退出全屏，不关闭弹窗
  if (event.key === 'Escape' && !document.fullscreenElement) closeVideo()
}
function loadMore() {
  visibleCount.value += pageSize
}
function resetPage() {
  visibleCount.value = pageSize
}
async function loadData() {
  loading.value = true
  loadError.value = ''
  try {
    const response = await fetch(`${import.meta.env.BASE_URL}data/douyin_videos.json`, { cache: 'no-store' })
    if (!response.ok) throw new Error(`HTTP ${response.status}`)
    const json = await response.json()
    if (!json || !Array.isArray(json.authors)) throw new Error('JSON 顶层必须包含 authors 数组')
    data.value = json
  } catch (error) {
    loadError.value = `数据加载失败：${error.message}。请确认 public/data/douyin_videos.json 存在且是有效 JSON。`
  } finally {
    loading.value = false
  }
}
onMounted(() => {
  loadData()
  window.addEventListener('keydown', onKeydown)
})
onBeforeUnmount(() => window.removeEventListener('keydown', onKeydown))
</script>

<template>
  <div class="app-shell">
    <header class="topbar">
      <a class="brand" href="#" aria-label="抖音采集看板首页">
        <span class="brand-mark">D</span>
        <span>Douyin<span class="brand-muted"> / ARCHIVE</span></span>
      </a>
      <div class="topbar-right">
        <span class="live-dot"></span>
        <span>本地数据看板</span>
        <button class="refresh-btn" type="button" @click="loadData">刷新数据</button>
      </div>
    </header>

    <main class="main-content">
      <section class="intro">
        <div>
          <div class="eyebrow">CREATOR CONTENT MONITOR</div>
          <h1>视频采集<span>档案库</span></h1>
          <p class="intro-desc">集中浏览已采集作者与作品，支持关键词检索和视频预览。</p>
        </div>
        <div class="intro-tag">JSON DATA SOURCE <span>●</span></div>
      </section>

      <section class="stats-grid">
        <article class="stat-card">
          <div class="stat-label">采集作者</div>
          <div class="stat-value">{{ totalAuthors.toLocaleString('zh-CN') }}<small>位</small></div>
          <div class="stat-foot">Authors tracked</div>
        </article>
        <article class="stat-card">
          <div class="stat-label">视频总数</div>
          <div class="stat-value">{{ totalVideos.toLocaleString('zh-CN') }}<small>条</small></div>
          <div class="stat-foot">Collected videos</div>
        </article>
        <article class="stat-card">
          <div class="stat-label">最新作品</div>
          <div class="stat-value stat-date">{{ latestTime }}</div>
          <div class="stat-foot">Latest publish time</div>
        </article>
      </section>

      <section class="workspace">
        <aside class="sidebar">
          <div class="section-heading">
            <div>
              <div class="eyebrow">CREATORS</div>
              <h2>作者列表</h2>
            </div>
            <span class="count-pill">{{ totalAuthors }}</span>
          </div>
          <button
            class="author-item"
            :class="{ active: activeAuthor === 'all' }"
            type="button"
            @click="activeAuthor = 'all'; resetPage()"
          >
            <span class="all-avatar">ALL</span>
            <span class="author-copy"><strong>全部作者</strong><small>{{ totalVideos }} 个作品</small></span>
            <span class="author-arrow">›</span>
          </button>
          <div class="author-list">
            <button
              v-for="author in authors"
              :key="author.author_url || author.author_info?.sec_uid"
              class="author-item"
              :class="{ active: activeAuthor === author.author_url }"
              type="button"
              @click="activeAuthor = author.author_url; resetPage()"
            >
              <img
                v-if="author.author_info?.avatar"
                class="avatar"
                :src="author.author_info.avatar"
                :alt="author.author_info.nickname || '作者头像'"
                loading="lazy"
                referrerpolicy="no-referrer"
              />
              <span v-else class="avatar avatar-fallback">{{ (author.author_info?.nickname || '?').slice(0, 1) }}</span>
              <span class="author-copy">
                <strong>{{ author.author_info?.nickname || '未命名作者' }}</strong>
                <small>{{ (author.videos || []).length }} 个作品</small>
              </span>
              <span class="author-arrow">›</span>
            </button>
            <div v-if="!loading && !authors.length && !loadError" class="empty-authors">暂无作者数据</div>
          </div>
        </aside>

        <section class="video-section">
          <div class="video-toolbar">
            <div class="section-heading video-heading">
              <div>
                <div class="eyebrow">VIDEO LIBRARY</div>
                <h2>{{ activeAuthor === 'all' ? '全部视频' : (authors.find(a => a.author_url === activeAuthor)?.author_info?.nickname || '作者视频') }}</h2>
              </div>
              <span class="result-count">{{ filteredVideos.length }} RESULTS</span>
            </div>
            <div class="filters">
              <label class="search-box">
                <span class="search-icon">⌕</span>
                <input v-model="keyword" type="search" placeholder="搜索视频文案、作者或作品 ID…" @input="resetPage" />
                <kbd>⌘ K</kbd>
              </label>
              <select v-model="sortOrder" aria-label="排序方式" @change="resetPage">
                <option value="newest">最新发布</option>
                <option value="oldest">最早发布</option>
              </select>
            </div>
          </div>

          <div v-if="loading" class="state-panel">
            <div class="spinner"></div><strong>正在读取采集数据</strong><span>加载 douyin_videos.json</span>
          </div>
          <div v-else-if="loadError" class="state-panel error-panel">
            <div class="state-icon">!</div><strong>无法读取数据文件</strong><span>{{ loadError }}</span>
            <button class="retry-btn" type="button" @click="loadData">重新加载</button>
          </div>
          <div v-else-if="!filteredVideos.length" class="state-panel">
            <div class="state-icon">⌕</div><strong>没有找到匹配的视频</strong><span>尝试更换关键词，或选择其他作者。</span>
            <button class="retry-btn" type="button" @click="keyword = ''; activeAuthor = 'all'; resetPage()">清除筛选</button>
          </div>
          <template v-else>
            <div class="video-grid">
              <article v-for="video in displayedVideos" :key="video.aweme_id" class="video-card">
                <button class="cover-wrap" type="button" :disabled="!videoUrlOf(video)" @click="openVideo(video)" :aria-label="`播放视频：${video.desc || video.aweme_id}`">
                  <img v-if="coverOf(video)" :src="coverOf(video)" :alt="video.desc || '视频封面'" loading="lazy" referrerpolicy="no-referrer" />
                  <div v-else class="cover-placeholder"><span>DOUYIN</span></div>
                  <span class="play-button" v-if="videoUrlOf(video)">▶</span>
                  <span class="no-video" v-else>暂无播放地址</span>
                </button>
                <div class="video-info">
                  <p class="video-desc">{{ video.desc || '（无视频文案）' }}</p>
                  <div class="video-author">
                    <img v-if="video.authorInfo.avatar" :src="video.authorInfo.avatar" alt="" loading="lazy" referrerpolicy="no-referrer" />
                    <span v-else class="mini-avatar">{{ (video.authorInfo.nickname || '?').slice(0, 1) }}</span>
                    <span class="author-name">{{ video.authorInfo.nickname || '未知作者' }}</span>
                    <span class="publish-time">{{ formatDate(video.create_time) }}</span>
                  </div>
                  <div class="video-id">ID {{ video.aweme_id || '未知' }}</div>
                </div>
              </article>
            </div>
            <div class="load-more-wrap" v-if="displayedVideos.length < filteredVideos.length">
              <button class="load-more" type="button" @click="loadMore">加载更多 <span>↓</span></button>
              <span>已显示 {{ displayedVideos.length }} / {{ filteredVideos.length }} 条</span>
            </div>
          </template>
        </section>
      </section>
      <footer class="footer">DOUYIN CONTENT ARCHIVE <span>数据来源：本地 script/douyin_videos.json</span></footer>
    </main>

    <Transition name="modal">
      <div v-if="selectedVideo" class="modal-backdrop" @click.self="closeVideo">
        <section class="video-modal" role="dialog" aria-modal="true" aria-label="视频播放">
          <header class="modal-header">
            <div>
              <strong>{{ selectedVideo.authorInfo.nickname || '未知作者' }}</strong>
              <span>{{ formatDate(selectedVideo.create_time) }}</span>
            </div>
            <button type="button" class="modal-close" @click="closeVideo" aria-label="关闭">×</button>
          </header>

          <!-- 视频播放区域 -->
          <div ref="videoStage" class="video-stage">
            <video
              :key="selectedVideo.aweme_id"
              ref="videoElement"
              :src="proxiedVideoUrl(selectedVideo)"
              controls
              autoplay
              playsinline
              preload="metadata"
              referrerpolicy="no-referrer"
              @timeupdate="updateVideoTime"
              @seeked="handleSeeked"
              @loadedmetadata="updateVideoTime"
            ></video>

            <!-- 弹幕显示层 -->
            <div v-if="danmakuEnabled && hasDanmaku" class="danmaku-layer">
              <div
                v-for="item in visibleDanmaku"
                :key="item.key"
                class="danmaku-item"
                :style="{
                  top: `${12 + (item.index % 7) * 12}%`,
                  animationDelay: `-${item.delay}s`
                }"
              >
                {{ item.content }}
              </div>
            </div>
          </div>

          <!-- 播放器工具栏 -->
          <div class="player-toolbar">
            <div class="danmaku-info">
              <span class="danmaku-count">弹幕 {{ danmakuList.length }} 条</span>
              <span v-if="selectedVideo.danmaku_collected" class="danmaku-status success">已采集</span>
              <span v-else class="danmaku-status">
                {{ selectedVideo.danmaku_status === 'unavailable'
                  ? '作品不可用'
                  : selectedVideo.danmaku_status === 'failed'
                    ? '采集失败'
                    : '未完成采集'
                }}
              </span>
            </div>

            <div class="player-actions">
              <button
                type="button"
                class="player-action"
                :class="{ active: danmakuEnabled }"
                :disabled="!hasDanmaku"
                @click="danmakuEnabled = !danmakuEnabled"
              >
                {{ danmakuEnabled ? '弹幕：开' : '弹幕：关' }}
              </button>

              <button type="button" class="player-action fullscreen-action" @click="toggleFullscreen">
                <span>⛶</span>
                全屏
              </button>
            </div>
          </div>

          <p class="modal-desc">{{ selectedVideo.desc || '（无视频文案）' }}</p>
          <a class="douyin-link" :href="selectedVideo.author?.author_url" target="_blank" rel="noopener noreferrer">打开抖音作者主页 ↗</a>
        </section>
      </div>
    </Transition>
  </div>
</template>