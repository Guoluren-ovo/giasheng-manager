/* ============================================================
 * 伽声管家 · 前端单页应用
 * 原生 ES2020，无框架、无 CDN。
 * 所有接口路径 / 字段以 docs/接口约定.md 为准。
 * ============================================================ */

'use strict';

/* ------------------------------------------------------------
 * 1. 全局状态
 * ---------------------------------------------------------- */
const state = {
  page: 'overview',
  status: null,                 // GET /api/device/status
  scanning: false,              // 正在扫描/重新连接设备
  lastScan: null,               // POST /api/device/scan 的 scan 结果（中文说明/排查步骤）
  library: { items: [], summary: null, count: 0, total_bytes: 0, scanned_at: '' },
  libraryLoaded: false,
  order: null,                  // GET /api/order
  working: [],                  // 当前正在调整的顺序（非目录条目）
  history: [],                  // GET /api/order/history items
  devices: null,                // GET /api/audio/devices
  keys: { status: null, mapping: {}, actions: [] },
  lastSeq: 0,
  events: [],
  filters: { q: '', chip: 'all', sort: 'name' },
  detailName: null,
  formats: null,
  pendingFiles: [],
  targetFormat: 'mp3',
  bitrate: 192,
  results: null,
  backups: null,
  // v3 曲库删除：选中集合 / 传输忙状态 / 删除进行中
  libSel: new Set(),
  libBusy: false,
  libBusyTitle: '正在传输歌曲，请稍后再删',
  libDeleting: false,
  libBusyTimer: null,
};

/* ------------------------------------------------------------
 * 2. 工具函数
 * ---------------------------------------------------------- */

// XSS 转义：U盘文件名/标签/备注/issues 都可能含特殊字符
function escapeHtml(v) {
  if (v === null || v === undefined) return '';
  return String(v).replace(/[&<>"']/g, function (c) {
    return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
  });
}

function formatBytes(n) {
  if (n === null || n === undefined || isNaN(n)) return '—';
  if (n < 1024) return n + ' B';
  const units = ['KB', 'MB', 'GB', 'TB'];
  let i = -1, v = n;
  do { v /= 1024; i++; } while (v >= 1024 && i < units.length - 1);
  return v.toFixed(v >= 100 ? 0 : 1) + ' ' + units[i];
}

function formatDur(sec) {
  if (sec === null || sec === undefined || isNaN(sec)) return '--:--';
  sec = Math.round(sec);
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
  const mm = String(m).padStart(2, '0'), ss = String(s).padStart(2, '0');
  return h > 0 ? h + ':' + mm + ':' + ss : mm + ':' + ss;
}

function debounce(fn, ms) {
  let t = null;
  return function () {
    const args = arguments, self = this;
    clearTimeout(t);
    t = setTimeout(() => fn.apply(self, args), ms);
  };
}

function el(html) {
  const t = document.createElement('template');
  t.innerHTML = html.trim();
  return t.content.firstElementChild;
}

const $ = (sel) => document.querySelector(sel);

// 兼容性徽章文案
const COMPAT_LABEL = { ok: '兼容', warn: '需注意', bad: '不兼容' };

/* ------------------------------------------------------------
 * 3. API 封装（统一信封 {ok,data} / {ok:false,error}）
 * ---------------------------------------------------------- */

async function api(path, opts) {
  opts = opts || {};
  const method = opts.method || 'GET';
  let url = path;

  if (opts.query) {
    const qs = new URLSearchParams(opts.query).toString();
    if (qs) url += (url.includes('?') ? '&' : '?') + qs;
  }

  const init = { method, headers: Object.assign({}, opts.headers || {}) };

  if (opts.body !== undefined) {
    if (opts.raw) {
      init.body = opts.body; // 二进制 File
    } else {
      init.headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(opts.body);
    }
  }

  let resp;
  try {
    resp = await fetch(url, init);
  } catch (e) {
    if (!opts.silent) toast('网络错误：' + (e && e.message || e), 'error');
    throw e;
  }

  let data;
  try {
    data = await resp.json();
  } catch (e) {
    data = { ok: false, error: '响应解析失败（HTTP ' + resp.status + '）' };
  }

  if (!data || data.ok === false) {
    const err = (data && data.error) || ('请求失败（HTTP ' + resp.status + '）');
    if (!opts.silent) toast(err, 'error');
    throw new Error(err);
  }
  return data.data;
}

// 按钮 loading / 禁用态，防重复点击
function withLoading(btn, fn) {
  if (!btn) return Promise.resolve().then(fn);
  const original = btn.disabled;
  btn.disabled = true;
  btn.classList.add('loading');
  return Promise.resolve()
    .then(fn)
    .finally(function () {
      btn.disabled = original;
      btn.classList.remove('loading');
    });
}

/* ------------------------------------------------------------
 * 4. Toast 与模态框
 * ---------------------------------------------------------- */

function toast(msg, type, ms) {
  const wrap = $('#toast-wrap');
  const t = document.createElement('div');
  t.className = 'toast toast-' + (type || 'info');
  t.textContent = msg;
  wrap.appendChild(t);
  requestAnimationFrame(() => t.classList.add('show'));
  setTimeout(() => {
    t.classList.remove('show');
    setTimeout(() => t.remove(), 300);
  }, ms || 2800);
}

// 确认模态框，返回 Promise<boolean>
function confirmModal(options) {
  return new Promise(function (resolve) {
    const root = $('#modal-root');
    const danger = !!options.danger;
    const modalIdAttr = options.modalId ? ' id="' + escapeHtml(options.modalId) + '"' : '';
    root.innerHTML =
      '<div class="modal-overlay">' +
        '<div class="modal" role="dialog"' + modalIdAttr + '>' +
          '<div class="modal-title">' + escapeHtml(options.title) + '</div>' +
          '<div class="modal-body">' + options.body + '</div>' +
          '<div class="modal-actions">' +
            '<button class="btn ghost" data-act="cancel">' + escapeHtml(options.cancelText || '取消') + '</button>' +
            '<button class="btn ' + (danger ? 'danger' : 'primary') + '" data-act="ok">' + escapeHtml(options.confirmText || '确定') + '</button>' +
          '</div>' +
        '</div>' +
      '</div>';

    const overlay = root.querySelector('.modal-overlay');
    const close = function (v) { root.innerHTML = ''; document.onkeydown = null; resolve(v); };
    overlay.addEventListener('click', function (e) { if (e.target === overlay) close(false); });
    overlay.querySelector('[data-act="cancel"]').onclick = () => close(false);
    overlay.querySelector('[data-act="ok"]').onclick = () => close(true);
    document.onkeydown = function (ev) { if (ev.key === 'Escape') close(false); };
  });
}

// 信息模态框（仅关闭）
function infoModal(title, bodyHTML) {
  return new Promise(function (resolve) {
    const root = $('#modal-root');
    root.innerHTML =
      '<div class="modal-overlay">' +
        '<div class="modal" role="dialog">' +
          '<div class="modal-title">' + escapeHtml(title) + '</div>' +
          '<div class="modal-body">' + bodyHTML + '</div>' +
          '<div class="modal-actions">' +
            '<button class="btn primary" data-act="ok">知道了</button>' +
          '</div>' +
        '</div>' +
      '</div>';
    const overlay = root.querySelector('.modal-overlay');
    const close = function () { root.innerHTML = ''; document.onkeydown = null; resolve(); };
    overlay.addEventListener('click', function (e) { if (e.target === overlay) close(); });
    overlay.querySelector('[data-act="ok"]').onclick = close;
    document.onkeydown = function (ev) { if (ev.key === 'Escape') close(); };
  });
}

/* ------------------------------------------------------------
 * 5. 路由 / 页面切换
 * ---------------------------------------------------------- */

const PAGES = ['overview', 'library', 'order', 'import', 'audio', 'keys', 'backups', 'music'];

function navigate(page) {
  state.page = page;
  if (location.hash !== '#/' + page) history.replaceState(null, '', '#/' + page);
  document.querySelectorAll('.page').forEach(p => p.classList.toggle('active', p.id === 'page-' + page));
  document.querySelectorAll('.nav-item').forEach(b => b.classList.toggle('active', b.dataset.page === page));
  const init = PAGE_INIT[page];
  if (init) init();
}

window.addEventListener('hashchange', function () {
  const h = location.hash.replace('#/', '');
  navigate(PAGES.includes(h) ? h : 'overview');
});

/* ------------------------------------------------------------
 * 6. 总览页
 * ---------------------------------------------------------- */

async function loadOverview() {
  await Promise.all([refreshStatus(), refreshLibrary(), refreshKeysStatus()]);
  renderOverview();
}

async function refreshStatus() {
  try {
    state.status = await api('/api/device/status', { silent: true });
    updateSidebar();
  } catch (e) { /* 静默：轮询不打扰 */ }
}

// 读取按键监听/HID 接口状态（仅用于总览设备卡展示，静默失败不打扰）
async function refreshKeysStatus() {
  try {
    const st = await api('/api/keys/status', { silent: true });
    state.keys.status = Object.assign({}, state.keys.status || {}, st);
  } catch (e) { /* 静默 */ }
}

/* ---------- 扫描设备 / 重新连接设备（两个按钮同一套交互） ---------- */

const SCAN_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><circle cx="11" cy="11" r="7"/><path d="M21 21l-4.3-4.3"/><path d="M11 8v6M8 11h6"/></svg>';
const RECONNECT_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M20 11a8 8 0 0 0-14.6-4.6L4 8"/><path d="M4 4v4h4"/><path d="M4 13a8 8 0 0 0 14.6 4.6L20 16"/><path d="M20 20v-4h-4"/></svg>';

function scanActionButtons(compact) {
  const busy = !!state.scanning;
  const cls = compact ? 'btn sm ' : 'btn ';
  const dis = busy ? ' disabled' : '';
  const spin = '<span class="scan-spin"></span>';
  return '<span class="scan-actions' + (compact ? ' compact' : '') + '" data-scan-wrap="1">' +
    '<button class="' + cls + 'primary" data-scan="1" type="button"' + dis + '>' +
      (busy ? spin : SCAN_SVG) + (busy ? '正在扫描…' : '扫描设备') + '</button>' +
    '<button class="' + cls + 'ghost" data-scan="1" type="button"' + dis + '>' +
      (busy ? spin : RECONNECT_SVG) + (busy ? '正在重连…' : '重新连接设备') + '</button>' +
  '</span>';
}

function bindScanButtons(root) {
  if (!root) return;
  root.querySelectorAll('[data-scan]').forEach(function (b) {
    b.onclick = function () { scanDevice(); };
  });
}

function scanStepsHtml(scan) {
  scan = scan || {};
  const steps = (scan.steps || []).map(function (s) { return '<li>' + escapeHtml(s) + '</li>'; }).join('');
  const meta = [];
  if (scan.checked_at) meta.push('时间 ' + scan.checked_at);
  if (scan.elapsed_sec != null) meta.push('用时 ' + scan.elapsed_sec + ' 秒');
  if (scan.attempts) meta.push('探测 ' + scan.attempts + ' 次');
  return '<p style="margin:0 0 10px">' + escapeHtml(scan.message || '') + '</p>' +
    (steps ? '<div class="scan-steps"><div class="scan-steps-title">排查步骤</div><ol>' + steps + '</ol></div>' : '') +
    (meta.length ? '<div class="text-3 small" style="margin-top:10px">' + escapeHtml(meta.join(' · ')) + '</div>' : '');
}

async function scanDevice() {
  if (state.scanning) return;
  state.scanning = true;
  const foot = document.querySelector('.sidebar-foot');
  const stxt = $('#sidebar-status');
  if (foot) foot.classList.add('scanning');
  if (stxt) stxt.textContent = '正在扫描设备…';
  if (state.page === 'overview') renderOverview();

  let res = null;
  let errMsg = '';
  try {
    res = await api('/api/device/scan', { method: 'POST', body: { wait: 3 }, silent: true });
  } catch (e) {
    errMsg = (e && e.message) || String(e);
  }
  if (!res) {
    state.scanning = false;
    if (foot) foot.classList.remove('scanning');
    updateSidebar();
    if (state.page === 'overview') renderOverview();
    await infoModal('扫描设备失败', '<p style="margin:0 0 10px">' + escapeHtml(errMsg || '未知错误') + '</p>' +
      '<div class="scan-steps"><div class="scan-steps-title">排查步骤</div><ol>' +
      '<li>确认服务窗口（伽声管家）仍在运行</li><li>刷新页面后重试</li><li>仍失败可重启伽声管家</li></ol></div>');
    return;
  }

  // 设备状态 + 按键状态写回全局（刷新期间按钮保持“正在扫描…”禁用）
  state.status = res;
  state.lastScan = res.scan || null;
  if (res.keys) state.keys.status = Object.assign({}, state.keys.status || {}, res.keys, { device: res.keys.device });

  // 成功则顺带刷新 曲库 / 顺序 / 音频 / 按键 相关数据
  const scan = res.scan || {};
  if (res.connected) {
    const jobs = [refreshLibrary()];
    if (state.page === 'overview') jobs.push(loadOverviewDefaultSafe());
    await Promise.allSettled(jobs);
  }
  state.scanning = false;
  if (foot) foot.classList.remove('scanning');
  updateSidebar();
  if (state.page === 'overview') renderOverview();
  if (res.connected) {
    if (state.page === 'library') renderLibrary();
    if (state.page === 'audio') refreshAudio();
    if (state.page === 'order') loadOrderPage();
    if (state.page === 'keys') loadKeysPage();
  }

  if (res.connected && scan.complete) {
    toast('已连接：' + (res.device_name || '伽声耳机') + ' · 盘符 ' + res.drive + ' · ' + (res.entry_count || 0) + ' 个条目', 'success', 3600);
  } else if (res.connected) {
    await infoModal('设备已连接（部分能力受限）', scanStepsHtml(scan));
  } else {
    await infoModal('未找到伽声耳机', scanStepsHtml(scan));
  }
}

// 与 loadOverviewDefault 相同但不会抛错（供扫描流程 await）
async function loadOverviewDefaultSafe() {
  try { await loadOverviewDefault(); } catch (e) { /* 忽略 */ }
}

async function refreshLibrary() {
  try {
    const data = await api('/api/library');
    state.library = {
      items: data.items || [],
      summary: data.summary || null,
      count: data.count || (data.items || []).length,
      total_bytes: data.total_bytes || 0,
      scanned_at: data.scanned_at || '',
    };
    state.libraryLoaded = true;
  } catch (e) { /* 错误已 toast */ }
}

function updateSidebar() {
  const dot = $('#sidebar-dot');
  const txt = $('#sidebar-status');
  if (!state.status) { dot.classList.remove('on'); txt.textContent = '未检测到设备'; return; }
  if (state.status.connected) {
    dot.classList.add('on');
    txt.textContent = state.status.device_name || '已连接';
  } else {
    dot.classList.remove('on');
    txt.textContent = '未检测到设备';
  }
}

