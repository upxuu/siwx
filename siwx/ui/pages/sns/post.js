/* 朋友圈子组件：头像（SnsAva）、自绘下拉桥（SxDd）、动态卡片（SnsPost）。 */
import { relTime, fullTime, mediaCols, isCdnMedia, MEDIA_FAIL_HINT } from './utils.js';
import {
  state, store, friendMap, createDropdown, openMenu, fetchJSON, copyText, safeUrl, toast,
  nameOf, displayOf, avaUrl, mediaUrl, videoThumbUrl, proxyUrl, emojiUrl, fmtDur, faceHtml,
  openImageLightbox, markMediaFail,
} from './state.js';

/* ══ 头像组件（首字母色块 + 有头像时才请求图片）══════════════ */

export const SnsAva = {
  name: 'sns-ava',
  props: { username: { type: String, default: '' }, display: { type: String, default: '' } },
  data() { return { failed: false }; },
  watch: {
    username() { this.failed = false; },
  },
  computed: {
    f() { return friendMap.value.get(this.username); },
    initial() {
      return String(this.display || this.username || '?').trim().slice(0, 1).toUpperCase() || '?';
    },
    hasAvatar() { return !!(this.f && this.f.has_avatar); },
    src() { return avaUrl(this.username); },
  },
  template: `
    <span class="ava"><span>{{ initial }}</span>
      <img v-if="hasAvatar && !failed" :src="src" alt="" loading="lazy" @error="failed = true">
    </span>`,
};

/* ══ 自绘下拉的 Vue 桥（widgets.createDropdown）══════════════
 * 页内不再用原生 select（弹出面板无法跟随主题）。组件只渲染一个挂载点，
 * 命令式控件在 mounted 里创建；值经 v-model 双向同步，options 变化整体
 * 下发。销毁时交还 widgets（收起弹层、摘除文档级监听）。 */
export const SxDd = {
  name: 'sx-dd',
  props: {
    options: { type: Array, default: () => [] },
    modelValue: { default: null },
    label: { type: String, default: '' },
    placeholder: { type: String, default: '' },
  },
  emits: ['update:modelValue'],
  watch: {
    modelValue(v) {
      if (this._dd && String(this._dd.value) !== String(v ?? null)) this._dd.value = v;
    },
    options(list) { if (this._dd) this._dd.options = list; },
  },
  mounted() {
    this._dd = createDropdown({
      options: this.options,
      value: this.modelValue,
      label: this.label,
      placeholder: this.placeholder || '请选择',
      onChange: v => this.$emit('update:modelValue', v),
    });
    this.$refs.mount.appendChild(this._dd.el);
  },
  beforeUnmount() {
    if (this._dd) { this._dd.destroy(); this._dd = null; }
  },
  template: '<span class="sx-dd-mount" ref="mount"></span>',
};

/* ══ 动态卡片组件（正文/媒体/卡片/互动/操作菜单）══════════════ */

