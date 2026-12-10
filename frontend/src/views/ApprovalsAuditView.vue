<script setup lang="ts">
import { onMounted, ref } from 'vue';
import { ElMessage } from 'element-plus';
import { api } from '../api/client';
import type { AuditLogRead, TicketSummaryRead } from '../types/domain';

const tickets = ref<TicketSummaryRead[]>([]);
const auditLogs = ref<AuditLogRead[]>([]);

async function loadData() {
  const [t, a] = await Promise.all([api.listApprovals(), api.listAuditLogs()]);
  tickets.value = t;
  auditLogs.value = a;
}

async function approve(ticketId: string) {
  try {
    await api.approveTicket(ticketId);
    ElMessage.success('审批通过并已触发受控执行');
    await loadData();
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '审批失败');
  }
}

onMounted(loadData);
</script>

<template>
  <div class="space-y-6">
    <header class="flex items-center justify-between">
      <div>
        <h1 class="text-xl font-semibold text-white">高危审批队列与不可篡改安全审计</h1>
        <p class="text-sm text-slate-400">所有 L2 变更动作均锁定 SHA-256 摘要与基线指纹，执行结果全量脱敏留痕</p>
      </div>
      <el-button size="small" @click="loadData">刷新</el-button>
    </header>

    <section class="rounded-xl border border-slate-800 bg-slate-900/70 p-4 space-y-3">
      <div class="text-sm font-medium text-amber-300">L2 高风险审批工单 ({{ tickets.length }})</div>
      <el-table :data="tickets" border>
        <el-table-column prop="env" label="环境" width="80" />
        <el-table-column prop="action_type" label="动作类型" width="210" />
        <el-table-column prop="display_command" label="锁定执行动作" />
        <el-table-column prop="baseline_fingerprint" label="基线指纹" width="130" />
        <el-table-column prop="status" label="状态" width="110" />
        <el-table-column label="操作" width="130">
          <template #default="{ row }">
            <el-button v-if="row.status === 'PENDING'" size="small" type="success" @click="approve(row.id)">
              批准执行
            </el-button>
            <span v-else class="text-xs text-slate-400">{{ row.approver || '-' }}</span>
          </template>
        </el-table-column>
      </el-table>
    </section>

    <section class="rounded-xl border border-slate-800 bg-slate-900/70 p-4 space-y-3">
      <div class="text-sm font-medium text-slate-200">全局操作审计日志 ({{ auditLogs.length }})</div>
      <el-table :data="auditLogs" border>
        <el-table-column prop="risk_level" label="风险" width="75" />
        <el-table-column prop="action_type" label="动作" width="200" />
        <el-table-column prop="command_summary" label="命令摘要" />
        <el-table-column prop="approver" label="审批人" width="110" />
        <el-table-column label="结果" width="90">
          <template #default="{ row }">
            <el-tag :type="row.succeeded ? 'success' : 'danger'" size="small">
              {{ row.succeeded ? '成功' : '失败' }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="output" label="脱敏输出" />
      </el-table>
    </section>
  </div>
</template>