function renderOverview() {
  const box = $('#page-overview');
  const s = state.status;
  const lib = state.library;

  // 曲库统计
  const sum = lib.summary || { ok: 0, warn: 0, bad: 0 };
  const totalDur = lib.items.reduce((a, it) => a + (it.duration_sec || 0), 0);

  let devCard;
  if (!s) {
    devCard = '<div class="empty">' + EMPTY_SVG + '<div class="empty-title">正在探测设备…</div>' +
      '<div class="mt-16">' + scanActionButtons(false) + '</div></div>';
  } else if (!s.connected) {
    const ls = state.lastScan;
    devCard =
      '<div class="empty">' + EMPTY_SVG +
      '<div class="empty-title">未检测到伽声耳机</div>' +
      '<div class="text-2 small" style="max-width:560px">请通过 USB 数据线连接耳机并开机，然后点击下方按钮；扫描会在 3 秒内持续探测，插入后自动识别。' +
      (s.message ? '<br>提示：' + escapeHtml(s.message) : '') + '</div>' +
      (ls && !ls.found ? '<div class="scan-steps" style="max-width:560px;text-align:left"><div class="scan-steps-title">排查步骤</div><ol>' +
        (ls.steps || []).map(function (t) { return '<li>' + escapeHtml(t) + '</li>'; }).join('') + '</ol></div>' : '') +
      '<div class="mt-16">' + scanActionButtons(false) + '</div>' +
      (ls && ls.checked_at ? '<div class="text-3 small" style="margin-top:10px">上次扫描 ' + escapeHtml(ls.checked_at) + ' · 用时 ' + ls.elapsed_sec + ' 秒 · 探测 ' + ls.attempts + ' 次</div>' : '') +
      '</div>';
  } else {
    const fat = s.fat32 || {};
    const usb = s.usb_audio || {};
    const ks = state.keys.status || {};
    const writable = s.raw_access ? '可写（原始访问）' : '受限访问';
    const ls = state.lastScan;
    let keysCell;
    if (ks.connected) {
      keysCell = '<span class="badge ok">已连接</span> <span class="text-2 small">' + escapeHtml((ks.device && ks.device.name) || 'HID 按键接口') + '</span>';
    } else if (ks.listening) {
      keysCell = '<span class="badge warn">监听中 · 未连上接口</span>' + (ks.error ? ' <span class="text-3 small">' + escapeHtml(ks.error) + '</span>' : '');
    } else {
      keysCell = '<span class="badge ghost">监听已关闭</span> <span class="text-2 small">可在「按键映射」页开启</span>';
    }
    devCard =
      '<div class="card glow">' +
        '<div class="card-title">设备连接状态' + scanActionButtons(true) + '</div>' +
        '<dl class="kv">' +
          '<dt>耳机名</dt><dd>' + escapeHtml(s.device_name || '—') + '</dd>' +
          '<dt>VID : PID</dt><dd class="mono">' + escapeHtml(s.vid || '—') + ' : ' + escapeHtml(s.pid || '—') + '</dd>' +
          '<dt>盘符</dt><dd class="mono">' + escapeHtml(s.drive || '—') + (s.drive_path ? '（' + escapeHtml(s.drive_path) + '）' : '') + '</dd>' +
          '<dt>文件系统</dt><dd>' + escapeHtml(s.filesystem || '—') + '</dd>' +
          '<dt>FAT32 状态</dt><dd>' + (fat.supported ? '<span class="badge ok">已识别</span>' : '<span class="badge warn">未识别</span>') +
            ' <span class="text-2 small">' + escapeHtml(writable) + (fat.entry_count != null ? ' · ' + fat.entry_count + ' 个条目' : '') + '</span></dd>' +
          '<dt>USB 音频</dt><dd>' + (usb.speaker ? '<span class="badge info">扬声器 ' + escapeHtml(usb.speaker) + '</span>' : '<span class="text-3">未检测到</span>') +
            (usb.mic ? ' <span class="badge ghost">麦克风 ' + escapeHtml(usb.mic) + '</span>' : '') + '</dd>' +
          '<dt>按键接口</dt><dd>' + keysCell + '</dd>' +
        '</dl>' +
        (ls && ls.checked_at ? '<div class="text-3 small" style="margin-top:10px">上次扫描 ' + escapeHtml(ls.checked_at) + ' · 用时 ' + ls.elapsed_sec + ' 秒 · 探测 ' + ls.attempts + ' 次' +
          (ls.complete ? '' : ' · <span class="warn-text">部分能力受限</span>') + '</div>' : '') +
      '</div>';
  }

  // 存储用量
  const total = s ? s.total_bytes : 0;
  const used = s ? s.used_bytes : 0;
  const free = s ? s.free_bytes : 0;
  const pct = total > 0 ? Math.min(100, (used / total) * 100) : 0;
  const storageCard =
    '<div class="card">' +
      '<div class="card-title">存储用量</div>' +
      '<div class="stat-row">' +
        '<div class="stat"><div class="num">' + formatBytes(used) + '</div><div class="lbl">已用</div></div>' +
        '<div class="stat"><div class="num">' + formatBytes(free) + '</div><div class="lbl">可用</div></div>' +
        '<div class="stat"><div class="num">' + formatBytes(total) + '</div><div class="lbl">总容量</div></div>' +
      '</div>' +
      '<div class="storage-bar mt-16"><div class="storage-fill" style="width:' + pct.toFixed(1) + '%"></div></div>' +
    '</div>';

  // 曲库统计
  const libCard =
    '<div class="card">' +
      '<div class="card-title">曲库统计' +
        (lib.scanned_at ? '<span class="small text-3">扫描于 ' + escapeHtml(lib.scanned_at) + '</span>' : '') +
      '</div>' +
      '<div class="stat-row">' +
        '<div class="stat"><div class="num">' + lib.count + '</div><div class="lbl">总曲数</div></div>' +
        '<div class="stat ok"><div class="num">' + (sum.ok || 0) + '</div><div class="lbl">兼容</div></div>' +
        '<div class="stat warn"><div class="num">' + (sum.warn || 0) + '</div><div class="lbl">需注意</div></div>' +
        '<div class="stat bad"><div class="num">' + (sum.bad || 0) + '</div><div class="lbl">不兼容</div></div>' +
        '<div class="stat"><div class="num">' + formatDur(totalDur) + '</div><div class="lbl">总时长</div></div>' +
      '</div>' +
    '</div>';

  // 默认输出设备（异步补渲染）
  const defaultCard = '<div class="card" id="overview-default-card"><div class="card-title">当前默认输出设备</div><div class="text-3 small">加载中…</div></div>';

  box.innerHTML =
    '<div class="page-head"><div><h1 class="page-title">总览</h1><p class="page-desc">设备连接、存储、曲库与音频输出一览</p></div>' +
      '<div class="page-actions">' + scanActionButtons(false) + '</div></div>' +
    '<div class="grid-2">' + devCard + storageCard + '</div>' +
    '<div class="grid-2 mt-16">' + libCard + defaultCard + '</div>' +
    '<div class="card mt-16">' +
      '<div class="card-title">快捷操作</div>' +
      '<div class="gap-10">' +
        '<button class="btn ghost" id="ov-rescan">重新扫描曲库</button>' +
        '<button class="btn danger" id="ov-eject">安全弹出耳机</button>' +
      '</div>' +
    '</div>';

  // 扫描 / 重新连接按钮绑定（顶栏、设备卡、空状态卡共用 data-scan）
  bindScanButtons(box);

  // 快捷操作绑定
  $('#ov-rescan').onclick = function () {
    withLoading(this, async () => {
      const data = await api('/api/library/scan');
      state.library = { items: data.items || [], summary: data.summary || null, count: data.count || (data.items || []).length, total_bytes: data.total_bytes || 0, scanned_at: data.scanned_at || '' };
      renderOverview(); toast('曲库已重新扫描', 'success');
    });
  };
  $('#ov-eject').onclick = function () {
    withLoading(this, async () => {
      const ok = await confirmModal({
        title: '安全弹出耳机',
        body: '弹出后耳机将断开连接，试听与曲库操作将不可用。确定弹出？',
        confirmText: '安全弹出',
        danger: true,
      });
      if (!ok) return;
      const res = await api('/api/device/eject', { method: 'POST', body: {} });
      const msgs = (res && res.messages || []).join('；');
      toast('已弹出' + (msgs ? '：' + msgs : ''), 'success');
      refreshStatus();
    });
  };

  // 默认输出设备卡片
  loadOverviewDefault();
}

async function loadOverviewDefault() {
  const card = $('#overview-default-card');
  if (!card) return;
  try {
    const data = await api('/api/audio/devices');
    state.devices = data;
    const def = (data.devices || []).find(d => d.id === data.default_id);
    if (!def) {
      card.innerHTML = '<div class="card-title">当前默认输出设备</div><div class="text-3 small">未找到默认设备</div>';
      return;
    }
    card.innerHTML =
      '<div class="card-title">当前默认输出设备</div>' +
      '<div class="dev-name">' + escapeHtml(def.name) +
        (def.is_headphone ? '<span class="badge ok">伽声耳机</span>' : '') +
        (def.is_default ? '<span class="badge info">默认</span>' : '') +
      '</div>' +
      '<div class="dev-meta">状态：' + escapeHtml(def.state || '—') + ' · 音量 ' + Math.round((def.volume || 0) * 100) + '%' +
        (def.muted ? ' · 已静音' : '') + '</div>';
  } catch (e) {
    card.innerHTML = '<div class="card-title">当前默认输出设备</div><div class="error-text small">加载失败</div>';
  }
}

/* ------------------------------------------------------------
 * 7. 曲库页
 * ---------------------------------------------------------- */

function filteredLibrary() {
  const { q, chip, sort } = state.filters;
  let list = state.library.items.slice();

  if (q) {
    const ql = q.toLowerCase();
    list = list.filter(it =>
      (it.name || '').toLowerCase().includes(ql) ||
      (it.title || '').toLowerCase().includes(ql) ||
      (it.artist || '').toLowerCase().includes(ql) ||
      (it.album || '').toLowerCase().includes(ql)
    );
  }
  if (chip === 'favorite') list = list.filter(it => it.favorite);
  else if (chip !== 'all') list = list.filter(it => it.compat && it.compat.level === chip);

  const rank = { ok: 0, warn: 1, bad: 2 };
  list.sort(function (a, b) {
    if (sort === 'duration') return (a.duration_sec || 0) - (b.duration_sec || 0);
    if (sort === 'size') return (a.size || 0) - (b.size || 0);
    if (sort === 'compat') return rank[a.compat && a.compat.level] - rank[b.compat && b.compat.level];
    return (a.name || '').localeCompare(b.name || '', 'zh-CN');
  });
  return list;
}

function renderLibrary() {
  const box = $('#page-library');
  const list = filteredLibrary();

  const chips = [
    ['all', '全部'], ['ok', '兼容'], ['warn', '需注意'], ['bad', '不兼容'], ['favorite', '收藏'],
  ].map(function ([v, label]) {
    return '<button class="chip' + (state.filters.chip === v ? ' active' : '') + '" data-chip="' + v + '" type="button">' + label + '</button>';
  }).join('');

  box.innerHTML =
    '<div class="page-head"><div><h1 class="page-title">曲库</h1><p class="page-desc">耳机 U 盘内的音频文件、兼容性标注与试听</p></div></div>' +
    '<div class="toolbar">' +
      '<div class="search"><input class="input" id="lib-search" type="search" placeholder="搜索文件名 / 标题 / 艺术家 / 专辑" value="' + escapeHtml(state.filters.q) + '"></div>' +
      '<div class="chips">' + chips + '</div>' +
      '<div class="spacer"></div>' +
      '<select class="select" id="lib-sort" style="max-width:170px">' +
        '<option value="name"' + (state.filters.sort === 'name' ? ' selected' : '') + '>按文件名</option>' +
        '<option value="duration"' + (state.filters.sort === 'duration' ? ' selected' : '') + '>按时长</option>' +
        '<option value="size"' + (state.filters.sort === 'size' ? ' selected' : '') + '>按大小</option>' +
        '<option value="compat"' + (state.filters.sort === 'compat' ? ' selected' : '') + '>按兼容性</option>' +
      '</select>' +
    '</div>' +
    '<div class="lib-delete-bar" id="lib-delete-bar">' +
      '<label class="lib-select-all-wrap"><input type="checkbox" class="lib-check" id="lib-select-all" aria-label="全选">全选</label>' +
      '<span class="lib-selected-count" id="lib-selected-count">已选 0 首</span>' +
      '<button class="btn sm danger" id="lib-batch-delete" type="button" disabled>删除所选（0）</button>' +
      '<span class="lib-busy-note" id="lib-busy-note" hidden>正在传输歌曲，暂时不能删除</span>' +
      '<span class="lib-delete-tip">从耳机 U 盘 F: 永久删除，不进回收站</span>' +
    '</div>' +
    '<div id="lib-list"></div>' +
    '<div class="song-foot" id="lib-foot"></div>';

  // 工具条事件
  $('#lib-search').addEventListener('input', debounce(function (e) {
    state.filters.q = e.target.value.trim();
    renderLibrary();
    const inp = $('#lib-search'); if (inp) inp.focus();
    inp.setSelectionRange(inp.value.length, inp.value.length);
  }, 160));

  box.querySelectorAll('.chip').forEach(c => {
    c.onclick = function () { state.filters.chip = c.dataset.chip; renderLibrary(); };
  });
  $('#lib-sort').onchange = function (e) { state.filters.sort = e.target.value; renderLibrary(); };

  const allSel = $('#lib-select-all');
  if (allSel) allSel.onchange = function () {
    const names = filteredLibrary().map(function (it) { return it.name; });
    if (allSel.checked) names.forEach(function (n) { state.libSel.add(n); });
    else state.libSel.clear();
    libUpdateSelectionUI();
  };
  const batchDel = $('#lib-batch-delete');
  if (batchDel) batchDel.onclick = function () {
    const names = Array.from(state.libSel);
    if (!names.length) return;
    libAskDelete(names, batchDel);
  };

  renderLibraryList(list);
  libRefreshBusy();
}

function renderLibraryList(list) {
  const wrap = $('#lib-list');
  if (!wrap) return;

  if (!state.libraryLoaded) {
    wrap.innerHTML = '<div class="song-list">' +
      '<div class="skeleton"></div><div class="skeleton"></div><div class="skeleton"></div><div class="skeleton"></div></div>';
    return;
  }
  if (!list.length) {
    wrap.innerHTML = '<div class="empty">' + EMPTY_SVG +
      '<div class="empty-title">' + (state.library.items.length ? '没有符合条件的曲目' : '曲库为空') + '</div>' +
      '<div class="text-2 small">' + (state.library.items.length ? '尝试调整搜索或筛选条件。' : '可在「导入与转码」页把电脑音频导入耳机。') + '</div></div>';
    $('#lib-foot').textContent = '共 0 首';
    libUpdateSelectionUI();
    return;
  }

  wrap.innerHTML = '<div class="song-list">' + list.map(function (it, i) {
    const lv = it.compat && it.compat.level;
    const issues = (it.compat && it.compat.issues || []).map(escapeHtml).join('\n');
    const meta = [
      it.bitrate_kbps ? it.bitrate_kbps + ' kbps' : '',
      it.sample_rate ? (it.sample_rate / 1000) + ' kHz' : '',
      it.channels === 1 ? '单声道' : it.channels === 2 ? '立体声' : '',
      it.bits_per_sample ? it.bits_per_sample + ' bit' : '',
    ].filter(Boolean).join(' · ');

    return '<div class="song-row" data-name="' + escapeHtml(it.name) + '">' +
      '<input type="checkbox" class="lib-check lib-row-check" data-name="' + escapeHtml(it.name) + '" aria-label="选择 ' + escapeHtml(it.name) + '">' +
      '<span class="song-idx">' + (i + 1) + '</span>' +
      '<span class="badge ext ext-badge">' + escapeHtml((it.ext || it.format || '').toUpperCase()) + '</span>' +
      '<span class="song-name" title="' + escapeHtml(it.name) + '">' + escapeHtml(it.name) + '</span>' +
      '<span class="song-meta">' + escapeHtml(meta || '—') + '</span>' +
      '<span class="song-dur">' + formatDur(it.duration_sec) + '</span>' +
      '<span class="song-size">' + formatBytes(it.size) + '</span>' +
      '<span class="song-compat"><span class="badge ' + lv + '" title="' + issues + '">' + COMPAT_LABEL[lv] + '</span></span>' +
      '<button class="star-btn' + (it.favorite ? ' on' : '') + '" data-act="fav" type="button" title="收藏">' + STAR_SVG + '</button>' +
      '<button class="btn sm ghost" data-act="preview" type="button">试听</button>' +
      '<button class="btn sm danger-ghost lib-del-btn" data-act="delete" type="button" title="从耳机 U 盘永久删除">删除</button>' +
    '</div>';
  }).join('') + '</div>';

  $('#lib-foot').textContent = '筛选后 ' + list.length + ' / 共 ' + state.library.items.length + ' 首';

  // 行内事件
  wrap.querySelectorAll('.song-row').forEach(row => {
    const name = row.dataset.name;
    const favBtn = row.querySelector('[data-act="fav"]');
    const prevBtn = row.querySelector('[data-act="preview"]');
    const checkBox = row.querySelector('.lib-row-check');
    const delBtn = row.querySelector('.lib-del-btn');

    favBtn.onclick = function (e) { e.stopPropagation(); toggleFavorite(name, favBtn); };
    prevBtn.onclick = function (e) { e.stopPropagation(); playByName(name); };
    if (checkBox) checkBox.onchange = function () {
      if (checkBox.checked) state.libSel.add(name); else state.libSel.delete(name);
      libUpdateSelectionUI();
    };
    if (delBtn) delBtn.onclick = function (e) { e.stopPropagation(); libAskDelete([name], delBtn); };
    row.onclick = function (e) {
      if (e.target.closest('input,button')) return;
      openDetail(name);
    };
    row.ondblclick = function (e) {
      if (e.target.closest('input,button')) return;
      playByName(name);
    };
  });

  // 选中集合仅保留当前曲库中仍存在的条目
  const alive = new Set(state.library.items.map(function (it) { return it.name; }));
  Array.from(state.libSel).forEach(function (n) { if (!alive.has(n)) state.libSel.delete(n); });
  libUpdateSelectionUI();
}

