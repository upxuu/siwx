/* 插件设置：由 /api/plugins/settings 下发 schema，前端自动渲染与启停管理。 */
import { state, el, alive, createDropdown, esc, fetchJSON, toast } from './state.js';

const PLUGIN_TYPE_LABEL = {
  str: '文本', int: '整数', float: '小数', bool: '开关',
  choice: '单选', text: '多行文本', list: '列表',
};

/** 单个设置项的输入控件（按 type 分派） */
export function pluginControl(plugin, it) {
  const id = `s-plg-${plugin}-${it.key}`;
  const val = it.value === undefined || it.value === null ? it.default : it.value;

  if (it.type === 'bool') {
    return `<label class="f-chk"><input type="checkbox" data-plg="${esc(plugin)}" data-key="${esc(it.key)}"
              data-type="bool" id="${id}"${val ? ' checked' : ''}> <span data-plg-bool-label>${val ? '已开启' : '已关闭'}</span></label>`;
  }
  if (it.type === 'choice') {
    // 先渲染占位挂载点，loadPluginSettings 渲染完 innerHTML 后统一水合成自绘下拉
    return `<div class="f-input sxw-mount" id="${id}" data-plg="${esc(plugin)}" data-key="${esc(it.key)}"
              data-type="choice" data-choices="${esc(JSON.stringify(it.choices || []))}"
              data-value="${esc(val ?? '')}"></div>`;
  }
  if (it.type === 'int' || it.type === 'float') {
    const step = it.type === 'float' ? ' step="any"' : '';
    const mn = it.min === null || it.min === undefined ? '' : ` min="${it.min}"`;
    const mx = it.max === null || it.max === undefined ? '' : ` max="${it.max}"`;
    return `<input class="f-input" type="number"${step}${mn}${mx} id="${id}"
              data-plg="${esc(plugin)}" data-key="${esc(it.key)}" data-type="${it.type}"
              value="${esc(val ?? '')}">`;
  }
  if (it.type === 'text') {
    return `<textarea class="f-input" id="${id}" data-plg="${esc(plugin)}" data-key="${esc(it.key)}"
              data-type="text" rows="3">${esc(val ?? '')}</textarea>`;
  }
  return `<input class="f-input" type="text" id="${id}" data-plg="${esc(plugin)}"
            data-key="${esc(it.key)}" data-type="str" value="${esc(val ?? '')}">`;
}

/** 读取某插件表单当前值 */
export function readPluginValues(plugin) {
  const out = {};
  document.querySelectorAll(`[data-plg="${CSS.escape(plugin)}"]`).forEach(inp => {
    const t = inp.dataset.type || 'str';
    if (t === 'bool') out[inp.dataset.key] = inp.checked;
    else if (t === 'choice') {
      const drop = state.plgChoiceDrop.get(inp);
      out[inp.dataset.key] = drop ? drop.value : (inp.dataset.value ?? '');
    }
    else if (t === 'int') out[inp.dataset.key] = parseInt(inp.value, 10);
    else if (t === 'float') out[inp.dataset.key] = parseFloat(inp.value);
    else out[inp.dataset.key] = inp.value;
  });
  return out;
}

