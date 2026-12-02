export const auditView = `
<section class="view audit" v-if="tab===9">
  <header class="view-head"><h2>操作审计</h2><p class="muted">关闸、出清、封存与结算留痕 · 操作者栏对账</p></header>
  <ul class="audit-feed">
    <li v-for="a in auditRows" :key="a.id" :class="{ unattributed: a.actor_missing }">
      <time>{{ a.created_at }}</time>
      <strong v-if="!a.actor_missing">{{ a.actor }}</strong>
      <strong class="actor-missing" v-else>缺操作者</strong>
      <span>{{ a.action }}</span>
      <code>{{ a.target }}</code>
    </li>
  </ul>
  <h3>审计操作者栏 × 结算正式行</h3>
  <p class="muted" v-if="settlementLinks">已审 {{ settlementLinks.audited_count }} · 未归属 {{ settlementLinks.unattributed_count }}</p>
  <table class="data-table stripe" v-if="settlementLinks">
    <thead><tr><th>结算单</th><th>机组</th><th>性质</th><th>操作者</th><th>对账</th></tr></thead>
    <tbody>
      <tr v-for="l in settlementLinks.items" :key="l.settlement_id" :class="{ unattributed: !l.audited }">
        <td>{{ l.settlement_id }}</td>
        <td>{{ l.unit_code }}</td>
        <td>{{ l.entry_kind }}</td>
        <td>
          <strong v-if="l.operator">{{ l.operator }}</strong>
          <strong class="actor-missing" v-else>缺操作者</strong>
        </td>
        <td><span class="pill" :class="l.audited ? 'ok' : 'warn'">{{ l.verdict }}</span></td>
      </tr>
    </tbody>
  </table>
</section>`;