/* ---------- v3 曲库删除：忙状态 / 选中 / 确认 / 执行 ---------- */

async function libRefreshBusy() {
  try {
    const st = await api('/api/music/earphone/status', { silent: true });
    state.libBusy = !!(st && st.busy);
  } catch (e) { state.libBusy = false; }
  libApplyBusyUI();
}

function libApplyBusyUI() {
  const busy = state.libBusy;
  const note = $('#lib-busy-note');
  if (note) note.hidden = !busy;
  document.querySelectorAll('.lib-del-btn').forEach(function (b) {
    b.disabled = busy || state.libDeleting;
    b.title = busy ? state.libBusyTitle : '从耳机 U 盘永久删除';
  });
  const batch = $('#lib-batch-delete');
  if (batch) batch.title = busy ? state.libBusyTitle : '';
  libUpdateSelectionUI();
}

function libUpdateSelectionUI() {
  const count = state.libSel.size;
  const countEl = $('#lib-selected-count');
  if (countEl) countEl.textContent = '已选 ' + count + ' 首';
  const batch = $('#lib-batch-delete');
  if (batch) {
    batch.textContent = '删除所选（' + count + '）';
    batch.disabled = state.libBusy || state.libDeleting || count === 0;
  }
  const all = $('#lib-select-all');
  if (all) {
    const names = filteredLibrary().map(function (it) { return it.name; });
    const visible = names.filter(function (n) { return state.libSel.has(n); });
    all.checked = names.length > 0 && visible.length === names.length;
    all.indeterminate = visible.length > 0 && visible.length < names.length;
    all.disabled = names.length === 0;
  }
  document.querySelectorAll('.lib-row-check').forEach(function (cb) {
    cb.checked = state.libSel.has(cb.dataset.name);
  });
}

async function libAskDelete(names, triggerBtn) {
  if (state.libDeleting) return;
  await libRefreshBusy();
  if (state.libBusy) { toast('正在传输歌曲，请稍后再删', 'error'); return; }
  const alive = state.library.items.map(function (it) { return it.name; });
  const list = (names || []).filter(function (n) { return alive.indexOf(n) >= 0; });
  if (!list.length) return;
  const ok = await confirmModal({
    modalId: 'lib-delete-confirm',
    title: '确认删除耳机歌曲',
    danger: true,
    confirmText: '永久删除',
    cancelText: '取消',
    body: libBuildDeleteModalBody(list),
  });
  if (!ok) return;
  libDelete(list, triggerBtn);
}

function libBuildDeleteModalBody(names) {
  const byName = {};
  state.library.items.forEach(function (it) { byName[it.name] = it; });
  const items = names.map(function (n) {
    const it = byName[n] || {};
    return { name: n, size: it.size || 0, sizeText: formatBytes(it.size || 0) };
  });
  const shown = items.slice(0, 8);
  const li = shown.map(function (it) {
    return '<li class="lib-del-item"><span class="lib-del-name">' + escapeHtml(it.name) +
      '</span><span class="lib-del-size">' + escapeHtml(it.sizeText) + '</span></li>';
  }).join('');
  const extra = items.length > 8 ? '<li class="lib-del-item">… 等共 ' + items.length + ' 首</li>' : '';
  const totalBytes = items.reduce(function (a, it) { return a + it.size; }, 0);
  return '<div class="lib-del-warn">以下歌曲将从耳机 U 盘 F: <b>永久删除</b>，不进回收站，也不会自动备份。</div>' +
    '<ul class="lib-del-list">' + li + extra + '</ul>' +
    '<div class="lib-del-total">共 ' + items.length + ' 首 · 合计 ' + escapeHtml(formatBytes(totalBytes)) + '</div>';
}

async function libDelete(names, triggerBtn) {
  if (state.libDeleting) return;
  state.libDeleting = true;
  const prevText = triggerBtn ? triggerBtn.textContent : '';
  const batch = $('#lib-batch-delete');
  const batchPrev = batch ? batch.textContent : '';
  if (triggerBtn) {
    triggerBtn.disabled = true;
    triggerBtn.classList.add('loading');
  }
  if (batch && batch !== triggerBtn) {
    batch.disabled = true;
    batch.textContent = '删除中…';
  }
  try {
    libStopIfPlaying(names);
    const data = await api('/api/library/delete', { method: 'POST', body: { names: names.slice() } });
    const dc = data.deleted_count || 0, fc = data.failed_count || 0;
    const rem = data.remaining;
    toast('已删除 ' + dc + ' 首，剩余 ' + rem + ' 首', dc ? 'success' : 'info');
    if (fc > 0 && data.failed && data.failed.length) {
      const f0 = data.failed[0];
      toast('有 ' + fc + ' 首未删除：' + (f0.name || '') + ' — ' + (f0.error || ''), 'error', 5000);
    }
    // 本地即时移除（大小写不敏感）
    const lower = function (s) { return String(s || '').toLowerCase(); };
    const delNames = (data.deleted || []).map(function (d) { return d.name; });
    state.library.items = state.library.items.filter(function (it) {
      return !delNames.some(function (n) { return lower(n) === lower(it.name); });
    });
    Array.from(state.libSel).forEach(function (n) {
      if (!state.library.items.some(function (it) { return lower(it.name) === lower(n); })) state.libSel.delete(n);
    });
    state.library.count = state.library.items.length;
    state.library.total_bytes = state.library.items.reduce(function (a, it) { return a + (it.size || 0); }, 0);
    if (state.detailName && delNames.some(function (n) { return lower(n) === lower(state.detailName); })) closeDrawer();

    await refreshLibrary(); // GET /api/library，不带 refresh=1，不调用 scan
    if (state.page === 'library') renderLibrary();
    await refreshStatus();
    if (state.page === 'order') { await loadOrder(); renderOrder(); }
    if (typeof musicState !== 'undefined' && musicState.initialized && typeof musicRefreshInEar === 'function') {
      await musicRefreshInEar();
    }
  } catch (e) {
    /* api() 已 toast 中文 error；按钮状态在 finally 恢复 */
  } finally {
    state.libDeleting = false;
    if (triggerBtn) {
      triggerBtn.disabled = false;
      triggerBtn.classList.remove('loading');
      triggerBtn.textContent = prevText;
    }
    if (batch && batch !== triggerBtn) {
      batch.classList.remove('loading');
      batch.textContent = batchPrev;
    }
    libRefreshBusy();
    libUpdateSelectionUI();
  }
}

function libStopIfPlaying(names) {
  if (player.idx < 0 || !player.queue.length) return;
  const cur = player.queue[player.idx];
  if (!cur) return;
  const lower = function (s) { return String(s || '').toLowerCase(); };
  const hit = (names || []).some(function (n) { return lower(n) === lower(cur.name); });
  if (!hit) return;
  audioEl.pause();
  audioEl.removeAttribute('src');
  audioEl.load();
  player.queue = player.queue.filter(function (_, i) { return i !== player.idx; });
  player.idx = -1;
  const bar = $('#player-bar');
  if (bar) bar.classList.add('hidden');
  const pn = $('#pb-name'); if (pn) pn.textContent = '';
  const pt = $('#pb-time'); if (pt) pt.textContent = '0:00 / 0:00';
  const pp = $('#pb-progress'); if (pp) pp.value = 0;
}

function findItem(name) {
  return state.library.items.find(it => it.name === name);
}

async function toggleFavorite(name, btn) {
  const item = findItem(name);
  if (!item) return;
  const fav = !item.favorite;
  try {
    const updated = await api('/api/library/item', { method: 'PATCH', body: { name, favorite: fav } });
    if (updated && updated.favorite !== undefined) Object.assign(item, updated);
    else item.favorite = fav;
    if (btn) btn.classList.toggle('on', item.favorite);
    toast(fav ? '已加入收藏' : '已取消收藏', 'success');
  } catch (e) { /* 已 toast */ }
}

async function playByName(name) {
  const item = findItem(name);
  if (!item) return;
  player.setQueue(filteredLibrary());
  const idx = player.queue.findIndex(q => q.name === name);
  player.playAt(idx >= 0 ? idx : 0);
}

/* ---------- 详情抽屉 ---------- */

function openDetail(name) {
  state.detailName = name;
  const item = findItem(name);
  if (!item) return;
  ensureDrawer();
  renderDrawer(item);
  loadDetailMeta(name);
}

function ensureDrawer() {
  if ($('#drawer')) return;
  const mask = el('<div class="drawer-mask" id="drawer-mask"></div>');
  const drawer = el('<aside class="drawer" id="drawer"></aside>');
  mask.onclick = closeDrawer;
  document.body.appendChild(mask);
  document.body.appendChild(drawer);
}

function closeDrawer() {
  const d = $('#drawer'), m = $('#drawer-mask');
  if (d) d.classList.remove('show');
  if (m) m.classList.remove('show');
  state.detailName = null;
  setTimeout(() => { if (d && !d.classList.contains('show')) { d.remove(); m && m.remove(); } }, 220);
}

async function loadDetailMeta(name) {
  try {
    const detail = await api('/api/library/detail', { query: { name } });
    const item = findItem(name);
    if (item && detail) {
      // 只合并元数据字段，避免覆盖本地标注（标签/评分/收藏/备注）
      const metaKeys = ['title', 'artist', 'album', 'format', 'codec', 'bitrate_kbps',
        'sample_rate', 'channels', 'bits_per_sample', 'duration_sec', 'size', 'has_cover'];
      metaKeys.forEach(k => { if (detail[k] !== undefined) item[k] = detail[k]; });
      renderDrawer(item);
    }
  } catch (e) { /* 详情补充失败不阻塞 */ }
}

function renderDrawer(item) {
  const drawer = $('#drawer');
  if (!drawer) return;
  const c = item.compat || { level: 'warn', issues: [] };

  const stars = [1, 2, 3, 4, 5].map(n =>
    '<button type="button" class="rate-star' + (item.rating >= n ? ' on' : '') + '" data-rate="' + n + '">' + STAR_SVG + '</button>'
  ).join('');

  const tags = (item.tags || []).map(t =>
    '<span class="tag-chip">' + escapeHtml(t) + '<button type="button" data-tag="' + escapeHtml(t) + '" title="移除">×</button></span>'
  ).join('');

  const metaRows = [
    ['标题', item.title], ['艺术家', item.artist], ['专辑', item.album],
    ['格式', item.format], ['编码', item.codec],
    ['码率', item.bitrate_kbps ? item.bitrate_kbps + ' kbps' : null],
    ['采样率', item.sample_rate ? item.sample_rate + ' Hz' : null],
    ['声道', item.channels === 1 ? '单声道' : item.channels === 2 ? '立体声' : null],
    ['位深', item.bits_per_sample ? item.bits_per_sample + ' bit' : null],
    ['时长', formatDur(item.duration_sec)], ['大小', formatBytes(item.size)],
    ['路径', item.path],
  ].filter(r => r[1] !== null && r[1] !== undefined && r[1] !== '');

  drawer.innerHTML =
    '<div class="drawer-head">' +
      '<div><div class="drawer-title">' + escapeHtml(item.name) + '</div>' +
      '<div class="drawer-sub">' + escapeHtml(item.path || '') + '</div></div>' +
      '<button class="icon-btn" id="drawer-close" type="button" title="关闭"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M6 6l12 12M18 6L6 18"/></svg></button>' +
    '</div>' +

    '<div class="card mb-16"><div class="card-title">兼容性</div>' +
      '<span class="badge ' + c.level + '">' + COMPAT_LABEL[c.level] + '</span>' +
      (c.issues && c.issues.length ? '<ul class="mt-16 small text-2">' + c.issues.map(i => '<li>' + escapeHtml(i) + '</li>').join('') + '</ul>' : '<div class="text-3 small mt-16">无兼容性问题提示</div>') +
    '</div>' +

    '<div class="card mb-16"><div class="card-title">完整元数据</div>' +
      '<dl class="kv">' + metaRows.map(r => '<dt>' + escapeHtml(r[0]) + '</dt><dd>' + escapeHtml(r[1]) + '</dd>').join('') + '</dl>' +
    '</div>' +

    '<div class="card mb-16">' +
      '<div class="card-title">评分</div>' +
      '<div class="rating">' + stars + '</div>' +
    '</div>' +

    '<div class="card mb-16">' +
      '<div class="gap-10" style="justify-content:space-between"><div class="card-title" style="margin:0">收藏</div>' +
      '<label class="switch"><input type="checkbox" id="drawer-fav"' + (item.favorite ? ' checked' : '') + '><span class="track"></span></label></div>' +
    '</div>' +

    '<div class="card mb-16">' +
      '<div class="field-label">标签（回车添加，点击 × 删除）</div>' +
      '<div class="tag-editor" id="tag-editor">' + tags + '<input id="tag-input" type="text" placeholder="添加标签…"></div>' +
    '</div>' +

    '<div class="card mb-16">' +
      '<div class="field-label">备注</div>' +
      '<textarea class="input" id="note-input" rows="3" placeholder="记录这首曲子的备注…">' + escapeHtml(item.note || '') + '</textarea>' +
    '</div>' +

    '<div class="gap-10">' +
      '<button class="btn primary" id="drawer-save" type="button">保存标注</button>' +
      '<button class="btn ghost" id="drawer-preview" type="button">试听</button>' +
    '</div>';

  $('#drawer-mask').classList.add('show');
  drawer.classList.add('show');

  // 绑定事件
  $('#drawer-close').onclick = closeDrawer;

  drawer.querySelectorAll('.rate-star').forEach(btn => {
    btn.onclick = function () { saveRating(item, +btn.dataset.rate); };
  });

  $('#drawer-fav').onchange = function (e) { saveFavorite(item, e.target.checked); };

  const tagInput = $('#tag-input');
  tagInput.onkeydown = function (e) {
    if (e.key === 'Enter') { e.preventDefault(); addTag(item, tagInput.value); }
  };
  drawer.querySelectorAll('.tag-chip button').forEach(btn => {
    btn.onclick = function () { removeTag(item, btn.dataset.tag); };
  });

  const noteInput = $('#note-input');
  noteInput.onblur = debounce(function () { saveNote(item, noteInput.value); }, 300);
  $('#drawer-save').onclick = function () {
    withLoading(this, async () => { await saveNote(item, noteInput.value, true); });
  };
  $('#drawer-preview').onclick = function () { playByName(item.name); };
}

async function saveRating(item, rating) {
  try {
    const updated = await api('/api/library/item', { method: 'PATCH', body: { name: item.name, rating } });
    Object.assign(item, updated || { rating });
    renderDrawer(item);
    toast('评分已保存', 'success');
  } catch (e) { /* 已 toast */ }
}

async function saveFavorite(item, fav) {
  try {
    const updated = await api('/api/library/item', { method: 'PATCH', body: { name: item.name, favorite: fav } });
    Object.assign(item, updated || { favorite: fav });
    toast(fav ? '已加入收藏' : '已取消收藏', 'success');
  } catch (e) { /* 已 toast */ }
}

async function addTag(item, raw) {
  const tag = (raw || '').trim();
  if (!tag) return;
  const tags = (item.tags || []).slice();
  if (!tags.includes(tag)) tags.push(tag);
  try {
    const updated = await api('/api/library/item', { method: 'PATCH', body: { name: item.name, tags } });
    Object.assign(item, updated || { tags });
    renderDrawer(item);
  } catch (e) { /* 已 toast */ }
}

async function removeTag(item, tag) {
  const tags = (item.tags || []).filter(t => t !== tag);
  try {
    const updated = await api('/api/library/item', { method: 'PATCH', body: { name: item.name, tags } });
    Object.assign(item, updated || { tags });
    renderDrawer(item);
  } catch (e) { /* 已 toast */ }
}

let noteSaved = true;
async function saveNote(item, note, silent) {
  if (!noteSaved) return;
  noteSaved = false;
  try {
    const updated = await api('/api/library/item', { method: 'PATCH', body: { name: item.name, note: note } });
    Object.assign(item, updated || { note });
    if (!silent) toast('备注已保存', 'success');
  } catch (e) { /* 已 toast */ } finally { noteSaved = true; }
}

/* ------------------------------------------------------------
 * 8. 播放顺序页
 * ---------------------------------------------------------- */

async function loadOrderPage() {
  await Promise.all([loadOrder(), loadHistory()]);
  renderOrder();
}

