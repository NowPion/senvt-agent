<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch, watchEffect } from 'vue';
import { useRoute } from 'vue-router';
import { useWorkbenchMode } from '../router/workbench';
import AppIcon from '../../shared/AppIcon.vue';
import brandLogo from '../../shared/assets/brand-logo.png';
import ThemePicker from './ThemePicker.vue';

const route = useRoute();
const mode = useWorkbenchMode(computed(() => route.query));
const current = computed(() => route.path === '/workbench' ? mode.value : route.name);
const sections = [
  { title: '工作区', links: [
    { name: 'overview', label: '值班工作台', short: '值班', to: '/' },
    { name: 'apps', label: '应用与发布', short: '应用', to: '/apps' },
    { name: 'incidents', label: '故障排查', short: '排查', to: '/workbench?mode=incidents' },
    { name: 'copilot', label: '运维助手', short: '助手', to: '/workbench?mode=copilot' },
  ] },
  { title: '常用工具', links: [
    { name: 'terminal', label: 'SSH 终端', short: '终端', to: '/terminal' },
    { name: 'logs', label: '实时日志', short: '日志', to: '/logs' },
    { name: 'monitor', label: '监控大盘', short: '监控', to: '/monitor' },
    { name: 'alerts', label: '告警中心', short: '告警', to: '/alerts' },
    { name: 'databases', label: '数据库管理', short: '数据库', to: '/databases' },
    { name: 'schedules', label: '定时任务', short: '定时', to: '/schedules' },
    { name: 'automation', label: 'AI 自动化', short: '自动化', to: '/automation' },
    { name: 'evaluation', label: 'Agent 评估', short: '评估', to: '/evaluation' },
    { name: 'models', label: '模型管理', short: '模型', to: '/models' },
    { name: 'inspections', label: '巡检中心', short: '巡检', to: '/inspections' },
    { name: 'hosts', label: '主机与容器', short: '主机', to: '/hosts' },
    { name: 'k8s', label: 'Kubernetes 总览', short: 'K8s', to: '/k8s' },
    { name: 'projects', label: 'Compose 与文件', short: '项目', to: '/projects' },
    { name: 'assets', label: '基础设施', short: '资产', to: '/assets' },
    { name: 'approvals', label: '审批与审计', short: '审批', to: '/approvals' },
    { name: 'system', label: '系统状态', short: '状态', to: '/system' },
  ] },
] as const;
const moreOpen = ref(false);
const moreButton = ref<HTMLButtonElement[]>([]);
const inMore = computed(() => sections[1].links.some(link => link.name === current.value));
watch(() => route.fullPath, () => { moreOpen.value = false; });
watchEffect(() => {
  const title = current.value === 'copilot' ? '运维助手' : route.meta.title;
  document.title = `${title ?? '运维控制台'} · senvt-agent`;
});
function closeMore() {
  if (!moreOpen.value) return;
  moreOpen.value = false;
  moreButton.value[0]?.focus();
}

const connection = ref<'checking' | 'online' | 'degraded' | 'offline'>('checking');
const connectionText = { checking: '检查中', online: '系统就绪', degraded: '未就绪', offline: '连接中断' };
let checking = false;
let timer: number;
async function checkConnection() {
  if (document.hidden || checking) return;
  checking = true;
  try {
    const res = await fetch('/readyz', { cache: 'no-store', signal: AbortSignal.timeout(4500) });
    connection.value = res.ok && (await res.json()).status === 'ready' ? 'online' : 'degraded';
  } catch {
    connection.value = 'offline';
  } finally {
    checking = false;
  }
}
onMounted(() => {
  void checkConnection();
  timer = window.setInterval(checkConnection, 30_000);
  document.addEventListener('visibilitychange', checkConnection);
});
onUnmounted(() => {
  clearInterval(timer);
  document.removeEventListener('visibilitychange', checkConnection);
});
</script>