export const SnsPost = {
  name: 'sns-post',
  components: { 'sns-ava': SnsAva },
  props: {
    post: { type: Object, required: true },
    compact: { type: Boolean, default: true },
  },
  computed: {
    uname() { return this.post.user_name || this.post.username || ''; },
    display() { return nameOf(this.uname); },
    tid() { return String(this.post.tid); },
    items() { return (this.post.medias || []).filter(m => m.url && isCdnMedia(m.url)); },
    gridCls() { return mediaCols(this.items.length); },
    likes() { return this.post.likes || []; },
    comments() { return this.post.comments || []; },
    shownComments() { return this.compact ? this.comments.slice(-20) : this.comments; },
    hiddenComments() { return this.compact ? Math.max(0, this.comments.length - 20) : 0; },
    card() { return this.post.card || null; },
    coverUrl() {
      const raw = ((this.card || {}).cover || '').trim();
      return raw ? proxyUrl(raw) : '';
    },
    finderVideoUrl() {
      const c = this.card || {};
      if (c.kind !== 'finder') return '';
      const f = c.finder || {};
      const vid = ((f.video_url || '').trim() || (((f.media || [])[0] || {}).url || '')).trim();
      return vid ? proxyUrl(vid) : '';
    },
  },
  methods: {
    relTime, fullTime, mediaUrl, videoThumbUrl, emojiUrl, displayOf, fmtDur, faceHtml,
    mediaFailHint: MEDIA_FAIL_HINT,
    /* P2-1：card.url 来自联系人可控的 content_url，必须过 common.js safeUrl
     * 的 scheme 白名单（https?:|/|./|../|#），javascript:/data: 等一律拒绝；
     * 拒绝时返回 null，Vue 会把 href 属性整个去掉，卡片降级为不可点的文本。 */
    safeUrl: u => safeUrl(u) || null,
    /* 失败处理走响应式标记（模板渲染占位），不再直接 remove DOM 节点 */
    mediaFail(m, isVideo) { markMediaFail(m, isVideo); },
    videoThumbFail(m) { if (m) m._thumbBad = true; },
    videoBoxStyle(m) {
      if (this.items.length !== 1) return null;
      const w = Number(m && m.width) || 0;
      const h = Number(m && m.height) || 0;
      if (w > 0 && h > 0) {
        // 限制极端长宽比，避免超长竖屏/超宽横屏撑爆信息流
        const ratio = Math.max(0.45, Math.min(2.2, w / h));
        return { aspectRatio: String(ratio.toFixed(4)) };
      }
      return null;
    },
    coverFail() { const c = this.post && this.post.card; if (c) c._coverBad = true; },
    /* 信息流视频默认渲染加密封面 + 播放按钮（不渲染无 src 的空 <video> 框），点击后再挂载 <video> 起播 */
    videoSrc(m) { return m && m._armed ? (m._vsrc || '') : ''; },
    armVideo(m) {
      if (!m || m._armed) return;
      if (!m._vsrc) m._vsrc = mediaUrl(m);
      m._armed = true;
    },
    /** 灯箱以整条动态的媒体列表为画廊：统一走全局 SX.openImageLightbox */
    openMedia(ev, m) {
      ev.preventDefault();
      const list = this.items.map(x => ({
        // 实况照片点开播放的是视频流，翻页时保持同样的取流规则
        src: (x.live_photo && x.live_photo.url) ? mediaUrl(x.live_photo) : mediaUrl(x),
        video: !!(x.type === 6 || (x.live_photo && x.live_photo.url)),
      }));
      openImageLightbox({ items: list, index: Math.max(0, this.items.indexOf(m)) });
    },
    /** 视频号封面点击：只看大图。不做播放——实测 CDN 拉回的视频流是加密
     *  mp4（finderFeed 不带媒体密钥），且落库链接数小时后签名过期（400），
     *  "点击播放"是兑现不了的承诺（2026-10-06 排查）。 */
    openCoverImage(url) {
      if (url) openImageLightbox(url, '视频号封面');
    },
    openDetail() {
      const tid = this.tid;
      const seq = state.initSeq;
      store.modal = { visible: true, post: null, error: '', tid };
      fetchJSON(`/api/sns/detail?account=${encodeURIComponent(store.account)}&tid=${encodeURIComponent(tid)}`)
        .then(d => {
          if (seq !== state.initSeq) return;          // 页面已销毁/重建：不写新页面 store
          // 连点「详情」/切换目标时只应用当前打开的那一条
          if (store.modal.visible && store.modal.tid === tid) store.modal.post = d.post;
        })
        .catch(e => {
          if (seq !== state.initSeq) return;
          if (store.modal.visible && store.modal.tid === tid) store.modal.error = e.message;
        });
    },
    copyText_() {
      const seq = state.initSeq;
      copyText(this.post.content_desc || '')
        .then(ok => { if (seq === state.initSeq) toast(ok ? '已复制文字' : '复制失败'); });
    },
    copyId() {
      const seq = state.initSeq;
      copyText(this.tid).then(ok => { if (seq === state.initSeq) toast(ok ? '已复制动态 ID' : '复制失败'); });
    },
    /** 「···」操作菜单：走 widgets.openMenu（点外部/Esc/滚动自动收起，
     *  与聊天页消息右键菜单同一套交互）；锚点右对齐贴住按钮。 */
    openOpsMenu(ev) {
      const r = ev.currentTarget.getBoundingClientRect();
      openMenu([
        { label: '查看详情', onClick: () => this.openDetail() },
        { label: '复制文字', onClick: () => this.copyText_() },
        { label: '复制动态 ID', onClick: () => this.copyId() },
      ], r.right, r.bottom + 4, { align: 'right' });
    },
  },
  template: `
    <article class="sns-post">
      <sns-ava :username="uname" :display="display"></sns-ava>
      <div class="sns-main">
        <div class="sns-name">{{ display }}</div>
        <div v-if="post.content_desc" class="sns-text" v-html="faceHtml(post.content_desc)"></div>

        <template v-if="card">
          <a v-if="card.kind === 'music'" class="sns-card sns-card--music"
             :href="safeUrl(card.url)" target="_blank" rel="noreferrer">
            <div class="sns-card-body"><div class="sns-card-tag">音乐</div>
              <div class="sns-card-title">{{ (card.music && card.music.album) || card.title || '音乐' }}</div>
              <div class="sns-card-sub">{{ ((card.music && card.music.singer) || card.description || '') + (card.music && card.music.duration_ms ? ' · ' + fmtDur(card.music.duration_ms / 1000) : '') }}</div></div>
          </a>
          <div v-else-if="card.kind === 'finder'" class="sns-card sns-card--finder">
            <img v-if="coverUrl && !card._coverBad" class="sns-card-cover" loading="lazy" :src="coverUrl"
                 alt="视频号封面" title="点击查看封面大图" tabindex="0" role="button"
                 @click="openCoverImage(coverUrl)"
                 @keydown.enter.prevent="openCoverImage(coverUrl)"
                 @keydown.space.prevent="openCoverImage(coverUrl)"
                 @error="coverFail">
            <div class="sns-card-body">
              <div class="sns-card-tag">视频号</div>
              <div class="sns-card-title">{{ card.finder && card.finder.nickname }}</div>
              <div class="sns-card-sub">{{ [(card.finder && card.finder.media_count ? card.finder.media_count + ' 个作品' : ''), fmtDur(card.duration)].filter(Boolean).join(' · ') }}</div>
              <div class="sns-card-desc">{{ card.description || '' }}</div></div>
          </div>
          <div v-else-if="card.kind === 'live'" class="sns-card sns-card--live">
            <img v-if="coverUrl && !card._coverBad" class="sns-card-cover" loading="lazy" :src="coverUrl"
                 alt="直播封面" @error="coverFail">
            <div class="sns-card-body">
              <div class="sns-card-tag">视频号直播</div>
              <div class="sns-card-title">{{ card.live && card.live.nickname }}</div>
              <div class="sns-card-desc">{{ card.live && card.live.desc }}</div></div>
          </div>
          <div v-else-if="card.kind === 'note'" class="sns-card sns-card--note">
            <div class="sns-card-body">
              <div class="sns-card-tag">笔记</div>
              <div class="sns-card-desc">{{ (card.note && card.note.text) || card.title || '' }}</div></div>
          </div>
          <a v-else class="sns-card sns-card--link"
             :href="safeUrl(card.url)" target="_blank" rel="noreferrer">
            <div class="sns-card-body"><div class="sns-card-tag">链接</div>
              <div class="sns-card-title">{{ card.title || card.url || '' }}</div>
              <div class="sns-card-sub">{{ card.source || '' }}</div>
              <div class="sns-card-desc">{{ card.description || '' }}</div></div>
          </a>
        </template>

        <div v-if="items.length" class="sns-media" :class="gridCls">
          <span v-for="(m, i) in items" :key="i" class="sns-media-cell">
            <span v-if="m._bad" class="sns-media-bad" :title="mediaFailHint">{{ (m._badVideo || m.type === 6) ? '视频' : '图片' }}加载失败</span>
            <video v-else-if="m.type === 6 && m._armed" class="sns-vid" controls autoplay playsinline
                   :src="videoSrc(m)" @error="mediaFail(m, true)"></video>
            <button v-else-if="m.type === 6" type="button" class="sns-vid-box"
                    :style="videoBoxStyle(m)"
                    :aria-label="'播放视频' + (fmtDur(m.video_duration) ? ' ' + fmtDur(m.video_duration) : '')"
                    @click="armVideo(m)">
              <img v-if="videoThumbUrl(m) && !m._thumbBad" class="sns-vid-poster" loading="lazy"
                   :src="videoThumbUrl(m)" alt="视频封面" @error="videoThumbFail(m)">
              <span class="sns-vid-play" aria-hidden="true">
                <svg viewBox="0 0 24 24" width="22" height="22"><path d="M8.5 5.5v13l10.5-6.5z" fill="currentColor"/></svg>
              </span>
              <span v-if="fmtDur(m.video_duration)" class="sns-vid-dur">{{ fmtDur(m.video_duration) }}</span>
            </button>
            <template v-else>
              <img class="sns-lb" loading="lazy" :src="mediaUrl(m)" alt="朋友圈图片"
                   tabindex="0" role="button"
                   :title="m.live_photo && m.live_photo.url ? '实况照片：点击播放' : ''"
                   @click="openMedia($event, m)"
                   @keydown.enter.prevent="openMedia($event, m)"
                   @keydown.space.prevent="openMedia($event, m)"
                   @error="mediaFail(m, false)">
              <span v-if="m.live_photo && m.live_photo.url" class="live-badge">实况</span>
            </template>
          </span>
        </div>

        <div v-if="post.location" class="sns-loc"><svg class="sx-ico" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 10c0 7-9 13-9 13S3 17 3 10a9 9 0 1 1 18 0z"/><circle cx="12" cy="10" r="3"/></svg>{{ post.location.name || '' }}{{ post.location.address ? ' · ' + post.location.address : '' }}</div>

        <div class="sns-foot">
          <span class="sns-time" :title="fullTime(post.ts)">{{ relTime(post.ts) }}</span>
          <button type="button" v-if="compact" class="sns-detail-link" @click="openDetail">详情</button>
          <span v-else class="sns-time">· 赞 {{ likes.length }} · 评论 {{ comments.length }}</span>
          <span class="sns-ops">
            <button class="sns-ops-btn" title="更多操作" @click="openOpsMenu">···</button>
          </span>
        </div>

        <div v-if="likes.length || comments.length" class="sns-inter">
          <div v-if="likes.length" class="sns-likes"><span class="ic"><svg class="sx-ico" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20.84 4.61a5.5 5.5 0 0 0-7.78 0L12 5.67l-1.06-1.06a5.5 5.5 0 0 0-7.78 7.78L12 21.23l8.84-8.84a5.5 5.5 0 0 0 0-7.78z"/></svg></span><template
            v-for="(x, i) in likes" :key="i"><span v-if="i" class="sep">，</span>{{ displayOf(x.username, x.nickname) }}</template></div>
          <div v-if="comments.length" class="sns-comments" :class="{ 'has-like': likes.length }">
            <div v-for="(c, i) in shownComments" :key="i" class="sns-comment">
              <b>{{ displayOf(c.username, c.nickname) }}</b>：<span v-if="c.ref_username" class="dim">回复 {{ displayOf(c.ref_username, '') }} </span><span v-html="faceHtml(c.content)"></span><template
                v-for="(e, j) in (c.emojis || [])" :key="'e' + j"><img v-if="!e._bad" class="cm-emoji" loading="lazy" :src="emojiUrl(e)" alt="表情" @error="e._bad = true"></template><template
                v-for="(im, j) in (c.images || []).filter(x => x.url)" :key="'i' + j"><img v-if="!im._bad" class="cm-img" loading="lazy" :src="mediaUrl(im)" alt="评论图片" tabindex="0" role="button" @click="openCoverImage(mediaUrl(im))" @keydown.enter.prevent="openCoverImage(mediaUrl(im))" @keydown.space.prevent="openCoverImage(mediaUrl(im))" @error="im._bad = true"></template>
            </div>
            <button type="button" v-if="hiddenComments" class="sns-more-comments" @click="openDetail">还有 {{ hiddenComments }} 条评论，点击查看全部</button>
          </div>
        </div>
      </div>
    </article>`,
};