async function loadOrder() {
  try {
    const data = await api('/api/order');
    state.order = data;
    const nonDir = (data.entries || []).filter(e => !e.is_dir);

    if (Array.isArray(data.pending_plan) && data.pending_plan.length && !data.up_to_date) {
      const ok = await confirmModal({
        title: '发现未应用的草稿顺序',
        body: '后端存在尚未应用的草稿播放顺序，是否载入草稿作为当前调整顺序？',
        confirmText: '载入草稿',
        cancelText: '使用当前顺序',
      });
      if (ok) {
        const byName = {};
        nonDir.forEach(e => { byName[e.name] = e; });
        const fromPlan = data.pending_plan.map(n => byName[n]).filter(Boolean);
        nonDir.forEach(e => { if (!fromPlan.find(w => w.name === e.name)) fromPlan.push(e); });
        state.working = fromPlan;
      } else {
        state.working = nonDir.slice();
      }
    } else {
      state.working = nonDir.slice();
    }
  } catch (e) { state.working = []; }
}

async function loadHistory() {
  try {
    const h = await api('/api/order/history');
    state.history = h.items || [];
  } catch (e) { state.history = []; }
}

function orderNames() { return state.working.map(e => e.name); }

function renderOrder() {
  const box = $('#page-order');
  const o = state.order;

  let banner = '';
  if (o && o.mode === 'name_fallback') {
    banner = '<div class="notice warn"><strong>降级模式：</strong>当前无法读取真实 FAT 目录顺序，按文件名排序展示，重排能力受限。</div>';
  }

  const rows = state.working.map(function (e, i) {
    return '<div class="ord-row" data-idx="' + i + '">' +
      '<span class="drag-handle" draggable="true" title="拖拽调整顺序"><svg viewBox="0 0 24 24" fill="currentColor"><circle cx="9" cy="6" r="1.6"/><circle cx="15" cy="6" r="1.6"/><circle cx="9" cy="12" r="1.6"/><circle cx="15" cy="12" r="1.6"/><circle cx="9" cy="18" r="1.6"/><circle cx="15" cy="18" r="1.6"/></svg></span>' +
      '<span class="ord-idx">' + (i + 1) + '</span>' +
      '<span class="badge ext">' + escapeHtml((e.name.split('.').pop() || '').toUpperCase()) + '</span>' +
      '<span class="ord-name" title="' + escapeHtml(e.name) + '">' + escapeHtml(e.name) + '</span>' +
      '<span class="ord-btns">' +
        '<button class="icon-btn" data-dir="up" type="button" title="上移"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M6 15l6-6 6 6"/></svg></button>' +
        '<button class="icon-btn" data-dir="down" type="button" title="下移"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M6 9l6 6 6-6"/></svg></button>' +
      '</span>' +
    '</div>';
  }).join('');

  box.innerHTML =
    '<div class="page-head"><div><h1 class="page-title">播放顺序</h1><p class="page-desc">耳机按 U 盘 FAT 目录顺序播放，本页调整的是真实播放顺序</p></div></div>' +
    banner +
    '<div class="notice info">耳机机身按 U 盘 FAT 目录顺序播放；此处调整会改写根目录条目顺序，改前自动备份、改后回读校验，可在历史里回滚。</div>' +
    '<div class="ord-list" id="ord-list">' + (rows || '<div class="empty">' + EMPTY_SVG + '<div class="empty-title">暂无曲目</div></div>') + '</div>' +
    '<div class="order-action-bar">' +
      '<button class="btn ghost" id="ord-undo" type="button">撤销未保存改动</button>' +
      '<button class="btn ghost" id="ord-save" type="button">保存草稿</button>' +
      '<div class="spacer" style="flex:1"></div>' +
      '<button class="btn ghost" id="ord-preview" type="button">预览差异</button>' +
      '<button class="btn primary" id="ord-apply" type="button">应用重排</button>' +
      '<button class="btn danger" id="ord-rollback" type="button">回滚最近一次</button>' +
    '</div>' +
    '<details class="history" id="order-history"><summary>重排历史（' + state.history.length + '）</summary><div id="history-list"></div></details>';

  bindOrderDrag();
  renderHistory();

  $('#ord-undo').onclick = function () {
    withLoading(this, async () => { await loadOrder(); renderOrder(); toast('已撤销未保存改动', 'success'); });
  };
  $('#ord-save').onclick = function () { savePlan(this); };
  $('#ord-preview').onclick = function () { previewOrder(); };
  $('#ord-apply').onclick = function () { applyOrder(this); };
  $('#ord-rollback').onclick = function () { rollbackOrder(this, null); };
}

function bindOrderDrag() {
  const list = $('#ord-list');
  if (!list) return;
  let dragIdx = null;

  list.querySelectorAll('.ord-row').forEach(row => {
    const handle = row.querySelector('.drag-handle');
    handle.addEventListener('dragstart', function (e) {
      dragIdx = +row.dataset.idx;
      row.classList.add('dragging');
      e.dataTransfer.effectAllowed = 'move';
    });
    handle.addEventListener('dragend', function () { row.classList.remove('dragging'); });
    row.addEventListener('dragover', function (e) { e.preventDefault(); });
    row.addEventListener('drop', function (e) {
      e.preventDefault();
      const to = +row.dataset.idx;
      if (dragIdx !== null && to !== dragIdx) moveItem(dragIdx, to);
      dragIdx = null;
    });
    row.querySelectorAll('[data-dir]').forEach(btn => {
      btn.onclick = function () {
        const dir = btn.dataset.dir;
        const i = +row.dataset.idx;
        if (dir === 'up' && i > 0) moveItem(i, i - 1);
        if (dir === 'down' && i < state.working.length - 1) moveItem(i, i + 1);
      };
    });
  });
}

function moveItem(from, to) {
  const [item] = state.working.splice(from, 1);
  state.working.splice(to, 0, item);
  renderOrder();
}

async function savePlan(btn) {
  if (!state.working.length) { toast('当前没有可保存的曲目', 'info'); return; }
  await withLoading(btn, async () => {
    try {
      const res = await api('/api/order/plan', { method: 'POST', body: { names: orderNames() } });
      toast('草稿已保存（' + (res.count || 0) + ' 首）', 'success');
    } catch (e) { /* 已 toast */ }
  });
}

async function previewOrder() {
  if (!state.working.length) { toast('当前没有可调整的曲目', 'info'); return; }
  try {
    const prev = await api('/api/order/preview', { method: 'POST', body: { names: orderNames() } });
    const errors = (prev.errors || []).map(e => '<li>' + escapeHtml(e) + '</li>').join('');
    await infoModal('预览差异',
      '<p>校验结果：' + (prev.valid ? '<span class="badge ok">通过</span>' : '<span class="badge bad">未通过</span>') +
      ' · 将变化 <strong>' + (prev.changed_count || 0) + '</strong> 首曲目</p>' +
      (errors ? '<ul class="error-text">' + errors + '</ul>' : ''));
  } catch (e) { /* 已 toast */ }
}

async function applyOrder(btn) {
  if (!state.working.length) { toast('当前没有可调整的曲目', 'info'); return; }
  await withLoading(btn, async () => {
    let prev;
    try {
      prev = await api('/api/order/preview', { method: 'POST', body: { names: orderNames() } });
    } catch (e) { return; }
    if (!prev.valid) {
      await infoModal('预览未通过', '<ul class="error-text">' + (prev.errors || []).map(e => '<li>' + escapeHtml(e) + '</li>').join('') + '</ul>');
      return;
    }
    const ok = await confirmModal({
      title: '应用播放顺序重排',
      body: '将调整 <strong>' + (prev.changed_count || 0) + '</strong> 首曲目的顺序。改前自动备份，改后可回读校验，可在历史里回滚。确定应用？',
      confirmText: '确认应用',
      danger: true,
    });
    if (!ok) return;
    try {
      const res = await api('/api/order/apply', { method: 'POST', body: { names: orderNames(), note: '前端应用重排' } });
      toast('已应用，备份号 ' + res.backup_id + (res.verified ? '，回读校验通过' : '，回读校验未通过'), 'success');
      await loadOrder(); await loadHistory(); renderOrder();
    } catch (e) {
      await loadOrder(); renderOrder();
    }
  });
}

async function rollbackOrder(btn, backupId) {
  await withLoading(btn, async () => {
    const ok = await confirmModal({
      title: '回滚播放顺序',
      body: backupId ? '将用备份 <span class="mono">' + escapeHtml(backupId) + '</span> 的根目录原始数据还原播放顺序，改后会回读校验。确定？' : '将用最近一次备份的根目录原始数据还原播放顺序，改后会回读校验。确定？',
      confirmText: '确认回滚',
      danger: true,
    });
    if (!ok) return;
    try {
      const body = backupId ? { backup_id: backupId } : {};
      const res = await api('/api/order/rollback', { method: 'POST', body });
      toast('已回滚到备份 ' + res.backup_id + (res.verified ? '，校验通过' : '，校验未通过'), 'success');
      await loadOrder(); await loadHistory(); renderOrder();
    } catch (e) { await loadOrder(); renderOrder(); }
  });
}

function renderHistory() {
  const wrap = $('#history-list');
  if (!wrap) return;
  if (!state.history.length) {
    wrap.innerHTML = '<div class="text-3 small" style="padding:14px 0">暂无历史记录。</div>';
    return;
  }
  wrap.innerHTML = state.history.map(function (h) {
    const before = (h.before || []).length, after = (h.after || []).length;
    const sample = (h.after || h.before || []).slice(0, 3).map(escapeHtml).join('、');
    return '<div class="history-item">' +
      '<div>' +
        '<div class="history-meta">' +
          '<span class="badge ' + (h.kind === 'rollback' ? 'info' : 'ghost') + '">' + (h.kind === 'rollback' ? '回滚' : '应用') + '</span>' +
          '<span class="mono">' + escapeHtml(h.backup_id) + '</span>' +
          '<span>' + escapeHtml(h.time || '') + '</span>' +
          (h.verified ? '<span class="badge ok">已校验</span>' : '<span class="badge warn">未校验</span>') +
        '</div>' +
        '<div class="history-summary">条目 ' + before + ' → ' + after + (h.note ? ' · 说明：' + escapeHtml(h.note) : '') + '</div>' +
        (sample ? '<div class="history-summary">顺序示例：' + sample + (after > 3 ? ' …' : '') + '</div>' : '') +
      '</div>' +
      '<div class="ord-btns"><button class="btn sm ghost" data-hist="' + escapeHtml(h.backup_id) + '" type="button">回滚到此</button></div>' +
    '</div>';
  }).join('');

  wrap.querySelectorAll('[data-hist]').forEach(btn => {
    btn.onclick = function () { rollbackOrder(btn, btn.dataset.hist); };
  });
}

/* ------------------------------------------------------------
 * 9. 导入与转码页
 * ---------------------------------------------------------- */

async function loadImportPage() {
  if (!state.formats) {
    try { state.formats = await api('/api/import/formats'); } catch (e) { state.formats = { targets: [] }; }
  }
  renderImport();
}

function renderImport() {
  const box = $('#page-import');
  const targets = (state.formats && state.formats.targets) || [];

  const cards = targets.map(t => {
    const opts = (t.options && t.options.mp3_bitrate) || [];
    return '<label class="format-card' + (state.targetFormat === t.id ? ' active' : '') + '">' +
      '<input type="radio" name="target-format" value="' + escapeHtml(t.id) + '"' + (state.targetFormat === t.id ? ' checked' : '') + '>' +
      '<div class="fc-label">' + escapeHtml(t.label) + '</div>' +
      (opts.length ? '<div class="fc-hint">可选码率：' + opts.join(' / ') + ' kbps</div>' : '<div class="fc-hint">保持原始编码复制</div>') +
    '</label>';
  }).join('');

  const bitrateOpts = targets
    .find(t => t.id === state.targetFormat)?.options?.mp3_bitrate || [];

  box.innerHTML =
    '<div class="page-head"><div><h1 class="page-title">导入与转码</h1><p class="page-desc">把电脑音频导入耳机 U 盘，可选转码为耳机兼容格式</p></div></div>' +

    '<div class="grid-2">' +
      '<div class="card">' +
        '<div class="card-title">选择电脑音频文件</div>' +
        '<div class="drop-zone" id="drop-zone">' +
          '<svg class="big-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 16V4"/><path d="M7 9l5-5 5 5"/><path d="M4 20h16"/></svg>' +
          '<div>拖拽音频文件到此处，或点击选择文件（可多选）</div>' +
          '<div class="small text-3 mt-16">支持 MP3 / FLAC / WAV / AAC 等常见音频格式</div>' +
        '</div>' +
        '<input type="file" id="file-input" accept="audio/*" multiple hidden>' +
        '<div class="file-pick-list" id="pick-list"></div>' +
      '</div>' +

      '<div class="card">' +
        '<div class="card-title">目标格式</div>' +
        '<div class="format-cards">' + cards + '</div>' +
        '<div id="bitrate-wrap" style="display:' + (state.targetFormat === 'mp3' ? 'block' : 'none') + '">' +
          '<label class="field-label">MP3 码率</label>' +
          '<select class="select" id="bitrate-select" style="max-width:200px">' +
            bitrateOpts.map(b => '<option value="' + b + '"' + (state.bitrate === b ? ' selected' : '') + '>' + b + ' kbps</option>').join('') +
          '</select>' +
        '</div>' +
        '<div class="mt-20 gap-10">' +
          '<button class="btn primary" id="import-run" type="button">开始导入</button>' +
          '<button class="btn ghost" id="import-clear" type="button">清空已选</button>' +
        '</div>' +
        '<div class="small text-3 mt-16">重名文件将自动追加「(2)」后缀，不会覆盖已有曲目。</div>' +
      '</div>' +
    '</div>' +

    '<details class="history mt-20"><summary>从电脑路径导入</summary>' +
      '<div class="card mt-16">' +
        '<label class="field-label">每行一个本机文件绝对路径</label>' +
        '<textarea class="input" id="pc-paths" rows="5" placeholder="D:\\Music\\a.flac&#10;D:\\Music\\b.mp3"></textarea>' +
        '<div class="mt-16 gap-10"><button class="btn ghost" id="pc-import" type="button">按路径导入</button></div>' +
      '</div>' +
    '</details>' +

    '<div class="card mt-20" id="result-card" style="display:none">' +
      '<div class="card-title">导入结果</div>' +
      '<div id="result-wrap"></div>' +
    '</div>';

  bindImport();
  renderPickList();
}

function bindImport() {
  const zone = $('#drop-zone');
  const input = $('#file-input');

  zone.onclick = () => input.click();
  zone.ondragover = e => { e.preventDefault(); zone.classList.add('dragover'); };
  zone.ondragleave = () => zone.classList.remove('dragover');
  zone.ondrop = e => {
    e.preventDefault();
    zone.classList.remove('dragover');
    addFiles(e.dataTransfer.files);
  };
  input.onchange = () => { addFiles(input.files); input.value = ''; };

  boxRadios();
  const br = $('#bitrate-select');
  if (br) br.onchange = e => { state.bitrate = +e.target.value; };

  $('#import-clear').onclick = function () { state.pendingFiles = []; renderPickList(); };
  $('#import-run').onclick = function () { runImport(this); };
  $('#pc-import').onclick = function () { importFromPc(this); };
}

function boxRadios() {
  document.querySelectorAll('input[name="target-format"]').forEach(r => {
    r.onchange = function () { state.targetFormat = r.value; renderImport(); };
  });
}

function addFiles(fileList) {
  const arr = Array.from(fileList || []);
  arr.forEach(f => { if (!state.pendingFiles.find(x => x.name === f.name)) state.pendingFiles.push(f); });
  renderPickList();
}

function renderPickList() {
  const wrap = $('#pick-list');
  if (!wrap) return;
  if (!state.pendingFiles.length) { wrap.innerHTML = ''; return; }
  wrap.innerHTML = state.pendingFiles.map(function (f, i) {
    return '<div class="file-pick-row">' +
      '<span class="fp-name">' + escapeHtml(f.name) + '</span>' +
      '<span class="fp-size">' + formatBytes(f.size) + '</span>' +
      '<button class="icon-btn" data-remove="' + i + '" type="button" title="移除"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M6 6l12 12M18 6L6 18"/></svg></button>' +
    '</div>';
  }).join('');
  wrap.querySelectorAll('[data-remove]').forEach(btn => {
    btn.onclick = function () {
      state.pendingFiles.splice(+btn.dataset.remove, 1);
      renderPickList();
    };
  });
}

