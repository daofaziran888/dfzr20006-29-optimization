<template>
  <div class="app-shell">
    <aside class="app-side">
      <h1 class="app-title">矿山安全监察管理平台</h1>
      <nav class="nav-list">
        <RouterLink v-for="item in navItems" :key="item.path" :to="item.path" class="nav-item">
          {{ item.label }}
        </RouterLink>
      </nav>
    </aside>
    <main class="app-main">
      <header class="app-head">
        <span class="head-desc">安监员、矿长和技术专家组共同管理矿山登记、井下巡检与隐患整改，确保每一座矿山从开工到闭坑全程合规运行。</span>
        <span class="head-user">当前值班：应用开发组</span>
      </header>
      <RouterView />
    </main>
  </div>
</template>

<script setup lang="ts">
const navItems = [{ label: "运营概览", path: "/" }, { label: "矿山登记", path: "/mine_register" }, { label: "证照管理", path: "/license_mgr" }, { label: "井巷设计", path: "/shaft_plan" }, { label: "通风系统", path: "/ventilation" }, { label: "瓦斯监测", path: "/gas_monitor" }, { label: "巡检计划", path: "/inspect_plan" }, { label: "巡检记录", path: "/inspect_log" }, { label: "隐患整改", path: "/hazard_rectify" }, { label: "整改验收", path: "/rectify_verify" }, { label: "应急预案", path: "/emergency_plan" }, { label: "演练记录", path: "/drill_record" }, { label: "设备检测", path: "/equip_inspect" }, { label: "班前会管理", path: "/foreman_shift" }, { label: "事故上报", path: "/accident_log" }, { label: "安全培训", path: "/training_safe" }, { label: "环境影响", path: "/env_impact" }, { label: "闭坑审查", path: "/closure_audit" }, { label: "物资供应", path: "/supply_chain" }, { label: "设备申领", path: "/supply_claim" }]
</script>
