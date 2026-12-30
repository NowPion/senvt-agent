<script setup lang="ts">
import { computed } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import ModelProfiles from '../features/models/ModelProfiles.vue';
import ModelCalls from '../features/models/ModelCalls.vue';

const route = useRoute();
const router = useRouter();
const calls = computed(() => route.query.tab === 'calls');
</script>

<template>
  <div class="models">
    <header class="page-head">
      <div>
        <h1>模型管理</h1>
        <p v-if="calls">每条记录对应一次模型调用。同一任务可能调用多次，可通过任务 ID 关联。</p>
        <p v-else>接入兼容 OpenAI 的服务。全局默认模型只对新任务生效，不影响进行中的任务。</p>
      </div>
      <div class="segmented" role="group" aria-label="模型管理视图">
        <button type="button" class="segmented-btn" :aria-pressed="!calls" :class="{ 'is-active': !calls }"
          @click="router.replace('/models')">模型配置</button>
        <button type="button" class="segmented-btn" :aria-pressed="calls" :class="{ 'is-active': calls }"
          @click="router.replace('/models?tab=calls')">调用记录</button>
      </div>
    </header>
    <ModelCalls v-if="calls" />
    <ModelProfiles v-else />
  </div>
</template>

<style scoped>
.models { overflow-wrap:anywhere }
</style>
