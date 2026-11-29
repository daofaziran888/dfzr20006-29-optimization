import { createRouter, createWebHistory } from 'vue-router'

import Overview from '@/views/Overview.vue'
import SupplyClaimView from '@/views/SupplyClaimView.vue'
import WorkbenchView from '@/views/WorkbenchView.vue'

const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/', name: 'overview', component: Overview },
    { path: '/supply_claim', name: 'supply-claim', component: SupplyClaimView },
    { path: '/:moduleKey', name: 'module', component: WorkbenchView, props: true },
  ],
})

export default router
