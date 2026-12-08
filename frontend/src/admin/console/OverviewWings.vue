<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { http } from '@/shared/http'
import { formatTime } from '@/shared/format'
import {
  NO_DATA,
  RANGE_PRESETS,
  rangeParams,
  type RangePreset,
  type RunStats,
  leaderDisplayName,
  leaderShowsAccountMeta,
} from '../runs'
import { arcPath, statusRings, trendOption } from '../charts'
import TechChart from '../components/TechChart.vue'
import CountUp from '../components/CountUp.vue'

type UpstreamStats = {
  total: number
  error_count: number
  error_rate: number
  duration_ms: { samples: number; p50: number | null; p95: number | null; p95_insufficient: boolean }
  slowest_paths: { path: string; p95_ms: number | null; samples: number; avg_ms: number }[]
  error_paths: { path: string; count: number }[]
}

const router = useRouter()
const preset = ref<RangePreset>('24h')
const stats = ref<RunStats | null>(null)
const upstream = ref<UpstreamStats | null>(null)
const failed = ref(false)
const loading = ref(false)
let range = rangeParams(preset.value)

async function load() {
  if (document.hidden) return
  loading.value = true
  range = rangeParams(preset.value)
  try {
    const [runStats, upStats] = await Promise.all([
      http.get<RunStats>('/v1/admin/runs/stats', range),
      http.get<UpstreamStats>('/v1/admin/upstream/stats', range).catch(() => null),
    ])
    stats.value = runStats
    upstream.value = upStats
    failed.value = false
  } catch {
    failed.value = true
  } finally {
    loading.value = false
  }
}

function setPreset(p: RangePreset) {
  preset.value = p
  load()
}

function goList(query: Record<string, string>) {
  router.push({ path: '/runs', query: { ...range, ...query } })
}

const trend = computed(() => (stats.value ? trendOption(stats.value) : null))
const rings = computed(() => (stats.value ? statusRings(stats.value) : []))
const obsDegraded = computed(() => stats.value && stats.value.observability?.status !== 'ok')

const livePulse = computed(() => (stats.value?.in_progress ?? 0) > 0)

const channelShare = computed(() => {
  const s = stats.value
  const total = s?.user_messages ?? 0
  const oa = s?.user_messages_oa_web ?? 0
  const wecom = s?.user_messages_wecom ?? 0
  if (!total) return { oa: 0, wecom: 0 }
  return { oa: Math.round((oa / total) * 1000) / 10, wecom: Math.round((wecom / total) * 1000) / 10 }
})

const crumbs = computed(() => {
  const s = stats.value
  if (!s) return []
  return [
    { key: 'users', em: 'USERS', label: '活跃员工', value: s.active_users },
    { key: 'threads', em: 'THREADS', label: '对话会话', value: s.threads },
    { key: 'model', em: 'MODEL', label: '模型调用', value: s.model_calls },
    { key: 'tools', em: 'TOOLS', label: 'Tool 调用', value: s.tool_calls },
  ]
})

const ENERGY = 32
const energy = computed(() => {
  const t = stats.value?.tokens
  if (!t || !t.total_tokens) return null
  const prompt = Math.round((t.prompt_tokens / t.total_tokens) * ENERGY)
  return Array.from({ length: ENERGY }, (_, i) => (i < prompt ? 'in' : 'out'))
})

const RING_R0 = 70
const RING_STEP = 11
const ringR = (i: number) => RING_R0 - i * RING_STEP

const root = ref<HTMLDivElement>()
const leftWing = ref<HTMLElement>()
const size = ref({ w: 0, h: 0, wing: 0, cy: 0 })
const resizer = new ResizeObserver(measure)
function measure() {
  const el = root.value
  if (!el) return
  const rect = el.getBoundingClientRect()
  size.value = {
    w: el.clientWidth,
    h: el.clientHeight,
    wing: leftWing.value?.offsetWidth ?? 0,
    cy: window.innerHeight / 2 - rect.top,
  }
}

/** 两翼内侧到大脑边缘的数据流弧线 */
const streams = computed(() => {
  const { w, h, wing, cy } = size.value
  if (!w || !wing) return []
  const cx = w / 2
  const out: { d: string; side: 'l' | 'r'; dur: number }[] = []
  ;[0.2, 0.5, 0.8].forEach((f, i) => {
    const y0 = h * f
    const ty = cy + (y0 - cy) * 0.28
    const lx = 20 + wing + 10
    const ltx = cx - 150
    out.push({ d: `M ${lx} ${y0} C ${lx + 140} ${y0}, ${ltx - 160} ${ty}, ${ltx} ${ty}`, side: 'l', dur: 2.6 + i * 0.7 })
    const rx = w - 20 - wing - 10
    const rtx = cx + 150
    out.push({ d: `M ${rx} ${y0} C ${rx - 140} ${y0}, ${rtx + 160} ${ty}, ${rtx} ${ty}`, side: 'r', dur: 3.1 + i * 0.6 })
  })
  return out
})