async function runImport(btn) {
  if (!state.pendingFiles.length) { toast('请先选择要导入的文件', 'info'); return; }
  await withLoading(btn, async () => {
    const ids = [];
    for (const f of state.pendingFiles) {
      try {
        const up = await api('/api/import/upload', {
          method: 'POST',
          query: { filename: f.name },
          raw: true,
          body: f,
          headers: { 'Content-Type': 'application/octet-stream' },
        });
        ids.push(up.upload_id);
      } catch (e) { return; }
    }
    if (!ids.length) return;

    const body = {
      upload_ids: ids,
      target_format: state.targetFormat,
      mp3_bitrate: state.targetFormat === 'mp3' ? state.bitrate : null,
      overwrite: false,
    };
    try {
      const res = await api('/api/import/run', { method: 'POST', body });
      state.results = res;
      renderResults(res);
      toast('导入完成，成功 ' + (res.written || []).length + ' 个文件', 'success');
      state.pendingFiles = [];
      renderPickList();
      await refreshLibrary();
    } catch (e) { /* 已 toast */ }
  });
}

async function importFromPc(btn) {
  const ta = $('#pc-paths');
  const paths = ta.value.split(/\r?\n/).map(s => s.trim()).filter(Boolean);
  if (!paths.length) { toast('请先填写本机文件路径', 'info'); return; }
  await withLoading(btn, async () => {
    const body = {
      paths,
      target_format: state.targetFormat,
      mp3_bitrate: state.targetFormat === 'mp3' ? state.bitrate : null,
      overwrite: false,
    };
    try {
      const res = await api('/api/import/from_pc', { method: 'POST', body });
      state.results = res;
      renderResults(res);
      toast('按路径导入完成，成功 ' + (res.written || []).length + ' 个文件', 'success');
      await refreshLibrary();
    } catch (e) { /* 已 toast */ }
  });
}

function renderResults(res) {
  const card = $('#result-card');
  const wrap = $('#result-wrap');
  if (!card || !wrap) return;
  card.style.display = 'block';
  const rows = (res.results || []).map(r =>
    '<tr>' +
      '<td>' + escapeHtml(r.source_name || '—') + '</td>' +
      '<td>' + escapeHtml(r.target_name || '—') + '</td>' +
      '<td>' + formatBytes(r.target_size) + '</td>' +
      '<td>' + formatDur(r.duration_sec) + '</td>' +
      '<td><span class="badge ' + (r.status === 'ok' ? 'ok' : 'bad') + '">' + (r.status === 'ok' ? '成功' : '失败') + '</span></td>' +
      '<td class="msg' + (r.status === 'error' ? ' err' : '') + '">' + escapeHtml(r.message || '') + '</td>' +
    '</tr>'
  ).join('');
  wrap.innerHTML =
    '<table class="result-table"><thead><tr><th>源文件</th><th>目标名</th><th>大小</th><th>时长</th><th>状态</th><th>说明</th></tr></thead><tbody>' +
    rows + '</tbody></table>';
}

/* ------------------------------------------------------------
 * 10. 音频输出页
 * ---------------------------------------------------------- */

async function loadAudioPage() {
  await refreshAudio();
  renderAudio();
}

async function refreshAudio() {
  try { state.devices = await api('/api/audio/devices'); } catch (e) { state.devices = null; }
}

function renderAudio() {
  const box = $('#page-audio');
  if (!state.devices) {
    box.innerHTML = '<div class="empty">' + EMPTY_SVG + '<div class="empty-title">加载中…</div></div>';
    return;
  }
  const devices = state.devices.devices || [];
  const active = devices.filter(d => d.state === 'active');
  const offline = devices.filter(d => d.state !== 'active');

  const card = function (d) {
    const isDef = d.id === state.devices.default_id;
    const vol = Math.round((d.volume || 0) * 100);
    return '<div class="dev-card' + (d.state === 'active' ? ' active' : ' offline') + '" data-id="' + escapeHtml(d.id) + '">' +
      '<div>' +
        '<div class="dev-name">' + escapeHtml(d.name) +
          (d.is_headphone ? '<span class="badge ok">伽声耳机</span>' : '') +
          (isDef ? '<span class="badge info">默认</span>' : '') +
        '</div>' +
        '<div class="dev-meta">状态：' + escapeHtml(d.state || '—') + (d.muted ? ' · 已静音' : '') + '</div>' +
      '</div>' +
      '<div class="dev-controls">' +
        '<div class="dev-volume">' +
          '<input type="range" class="vol-slider" min="0" max="100" value="' + vol + '" data-vol="' + escapeHtml(d.id) + '" title="音量">' +
          '<span class="small text-2 mono">' + vol + '%</span>' +
        '</div>' +
        '<button class="btn sm ghost" data-mute="' + escapeHtml(d.id) + '" type="button">' + (d.muted ? '取消静音' : '静音') + '</button>' +
        (isDef ? '<span class="badge ghost">当前默认</span>' : '<button class="btn sm primary" data-default="' + escapeHtml(d.id) + '" type="button">设为默认</button>') +
      '</div>' +
    '</div>';
  };

  const offlineBlock = offline.length
    ? '<details class="history"><summary>未接入设备（' + offline.length + '）</summary><div class="dev-list mt-16">' + offline.map(card).join('') + '</div></details>'
    : '';

  box.innerHTML =
    '<div class="page-head"><div><h1 class="page-title">音频输出</h1><p class="page-desc">选择系统出声端点与音量</p>' +
    '<p class="page-desc">切换到 USBAudio1.0 后，网页试听将走耳机 USB 声卡出声（不是机内 TF 播放）。</p></div>' +
    '<button class="btn ghost" id="audio-refresh" type="button">刷新设备</button></div>' +
    '<div class="dev-list">' + (active.map(card).join('') || '<div class="empty">' + EMPTY_SVG + '<div class="empty-title">没有已接入的音频设备</div></div>') + '</div>' +
    offlineBlock;

  $('#audio-refresh').onclick = function () { withLoading(this, async () => { await refreshAudio(); renderAudio(); }); };

  // 音量 / 静音 / 默认
  box.querySelectorAll('[data-default]').forEach(btn => {
    btn.onclick = function () { setDefault(btn.dataset.default, btn); };
  });
  box.querySelectorAll('[data-mute]').forEach(btn => {
    btn.onclick = function () { toggleMute(btn.dataset.mute, btn); };
  });
  box.querySelectorAll('[data-vol]').forEach(slider => {
    slider.addEventListener('input', debouncedVolume);
  });
}

function debouncedVolume(e) {
  const id = e.target.dataset.vol;
  const level = +e.target.value / 100;
  const label = e.target.parentElement.querySelector('.mono');
  if (label) label.textContent = Math.round(level * 100) + '%';
  scheduleVolume(id, level);
}

let volTimer = null;
function scheduleVolume(id, level) {
  clearTimeout(volTimer);
  volTimer = setTimeout(async () => {
    try { await api('/api/audio/volume', { method: 'POST', body: { id, level } }); } catch (e) { /* 已 toast */ }
  }, 150);
}

async function setDefault(id, btn) {
  await withLoading(btn, async () => {
    try {
      await api('/api/audio/default', { method: 'POST', body: { id } });
      toast('已设为默认输出设备', 'success');
      await refreshAudio(); renderAudio();
    } catch (e) { /* 已 toast */ }
  });
}

async function toggleMute(id, btn) {
  const dev = (state.devices.devices || []).find(d => d.id === id);
  const muted = !(dev && dev.muted);
  await withLoading(btn, async () => {
    try {
      await api('/api/audio/mute', { method: 'POST', body: { id, muted } });
      toast(muted ? '已静音' : '已取消静音', 'success');
      await refreshAudio(); renderAudio();
    } catch (e) { /* 已 toast */ }
  });
}

/* ------------------------------------------------------------
 * 11. 按键映射页
 * ---------------------------------------------------------- */

const KEY_LABELS = {
  play_pause: '播放 / 暂停',
  next: '下一曲',
  prev: '上一曲',
  volume_up: '音量 +',
  volume_down: '音量 -',
  mute: '静音',
};
const KEY_ORDER = ['play_pause', 'next', 'prev', 'volume_up', 'volume_down', 'mute'];

async function loadKeysPage() {
  try {
    const [status, mapping] = await Promise.all([api('/api/keys/status'), api('/api/keys/mapping')]);
    state.keys.status = status;
    state.keys.mapping = mapping.mapping || {};
    state.keys.actions = mapping.actions || [];
  } catch (e) { /* 已 toast */ }
  renderKeys();
}

function renderKeys() {
  const box = $('#page-keys');
  const st = state.keys.status;
  const listening = st && st.listening;

  const statusCard =
    '<div class="card glow"><div class="key-status">' +
      '<span class="badge ' + (listening ? 'ok' : 'ghost') + '">' + (listening ? '监听中' : '已停止') + '</span>' +
      '<div><div class="text-2">设备：' + escapeHtml((st && st.device && (st.device.name || st.device.path)) || '—') + '</div>' +
      (st && st.error ? '<div class="error-text small">错误：' + escapeHtml(st.error) + '</div>' : '') + '</div>' +
      '<label class="switch" style="margin-left:auto"><input type="checkbox" id="keys-listen"' + (listening ? ' checked' : '') + '><span class="track"></span></label>' +
    '</div></div>';

  const rows = KEY_ORDER.map(key => {
    const cur = state.keys.mapping[key] || 'none';
    const opts = state.keys.actions.map(a =>
      '<option value="' + escapeHtml(a.id) + '"' + (cur === a.id ? ' selected' : '') + '>' + escapeHtml(a.label) + '</option>'
    ).join('');
    return '<tr>' +
      '<td>' + escapeHtml(KEY_LABELS[key]) + '<div class="small text-3 mono">' + escapeHtml(key) + '</div></td>' +
      '<td><select class="select" data-key="' + escapeHtml(key) + '">' + opts + '</select></td>' +
    '</tr>';
  }).join('');

  box.innerHTML =
    '<div class="page-head"><div><h1 class="page-title">按键映射</h1><p class="page-desc">耳机机身媒体键（HID）的监听与动作映射</p></div></div>' +
    statusCard +
    '<div class="notice info mt-16">耳机机身上的媒体键通过 HID 上报，本页监听的是耳机自己的按键，不会动系统音量之外的东西。</div>' +
    '<div class="card mt-16"><div class="card-title">映射表</div>' +
      '<table class="key-table"><thead><tr><th>按键</th><th>动作</th></tr></thead><tbody>' + rows + '</tbody></table>' +
    '</div>' +
    '<div class="card mt-16"><div class="card-title">模拟按键（无物理按键时测试）</div>' +
      '<div class="sim-row">' +
        KEY_ORDER.map(k => '<button class="btn ghost" data-sim="' + escapeHtml(k) + '" type="button">' + escapeHtml(KEY_LABELS[k]) + '</button>').join('') +
      '</div></div>' +
    '<div class="card mt-16"><div class="card-title">最近事件</div><div class="event-list" id="event-list"></div></div>';

  $('#keys-listen').onchange = function (e) { toggleListening(e.target.checked); };
  box.querySelectorAll('select[data-key]').forEach(sel => {
    sel.onchange = function () { saveMapping(sel.dataset.key, sel.value); };
  });
  box.querySelectorAll('[data-sim]').forEach(btn => {
    btn.onclick = function () { simulateKey(btn.dataset.sim); };
  });

  renderEvents();
}

async function toggleListening(enabled) {
  try {
    await api('/api/keys/listening', { method: 'POST', body: { enabled } });
    toast(enabled ? '已开启按键监听' : '已停止按键监听', 'success');
    const status = await api('/api/keys/status');
    state.keys.status = status;
  } catch (e) { /* 已 toast */ }
}

async function saveMapping(key, action) {
  const mapping = Object.assign({}, state.keys.mapping);
  mapping[key] = action;
  try {
    await api('/api/keys/mapping', { method: 'POST', body: { mapping } });
    state.keys.mapping = mapping;
    toast('映射已保存：' + KEY_LABELS[key] + ' → ' + action, 'success');
  } catch (e) { /* 已 toast */ }
}

async function simulateKey(key) {
  try {
    await api('/api/keys/simulate', { method: 'POST', body: { key } });
  } catch (e) { /* 已 toast */ }
}

function renderEvents() {
  const wrap = $('#event-list');
  if (!wrap) return;
  if (!state.events.length) {
    wrap.innerHTML = '<div class="text-3 small">暂无按键事件。</div>';
    return;
  }
  wrap.innerHTML = state.events.map(ev =>
    '<div class="event-item">' +
      '<span class="ev-time">' + escapeHtml(ev.time || '') + '</span>' +
      '<span class="ev-key">' + escapeHtml(KEY_LABELS[ev.key] || ev.key) + '</span>' +
      '<span class="ev-action">' + escapeHtml(ev.action) + '</span>' +
    '</div>'
  ).join('');
}

/* ------------------------------------------------------------
 * 12. 备份页
 * ---------------------------------------------------------- */

async function loadBackupsPage() {
  await refreshBackups();
  renderBackups();
}

async function refreshBackups() {
  try { state.backups = await api('/api/backups'); } catch (e) { state.backups = null; }
}

function renderBackups() {
  const box = $('#page-backups');
  if (!state.backups) {
    box.innerHTML = '<div class="empty">' + EMPTY_SVG + '<div class="empty-title">加载中…</div></div>';
    return;
  }
  const list = state.backups.backups || [];

  const rows = list.map(b => {
    const isLib = b.type === 'library';
    const typeBadge = isLib ? '<span class="badge ok">曲库备份</span>' : '<span class="badge info">顺序备份</span>';
    const action = isLib
      ? '<button class="btn sm primary" data-restore="' + escapeHtml(b.backup_id) + '" type="button">恢复</button>'
      : '<button class="btn sm ghost" data-goto-order="1" type="button">前往播放顺序</button>';
    return '<tr>' +
      '<td class="mono">' + escapeHtml(b.backup_id) + '</td>' +
      '<td>' + typeBadge + '</td>' +
      '<td>' + escapeHtml(b.time || '') + '</td>' +
      '<td>' + escapeHtml(b.note || '—') + '</td>' +
      '<td>' + (b.items || 0) + ' 项</td>' +
      '<td>' + formatBytes(b.size_bytes) + '</td>' +
      '<td>' + action + '</td>' +
    '</tr>';
  }).join('');

  box.innerHTML =
    '<div class="page-head"><div><h1 class="page-title">备份</h1><p class="page-desc">曲库文件备份与恢复；顺序备份在「播放顺序」页管理</p></div></div>' +
    '<div class="card mb-16">' +
      '<div class="card-title">新建曲库备份</div>' +
      '<div class="gap-10" style="align-items:flex-end">' +
        '<div style="flex:1;min-width:200px"><label class="field-label">备注（可选）</label><input class="input" id="backup-note" type="text" placeholder="例如：导出 FLAC 之前"></div>' +
        '<button class="btn primary" id="backup-create" type="button">新建曲库备份</button>' +
      '</div>' +
      '<div class="small text-3 mt-16">文件较多时可能需要 1-3 分钟，请耐心等待。</div>' +
    '</div>' +
    '<div class="card"><div class="card-title">备份列表（' + list.length + '）</div>' +
      (list.length
        ? '<table class="backup-table"><thead><tr><th>备份号</th><th>类型</th><th>时间</th><th>说明</th><th>条目</th><th>大小</th><th>操作</th></tr></thead><tbody>' + rows + '</tbody></table>'
        : '<div class="empty">' + EMPTY_SVG + '<div class="empty-title">暂无备份</div></div>') +
    '</div>';

  $('#backup-create').onclick = function () { createBackup(this); };
  box.querySelectorAll('[data-restore]').forEach(btn => {
    btn.onclick = function () { restoreBackup(btn.dataset.restore, btn); };
  });
  box.querySelectorAll('[data-goto-order]').forEach(btn => {
    btn.onclick = function () { navigate('order'); };
  });
}

async function createBackup(btn) {
  const note = $('#backup-note').value.trim();
  await withLoading(btn, async () => {
    try {
      const res = await api('/api/backup/create', { method: 'POST', body: { type: 'library', note } });
      toast('备份完成：' + res.backup_id + '（' + (res.items || 0) + ' 项）', 'success');
      await refreshBackups(); renderBackups();
    } catch (e) { /* 已 toast */ }
  });
}

async function restoreBackup(backupId, btn) {
  await withLoading(btn, async () => {
    const ok = await confirmModal({
      title: '恢复曲库备份',
      body: '将从备份 <span class="mono">' + escapeHtml(backupId) + '</span> 复制回耳机 U 盘，确定恢复？',
      confirmText: '确认恢复',
      danger: true,
    });
    if (!ok) return;
    try {
      const res = await api('/api/backup/restore', { method: 'POST', body: { backup_id: backupId } });
      const restored = (res.restored || []).length;
      const failed = res.failed || [];
      await infoModal('恢复完成',
        '<p>成功恢复 <strong>' + restored + '</strong> 个文件' +
        (failed.length ? '，<span class="error-text">' + failed.length + ' 个失败</span>' : '') + '</p>' +
        (failed.length ? '<ul class="error-text small">' + failed.map(f => '<li>' + escapeHtml(f.name) + '：' + escapeHtml(f.error) + '</li>').join('') + '</ul>' : ''));
      await refreshBackups(); renderBackups(); await refreshLibrary();
    } catch (e) { /* 已 toast */ }
  });
}

