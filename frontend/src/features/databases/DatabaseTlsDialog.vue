<script setup lang="ts">
import { computed, ref } from 'vue';
import { engines, type DatabaseTlsPreview } from './api';

const props = defineProps<{ certificate: DatabaseTlsPreview }>();
const emit = defineEmits<{ decide: [trust: boolean] }>();
const replacing = computed(() => props.certificate.previous_fingerprint !== null);
const acknowledged = ref(false);
const canTrust = computed(() => !replacing.value || acknowledged.value);
function cancel() {
  emit('decide', false);
}
function utc(value: string) {
  return new Date(value).toISOString().slice(0, 19).replace('T', ' ');
}
</script>

<template>
  <el-dialog :model-value="true" :title="replacing ? '替换数据库证书' : '信任数据库证书'" width="640px"
    align-center :close-on-click-modal="false" :before-close="cancel">
    <div class="certificate">
      <p v-if="replacing" role="alert" class="warning">
        <strong>数据库证书已变更。</strong>如果管理员未更换证书，请取消并核查连接目标。
      </p>
      <p>SSH 主机已验证，但仍需通过可信渠道核实数据库证书指纹。指纹不一致时请取消。</p>
      <dl class="target">
        <dt>SSH 主机</dt><dd>{{ certificate.ssh_host }}:{{ certificate.ssh_port }}</dd>
        <dt>{{ engines[certificate.engine] }} 容器</dt><dd>{{ certificate.container }}:{{ certificate.port }}</dd>
        <dt>Docker 网络</dt><dd>{{ certificate.network ?? '自动判定' }}</dd>
        <dt>证书名称</dt><dd>{{ certificate.server_name }}</dd>
        <dt>有效期 (UTC)</dt>
        <dd>
          <time :datetime="certificate.valid_from">{{ utc(certificate.valid_from) }}</time> 至
          <time :datetime="certificate.valid_until">{{ utc(certificate.valid_until) }}</time>
        </dd>
      </dl>
      <dl class="fingerprints">
        <template v-if="replacing">
          <dt>原指纹 (SHA-256)</dt><dd><code>{{ certificate.previous_fingerprint }}</code></dd>
        </template>
        <dt>{{ replacing ? '新指纹' : '证书指纹' }} (SHA-256)</dt><dd><code>{{ certificate.fingerprint }}</code></dd>
      </dl>
      <label v-if="replacing" class="acknowledge">
        <input v-model="acknowledged" type="checkbox" />我已核实新指纹，确认替换原证书
      </label>
    </div>
    <template #footer>
      <el-button @click="cancel">取消</el-button>
      <el-button type="primary" :disabled="!canTrust" @click="canTrust && emit('decide', true)">
        {{ replacing ? '替换并重试' : '信任并重试' }}
      </el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.certificate { display:grid; grid-template-columns:minmax(0,1fr); gap:14px; color:var(--ink); font-size:.875rem; line-height:1.55; overflow-wrap:anywhere }
.warning { color:var(--warning); border-left:3px solid currentColor; padding-left:10px }
.target { display:grid; grid-template-columns:auto minmax(0,1fr); gap:6px 16px; font-variant-numeric:tabular-nums }
dt { color:var(--muted) }
.fingerprints { background:var(--soft); border-radius:var(--control-radius); padding:12px }
.fingerprints dt:not(:first-child) { margin-top:10px; padding-top:10px; border-top:1px solid var(--line) }
code { display:block; font-family:ui-monospace, 'SF Mono', Menlo, Consolas, monospace; user-select:all; direction:ltr }
.acknowledge { display:flex; align-items:center; gap:10px; min-height:44px; cursor:pointer }
.acknowledge input { flex:none; width:18px; height:18px; accent-color:var(--accent) }
@media (max-width:640px) {
  .target { grid-template-columns:minmax(0,1fr); gap:0 }
  .target dt:not(:first-child) { margin-top:6px }
  code { max-width:32ch }
}
</style>
