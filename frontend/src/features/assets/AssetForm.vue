<script setup lang="ts">
import { onBeforeUnmount, ref } from 'vue';
import { ElMessage } from 'element-plus';

const props = defineProps<{
  title: string;
  summary: string;
  valid: boolean;
  save: () => Promise<void>;
}>();
const emit = defineEmits<{ saved: [] }>();
const saving = ref(false);
const confirming = ref(false);
const errorText = ref('');
let active = true;
onBeforeUnmount(() => { active = false; });

async function submit() {
  if (!props.valid || saving.value) return;
  saving.value = true;
  errorText.value = '';
  try {
    await props.save();
    if (active) {
      ElMessage.success('资产已保存');
      emit('saved');
    }
  } catch (error) {
    errorText.value = error instanceof Error ? error.message : '保存失败，请核对资产信息';
  } finally {
    saving.value = false;
    confirming.value = false;
  }
}
</script>

<template>
  <div class="panel-head"><h2>{{ title }}</h2></div>
  <el-form label-position="top" class="p-4" :disabled="saving" @submit.prevent="confirming = valid">
    <slot />
    <el-alert v-if="errorText" :title="errorText" type="error" class="mb-3" show-icon @close="errorText = ''" />
    <el-button native-type="submit" :disabled="!valid" type="primary" class="w-full">保存配置</el-button>
  </el-form>
  <el-dialog v-model="confirming" title="确认保存配置" width="min(440px, 94vw)" :show-close="!saving"
    :close-on-press-escape="!saving" :close-on-click-modal="false">
    <p class="break-all">{{ title }} · {{ summary }}</p>
    <template #footer>
      <el-button :disabled="saving" @click="confirming = false">取消</el-button>
      <el-button type="primary" :loading="saving" @click="submit">确认保存</el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.el-form :deep(.el-form-item) { margin-bottom: 14px; }
.el-form :deep(.el-form-item__label) { margin-bottom: 5px; font-size: 13px; }
</style>