/* ------------------------------------------------------------
 * 13. 底部试听播放器
 * ---------------------------------------------------------- */

const audioEl = $('#audio');
const player = {
  queue: [],
  idx: -1,
  setQueue(items) { this.queue = items.slice(); },
  playAt(i) {
    if (!this.queue.length) return;
    this.idx = ((i % this.queue.length) + this.queue.length) % this.queue.length;
    const it = this.queue[this.idx];
    // 收藏/最近播放条目：无在线令牌，先 replay 解析音源再播放
    if (it && it.kind === 'online' && it._replay && !it.stream_url) {
      musicResolveAndPlay(it, this.idx);
      return;
    }
    audioEl.src = it.stream_url || '/api/library/stream?name=' + encodeURIComponent(it.name);
    audioEl.play().catch(() => toast('试听播放失败', 'error'));
    showPlayerBar(it);
    if (it && it.kind === 'online' && it.track) musicRecordPlay(it.track);
  },
  toggle() {
    if (this.idx < 0) { this.playAt(0); return; }
    if (audioEl.paused) audioEl.play().catch(() => {}); else audioEl.pause();
  },
  next() { this.playAt(this.idx + 1); },
  prev() { this.playAt(this.idx - 1); },
};

function showPlayerBar(item) {
  const bar = $('#player-bar');
  if (bar) bar.classList.remove('hidden');
  const name = $('#pb-name');
  if (name) name.textContent = item.name;
  const artist = $('#pb-artist');
  if (artist) {
    if (item.kind === 'online') {
      const t = item.track || {};
      artist.textContent = [t.singers, t.source].filter(Boolean).join(' · ') || '在线音乐';
    } else {
      artist.textContent = 'F: 耳机曲库';
    }
  }
  updateToggleIcon();
}

function updateToggleIcon() {
  const icon = $('#pb-toggle-icon');
  if (!audioEl.paused) {
    icon.innerHTML = '<path d="M7 5h4v14H7zM13 5h4v14h-4z"/>';
  } else {
    icon.innerHTML = '<path d="M7 5l12 7-12 7z"/>';
  }
}

function bindPlayer() {
  $('#pb-toggle').onclick = () => player.toggle();
  $('#pb-next').onclick = () => player.next();
  $('#pb-prev').onclick = () => player.prev();
  $('#pb-close').onclick = function () {
    audioEl.pause();
    audioEl.removeAttribute('src');
    audioEl.load();
    player.idx = -1;
    $('#player-bar').classList.add('hidden');
  };

  audioEl.addEventListener('play', updateToggleIcon);
  audioEl.addEventListener('pause', updateToggleIcon);
  audioEl.addEventListener('ended', () => player.next());
  audioEl.addEventListener('loadedmetadata', updateTime);
  audioEl.addEventListener('timeupdate', updateTime);
  audioEl.addEventListener('error', function () {
    const it = player.queue[player.idx];
    if (!it || it.kind !== 'online') return; // 本地曲目保持原有行为
    toast('播放失败，曲目可能已过期，请重新搜索', 'error');
    if (it.track && it.track.track_key) musicRetryReplay(it);
  });

  const prog = $('#pb-progress');
  prog.addEventListener('input', function () {
    if (audioEl.duration) audioEl.currentTime = (prog.value / 1000) * audioEl.duration;
  });

  const vol = $('#pb-vol');
  audioEl.volume = vol.value / 100;
  vol.addEventListener('input', function () { audioEl.volume = vol.value / 100; });
}

function updateTime() {
  const cur = audioEl.currentTime || 0;
  const dur = audioEl.duration || 0;
  $('#pb-time').textContent = formatDur(cur) + ' / ' + formatDur(dur);
  const prog = $('#pb-progress');
  if (dur) prog.value = Math.round((cur / dur) * 1000);
}

// 按键动作 → 播放器
function handleKeyAction(action) {
  if (action === 'preview_toggle') player.toggle();
  else if (action === 'preview_next') player.next();
  else if (action === 'preview_prev') player.prev();
}

/* ------------------------------------------------------------
 * 14. 轮询
 * ---------------------------------------------------------- */

// 设备状态每 5 秒刷新（扫描/重连进行中时跳过，避免与扫描结果抢写）
setInterval(async function () {
  if (state.scanning) return;
  await refreshStatus();
  if (state.page === 'overview') {
    await refreshKeysStatus();
    if (!state.scanning) renderOverview();
  }
}, 5000);

// 曲库页：每 2 秒刷新传输忙状态（非曲库页跳过）
setInterval(async function () {
  if (state.page !== 'library') return;
  await libRefreshBusy();
}, 2000);

// 按键事件每 500ms 轮询
setInterval(async function () {
  try {
    const data = await api('/api/keys/events', { query: { since: state.lastSeq }, silent: true });
    if (!data) return;
    state.lastSeq = data.seq || state.lastSeq;
    const evs = (data.events || []).slice().reverse();
    evs.forEach(ev => {
      state.events.unshift(ev);
      handleKeyAction(ev.action);
    });
    state.events = state.events.slice(0, 20);
    if (state.page === 'keys') renderEvents();
  } catch (e) { /* 静默：轮询失败不打扰 */ }
}, 500);

/* ------------------------------------------------------------
 * 14.5 在线音乐页（music 前缀，避免与既有函数冲突）
 * ---------------------------------------------------------- */

const musicState = {
  initialized: false,
  sources: [],              // [{id,label,short,default}]
  selectedSources: [],      // [source_id]
  tab: 'search',
  results: [],              // 搜索结果 payload（按渲染顺序）
  favorites: [],
  recent: [],
  history: [],
  favKeys: {},               // track_key -> true
  inEar: {},                 // track_key -> 耳机上目标文件名
  searchController: null,    // AbortController（可取消上次搜索）
  searching: false,
  resultCount: 0,
  doneSources: 0,
  totalSources: 0,
  pendingResults: [],
  renderTimer: null,
  downloads: {},            // download_id -> {mode, btn, timer, track, jobId}
  queueStatus: null,
  pollTimer: null,
  lastFinishedKeys: null,    // Set of finished_at
  inEarTimer: null,
  settings: { download_mode: 'local', force: 'auto', overwrite: false }, // v2 下载位置/格式/覆盖设置
  earStatus: null,          // /api/music/earphone/options 返回的连接状态快照
  dlHintTrack: null,        // 引导条上「改存本机」待回退的曲目
  dlHintBtn: null,          // 引导条上「改存本机」待回退的按钮
};

const MUSIC_ICON_PLAY = '<svg viewBox="0 0 24 24" width="15" height="15"><path d="M8 5v14l11-7z" fill="currentColor"/></svg>';
const MUSIC_ICON_HEART = '<svg viewBox="0 0 24 24" width="15" height="15"><path d="M20.8 4.6a5.5 5.5 0 0 0-7.8 0L12 5.7l-1-1.1a5.5 5.5 0 0 0-7.8 7.8l1 1.1L12 21.2l7.8-7.7 1-1.1a5.5 5.5 0 0 0 0-7.8z" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"/></svg>';
const MUSIC_ICON_DL = '<svg viewBox="0 0 24 24" width="15" height="15"><path d="M12 3v10m0 0l-4-4m4 4l4-4M5 19h14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>';
const MUSIC_ICON_EAR = '<svg viewBox="0 0 24 24" width="15" height="15"><path d="M4 13v-2a8 8 0 0 1 16 0v2" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"/><rect x="3" y="13" width="4" height="7" rx="1.6" fill="none" stroke="currentColor" stroke-width="2"/><rect x="17" y="13" width="4" height="7" rx="1.6" fill="none" stroke="currentColor" stroke-width="2"/></svg>';

function loadMusicPage() {
  const box = $('#page-music');
  if (!box) return;
  if (!musicState.initialized) {
    box.innerHTML = musicPageSkeleton();
    musicBindPage();
    musicState.initialized = true;
    musicLoadSources();
    musicLoadSettings();   // 不阻塞页面：失败静默回落默认 local/auto/false
    musicLoadEarStatus();  // 不阻塞页面：读取耳机连接状态快照
  }
  musicSwitchTab(musicState.tab);
}

function musicPageSkeleton() {
  return '' +
  '<div class="music-page">' +
    '<div class="page-head"><h1 class="page-title">在线音乐</h1><p class="page-desc">多源搜索、试听、收藏、下载到本机或存入耳机</p></div>' +
    '<div class="music-searchbar toolbar">' +
      '<input class="music-input" id="music-search-input" type="search" placeholder="搜索歌曲 / 歌手 / 专辑" autocomplete="off">' +
      '<button class="music-btn primary" id="music-search-btn" type="button">搜索</button>' +
      '<button class="music-btn ghost" id="music-search-clear" type="button">清空</button>' +
    '</div>' +
    '<div class="music-dl-target" id="music-download-target" role="radiogroup" aria-label="下载位置">' +
      '<span class="music-dl-target-label">下载位置</span>' +
      '<div class="music-seg">' +
        '<button class="music-seg-btn active" id="music-dl-target-local" type="button" role="radio" aria-checked="true" data-dl-target="local" title="「下载」按钮：保存到本机 downloads 目录">本机</button>' +
        '<button class="music-seg-btn" id="music-dl-target-earphone" type="button" role="radio" aria-checked="false" data-dl-target="earphone" title="「下载」按钮：直接写入耳机 U 盘（走传输队列）">耳机 U 盘</button>' +
      '</div>' +
      '<span class="music-dl-target-note" id="music-dl-target-note"></span>' +
    '</div>' +
    '<div class="music-sources" id="music-sources"></div>' +
    '<div class="music-status-bar" id="music-search-status"></div>' +
    '<div class="music-tabs" id="music-tabs" role="tablist">' +
      '<button class="music-tab active" data-mtab="search" type="button">搜索</button>' +
      '<button class="music-tab" data-mtab="favorites" type="button">我喜欢 <span class="music-tab-count" id="music-fav-count"></span></button>' +
      '<button class="music-tab" data-mtab="recent" type="button">最近播放</button>' +
      '<button class="music-tab" data-mtab="history" type="button">搜索历史</button>' +
      '<button class="music-tab" data-mtab="queue" type="button">传输队列 <span class="music-tab-count" id="music-queue-count"></span></button>' +
    '</div>' +
    '<div class="music-panel active" id="music-panel-search"><div id="music-results" class="music-list"></div></div>' +
    '<div class="music-panel" id="music-panel-favorites"><div id="music-favorites-list" class="music-list"></div></div>' +
    '<div class="music-panel" id="music-panel-recent"><div id="music-recent-list" class="music-list"></div>' +
      '<button class="music-btn ghost sm" id="music-recent-clear" type="button">清空最近播放</button></div>' +
    '<div class="music-panel" id="music-panel-history"><div id="music-history-list" class="music-list"></div>' +
      '<button class="music-btn ghost sm" id="music-history-clear" type="button">清空历史</button></div>' +
    '<div class="music-panel" id="music-panel-queue">' +
      '<div class="music-queue-head">' +
        '<div class="music-queue-opts">' +
          '<select class="music-select" id="music-force-select">' +
            '<option value="auto">智能（MP3/FLAC 原样，其余转 MP3 320k）</option>' +
            '<option value="flac16">FLAC 16bit</option>' +
            '<option value="mp3_320">MP3 320k</option>' +
          '</select>' +
          '<label class="music-check"><input type="checkbox" id="music-overwrite-check">覆盖同名</label>' +
        '</div>' +
        '<div class="music-queue-status" id="music-queue-status"></div>' +
      '</div>' +
      '<div id="music-queue-list" class="music-list"></div>' +
      '<button class="music-btn ghost sm" id="music-queue-cancel" type="button">取消排队</button>' +
    '</div>' +
  '</div>';
}

function musicBindPage() {
  const inp = $('#music-search-input');
  const btn = $('#music-search-btn');
  const clear = $('#music-search-clear');
  if (btn) btn.onclick = musicSearch;
  if (inp) inp.onkeydown = function (e) { if (e.key === 'Enter') musicSearch(); };
  if (clear) clear.onclick = function () {
    if (inp) inp.value = '';
    if (inp) inp.focus();
    musicCancelSearch();
    const list = $('#music-results');
    if (list) list.innerHTML = '';
    musicState.results = [];
    musicState.pendingResults = [];
    musicState.resultCount = 0;
    musicSetStatus('');
  };
  document.querySelectorAll('#music-tabs [data-mtab]').forEach(function (b) {
    b.onclick = function () { musicSwitchTab(b.dataset.mtab); };
  });
  const rc = $('#music-recent-clear');
  if (rc) rc.onclick = musicClearRecent;
  const hc = $('#music-history-clear');
  if (hc) hc.onclick = musicClearHistory;
  const cc = $('#music-queue-cancel');
  if (cc) cc.onclick = musicCancelQueue;

  // v2 下载位置切换
  document.querySelectorAll('#music-download-target .music-seg-btn').forEach(function (b) {
    b.onclick = function () { musicSetDownloadMode(b.dataset.dlTarget); };
  });

  // 队列页格式 / 覆盖选项：更新内存设置并静默持久化
  const forceSel = $('#music-force-select');
  if (forceSel) forceSel.onchange = function () {
    musicState.settings.force = forceSel.value || 'auto';
    musicPersistSettings({ force: musicState.settings.force });
  };
  const overwriteChk = $('#music-overwrite-check');
  if (overwriteChk) overwriteChk.onchange = function () {
    musicState.settings.overwrite = !!overwriteChk.checked;
    musicPersistSettings({ overwrite: musicState.settings.overwrite });
  };
}

/* ---------- 音源 chips ---------- */

async function musicLoadSources() {
  try {
    const data = await api('/api/music/sources', { silent: true });
    musicState.sources = (data && data.sources) || [];
    musicState.selectedSources = (data && data.defaults && data.defaults.length)
      ? data.defaults.slice()
      : musicState.sources.filter(function (s) { return s.default; }).map(function (s) { return s.id; });
    if (!musicState.selectedSources.length) musicState.selectedSources = ['MiguMusicClient'];
  } catch (e) {
    musicState.sources = [];
    musicState.selectedSources = ['MiguMusicClient'];
  }
  musicRenderSourceChips();
}

function musicRenderSourceChips() {
  const wrap = $('#music-sources');
  if (!wrap) return;
  if (!musicState.sources.length) { wrap.innerHTML = ''; return; }
  wrap.innerHTML = musicState.sources.map(function (s) {
    const on = musicState.selectedSources.indexOf(s.id) >= 0;
    return '<button type="button" class="music-source-chip' + (on ? ' active' : '') + '" data-source="' + escapeHtml(s.id) + '">' + escapeHtml(s.label) + '</button>';
  }).join('');
  wrap.querySelectorAll('.music-source-chip').forEach(function (b) {
    b.onclick = function () {
      const id = b.dataset.source;
      const idx = musicState.selectedSources.indexOf(id);
      if (idx >= 0) {
        if (musicState.selectedSources.length <= 1) { toast('至少保留一个音乐源', 'info'); return; }
        musicState.selectedSources.splice(idx, 1);
        b.classList.remove('active');
      } else {
        musicState.selectedSources.push(id);
        b.classList.add('active');
      }
    };
  });
}

/* ---------- v2 下载位置设置（本机 / 耳机 U 盘） ---------- */

const MUSIC_FORCE_OPTIONS = ['auto', 'flac16', 'mp3_320'];

async function musicLoadSettings() {
  let data = null;
  try {
    data = await api('/api/music/settings', { silent: true });
  } catch (e) { data = null; } // 接口未就绪：回落默认值，不打扰页面
  if (data && typeof data === 'object') {
    musicState.settings.download_mode = data.download_mode === 'earphone' ? 'earphone' : 'local';
    musicState.settings.force = MUSIC_FORCE_OPTIONS.indexOf(data.force) >= 0 ? data.force : 'auto';
    musicState.settings.overwrite = !!data.overwrite;
  }
  musicApplySettingsToUI();
}

async function musicLoadEarStatus() {
  try {
    musicState.earStatus = await api('/api/music/earphone/options', { silent: true });
  } catch (e) { musicState.earStatus = null; }
}

