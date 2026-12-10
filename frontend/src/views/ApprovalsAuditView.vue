<script setup lang="ts">
import { onMounted, ref } from 'vue';
import { ElMessage } from 'element-plus';
import { api } from '../api/client';
import type { AuditLogRead, TicketSummaryRead } from '../types/domain';

const statusFilter = ref<string>('PENDING');
const tickets = ref<TicketSummaryRead[]>([]);
const auditLogs = ref<AuditLogRead[]>([]);

const rejectDialogVisible = ref(false);
const rejectingTicketId = ref<string | null>(null);
const rejectGuidance = ref('');

async function loadData() {
  const filterArg = statusFilter.value === 'ALL' ? undefined : statusFilter.value;
  const [t, a] = await Promise.all([api.listApprovals(filterArg), api.listAuditLogs()]);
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

function openReject(ticketId: string) {
  rejectingTicketId.value = ticketId;
  rejectGuidance.value = '';
  rejectDialogVisible.value = true;
}

async function submitReject() {
  if (!rejectingTicketId.value || !rejectGuidance.value.trim()) return;
  try {
    await api.rejectTicket(rejectingTicketId.value, rejectGuidance.value.trim());
    rejectDialogVisible.value = false;
    ElMessage.info('已驳回并通知 Agent 重新规划');
    await loadData();
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '驳回失败');
  }
}

async function escalate(ticketId: string) {
  try {
    await api.escalateTicket(ticketId);
    ElMessage.warning('已升级转人工接管');
    await loadData();
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '转人工失败');
  }
}

onMounted(loadData);
</script>

<template>
  <div class="space-y-6">
    <header class="flex flex-wrap items-end justify-between gap-4">
      <div>
        <h1 class="text-[28px] font-bold tracking-[-0.025em] text-[#1c1c1e] leading-tight">
          高危审批与安全审计
        </h1>
        <p class="text-[14px] text-[#6e6e73] mt-1">
          所有 L2 变更均锁定 SHA-256 摘要与基线指纹，人工发布与审批执行全量留痕
        </p>
      </div>
      <el-button plain @click="loadData">刷新数据</el-button>
    </header>

    <section class="ios-card p-5 space-y-4">
      <div class="flex flex-wrap items-center justify-between gap-3">
        <div class="text-[15px] font-semibold text-[#1c1c1e]">L2 高风险审批工单 ({{ tickets.length }})</div>
        <el-radio-group
          v-model="statusFilter"
          data-testid="approval-status-filter"
          size="small"
          @change="loadData"
        >
          <el-radio-button value="PENDING">仅待审批</el-radio-button>
          <el-radio-button value="ALL">全部</el-radio-button>
          <el-radio-button value="APPROVED">已批准</el-radio-button>
          <el-radio-button value="REJECTED">已驳回</el-radio-button>
          <el-radio-button value="ESCALATED">已转人工</el-radio-button>
          <el-radio-button value="EXPIRED">已过期</el-radio-button>
        </el-radio-group>
      </div>

      <el-table :data="tickets" class="w-full">
        <el-table-column prop="env" label="环境" width="80" />
        <el-table-column prop="action_type" label="动作类型" width="200" />
        <el-table-column prop="display_command" label="锁定执行动作" />
        <el-table-column prop="baseline_fingerprint" label="基线指纹" width="120" />
        <el-table-column prop="status" label="状态" width="110" />
        <el-table-column label="操作" width="240">
          <template #default="{ row }">
            <div v-if="row.status === 'PENDING'" class="flex gap-1.5">
              <el-button size="small" type="success" @click="approve(row.id)">批准</el-button>
              <el-button size="small" type="warning" @click="openReject(row.id)">驳回</el-button>
              <el-button size="small" type="danger" plain @click="escalate(row.id)">转人工</el-button>
            </div>
            <span v-else class="text-[12px] text-[#6e6e73]">{{ row.approver || '-' }}</span>
          </template>
        </el-table-column>
      </el-table>
    </section>

    <section class="ios-card p-5 space-y-4">
      <div class="text-[15px] font-semibold text-[#1c1c1e]">全局操作审计日志 ({{ auditLogs.length }})</div>
      <el-table :data="auditLogs" class="w-full">
        <el-table-column prop="risk_level" label="风险" width="75" />
        <el-table-column prop="action_type" label="动作" width="200" />
        <el-table-column prop="command_summary" label="命令摘要" />
        <el-table-column prop="actor" label="执行/发起人" width="140" />
        <el-table-column label="审批人" width="120">
          <template #default="{ row }">{{ row.approver || '-' }}</template>
        </el-table-column>
        <el-table-column label="结果" width="90">
          <template #default="{ row }">
            <span
              class="px-2 py-0.5 rounded-full text-[11px] font-semibold"
              :class="row.succeeded ? 'bg-[#34c759]/14 text-[#1f8b3c]' : 'bg-[#ff3b30]/14 text-[#c81e15]'"
            >
              {{ row.succeeded ? '成功' : '失败' }}
            </span>
          </template>
        </el-table-column>
        <el-table-column prop="output" label="脱敏输出" />
      </el-table>
    </section>

    <el-dialog v-model="rejectDialogVisible" title="驳回预案并给出修改意见" width="460px">
      <el-input v-model="rejectGuidance" type="textarea" :rows="3" placeholder="请输入给修复规划 Agent 的修改意见" />
      <template #footer>
        <el-button @click="rejectDialogVisible = false">取消</el-button>
        <el-button type="warning" @click="submitReject">确认驳回</el-button>
      </template>
    </el-dialog>
  </div>
</template>
