import { createRouter, createWebHistory } from 'vue-router';
import HostDashboardView from '../views/HostDashboardView.vue';
import IncidentWorkbenchView from '../views/IncidentWorkbenchView.vue';
import AppsDeployView from '../views/AppsDeployView.vue';
import AssetsView from '../views/AssetsView.vue';
import ApprovalsAuditView from '../views/ApprovalsAuditView.vue';

export const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/', redirect: '/hosts' },
    { path: '/hosts', name: 'hosts', component: HostDashboardView },
    { path: '/workbench', name: 'workbench', component: IncidentWorkbenchView },
    { path: '/apps', name: 'apps', component: AppsDeployView },
    { path: '/assets', name: 'assets', component: AssetsView },
    { path: '/approvals', name: 'approvals', component: ApprovalsAuditView },
  ],
});