async function musicPersistSettings(patch) {
  try {
    await api('/api/music/settings', { method: 'POST', body: patch, silent: true });
  } catch (e) { /* 静默失败，不阻塞操作 */ }
}

function musicApplySettingsToUI() {
  const mode = musicState.settings.download_mode === 'earphone' ? 'earphone' : 'local';
  document.querySelectorAll('#music-download-target .music-seg-btn').forEach(function (b) {
    const on = b.dataset.dlTarget === mode;
    b.classList.toggle('active', on);
    b.setAttribute('aria-checked', on ? 'true' : 'false');
  });
  const note = $('#music-dl-target-note');
  if (note) {
    note.textContent = mode === 'earphone'
      ? '下载按钮直接写入耳机 U 盘（仍需连接耳机）'
      : '下载按钮保存到本机';
  }
  const forceSel = $('#music-force-select');
  if (forceSel) forceSel.value = musicState.settings.force;
  const overwriteChk = $('#music-overwrite-check');
  if (overwriteChk) overwriteChk.checked = !!musicState.settings.overwrite;
  musicRefreshDownloadBtnTitles();
}

async function musicSetDownloadMode(mode) {
  if (mode !== 'local' && mode !== 'earphone') return;
  if (musicState.settings.download_mode === mode) return;
  let data;
  try {
    data = await api('/api/music/settings', { method: 'POST', body: { download_mode: mode } });
  } catch (e) { return; } // 失败：不改状态（api 已 toast）
  musicState.settings.download_mode = (data && data.download_mode) || mode;
  musicApplySettingsToUI();
  musicHideDlHint();
  toast(musicState.settings.download_mode === 'earphone' ? '下载位置：耳机 U 盘' : '下载位置：本机', 'success');
}

function musicRefreshDownloadBtnTitles() {
  const title = musicState.settings.download_mode === 'earphone' ? '下载到耳机 U 盘' : '下载到本机';
  document.querySelectorAll('#music-results .mt-download, #music-favorites-list .mt-download, #music-recent-list .mt-download')
    .forEach(function (b) { b.title = title; });
}

/* ---------- 未连接耳机引导条 ---------- */

function musicShowDlHint(track, btn) {
  musicState.dlHintTrack = track || null;
  musicState.dlHintBtn = btn || null;
  let hint = $('#music-dl-hint');
  const panel = $('#music-panel-search');
  if (!hint && panel) {
    hint = document.createElement('div');
    hint.className = 'music-dl-hint';
    hint.id = 'music-dl-hint';
    hint.innerHTML =
      '<span class="music-dl-hint-text">未检测到耳机 U 盘，请用 USB 线连接耳机后重试，或改存本机。</span>' +
      '<div class="music-dl-hint-actions">' +
        '<button class="music-btn ghost sm" id="music-dl-hint-retry" type="button">重试扫描</button>' +
        '<button class="music-btn ghost sm" id="music-dl-hint-local" type="button">改存本机</button>' +
      '</div>';
    panel.insertBefore(hint, panel.firstChild);
    const retry = hint.querySelector('#music-dl-hint-retry');
    if (retry) retry.onclick = musicDlHintRetry;
    const local = hint.querySelector('#music-dl-hint-local');
    if (local) local.onclick = musicDlHintLocal;
  }
  if (hint) hint.style.display = '';
}

function musicHideDlHint() {
  const hint = $('#music-dl-hint');
  if (hint) hint.style.display = 'none';
}

async function musicDlHintRetry() {
  await refreshStatus();
  await musicLoadEarStatus();
  const connected = !!(musicState.earStatus && musicState.earStatus.connected);
  if (connected) {
    musicHideDlHint();
    toast('已检测到耳机，可再次点击下载', 'success');
  } else {
    toast('仍未检测到耳机 U 盘', 'error');
  }
}

async function musicDlHintLocal() {
  await musicSetDownloadMode('local');
  const track = musicState.dlHintTrack;
  const btn = musicState.dlHintBtn;
  musicHideDlHint();
  if (track) musicStartLocalDownload(track, btn);
}

/* ---------- Tab 切换 ---------- */

function musicSwitchTab(tab) {
  musicState.tab = tab;
  document.querySelectorAll('#music-tabs [data-mtab]').forEach(function (b) {
    b.classList.toggle('active', b.dataset.mtab === tab);
  });
  ['search', 'favorites', 'recent', 'history', 'queue'].forEach(function (k) {
    const p = $('#music-panel-' + k);
    if (p) p.classList.toggle('active', k === tab);
  });
  if (tab === 'favorites') musicLoadFavorites();
  else if (tab === 'recent') musicLoadRecent();
  else if (tab === 'history') musicLoadHistory();
  else if (tab === 'queue') musicLoadQueue();
}

/* ---------- 流式搜索（fetch + ReadableStream 解析 SSE） ---------- */

function musicCancelSearch() {
  if (musicState.searchController) {
    try { musicState.searchController.abort(); } catch (e) { /* 忽略 */ }
    musicState.searchController = null;
  }
  musicState.searching = false;
}

async function musicSearch() {
  const inp = $('#music-search-input');
  const q = inp ? inp.value.trim() : '';
  if (!q) { toast('请输入搜索关键词', 'info'); return; }
  if (!musicState.selectedSources.length) { toast('请至少选择一个音乐源', 'info'); return; }

  musicCancelSearch();
  musicState.results = [];
  musicState.pendingResults = [];
  musicState.resultCount = 0;
  musicState.doneSources = 0;
  musicState.totalSources = musicState.selectedSources.length;
  musicState.searching = true;

  const list = $('#music-results');
  if (list) list.innerHTML = '';
  musicRenderSearchStatus();

  const ctrl = new AbortController();
  musicState.searchController = ctrl;
  const url = '/api/music/search?q=' + encodeURIComponent(q) + '&sources=' + encodeURIComponent(musicState.selectedSources.join(','));

  let resp;
  try {
    resp = await fetch(url, { signal: ctrl.signal });
  } catch (e) {
    if (ctrl.signal.aborted) return;
    musicState.searching = false;
    musicSetStatus('搜索中断，请重试');
    return;
  }
  if (!resp.ok || !resp.body) {
    musicState.searching = false;
    musicSetStatus('搜索失败（HTTP ' + resp.status + '）');
    return;
  }

  const reader = resp.body.getReader();
  const decoder = new TextDecoder();
  let buf = '';
  let closed = false;

  const onEvent = function (ev, data) {
    try {
      if (ev === 'result') {
        const payload = JSON.parse(data);
        musicState.pendingResults.push(payload);
        musicScheduleRender();
      } else if (ev === 'source_done' || ev === 'source_error') {
        musicState.doneSources++;
        musicRenderSearchStatus();
      } else if (ev === 'done') {
        closed = true;
        musicFinishSearch();
      }
    } catch (e) { /* 单帧解析失败不中断 */ }
  };

  try {
    while (true) {
      const chunk = await reader.read();
      if (chunk.done) break;
      buf += decoder.decode(chunk.value, { stream: true });
      let idx;
      while ((idx = buf.indexOf('\n\n')) >= 0) {
        const block = buf.slice(0, idx);
        buf = buf.slice(idx + 2);
        let ev = 'message', data = '';
        block.split('\n').forEach(function (line) {
          if (line.indexOf('event:') === 0) ev = line.slice(6).trim();
          else if (line.indexOf('data:') === 0) data += line.slice(5).trim();
        });
        if (data) onEvent(ev, data);
      }
    }
  } catch (e) {
    if (!ctrl.signal.aborted) musicSetStatus('搜索中断：' + (e && e.message || e));
  } finally {
    musicState.searching = false;
    if (!closed) musicFinishSearch();
  }
}

function musicScheduleRender() {
  if (musicState.renderTimer) return;
  musicState.renderTimer = setTimeout(function () {
    musicState.renderTimer = null;
    musicFlushResults();
  }, 100);
}

function musicFlushResults() {
  const pending = musicState.pendingResults.splice(0, musicState.pendingResults.length);
  if (!pending.length) return;
  musicState.results = musicState.results.concat(pending);
  musicState.resultCount += pending.length;
  const list = $('#music-results');
  if (list) {
    pending.forEach(function (t) { list.appendChild(musicTrackRow(t, { context: 'search' })); });
    musicMarkInEar(list.querySelectorAll('.music-track'));
  }
  musicRenderSearchStatus();
  musicScheduleInEarCheck();
}

function musicFinishSearch() {
  musicState.searching = false;
  musicFlushResults();
  musicRenderSearchStatus();
  musicLoadHistory(); // 后端已记录历史，前端刷新列表
}

function musicSetStatus(text) {
  const s = $('#music-search-status');
  if (s) s.textContent = text;
}

function musicRenderSearchStatus() {
  const s = $('#music-search-status');
  if (!s) return;
  if (musicState.searching) {
    s.textContent = '正在搜索… 已找到 ' + musicState.resultCount + ' 首 · ' + musicState.doneSources + '/' + musicState.totalSources + ' 源完成';
  } else if (musicState.resultCount === 0) {
    s.textContent = '未找到相关歌曲';
  } else {
    s.textContent = '共 ' + musicState.resultCount + ' 首';
  }
}

/* ---------- 曲目行 ---------- */

function musicCoverSrc(t) {
  return t.token
    ? '/api/music/cover/' + encodeURIComponent(t.token)
    : '/api/music/cover?key=' + encodeURIComponent(t.track_key || '');
}

function musicTrackRow(t, opts) {
  opts = opts || {};
  const row = document.createElement('div');
  row.className = 'music-track';
  row.dataset.trackKey = t.track_key || '';
  row.dataset.token = t.token || '';
  const fav = !!musicState.favKeys[t.track_key];
  const dlTitle = musicState.settings.download_mode === 'earphone' ? '下载到耳机 U 盘' : '下载到本机';
  row.innerHTML =
    '<img class="mt-cover" src="' + escapeHtml(musicCoverSrc(t)) + '" alt="" loading="lazy" onerror="this.style.display=\'none\'">' +
    '<div class="mt-main">' +
      '<div class="mt-name">' + escapeHtml(t.song_name || '') + '</div>' +
      '<div class="mt-singers">' + escapeHtml([t.singers, t.album].filter(Boolean).join(' · ')) + '</div>' +
    '</div>' +
    '<span class="mt-source">' + escapeHtml(t.source || t.source_label || '') + '</span>' +
    '<span class="mt-duration">' + escapeHtml(t.duration || '—') + '</span>' +
    '<span class="mt-in-ear" style="display:none">已在耳机</span>' +
    '<div class="mt-actions">' +
      '<button class="mt-btn mt-play" type="button" title="试听">' + MUSIC_ICON_PLAY + '</button>' +
      '<button class="mt-btn mt-fav' + (fav ? ' active' : '') + '" type="button" title="' + (fav ? '取消收藏' : '收藏') + '">' + MUSIC_ICON_HEART + '</button>' +
      '<button class="mt-btn mt-download" type="button" title="' + dlTitle + '">' + MUSIC_ICON_DL + '</button>' +
      '<button class="mt-btn mt-earphone" type="button" title="存到耳机">' + MUSIC_ICON_EAR + '</button>' +
    '</div>';

  row.querySelector('.mt-play').onclick = function () { musicPlayTrack(t, opts.context); };
  row.querySelector('.mt-fav').onclick = function (e) { e.stopPropagation(); musicToggleFav(t, row); };
  row.querySelector('.mt-download').onclick = function () { musicStartDownload(t, row.querySelector('.mt-download')); };
  row.querySelector('.mt-earphone').onclick = function () { musicEnqueue([t]); };

  musicMarkInEar([row]);
  return row;
}

/* ---------- 播放 ---------- */

function musicOnlineQueueItem(it) {
  return {
    kind: 'online',
    name: (it.song_name || '') + (it.singers ? ' - ' + it.singers : ''),
    stream_url: it.token ? '/api/music/stream/' + encodeURIComponent(it.token) : '',
    track: it,
  };
}

function musicPlayTrack(t, context) {
  if (context === 'favorites' || context === 'recent') {
    musicPlayFromSaved(t, context);
    return;
  }
  const queue = musicState.results.map(musicOnlineQueueItem);
  player.setQueue(queue);
  const idx = queue.findIndex(function (q) { return q.track && q.track.track_key === t.track_key; });
  player.playAt(idx >= 0 ? idx : 0);
}

function musicPlayFromSaved(t, context) {
  const list = context === 'favorites' ? musicState.favorites : musicState.recent;
  const queue = list.map(function (it) {
    return {
      kind: 'online',
      name: (it.song_name || '') + (it.singers ? ' - ' + it.singers : ''),
      stream_url: '',
      track: it,
      _replay: true,
    };
  });
  player.setQueue(queue);
  const idx = queue.findIndex(function (q) { return q.track.track_key === t.track_key; });
  const start = idx >= 0 ? idx : 0;
  if (queue[start] && !queue[start].stream_url) musicResolveAndPlay(queue[start], start);
  else player.playAt(start);
}

async function musicResolveAndPlay(item, idx) {
  try {
    const res = await api('/api/music/replay', { method: 'POST', body: { track_key: item.track.track_key } });
    if (res.mode === 'local' && res.url) {
      item.stream_url = res.url;
    } else if (res.mode === 'stream' && res.token) {
      item.stream_url = '/api/music/stream/' + encodeURIComponent(res.token);
      if (res.track) item.track = Object.assign({}, item.track, res.track);
    }
    item._replay = false;
    player.idx = idx;
    audioEl.src = item.stream_url;
    audioEl.play().catch(function () { toast('试听播放失败', 'error'); });
    showPlayerBar(item);
    musicRecordPlay(item.track);
  } catch (e) { /* api 已 toast */ }
}

async function musicRetryReplay(item) {
  try {
    const res = await api('/api/music/replay', { method: 'POST', body: { track_key: item.track.track_key }, silent: true });
    if (!res) return;
    if (res.mode === 'local' && res.url) item.stream_url = res.url;
    else if (res.mode === 'stream' && res.token) {
      item.stream_url = '/api/music/stream/' + encodeURIComponent(res.token);
      if (res.track) item.track = Object.assign({}, item.track, res.track);
    }
    item._replay = false;
    audioEl.src = item.stream_url;
    audioEl.play().catch(function () { /* 再次失败保持静默 */ });
    showPlayerBar(item);
  } catch (e) { /* 静默 */ }
}

let musicLastRecordedKey = '';
function musicRecordPlay(track) {
  if (!track || !track.track_key) return;
  if (musicLastRecordedKey === track.track_key) return;
  musicLastRecordedKey = track.track_key;
  api('/api/music/play', { method: 'POST', body: { track: track }, silent: true }).catch(function () { /* 静默 */ });
  if (musicState.tab === 'recent') musicLoadRecent();
}

/* ---------- 收藏 ---------- */

async function musicLoadFavorites() {
  try {
    const data = await api('/api/music/favorites', { silent: true });
    musicState.favorites = (data && data.items) || [];
  } catch (e) { musicState.favorites = []; }
  musicState.favKeys = {};
  musicState.favorites.forEach(function (f) { musicState.favKeys[f.track_key] = true; });
  musicRenderFavorites();
  musicUpdateFavCount();
}

function musicRenderFavorites() {
  const list = $('#music-favorites-list');
  if (!list) return;
  if (!musicState.favorites.length) {
    list.innerHTML = '<div class="music-empty">还没有收藏，去搜索页点 ♥ 吧</div>';
    return;
  }
  list.innerHTML = '';
  musicState.favorites.forEach(function (t) { list.appendChild(musicTrackRow(t, { context: 'favorites' })); });
  musicMarkInEar(list.querySelectorAll('.music-track'));
}

async function musicToggleFav(track, row) {
  try {
    const data = await api('/api/music/favorites/toggle', { method: 'POST', body: { track: track } });
    const favorited = !!(data && data.favorited);
    musicState.favKeys[track.track_key] = favorited;
    if (favorited) {
      if (!musicState.favorites.find(function (f) { return f.track_key === track.track_key; })) {
        musicState.favorites.unshift(track);
      }
    } else {
      musicState.favorites = musicState.favorites.filter(function (f) { return f.track_key !== track.track_key; });
    }
    if (row) {
      const btn = row.querySelector('.mt-fav');
      if (btn) {
        btn.classList.toggle('active', favorited);
        btn.title = favorited ? '取消收藏' : '收藏';
      }
    }
    musicUpdateFavCount();
    if (musicState.tab === 'favorites') musicRenderFavorites();
  } catch (e) { /* api 已 toast */ }
}

function musicUpdateFavCount() {
  const el = $('#music-fav-count');
  if (el) el.textContent = musicState.favorites.length ? String(musicState.favorites.length) : '';
}