export async function loadPluginSettings() {
  const ep = state.epoch;
  const card = el('s-plugins-card');
  const box = el('s-plugins');
  const hint = el('s-plugins-hint');
  if (!card || !box) return;
  let data, lst;
  try {
    [data, lst] = await Promise.all([
      fetchJSON('/api/plugins/settings'),
      fetchJSON('/api/plugins').catch(() => ({ plugins: [] })),
    ]);
  } catch (e) {
    if (!alive(ep) || !card.isConnected) return;
    card.hidden = false;
    if (hint) hint.textContent = '插件服务不可用';
    box.innerHTML = '<div class="empty">暂未检测到可用的插件服务</div>';
    return;
  }
  if (!alive(ep) || !card.isConnected || !box.isConnected) return;
  // 审计 A1：合并加载报告（source/status，含已禁用条目）与设置项列表。
  // 无设置项的插件（含已禁用）也要显示——否则没有地方看来源、点「启用」。
  const meta = new Map(((lst && lst.plugins) || []).map(x => [x.name, x]));
  const seen = new Set();
  const rows = ((data && data.plugins) || []).map(p => {
    seen.add(p.plugin);
    const m = meta.get(p.plugin) || {};
    return {
      plugin: p.plugin, version: p.version, description: p.description,
      items: p.items, source: m.source || '', status: m.status || 'ok',
    };
  });
  for (const m of meta.values()) {
    if (seen.has(m.name)) continue;
    rows.push({
      plugin: m.name, version: m.version || '', description: '',
      items: [], source: m.source || '', status: m.status || 'ok',
    });
  }
  if (!rows.length) {
    card.hidden = false;
    if (hint) hint.textContent = '0 个插件';
    box.innerHTML = '<div class="empty">暂未安装插件。将插件放入 plugins/ 目录后刷新即可在这里管理。</div>';
    return;
  }

  card.hidden = false;
  const total = rows.reduce((n, p) => n + p.items.length, 0);
  if (hint) hint.textContent = `${rows.length} 个插件 · ${total} 项配置`;

  // 重渲染前销毁旧 choice 下拉实例，避免残留 document 级监听与游离引用
  for (const drop of state.plgChoiceDrop.values()) drop?.destroy?.();
  state.plgChoiceDrop.clear();

  box.innerHTML = `
    <div class="plg-risk">${SX.icon('warn', 13)} 插件以你的系统权限执行任意 Python 代码——只安装你信任来源的插件</div>
    <div id="s-plugins-list">
      ${rows.map(p => {
        // 按 group 归组，保留声明顺序
        const groups = [];
        p.items.forEach(it => {
          const g = it.group || '常规';
          let bucket = groups.find(x => x.name === g);
          if (!bucket) { bucket = { name: g, items: [] }; groups.push(bucket); }
          bucket.items.push(it);
        });
        const disabled = p.status === 'disabled';
        const statusPill = disabled
          ? '<span class="pill pill-amber">已禁用 · 重启生效</span>'
          : (p.status === 'error' ? '<span class="pill pill-gray">加载失败</span>' : '');
        return `
        <div class="plg-block${disabled ? ' plg-disabled' : ''}">
          <div class="plg-head">
            <b>${esc(p.plugin)}</b>
            <span class="pill pill-gray">v${esc(p.version || '?')}</span>
            ${statusPill}
            <span class="dim">${esc(p.description || '')}</span>
            <span class="dim plg-src" title="${esc(p.source || '')}">${esc(p.source || '来源未知')}</span>
            <button class="btn btn-sm" data-plg-toggle="${esc(p.plugin)}"
                    data-plg-action="${disabled ? 'enable' : 'disable'}">${disabled ? '启用' : '禁用'}</button>
          </div>
          ${p.items.length ? groups.map(g => `
            ${groups.length > 1 ? `<div class="plg-group">${esc(g.name)}</div>` : ''}
            <div class="s-actions">
              ${g.items.map(it => `
                <div class="s-item">
                  <div class="plg-item-meta">
                    <b>${esc(it.label || it.key)}
                       <span class="dim" style="font-weight:400">· ${esc(PLUGIN_TYPE_LABEL[it.type] || it.type)}</span></b>
                    ${it.help ? `<div class="dim">${esc(it.help)}</div>` : ''}
                  </div>
                  ${pluginControl(p.plugin, it)}
                </div>`).join('')}
            </div>`).join('')
          : '<div class="dim" style="font-size:12px">该插件未提供设置项</div>'}
          ${p.items.length ? `
          <div class="s-inline plg-save-row">
            <button class="btn btn-primary" data-plg-save="${esc(p.plugin)}">保存</button>
            <span class="dim" data-plg-status="${esc(p.plugin)}"></span>
          </div>` : ''}
        </div>`;
      }).join('')}
    </div>`;

  // 禁用/启用插件：POST /api/plugins/<name>/{disable,enable}（重启生效），成功后刷新列表并提示
  box.querySelectorAll('[data-plg-toggle]').forEach(btn => {
    btn.addEventListener('click', async () => {
      const name = btn.dataset.plgToggle;
      const disable = btn.dataset.plgAction !== 'enable';
      btn.disabled = true;
      try {
        const r = await fetchJSON(
          `/api/plugins/${encodeURIComponent(name)}/${disable ? 'disable' : 'enable'}`,
          { method: 'POST' });
        if (!alive(ep)) return;
        toast(r.note || (disable ? '已禁用，重启后生效' : '已启用，重启后生效'));
        if (alive(ep)) await loadPluginSettings();          // 刷新列表（重新渲染后按钮已换新）
      } catch (e) {
        if (!alive(ep)) return;
        toast((disable ? '禁用' : '启用') + '失败：' + e.message, true);
        if (btn.isConnected) btn.disabled = false;
      }
    });
  });

  // choice 类插件配置水合为自绘下拉
  box.querySelectorAll('.sxw-mount[data-type="choice"]').forEach(mount => {
    let choices = [];
    try { choices = JSON.parse(mount.dataset.choices || '[]'); } catch (e) { /* 忽略 */ }
    const drop = createDropdown({
      options: choices.map(c => ({ value: c, label: c })),
      value: mount.dataset.value || null,
      label: mount.dataset.key,
    });
    state.plgChoiceDrop.set(mount, drop);
    mount.appendChild(drop.el);
    drop.onChange = () => {
      const st = box.querySelector(`[data-plg-status="${CSS.escape(mount.dataset.plg)}"]`);
      if (st) st.textContent = '';
    };
  });

  // 绑定保存
  box.querySelectorAll('[data-plg-save]').forEach(btn => {
    btn.addEventListener('click', async () => {
      const plugin = btn.dataset.plgSave;
      const status = box.querySelector(`[data-plg-status="${CSS.escape(plugin)}"]`);
      btn.disabled = true;
      try {
        const r = await fetchJSON('/api/plugins/settings', {
          method: 'POST', headers: { 'content-type': 'application/json' },
          body: JSON.stringify({ plugin, values: readPluginValues(plugin) }),
        });
        if (!alive(ep) || !btn.isConnected) return;
        if (status) {
          status.textContent = '已保存';
          status.style.color = 'var(--accent-fg)';
        }
        // 回填：服务端可能对越界值做了夹紧
        Object.entries(r.values || {}).forEach(([k, v]) => {
          const inp = box.querySelector(`[data-plg="${CSS.escape(plugin)}"][data-key="${CSS.escape(k)}"]`);
          if (!inp) return;
          const t = inp.dataset.type;
          if (t === 'bool') { inp.checked = !!v; }
          else if (t === 'choice') { const drop = state.plgChoiceDrop.get(inp); if (drop) drop.value = v; }
          else { inp.value = v != null ? v : ''; }
        });
      } catch (e) {
        if (!alive(ep) || !status) return;
        status.textContent = '保存失败：' + e.message;
        status.style.color = 'var(--danger)';
      } finally {
        if (btn.isConnected) btn.disabled = false;
      }
    });
  });

  // bool 开关的文案跟随状态；数字/文本改动后清除上次提示
  box.querySelectorAll('[data-plg]').forEach(inp => {
    inp.addEventListener('change', () => {
      if (inp.dataset.type === 'bool') {
        const label = inp.parentElement.querySelector('[data-plg-bool-label]');
        if (label) label.textContent = inp.checked ? '已开启' : '已关闭';
      }
      const st = box.querySelector(`[data-plg-status="${CSS.escape(inp.dataset.plg)}"]`);
      if (st) st.textContent = '';
    });
  });
}