let timer = 0
onMounted(() => {
  load()
  timer = window.setInterval(load, 60_000)
  resizer.observe(root.value!)
  window.addEventListener('resize', measure)
  measure()
})
onBeforeUnmount(() => {
  clearInterval(timer)
  resizer.disconnect()
  window.removeEventListener('resize', measure)
})
</script>

<template>
  <div ref="root" class="wings">
    <svg class="streams" aria-hidden="true">
      <defs>
        <linearGradient id="stream-l" x1="0" x2="1">
          <stop offset="0" stop-color="#22d3ee" stop-opacity="0.55" />
          <stop offset="1" stop-color="#22d3ee" stop-opacity="0" />
        </linearGradient>
        <linearGradient id="stream-r" x1="1" x2="0">
          <stop offset="0" stop-color="#818cf8" stop-opacity="0.55" />
          <stop offset="1" stop-color="#818cf8" stop-opacity="0" />
        </linearGradient>
      </defs>
      <g v-for="(s, i) in streams" :key="i">
        <path :d="s.d" class="stream" :stroke="`url(#stream-${s.side})`" />
        <path :d="s.d" class="stream-dash" :class="s.side" :style="{ animationDuration: `${s.dur}s` }" />
        <circle r="2.4" class="spark" :class="s.side">
          <animateMotion :dur="`${s.dur}s`" repeatCount="indefinite" :path="s.d" />
        </circle>
      </g>
    </svg>

    <aside ref="leftWing" class="wing left">
      <header class="hud-head" style="--i: 0">
        <span class="hud-title">运行态势<em>TELEMETRY</em></span>
        <span class="presets">
          <button
            v-for="p in RANGE_PRESETS"
            :key="p.value"
            type="button"
            :class="{ on: preset === p.value }"
            @click="setPreset(p.value)"
          >
            {{ p.value.toUpperCase() }}
          </button>
        </span>
      </header>

      <div v-if="failed && !stats" class="hud-empty">统计数据加载失败</div>
      <template v-else-if="stats">
        <div v-if="obsDegraded" class="obs-warn" style="--i: 1">▲ 运行监控写入降级，统计可能暂缺部分记录</div>

        <div class="telemetry-hud">
          <section class="telemetry-hero" :class="{ live: livePulse }" style="--i: 2">
            <div class="hero-gauge" aria-hidden="true">
              <svg viewBox="0 0 116 108" class="hero-gauge-svg">
                <defs>
                  <radialGradient id="hero-glow">
                    <stop offset="0" stop-color="#22d3ee" stop-opacity="0.22" />
                    <stop offset="1" stop-color="#22d3ee" stop-opacity="0" />
                  </radialGradient>
                </defs>
                <ellipse cx="58" cy="58" rx="52" ry="46" fill="url(#hero-glow)" />
                <path d="M 15 72 A 43 43 0 0 1 101 72" class="hero-track" />
                <circle cx="58" cy="54" r="38" class="hero-ring spin-slow" />
                <circle cx="58" cy="54" r="30" class="hero-ring-inner" />
              </svg>
            </div>
            <div class="hero-body">
              <div v-if="livePulse" class="hero-live">● LIVE</div>
              <div v-else class="hero-live idle">○ STANDBY</div>
              <div class="ro-label"><em>RUNS</em>服务次数</div>
              <div class="hero-val"><CountUp :value="stats.total" /></div>
              <div class="hero-sub">
                <span class="hs-block">
                  <em>ACTIVE</em>
                  <b class="tech-num"><CountUp :value="stats.in_progress" /></b>
                  <span class="hs-hint">进行中</span>
                </span>
              </div>
            </div>
          </section>

          <section class="msg-board" style="--i: 3">
            <div class="hud-label"><i />用户发消息<em>USER CHAT</em></div>
            <div class="msg-total">
              <div class="msg-total-val"><CountUp :value="stats.user_messages" /></div>
              <div class="msg-total-cap">仅统计用户发出的消息</div>
            </div>
            <div class="msg-rails">
              <div class="msg-rail oa">
                <div class="rail-head">
                  <span class="rail-tag">OA 端</span>
                  <span class="rail-val tech-num"><CountUp :value="stats.user_messages_oa_web" /></span>
                </div>
                <div class="rail-track">
                  <i class="rail-fill" :style="{ width: `${channelShare.oa}%` }" />
                </div>
                <div class="rail-pct tech-num">{{ channelShare.oa }}%</div>
              </div>
              <div class="msg-rail wecom">
                <div class="rail-head">
                  <span class="rail-tag">企微端</span>
                  <span class="rail-val tech-num"><CountUp :value="stats.user_messages_wecom" /></span>
                </div>
                <div class="rail-track">
                  <i class="rail-fill" :style="{ width: `${channelShare.wecom}%` }" />
                </div>
                <div class="rail-pct tech-num">{{ channelShare.wecom }}%</div>
              </div>
            </div>
            <p v-if="stats.user_messages_other > 0" class="msg-other tech-num">
              其他渠道 {{ stats.user_messages_other }}
            </p>
          </section>

          <div class="telemetry-crumbs" style="--i: 4">
            <div v-for="(c, idx) in crumbs" :key="c.key" class="crumb" :style="{ '--k': idx }">
              <span class="crumb-em">{{ c.em }}</span>
              <span class="crumb-label">{{ c.label }}</span>
              <span class="crumb-val tech-num"><CountUp :value="c.value" /></span>
            </div>
          </div>

          <section class="token token-compact" style="--i: 5">
            <div class="hud-label soft"><i />Token<em>PROVIDER USAGE</em></div>
            <template v-if="stats.tokens && energy">
              <div class="token-val"><CountUp :value="stats.tokens.total_tokens" /></div>
              <div class="energy">
                <i v-for="(e, i) in energy" :key="i" :class="e" :style="{ '--d': `${i * 25}ms` }" />
              </div>
              <div class="token-legend tech-num">
                <span><b class="in" />输入 {{ stats.tokens.prompt_tokens.toLocaleString('en-US') }}</span>
                <span><b class="out" />输出 {{ stats.tokens.completion_tokens.toLocaleString('en-US') }}</span>
              </div>
            </template>
            <template v-else>
              <div class="token-val muted">{{ NO_DATA }}</div>
              <div class="ro-sub">范围内没有提供方返回的用量记录</div>
            </template>
          </section>

          <section class="upstream-hud" style="--i: 6">
            <div class="hud-label soft"><i />上游 HTTP<em>UPSTREAM</em></div>
            <template v-if="upstream && upstream.total > 0">
              <div class="up-grid">
                <div class="up-cell">
                  <em>CALLS</em>
                  <b class="tech-num"><CountUp :value="upstream.total" /></b>
                </div>
                <div class="up-cell" :class="{ bad: upstream.error_rate >= 0.05 }">
                  <em>ERR%</em>
                  <b class="tech-num">{{ (upstream.error_rate * 100).toFixed(1) }}%</b>
                </div>
                <div class="up-cell">
                  <em>P50</em>
                  <b class="tech-num">{{ upstream.duration_ms.p50 ?? '—' }}<small v-if="upstream.duration_ms.p50 != null">ms</small></b>
                </div>
                <div class="up-cell">
                  <em>P95</em>
                  <b class="tech-num">{{ upstream.duration_ms.p95_insufficient ? '样本不足' : (upstream.duration_ms.p95 ?? '—') }}<small v-if="!upstream.duration_ms.p95_insufficient && upstream.duration_ms.p95 != null">ms</small></b>
                </div>
              </div>
              <div v-if="upstream.slowest_paths.length" class="up-list">
                <div class="up-list-cap">最慢 path</div>
                <div v-for="row in upstream.slowest_paths.slice(0, 3)" :key="row.path" class="up-row tech-num">
                  <span class="up-path" :title="row.path">{{ row.path }}</span>
                  <span>{{ row.avg_ms }}ms</span>
                </div>
              </div>
              <div v-if="upstream.error_paths.length" class="up-list">
                <div class="up-list-cap">错误 path</div>
                <div v-for="row in upstream.error_paths.slice(0, 3)" :key="'e-' + row.path" class="up-row tech-num">
                  <span class="up-path" :title="row.path">{{ row.path }}</span>
                  <span class="bad">×{{ row.count }}</span>
                </div>
              </div>
            </template>
            <div v-else class="ro-sub">{{ NO_DATA }} · 尚无 upstream_http 事件</div>
          </section>
        </div>
      </template>
      <div v-else class="hud-empty">{{ loading ? '正在接收遥测…' : NO_DATA }}</div>
    </aside>

    <aside class="wing right">
      <header class="hud-head" style="--i: 0">
        <span class="hud-title">态势分析<em>ANALYTICS</em></span>
        <span v-if="stats" class="stamp tech-num">SYNC {{ formatTime(stats.generated_at).slice(11) }}</span>
      </header>
      <template v-if="stats">
        <section class="framed" style="--i: 1">
          <div class="hud-label"><i />按天趋势<em>DAILY · UTC+8</em></div>
          <div class="bracket">
            <TechChart :option="trend" height="168px" />
            <div class="scanline" />
          </div>
        </section>

        <section style="--i: 2">
          <div class="hud-label"><i />状态分布<em>STATUS</em></div>
          <div v-if="!rings.length" class="hud-empty small">{{ NO_DATA }}</div>
          <div v-else class="rings">
            <svg viewBox="0 0 160 160" class="rings-svg">
              <defs>
                <radialGradient id="g-glass">
                  <stop offset="0" stop-color="#22d3ee" stop-opacity="0.16" />
                  <stop offset="0.75" stop-color="#6366f1" stop-opacity="0.05" />
                  <stop offset="1" stop-color="#6366f1" stop-opacity="0" />
                </radialGradient>
              </defs>
              <circle cx="80" cy="80" r="74" fill="url(#g-glass)" />
              <circle cx="80" cy="80" r="78" class="g-dash spin" />
              <g v-for="(r, i) in rings" :key="r.id">
                <circle cx="80" cy="80" :r="ringR(i)" class="ring-track" />
                <path
                  :d="arcPath(80, 80, ringR(i), 0, r.ratio * 360)"
                  pathLength="1"
                  class="ring-arc"
                  :stroke="r.color"
                  :style="{ '--d': `${i * 120}ms`, color: r.color }"
                  @click="goList({ status: r.id })"
                >
                  <title>{{ r.label }}：{{ r.value }}</title>
                </path>
              </g>
              <text x="80" y="78" class="rings-total">{{ stats.total }}</text>
              <text x="80" y="92" class="rings-cap">TOTAL</text>
            </svg>
            <div class="ring-legend">
              <button v-for="r in rings" :key="r.id" type="button" @click="goList({ status: r.id })">
                <b :style="{ background: r.color, boxShadow: `0 0 6px ${r.color}` }" />
                <span class="rl-label">{{ r.label }}</span>
                <span class="rl-val tech-num">{{ r.value }}</span>
                <span class="rl-pct tech-num">{{ Math.round(r.ratio * 100) }}%</span>
              </button>
            </div>
          </div>
        </section>

        <section class="term token-board" style="--i: 3">
          <div class="hud-label"><i />用户 Token<em>LEADERS · TOP 5</em></div>
          <div v-if="!stats.token_leaders?.length" class="term-line idle">&gt; {{ NO_DATA }}<span class="caret cyan" /></div>
          <div
            v-for="(u, i) in stats.token_leaders"
            :key="u.oa"
            class="leader-row"
            :style="{ '--r': i }"
          >
            <div class="leader-main">
              <span class="t-prompt">&gt;</span>
              <span class="t-rank" :class="{ top: i < 3 }">[{{ String(i + 1).padStart(2, '0') }}]</span>
              <span class="t-name">{{ leaderDisplayName(u) }}</span>
              <span class="t-dots" />
              <span class="t-count">{{ u.total_tokens.toLocaleString('en-US') }}</span>
            </div>
            <span v-if="leaderShowsAccountMeta(u) || u.department" class="t-meta tech-num">
              <template v-if="leaderShowsAccountMeta(u)">{{ u.oa }}</template>
              <template v-if="u.department">
                <template v-if="leaderShowsAccountMeta(u)"> · </template>{{ u.department }}
              </template>
            </span>
            <span class="t-io tech-num">
              in {{ u.prompt_tokens.toLocaleString('en-US') }} / out {{ u.completion_tokens.toLocaleString('en-US') }}
            </span>
          </div>
        </section>
      </template>
      <div v-else class="hud-empty">{{ loading ? '正在接收遥测…' : NO_DATA }}</div>
    </aside>
  </div>
