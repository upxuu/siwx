/* 朋友圈页（Vue 3 全局构建版，无构建链）。
 *
 * 架构：
 *   - 模板就是 pages/sns.html —— init() 用「容器 innerHTML 即模板」挂载 Vue，
 *     保持既有的 hash 路由 + 模块化加载契约（init(view) / destroy()）不变；
 *   - 纯函数区保持导出（relTime/monthCells/sortFriends/…），便于脚本化验证；
 *   - 响应式状态集中在 ./sns/state.js 的 store，子组件（./sns/post.js）共享；
 *   - 导出任务逻辑拆分在 ./sns/export.js，页面主组件在 ./sns/page.js；
 *   - 本文件为入口模块，负责生命周期管理与全部原导出再导出。
 */
export {
  relTime, fullTime, monthCells, rangeFromKey, pinyinCompare,
  sortFriends, matchFriend, mediaCols, isCdnMedia, reasonText,
} from './sns/utils.js';

import { setCdnHosts } from './sns/utils.js';
import {
  state, store, alive, fetchJSON, loadFaceNames, resetState,
} from './sns/state.js';
import { SnsPage } from './sns/page.js';

export async function init(view) {
  state.initSeq++;
  const seq = state.initSeq;
  state.loadSeq++;
  resetState();
  // 全局事件：点外面关弹层 / Esc 关弹层与灯箱（「···」菜单由 widgets.openMenu
  // 自带点外/Esc 收起，不再走 store 互斥）
  state.docClick = ev => {
    if (seq !== state.initSeq) return;
    // [data-pop] 是三个弹层触发器（时间范围 / 发布者 / 导出）——
    // 漏掉任何一个，点它会先开、再被这里立刻关掉，表现为「点了没反应」
    if (ev.target.closest('.sns-pop') || ev.target.closest('[data-pop]')) return;
    store.pops.range = store.pops.user = store.pops.export = false;
  };
  state.keyDown = ev => {
    if (seq !== state.initSeq) return;
    if (ev.key === 'Escape') {
      if (store.pops.range || store.pops.user || store.pops.export) {
        store.pops.range = store.pops.user = store.pops.export = false;
      }
    }
  };
  document.addEventListener('click', state.docClick);
  document.addEventListener('keydown', state.keyDown);

  state.app = Vue.createApp(SnsPage);
  const vm2 = state.app.mount(view);
  state.vm = vm2;

  // 账号来自壳层全局账号卡；朋友圈库可用性仍由 /api/sns/accounts 校验
  // （wxid 可能带设备后缀，精确匹配失败时按"剥后缀"再对一次）
  const global = window.SX.getAccount();
  if (!global) {
    store.emptyText = '还没有解密产物 —— 请先在「引导设置」完成解密';
    return;
  }
  store.account = global;

  // 首屏并行：小黄脸名单（失败静默、退化为纯文本）与账号/朋友圈库探测
  const [, accRes] = await Promise.all([
    loadFaceNames(),
    fetchJSON('/api/sns/accounts').then(
      d => ({ ok: true, d }),
      e => ({ ok: false, e }),
    ),
  ]);
  if (!alive(seq)) return;       // 等待期间已切页/销毁：不碰 store、不建 Observer

  if (!accRes.ok) {
    const e = accRes.e;
    store.notice = e.message;
    store.emptyText = e.message;
    return;
  }
  const d = accRes.d;
  setCdnHosts(d.cdn_hosts);
  store.accounts = d.accounts || [];
  if (!store.accounts.length) {
    const msg = '没有找到已解密的朋友圈数据库';
    store.notice = msg;
    store.emptyText = msg;
    return;
  }
  const clean = String(global).replace(/_[0-9a-f]{4}$/i, '');
  const matched = store.accounts.find(a => a.wxid === global || a.wxid === clean);
  if (matched) {
    store.notice = `共 ${matched.count || 0} 条动态 · 图片/视频按需加载。`;
  } else {
    // 全局账号没有朋友圈库：退回第一条可用库并说明，避免整页空白
    store.account = store.accounts[0].wxid;
    store.notice = `当前微信号没有朋友圈数据库，已显示「${store.accounts[0].wxid}」的内容（共 ${store.accounts[0].count || 0} 条动态）。`;
  }
  state.vm.preloadMeAvatar();
  store.timeline = [];
  store.before = null;
  // 并行：首屏动态、发布者名单、回显运行中/已完成的 sns_export 任务
  await Promise.all([state.vm.load(true), state.vm.ensureFriends(true), state.vm.restoreExportJob()]);
  if (!alive(seq)) return;

  // 无限滚动：列表尾部进入视口前 240px 就预取下一页；按钮保留为兜底入口
  const moreBtn = view.querySelector('.sns-more');
  if (moreBtn && 'IntersectionObserver' in window) {
    state.io = new IntersectionObserver(entries => {
      if (seq !== state.initSeq || !state.app) return;
      if (entries.some(e => e.isIntersecting) && store.hasMore && !store.loading && !store.loadFailed) {
        state.vm.loadMore();
      }
    }, { rootMargin: '240px' });
    state.io.observe(moreBtn);
  }
}

export function destroy() {
  state.initSeq++;
  state.loadSeq++;
  if (state.io) { state.io.disconnect(); state.io = null; }
  if (state.docClick) { document.removeEventListener('click', state.docClick); state.docClick = null; }
  if (state.keyDown) { document.removeEventListener('keydown', state.keyDown); state.keyDown = null; }
  resetState();
  if (state.app) { try { state.app.unmount(); } catch (e) { /* 忽略 */ } state.app = null; }
  state.vm = null;
}
