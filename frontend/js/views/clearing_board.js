export const clearingBoardView = `
<section class="view clearing-board" v-if="tab===0">
  <header class="view-head"><h2>出清看板</h2><p class="muted">边际电价、叠供阶梯与演算痕迹</p></header>
  <div class="toolbar">
    <select v-model.number="selectedPeriod" @change="loadPeriodBoard">
      <option v-for="p in periods" :key="p.id" :value="p.id">{{ p.trade_date }} {{ p.period_code }}</option>
    </select>
    <button class="btn accent" v-if="canDispatch" @click="doCloseGate">关申报闸</button>
    <button class="btn" v-if="canDispatch" @click="doAcquireLock" :disabled="runMutex && runMutex.held_by_me">{{ runMutex && runMutex.held_by_me ? '已持出清锁' : '抢占出清锁' }}</button>
    <button class="btn" v-if="canDispatch" @click="doFormalRun">正式出清</button>
    <button class="btn ghost" v-if="canDispatch" @click="doTrialRun">试算出清</button>
    <button class="btn" v-if="canDispatch" @click="doSealLatest">封存最近快照</button>
  </div>
  <div class="run-mutex-strip" v-if="runMutex" :class="{ held: runMutex.held_by_me }">
    <span class="mutex-key">跑次持锁互斥</span>
    <span class="pill" :class="runMutex.held_by_me ? 'formal' : 'draft'">{{ runMutex.held_by_me ? '本会话持锁' : '他会话持锁' }}</span>
    <span class="muted" v-if="runMutex.holder">持锁会话 {{ runMutex.holder_session }}</span>
  </div>
  <p class="run-attempt" v-if="lastRunAttempt" :class="lastRunAttempt.status">
    <template v-if="lastRunAttempt.status === 'granted'">本会话正式跑次已落库 #{{ lastRunAttempt.run_id }}</template>
    <template v-else-if="lastRunAttempt.status === 'contended'">持锁争用：本会话未持锁，正式跑次禁写（败方）</template>
  </p>
  <p class="run-attempt none" v-else>本会话尚无正式跑次记录</p>
  <div class="kpi-grid" v-if="board">
    <motion-card v-for="k in boardKpis" :key="k.label" :label="k.label" :value="k.value"/>
  </div>
  <svg class="merit-svg" viewBox="0 0 480 200" v-if="meritPolyline">
    <polyline :points="meritPolyline" fill="none" stroke="#48f2b5" stroke-width="2"/>
  </svg>
  <table class="data-table"><thead><tr><th>时间</th><th>模式</th><th>边际价</th><th>出清量</th></tr></thead>
    <tbody><tr v-for="r in clearingRuns" :key="r.id"><td>{{r.created_at}}</td><td>{{r.run_mode}}</td><td class="num">{{r.marginal_price}}</td><td class="num">{{r.total_cleared_mwh}}</td></tr></tbody>
  </table>
</section>`;