<template>
  <div class="workspace" @keydown.esc="closeMore">
    <a href="#main" class="skip" @focus="moreOpen = false">跳到主要内容</a>
    <aside class="sidebar">
      <RouterLink to="/" class="brand" aria-label="senvt-agent 首页" @focus="moreOpen = false">
        <img class="brand-logo" :src="brandLogo" alt="" aria-hidden="true" width="36" height="36" />
        <span>senvt<span class="brand-detail">-agent</span></span>
      </RouterLink>
      <ThemePicker class="sidebar-theme" />
      <div v-if="moreOpen" class="backdrop" aria-hidden="true" @click="closeMore" />
      <div class="sidebar-scroll">
        <nav aria-label="主导航">
          <div v-for="(section, index) in sections" :key="section.title" :class="index ? 'secondary' : 'primary'">
            <button v-if="index" ref="moreButton" class="more" type="button" :class="{ selected: inMore || moreOpen }"
              :aria-expanded="moreOpen" aria-controls="more-pages" @click="moreOpen = !moreOpen">
              <AppIcon name="more" />更多
            </button>
            <div class="links" :id="index ? 'more-pages' : undefined" :class="{ open: moreOpen }">
              <div class="group-title">{{ section.title }}</div>
              <template v-for="item in section.links" :key="item.name">
                <div v-if="item.name === 'inspections'" class="group-title">资源与审计</div>
                <RouterLink :to="item.to" :aria-label="item.label" :aria-current-value="current === item.name ? 'page' : 'false'"
                  :class="{ selected: current === item.name }" @click="moreOpen = false">
                  <span class="symbol" :class="`symbol-${item.name}`"><AppIcon :name="item.name === 'evaluation' ? 'chart' : item.name" /></span>
                  <span class="full">{{ item.label }}</span><span class="short">{{ item.short }}</span>
                </RouterLink>
              </template>
            </div>
          </div>
        </nav>
        <RouterLink class="connection" :class="connection" to="/system" title="查看系统状态">
          <span role="status" aria-atomic="true">{{ connectionText[connection] }}</span>
        </RouterLink>
      </div>
    </aside>
    <main id="main" tabindex="0" @focusin="moreOpen = false">
      <div class="flow-root"><RouterView /></div>
    </main>
  </div>
</template>