</template>

<style scoped>
.wings {
  position: absolute;
  inset: 76px 0 46px;
  pointer-events: none;
  z-index: 10;
  --hud-cyan: #22d3ee;
  --hud-glow: 0 0 10px rgba(34, 211, 238, 0.65);
}
.wings::before,
.wings::after {
  content: '';
  position: absolute;
  top: 0;
  bottom: 0;
  width: 30%;
  pointer-events: none;
}
.wings::before {
  left: 0;
  background: linear-gradient(90deg, rgba(3, 7, 15, 0.28), transparent);
}
.wings::after {
  right: 0;
  background: linear-gradient(270deg, rgba(3, 7, 15, 0.28), transparent);
}

.streams {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  overflow: visible;
}
.stream {
  fill: none;
  stroke-width: 1;
}
.stream-dash {
  fill: none;
  stroke-width: 1.2;
  stroke-dasharray: 3 14;
  animation: dash-flow linear infinite;
}
.stream-dash.l {
  stroke: rgba(34, 211, 238, 0.4);
}
.stream-dash.r {
  stroke: rgba(129, 140, 248, 0.4);
}
.spark.l {
  fill: #cffafe;
  filter: drop-shadow(0 0 4px #22d3ee);
}
.spark.r {
  fill: #e0e7ff;
  filter: drop-shadow(0 0 4px #818cf8);
}

.wing {
  position: absolute;
  top: 0;
  bottom: 0;
  z-index: 1;
  width: clamp(280px, 22vw, 370px);
  display: flex;
  flex-direction: column;
  gap: 10px;
  overflow-y: auto;
  overflow-x: hidden;
  pointer-events: auto;
  scrollbar-width: none;
  text-shadow: 0 0 10px rgba(0, 0, 0, 0.75);
}
.wing::-webkit-scrollbar {
  display: none;
}
.wing.left {
  left: 20px;
  justify-content: flex-start;
}
.wing.right {
  right: 20px;
}
.wing > *,
.telemetry-hero,
.msg-board,
.telemetry-crumbs,
.token {
  flex: none;
  opacity: 0;
  animation: holo-in 0.7s cubic-bezier(0.16, 1, 0.3, 1) forwards calc(var(--i, 0) * 100ms + 120ms);
}
.telemetry-hud {
  display: flex;
  flex-direction: column;
  gap: 10px;
  opacity: 1 !important;
  animation: none !important;
}

.hud-head {
  position: relative;
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 2px 0 8px;
}
.hud-title {
  font-size: 14px;
  font-weight: 600;
  letter-spacing: 3px;
  color: #e0f7ff;
}
.hud-title em,
.hud-label em,
.ro-label em {
  font-style: normal;
  font-family: var(--tech-mono);
  font-size: 9px;
  letter-spacing: 2px;
  color: rgba(34, 211, 238, 0.6);
  margin-left: 6px;
}
.presets {
  display: flex;
  gap: 2px;
}
.presets button {
  font-family: var(--tech-mono);
  font-size: 10px;
  padding: 1px 6px;
  border: none;
  background: transparent;
  color: var(--tech-text-3);
  cursor: pointer;
  transition: color 0.2s, text-shadow 0.2s;
}
.presets button::before {
  content: '[';
  opacity: 0;
}
.presets button::after {
  content: ']';
  opacity: 0;
}
.presets button.on {
  color: var(--hud-cyan);
  text-shadow: var(--hud-glow);
}
.presets button.on::before,
.presets button.on::after {
  opacity: 1;
}
.stamp {
  font-size: 10px;
  letter-spacing: 1px;
  color: rgba(34, 211, 238, 0.6);
}

.hud-label {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  color: var(--tech-text-2);
  margin-bottom: 6px;
}
.hud-label i {
  width: 3px;
  height: 11px;
  background: var(--hud-cyan);
  box-shadow: var(--hud-glow);
}
.hud-label em {
  margin-left: 0;
}
.hud-label.soft::after,
.hud-label::after {
  content: '';
  flex: 1;
  height: 1px;
  background: linear-gradient(90deg, rgba(34, 211, 238, 0.22), transparent 85%);
}
.obs-warn {
  font-size: 11px;
  font-family: var(--tech-mono);
  color: var(--tech-warning);
  text-shadow: 0 0 8px rgba(251, 191, 36, 0.6);
  animation:
    holo-in 0.7s forwards 0.2s,
    blink 1.6s steps(2) infinite 1s;
}

.g-dash {
  fill: none;
  stroke: rgba(34, 211, 238, 0.35);
  stroke-width: 1;
  stroke-dasharray: 1.5 5;
}
.spin {
  transform-origin: center;
  transform-box: view-box;
  animation: spin 24s linear infinite;
}

/* 左翼遥测 HUD */
.telemetry-hero {
  display: flex;
  align-items: stretch;
  gap: 6px;
  padding: 8px 4px 10px 0;
  background: radial-gradient(ellipse 90% 80% at 18% 40%, rgba(34, 211, 238, 0.1), transparent 62%);
}
.telemetry-hero.live {
  background: radial-gradient(ellipse 95% 85% at 20% 38%, rgba(34, 211, 238, 0.16), transparent 65%);
}
.hero-gauge {
  flex: none;
  width: 108px;
  margin-top: -4px;
}
.hero-gauge-svg {
  width: 100%;
  height: auto;
  overflow: visible;
}
.hero-track {
  fill: none;
  stroke: rgba(34, 211, 238, 0.12);
  stroke-width: 6;
  stroke-linecap: round;
}
.hero-ring {
  fill: none;
  stroke: rgba(34, 211, 238, 0.18);
  stroke-width: 1;
  stroke-dasharray: 2 6;
  transform-origin: 58px 54px;
  transform-box: view-box;
}
.spin-slow {
  animation: spin 32s linear infinite;
}
.hero-ring-inner {
  fill: none;
  stroke: rgba(99, 102, 241, 0.22);
  stroke-width: 1;
  stroke-dasharray: 1 5;
  transform-origin: 58px 54px;
  transform-box: view-box;
  animation: spin 48s linear infinite reverse;
}
.hero-body {
  flex: 1;
  min-width: 0;
  padding-top: 2px;
}
.hero-live {
  margin: 0 0 4px;
  font-family: var(--tech-mono);
  font-size: 9px;
  font-weight: 600;
  letter-spacing: 3px;
  color: #67e8f9;
  text-shadow: 0 0 10px rgba(34, 211, 238, 0.75);
  animation: live-breathe 2.4s ease-in-out infinite;
}
.hero-live.idle {
  color: var(--tech-text-3);
  text-shadow: none;
  animation: none;
}
.hero-val {
  font-family: var(--tech-mono);
  font-size: 34px;
  font-weight: 700;
  line-height: 1.1;
  color: #ecfeff;
  text-shadow: 0 0 16px rgba(34, 211, 238, 0.85);
  transform: skewX(-4deg);
  transform-origin: left center;
}
.hero-sub {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-top: 8px;
  font-size: 10px;
  color: var(--tech-text-3);
}
.hs-block {
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.hs-block em {
  font-style: normal;
  font-family: var(--tech-mono);
  font-size: 8px;
  letter-spacing: 1.5px;
  color: rgba(34, 211, 238, 0.55);
}
.hs-block b {
  font-size: 16px;
  font-weight: 700;
  color: #cffafe;
  text-shadow: 0 0 8px rgba(34, 211, 238, 0.5);
}
.hs-hint {
  font-size: 9px;
  color: var(--tech-text-3);
  letter-spacing: 1px;
}

.msg-board {
  position: relative;
  padding: 6px 4px 8px 0;
  background: radial-gradient(ellipse 100% 90% at 0% 20%, rgba(34, 211, 238, 0.08), transparent 55%);
}
.msg-total {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 10px;
  margin: 2px 0 12px;
}
.msg-total-val {
  font-family: var(--tech-mono);
  font-size: 30px;
  font-weight: 700;
  line-height: 1;
  color: #ecfeff;
  text-shadow: 0 0 14px rgba(34, 211, 238, 0.8);
  transform: skewX(-5deg);
  transform-origin: left center;
}
.msg-total-cap {
  font-size: 10px;
  letter-spacing: 1px;
  color: var(--tech-text-3);
  text-align: right;
}
.msg-rails {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.msg-rail {
  position: relative;
  padding: 6px 0 4px 10px;
}
.msg-rail::before {
  content: '';
  position: absolute;
  left: 0;
  top: 2px;
  bottom: 2px;
  width: 2px;
}
.msg-rail.oa::before {
  background: linear-gradient(180deg, #22d3ee, transparent);
  box-shadow: 0 0 8px rgba(34, 211, 238, 0.5);
}
.msg-rail.wecom::before {
  background: linear-gradient(180deg, #818cf8, transparent);
  box-shadow: 0 0 8px rgba(129, 140, 248, 0.5);
}
.msg-rail.oa {
  transform: skewX(-1.5deg);
}
.msg-rail.wecom {
  margin-left: 14px;
  transform: skewX(1deg);
}
.rail-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 5px;
}
.rail-tag {
  font-size: 12px;
  letter-spacing: 2px;
  color: #e0f7ff;
}
.rail-val {
  font-size: 18px;
  font-weight: 700;
  color: #ecfeff;
  text-shadow: 0 0 10px rgba(34, 211, 238, 0.55);
}
.msg-rail.wecom .rail-val {
  text-shadow: 0 0 10px rgba(129, 140, 248, 0.55);
}
.rail-track {
  position: relative;
  height: 7px;
  overflow: hidden;
  clip-path: polygon(0 0, 100% 0, calc(100% - 6px) 100%, 0 100%);
  background: rgba(148, 163, 184, 0.12);
}
.rail-fill {
  display: block;
  height: 100%;
  max-width: 100%;
  transform-origin: left center;
  animation: rail-grow 0.9s cubic-bezier(0.16, 1, 0.3, 1) both;
}
.msg-rail.oa .rail-fill {
  background: linear-gradient(90deg, rgba(34, 211, 238, 0.95), rgba(34, 211, 238, 0.35));
  box-shadow: 0 0 10px rgba(34, 211, 238, 0.45);
}
.msg-rail.wecom .rail-fill {
  background: linear-gradient(90deg, rgba(129, 140, 248, 0.95), rgba(129, 140, 248, 0.35));
  box-shadow: 0 0 10px rgba(129, 140, 248, 0.45);
}
.rail-pct {
  margin-top: 3px;
  font-size: 10px;
  letter-spacing: 1px;
  color: var(--tech-text-3);
  text-align: right;
}
.msg-other {
  margin: 10px 0 0;
  font-size: 10px;
  letter-spacing: 1px;
  color: rgba(251, 191, 36, 0.85);
}

.telemetry-crumbs {
  display: flex;
  flex-wrap: wrap;
  gap: 8px 14px;
  padding: 4px 2px 0;
}
.crumb {
  display: flex;
  align-items: baseline;
  gap: 6px;
  min-width: 42%;
  padding: 2px 0 4px;
  transform: translateY(calc(var(--k, 0) * 2px));
}
.crumb:nth-child(even) {
  margin-left: auto;
  transform: translateY(calc(var(--k, 0) * -1px)) skewX(-2deg);
}
.crumb-em {
  font-family: var(--tech-mono);
  font-size: 8px;
  letter-spacing: 1.5px;
  color: rgba(34, 211, 238, 0.5);
}
.crumb-label {
  flex: 1;
  font-size: 11px;
  color: var(--tech-text-3);
}
.crumb-val {
  font-size: 15px;
  font-weight: 700;
  color: #ecfeff;
  text-shadow: 0 0 8px rgba(34, 211, 238, 0.55);
}

.token-compact {
  margin-top: 2px;
  padding-top: 0;
}
.upstream-hud {
  margin-top: 10px;
  padding-top: 8px;
  border-top: 1px solid rgba(34, 211, 238, 0.12);
}
.up-grid {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 8px 12px;
  margin-top: 6px;
}
.up-cell {
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.up-cell em {
  font-style: normal;
  font-family: var(--tech-mono);
  font-size: 8px;
  letter-spacing: 1.5px;
  color: rgba(34, 211, 238, 0.5);
}
.up-cell b {
  font-size: 15px;
  color: #ecfeff;
}
.up-cell b small {
  margin-left: 2px;
  font-size: 10px;
  font-weight: 500;
  color: var(--tech-text-3);
}
.up-cell.bad b {
  color: #fca5a5;
}
.up-list {
  margin-top: 8px;
}
.up-list-cap {
  font-size: 10px;
  color: var(--tech-text-3);
  margin-bottom: 4px;
}
.up-row {
  display: flex;
  justify-content: space-between;
  gap: 8px;
  font-size: 10px;
  padding: 2px 0;
  color: rgba(236, 254, 255, 0.85);
}
.up-path {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  max-width: 70%;
}
.up-row .bad {
  color: #fca5a5;
}
.ro-label {
  font-size: 11px;
  color: var(--tech-text-3);
}
.ro-label em {
  display: block;
  margin: 0 0 1px;
}
.ro-val {
  display: flex;
  align-items: center;
  gap: 6px;
  font-family: var(--tech-mono);
  font-size: 26px;
  font-weight: 700;
  line-height: 1.25;
  color: #ecfeff;
  text-shadow: 0 0 12px rgba(34, 211, 238, 0.75);
}
.ro-val.small {
  font-size: 17px;
  line-height: 1.7;
}
.ro-sub {
  font-size: 10px;
  color: var(--tech-text-3);
}
/* Token 能量条 */
.token-val {
  font-family: var(--tech-mono);
  font-size: 24px;
  font-weight: 700;
  color: #ecfeff;
  text-shadow: 0 0 12px rgba(34, 211, 238, 0.75);
}
.token-val.muted {
  font-size: 14px;
  color: var(--tech-text-3);
  text-shadow: none;
}
.energy {
  display: flex;
  gap: 2px;
  margin: 6px 0;
}
.energy i {
  flex: 1;
  height: 10px;
  transform: skewX(-20deg);
  animation: seg-on 0.3s ease-out backwards calc(var(--d) + 700ms);
}
.energy i.in,
.token-legend b.in {
  background: rgba(34, 211, 238, 0.45);
  box-shadow: 0 0 8px rgba(34, 211, 238, 0.35);
}
.energy i.out,
.token-legend b.out {
  background: rgba(129, 140, 248, 0.4);
  box-shadow: 0 0 8px rgba(129, 140, 248, 0.35);
}
.token-legend {
  display: flex;
  justify-content: space-between;
  font-size: 10px;
  color: var(--tech-text-3);
}
.token-legend b {
  display: inline-block;
  width: 6px;
  height: 6px;
  margin-right: 5px;
  transform: skewX(-20deg);
}

/* 趋势区：弱化边框，融入背景 */
.bracket {
  position: relative;
  padding: 4px 0 2px;
  overflow: hidden;
  background: radial-gradient(ellipse 80% 70% at 50% 40%, rgba(34, 211, 238, 0.06), transparent 70%);
}
.scanline {
  position: absolute;
  left: 0;
  right: 0;
  top: 0;
  height: 2px;
  background: linear-gradient(90deg, transparent, rgba(34, 211, 238, 0.7), transparent);
  box-shadow: 0 0 10px rgba(34, 211, 238, 0.6);
  animation: scan 4.5s ease-in-out infinite;
  pointer-events: none;
}

/* 状态同心弧 */
.rings {
  display: flex;
  align-items: center;
  gap: 10px;
}
.rings-svg {
  flex: none;
  width: 150px;
  height: 150px;
  overflow: visible;
}
.ring-track {
  fill: none;
  stroke: rgba(34, 211, 238, 0.07);
  stroke-width: 6;
}
.ring-arc {
  fill: none;
  stroke-width: 6;
  stroke-opacity: 0.62;
  stroke-linecap: round;
  stroke-dasharray: 1;
  filter: drop-shadow(0 0 4px currentColor);
  cursor: pointer;
  animation: arc-draw 1.1s cubic-bezier(0.16, 1, 0.3, 1) backwards calc(var(--d) + 400ms);
  transition: stroke-width 0.2s;
}
.ring-arc:hover {
  stroke-width: 8;
  stroke-opacity: 0.95;
}
.rings-total {
  fill: #ecfeff;
  font-family: var(--tech-mono);
  font-size: 18px;
  font-weight: 700;
  text-anchor: middle;
  filter: drop-shadow(0 0 6px #22d3ee);
}
.rings-cap {
  fill: rgba(34, 211, 238, 0.7);
  font-family: var(--tech-mono);
  font-size: 7px;
  letter-spacing: 2px;
  text-anchor: middle;
}
.ring-legend {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.ring-legend button {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 2px 0;
  border: none;
  background: none;
  color: var(--tech-text-2);
  font: inherit;
  font-size: 11px;
  cursor: pointer;
  text-align: left;
}
.ring-legend button:hover {
  color: #ecfeff;
}
.ring-legend b {
  flex: none;
  width: 6px;
  height: 6px;
  border-radius: 50%;
}
.rl-label {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.rl-val {
  color: #ecfeff;
}
.rl-pct {
  width: 32px;
  text-align: right;
  color: var(--tech-text-3);
}

/* Token 排行 */
.term-line {
  display: flex;
  align-items: center;
  gap: 6px;
  width: 100%;
  padding: 3px 0;
  font-family: var(--tech-mono);
  font-size: 11px;
  text-align: left;
}
.term-line.idle {
  color: var(--tech-text-3);
}
.leader-row {
  padding: 4px 0 6px;
  clip-path: inset(0 100% 0 0);
  animation: type-in 0.7s steps(28) forwards calc(var(--r, 0) * 260ms + 700ms);
}
.leader-main {
  display: flex;
  align-items: center;
  gap: 6px;
  width: 100%;
  font-family: var(--tech-mono);
  font-size: 11px;
  color: rgba(34, 211, 238, 0.85);
  text-shadow: 0 0 8px rgba(34, 211, 238, 0.35);
}
.token-board .t-prompt {
  color: rgba(34, 211, 238, 0.75);
}
.token-board .t-rank {
  color: var(--tech-text-3);
}
.token-board .t-rank.top {
  color: rgba(165, 243, 252, 0.95);
}
.token-board .t-name {
  flex: 0 1 auto;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-weight: 600;
  color: #ecfeff;
  text-shadow: 0 0 8px rgba(34, 211, 238, 0.45);
}
.token-board .t-meta {
  display: block;
  margin: 1px 0 0 1.6em;
  font-size: 9px;
  letter-spacing: 0.4px;
  color: var(--tech-text-3);
  text-shadow: none;
}
.token-board .t-dots {
  flex: 1;
  min-width: 10px;
  height: 1px;
  background: repeating-linear-gradient(90deg, rgba(34, 211, 238, 0.35) 0 1px, transparent 1px 4px);
}
.token-board .t-count {
  flex: none;
  color: #67e8f9;
  font-weight: 700;
}
.token-board .t-io {
  display: block;
  margin: 2px 0 0 1.6em;
  font-size: 9px;
  letter-spacing: 0.5px;
  color: var(--tech-text-3);
  text-shadow: none;
}
.caret {
  display: inline-block;
  width: 7px;
  height: 12px;
  margin-left: 4px;
  vertical-align: middle;
  animation: blink 1s steps(2) infinite;
}
.caret.cyan {
  background: rgba(34, 211, 238, 0.55);
  box-shadow: 0 0 6px rgba(34, 211, 238, 0.5);
}

.hud-empty {
  padding: 30px 0;
  text-align: center;
  color: var(--tech-text-3);
  font-size: 13px;
  letter-spacing: 2px;
}
.hud-empty.small {
  padding: 12px 0;
}

@keyframes holo-in {
  0% {
    opacity: 0;
    filter: blur(6px) brightness(2);
    transform: scaleY(0.2);
  }
  50% {
    opacity: 0.6;
  }
  70% {
    opacity: 0.3;
  }
  100% {
    opacity: 1;
    filter: none;
    transform: none;
  }
}
@keyframes dash-flow {
  to {
    stroke-dashoffset: -34;
  }
}
@keyframes spin {
  to {
    transform: rotate(360deg);
  }
}
@keyframes seg-on {
  from {
    opacity: 0;
    filter: brightness(3);
  }
}
@keyframes scan {
  0%,
  100% {
    top: 0;
    opacity: 0;
  }
  10%,
  90% {
    opacity: 1;
  }
  50% {
    top: calc(100% - 2px);
  }
}
@keyframes arc-draw {
  from {
    stroke-dashoffset: 1;
  }
}
@keyframes type-in {
  to {
    clip-path: inset(0 0 0 0);
  }
}
@keyframes blink {
  50% {
    opacity: 0.25;
  }
}
@media (max-width: 1100px) {
  .wings {
    display: none;
  }
}
@keyframes rail-grow {
  from {
    transform: scaleX(0);
    opacity: 0.4;
  }
}
@keyframes live-breathe {
  0%,
  100% {
    opacity: 1;
  }
  50% {
    opacity: 0.55;
  }
}

@media (prefers-reduced-motion: reduce) {
  .wing > *,
  .telemetry-hero,
  .msg-board,
  .telemetry-crumbs,
  .token,
  .leader-row,
  .energy i,
  .ring-arc,
  .rail-fill {
    animation: none;
    opacity: 1;
    clip-path: none;
  }
  .spin,
  .spin-slow,
  .scanline,
  .stream-dash,
  .caret,
  .hero-live {
    animation: none;
  }
  .spark {
    display: none;
  }
}
</style>
