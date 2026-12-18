(() => {
  'use strict';

  const AVATAR_COLORS = [
    '#3b6e8c', '#7c5c8a', '#2f7d6e', '#a85d44',
    '#556b8d', '#8c6d3f', '#4b7b57', '#9a5063',
    '#4d6d7a', '#7f6246',
  ];

  const state = {
    accounts: [],
    currentQQ: '',
    pcQQRunning: false,
    qqVersion: '',
    groups: [],
    contacts: [],
    recentExports: [],
    activeTab: 'group', // group | c2c | history
    searchQuery: '',
    onlySelected: false,
    visibleLimit: 120,
    selectedMap: new Map(), // key: `${type}:${id}` -> item
    scope: 'all', // all | recent | date
    isExporting: false,
    currentTaskId: null,
    pollTimer: null,
    lastResult: null,
    cacheInfo: { exists: false, has_msg_db: false, size_mb: 0, synced_at: '' },
    theme: 'paper',
  };

  const $ = (id) => document.getElementById(id);

  function avatarHue(seed) {
    let h = 0;
    const s = String(seed || '');
    for (let i = 0; i < s.length; i++) h = ((h * 31) + s.charCodeAt(i)) >>> 0;
    return AVATAR_COLORS[h % AVATAR_COLORS.length];
  }

  function itemKey(type, id) {
    return `${type}:${id}`;
  }

  function escapeHtml(str) {
    return String(str ?? '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  function showToast(msg, isError = false) {
    const stack = $('toastStack');
    const el = document.createElement('div');
    el.className = 'toast-item' + (isError ? ' error' : '');
    el.textContent = msg;
    stack.appendChild(el);
    setTimeout(() => {
      el.style.opacity = '0';
      setTimeout(() => el.remove(), 220);
    }, isError ? 4600 : 3000);
  }

  async function apiGet(url) {
    const res = await fetch(url, { cache: 'no-store' });
    const data = await res.json();
    if (!res.ok || data.ok === false) {
      throw new Error(data.error || `请求失败 (${res.status})`);
    }
    return data;
  }

  async function apiPost(url, body) {
    const res = await fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body || {}),
    });
    const data = await res.json();
    if (!res.ok || data.ok === false) {
      throw new Error(data.error || `操作失败 (${res.status})`);
    }
    return data;
  }

  function applyTheme(theme) {
    state.theme = theme === 'ink' ? 'ink' : 'paper';
    document.documentElement.setAttribute('data-theme', state.theme);
    $('iconMoon').toggleAttribute('hidden', state.theme === 'ink');
    $('iconSun').toggleAttribute('hidden', state.theme !== 'ink');
  }

  function showGlobalBanner(msg) {
    const b = $('globalBanner');
    if (!msg) {
      b.hidden = true;
      return;
    }
    $('globalBannerText').textContent = msg;
    b.hidden = false;
  }

  function updateCacheDisplay(cacheInfo) {
    state.cacheInfo = cacheInfo || { exists: false, has_msg_db: false, size_mb: 0, synced_at: '' };
    const mb = state.cacheInfo.size_mb || 0;
    const label = mb >= 1024 ? `${(mb / 1024).toFixed(2)} GB` : `${mb.toFixed(0)} MB`;
    $('cacheBtnLabel').textContent = mb > 0 ? `缓存 ${label}` : '临时缓存';
    $('cacheSizeVal').textContent = mb > 0 ? label : '0 MB（暂无）';
    $('cacheSyncVal').textContent = state.cacheInfo.synced_at || '尚未同步消息库';
  }

  function updateStatusBar() {
    const acct = state.accounts.find((a) => a.qq === state.currentQQ);
    const dot = $('qqStatusDot');
    const txt = $('qqStatusText');
    dot.className = 'status-dot';

    if (!acct) {
      dot.classList.add('warn');
      txt.textContent = '未检测到本地 QQ 数据目录';
      return;
    }

    const verPart = state.qqVersion ? ` · QQNT ${state.qqVersion}` : '';
    const dbSize = acct.nt_msg_mb >= 1024
      ? `${(acct.nt_msg_mb / 1024).toFixed(2)} GB`
      : `${acct.nt_msg_mb} MB`;

    if (acct.is_active_pc) {
      dot.classList.add('ok');
      txt.textContent = `已连接主号 ${acct.qq}${verPart} · 消息库 ${dbSize}`;
      showGlobalBanner('');
    } else {
      dot.classList.add('warn');
      txt.textContent = `账号 ${acct.qq} 当前未在电脑版 QQ 登录`;
      showGlobalBanner(`当前电脑版 QQ 未登录 ${acct.qq}，无法实时提取密钥。请先在电脑上登录该账号，再点「重新检测」。`);
    }
  }

  function renderAccountSelector() {
    const wrap = $('accountPickerWrap');
    const sel = $('accountSelect');
    if (state.accounts.length <= 1) {
      wrap.hidden = true;
      return;
    }
    wrap.hidden = false;
    sel.innerHTML = state.accounts.map((a) => {
      const tag = a.is_active_pc ? '（在线）' : '（历史）';
      const sz = a.nt_msg_mb >= 1024 ? `${(a.nt_msg_mb / 1024).toFixed(1)}G` : `${Math.round(a.nt_msg_mb)}M`;
      return `<option value="${escapeHtml(a.qq)}" ${a.qq === state.currentQQ ? 'selected' : ''}>${escapeHtml(a.qq)} ${tag} · ${sz}</option>`;
    }).join('');
  }

  function getFilteredItems() {
    const source = state.activeTab === 'group' ? state.groups : state.contacts;
    const q = state.searchQuery.trim().toLowerCase();
    return source.filter((item) => {
      if (state.onlySelected && !state.selectedMap.has(itemKey(item.type, item.id))) {
        return false;
      }
      if (!q) return true;
      const hay = `${item.display_name || ''} ${item.name || ''} ${item.remark || ''} ${item.id || ''}`.toLowerCase();
      return hay.includes(q);
    });
  }

  function renderLedger() {
    $('tabCountGroup').textContent = state.groups.length;
    $('tabCountC2c').textContent = state.contacts.length;
    $('tabCountHistory').textContent = state.recentExports.length;

    const isHistory = state.activeTab === 'history';
    $('ledgerToolbar').hidden = isHistory;
    $('ledgerLoading').hidden = true;

    if (isHistory) {
      $('chatList').hidden = true;
      $('loadMoreWrap').hidden = true;
      renderHistoryList();
      return;
    }

    $('historyList').hidden = true;
    $('searchInput').placeholder = state.activeTab === 'group'
      ? '搜索群名、备注或群号…'
      : '搜索好友备注、昵称或 QQ 号…';

    const items = getFilteredItems();
    if (items.length === 0) {
      $('chatList').hidden = true;
      $('loadMoreWrap').hidden = true;
      $('ledgerEmpty').hidden = false;
      if (state.searchQuery.trim()) {
        $('ledgerEmptyTitle').textContent = `没有找到包含「${state.searchQuery.trim()}」的${state.activeTab === 'group' ? '群聊' : '联系人'}`;
        $('ledgerEmptySub').textContent = '可以换个关键词试试，或直接输入群号 / QQ 号。';
        $('btnLedgerEmptyAction').hidden = false;
      } else if (state.onlySelected) {
        $('ledgerEmptyTitle').textContent = '当前分类下还没有已勾选的会话';
        $('ledgerEmptySub').textContent = '取消「仅看已选」后即可浏览全部列表。';
        $('btnLedgerEmptyAction').textContent = '显示全部列表';
        $('btnLedgerEmptyAction').hidden = false;
      } else {
        $('ledgerEmptyTitle').textContent = '暂无可显示的会话';
        $('ledgerEmptySub').textContent = '请确认电脑版 QQ 已登录并点右上角「刷新列表」。';
        $('btnLedgerEmptyAction').hidden = true;
      }
      return;
    }

    $('ledgerEmpty').hidden = true;
    const listEl = $('chatList');
    listEl.hidden = false;

    const slice = items.slice(0, state.visibleLimit);
    listEl.innerHTML = slice.map((item) => {
      const key = itemKey(item.type, item.id);
      const isSel = state.selectedMap.has(key);
      const initial = (item.display_name || '?')[0].toUpperCase();
      const hue = avatarHue(item.id);
      const originHtml = (item.remark && item.name && item.remark !== item.name)
        ? `<span class="chat-origin">原名：${escapeHtml(item.name)}</span>`
        : '';
      const subRight = item.type === 'group'
        ? `<span>${item.member_count || 0} 人</span>`
        : (item.signature ? `<span>${escapeHtml(item.signature)}</span>` : '');
      const idPrefix = item.type === 'group' ? '群号' : 'QQ';

      return `
        <div class="chat-item${isSel ? ' selected' : ''}" data-key="${escapeHtml(key)}" role="checkbox" aria-checked="${isSel}">
          <div class="chat-check" aria-hidden="true">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>
          </div>
          <div class="chat-avatar" style="background:${hue}">${escapeHtml(initial)}</div>
          <div class="chat-info">
            <div class="chat-title-row">
              <span class="chat-name">${escapeHtml(item.display_name)}</span>
              ${originHtml}
            </div>
            <div class="chat-sub">
              <span>${idPrefix} ${escapeHtml(item.id)}</span>
              ${subRight}
            </div>
          </div>
        </div>
      `;
    }).join('');

    const remaining = items.length - slice.length;
    if (remaining > 0) {
      $('loadMoreWrap').hidden = false;
      $('btnLoadMore').textContent = `加载更多（剩余 ${remaining} 项，建议直接搜索更快）`;
    } else {
      $('loadMoreWrap').hidden = true;
    }
  }

  function renderHistoryList() {
    const listEl = $('historyList');
    if (!state.recentExports.length) {
      listEl.hidden = true;
      $('ledgerEmpty').hidden = false;
      $('ledgerEmptyTitle').textContent = '还没有历史导出记录';
      $('ledgerEmptySub').textContent = '在左侧勾选群聊或好友并点击「开始导出」后，记录会保留在这里方便回溯。';
      $('btnLedgerEmptyAction').hidden = true;
      return;
    }

    $('ledgerEmpty').hidden = true;
    listEl.hidden = false;
    listEl.innerHTML = state.recentExports.map((rec, idx) => {
      const names = (rec.items || []).slice(0, 4).map((it) => `${it.display_name}（${it.message_count}条）`).join('、');
      const more = (rec.items || []).length > 4 ? ` 等 ${rec.items.length} 个会话` : '';
      const firstHtml = (rec.items || []).flatMap((it) => it.files || []).find((f) => f.toLowerCase().endsWith('.html')) || '';
      return `
        <div class="history-card">
          <div class="history-head">
            <span class="history-time">${escapeHtml(rec.exported_at)} · 账号 ${escapeHtml(rec.account_qq)}</span>
            <span class="history-time">耗时 ${escapeHtml(rec.elapsed_sec)}s</span>
          </div>
          <div class="history-meta">共 ${rec.total_targets} 个会话 / ${rec.total_messages} 条消息</div>
          <div class="chat-sub" style="margin-top:4px">${escapeHtml(names + more)}</div>
          <div class="history-files">
            <button type="button" class="btn-secondary" data-open-dir="${escapeHtml(rec.output_dir)}">打开导出文件夹</button>
            ${firstHtml ? `<button type="button" class="btn-secondary" data-open-file="${escapeHtml(firstHtml)}">打开 HTML 预览</button>` : ''}
          </div>
        </div>
      `;
    }).join('');
  }

  function renderSelectedTray() {
    const count = state.selectedMap.size;
    $('selectedCountBadge').textContent = count;
    $('btnClearSelection').hidden = count === 0;
    updateExportButtonState();

    const chipsEl = $('selectedChips');
    if (count === 0) {
      chipsEl.innerHTML = '<div class="selected-placeholder">请在左侧勾选要导出的群聊或私聊好友</div>';
      return;
    }

    const entries = Array.from(state.selectedMap.entries());
    const maxChips = 10;
    const shown = entries.slice(0, maxChips).map(([key, item]) => `
      <span class="sel-chip">
        <span class="sel-chip-name">${escapeHtml(item.display_name)}</span>
        <button type="button" class="sel-chip-rm" data-rm-key="${escapeHtml(key)}" aria-label="移除">×</button>
      </span>
    `);
    if (entries.length > maxChips) {
      shown.push(`<span class="sel-chip">其余 ${entries.length - maxChips} 个会话…</span>`);
    }
    chipsEl.innerHTML = shown.join('');
  }

  function getSelectedFormats() {
    const fmts = [];
    if ($('fmtJson').checked) fmts.push('json');
    if ($('fmtTxt').checked) fmts.push('txt');
    if ($('fmtHtml').checked) fmts.push('html');
    return fmts;
  }

  function updateExportButtonState() {
    const btn = $('btnStartExport');
    const lbl = $('btnStartExportLabel');
    const count = state.selectedMap.size;
    const fmts = getSelectedFormats();
    if (state.isExporting) {
      btn.disabled = true;
      lbl.textContent = '正在导出中…';
      return;
    }
    btn.disabled = count === 0 || fmts.length === 0 || !state.currentQQ;
    if (count === 0) {
      lbl.textContent = '请先在左侧勾选会话';
    } else if (fmts.length === 0) {
      lbl.textContent = '请至少选择一种导出格式';
    } else {
      lbl.textContent = `开始导出（已选 ${count} 个会话）`;
    }
  }

  function toggleSelectionByKey(key) {
    if (state.selectedMap.has(key)) {
      state.selectedMap.delete(key);
    } else {
      const [type, id] = key.split(':');
      const pool = type === 'group' ? state.groups : state.contacts;
      const item = pool.find((x) => x.id === id);
      if (item) state.selectedMap.set(key, item);
    }
    // 原地更新对应行，不重置滚动条
    const row = $('chatList').querySelector(`[data-key="${CSS.escape(key)}"]`);
    if (row) {
      const isSel = state.selectedMap.has(key);
      row.classList.toggle('selected', isSel);
      row.setAttribute('aria-checked', String(isSel));
    }
    renderSelectedTray();
    if (state.onlySelected) renderLedger();
  }

  async function loadCatalog(qq, force = false) {
    if (!qq) return;
    $('ledgerLoading').hidden = false;
    $('chatList').hidden = true;
    $('ledgerEmpty').hidden = true;
    $('loadMoreWrap').hidden = true;
    $('btnRefresh').disabled = true;

    try {
      const data = await apiGet(`/api/catalog?qq=${encodeURIComponent(qq)}&force=${force ? '1' : '0'}`);
      state.groups = data.groups || [];
      state.contacts = data.contacts || [];
      state.visibleLimit = 120;
      updateCacheDisplay(data.cache);
      renderLedger();
      if (force) showToast(`已刷新 ${state.groups.length} 个群聊与 ${state.contacts.length} 条联系人目录`);
    } catch (err) {
      $('ledgerLoading').hidden = true;
      $('ledgerEmpty').hidden = false;
      $('ledgerEmptyTitle').textContent = '目录读取未完成';
      $('ledgerEmptySub').textContent = err.message;
      showToast(err.message, true);
    } finally {
      $('btnRefresh').disabled = false;
    }
  }

  async function bootstrap(forceCatalog = false) {
    $('btnRefresh').disabled = true;
    try {
      const data = await apiGet('/api/bootstrap');
      state.accounts = data.accounts || [];
      state.pcQQRunning = !!data.pc_qq_running;
      state.qqVersion = data.qq_version || '';
      state.recentExports = (data.settings && data.settings.recent_exports) || [];

      if (data.settings) {
        if (data.settings.output_dir && !$('outputDirInput').value) {
          $('outputDirInput').value = data.settings.output_dir;
        }
        applyTheme(data.settings.theme || 'paper');
        $('optCleanAfter').checked = !!data.settings.auto_clean_cache;
      }

      if (!state.currentQQ || !state.accounts.some((a) => a.qq === state.currentQQ)) {
        state.currentQQ = state.accounts.length ? state.accounts[0].qq : '';
      }

      renderAccountSelector();
      updateStatusBar();
      const curAcct = state.accounts.find((a) => a.qq === state.currentQQ);
      if (curAcct) {
        updateCacheDisplay(curAcct.cache);
        await loadCatalog(state.currentQQ, forceCatalog);
      } else {
        $('ledgerLoading').hidden = true;
        $('ledgerEmpty').hidden = false;
        $('ledgerEmptyTitle').textContent = '未找到本地 QQ 数据';
        $('ledgerEmptySub').textContent = '请先打开并登录电脑版 QQ，然后点击右上角「刷新列表」。';
      }
      updateExportButtonState();
    } catch (err) {
      showGlobalBanner(`初始化失败：${err.message}`);
      showToast(err.message, true);
    } finally {
      $('btnRefresh').disabled = false;
    }
  }

  async function startExport() {
    const targets = Array.from(state.selectedMap.values()).map((it) => ({
      type: it.type,
      id: it.id,
      uid: it.uid || '',
    }));
    const formats = getSelectedFormats();
    if (!targets.length || !formats.length) return;

    let limit = 0;
    let start_ts = null;
    let end_ts = null;

    if (state.scope === 'recent') {
      limit = Math.max(1, parseInt($('limitInput').value, 10) || 200);
    } else if (state.scope === 'date') {
      const sd = $('startDate').value;
      const ed = $('endDate').value;
      if (sd) start_ts = Math.floor(new Date(`${sd}T00:00:00`).getTime() / 1000);
      if (ed) end_ts = Math.floor(new Date(`${ed}T23:59:59`).getTime() / 1000);
      if (start_ts && end_ts && start_ts > end_ts) {
        showToast('开始日期不能晚于结束日期', true);
        return;
      }
    }

    const output_dir = $('outputDirInput').value.trim();
    if (!output_dir) {
      showToast('请先填写或选择一个保存位置', true);
      return;
    }

    state.isExporting = true;
    updateExportButtonState();
    $('resultCard').hidden = true;
    $('progressCard').hidden = false;
    $('progressTitle').textContent = '正在启动导出任务…';
    $('progressPct').textContent = '2%';
    $('progressFill').style.width = '2%';
    $('progressLogs').innerHTML = '';

    try {
      const res = await apiPost('/api/export', {
        qq: state.currentQQ,
        targets,
        formats,
        export_media: $('optMedia').checked,
        with_id: $('optWithId').checked,
        force_sync_db: $('optForceSync').checked,
        clean_after: $('optCleanAfter').checked,
        limit,
        start_ts,
        end_ts,
        output_dir,
      });
      state.currentTaskId = res.task_id;
      pollTask(res.task_id);
    } catch (err) {
      state.isExporting = false;
      updateExportButtonState();
      $('progressTitle').textContent = `无法开始导出：${err.message}`;
      showToast(err.message, true);
    }
  }

  async function pollTask(taskId) {
    clearTimeout(state.pollTimer);
    try {
      const data = await apiGet(`/api/tasks/${encodeURIComponent(taskId)}`);
      const task = data.task;
      $('progressTitle').textContent = task.message || '处理中…';
      $('progressPct').textContent = `${task.progress || 0}%`;
      $('progressFill').style.width = `${task.progress || 0}%`;
      const logsEl = $('progressLogs');
      logsEl.innerHTML = (task.logs || []).map((l) => `<div>${escapeHtml(l)}</div>`).join('');
      logsEl.scrollTop = logsEl.scrollHeight;

      if (task.status === 'running') {
        state.pollTimer = setTimeout(() => pollTask(taskId), 450);
        return;
      }

      state.isExporting = false;
      updateExportButtonState();

      if (task.status === 'done' && task.result) {
        state.lastResult = task.result;
        if (task.result.cache) updateCacheDisplay(task.result.cache);
        renderResultCard(task.result);
        showToast(`导出完成：共 ${task.result.total_messages} 条消息`);
        // 刷新历史列表
        const boot = await apiGet('/api/bootstrap');
        state.recentExports = (boot.settings && boot.settings.recent_exports) || [];
        $('tabCountHistory').textContent = state.recentExports.length;
        if (state.activeTab === 'history') renderHistoryList();
      } else {
        showToast(task.error || '导出失败，请查看日志', true);
      }
    } catch (err) {
      state.isExporting = false;
      updateExportButtonState();
      showToast(`进度查询中断：${err.message}`, true);
    }
  }

  function renderResultCard(res) {
    $('resultCard').hidden = false;
    $('resultSummary').textContent = `${res.total_targets} 个会话 · 共 ${res.total_messages} 条 · 耗时 ${res.elapsed_sec}s`;
    const itemsEl = $('resultItems');
    let firstHtml = '';

    itemsEl.innerHTML = (res.items || []).map((it) => {
      const ms = it.media_stats || {};
      const htmlFile = (it.files || []).find((f) => f.toLowerCase().endsWith('.html'));
      if (!firstHtml && htmlFile) firstHtml = htmlFile;
      const fmts = (it.files || []).map((f) => f.split('.').pop().toUpperCase()).join(' / ');
      const mediaNote = (ms.images_total || ms.voices_total)
        ? `图片命中 ${ms.images_cached || 0}/${ms.images_total || 0} · 语音命中 ${ms.voices_cached || 0}/${ms.voices_total || 0}`
        : '无图片或语音消息';
      return `
        <div class="result-item">
          <div class="result-item-top">
            <span class="result-item-name">${escapeHtml(it.display_name)}</span>
            <span>${it.message_count} 条 · ${escapeHtml(fmts)}</span>
          </div>
          <div class="chat-sub">${escapeHtml(mediaNote)}</div>
        </div>
      `;
    }).join('');

    const htmlBtn = $('btnResultOpenHtml');
    if (firstHtml) {
      htmlBtn.hidden = false;
      htmlBtn.dataset.path = firstHtml;
    } else {
      htmlBtn.hidden = true;
    }
  }

  async function openPath(path, reveal = false) {
    try {
      await apiPost('/api/open-path', { path, reveal });
    } catch (err) {
      showToast(err.message, true);
    }
  }

  // ── 事件绑定 ────────────────────────────────────────────────────────────────

  function bindEvents() {
    // 切换分类 Tab
    document.querySelectorAll('.index-tab').forEach((btn) => {
      btn.addEventListener('click', () => {
        document.querySelectorAll('.index-tab').forEach((b) => {
          b.classList.toggle('active', b === btn);
          b.setAttribute('aria-selected', String(b === btn));
        });
        state.activeTab = btn.dataset.tab;
        state.visibleLimit = 120;
        renderLedger();
      });
    });

    // 搜索框
    $('searchInput').addEventListener('input', (e) => {
      state.searchQuery = e.target.value;
      $('btnClearSearch').hidden = !state.searchQuery;
      state.visibleLimit = 120;
      renderLedger();
    });
    $('btnClearSearch').addEventListener('click', () => {
      state.searchQuery = '';
      $('searchInput').value = '';
      $('btnClearSearch').hidden = true;
      renderLedger();
    });
    $('btnLedgerEmptyAction').addEventListener('click', () => {
      state.searchQuery = '';
      state.onlySelected = false;
      $('searchInput').value = '';
      $('btnClearSearch').hidden = true;
      $('btnOnlySelected').classList.remove('active');
      renderLedger();
    });

    // 全选 / 取消 / 仅看已选
    $('btnSelectVisible').addEventListener('click', () => {
      const items = getFilteredItems();
      const cap = 500;
      items.slice(0, cap).forEach((it) => state.selectedMap.set(itemKey(it.type, it.id), it));
      if (items.length > cap) showToast(`已勾选前 ${cap} 项（可先搜索缩小范围）`);
      renderLedger();
      renderSelectedTray();
    });
    $('btnUnselectVisible').addEventListener('click', () => {
      getFilteredItems().forEach((it) => state.selectedMap.delete(itemKey(it.type, it.id)));
      renderLedger();
      renderSelectedTray();
    });
    $('btnOnlySelected').addEventListener('click', () => {
      state.onlySelected = !state.onlySelected;
      $('btnOnlySelected').classList.toggle('active', state.onlySelected);
      renderLedger();
    });
    $('btnLoadMore').addEventListener('click', () => {
      state.visibleLimit += 200;
      renderLedger();
    });

    // 列表点击勾选（事件委托）
    $('chatList').addEventListener('click', (e) => {
      const row = e.target.closest('.chat-item');
      if (!row) return;
      toggleSelectionByKey(row.dataset.key);
    });

    // 已选芯片移除与清空
    $('selectedChips').addEventListener('click', (e) => {
      const rm = e.target.closest('.sel-chip-rm');
      if (!rm) return;
      toggleSelectionByKey(rm.dataset.rmKey);
    });
    $('btnClearSelection').addEventListener('click', () => {
      state.selectedMap.clear();
      renderLedger();
      renderSelectedTray();
    });

    // 导出历史按钮（事件委托）
    $('historyList').addEventListener('click', (e) => {
      const dirBtn = e.target.closest('[data-open-dir]');
      if (dirBtn) { openPath(dirBtn.dataset.openDir); return; }
      const fileBtn = e.target.closest('[data-open-file]');
      if (fileBtn) { openPath(fileBtn.dataset.openFile); return; }
    });

    // 导出范围切换
    document.querySelectorAll('#scopeTrack .seg-btn').forEach((btn) => {
      btn.addEventListener('click', () => {
        document.querySelectorAll('#scopeTrack .seg-btn').forEach((b) => b.classList.toggle('active', b === btn));
        state.scope = btn.dataset.scope;
        $('scopeRecentPanel').hidden = state.scope !== 'recent';
        $('scopeDatePanel').hidden = state.scope !== 'date';
      });
    });

    // 最近条数快捷按钮
    document.querySelectorAll('.chip-preset').forEach((btn) => {
      btn.addEventListener('click', () => {
        $('limitInput').value = btn.dataset.limit;
        document.querySelectorAll('.chip-preset').forEach((b) => b.classList.toggle('active', b === btn));
      });
    });
    $('limitInput').addEventListener('input', () => {
      const v = $('limitInput').value.trim();
      document.querySelectorAll('.chip-preset').forEach((b) => b.classList.toggle('active', b.dataset.limit === v));
    });

    // 格式卡片联动高亮
    ['fmtJson', 'fmtTxt', 'fmtHtml'].forEach((id) => {
      $(id).addEventListener('change', (e) => {
        e.target.closest('.format-card').classList.toggle('checked', e.target.checked);
        updateExportButtonState();
      });
    });

    // 目录选择与打开
    $('btnPickDir').addEventListener('click', async () => {
      $('btnPickDir').disabled = true;
      try {
        const res = await apiPost('/api/pick-folder', { initial: $('outputDirInput').value.trim() });
        if (res.path) {
          $('outputDirInput').value = res.path;
          await apiPost('/api/settings', { output_dir: res.path });
        }
      } catch (err) {
        showToast(err.message, true);
      } finally {
        $('btnPickDir').disabled = false;
      }
    });
    $('btnOpenOutDir').addEventListener('click', () => {
      const p = $('outputDirInput').value.trim();
      if (p) openPath(p);
    });
    $('btnResultOpenDir').addEventListener('click', () => {
      if (state.lastResult && state.lastResult.output_dir) openPath(state.lastResult.output_dir);
    });
    $('btnResultOpenHtml').addEventListener('click', (e) => {
      if (e.currentTarget.dataset.path) openPath(e.currentTarget.dataset.path);
    });

    // 顶栏操作
    $('btnRefresh').addEventListener('click', () => bootstrap(true));
    $('btnBannerRetry').addEventListener('click', () => bootstrap(true));
    $('accountSelect').addEventListener('change', (e) => {
      state.currentQQ = e.target.value;
      state.selectedMap.clear();
      renderSelectedTray();
      updateStatusBar();
      loadCatalog(state.currentQQ, false);
    });
    $('btnTheme').addEventListener('click', async () => {
      const next = state.theme === 'ink' ? 'paper' : 'ink';
      applyTheme(next);
      try { await apiPost('/api/settings', { theme: next }); } catch {}
    });

    // 缓存弹窗
    const closeCache = () => { $('cacheModal').hidden = true; };
    $('btnCacheInfo').addEventListener('click', () => { $('cacheModal').hidden = false; });
    $('btnCloseCacheModal').addEventListener('click', closeCache);
    $('btnCancelCacheModal').addEventListener('click', closeCache);
    $('cacheModal').addEventListener('click', (e) => { if (e.target === $('cacheModal')) closeCache(); });
    $('btnClearCacheNow').addEventListener('click', async () => {
      $('btnClearCacheNow').disabled = true;
      try {
        const res = await apiPost('/api/cache/clear', {});
        updateCacheDisplay({ exists: false, has_msg_db: false, size_mb: 0, synced_at: '' });
        showToast(`已清理临时缓存，释放 ${res.freed_mb} MB`);
        closeCache();
      } catch (err) {
        showToast(err.message, true);
      } finally {
        $('btnClearCacheNow').disabled = false;
      }
    });

    // 开始导出
    $('btnStartExport').addEventListener('click', startExport);
  }

  bindEvents();
  bootstrap(false);
})();