/* ---------- 最近播放 ---------- */

async function musicLoadRecent() {
  try {
    const data = await api('/api/music/history/plays', { silent: true });
    musicState.recent = (data && data.items) || [];
  } catch (e) { musicState.recent = []; }
  musicRenderRecent();
}

function musicRenderRecent() {
  const list = $('#music-recent-list');
  if (!list) return;
  if (!musicState.recent.length) {
    list.innerHTML = '<div class="music-empty">还没有播放记录</div>';
    return;
  }
  list.innerHTML = '';
  musicState.recent.forEach(function (t) { list.appendChild(musicTrackRow(t, { context: 'recent' })); });
  musicMarkInEar(list.querySelectorAll('.music-track'));
}

async function musicClearRecent() {
  const ok = await confirmModal({
    title: '清空最近播放',
    body: '确定清空全部最近播放记录吗？',
    confirmText: '清空',
    danger: true,
  });
  if (!ok) return;
  try {
    await api('/api/music/history/plays', { method: 'DELETE' });
    musicLoadRecent();
  } catch (e) { /* api 已 toast */ }
}

/* ---------- 搜索历史 ---------- */

async function musicLoadHistory() {
  try {
    const data = await api('/api/music/history/search', { silent: true });
    musicState.history = (data && data.items) || [];
  } catch (e) { musicState.history = []; }
  musicRenderHistory();
}

function musicRenderHistory() {
  const list = $('#music-history-list');
  if (!list) return;
  if (!musicState.history.length) {
    list.innerHTML = '<div class="music-empty">暂无搜索历史</div>';
    return;
  }
  list.innerHTML = '';
  musicState.history.forEach(function (h) {
    const item = document.createElement('div');
    item.className = 'mh-item';
    item.dataset.keyword = h.keyword;
    const meta = [h.time || '', (h.sources || []).join(' / '), h.count > 1 ? ('次数 ' + h.count) : ''].filter(Boolean).join(' · ');
    item.innerHTML = '<span class="mh-keyword"></span><span class="mh-meta"></span><button class="mh-del" type="button" title="删除">×</button>';
    item.querySelector('.mh-keyword').textContent = h.keyword;
    item.querySelector('.mh-meta').textContent = meta;
    item.querySelector('.mh-keyword').onclick = function () {
      const inp = $('#music-search-input');
      if (inp) inp.value = h.keyword;
      musicSwitchTab('search');
      musicSearch();
    };
    item.querySelector('.mh-del').onclick = function () { musicDeleteHistory(h.keyword); };
    list.appendChild(item);
  });
}

async function musicDeleteHistory(keyword) {
  try {
    await api('/api/music/history/search', { method: 'DELETE', query: { q: keyword } });
    musicLoadHistory();
  } catch (e) { /* api 已 toast */ }
}

async function musicClearHistory() {
  const ok = await confirmModal({
    title: '清空搜索历史',
    body: '确定清空全部搜索历史吗？',
    confirmText: '清空',
    danger: true,
  });
  if (!ok) return;
  try {
    await api('/api/music/history/search', { method: 'DELETE' });
    musicLoadHistory();
  } catch (e) { /* api 已 toast */ }
}

/* ---------- 下载到本机（500ms 轮询） ---------- */

async function musicStartDownload(track, btn) {
  if (musicState.settings.download_mode === 'earphone') {
    await musicStartEarphoneDownload(track, btn);
    return;
  }
  musicStartLocalDownload(track, btn);
}

// 下载到本机：保持原有 500ms 轮询逻辑不变
async function musicStartLocalDownload(track, btn) {
  if (!track.token) { toast('该曲目无法下载（无音源令牌）', 'error'); return; }
  try {
    const data = await api('/api/music/download', { method: 'POST', body: { token: track.token } });
    const id = data && data.download_id;
    if (!id) return;
    if (btn) { btn.disabled = true; btn.textContent = '准备中'; }
    musicState.downloads[id] = { mode: 'local', btn: btn, track: track, timer: null };
    musicPollDownload(id);
  } catch (e) { /* api 已 toast */ }
}

// 直接下载到耳机 U 盘：走传输队列（§12.2）
async function musicStartEarphoneDownload(track, btn) {
  const hasToken = !!track.token;
  const hasKey = !!track.track_key;
  if (!hasToken && !hasKey) { toast('该曲目无法下载（无音源令牌）', 'error'); return; }

  const body = {
    target: 'earphone',
    options: { force: musicState.settings.force, overwrite: musicState.settings.overwrite },
  };
  if (hasToken) body.token = track.token;
  else body.track_key = track.track_key;

  let data;
  try {
    data = await api('/api/music/download', { method: 'POST', body: body });
  } catch (e) {
    musicShowDlHint(track, btn);
    return;
  }

  const rejected = (data && data.rejected) || [];
  const errorMsg = (data && data.error) || (rejected[0] && rejected[0].reason) || '加入耳机传输队列失败';
  const queued = (data && data.queued) || 0;
  if ((data && data.error) || queued === 0) {
    toast(errorMsg, 'error');
    musicShowDlHint(track, btn);
    return;
  }

  // 入队成功
  musicHideDlHint();
  const jobs = (data && data.jobs) || [];
  const jobId = jobs[0] && jobs[0].id;
  toast('已加入耳机传输队列', 'success');
  if (btn) { btn.disabled = true; btn.textContent = '队列中'; }
  if (jobId) {
    musicState.downloads[jobId] = { mode: 'earphone', btn: btn, track: track, jobId: jobId };
  }
  musicSwitchTab('queue');
  musicStartQueuePolling();
}

function musicPollDownload(id) {
  const rec = musicState.downloads[id];
  if (!rec) return;
  rec.timer = setInterval(async function () {
    let d;
    try {
      d = await api('/api/music/download/' + encodeURIComponent(id), { silent: true });
    } catch (e) {
      clearInterval(rec.timer);
      delete musicState.downloads[id];
      return;
    }
    if (!d) return;
    const total = d.total || 0, done = d.downloaded || 0;
    const pct = total ? Math.min(100, Math.round(done / total * 100)) : 0;
    if (d.status === 'done') {
      clearInterval(rec.timer);
      delete musicState.downloads[id];
      if (rec.btn) { rec.btn.disabled = false; rec.btn.textContent = '已下载'; }
      toast('下载完成：' + (d.name || rec.track.song_name), 'success');
    } else if (d.status === 'error') {
      clearInterval(rec.timer);
      delete musicState.downloads[id];
      if (rec.btn) { rec.btn.disabled = false; rec.btn.textContent = '下载失败'; }
      toast(d.message || '下载失败', 'error');
    } else if (rec.btn) {
      rec.btn.textContent = '下载中 ' + pct + '%';
    }
  }, 500);
}

/* ---------- 存到耳机 + 传输队列 ---------- */

async function musicEnqueue(tracks) {
  if (!tracks || !tracks.length) return;
  const forceSel = $('#music-force-select');
  const overwriteChk = $('#music-overwrite-check');
  const force = MUSIC_FORCE_OPTIONS.indexOf(musicState.settings.force) >= 0
    ? musicState.settings.force
    : (forceSel ? forceSel.value : 'auto');
  const overwrite = typeof musicState.settings.overwrite === 'boolean'
    ? musicState.settings.overwrite
    : !!(overwriteChk && overwriteChk.checked);
  try {
    const data = await api('/api/music/earphone/enqueue', {
      method: 'POST',
      body: { tracks: tracks, options: { force: force, overwrite: overwrite } },
    });
    const rejected = (data && data.rejected) || [];
    rejected.forEach(function (r) { toast((r.name || '曲目') + '：' + (r.reason || '无法存入'), 'error'); });
    const queued = (data && data.queued) || 0;
    if (queued > 0) {
      musicSwitchTab('queue');
      musicStartQueuePolling();
    } else if (data && data.error) {
      toast(data.error, 'error');
    }
  } catch (e) { /* api 已 toast */ }
}

async function musicLoadQueue() {
  await musicPollQueue();
}

function musicStartQueuePolling() {
  if (musicState.pollTimer) return;
  musicPollQueue();
  musicState.pollTimer = setInterval(musicPollQueue, 500);
}

async function musicPollQueue() {
  let st;
  try {
    st = await api('/api/music/earphone/status', { silent: true });
  } catch (e) { return; }
  if (!st) return;
  musicState.queueStatus = st;
  musicUpdateEarphoneDownloadBtns(st);

  const finishedKeys = (st.records || []).map(function (r) { return r.finished_at; }).filter(Boolean);
  const finishedSet = new Set(finishedKeys);
  if (musicState.lastFinishedKeys && finishedKeys.length) {
    const hasNew = [...finishedSet].some(function (k) { return !musicState.lastFinishedKeys.has(k); });
    if (hasNew) await musicOnNewTransferDone();
  }
  musicState.lastFinishedKeys = finishedSet;

  musicRenderQueue();

  if (!st.busy) {
    if (musicState.pollTimer) {
      clearInterval(musicState.pollTimer);
      musicState.pollTimer = null;
    }
    if ((st.total_count || 0) > 0) {
      const done = st.done_count || 0, failed = st.failed_count || 0, skipped = st.skipped_count || 0;
      toast('传输完成：' + done + ' 首' + (failed ? '，失败 ' + failed : '') + (skipped ? '，跳过 ' + skipped : ''), done ? 'success' : 'error');
      await musicOnNewTransferDone();
    }
  }
}

async function musicOnNewTransferDone() {
  state.libraryLoaded = false;
  await Promise.allSettled([refreshStatus(), refreshLibrary()]);
  if (state.page === 'order') {
    await loadOrder();
    renderOrder();
  } else if (state.page === 'library') {
    renderLibrary();
  }
  await musicRefreshInEar();
  musicUpdateQueueCount();
}

// 依据传输队列状态刷新 earphone 下载按钮文案（§12.2 第 4 条）
function musicUpdateEarphoneDownloadBtns(st) {
  if (!st) return;
  const jobsById = {};
  [].concat(st.current || [], st.queue || [], st.records || []).forEach(function (j) {
    if (j && j.id) jobsById[j.id] = j;
  });
  Object.keys(musicState.downloads).forEach(function (id) {
    const rec = musicState.downloads[id];
    if (!rec || rec.mode !== 'earphone') return;
    const job = jobsById[id];
    if (!job) return;
    const btn = rec.btn;
    if (job.status === 'running') {
      if (btn) btn.textContent = '传输中 ' + Math.round(job.progress || 0) + '%';
    } else if (job.status === 'done') {
      if (btn) { btn.disabled = false; btn.textContent = '已存耳机'; }
      delete musicState.downloads[id];
    } else if (job.status === 'skipped') {
      if (btn) { btn.disabled = false; btn.textContent = '已在耳机'; }
      delete musicState.downloads[id];
    } else if (job.status === 'error') {
      if (btn) { btn.disabled = false; btn.textContent = '失败'; }
      delete musicState.downloads[id];
    }
  });
}

function musicRenderQueue() {
  const st = musicState.queueStatus;
  const status = $('#music-queue-status');
  if (status) {
    if (!st) {
      status.textContent = '未连接耳机';
    } else {
      const ear = st.earphone || {};
      const cap = ear.free_bytes != null ? ' · 可用 ' + formatBytes(ear.free_bytes) : '';
      if (st.busy) {
        status.textContent = '正在传输 · 总进度 ' + Math.round((st.overall_progress || 0) * 100) + '%' + cap;
      } else {
        status.textContent = '空闲' + cap;
      }
    }
  }

  const list = $('#music-queue-list');
  if (!list) return;
  const jobs = (st && (st.queue || []).concat(st.records || [])) || [];
  if (!jobs.length) {
    list.innerHTML = '<div class="music-empty">队列空闲，从搜索结果把歌曲存入耳机吧</div>';
    return;
  }
  list.innerHTML = '';
  jobs.forEach(function (j) {
    const item = document.createElement('div');
    item.className = 'mq-item';
    item.dataset.jobId = j.id || '';
    item.dataset.status = j.status || '';
    item.innerHTML =
      '<div class="mq-name"></div>' +
      '<div class="mq-stage"></div>' +
      '<div class="mq-message"></div>' +
      '<div class="mq-progress-bar"><div class="mq-progress-fill" style="width:0%"></div></div>';
    item.querySelector('.mq-name').textContent = (j.song_name || '') + (j.singers ? ' - ' + j.singers : '');
    item.querySelector('.mq-stage').textContent = j.stage || j.status || '';
    item.querySelector('.mq-message').textContent = j.message || j.error || '';
    const fill = item.querySelector('.mq-progress-fill');
    if (fill) fill.style.width = Math.round((j.progress || 0) * 100) + '%';
    list.appendChild(item);
  });
  musicUpdateQueueCount();
}

function musicUpdateQueueCount() {
  const st = musicState.queueStatus;
  const el = $('#music-queue-count');
  if (el) {
    const n = st ? ((st.counts && (st.counts.queued + st.counts.running)) || 0) : 0;
    el.textContent = n ? String(n) : '';
  }
}

async function musicCancelQueue() {
  try {
    await api('/api/music/earphone/cancel', { method: 'POST' });
    musicPollQueue();
  } catch (e) { /* api 已 toast */ }
}

/* ---------- 「已在耳机」标记 ---------- */

function musicScheduleInEarCheck() {
  if (musicState.inEarTimer) return;
  musicState.inEarTimer = setTimeout(function () {
    musicState.inEarTimer = null;
    musicRefreshInEar();
  }, 800);
}

function musicCollectCheckTracks() {
  const rows = document.querySelectorAll('#page-music .music-track');
  const out = [];
  rows.forEach(function (r) {
    const key = r.dataset.trackKey;
    if (!key) return;
    const track = musicState.results.find(function (x) { return x.track_key === key; })
      || musicState.favorites.find(function (x) { return x.track_key === key; })
      || musicState.recent.find(function (x) { return x.track_key === key; });
    if (track) out.push({ track_key: key, song_name: track.song_name, singers: track.singers, ext: track.ext });
  });
  return out;
}

async function musicRefreshInEar() {
  const tracks = musicCollectCheckTracks();
  if (!tracks.length) return;
  try {
    const data = await api('/api/music/earphone/check', { method: 'POST', body: { tracks: tracks }, silent: true });
    musicState.inEar = (data && data.existing) || {};
  } catch (e) { musicState.inEar = {}; }
  musicApplyInEar();
}

function musicApplyInEar() {
  document.querySelectorAll('#page-music .music-track').forEach(function (row) {
    musicSetInEar(row, !!musicState.inEar[row.dataset.trackKey]);
  });
}

function musicMarkInEar(rows) {
  rows.forEach(function (row) {
    musicSetInEar(row, !!musicState.inEar[row.dataset.trackKey]);
  });
}

function musicSetInEar(row, on) {
  row.classList.toggle('mt-in-ear', on);
  const badge = row.querySelector('.mt-in-ear');
  if (badge) badge.style.display = on ? '' : 'none';
}

/* ------------------------------------------------------------
 * 15. 静态资源常量
 * ---------------------------------------------------------- */

const STAR_SVG = '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M12 2l2.9 6.9L22 9.8l-5.4 4.9L18.2 22 12 18.3 5.8 22l1.6-7.3L2 9.8l7.1-.9z"/></svg>';

const EMPTY_SVG = '<svg viewBox="0 0 64 64" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><circle cx="32" cy="32" r="22"/><path d="M22 34l6-8 6 6 8-10"/><path d="M22 42h20"/></svg>';

/* ------------------------------------------------------------
 * 16. 页面注册表 & 启动
 * ---------------------------------------------------------- */

const PAGE_INIT = {
  overview: loadOverview,
  library: function () { if (!state.libraryLoaded) refreshLibrary().then(renderLibrary); else renderLibrary(); },
  order: loadOrderPage,
  import: loadImportPage,
  audio: loadAudioPage,
  keys: loadKeysPage,
  backups: loadBackupsPage,
  music: loadMusicPage,
};

bindPlayer();

// 导航按钮绑定
document.querySelectorAll('.nav-item').forEach(function (b) {
  b.onclick = function () { navigate(b.dataset.page); };
});

// 侧栏底部设备状态：点击即可扫描/重新连接设备
(function () {
  const foot = document.querySelector('.sidebar-foot');
  if (!foot) return;
  foot.title = '点击扫描 / 重新连接设备';
  foot.setAttribute('role', 'button');
  foot.setAttribute('tabindex', '0');
  foot.onclick = function () { scanDevice(); };
  foot.onkeydown = function (e) { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); scanDevice(); } };
})();


navigate(PAGES.includes(location.hash.replace('#/', '')) ? location.hash.replace('#/', '') : 'overview');
