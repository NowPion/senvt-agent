<script setup lang="ts">
import AppIcon from '../../shared/AppIcon.vue';
import { useAppearance } from '../../shared/theme';

const choice = useAppearance();
const options = [
  { value: 'light', icon: 'sun', label: '浅色', title: '浅色模式' },
  { value: 'dark', icon: 'moon', label: '深色', title: '深色模式' },
  { value: 'system', icon: 'auto', label: '自动', title: '跟随系统' },
] as const;
</script>

<template>
  <div class="appearance" role="radiogroup" aria-label="切换主题">
    <label v-for="option in options" :key="option.value" :title="option.title">
      <input v-model="choice" type="radio" name="appearance" :value="option.value" :aria-label="option.title" />
      <span class="choice"><AppIcon :name="option.icon" /><span class="choice-label">{{ option.label }}</span></span>
    </label>
  </div>
</template>

<style scoped>
.appearance { display:grid; grid-template-columns:repeat(3, minmax(0, 1fr)); gap:2px; padding:3px; border-radius:14px; background:var(--fill) }
label { position:relative; min-width:0 }
input { position:absolute; inset:0; width:100%; height:100%; opacity:0; cursor:pointer }
.choice { display:flex; width:100%; min-height:36px; justify-content:center; align-items:center; gap:4px; border-radius:11px; color:var(--muted); font-size:.8125rem; font-weight:550; transition:background-color .16s, box-shadow .16s, color .16s }
.choice .app-icon { flex:none; font-size:1.05rem }
input:hover + .choice { color:var(--ink) }
input:checked + .choice { background:var(--segment-active); color:var(--ink); box-shadow:var(--pressed-shadow) }
input:focus-visible + .choice { outline:2px solid var(--accent); outline-offset:1px }
input:active + .choice { opacity:.7 }
@media (pointer:coarse), (max-width:1023px) { .choice { min-height:44px } }
@media (max-width:1023px) {
  .appearance { width:142px; flex:none }
  .choice-label { display:none }
  .choice .app-icon { font-size:1.2rem }
}
@media (min-width:768px) and (max-width:1023px) {
  .appearance { grid-template-columns:1fr; width:52px; align-self:center }
}
</style>
