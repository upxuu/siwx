/* 朋友圈主页面组件（SnsPage）：时间筛选、发布者筛选、列表加载与弹层/灯箱控制。 */
import {
  nowSec, monthCells, rangeFromKey, sortFriends, matchFriend, reasonText,
  QUICK_RANGES, SORT_OPTIONS, FMT_OPTIONS,
} from './utils.js';
import {
  state, store, friendMap, fetchJSON, fmtDate, bindDialogLightDismiss, toast, avaUrl,
} from './state.js';
import { SnsAva, SxDd, SnsPost } from './post.js';
import { exportMethods } from './export.js';

const { placePop } = await import(`/widgets.js?v=${SX.uiVersion}`);

export const SnsPage = {
  components: { 'sns-post': SnsPost, 'sns-ava': SnsAva, 'sx-dd': SxDd },
  data() { return store; },
  computed: {
    meName() {
      const clean = store.account.replace(/_[0-9a-f]{4}$/i, '');
      const me = store.friends.find(f => f.username === store.account || f.username === clean);
      return (me && me.display) || clean || '我';
    },
    meInitial() { return String(this.meName).trim().slice(0, 1) || '我'; },
    userLabel() {
      if (!store.username) return '全部发布者';
      const f = friendMap.value.get(store.username);
      return (f && f.display) || store.username;
    },
    rangeOn() { return !!(store.start || store.end); },
    metaText() {
      const n = store.timeline.length;
      let s = `已加载 ${n} 条`;
      if (store.rangeKey !== 'all') s += ' · ' + store.rangeLabel;
      if (store.username) s += ' · ' + this.userLabel;
      return s;
    },
    quickRanges() { return QUICK_RANGES; },
    sortOptions() { return SORT_OPTIONS; },
    fmtOptions() { return FMT_OPTIONS; },
    calTitle() {
      if (store.cal.jump === 'year') return '选择年份';
      if (store.cal.jump === 'month') return '选择月份';
      return `${store.cal.y}年${store.cal.m + 1}月 ▾`;
    },
    calCells() { return monthCells(store.cal.y, store.cal.m); },
    jumpYears() {
      const nowY = new Date().getFullYear();
      const years = [];
      for (let y = nowY; y >= nowY - 11; y--) years.push(y);
      return years;
    },
    todayTs() {
      const d = new Date();
      return Math.floor(new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime() / 1000);
    },
    calHint() {
      if (store.cal.jump) return '选择月份后再点日期微调';
      if (!store.draft.start) return '点击日期选择开始';
      return store.draft.end
        ? this.describeRange(store.draft.start, store.draft.end)
        : `${this.describeRange(store.draft.start, null)} → 选择结束日期`;
    },
    sortedFriends() {
      return sortFriends(store.friends.filter(f => matchFriend(f, store.userQuery)), store.userSort);
    },
    userHint() {
      if (!store.friends.length) return store.friendsLoaded ? '' : '加载中…';
      return `共 ${store.friends.length} 位发布者${store.userQuery ? ` · 匹配 ${this.sortedFriends.length}` : ''}`;
    },
    exportScopeText() {
      const parts = [];
      parts.push(`时间：${store.rangeKey === 'all' ? '全部' : store.rangeLabel}`);
      parts.push(`发布者：${store.username ? this.userLabel : '全部'}`);
      if (store.keyword) parts.push(`关键词：${store.keyword}`);
      return '导出范围 —— ' + parts.join(' · ');
    },
    anyPopOpen() {
      return !!(store.pops.range || store.pops.user || store.pops.export);
    },
    exportExtra() {
      const m = (store.exportResult && store.exportResult.media) || {};
      if (!m.total) return '';
      const why = (m.fail && m.reasons)
        ? '：' + Object.keys(m.reasons).map(k => `${reasonText(k)} ×${m.reasons[k]}`).join('、')
        : '';
      return `，媒体 ${m.ok}/${m.total}（失败 ${m.fail}${why}）`;
    },
  },
  watch: {
    kwInput(v) {
      clearTimeout(state.kwTimer);
      state.kwTimer = null;
      // clearKeyword 已同步写入 keyword 并触发加载：值相等说明无需再防抖一次
      if (v === store.keyword) return;
      const myInit = state.initSeq;
      state.kwTimer = setTimeout(() => {
        state.kwTimer = null;
        if (myInit !== state.initSeq || !state.app) return;
        store.keyword = v;
        this.load(true);
      }, 350);
    },
    'modal.visible'(v) {
      const dlg = this.$refs.detailDlg;
      if (!dlg) return;
      if (v) { if (!dlg.open) dlg.showModal(); }
      else if (dlg.open) dlg.close('');
    },
    anyPopOpen(open) {
      if (open) {
        this._bindPopRepos();
        this.$nextTick(() => this.positionOpenPop());
      } else {
        this._unbindPopRepos();
      }
    },
  },
  methods: {
    avaUrl,
    preloadMeAvatar() {
      store.meAvaOk = false;
      if (!store.account) return;
      const myInit = state.initSeq;
      const img = new Image();
      img.onload = () => { if (myInit === state.initSeq) store.meAvaOk = true; };
      img.src = avaUrl(store.account);
    },
    togglePop(id) {
      const show = !store.pops[id];
      store.pops.range = store.pops.user = store.pops.export = false;
      store.pops[id] = show;
      if (show && id === 'user') this.ensureFriends();
      if (show && id === 'range') this.openRange();
      if (show) this.$nextTick(() => this.positionPop(id));
    },
    positionPop(id) {
      const root = this.$el;
      if (!root || !root.querySelector) return;
      const popEl = root.querySelector(`.sns-pop-${id}`);
      const anchorEl = root.querySelector(`[data-pop="${id}"]`);
      if (!popEl || !anchorEl || !store.pops[id]) return;
      placePop(popEl, anchorEl, 6);
    },
    positionOpenPop() {
      for (const id of ['range', 'user', 'export']) {
        if (store.pops[id]) { this.positionPop(id); break; }
      }
    },
    _bindPopRepos() {
      if (this._onPopRepos) return;
      this._onPopRepos = (ev) => {
        if (ev && ev.type === 'scroll' && ev.target && ev.target.closest && ev.target.closest('.sns-pop')) return;
        this.positionOpenPop();
      };
      window.addEventListener('resize', this._onPopRepos);
      window.addEventListener('scroll', this._onPopRepos, true);
    },
    _unbindPopRepos() {
      if (!this._onPopRepos) return;
      window.removeEventListener('resize', this._onPopRepos);
      window.removeEventListener('scroll', this._onPopRepos, true);
      this._onPopRepos = null;
    },
    describeRange(start, end) {
      // 日期走 SX.fmtDate（YYYY-MM-DD）：原页内自拼不补零的 YYYY/M/D，
      // 与导出页范围横幅等处相邻出现观感不齐（审计 §4.8）
      const f = t => fmtDate(t);
      if (start && end) return start === end ? f(start) : `${f(start)} - ${f(end)}`;
      if (start) return `${f(start)} 起`;
      if (end) return `至 ${f(end)}`;
      return '全部时间';
    },

    /* ── 时间范围 ── */
    openRange() {
      store.draft = { start: store.start, end: store.end };
      const d = new Date((store.start || nowSec()) * 1000);
      store.cal = { y: d.getFullYear(), m: d.getMonth(), jump: null };
    },
    selectRange(key) {
      const r = rangeFromKey(key);
      if (!r) return;
      store.draft = { start: r.start, end: r.end };
      const d = new Date((r.start || nowSec()) * 1000);
      store.cal = { y: d.getFullYear(), m: d.getMonth(), jump: null };
      this.applyRange(r.start, r.end, key, r.label);
    },
    applyRange(start, end, key, label) {
      store.start = start;
      store.end = end;
      store.rangeKey = key || 'custom';
      store.rangeLabel = label || this.describeRange(start, end);
      store.pops.range = false;
      this.load(true);
    },
    shiftMonth(delta) {
      const d = new Date(store.cal.y, store.cal.m + delta, 1);
      store.cal.y = d.getFullYear();
      store.cal.m = d.getMonth();
      store.cal.jump = null;
    },
    cycleJump() {
      store.cal.jump = store.cal.jump === 'year' ? 'month' : (store.cal.jump === 'month' ? null : 'year');
    },
    calCellClass(c) {
      const cls = [];
      if (c.out) cls.push('out');
      if (c.ts === this.todayTs) cls.push('today');
      if (c.ts === store.draft.start || c.ts === store.draft.end) cls.push('edge');
      else {
        const lo = Math.min(store.draft.start || Infinity, store.draft.end || Infinity);
        const hi = Math.max(store.draft.start || -Infinity, store.draft.end || -Infinity);
        if (c.ts > lo && c.ts < hi) cls.push('in-range');
      }
      return cls;
    },
    pickDay(c) {
      const ts = c.ts;
      if (!store.draft.start || store.draft.end) store.draft = { start: ts, end: null };
      else if (ts >= store.draft.start) store.draft.end = ts;
      else store.draft = { start: ts, end: null };
    },
    clearRange() { this.applyRange(null, null, 'all', '全部时间'); },
    confirmRange() {
      if (store.draft.start) {
        const end = store.draft.end || store.draft.start;
        this.applyRange(store.draft.start, end, 'custom', this.describeRange(store.draft.start, end));
      }
    },

    /* ── 发布者 ── */
    async ensureFriends(force) {
      if (store.friendsLoaded && !force) return;
      if (store.friendsLoading) return;
      const myInit = state.initSeq;
      store.friendsLoading = true;
      store.friendsError = '';
      try {
        const d = await fetchJSON(`/api/sns/friends?account=${encodeURIComponent(store.account)}&limit=1000`);
        if (myInit !== state.initSeq) return;      // 页面已销毁/重建：不写共享 store
        store.friends = d.friends || [];
        store.friendsLoaded = true;
      } catch (e) {
        if (myInit !== state.initSeq) return;
        store.friendsError = e.message;      // 面板内常驻错误态，toast 一闪就没了
        toast('发布者加载失败：' + e.message);
      } finally {
        if (myInit === state.initSeq) store.friendsLoading = false;
      }
    },
    applyUser(username) {
      store.username = username || '';
      store.pops.user = false;
      this.load(true);
    },

    /* ── 列表加载 ── */
    async load(reset) {
      if (!store.account) return;
      if (store.loading) {
        // 加载中用户又改了筛选：记下来，本轮结束后补跑最后一次，不再静默吞掉。
        // reset=true 时旧请求结果已不符合当前筛选，到达后直接丢弃（不闪旧结果）。
        store._pendingLoad = store._pendingLoad || !!reset;
        if (reset) store._pendingReset = true;
        return;
      }
      const myInit = state.initSeq;
      const seq = ++state.loadSeq;
      store.loading = true;
      store.loadFailed = false;
      if (reset) {
        store.before = null;
        store.hasMore = false;
        store.timeline = [];
        store.emptyText = '没有符合条件的动态';
      }
      const qs = new URLSearchParams({ account: store.account, limit: '20' });
      if (store.before) qs.set('before_tid', store.before);
      if (store.keyword) qs.set('keyword', store.keyword);
      if (store.username) qs.set('username', store.username);
      if (store.start) qs.set('start', String(store.start));
      if (store.end) qs.set('end', String(store.end));
      try {
        const d = await fetchJSON(`/api/sns/timeline?${qs}`);
        if (myInit !== state.initSeq) return;              // destroy 后绝不写 store
        if (seq !== state.loadSeq || store._pendingReset) return;  // 被更新的筛选取代：丢弃旧结果
        const rows = d.timeline || [];
        store.timeline = reset ? rows : store.timeline.concat(rows);
        store.before = d.next_before_tid || null;
        store.hasMore = !!d.has_more;
      } catch (e) {
        if (myInit !== state.initSeq) return;
        if (seq !== state.loadSeq || store._pendingReset) return;
        store.loadFailed = true;
        if (reset) store.emptyText = e.message;
        else toast(e.message);
      } finally {
        if (myInit === state.initSeq) {
          store.loading = false;
          if (store._pendingLoad) {
            const rerun = store._pendingLoad;
            store._pendingLoad = false;
            store._pendingReset = false;
            this.load(rerun);
          }
        }
      }
    },
    loadMore() { this.load(false); },
    refresh() {
      store.friendsLoaded = false;
      this.ensureFriends(true);
      this.load(true);
    },
    clearKeyword() {
      // 清掉输入防抖定时器，避免清空后 350ms 又发一次重复请求
      clearTimeout(state.kwTimer);
      state.kwTimer = null;
      store.keyword = '';
      store.kwInput = '';
      clearTimeout(state.kwTimer);
      state.kwTimer = null;
      this.load(true);
    },

    /* ── 弹层 ── */
    closeModal() {
      const dlg = this.$refs && this.$refs.detailDlg;
      if (dlg) {
        dlg.querySelectorAll('video').forEach(v => {
          v.pause();
          v.removeAttribute('src');
          v.load();
        });
      }
      store.modal.visible = false;
      store.modal.post = null;
    },
    closePops() {
      store.pops.range = store.pops.user = store.pops.export = false;
      this._unbindPopRepos();
    },

    ...exportMethods,
  },
  mounted() {
    // 本人头像：加载成功才显示（避免破图闪一下）
    this.preloadMeAvatar();
    bindDialogLightDismiss(this.$refs.detailDlg);
  },
  beforeUnmount() {
    this._unbindPopRepos();
  },
};
