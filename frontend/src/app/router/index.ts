import { createRouter, createWebHistory, type RouteRecordRaw } from 'vue-router';

export const routes: RouteRecordRaw[] = [
  { path: '/', name: 'overview', component: () => import('../../pages/OverviewPage.vue'), meta: { title: '值班工作台' } },
  { path: '/apps', name: 'apps', component: () => import('../../pages/AppsDeployPage.vue'), meta: { title: '应用与发布' } },
  { path: '/workbench', name: 'workbench', component: () => import('../../pages/IncidentWorkbenchPage.vue'), meta: { title: '故障排查' } },
  { path: '/hosts', name: 'hosts', component: () => import('../../pages/HostDashboardPage.vue'), meta: { title: '主机与容器' } },
  { path: '/assets', name: 'assets', component: () => import('../../pages/AssetsPage.vue'), meta: { title: '基础设施' } },
  { path: '/approvals', name: 'approvals', component: () => import('../../pages/ApprovalsAuditPage.vue'), meta: { title: '审批与审计' } },
  { path: '/:unknown(.*)*', redirect: '/' },
];

export const router = createRouter({
  history: createWebHistory(), routes,
  scrollBehavior(to, from, saved) {
    if (saved) return saved;
    if (to.path !== from.path) return { top: 0 };
  },
});