<style scoped>
.workspace { display:grid; grid-template-columns:clamp(210px, 17vw, 254px) minmax(0, 1fr); grid-template-rows:minmax(0,1fr); height:100dvh }
.skip { position:fixed; left:16px; top:-100px; z-index:100; padding:10px 16px; border-radius:12px; background:var(--surface) }
.skip:focus { top:12px }
.sidebar { display:flex; flex-direction:column; min-height:0; border-right:1px solid var(--line); background:var(--sidebar) }
.sidebar-scroll { display:flex; flex-direction:column; flex:1; min-height:0; overflow:auto; overscroll-behavior-y:contain; padding-bottom:max(20px,env(safe-area-inset-bottom)) }
.brand, nav a, .connection, .more { display:flex; align-items:center; gap:12px }
.brand { flex:none; gap:10px; margin:32px 10px 6px; font-size:1.3rem; font-weight:730; letter-spacing:-.7px; min-height:44px }
.brand .brand-logo { width:36px; height:36px; box-shadow:0 3px 8px #007aff24; border-radius:10px; flex:none; display:block }
.brand-detail { font-weight:510 }
.group-title { margin:30px 14px 6px; color:var(--muted); font-size:.8125rem; font-weight:550 }
.links { display:grid; gap:4px }
nav a { min-height:48px; border-radius:14px; padding:6px 12px; font-size:.9375rem; font-weight:510; transition:background-color .18s, color .18s }
nav a:hover { background:var(--fill) }
nav a.selected { background:var(--selection); color:var(--accent); font-weight:650 }
.symbol { display:grid; place-items:center; flex:none; font-size:1.125rem; width:28px; height:28px; border-radius:8px; color:white; background:var(--blue) }
.symbol-apps, .symbol-databases, .symbol-evaluation { background:var(--indigo) }
.symbol-terminal { background:var(--code-bg) }
.symbol-logs, .symbol-hosts, .symbol-projects { background:var(--teal) }
.symbol-monitor { background:var(--green) }
.symbol-schedules, .symbol-approvals { background:var(--orange) }
.symbol-automation { background:var(--purple) }
.symbol-incidents { background:var(--red) }
.symbol-copilot { background:linear-gradient(130deg,var(--indigo),var(--purple)) }
.symbol-inspections { background:var(--success) }
.symbol-assets, .symbol-system { background:var(--slate) }
.symbol-alerts { background:var(--red) }
.sidebar-theme { flex:none; margin:8px 14px 6px max(14px,env(safe-area-inset-left)) }
.connection { gap:9px; margin-top:auto; padding:14px 14px 5px; color:var(--muted); font-size:.8125rem }
.connection::before { content:''; width:8px; height:8px; border-radius:50%; background:var(--muted); flex:none }
.online::before { background:var(--green); box-shadow:0 0 0 4px var(--success-soft) }
.degraded { color:var(--warning) }
.degraded::before { background:var(--orange) }
.offline { color:var(--danger) }
.offline::before { background:var(--red) }
.more, .short, .backdrop { display:none }
main {
  --top-inset:clamp(24px,2.4vw,40px);
  width:100%; min-width:0; min-height:0; max-width:1600px; margin:0 auto;
  padding:var(--top-inset) max(clamp(20px,3vw,48px),env(safe-area-inset-right)) 48px;
  overflow:auto; overscroll-behavior-y:contain;
}
main:focus-visible { outline-offset:-3px }
@media (min-width:1024px) and (min-height:600px) {
  main { padding-top:0; scroll-padding-top:calc(var(--top-inset) + 9rem) }
  main :deep(.page-head) {
    position:sticky; top:0; z-index:2; background:var(--canvas);
    padding-block:var(--top-inset) 16px; margin-bottom:8px;
  }
}
@media (min-width:1024px) {
  .brand, .sidebar-scroll { padding-inline:max(14px,env(safe-area-inset-left)) 14px }
  .brand { margin-top:15px }
  .group-title { margin-top:15px }
  .links { gap:2px }
  nav a { min-height:43px }
}
@media (min-width:1024px) and (max-height:860px) {
  .brand { margin-block:8px 0 }
  .group-title { margin-block:10px 2px }
  nav a { min-height:38px; padding-block:4px }
}
@media (max-width:1023px) {
  .workspace { grid-template-columns:calc(88px + env(safe-area-inset-left)) minmax(0,1fr) }
  .brand > span, .full, .group-title { display:none }
  .short { display:block }
  .sidebar-scroll { padding-inline:calc(8px + env(safe-area-inset-left)) 8px }
  .brand { margin:18px auto 10px; padding-left:env(safe-area-inset-left) }
  .sidebar-theme { margin:0 0 14px env(safe-area-inset-left) }
  nav a, .more { justify-content:center; flex-direction:column; gap:3px; font-size:.75rem; padding:7px 3px; color:var(--muted); border-radius:16px }
  .symbol { color:inherit; background:none; width:1em; height:1em; font-size:1.375rem }
  .secondary { margin-top:12px; padding-top:12px; border-top:1px solid var(--line) }
  .connection { flex-direction:column; font-size:.75rem; padding-inline:0; text-align:center }
}
@media (max-width:767px) {
  .workspace { grid-template-columns:minmax(0,1fr); grid-template-rows:auto minmax(0,1fr) }
  .sidebar { flex-direction:row; align-items:center; justify-content:space-between; overflow:visible; background:none; border:none; padding:calc(7px + env(safe-area-inset-top)) max(18px,env(safe-area-inset-right)) 0 max(18px,env(safe-area-inset-left)) }
  .sidebar-scroll { display:contents }
  .brand { margin:0; padding:0; font-size:1.0625rem; gap:8px }
  .brand > span { display:inline }
  .brand .brand-logo { width:29px; height:29px; border-radius:8px }
  .sidebar-theme { order:1; margin:0 }
  .connection { flex-direction:row; margin:0 14px 0 auto; padding:0; gap:7px }
  main { padding:14px max(16px,env(safe-area-inset-right)) var(--dock-space) max(16px,env(safe-area-inset-left)); scroll-padding-bottom:var(--dock-space) }
  nav, .secondary .links { border:1px solid var(--glass-edge); background:var(--glass); box-shadow:var(--floating-shadow); -webkit-backdrop-filter:blur(24px) saturate(155%); backdrop-filter:blur(24px) saturate(155%) }
  nav { position:fixed; z-index:35; inset:auto max(12px,env(safe-area-inset-right)) calc(10px + env(safe-area-inset-bottom)) max(12px,env(safe-area-inset-left)); max-width:460px; margin:auto; display:grid; grid-template-columns:repeat(5,minmax(0,1fr)); padding:5px; border-radius:38px }
  .primary, .primary .links { display:contents }
  .primary a, .more { display:flex; min-height:54px; width:100%; border-radius:30px; gap:2px; padding:4px 1px; font-weight:580; line-height:1.25 }
  .more .app-icon { font-size:1.375rem }
  .more.selected, nav a.selected { color:var(--accent); background:var(--selection) }
  .secondary { padding:0; border:0; margin:0 }
  .secondary .links { display:none; position:absolute; right:0; bottom:calc(100% + 10px); padding:8px; width:min(230px,100%); border-radius:24px; background:var(--surface); max-height:calc(100dvh - var(--dock-space) - env(safe-area-inset-top)); overflow:auto }
  .secondary .links.open { display:grid; width:min(380px,100%); grid-template-columns:repeat(2,minmax(0,1fr)) }
  .secondary a { flex-direction:row; gap:6px; justify-content:flex-start; font-size:.8125rem; padding:9px 6px; color:var(--ink); min-height:44px; min-width:0; overflow-wrap:anywhere }
  .secondary .short { display:none }
  .secondary .full { display:block }
  .backdrop { display:block; position:fixed; inset:0; z-index:34; background:rgb(10 16 26 / .16); touch-action:none }
}
@media (max-width:429px) {
  .brand-detail { display:none }
  .connection { margin-right:10px }
}
@media (max-width:364px) {
  .brand > span { display:none }
}
</style>
