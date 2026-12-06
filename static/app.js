/*
 * N.E.K.O. QQ 助手 · 设置页
 * 通过同源 /runs 调用插件条目，所有设置保存在插件数据目录的 config.json。
 */
(function () {
  'use strict';

  const PLUGIN_ID = 'neko_qq';
  const $ = (sel, root) => (root || document).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  let S = null;          // 最近一次 ui_state
  let draft = null;      // 正在编辑的配置副本
  let csrfToken = '';
  let busy = false;

  // ---------------------------------------------------------------- utils
  function esc(value) {
    return String(value == null ? '' : value)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }

  function toast(message, kind) {
    const box = $('#toasts');
    if (!box) return;
    const node = document.createElement('div');
    node.className = 'toast ' + (kind || '');
    node.textContent = message;
    box.appendChild(node);
    setTimeout(() => {
      node.style.opacity = '0';
      node.style.transition = 'opacity .3s';
      setTimeout(() => node.remove(), 320);
    }, kind === 'err' ? 6000 : 3200);
  }

  function askConfirm(message) {
    return new Promise((resolve) => {
      const modal = $('#neko-modal');
      const text = $('#neko-modal-text');
      const ok = $('#neko-modal-ok');
      const cancel = $('#neko-modal-cancel');
      if (!modal || !text || !ok || !cancel) {
        resolve(typeof window.confirm === 'function' ? window.confirm(message) : false);
        return;
      }
      text.textContent = message;
      modal.hidden = false;
      ok.focus();
      let settled = false;
      const close = (value) => {
        if (settled) return;
        settled = true;
        document.removeEventListener('keydown', onKey);
        ok.onclick = null;
        cancel.onclick = null;
        modal.onclick = null;
        modal.hidden = true;
        resolve(value);
      };
      const onKey = (event) => {
        if (event.key === 'Escape') close(false);
        if (event.key === 'Enter') close(true);
      };
      ok.onclick = () => close(true);
      cancel.onclick = () => close(false);
      modal.onclick = (event) => { if (event.target === modal) close(false); };
      document.addEventListener('keydown', onKey);
    });
  }

  function setSaveStatus(text) {
    const node = $('#save-status');
    if (node) node.textContent = text;
  }

  function fmtTime(ts) {
    if (!ts) return '';
    const date = new Date(Number(ts) * 1000);
    if (isNaN(date.getTime())) return '';
    return date.toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' });
  }

  function getPath(obj, path) {
    return path.split('.').reduce((cur, key) => (cur == null ? undefined : cur[key]), obj);
  }

  function setPath(obj, path, value) {
    const parts = path.split('.');
    let cur = obj;
    for (let i = 0; i < parts.length - 1; i += 1) {
      const key = parts[i];
      if (cur[key] == null || typeof cur[key] !== 'object') cur[key] = {};
      cur = cur[key];
    }
    cur[parts[parts.length - 1]] = value;
  }

  function splitList(text) {
    return String(text || '')
      .split(/[\n,，、;；]+/)
      .map((item) => item.trim())
      .filter(Boolean);
  }

  function asNumber(value, fallback) {
    const num = Number(value);
    return Number.isFinite(num) ? num : (fallback == null ? 0 : fallback);
  }

  function providerName(id) {
    const found = (draft.models.providers || []).find((p) => p.id === id);
    return found ? (found.name || found.model || found.id) : (id || '');
  }

  // ------------------------------------------------------------- transport
  async function getCsrf(force) {
    if (csrfToken && !force) return csrfToken;
    try {
      const res = await fetch('/security/csrf-token', { credentials: 'same-origin' });
      if (res.ok) {
        const body = await res.json();
        csrfToken = body.csrf_token || body.token || body.csrfToken || '';
      }
    } catch (err) {
      csrfToken = '';
    }
    return csrfToken;
  }

  async function postRun(body) {
    const send = async () => fetch('/runs', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': await getCsrf(false) },
      body: JSON.stringify(body),
    });
    let res = await send();
    if (res.status === 403) {
      csrfToken = '';
      await getCsrf(true);
      res = await send();
    }
    return res;
  }

  function errorText(value, fallback) {
    let text;
    if (value == null || value === '') text = fallback || '';
    else if (typeof value === 'string') text = value;
    else if (typeof value === 'object' && value.message != null) text = errorText(value.message, fallback);
    else { try { text = JSON.stringify(value); } catch (err) { text = fallback || String(value); } }
    // The host wraps our Err message in "Plugin 'x' entry 'y' execution failed:".
    const wrap = /^Plugin '[^']*' entry '[^']*' execution failed:\s*/;
    for (let i = 0; i < 3 && wrap.test(text); i += 1) text = text.replace(wrap, '');
    return text;
  }

  async function runEntry(entryId, args, timeoutMs) {
    const res = await postRun({ plugin_id: PLUGIN_ID, entry_id: entryId, args: args || {} });
    const text = await res.text();
    if (!res.ok) {
      let message = text;
      try {
        const body = JSON.parse(text);
        const detail = body.detail || body.message || body;
        message = errorText(detail, text);
      } catch (err) { /* keep raw text */ }
      throw new Error(message || ('HTTP ' + res.status));
    }
    let record = {};
    try { record = JSON.parse(text || '{}'); } catch (err) { /* ignore */ }
    const runId = record.run_id || record.id;
    let status = record.status || 'queued';
    let last = record;
    const deadline = Date.now() + (timeoutMs || 120000);
    while ((status === 'queued' || status === 'running' || status === 'cancel_requested') && Date.now() < deadline) {
      await sleep(420);
      const poll = await fetch('/runs/' + encodeURIComponent(runId), { credentials: 'same-origin' });
      if (!poll.ok) throw new Error('读取运行状态失败（HTTP ' + poll.status + '）');
      last = await poll.json();
      status = last.status || status;
    }
    if (status !== 'succeeded') {
      throw new Error(errorText(last.message || last.error, '运行失败：' + status));
    }
    const exportRes = await fetch('/runs/' + encodeURIComponent(runId) + '/export', { credentials: 'same-origin' });
    if (!exportRes.ok) throw new Error('读取运行结果失败（HTTP ' + exportRes.status + '）');
    const exported = await exportRes.json();
    const items = exported.items || [];
    const jsonItem = items.find((item) => item && item.type === 'json');
    if (!jsonItem) return null;
    const payload = jsonItem.json;
    if (payload && typeof payload === 'object' && 'data' in payload) return payload.data;
    return payload;
  }

  // ---------------------------------------------------------- field binding
  function readField(node) {
    if (node.type === 'checkbox') return node.checked;
    if (node.dataset.type === 'list') return splitList(node.value);
    if (node.dataset.type === 'json') {
      try { return JSON.parse(node.value || 'null'); } catch (err) { return null; }
    }
    if (node.type === 'number') return asNumber(node.value, 0);
    return node.value;
  }

  function writeField(node, value) {
    if (node.type === 'checkbox') {
      node.checked = Boolean(value);
      return;
    }
    if (node.dataset.type === 'list') {
      node.value = Array.isArray(value) ? value.join('\n') : (value == null ? '' : String(value));
      return;
    }
    if (node.dataset.secret) {
      node.value = '';
      node.placeholder = value ? '已保存（留空不修改）' : (node.dataset.placeholder || '未设置');
      return;
    }
    node.value = value == null ? '' : String(value);
  }

  function applyFields() {
    $$('[data-path]').forEach((node) => writeField(node, getPath(draft, node.dataset.path)));
  }

  function collectFields(cfg) {
    $$('[data-path]').forEach((node) => {
      setPath(cfg, node.dataset.path, readField(node));
    });
  }

  // ------------------------------------------------------------- providers
  function renderProviderOptions(select, selected) {
    if (!select) return;
    const keep = selected != null ? selected : select.value;
    const list = (draft.models.providers || []).slice();
    if (!list.some((p) => p.id === 'neko')) list.unshift({ id: 'neko', name: 'NEKO 内置模型', type: 'host' });
    select.innerHTML = '<option value="">（未设置）</option>' + list
      .map((p) => `<option value="${esc(p.id)}">${esc(p.name || p.model || p.id)}（${esc(p.type || 'openai')}）</option>`)
      .join('');
    select.value = keep || '';
  }

  function renderRouting() {
    renderProviderOptions($('[data-path="models.global"]'), draft.models.global);
    renderProviderOptions($('[data-path="models.private_default"]'), draft.models.private_default);
    renderProviderOptions($('[data-path="models.group_default"]'), draft.models.group_default);
    renderProviderOptions($('#test-provider'), draft.models.global || (draft.models.providers[0] || {}).id);
  }

  function providerRow(provider) {
    const row = document.createElement('div');
    row.className = 'list-row';
    row.dataset.pid = provider.id || '';
    const hasSecret = Boolean(provider.api_key);
    row.innerHTML = `
      <input data-pf="name" placeholder="显示名称" value="${esc(provider.name || '')}">
      <select data-pf="type">
        <option value="openai"${provider.type === 'openai' ? ' selected' : ''}>OpenAI 兼容</option>
        <option value="anthropic"${provider.type === 'anthropic' ? ' selected' : ''}>Anthropic</option>
        <option value="host"${provider.type === 'host' ? ' selected' : ''}>N.E.K.O. host</option>
      </select>
      <input data-pf="base_url" placeholder="https://api.example.com/v1" value="${esc(provider.base_url || '')}">
      <input data-pf="model" placeholder="模型名 / host 别名" value="${esc(provider.model || '')}">
      <input data-pf="api_key" type="password" data-secret="1" placeholder="${hasSecret ? '已保存（留空不修改）' : 'API Key'}" value="">
      <input data-pf="max_tokens" type="number" min="16" max="32000" title="最大输出 token" value="${esc(provider.max_tokens || 800)}">
      <label class="mini-check" title="允许把图片（含引用里的图片）发给这个模型"><input data-pf="vision" type="checkbox"${provider.vision === false ? '' : ' checked'}>看图</label>
      <button class="btn small danger" data-act="provider-remove">删除</button>`;
    return row;
  }

  function collectProviders() {
    const builtin = (draft.models.providers || []).filter((p) => p.builtin || p.id === 'neko');
    const rows = $$('#providers-rows .list-row').map((row) => {
      const read = (name) => {
        const node = row.querySelector('[data-pf="' + name + '"]');
        return node ? node.value.trim() : '';
      };
      const previous = (draft.models.providers || []).find((p) => p.id === row.dataset.pid) || {};
      const visionNode = row.querySelector('[data-pf="vision"]');
      return {
        id: row.dataset.pid,
        name: read('name'),
        type: read('type') || 'openai',
        base_url: read('base_url'),
        model: read('model'),
        api_key: read('api_key'),
        temperature: previous.temperature == null ? 0.8 : previous.temperature,
        max_tokens: Math.max(16, asNumber(read('max_tokens'), 800)),
        timeout: previous.timeout == null ? 120 : previous.timeout,
        vision: visionNode ? Boolean(visionNode.checked) : previous.vision !== false,
      };
    });
    if (!builtin.length) builtin.push({ id: 'neko', name: 'NEKO 内置模型', type: 'host', model: 'chat', vision: true, builtin: true });
    return rows.concat(builtin);
  }

  function renderProviders() {
    const box = $('#providers-rows');
    box.innerHTML = '';
    const all = draft.models.providers || [];
    const builtin = all.find((p) => p.builtin || p.id === 'neko');
    if (builtin) {
      box.innerHTML = '<div class="muted" style="padding:4px 2px 8px">NEKO 内置模型由 N.E.K.O. 提供，不在这里编辑；直接在模型路由里选择「NEKO 内置模型」。</div>';
    }
    const list = all.filter((p) => !p.builtin);
    if (!list.length) {
      if (!builtin) box.innerHTML += '<div class="muted" style="padding:8px 2px">还没有模型。点「添加模型」，或从 N.E.K.O. 导入。</div>';
      return;
    }
    list.forEach((provider) => box.appendChild(providerRow(provider)));
  }

  // ------------------------------------------------------------- overrides
  function overrideRow(scope, id, providerId) {
    const row = document.createElement('div');
    row.className = 'list-row';
    row.dataset.scope = scope;
    row.innerHTML = `
      <input data-of="id" placeholder="${scope === 'private' ? 'QQ 号' : '群号'}" value="${esc(id === '__new' ? '' : id)}">
      <select data-of="provider"></select>
      <button class="btn small danger" data-act="override-remove">删除</button>`;
    const select = row.querySelector('select');
    select.innerHTML = '<option value="">（跟随默认）</option>' + (draft.models.providers || [])
      .map((p) => `<option value="${esc(p.id)}">${esc(p.name || p.model || p.id)}</option>`).join('');
    select.value = providerId || '';
    return row;
  }

  function renderOverrides() {
    [['private', '#private-overrides'], ['group', '#group-overrides']].forEach(([scope, selector]) => {
      const box = $(selector);
      box.innerHTML = '';
      const map = draft.models[scope + '_overrides'] || {};
      Object.entries(map).forEach(([id, pid]) => box.appendChild(overrideRow(scope, id, pid)));
    });
  }

  function addOverride(scope) {
    const key = scope + '_overrides';
    draft.models[key] = draft.models[key] || {};
    let index = 1;
    let id = '__new';
    while (draft.models[key][id]) id = '__new' + (index += 1);
    draft.models[key][id] = '';
    renderOverrides();
  }

  function collectOverrides(cfg) {
    [['private', '#private-overrides'], ['group', '#group-overrides']].forEach(([scope, selector]) => {
      const map = {};
      $$(selector + ' .list-row').forEach((row) => {
        const id = row.querySelector('[data-of="id"]').value.trim();
        const pid = row.querySelector('[data-of="provider"]').value;
        if (id && !map[id]) map[id] = pid;
      });
      cfg.models[scope + '_overrides'] = map;
    });
  }

  // -------------------------------------------------------------- policies
  function policyRow(groupId, policy) {
    const row = document.createElement('div');
    row.className = 'list-row';
    row.dataset.gid = groupId;
    const p = policy || {};
    row.innerHTML = `
      <input data-pof="id" placeholder="群号" value="${esc(groupId === '__new' ? '' : groupId)}">
      <label class="switch" style="padding:0"><input type="checkbox" data-pof="enabled"${p.enabled !== false ? ' checked' : ''}><span class="track"></span></label>
      <input data-pof="max_per_hour" type="number" title="每小时上限，0=不限，-1=禁止" value="${esc(p.max_per_hour == null ? 2 : p.max_per_hour)}">
      <input data-pof="max_per_day" type="number" title="每天上限" value="${esc(p.max_per_day == null ? 6 : p.max_per_day)}">
      <input data-pof="min_interval_min" type="number" title="最小间隔分钟" value="${esc(p.min_interval_min == null ? 30 : p.min_interval_min)}">
      <input data-pof="chance" type="number" title="该群插话概率 %" value="${esc(p.chance == null ? '' : p.chance)}">
      <button class="btn small danger" data-act="policy-remove">删除</button>`;
    return row;
  }

  function renderPolicies() {
    const box = $('#proactive-groups');
    box.innerHTML = '';
    const groups = draft.proactive.groups || {};
    const entries = Object.entries(groups);
    if (!entries.length) {
      box.innerHTML = '<div class="muted" style="padding:8px 2px">还没有单独的群设置，所有群使用上面的默认值。</div>';
      return;
    }
    entries.forEach(([gid, policy]) => box.appendChild(policyRow(gid, policy)));
  }

  function addPolicy() {
    draft.proactive.groups = draft.proactive.groups || {};
    let id = '__new';
    let index = 1;
    while (draft.proactive.groups[id]) id = '__new' + (index += 1);
    draft.proactive.groups[id] = { enabled: true, max_per_hour: 2, max_per_day: 6, min_interval_min: 30, chance: '' };
    renderPolicies();
  }

  function collectPolicies(cfg) {
    const groups = {};
    $$('#proactive-groups .list-row').forEach((row) => {
      const gid = row.querySelector('[data-pof="id"]').value.trim();
      if (!gid || groups[gid]) return;
      groups[gid] = {
        enabled: row.querySelector('[data-pof="enabled"]').checked,
        max_per_hour: asNumber(row.querySelector('[data-pof="max_per_hour"]').value, 2),
        max_per_day: asNumber(row.querySelector('[data-pof="max_per_day"]').value, 6),
        min_interval_min: asNumber(row.querySelector('[data-pof="min_interval_min"]').value, 30),
        chance: row.querySelector('[data-pof="chance"]').value === ''
          ? '' : asNumber(row.querySelector('[data-pof="chance"]').value, 0),
      };
    });
    cfg.proactive.groups = groups;
  }

  // ---------------------------------------------------------------- favors
  function trustText(row) {
    const manual = Number(row.trust_manual) || 0;
    const source = String(row.trust_source || '');
    if (row.trust == null || !source || source === 'uncached') return '—';
    const score = Math.round((Number(row.trust) || 0) * 100);
    let note = '';
    if (row.trust_owner || source === 'owner') note = '（主人 · 满格）';
    else if (source.indexOf('默认') === 0 || source === 'default') note = '（默认）';
    else if (source === 'pending') note = '（默认）';
    else if (source === 'unreachable') note = '（主线暂不可用）';
    else if (manual) note = '（手动 ' + (manual > 0 ? '+' : '') + manual.toFixed(2) + '）';
    return score + '% ' + (row.trust_band || '') + note;
  }

  function renderTrustRows() {
    const box = $('#trust-rows');
    if (!box) return;
    const rows = (S && S.trust && S.trust.accounts) || [];
    if (!rows.length) {
      box.innerHTML = '<div class="muted">还没有信任记录。私聊 bot 或在群里艾特它一次，就会自动登记。</div>';
      return;
    }
    const caps = (S && S.config && S.config.favor && S.config.favor.trust_caps) || {};
    if (!trustExpanded) {
      box.innerHTML = '<button class="btn small" data-act="trust-toggle">展开列表（' + rows.length + '）</button>';
      return;
    }
    const table = document.createElement('table');
    table.innerHTML = '<thead><tr><th>QQ</th><th>昵称</th><th>信任度</th><th>来源</th><th>好感上限</th><th></th></tr></thead>';
    const tbody = document.createElement('tbody');
    rows.slice(0, favorVisible).forEach((row) => {
      const tr = document.createElement('tr');
      const score = Math.round((Number(row.score) || 0) * 100);
      const band = row.band || '';
      const cap = row.owner ? (caps.high != null ? caps.high : 100)
        : (band.indexOf('高') === 0 ? (caps.high != null ? caps.high : 100)
          : band.indexOf('低') === 0 ? (caps.low != null ? caps.low : 40)
            : (caps.medium != null ? caps.medium : 70));
      let source = '默认';
      if (row.owner || row.source === 'owner') source = '主人 · 满格';
      else if (String(row.source || '').indexOf('mainline') === 0) source = '主线';
      else if (String(row.source || '').indexOf('默认') === 0) source = '默认';
      tr.innerHTML = `
        <td class="mono">${esc(row.qq)}</td>
        <td>${esc(row.name || '—')}</td>
        <td>${score}% <span class="muted">${esc(band)}</span></td>
        <td class="muted">${esc(source)}</td>
        <td>${esc(cap)}</td>
        <td><button class="btn small" data-act="trust-row-edit" data-qq="${esc(row.qq)}">修改</button></td>`;
      tbody.appendChild(tr);
    });
    table.appendChild(tbody);
    box.innerHTML = '';
    box.appendChild(table);
    const footer = document.createElement('div');
    footer.className = 'row list-footer';
    footer.style.marginTop = '8px';
    const more = document.createElement('button');
    more.className = 'btn small';
    more.dataset.act = 'trust-more';
    more.textContent = '继续展开（+' + Math.min(10, Math.max(0, rows.length - trustVisible)) + '）';
    more.disabled = rows.length <= trustVisible;
    footer.appendChild(more);
    const fold = document.createElement('button');
    fold.className = 'btn small ghost';
    fold.dataset.act = 'trust-toggle';
    fold.textContent = '收起列表';
    footer.appendChild(fold);
    box.appendChild(footer);
  }

  function renderFavors() {
    const box = $('#favors-rows');
    if (!box) return;
    const rows = (S && S.favors) || [];
    if (!rows.length) {
      box.innerHTML = '<div class="muted">还没有好感度记录。和机器人聊几句，或在上方手动增减。</div>';
      return;
    }
    if (!favorsExpanded) {
      box.innerHTML = '<button class="btn small" data-act="favors-toggle">展开列表（' + rows.length + '）</button>';
      return;
    }
    const table = document.createElement('table');
    table.innerHTML = '<thead><tr><th>QQ</th><th>昵称</th><th>好感度</th><th>信任度</th><th>综合分</th><th>档位</th><th>回复策略</th><th>上限</th><th>锁定</th><th>今日变化</th><th>更新时间</th><th></th></tr></thead>';
    const tbody = document.createElement('tbody');
    rows.slice(0, favorVisible).forEach((row) => {
      const tr = document.createElement('tr');
      const value = Math.round((Number(row.value) || 0) * 10) / 10;
      const gain = Number(row.daily_gain) || 0;
      const loss = Number(row.daily_loss) || 0;
      const dailyText = gain || loss ? `+${gain.toFixed(1)} / -${loss.toFixed(1)}` : '—';
      tr.innerHTML = `
        <td class="mono">${esc(row.qq)}</td>
        <td>${esc(row.name || '—')}</td>
        <td><input type="number" step="0.1" style="width:90px" value="${esc(value)}"></td>
        <td class="muted">${esc(trustText(row))}</td>
        <td>${row.composite != null ? esc(Math.round(row.composite)) : '—'}</td>
        <td>${esc(row.composite_band || '—')}</td>
        <td class="muted">${esc(row.composite_guidance || '—')}</td>
        <td class="muted">${esc(row.favor_cap != null ? Math.round(row.favor_cap) : '—')}</td>
        <td><button class="btn small ${row.locked ? 'active' : ''}" data-act="favor-lock" data-qq="${esc(row.qq)}" data-locked="${row.locked ? '1' : '0'}">${row.locked ? '已锁定' : '锁定'}</button></td>
        <td class="muted">${esc(dailyText)}</td>
        <td class="muted">${esc(fmtTime(row.updated))}</td>
        <td><button class="btn small" data-act="favor-save">保存</button></td>`;
      tbody.appendChild(tr);
    });
    table.appendChild(tbody);
    box.innerHTML = '';
    box.appendChild(table);
    const footer = document.createElement('div');
    footer.className = 'row list-footer';
    footer.style.marginTop = '8px';
    const more = document.createElement('button');
    more.className = 'btn small';
    more.dataset.act = 'favors-more';
    more.textContent = '继续展开（+' + Math.min(10, Math.max(0, rows.length - favorVisible)) + '）';
    more.disabled = rows.length <= favorVisible;
    footer.appendChild(more);
    const fold = document.createElement('button');
    fold.className = 'btn small ghost';
    fold.dataset.act = 'favors-toggle';
    fold.textContent = '收起列表';
    footer.appendChild(fold);
    box.appendChild(footer);
  }

  // ------------------------------------------------------- behavior rules
  const RULE_SCOPES = [['receive', '收到信息时'], ['send', '发送前']];
  const RULE_LEVELS = [['must', '必须'], ['may', '可以'], ['avoid', '最好不要'], ['never', '严禁']];

  function ruleRow(rule) {
    const row = document.createElement('div');
    row.className = 'list-row rule-row';
    row.dataset.rid = rule.id || '';
    const scopeOptions = RULE_SCOPES.map(([value, label]) =>
      `<option value="${value}"${rule.scope === value ? ' selected' : ''}>${label}</option>`).join('');
    const levelOptions = RULE_LEVELS.map(([value, label]) =>
      `<option value="${value}"${rule.level === value ? ' selected' : ''}>${label}</option>`).join('');
    row.innerHTML = `
      <select data-rf="scope" style="width:125px">${scopeOptions}</select>
      <select data-rf="level" style="width:115px">${levelOptions}</select>
      <input data-rf="text" value="${esc(rule.text || '')}" placeholder="规则内容" style="flex:1">
      <button class="btn small danger" data-act="rule-remove">删除</button>`;
    return row;
  }

  function renderRules() {
    const box = $('#rules-rows');
    if (!box) return;
    const rules = (draft.persona && draft.persona.rules) || [];
    box.innerHTML = '';
    if (!rules.length) {
      box.innerHTML = '<div class="muted">还没有行为准则。添加一条“发送前 / 严禁”试试。</div>';
      return;
    }
    rules.forEach((rule) => box.appendChild(ruleRow(rule)));
  }

  function collectRules(cfg) {
    cfg.persona = cfg.persona || {};
    const rules = [];
    $$('#rules-rows .rule-row').forEach((row) => {
      const read = (name) => {
        const node = row.querySelector('[data-rf="' + name + '"]');
        return node ? node.value.trim() : '';
      };
      const text = read('text');
      if (!text) return;
      rules.push({
        id: row.dataset.rid || ('r' + Date.now() + Math.floor(Math.random() * 1000)),
        scope: read('scope') || 'send',
        level: read('level') || 'must',
        text: text,
      });
    });
    cfg.persona.rules = rules;
  }

  // ------------------------------------------------------------- blacklist
  function renderBlacklist() {
    const box = $('#blacklist-rows');
    if (!box) return;
    const data = (S && S.blacklist) || {};
    const rows = data.accounts || [];
    if (!rows.length) {
      box.innerHTML = '<div class="muted">小黑屋是空的。</div>';
      return;
    }
    box.innerHTML = rows.map((row) => {
      const records = (row.records || []).map((rec, index) =>
        `<div class="dep-entry"><span>${esc(fmtTime(rec.ts))} · ${esc(rec.by === 'manual' ? '手动' : '模型')}</span>`
        + `<span>${esc(rec.reason)}</span>`
        + `<button class="btn small danger" data-act="bl-delete" data-qq="${esc(row.qq)}" data-index="${index}">删除</button></div>`
      ).join('');
      return `<div class="dep-user">
        <div class="dep-head">
          <span class="mono">${esc(row.qq)}</span>
          <span>${esc(row.name || '—')}</span>
          <span class="${row.blocked ? 'bad' : 'muted'}">${row.blocked ? '已拦截' : '未拦截'} · ${row.count}/${esc(data.threshold || 3)} 次</span>
          <button class="btn small" data-act="bl-clear" data-qq="${esc(row.qq)}">清空</button>
        </div>
        ${records || '<div class="muted">没有可显示的记录</div>'}
      </div>`;
    }).join('');
  }

  async function actBlacklistAdd(button) {
    const qq = ($('#bl-qq') || {}).value ? $('#bl-qq').value.trim() : '';
    const reason = ($('#bl-reason') || {}).value ? $('#bl-reason').value.trim() : '';
    if (!qq || !reason) { toast('QQ 和理由都要填', 'err'); return; }
    try {
      await runEntry('blacklist_add', { qq: qq, reason: reason }, 30000);
      $('#bl-qq').value = '';
      $('#bl-reason').value = '';
      toast('已记一次 ' + qq, 'ok');
      await loadState(false);
    } catch (err) {
      toast('记录失败：' + err.message, 'err');
    }
  }

  async function actBlacklistDelete(button) {
    const qq = button.dataset.qq;
    const index = Number(button.dataset.index);
    if (!(await askConfirm('删除 ' + qq + ' 的这条记录吗？'))) return;
    try {
      await runEntry('blacklist_delete', { qq: qq, index: index }, 30000);
      toast('已删除', 'ok');
      await loadState(false);
    } catch (err) {
      toast('删除失败：' + err.message, 'err');
    }
  }

  async function actBlacklistClear(button) {
    const qq = button.dataset.qq;
    if (!(await askConfirm('清空 ' + qq + ' 的全部小黑屋记录并解除拦截？'))) return;
    try {
      await runEntry('blacklist_clear', { qq: qq }, 30000);
      toast('已清空 ' + qq, 'ok');
      await loadState(false);
    } catch (err) {
      toast('清空失败：' + err.message, 'err');
    }
  }

  // ------------------------------------------------------------ dependency
  let OPEN_DEP = [];

  function renderDependencies() {
    const box = $('#dependencies-rows');
    if (!box) return;
    const rows = (S && S.dependencies) || [];
    if (!rows.length) {
      box.innerHTML = '<div class="muted">还没有依赖度记录。等聊天模型给出第一段带理由的判断后，这里会出现。</div>';
      return;
    }
    const table = document.createElement('table');
    table.innerHTML = '<thead><tr><th>QQ</th><th>昵称</th><th>依赖度</th><th>判定</th><th>更新时间</th><th></th></tr></thead>';
    const tbody = document.createElement('tbody');
    rows.forEach((row) => {
      const tr = document.createElement('tr');
      const open = OPEN_DEP.includes(row.qq);
      tr.innerHTML = `
        <td class="mono">${esc(row.qq)}</td>
        <td>${esc(row.name || '—')}</td>
        <td><input type="number" min="0" step="1" style="width:90px" value="${esc(Math.round(Number(row.score) || 0))}"></td>
        <td>${esc(row.band || '正常')}${row.pending ? ' · 待提醒' : ''}</td>
        <td class="muted">${esc(fmtTime(row.updated))}</td>
        <td>
          <button class="btn small" data-act="dependency-save">保存</button>
          <button class="btn small" data-act="dependency-lock" data-qq="${esc(row.qq)}" data-locked="${row.locked ? '1' : '0'}">${row.locked ? '解锁' : '锁定'}</button>
          <button class="btn small" data-act="dependency-entries" data-qq="${esc(row.qq)}">${open ? '收起' : '记录'}</button>
        </td>`;
      tbody.appendChild(tr);
      if (open) {
        const detail = document.createElement('tr');
        const entries = (row.entries || []).slice(0, 40);
        const lines = entries.length
          ? entries.map((item) => `<div class="dep-entry"><span class="mono">${esc(fmtTime(item.ts))}</span>
              <b>${item.delta > 0 ? '+' : ''}${esc(item.delta)}</b>
              <span>${esc(item.reason || '未说明理由')}</span>
              <span class="muted">${esc(item.chat_type === 'group' ? '群 ' + item.chat_id : '私聊 ' + item.chat_id)}</span></div>`).join('')
          : '<div class="muted">暂时没有记录。</div>';
        detail.innerHTML = `<td colspan="6" class="dep-detail">${lines}</td>`;
        tbody.appendChild(detail);
      }
    });
    table.appendChild(tbody);
    box.innerHTML = '';
    box.appendChild(table);
  }

  // ---------------------------------------------------------------- chats
  let CHATS = [];
  let ACTIVE_CHAT = null;
  let CHAT_TIMER = null;
  let CHAT_LIST_TIMER = null;
  let CHAT_LAST_KEY = '';
  let CHAT_BUSY = false;

  function clip(value, max) {
    const raw = String(value == null ? '' : value).replace(/\s+/g, ' ').trim();
    return raw.length > max ? raw.slice(0, max - 1) + '…' : raw;
  }

  function chatLabel(chat) {
    return (chat.chat_type === 'group' ? '群 ' : '私聊 ') + chat.chat_id;
  }

  function sameChat(chat) {
    return ACTIVE_CHAT && chat.chat_type === ACTIVE_CHAT.chat_type
      && String(chat.chat_id) === String(ACTIVE_CHAT.chat_id);
  }

  async function loadChats(silent) {
    const box = $('#chat-list');
    if (box && !CHATS.length) box.innerHTML = '<p class="muted">读取中…</p>';
    try {
      const data = await runEntry('chat_overview', { limit: 60 }, 60000);
      CHATS = data.chats || [];
      renderChats();
    } catch (err) {
      if (box && !silent) box.innerHTML = '<p class="muted">读取失败：' + esc(err.message) + '</p>';
    }
  }

  function renderChats() {
    const box = $('#chat-list');
    if (!box) return;
    if (!CHATS.length) {
      box.innerHTML = '<p class="muted">还没有聊天记录。等有人私聊或在群里叫机器人。</p>';
      return;
    }
    box.innerHTML = '';
    CHATS.forEach((chat) => {
      const item = document.createElement('button');
      item.className = 'chat-item' + (sameChat(chat) ? ' active' : '');
      item.innerHTML = `
        <div class="chat-item-top"><b>${esc(chatLabel(chat))}</b><span class="muted">${esc(fmtTime(chat.last_ts))}</span></div>
        <div class="chat-item-sub">收到 ${esc(chat.user_count)} · 回复 ${esc(chat.bot_count)}</div>
        <div class="chat-item-last">${esc(clip(chat.last_bot || chat.last_user || '', 52))}</div>`;
      item.addEventListener('click', () => openChat(chat.chat_type, chat.chat_id));
      box.appendChild(item);
    });
  }

  function chatRowKey(rows) {
    if (!rows.length) return '0';
    const last = rows[rows.length - 1];
    return rows.length + '|' + (last.id == null ? '' : last.id) + '|' + (last.ts || '');
  }

  function dayLabel(ts) {
    const d = new Date(Number(ts || 0) * 1000);
    if (!ts || Number.isNaN(d.getTime())) return '未知日期';
    const now = new Date();
    const same = (a, b) => a.getFullYear() === b.getFullYear() && a.getMonth() === b.getMonth() && a.getDate() === b.getDate();
    if (same(d, now)) return '今天';
    const y = new Date(now.getTime() - 86400000);
    if (same(d, y)) return '昨天';
    return (d.getMonth() + 1) + '月' + d.getDate() + '日';
  }

  function renderChatRows(rows) {
    const log = $('#chat-detail');
    if (!log) return;
    log.innerHTML = '';
    if (!rows.length) {
      log.innerHTML = '<p class="muted">这个会话还没有可显示的消息。</p>';
      return;
    }
    let lastDay = '';
    rows.forEach((row) => {
      const day = dayLabel(row.ts);
      if (day !== lastDay) {
        lastDay = day;
        const sep = document.createElement('div');
        sep.className = 'day-sep';
        sep.textContent = day;
        log.appendChild(sep);
      }
      const node = document.createElement('div');
      node.className = 'msg ' + (row.role === 'assistant' ? 'bot' : 'user');
      const who = row.role === 'assistant' ? (S && S.persona && S.persona.name) || '机器人' : (row.name || row.qq || '对方');
      node.innerHTML = `<div class="msg-head"><b>${esc(who)}</b><span>${esc(fmtTime(row.ts))}</span></div><div class="msg-body">${esc(row.text)}</div>`;
      log.appendChild(node);
    });
  }

  async function loadChatMessages(initial) {
    if (!ACTIVE_CHAT || CHAT_BUSY) return;
    const head = $('#chat-pane-head');
    const log = $('#chat-detail');
    if (!head || !log) return;
    CHAT_BUSY = true;
    try {
      const data = await runEntry('chat_messages', {
        chat_type: ACTIVE_CHAT.chat_type,
        chat_id: String(ACTIVE_CHAT.chat_id),
        limit: 200,
      }, 60000);
      const rows = data.rows || [];
      const key = chatRowKey(rows);
      const label = chatLabel(ACTIVE_CHAT);
      if (!initial && key === CHAT_LAST_KEY) {
        head.textContent = label + ' · ' + rows.length + ' 条 · 实时';
        return;
      }
      const nearBottom = initial || (log.scrollHeight - log.scrollTop - log.clientHeight < 80);
      const keepTop = initial ? 0 : log.scrollTop;
      CHAT_LAST_KEY = key;
      renderChatRows(rows);
      log.scrollTop = nearBottom ? log.scrollHeight : keepTop;
      head.textContent = label + ' · ' + rows.length + ' 条 · 实时';
    } catch (err) {
      if (initial) {
        head.textContent = chatLabel(ACTIVE_CHAT);
        log.innerHTML = '<p class="muted">读取失败：' + esc(err.message) + '</p>';
      }
    } finally {
      CHAT_BUSY = false;
    }
  }

  function stopChatTimers() {
    if (CHAT_TIMER) clearInterval(CHAT_TIMER);
    if (CHAT_LIST_TIMER) clearInterval(CHAT_LIST_TIMER);
    CHAT_TIMER = null;
    CHAT_LIST_TIMER = null;
  }

  function startChatTimers() {
    stopChatTimers();
    CHAT_TIMER = setInterval(() => {
      if (document.visibilityState === 'visible') loadChatMessages(false);
    }, 4000);
    CHAT_LIST_TIMER = setInterval(() => {
      if (document.visibilityState === 'visible') loadChats(true);
    }, 12000);
  }

  async function openChat(chatType, chatId) {
    ACTIVE_CHAT = { chat_type: chatType, chat_id: chatId };
    CHAT_LAST_KEY = '';
    renderChats();
    const head = $('#chat-pane-head');
    const log = $('#chat-detail');
    if (!head || !log) return;
    head.textContent = chatLabel(ACTIVE_CHAT) + ' · 读取中…';
    log.innerHTML = '<p class="muted">读取中…</p>';
    await loadChatMessages(true);
    startChatTimers();
  }

  // ---------------------------------------------------------------- image
  let IMAGE_META = null;
  let IMAGE_PRESETS = [];

  function quotaTotal(limit) {
    const n = Number(limit) || 0;
    if (n < 0) return '暂停';
    if (n === 0) return '不限';
    return String(n);
  }

  function quotaRows(items, act, labelSuffix) {
    return (items || []).map((q) => `
      <div class="quota-row">
        <span>${esc(q.label)}</span>
        <b>${Number(q.used) || 0}/${quotaTotal(q.limit)}</b>
        <button class="btn small" data-act="${act}" data-window="${esc(q.key)}" data-label="${esc(q.label)}">重置这项</button>
      </div>`).join('');
  }

  function quotaText(meta) {
    const quota = (meta && meta.quota) || [];
    return quota.map((q) => `${q.label} ${Number(q.used) || 0}/${quotaTotal(q.limit)}`).join(' · ');
  }

  function renderReplyQuota(rq) {
    const data = rq || {};
    const items = data.windows || [];
    const hint = $('#reply-quota-usage');
    if (hint) {
      const summary = items.map((q) => `${q.label} ${Number(q.used) || 0}/${quotaTotal(q.limit)}`).join(' · ');
      hint.textContent = (summary || '回复额度未启用或未读取到') + (data.reason ? '（' + data.reason + '）' : '');
    }
    const box = $('#reply-quota-resets');
    if (box) box.innerHTML = data.enabled ? quotaRows(items, 'reply-reset-window') : '';
  }

  function renderImageTab() {
    if (!draft) return;
    const sel = $('#image-provider');
    if (sel) {
      const providers = (draft.models && draft.models.providers) || [];
      const current = getPath(draft, 'image.provider_id') || '';
      sel.innerHTML = '<option value="">跟随全局</option>' + providers
        .filter((p) => p && p.id)
        .map((p) => `<option value="${esc(p.id)}">${esc(p.name || p.id)}</option>`).join('');
      sel.value = current;
    }
    const quota = $('#image-quota');
    if (quota) quota.textContent = IMAGE_META ? quotaText(IMAGE_META) : '';
    const detail = $('#image-quota-detail');
    if (detail) detail.innerHTML = IMAGE_META ? quotaRows(IMAGE_META.quota || [], 'image-reset-window') : '';
  }

  function renderPresets() {
    const box = $('#image-presets');
    if (!box) return;
    if (!IMAGE_PRESETS.length) {
      box.innerHTML = '<p class="muted">还没有导入预设词库。</p>';
      return;
    }
    box.innerHTML = IMAGE_PRESETS.map((p) => `
      <div class="preset-row">
        <b>${esc(p.name)}</b>
        <span class="muted">${esc((p.aliases || []).join(' / '))}</span>
      </div>`).join('');
  }

  async function loadImageMeta() {
    renderImageTab();
    try {
      const status = await runEntry('image_status', {}, 30000);
      IMAGE_META = status;
      renderImageTab();
    } catch (err) { /* keep the rest usable */ }
    try {
      const presets = await runEntry('image_presets', {}, 30000);
      IMAGE_PRESETS = presets.presets || [];
      renderPresets();
    } catch (err) {
      const box = $('#image-presets');
      if (box) box.innerHTML = '<p class="muted">读取预设失败：' + esc(err.message) + '</p>';
    }
  }

  async function actImageTest(button) {
    const input = $('#image-test-prompt');
    const prompt = input ? input.value.trim() : '';
    if (!prompt) { toast('先写一句想画什么', 'err'); return; }
    const old = button.textContent;
    button.disabled = true;
    button.textContent = '画图中…';
    const box = $('#image-result');
    try {
      const data = await runEntry('image_test', { prompt }, 250000);
      IMAGE_META = Object.assign({}, IMAGE_META, { quota: data.quota });
      renderImageTab();
      if (box) {
        box.style.display = 'block';
        box.textContent = '已生成：' + data.path + '\n模型：' + data.model + '\n提示词：' + data.prompt;
      }
      toast('画好了', 'ok');
    } catch (err) {
      if (box) {
        box.style.display = 'block';
        box.textContent = '试画失败：' + err.message;
      }
      toast('试画失败：' + err.message, 'err');
    } finally {
      button.disabled = false;
      button.textContent = old;
    }
  }

  async function actResetQuota(button, entry, label, window) {
    const scope = window ? '「' + label + '」这一项' : label;
    if (!(await askConfirm('确定把' + scope + '的计数清零吗？只影响限速，不删除记录。'))) return;
    const old = button.textContent;
    button.disabled = true;
    button.textContent = '重置中…';
    try {
      const data = await runEntry(entry, window ? { window: window } : {}, 30000);
      if (entry === 'image_reset_quota' && data.quota) {
        IMAGE_META = Object.assign({}, IMAGE_META, { quota: data.quota });
        renderImageTab();
      }
      await loadState(true);
      toast(scope + '已重置', 'ok');
    } catch (err) {
      toast('重置失败：' + err.message, 'err');
    } finally {
      button.disabled = false;
      button.textContent = old;
    }
  }

  // ---------------------------------------------------------------- status
  function text(id, value) {
    const node = document.getElementById(id);
    if (node) node.textContent = value == null ? '—' : String(value);
  }

  function renderStatus() {
    if (!S) return;
    const ob = S.onebot || {};
    const bot = S.bot || {};
    const mood = S.mood || {};
    const models = S.models || {};
    const providers = models.providers || [];

    text('side-conn', ob.connected ? '在线' : '离线');
    text('side-models', providers.length + ' 个');
    text('side-mood', (mood.value != null ? Math.round(mood.value) : '—') + ' ' + (mood.label || ''));

    const dot = $('#conn-dot');
    if (dot) dot.className = 'dot ' + (ob.connected ? 'on' : 'off');
    text('conn-text', ob.connected ? ('在线' + (ob.nickname ? ' · ' + ob.nickname : '')) : '离线');
    text('conn-detail', [ob.url, ob.hint || ob.last_error].filter(Boolean).join(' · '));
    const badge = $('#conn-badge');
    if (badge) badge.className = 'badge ' + (ob.connected ? 'ok' : 'bad');

    text('kpi-conn', ob.connected ? (ob.nickname || '在线') : '离线');
    text('kpi-msg', (bot.received || 0) + ' / ' + (bot.replied || 0));
    text('kpi-mood', (mood.value != null ? Math.round(mood.value) : '—') + ' ' + (mood.label || ''));
    const qzone = S.qzone || {};
    const bili = S.bili || {};
    text('kpi-social', (qzone.posted_today || 0) + ' / ' + (bili.runs_today || 0));
    const mail = S.mail || {};
    text('kpi-mail', (mail.read_today || 0) + ' 封');

    text('data-dir', S.data_dir || '—');
    text('adv-onebot', ob.connected
      ? '已连接 · ' + (ob.nickname || ob.self_id || '') + ' · ' + (ob.url || '')
      : '未连接 · ' + (ob.hint || ob.last_error || '等待 NapCat / OneBot') + ' · ' + (ob.url || ''));

    const dump = $('#config-dump');
    if (dump) dump.textContent = JSON.stringify(S.config || {}, null, 2);

    const slider = $('#mood-slider');
    if (slider && mood.value != null && document.activeElement !== slider) slider.value = Math.round(mood.value);
    text('mood-value', mood.value != null ? Math.round(mood.value) : '—');

    renderRecent('recent-qzone', qzoneItem, qzone.recent);
    renderRecent('qzone-recent', qzoneItem, qzone.recent);
    renderRecent('recent-bili', biliItem, bili.recent);
    renderRecent('bili-recent', biliItem, bili.recent);
    renderRecent('recent-mail', mailItem, mail.recent);
    renderRecent('mail-recent', mailItem, mail.recent);
    renderMailLimits(mail);
    renderReportLast(S.report || {});
    renderReplyQuota(S.reply_quota || {});
    if (S.memory_compress) renderCompressStatus(S.memory_compress);

    const hint = $('#models-hint');
    if (hint) hint.textContent = providers.length ? ('共 ' + providers.length + ' 个模型') : '还没有配置模型';

    renderSnowLuma(S.snowluma || {});
    renderImageTab();
  }

  function renderSnowLuma(sl) {
    const dirInput = $('#sl-dir');
    if (dirInput && document.activeElement !== dirInput && !dirInput.value) dirInput.value = sl.dir || '';
    const running = !!sl.running;
    const installed = !!sl.installed;
    text('sl-text', !installed ? '未安装' : (running ? '已运行' : '已安装 · 未启动'));
    const dot = $('#sl-dot');
    if (dot) dot.className = 'dot ' + (running ? 'on' : 'off');
    const badge = $('#sl-badge');
    if (badge) badge.className = 'badge ' + (running ? 'ok' : (installed ? 'warn' : 'bad'));
    const bits = [];
    if (installed) bits.push('v' + (sl.version || '?'));
    if (running && sl.webui_url) bits.push('控制台 ' + sl.webui_url);
    if (sl.pid) bits.push('PID ' + sl.pid);
    const endpoint = sl.endpoint || {};
    if (endpoint.ws_url) bits.push('OneBot ' + endpoint.ws_url);
    else if (installed) bits.push(endpoint.reason || '还没有读到 OneBot 地址');
    if (!installed && sl.reason) bits.push(sl.reason);
    text('sl-detail', bits.join(' · '));
    const log = $('#sl-log');
    if (log && !log.dataset.manual) {
      if (installed && sl.log) {
        log.style.display = 'block';
        log.textContent = sl.log;
      } else {
        log.style.display = 'none';
      }
    }
  }

  function renderMailLimits(mail) {
    const note = $('#mail-limit-note');
    if (!note) return;
    const gate = mail.limits || {};
    const detail = gate.detail || {};
    const parts = ['10m', '1h', '5h', '1d'].map((key) => {
      const item = detail[key] || {};
      const limit = item.limit == null ? 0 : item.limit;
      const label = limit === 0 ? '不限' : (limit === -1 ? '禁止' : limit + ' 封');
      return key + '：' + (item.used || 0) + ' / ' + label;
    });
    note.className = 'notice ' + (gate.allowed === false ? 'warn' : 'info');
    note.textContent = (gate.allowed === false ? '当前被限速（' + (gate.blocked_by || '') + '），暂停读取。' : '当前允许读取。')
      + ' ' + parts.join('　');
  }

  function qzoneItem(row) {
    return '<div class="feed"><div class="meta">' + esc(fmtTime(row.ts)) + (row.tid ? ' · tid ' + esc(row.tid) : '')
      + '</div><div class="text">' + esc(row.content) + '</div></div>';
  }

  function biliItem(row) {
    return '<div class="feed"><div class="meta">' + esc(fmtTime(row.ts)) + ' · ' + esc(row.action)
      + (row.bvid ? ' · ' + esc(row.bvid) : '') + '</div><div class="text">' + esc(row.detail) + '</div></div>';
  }

  function mailItem(row) {
    return '<div class="feed"><div class="meta">' + esc(fmtTime(row.ts)) + ' · ' + esc(row.sender || '')
      + (row.replied ? ' · 已回复' : '') + '</div><div class="text">' + esc(row.subject || '(无标题)') + '</div></div>';
  }

  function renderRecent(targetId, fn, rows) {
    const target = document.getElementById(targetId);
    if (!target) return;
    if (!rows || !rows.length) {
      target.className = 'muted';
      target.textContent = '暂无';
      return;
    }
    target.className = '';
    target.innerHTML = rows.map(fn).join('');
  }

  // ----------------------------------------------------------------- load
  async function loadState(announce) {
    setSaveStatus('读取中…');
    try {
      const state = await runEntry('ui_state', {}, 60000);
      S = state;
      draft = JSON.parse(JSON.stringify(state.config || {}));
      renderRouting();
      applyFields();
      renderProviders();
      renderOverrides();
      renderPolicies();
      renderRules();
      renderBlacklist();
      renderStatus();
      renderFavors();
      renderTrustRows();
      renderDependencies();
      if (S && S.trust) {
        const cached = Object.keys(S.trust.cached || {}).length;
        text('trust-status', (S.trust.enabled ? '已启用' : '已停用') + ' · 已缓存 ' + cached + ' 人');
      }
      setSaveStatus('已加载 ' + new Date().toLocaleTimeString('zh-CN'));
      if (announce) toast('状态已刷新', 'ok');
    } catch (err) {
      setSaveStatus('加载失败');
      toast('读取设置失败：' + err.message, 'err');
    }
  }

  // ----------------------------------------------------------------- save
  function collectConfig() {
    const cfg = JSON.parse(JSON.stringify(draft));
    collectFields(cfg);
    cfg.models = cfg.models || {};
    cfg.models.providers = collectProviders();
    collectOverrides(cfg);
    collectPolicies(cfg);
    collectRules(cfg);
    return cfg;
  }

  async function saveConfig() {
    if (busy) return;
    busy = true;
    setSaveStatus('保存中…');
    try {
      const payload = collectConfig();
      const result = await runEntry('save_config', { config: payload }, 90000);
      S.config = (result && result.config) || payload;
      draft = JSON.parse(JSON.stringify(S.config));
      renderRouting();
      applyFields();
      renderProviders();
      renderOverrides();
      renderPolicies();
      renderRules();
      renderBlacklist();
      renderStatus();
      setSaveStatus('已保存 ' + new Date().toLocaleTimeString('zh-CN'));
      toast('设置已保存', 'ok');
    } catch (err) {
      setSaveStatus('保存失败');
      toast('保存失败：' + err.message, 'err');
    } finally {
      busy = false;
    }
  }

  async function resetConfig() {
    if (!(await askConfirm('确定恢复全部默认设置吗？模型列表、Cookie、授权码都会被清空（聊天记录与记忆保留）。'))) return;
    if (busy) return;
    busy = true;
    setSaveStatus('恢复中…');
    try {
      const result = await runEntry('reset_config', {}, 60000);
      S.config = (result && result.config) || {};
      draft = JSON.parse(JSON.stringify(S.config));
      renderRouting();
      applyFields();
      renderProviders();
      renderOverrides();
      renderPolicies();
      renderRules();
      renderBlacklist();
      renderFavors();
      renderTrustRows();
      renderDependencies();
      renderStatus();
      setSaveStatus('已恢复默认');
      toast('已恢复默认设置', 'ok');
    } catch (err) {
      setSaveStatus('恢复失败');
      toast('恢复失败：' + err.message, 'err');
    } finally {
      busy = false;
    }
  }

  // -------------------------------------------------------------- actions
  function setBusy(label, isBusy) {
    if (label) setSaveStatus(label);
    document.body.style.cursor = isBusy ? 'progress' : '';
  }

  async function actTestModel() {
    const provider = $('#test-provider').value;
    if (!provider) { toast('先选择一个模型', 'err'); return; }
    const out = $('#test-model-result');
    out.textContent = '测试中…';
    try {
      const result = await runEntry('test_model', { provider_id: provider }, 90000);
      if (result && result.ok) {
        out.textContent = '可用 · ' + (result.reply || result.model || '') + (result.elapsed != null ? ' · ' + result.elapsed + 's' : '');
        toast('模型可用', 'ok');
      } else {
        out.textContent = '失败：' + ((result && result.error) || '未知错误');
        toast('模型不可用', 'err');
      }
    } catch (err) {
      out.textContent = '失败：' + err.message;
      toast('模型测试失败：' + err.message, 'err');
    }
  }

  async function actSendTest() {
    const chatType = $('#test-chat-type').value;
    const chatId = $('#test-chat-id').value.trim();
    const content = $('#test-text').value.trim();
    if (!chatId || !content) { toast('填写 QQ 号和内容', 'err'); return; }
    try {
      await runEntry('send_test', { chat_type: chatType, chat_id: chatId, text: content }, 60000);
      toast('已发送', 'ok');
    } catch (err) {
      toast('发送失败：' + err.message, 'err');
    }
  }

  async function actSimulate() {
    const chatType = $('#sim-type').value;
    const chatId = $('#sim-chat').value.trim();
    const qq = $('#sim-qq').value.trim() || chatId;
    const text = $('#sim-text').value.trim();
    const name = $('#sim-name').value.trim();
    const atMe = $('#sim-at').checked;
    if (!chatId || !text) { toast('填写群号/QQ 号和消息内容', 'err'); return; }
    const button = $('[data-act="simulate"]');
    const old = button.textContent;
    button.disabled = true;
    button.textContent = '模拟中…';
    try {
      const result = await runEntry('debug_simulate', {
        chat_type: chatType, chat_id: chatId, qq: qq, name: name, text: text, at_me: atMe,
      }, 180000);
      $('#sim-result').textContent = result.reply
        ? result.reply + '\n\n---\n会被发送；静默计数 ' + (result.stats ? result.stats.silent : 0)
        : '（模型选择了静默 / 概率没命中，不会发送）\n\n' + JSON.stringify(result.stats || {});
      toast(result.would_send ? '模拟完成：会回复' : '模拟完成：不会回复', 'ok');
    } catch (err) {
      toast('模拟失败：' + err.message, 'err');
    } finally {
      button.disabled = false;
      button.textContent = old;
    }
  }

  async function actMoodSet() {
    const value = asNumber($('#mood-slider').value, 60);
    try {
      const result = await runEntry('mood_set', { value: value }, 30000);
      if (S) S.mood = { value: result.value, label: result.label, chatty: (S.mood || {}).chatty || 1 };
      renderStatus();
      toast('心情已设为 ' + Math.round(result.value), 'ok');
    } catch (err) {
      toast('设置失败：' + err.message, 'err');
    }
  }

  let favorsExpanded = false;
  let trustExpanded = false;
  let favorVisible = 10;
  let trustVisible = 10;
  let memoryVisible = 20;
  const lookups = { favor: null, trust: null, dependency: null };

  function lookupQq(kind) {
    const input = $('#' + kind + '-lookup-qq');
    return input ? input.value.trim() : '';
  }

  async function lookupAccount(kind) {
    const qq = lookupQq(kind);
    if (!/^\d{5,12}$/.test(qq)) { toast('请输入 5-12 位 QQ 号', 'err'); return; }
    lookups[kind] = qq;
    try {
      if (kind === 'trust') {
        await runEntry('trust_refresh', { qq: qq }, 30000);
      }
      await loadState(false);
      renderLookup(kind);
    } catch (err) {
      toast('查询失败：' + err.message, 'err');
    }
  }

  function clearLookup(kind) {
    lookups[kind] = null;
    const input = $('#' + kind + '-lookup-qq');
    if (input) input.value = '';
    const box = $('#' + kind + '-lookup-result');
    if (box) box.innerHTML = '';
  }

  function favoriteRow(qq) {
    return ((S && S.favors) || []).find((row) => String(row.qq) === String(qq)) || null;
  }

  function renderLookup(kind) {
    const box = $('#' + kind + '-lookup-result');
    if (!box) return;
    const qq = lookups[kind];
    if (!qq) { box.innerHTML = ''; return; }
    if (kind === 'favor') {
      const row = favoriteRow(qq) || { qq: qq, name: '—', value: 0, trust: 0.5 };
      const value = Math.round((Number(row.value) || 0) * 10) / 10;
      box.innerHTML = '<div class="lookup-card">'
        + '<div class="row" style="gap:10px;flex-wrap:wrap">'
        + '<b class="mono">' + esc(qq) + '</b>'
        + '<span>' + esc(row.name || '—') + '</span>'
        + '<span>好感 ' + value + '</span>'
        + '<span class="muted">信任 ' + esc(trustText(row)) + '</span>'
        + '<span>综合 ' + (row.composite != null ? Math.round(row.composite) : '—') + ' / ' + esc(row.composite_band || '—') + '</span>'
        + '<span class="muted">' + esc(row.composite_guidance || '') + '</span>'
        + '</div>'
        + '<div class="row" style="margin-top:8px"><input class="lookup-delta" type="number" step="0.1" placeholder="增减值" style="width:140px">'
        + '<button class="btn small" data-act="favor-lookup-confirm">确定</button>'
        + '<button class="btn small ghost" data-act="favor-lookup-clear">清除</button></div>'
        + '</div>';
      return;
    }
    if (kind === 'trust') {
      const account = ((S && S.trust && S.trust.accounts) || []).find((row) => String(row.qq) === qq);
      const row = favoriteRow(qq) || {};
      const score = account ? Number(account.score) : Number(row.trust);
      const pct = Number.isFinite(score) ? Math.round(score * 100) : '—';
      const band = account ? (account.band || '') : (row.trust_band || '');
      const source = account ? (account.source || '') : (row.trust_source || '');
      box.innerHTML = '<div class="lookup-card">'
        + '<div class="row" style="gap:10px;flex-wrap:wrap">'
        + '<b class="mono">' + esc(qq) + '</b>'
        + '<span>' + esc((account && account.name) || row.name || '—') + '</span>'
        + '<span>信任 ' + pct + '%</span>'
        + '<span>' + esc(band || '—') + '</span>'
        + '<span class="muted">' + esc(source || '—') + '</span>'
        + '<span class="muted">好感上限 ' + esc(row.favor_cap != null ? Math.round(row.favor_cap) : '—') + '</span>'
        + '</div>'
        + '<div class="row" style="margin-top:8px"><input class="lookup-delta" type="number" step="0.05" placeholder="例如 0.1 或 -0.1" style="width:170px">'
        + '<button class="btn small" data-act="trust-lookup-confirm">确定</button>'
        + '<button class="btn small ghost" data-act="trust-lookup-clear">清除</button></div>'
        + '</div>';
      return;
    }
    const dep = ((S && S.dependencies) || []).find((row) => String(row.qq) === qq);
    const score = dep ? Number(dep.score) : 0;
    box.innerHTML = '<div class="lookup-card">'
      + '<div class="row" style="gap:10px;flex-wrap:wrap">'
      + '<b class="mono">' + esc(qq) + '</b>'
      + '<span>' + esc((dep && dep.name) || '—') + '</span>'
      + '<span>依赖度 ' + Math.round(Number(score) || 0) + '</span>'
      + '<span>' + esc((dep && dep.band) || '正常') + '</span>'
      + '<span class="muted">记录 ' + ((dep && dep.entries && dep.entries.length) || 0) + ' 条</span>'
      + '</div>'
      + '<div class="row" style="margin-top:8px"><input class="lookup-delta" type="number" step="1" placeholder="例如 10 或 -10" style="width:170px">'
      + '<button class="btn small" data-act="dependency-lookup-confirm">确定</button>'
      + '<button class="btn small ghost" data-act="dependency-lookup-clear">清除</button></div>'
      + '</div>';
  }

  function lookupDelta(kind) {
    const box = $('#' + kind + '-lookup-result');
    const el = box ? box.querySelector('.lookup-delta') : null;
    return el ? asNumber(el.value, 0) : 0;
  }

  async function confirmFavorLookup() {
    const qq = lookups.favor;
    const delta = lookupDelta('favor');
    if (!qq) { toast('先查询 QQ 号', 'err'); return; }
    if (!delta) { toast('填一个非 0 的增减值', 'err'); return; }
    try {
      await runEntry('favor_add', { qq: qq, delta: delta }, 30000);
      toast('好感度已更新', 'ok');
      await loadState(false);
      renderLookup('favor');
    } catch (err) { toast('更新失败：' + err.message, 'err'); }
  }

  async function confirmTrustLookup() {
    const qq = lookups.trust;
    const delta = lookupDelta('trust');
    if (!qq) { toast('先查询 QQ 号', 'err'); return; }
    if (!delta) { toast('填一个非 0 的增减值', 'err'); return; }
    try {
      const result = await runEntry('trust_adjust', { qq: qq, delta: delta }, 30000);
      const p = (result && result.profile) || {};
      toast('信任度已更新：' + Math.round((Number(p.score) || 0) * 100) + '% ' + (p.band_label || ''), 'ok');
      await loadState(false);
      renderLookup('trust');
    } catch (err) { toast('调整失败：' + err.message, 'err'); }
  }

  async function confirmDependencyLookup() {
    const qq = lookups.dependency;
    const delta = lookupDelta('dependency');
    if (!qq) { toast('先查询 QQ 号', 'err'); return; }
    if (!delta) { toast('填一个非 0 的增减值', 'err'); return; }
    const cfg = (S && S.config && S.config.dependency) || {};
    const over = Number(cfg.over_threshold ?? 100);
    const severe = Number(cfg.severe_threshold ?? 300);
    const row = ((S && S.dependencies) || []).find((item) => String(item.qq) === qq);
    const before = Number(row ? row.score : 0) || 0;
    const after = Math.max(0, before + delta);
    const crossed = [];
    if (before < over && after >= over) crossed.push('过度依赖（' + Math.round(over) + '）');
    if (before < severe && after >= severe) crossed.push('严重依赖（' + Math.round(severe) + '）');
    try {
      let report = false;
      let remind = false;
      if (crossed.length) {
        const one = await confirmThree('依赖度跨过阈值', '这次手动调整会把依赖度从 ' + Math.round(before) + ' 变成 ' + Math.round(after) + '，跨过：' + crossed.join('、') + '。\n\n是否要在指定的报告路径里给主人发送提醒？');
        if (one === 'undo') { toast('已撤销，依赖度没有改动', 'ok'); return; }
        const two = await confirmThree('是否加入下一轮回复提醒', '是否在下一轮回复给该用户加入过度依赖提醒？\n（一次跨过多个阈值也只提醒一次）');
        if (two === 'undo') { toast('已撤销，依赖度没有改动', 'ok'); return; }
        report = one === 'yes';
        remind = two === 'yes';
      }
      const result = await runEntry('dependency_adjust', { qq: qq, delta: delta, report: report, remind: remind }, 30000);
      let extra = '';
      if (result.reported) extra += '，已发主人汇报';
      if (result.reminded) extra += '，下一轮会加入提醒';
      toast('依赖度已更新：' + Math.round(Number(result.value) || 0) + '（' + (result.band || '') + '）' + extra, 'ok');
      await loadState(false);
      renderLookup('dependency');
    } catch (err) { toast('调整失败：' + err.message, 'err'); }
  }

  async function actFavorStageSave() {
    const el = $('#favor-stage-rules');
    if (!el) return;
    draft.favor = draft.favor || {};
    draft.favor.stage_rules = el.value;
    await saveConfig();
  }

  async function actFavorStageReset() {
    const def = (S && S.defaults && S.defaults.favor && S.defaults.favor.stage_rules) || '';
    if (!def) { toast('没有可用的默认文案', 'err'); return; }
    if (!await askConfirm('把各阶段相处要求恢复成默认文案并立即保存？')) return;
    const el = $('#favor-stage-rules');
    if (el) el.value = def;
    draft.favor = draft.favor || {};
    draft.favor.stage_rules = def;
    await saveConfig();
  }

  async function actMemWindow() {
    const chatType = $('#mem-chat-type').value;
    const chatId = $('#mem-chat-id').value.trim();
    if (!chatId) { toast('填写群号 / QQ 号', 'err'); return; }
    try {
      const result = await runEntry('memory_window', { chat_type: chatType, chat_id: chatId }, 45000);
      const pre = $('#mem-window');
      pre.style.display = 'block';
      pre.textContent = result.transcript || '(没有记录)';
      text('mem-window-info', result.count + ' 条 · 模式 ' + result.mode);
    } catch (err) {
      toast('读取失败：' + err.message, 'err');
    }
  }

  let MEMORY_GROUPS = [];

  async function loadMemoryOverview() {
    const box = $('#mem-groups');
    if (box && !MEMORY_GROUPS.length) box.innerHTML = '<p class="muted">读取中…</p>';
    try {
      const data = await runEntry('memory_overview', { limit: 1000 }, 45000);
      MEMORY_GROUPS = data.groups || [];
      memoryVisible = 20;
      renderMemoryGroups(data.count);
    } catch (err) {
      if (box) box.innerHTML = '<p class="muted">读取失败：' + esc(err.message) + '</p>';
    }
  }

  function renderMemoryGroups(count) {
    const box = $('#mem-groups');
    if (!box) return;
    text('mem-count', (count || 0) + ' 条 · ' + MEMORY_GROUPS.length + ' 个会话');
    if (!MEMORY_GROUPS.length) {
      box.className = 'muted';
      box.innerHTML = '<p class="muted">还没有长期记忆。</p>';
      return;
    }
    const all = [];
    MEMORY_GROUPS.forEach((group, gi) => {
      (group.items || []).forEach((item) => all.push({ gi: gi, group: group, item: item }));
    });
    const visible = all.slice(0, memoryVisible);
    const buckets = [];
    visible.forEach((entry) => {
      let bucket = buckets.find((row) => row.gi === entry.gi);
      if (!bucket) { bucket = { gi: entry.gi, group: entry.group, items: [] }; buckets.push(bucket); }
      bucket.items.push(entry.item);
    });
    box.className = '';
    box.innerHTML = buckets.map((bucket) => `
      <div class="mem-group">
        <div class="mem-group-head"><b>${esc(bucket.group.label)}</b><span class="muted">显示 ${bucket.items.length} / ${esc(bucket.group.count)} 条</span></div>
        ${bucket.items.map((item) => `
          <div class="mem-item" data-id="${esc(item.id)}">
            <div class="mem-text">${esc(item.text)}</div>
            <div class="row">
              <span class="muted">#${esc(item.id)} · ${esc(item.kind)} · ${esc(fmtTime(item.ts))}</span>
              <button class="btn small" data-act="mem-edit" data-id="${esc(item.id)}" data-group="${esc(bucket.gi)}">编辑</button>
            </div>
          </div>`).join('')}
      </div>`).join('');
    if (all.length > 20) {
      const footer = document.createElement('div');
      footer.className = 'row list-footer';
      footer.style.marginTop = '10px';
      const status = document.createElement('span');
      status.className = 'muted';
      status.textContent = '已展开 ' + Math.min(memoryVisible, all.length) + ' / ' + all.length + ' 条';
      footer.appendChild(status);
      const more = document.createElement('button');
      more.className = 'btn small';
      more.dataset.act = 'mem-more';
      more.textContent = '继续展开（+' + Math.min(20, Math.max(0, all.length - memoryVisible)) + '）';
      more.disabled = all.length <= memoryVisible;
      footer.appendChild(more);
      if (memoryVisible > 20) {
        const fold = document.createElement('button');
        fold.className = 'btn small ghost';
        fold.dataset.act = 'mem-collapse';
        fold.textContent = '收起列表';
        footer.appendChild(fold);
      }
      box.appendChild(footer);
    }
  }

  function actMemEdit(id, groupIndex) {
    const group = MEMORY_GROUPS[Number(groupIndex)];
    const item = ((group && group.items) || []).find((row) => String(row.id) === String(id));
    const holder = document.querySelector('.mem-item[data-id="' + id + '"] .mem-text');
    if (!item || !holder) return;
    holder.innerHTML = '<textarea class="mem-edit-input" rows="3">' + esc(item.text) + '</textarea>'
      + '<div class="row"><button class="btn small primary" data-act="mem-save" data-id="' + esc(id) + '">保存</button>'
      + '<button class="btn small" data-act="mem-cancel">取消</button></div>';
  }

  async function actMemSave(id) {
    const holder = document.querySelector('.mem-item[data-id="' + id + '"] textarea');
    const value = holder ? holder.value.trim() : '';
    if (!value) { toast('记忆内容不能为空', 'err'); return; }
    try {
      await runEntry('memory_update', { id: asNumber(id, 0), text: value }, 30000);
      toast('已保存', 'ok');
      MEMORY_GROUPS = [];
      await loadMemoryOverview();
    } catch (err) {
      toast('保存失败：' + err.message, 'err');
    }
  }

  async function actMemAdd() {
    const scope = $('#mem-scope').value;
    const scopeId = $('#mem-scope-id').value.trim();
    const content = $('#mem-text').value.trim();
    if (!scopeId || !content) { toast('填写范围和内容', 'err'); return; }
    try {
      await runEntry('memory_add', { scope: scope, scope_id: scopeId, text: content, kind: 'manual' }, 30000);
      $('#mem-text').value = '';
      toast('已添加', 'ok');
      MEMORY_GROUPS = [];
      await loadMemoryOverview();
    } catch (err) {
      toast('添加失败：' + err.message, 'err');
    }
  }

  async function loadCompressStatus() {
    const el = $('#mem-compress-status');
    try {
      const data = await runEntry('memory_compress_status', {}, 30000);
      renderCompressStatus(data);
    } catch (err) {
      if (el) el.textContent = '状态读取失败';
    }
  }

  function renderCompressStatus(data) {
    const el = $('#mem-compress-status');
    if (!el) return;
    const last = (data && data.last) || {};
    const run = (data && data.run) || {};
    if (last && last.ts) {
      const scope = last.scope === 'group' ? '群' : '个人';
      el.textContent = '上次整理：' + scope + ' ' + (last.scope_id || '') + ' 合并 ' + (last.merged || 0) + ' 条 → 1 条';
    } else if (run && run.ts) {
      el.textContent = '上次自动整理：' + (run.merged_scopes || 0) + ' 个会话，省下 ' + (run.saved_notes || 0) + ' 条';
    } else {
      el.textContent = '还没有整理记录';
    }
  }

  async function actMemCompress(mode, button) {
    const label = { all: '整理全部记忆', group: '只整理群记忆', personal: '只整理个人记忆' }[mode] || '整理';
    if (!(await askConfirm('现在' + label + '？会调用模型把较旧的记忆合并成归档笔记，条数会减少但保留要点。'))) return;
    const out = $('#mem-compress-result');
    if (out) { out.style.display = 'block'; out.textContent = '整理中…（会多次调用模型，可能需要一会儿）'; }
    setBusy(button, true, '整理中…');
    try {
      const data = await runEntry('memory_compress', { scope: mode, force: true }, 300000);
      let text;
      if (data.saved_notes !== undefined) {
        text = '整理完成：检查 ' + data.scopes + ' 个会话，合并 ' + data.merged_scopes + ' 个，节省 ' + data.saved_notes + ' 条。';
        (data.results || []).forEach((row) => {
          if (row && row.ok) text += '\n- ' + (row.scope === 'group' ? '群' : '个人') + ' ' + row.scope_id + '：' + row.before + ' → ' + row.after + ' 条';
          else if (row && row.skipped) text += '\n- ' + row.scope + ' ' + row.scope_id + '：跳过（' + row.skipped + '）';
        });
      } else {
        text = '整理完成：' + (data.scope === 'group' ? '群' : '个人') + ' ' + data.scope_id + ' ' + data.before + ' → ' + data.after + ' 条。';
      }
      if (out) out.textContent = text;
      toast('记忆整理完成', 'ok');
      MEMORY_GROUPS = [];
      await Promise.all([loadMemoryOverview(), loadCompressStatus()]);
    } catch (err) {
      if (out) out.textContent = '整理失败：' + err.message;
      toast('整理失败：' + err.message, 'err');
    } finally {
      setBusy(button, false);
    }
  }

  async function actQzoneStatus() {
    const out = $('#qzone-result');
    out.style.display = 'block';
    out.textContent = '读取中…';
    try {
      const result = await runEntry('qzone_status', {}, 45000);
      out.textContent = JSON.stringify(result, null, 2);
      toast('空间状态：' + (result.cookie ? '凭证可用' : '凭证不可用'), result.cookie ? 'ok' : 'err');
    } catch (err) {
      out.textContent = '失败：' + err.message;
      toast('读取空间状态失败：' + err.message, 'err');
    }
  }

  async function actQzoneFeeds() {
    const uin = $('#qzone-feeds-uin').value.trim();
    const out = $('#qzone-result');
    out.style.display = 'block';
    out.textContent = '读取中…';
    try {
      const result = await runEntry('qzone_feeds', { uin: uin, limit: 10 }, 60000);
      const items = result.feeds || [];
      out.textContent = items.length ? '' : '没有读到动态';
      if (items.length) {
        out.innerHTML = '<div class="muted" style="margin-bottom:8px">' + esc(result.nickname || result.uin || '') + '</div>'
          + items.map((item) => (
            '<div class="feed"><div class="meta">' + esc(fmtTime(item.created)) + ' · 赞 ' + esc(item.likes || 0)
            + ' · 评论 ' + esc(item.comments || 0) + '</div><div class="text">' + esc(item.content || '') + '</div>'
            + (item.images || []).slice(0, 3).map((url) => '<img src="' + esc(url) + '" alt="">').join('')
            + '</div>'
          )).join('');
      }
    } catch (err) {
      out.textContent = '失败：' + err.message;
      toast('读取动态失败：' + err.message, 'err');
    }
  }

  async function actQzoneGenerate() {
    const button = $('[data-act="qzone-generate"]');
    button.disabled = true;
    const old = button.textContent;
    button.textContent = '生成中…';
    try {
      const result = await runEntry('qzone_generate', {}, 120000);
      $('#qzone-content').value = result.content || result.text || '';
      toast('已生成，可修改后发布', 'ok');
    } catch (err) {
      toast('生成失败：' + err.message, 'err');
    } finally {
      button.disabled = false;
      button.textContent = old;
    }
  }

  async function actQzonePost() {
    const content = $('#qzone-content').value.trim();
    if (!content) { toast('先写点内容', 'err'); return; }
    try {
      const result = await runEntry('qzone_post', { content: content }, 60000);
      toast('已发布' + (result.tid ? '（tid ' + result.tid + '）' : ''), 'ok');
      $('#qzone-content').value = '';
      await loadState(false);
    } catch (err) {
      toast('发布失败：' + err.message, 'err');
    }
  }

  async function actBiliRun() {
    const label = $('#bili-result');
    label.textContent = '刷视频中…（最多几分钟）';
    try {
      const result = await runEntry('bili_run', {}, 300000);
      label.textContent = (result.count || 0) + ' 个视频';
      toast('B 站任务完成', 'ok');
      await loadState(false);
    } catch (err) {
      label.textContent = '失败：' + err.message;
      toast('B 站任务失败：' + err.message, 'err');
    }
  }

  async function actBiliStatus() {
    try {
      const result = await runEntry('bili_status', {}, 60000);
      toast('B 站：' + ((result.account && result.account.name) || '未登录') + ' · 今日 ' + (result.runs_today || 0) + ' 轮',
        result.account && result.account.name ? 'ok' : 'err');
    } catch (err) {
      toast('读取失败：' + err.message, 'err');
    }
  }

  async function loadMailBindings() {
    const box = $('#mail-bindings');
    const note = $('#mail-binding-note');
    if (!box) return;
    if (note) note.textContent = '读取中…';
    try {
      const result = await runEntry('mail_bindings', {}, 30000);
      renderMailBindings(result.bindings || []);
    } catch (err) {
      box.textContent = '读取失败：' + err.message;
      if (note) note.textContent = '';
    }
  }

  function renderMailBindings(rows) {
    const box = $('#mail-bindings');
    const note = $('#mail-binding-note');
    if (!box) return;
    box.innerHTML = '';
    if (note) note.textContent = rows.length ? rows.length + ' 个邮箱' : '';
    if (!rows.length) {
      box.textContent = '暂无绑定';
      return;
    }
    const table = document.createElement('table');
    table.className = 'table';
    const head = document.createElement('thead');
    const hr = document.createElement('tr');
    ['邮箱', 'QQ', '昵称', '状态', '绑定时间', ''].forEach((label) => {
      const th = document.createElement('th');
      th.textContent = label;
      hr.appendChild(th);
    });
    head.appendChild(hr);
    table.appendChild(head);
    const body = document.createElement('tbody');
    rows.forEach((row) => {
      const tr = document.createElement('tr');
      const verified = row.status === 'verified';
      [row.email || '', row.qq || '', row.name || '—', verified ? '已绑定' : '待验证', row.verified || row.created || ''].forEach((value) => {
        const td = document.createElement('td');
        td.textContent = value;
        tr.appendChild(td);
      });
      const action = document.createElement('td');
      const btn = document.createElement('button');
      btn.className = 'btn danger';
      btn.textContent = '解绑';
      btn.dataset.unbindEmail = row.email || '';
      action.appendChild(btn);
      tr.appendChild(action);
      body.appendChild(tr);
    });
    table.appendChild(body);
    box.appendChild(table);
  }

  async function actMailUnbind(email) {
    if (!email) return;
    if (!(await askConfirm('确定解绑 ' + email + '？解绑后该邮箱的来信不会再记入对应 QQ 的个人记忆。'))) return;
    try {
      await runEntry('mail_unbind', { email }, 30000);
      toast('已解绑', 'ok');
      await loadMailBindings();
    } catch (err) {
      toast('解绑失败：' + err.message, 'err');
    }
  }

  function renderReportLast(rep) {
    const el = $('#report-last');
    if (!el) return;
    const last = rep && rep.last;
    if (!last || !last.ts) {
      el.textContent = '还没有汇报记录。';
      return;
    }
    const when = new Date(last.ts * 1000).toLocaleString();
    const where = (last.chat_type === 'group' ? '群 ' : '私聊 ') + (last.chat_id || '');
    const channel = { private: 'QQ 私聊', email: '邮件', both: '私聊 + 邮件', random: '由模型选择' }[last.channel] || last.channel || '';
    let text = '最近一次：' + when + ' · ' + where + ' · ' + channel + ' · ' + (last.ok ? '已发送' : '发送失败');
    if (!last.ok && last.error) text += '\n原因：' + last.error;
    el.textContent = text;
  }

  async function actReportPreview(button) {
    const chatId = ($('#report-chat') || {}).value || '';
    const chatType = ($('#report-type') || {}).value || 'group';
    if (!chatId.trim()) { toast('先填写群号或 QQ 号', 'err'); return; }
    const out = $('#report-result');
    if (button) button.disabled = true;
    try {
      const result = await runEntry('report_preview', { chat_type: chatType, chat_id: chatId.trim(), limit: 100 }, 120000);
      if (out) {
        out.hidden = false;
        out.textContent = '【' + (result.chat || '') + '】\n\n' + (result.summary || '（没有可整理的内容）') + '\n\n--- 记录 ---\n' + (result.lines || []).join('\n');
      }
      toast('预览已生成', 'ok');
    } catch (err) {
      toast('预览失败：' + err.message, 'err');
    } finally {
      if (button) button.disabled = false;
    }
  }

  async function actReportNow(button) {
    const chatId = (($('#report-chat') || {}).value || '').trim();
    const chatType = ($('#report-type') || {}).value || 'group';
    const label = chatId || '最近一个会话';
    if (!(await askConfirm('立即把「' + label + '」最近 24 小时的记录汇总并发给主人？'))) return;
    const out = $('#report-result');
    const oldText = button ? button.textContent : '';
    if (button) { button.disabled = true; button.textContent = '汇总中…'; }
    if (out) { out.hidden = false; out.textContent = '正在汇总并发送，通常需要 10～40 秒，请稍等…'; }
    try {
      const result = await runEntry('report_now', { chat_type: chatType, chat_id: chatId }, 240000);
      if (out) out.textContent = '【' + (result.channel || '') + '】\n\n' + (result.summary || '');
      toast('汇报已发送', 'ok');
      await loadState(true);
    } catch (err) {
      if (out) out.textContent = err.message || '汇报失败';
      toast('汇报失败：' + err.message, 'err');
    } finally {
      if (button) { button.disabled = false; button.textContent = oldText; }
    }
  }

  async function actMailTestSend(button) {
    const to = (($('#mail-test-to') || {}).value || '').trim();
    if (button) { button.disabled = true; button.textContent = '发送中…'; }
    try {
      const result = await runEntry('mail_test_send', { to }, 90000);
      toast('测试邮件已发往 ' + (result.to || to), 'ok');
    } catch (err) {
      toast('测试发信失败：' + err.message, 'err');
    } finally {
      if (button) { button.disabled = false; button.textContent = '测试发信'; }
    }
  }

  function toggleMemBody() {
    const body = $('#mem-body');
    const btn = $('#mem-toggle');
    if (!body) return;
    const show = body.hidden;
    body.hidden = !show;
    if (btn) btn.textContent = show ? '收起' : '展开';
    if (show) loadMemoryOverview();
  }

  async function actMailStatus() {
    try {
      const result = await runEntry('mail_status', {}, 60000);
      toast('邮箱：' + (result.configured ? '已配置' : '未配置') + (result.limits && result.limits.allowed === false ? ' · 限速中' : ''), 'ok');
      renderMailLimits(result);
    } catch (err) {
      toast('读取失败：' + err.message, 'err');
    }
  }

  async function actMailCheck() {
    const label = $('#mail-result');
    label.textContent = '查收中…';
    try {
      const result = await runEntry('mail_check', { force: true }, 180000);
      label.textContent = (result.read || result.count || 0) + ' 封';
      toast('查收完成', 'ok');
      await loadState(false);
    } catch (err) {
      label.textContent = '失败：' + err.message;
      toast('查收失败：' + err.message, 'err');
    }
  }

  async function actRestartOnebot() {
    try {
      await runEntry('restart_onebot', {}, 60000);
      toast('已请求重连', 'ok');
      await sleep(1200);
      await loadState(false);
    } catch (err) {
      toast('重连失败：' + err.message, 'err');
    }
  }

  // ------------------------------------------------------------- snowluma
  async function slDo(act, entry, args, timeout, describe) {
    const button = $('[data-act="' + act + '"]');
    const label = button ? button.textContent : '';
    if (button) {
      button.disabled = true;
      button.textContent = '处理中…';
    }
    const log = $('#sl-log');
    if (log) {
      log.dataset.manual = '';
      log.style.display = 'none';
    }
    try {
      const result = await runEntry(entry, args || {}, timeout || 120000);
      if (result && result.ok === false) throw new Error(result.message || '操作失败');
      if (result && result.log && log) {
        log.style.display = 'block';
        log.textContent = result.log;
      }
      toast(describe(result || {}), 'ok');
      await loadState(true);
    } catch (err) {
      toast(err.message, 'err');
    } finally {
      if (button) {
        button.disabled = false;
        button.textContent = label;
      }
    }
  }

  function actSlDeploy() {
    const dir = ($('#sl-dir').value || '').trim();
    if (!dir) {
      toast('先填写 SnowLuma 目录（解压后包含 index.mjs 的那一层）', 'err');
      return;
    }
    slDo('sl-deploy', 'snowluma_deploy', { directory: dir }, 200000, (result) => {
      const connect = result.connect || {};
      if (connect.applied) return '已启动并填入 ' + connect.ws_url;
      return (result.message || 'SnowLuma 已启动') + (connect.reason ? '；' + connect.reason : '');
    });
  }

  function actSlStart() {
    slDo('sl-start', 'snowluma_start', {}, 200000, (result) => {
      const connect = result.connect || {};
      return (result.message || '已启动') + (connect.applied ? '，已填入 ' + connect.ws_url : '');
    });
  }

  async function actSlStop() {
    if (!(await askConfirm('停止由本插件启动的 SnowLuma？QQ 会暂时掉线。'))) return;
    slDo('sl-stop', 'snowluma_stop', {}, 60000, (result) => result.message || '已停止');
  }

  function actSlApply() {
    slDo('sl-apply', 'snowluma_apply', {}, 60000, (result) => {
      if (result.applied) return '已填入 ' + result.ws_url + '，正在重连';
      return '没有填入：' + (result.reason || '未知原因');
    });
  }

  async function actSlPassword() {
    const log = $('#sl-log');
    try {
      const result = await runEntry('snowluma_password', {}, 30000);
      let hint = '';
      if (!result.password && result.webui_configured) {
        hint = '这个 SnowLuma 安装原本就有自己的控制台密码（config/webui.json 已存在），请用你原来的密码；'
          + '如果忘了，点「重置密码」会删除 webui.json 并重启生成新密码（只对插件自己启动的实例有效）。';
      } else if (!result.password) {
        hint = '还没有生成密码，先点「一键配置并启动」。';
      }
      if (log) {
        log.dataset.manual = '1';
        log.style.display = 'block';
        log.textContent = hint
          || ('控制台地址：' + (result.webui_url || '')
            + '\n密码：' + result.password
            + '\n\n登录后请在 SnowLuma 里扫码登录 QQ，并确认 OneBot WebSocket 已开启。');
      }
      toast(result.password ? '密码已显示在下方日志框' : (hint ? '这个安装已有自己的密码' : '还没有生成密码'), result.password ? 'ok' : 'err');
    } catch (err) {
      toast(err.message, 'err');
    }
  }

  async function actSlReset() {
    if (!(await askConfirm('会删除 SnowLuma 的 config/webui.json 并重启，只对插件自己启动的实例有效。继续？'))) return;
    slDo('sl-reset', 'snowluma_reset_password', {}, 200000, (result) => result.message || '已重置');
  }

  function actSlOpenUi() {
    slDo('sl-open-ui', 'snowluma_open_ui', {}, 30000, (result) => result.url ? '已打开 ' + result.url : '已打开');
  }

  function actSlOpenFolder() {
    slDo('sl-open-folder', 'snowluma_open_folder', {}, 30000, (result) => result.dir ? '已打开 ' + result.dir : '已打开');
  }

  async function actImportHost() {
    try {
      const result = await runEntry('import_host_models', {}, 60000);
      toast('已导入 ' + (result.added || 0) + ' 个宿主模型', 'ok');
      await loadState(false);
    } catch (err) {
      toast('导入失败：' + err.message, 'err');
    }
  }

  async function actFavorSave(button) {
    const row = button.closest('tr');
    const qq = row.querySelector('.mono').textContent.trim();
    const value = asNumber(row.querySelector('input').value, 0);
    try {
      await runEntry('favor_set', { qq: qq, value: value }, 30000);
      toast('已保存 ' + qq, 'ok');
      await loadState(false);
    } catch (err) {
      toast('保存失败：' + err.message, 'err');
    }
  }

  async function actFavorLock(button) {
    const qq = button.dataset.qq;
    const locked = button.dataset.locked !== '1';
    try {
      await runEntry('favor_lock', { qq: qq, locked: locked }, 30000);
      toast(locked ? '已锁定 ' + qq : '已解锁 ' + qq, 'ok');
      await loadState(false);
    } catch (err) {
      toast('操作失败：' + err.message, 'err');
    }
  }

  async function actDependencySave(button) {
    const row = button.closest('tr');
    const qq = row.querySelector('.mono').textContent.trim();
    const value = asNumber(row.querySelector('input').value, 0);
    try {
      await runEntry('dependency_set', { qq: qq, value: value }, 30000);
      toast('已保存 ' + qq, 'ok');
      await loadState(false);
    } catch (err) {
      toast('保存失败：' + err.message, 'err');
    }
  }

  async function actDependencyLock(button) {
    const qq = button.dataset.qq;
    const locked = button.dataset.locked !== '1';
    try {
      await runEntry('dependency_lock', { qq: qq, locked: locked }, 30000);
      toast((locked ? '已锁定 ' : '已解锁 ') + qq, 'ok');
      await loadState(false);
    } catch (err) {
      toast('操作失败：' + err.message, 'err');
    }
  }

  function actDependencyEntries(button) {
    const qq = button.dataset.qq;
    if (OPEN_DEP.includes(qq)) {
      OPEN_DEP = OPEN_DEP.filter((item) => item !== qq);
    } else {
      OPEN_DEP.push(qq);
      if (OPEN_DEP.length > 5) OPEN_DEP = OPEN_DEP.slice(-5);
    }
    renderDependencies();
  }

  // ------------------------------------------------------------- bindings
  const TITLES = {
    overview: ['概览', '一眼看清连接、心情与今天的活动'],
    connect: ['连接与权限', 'OneBot 连接、允许的私聊与会话'],
    models: ['模型', '提供方、默认路由与按会话覆盖'],
    persona: ['人设', '角色卡与自定义人设'],
    reply: ['回复', '概率、静默标记与分段'],
    report: ['汇报', '关键词触发后把群/私聊摘要发给主人'],
    proactive: ['主动回复', '插话条件与每个群的次数上限'],
    chat: ['聊天', '每个私聊/群的收到、回复与最近记录'],
    image: ['生图', '/生图 指令、额度与预设词库'],
    memory: ['记忆', '群聊窗口、个人记忆与手动管理'],
    affect: ['心情与好感', '心情衰减与每个 QQ 的好感度'],
    qzone: ['QQ 空间', '自动发动态与好友动态'],
    bili: ['B 站', 'SESSDATA 刷视频、点赞与评论'],
    mail: ['QQ 邮箱', '前缀过滤、读取限速与自动回复'],
    advanced: ['高级 / 数据', '运行信息与维护'],
  };

  function showTab(name) {
    $$('.nav button').forEach((btn) => btn.classList.toggle('active', btn.dataset.tab === name));
    $$('.tab').forEach((tab) => tab.classList.toggle('active', tab.id === 'tab-' + name));
    const meta = TITLES[name] || ['设置', ''];
    text('tab-title', meta[0]);
    text('topbar-sub', meta[1]);
    try { localStorage.setItem('neko_qq.tab', name); } catch (err) { /* ignore */ }
    try {
      if (location.hash !== '#' + name) history.replaceState(null, '', '#' + name);
    } catch (err) { /* ignore */ }
    window.scrollTo({ top: 0 });
    if (name === 'chat') {
      loadChats();
      if (ACTIVE_CHAT) {
        loadChatMessages(false);
        startChatTimers();
      }
    } else {
      stopChatTimers();
    }
    if (name === 'image') loadImageMeta();
    if (name === 'memory') { loadCompressStatus(); loadMemoryOverview(); }
    if (name === 'mail') loadMailBindings();
    if (name === 'report') renderReportLast((S || {}).report || {});
  }

  function bind() {
    $$('.nav button').forEach((btn) => btn.addEventListener('click', () => showTab(btn.dataset.tab)));

    $('#btn-save').addEventListener('click', saveConfig);
    $('#btn-reload').addEventListener('click', async (event) => {
    const btn = event.currentTarget;
    const before = btn.textContent;
    btn.disabled = true;
    btn.textContent = '刷新中…';
    try {
      await loadState(true);
      toast('状态已刷新', 'ok');
    } catch (err) {
      setSaveStatus('刷新失败');
      toast('刷新失败：' + (err && err.message ? err.message : err), 'err');
    } finally {
      btn.disabled = false;
      btn.textContent = before;
    }
  });
    $('#btn-reset').addEventListener('click', resetConfig);

    const slider = $('#mood-slider');
    if (slider) slider.addEventListener('input', () => text('mood-value', Math.round(asNumber(slider.value, 0))));

    document.addEventListener('click', (event) => {
      const button = event.target.closest('[data-act]');
      if (!button) return;
      const act = button.dataset.act;
      if (act === 'reset') { resetConfig(); return; }
      if (act === 'chat-refresh') { loadChats(); return; }
      if (act === 'image-test') { actImageTest(button); return; }
      if (act === 'provider-add') {
        const list = collectProviders();
        list.push({ id: 'p_' + Date.now().toString(36), name: '新模型', type: 'openai', base_url: '', model: '', api_key: '', temperature: 0.8, max_tokens: 800, timeout: 120 });
        draft.models.providers = list;
        renderProviders();
        renderRouting();
        return;
      }
      if (act === 'provider-remove') {
        const row = button.closest('.list-row');
        const id = row ? row.dataset.pid : '';
        draft.models.providers = collectProviders().filter((p) => p.id !== id);
        renderProviders();
        renderRouting();
        return;
      }
      if (act === 'override-add') { addOverride(button.dataset.scope || 'private'); return; }
      if (act === 'override-remove') {
        const row = button.closest('.list-row');
        if (row) row.remove();
        return;
      }
      if (act === 'policy-add') { addPolicy(); return; }
      if (act === 'policy-remove') {
        const row = button.closest('.list-row');
        if (row) row.remove();
        return;
      }
      if (act === 'rule-add') {
        collectRules(draft);
        const scopeNode = $('#rule-scope');
        const levelNode = $('#rule-level');
        const textNode = $('#rule-text');
        const text = textNode ? textNode.value.trim() : '';
        if (!text) { toast('规则内容不能为空', 'err'); return; }
        draft.persona = draft.persona || {};
        draft.persona.rules = draft.persona.rules || [];
        draft.persona.rules.push({
          id: 'r' + Date.now(),
          scope: scopeNode ? scopeNode.value : 'send',
          level: levelNode ? levelNode.value : 'must',
          text: text,
        });
        if (textNode) textNode.value = '';
        renderRules();
        toast('已添加，记得点保存设置', 'ok');
        return;
      }
      if (act === 'rule-remove') {
        const row = button.closest('.rule-row');
        collectRules(draft);
        draft.persona = draft.persona || {};
        draft.persona.rules = (draft.persona.rules || []).filter((rule) => rule.id !== (row ? row.dataset.rid : ''));
        renderRules();
        return;
      }
      if (act === 'bl-add') { actBlacklistAdd(button); return; }
      if (act === 'bl-delete') { actBlacklistDelete(button); return; }
      if (act === 'bl-clear') { actBlacklistClear(button); return; }
      const handlers = {
        'restart-onebot': actRestartOnebot,
        'sl-deploy': actSlDeploy,
        'sl-start': actSlStart,
        'sl-stop': actSlStop,
        'sl-apply': actSlApply,
        'sl-password': actSlPassword,
        'sl-reset': actSlReset,
        'sl-open-ui': actSlOpenUi,
        'sl-open-folder': actSlOpenFolder,
        'send-test': actSendTest,
        simulate: actSimulate,
        'test-model': actTestModel,
        'import-host': actImportHost,
        'mood-set': actMoodSet,
        'favor-add': confirmFavorLookup,
        'favor-lookup': () => lookupAccount('favor'),
        'favor-lookup-clear': () => clearLookup('favor'),
        'favor-lookup-confirm': confirmFavorLookup,
        'trust-lookup': () => lookupAccount('trust'),
        'trust-lookup-clear': () => clearLookup('trust'),
        'trust-lookup-confirm': confirmTrustLookup,
        'trust-adjust': confirmTrustLookup,
        'trust-row-edit': () => { const qq = button.dataset.qq || ''; const q = $('#trust-lookup-qq'); if (q) { q.value = qq; q.focus(); } lookups.trust = qq; renderLookup('trust'); },
        'dependency-add': confirmDependencyLookup,
        'dependency-lookup': () => lookupAccount('dependency'),
        'dependency-lookup-clear': () => clearLookup('dependency'),
        'dependency-lookup-confirm': confirmDependencyLookup,
        'favors-toggle': () => { favorsExpanded = !favorsExpanded; favorVisible = 10; renderFavors(); },
        'favors-more': () => { favorVisible += 10; renderFavors(); },
        'trust-toggle': () => { trustExpanded = !trustExpanded; trustVisible = 10; renderTrustRows(); },
        'trust-more': () => { trustVisible += 10; renderTrustRows(); },
        'mem-more': () => { memoryVisible += 20; renderMemoryGroups(MEMORY_GROUPS.reduce((n, g) => n + ((g.items || []).length), 0)); },
        'mem-collapse': () => { memoryVisible = 20; renderMemoryGroups(MEMORY_GROUPS.reduce((n, g) => n + ((g.items || []).length), 0)); },
        'favor-stage-save': actFavorStageSave,
        'favor-stage-reset': actFavorStageReset,
        'favor-save': () => actFavorSave(button),
      'favor-lock': () => actFavorLock(button),
      'dependency-save': () => actDependencySave(button),
      'dependency-entries': () => actDependencyEntries(button),
      'dependency-lock': () => actDependencyLock(button),
              'favors-refresh': () => loadState(true),
      'trust-refresh': async (button) => {
        const before = button.textContent;
        button.disabled = true;
        button.textContent = '读取中…';
        try {
          const res = await runEntry('trust_refresh', {}, 90000);
          const count = (res && res.profiles) ? res.profiles.length : 0;
          text('trust-status', count ? ('已读取 ' + count + ' 人') : '没有可读取的账号');
          toast('信任度已刷新', 'ok');
          await loadState(false);
        } catch (err) {
          toast('刷新信任度失败：' + (err && err.message ? err.message : err), 'err');
        } finally {
          button.disabled = false;
          button.textContent = before;
        }
      },
        'mem-window': actMemWindow,
        'mem-toggle': toggleMemBody,
        'mem-refresh': loadMemoryOverview,
        'report-preview': () => actReportPreview(button),
        'report-now': () => actReportNow(button),
        'mail-test-send': () => actMailTestSend(button),
        'mem-edit': () => actMemEdit(button.dataset.id, button.dataset.group),
        'mem-save': () => actMemSave(button.dataset.id),
        'mem-cancel': () => loadMemoryOverview(),
        'mem-add': actMemAdd,
        'mem-compress': () => actMemCompress('all', button),
        'mem-compress-group': () => actMemCompress('group', button),
        'mem-compress-personal': () => actMemCompress('personal', button),
        'mem-compress-status': async () => { try { renderCompressStatus(await runEntry('memory_compress_status', {}, 30000)); } catch (err) { toast('读取失败：' + err.message, 'err'); } },
        'qzone-status': actQzoneStatus,
        'qzone-feeds': actQzoneFeeds,
        'qzone-generate': actQzoneGenerate,
        'qzone-post': actQzonePost,
        'bili-status': actBiliStatus,
        'bili-run': actBiliRun,
        'mail-status': actMailStatus,
        'mail-check': actMailCheck,
        'mail-bindings': loadMailBindings,
        'image-reset-quota': () => actResetQuota(button, 'image_reset_quota', '生图额度'),
        'image-reset-window': () => actResetQuota(button, 'image_reset_quota', button.dataset.label || '生图额度', button.dataset.window),
        'reply-reset-window': () => actResetQuota(button, 'reply_reset_quota', button.dataset.label || '回复额度', button.dataset.window),
        'mail-reset-quota': () => actResetQuota(button, 'mail_reset_quota', '邮箱限速'),
      };
      const fn = handlers[act];
      if (fn) fn();
    });

    document.addEventListener('click', (event) => {
      const btn = event.target.closest('[data-unbind-email]');
      if (btn) actMailUnbind(btn.dataset.unbindEmail || '');
    });

    // 全局提示：别把未保存的修改丢掉
    $$('[data-path]').forEach((node) => {
      if (node.type === 'checkbox') return;
      node.addEventListener('change', () => setSaveStatus('有未保存的修改'));
    });

    const hash = (location.hash || '').replace(/^#/, '');
    if (hash && TITLES[hash]) {
      showTab(hash);
      return;
    }
    try {
      const last = localStorage.getItem('neko_qq.tab');
      if (last && TITLES[last]) showTab(last);
    } catch (err) { /* ignore */ }
  }

  // ------------------------------------------------------------------ boot
  bind();
  window.addEventListener('hashchange', () => {
    const name = (location.hash || '').replace(/^#/, '');
    if (name && TITLES[name]) showTab(name);
  });
  setSaveStatus('连接插件…');
  loadState(false);
  window.addEventListener('error', (event) => {
    if (event && event.message) toast('页面脚本错误：' + event.message, 'err');
  });
})();
