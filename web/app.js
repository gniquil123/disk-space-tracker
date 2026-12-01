(() => {
  'use strict';

  const TOKEN_KEY = 'disk-delta.session-token';
  const PAGE_SIZE = 100;
  const VIEWABLE = new Set(['complete', 'warnings']);
  const SNAPSHOT_STATUS = {
    scanning: '扫描中', complete: '已完成', warnings: '有警告', cancelled: '已取消',
    failed: '扫描失败', interrupted: '已中断'
  };
  const ITEM_STATUS = {
    added: '新增', deleted: '已删除', grown: '增长', shrunk: '缩小', modified: '已修改',
    unchanged: '未变化', unknown: '不确定', replaced: '已替换', existing: '已有'
  };
  const PHASES = {
    starting: '准备扫描', preparing: '准备扫描', scanning: '正在扫描', walking: '遍历目录',
    enumerating: '枚举文件', measuring: '统计空间', aggregating: '汇总目录', finalizing: '保存快照',
    saving: '保存快照', cancelling: '正在取消', cancelled: '扫描已取消', done: '快照已完成',
    complete: '快照已完成', failed: '扫描失败', interrupted: '扫描已中断'
  };
  const ICONS = {
    dir: ['M3 6h7l2 3h9v11H3V6Z', 'M3 6V4h7l2 2h8v3'],
    file: ['M5 3h9l5 5v13H5V3Z', 'M14 3v6h5M8 13h8M8 17h6'],
    link: ['m9 15 6-6', 'M8 17H6a4 4 0 0 1-3-7l4-4a4 4 0 0 1 6 0M16 7h2a4 4 0 0 1 3 7l-4 4a4 4 0 0 1-6 0'],
    unknown: ['M5 3h14v18H5V3Z', 'M9 9a3 3 0 0 1 6 0c0 2-3 2-3 4M12 17h.01'],
    close: ['m6 6 12 12M18 6 6 18']
  };
  const $ = id => document.getElementById(id);
  const model = {
    afterId: '', beforeId: '', mode: 'tree', parent: '', metric: 'allocated',
    depth: '5', filter: 'all', search: '', offset: 0, listFilter: 'growth', minDelta: 0,
    starOnly: false
  };
  const app = {
    snapshots: [], usable: [], drives: [], job: null, knownUsable: null,
    running: false, starting: false, cancelling: false, cancelRequested: false,
    stopped: false, closing: false, stateLoaded: false, stateLoading: false,
    statePromise: null, pollTimer: null, awaitedJobId: null, authFailed: false,
    rootEdited: false, driveSignature: '', snapshotSignature: '',
    viewVersion: 0, viewController: null, viewLoading: false, view: null,
    renderedContext: null, searchTimer: null, deltaTimer: null, composing: false, emptyAction: 'scan',
    tree: { expanded: new Set(), children: new Map(), loading: new Set(), errors: new Map() },
    rowItems: new Map(), migrating: false, migration: null, pendingDelete: null
  };
  const MIGRATION_PHASES = {
    pending: '准备压缩', preparing: '准备压缩', paths: '整理路径字典',
    entries: '重写快照明细', vacuuming: '回收磁盘空间'
  };
  const notices = new Map();
  const opening = new Set();
  const integerFormatter = new Intl.NumberFormat('zh-CN');
  let token = '';

  function element(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = String(text);
    return node;
  }

  function icon(name) {
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('class', 'icon');
    svg.setAttribute('aria-hidden', 'true');
    const paths = Object.hasOwn(ICONS, name) ? ICONS[name] : ICONS.unknown;
    paths.forEach(d => {
      const path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
      path.setAttribute('d', d);
      svg.append(path);
    });
    return svg;
  }

  function selectOption(label, value) {
    const option = element('option', '', label);
    option.value = String(value);
    return option;
  }

  function text(id, value) { $(id).textContent = String(value); }
  function isNumber(value) { return typeof value === 'number' && Number.isFinite(value); }
  function count(value) { return isNumber(value) ? integerFormatter.format(value) : '未知'; }
  function positiveCount(value) { return isNumber(value) && value > 0; }
  function idOf(value) { return value === null || value === undefined ? '' : String(value); }

  function bytes(value, signed = false) {
    if (!isNumber(value)) return '未知';
    const absolute = Math.abs(value);
    const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB', 'PiB'];
    const unit = absolute === 0 ? 0 : Math.min(Math.floor(Math.log(absolute) / Math.log(1024)), units.length - 1);
    const amount = absolute / (1024 ** Math.max(0, unit));
    const digits = unit <= 0 ? 0 : amount >= 100 ? 1 : 2;
    const formatted = amount.toLocaleString('zh-CN', { maximumFractionDigits: digits });
    const sign = value < 0 ? '−' : signed && value > 0 ? '+' : '';
    return `${sign}${formatted} ${units[Math.max(0, unit)]}`;
  }

  function timestamp(value) {
    if (value === null || value === undefined || value === '') return NaN;
    if (typeof value === 'number' || /^\d+(\.\d+)?$/.test(String(value))) {
      const number = Number(value);
      return number >= 1e16 ? number / 1e6 : number < 1e12 ? number * 1000 : number;
    }
    return new Date(value).getTime();
  }

  function dateLabel(value) {
    const time = timestamp(value);
    if (!Number.isFinite(time)) return '时间未知';
    const date = new Date(time);
    const pad = number => String(number).padStart(2, '0');
    return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
  }

  function statusLabel(status) {
    return Object.hasOwn(SNAPSHOT_STATUS, status) ? SNAPSHOT_STATUS[status] : '状态未知';
  }

  function depthLabel(snapshot) {
    const depth = snapshot ? snapshot.max_depth ?? snapshot.depth : null;
    return depth === null || depth === undefined ? '不限层数' : `前 ${depth} 层`;
  }

  function rootLabel(root) {
    const value = String(root || '');
    const parts = value.split(/[\\/]+/).filter(Boolean);
    if (parts.length <= 2 || value.length <= 26) return value;
    return `${parts[0]}\\…\\${parts[parts.length - 1]}`;
  }

  function snapshotSizeLabel(snapshot) {
    if (!snapshot) return '—';
    if (snapshot.status === 'scanning') return '统计中…';
    if (!VIEWABLE.has(snapshot.status)) return '未完成';
    if (!isNumber(snapshot.allocated)) return '大小未知';
    const partial = positiveCount(snapshot.incomplete) || positiveCount(snapshot.unknown) || positiveCount(snapshot.skipped);
    return `${partial ? '≥ ' : ''}${bytes(snapshot.allocated)}`;
  }

  function showMessage(key, type, message, dismissible = true) {
    const existing = notices.get(key);
    if (existing && existing.message === message && existing.type === type) return;
    const box = element('div', `message message-${type}`);
    box.setAttribute('role', type === 'error' ? 'alert' : 'status');
    box.append(element('p', '', message));
    if (dismissible) {
      const close = element('button', 'message-close');
      close.type = 'button';
      close.setAttribute('aria-label', '关闭这条提示');
      close.append(icon('close'));
      close.addEventListener('click', () => clearMessage(key));
      box.append(close);
    }
    if (existing) existing.node.replaceWith(box);
    else $('messages').append(box);
    notices.set(key, { node: box, message, type });
  }

  function clearMessage(key) {
    const notice = notices.get(key);
    if (notice) notice.node.remove();
    notices.delete(key);
  }

  function initializeToken() {
    const fragment = new URLSearchParams(window.location.hash.slice(1));
    const supplied = fragment.get('token');
    if (fragment.has('token')) {
      token = supplied || '';
      try {
        window.history.replaceState(window.history.state, '', window.location.pathname + window.location.search);
      } catch {
        showMessage('token-url', 'warning', '浏览器未能移除地址中的访问凭证，请勿复制或分享当前页面地址。', false);
      }
      try {
        if (token) window.sessionStorage.setItem(TOKEN_KEY, token);
        else window.sessionStorage.removeItem(TOKEN_KEY);
      } catch {
        showMessage('token-storage', 'warning', '浏览器禁止会话存储。当前页面仍可使用，刷新后请从启动器重新打开。');
      }
    } else {
      try { token = window.sessionStorage.getItem(TOKEN_KEY) || ''; }
      catch { token = ''; }
    }
    if (!token) {
      showMessage('auth', 'error', '缺少本地访问凭证。请通过磁盘空间侦探启动器提供的地址打开页面；不要直接打开 HTML 文件。', false);
      setConnection('error', '未认证');
    }
  }

  async function api(path, { method = 'GET', body, signal } = {}) {
    if (!token) throw new Error('访问凭证不可用，请从启动器重新打开页面。');
    if (app.stopped) throw new Error('本地服务已停止，请从启动器重新打开。');
    const controller = new AbortController();
    let timedOut = false;
    const forwardAbort = () => controller.abort();
    if (signal) {
      if (signal.aborted) controller.abort();
      else signal.addEventListener('abort', forwardAbort, { once: true });
    }
    const timer = window.setTimeout(() => { timedOut = true; controller.abort(); }, 45000);
    try {
      const headers = { Accept: 'application/json', Authorization: `Bearer ${token}` };
      if (body !== undefined) headers['Content-Type'] = 'application/json';
      const response = await fetch(`/api/${path}`, {
        method, headers, ...(body === undefined ? {} : { body: JSON.stringify(body) }),
        signal: controller.signal, cache: 'no-store', credentials: 'same-origin', redirect: 'error'
      });
      let data;
      try { data = await response.json(); }
      catch {
        if (controller.signal.aborted) throw new DOMException('Aborted', 'AbortError');
        throw new Error(`本地服务返回了无法读取的响应（HTTP ${response.status}），请刷新重试。`);
      }
      if (!response.ok) {
        const detail = data && typeof data.error === 'string' ? data.error : data && typeof data.message === 'string' ? data.message : '';
        let message = detail || `操作未完成（HTTP ${response.status}），请稍后重试。`;
        if (response.status === 401 || response.status === 403) {
          app.authFailed = true;
          message = '本地访问凭证已失效或请求被拒绝，请通过启动器重新打开页面。';
        } else if (response.status === 409) {
          message = `当前状态暂不允许此操作，请等待扫描停止或刷新状态。${detail ? ` ${detail}` : ''}`;
        }
        const error = new Error(message);
        error.status = response.status;
        throw error;
      }
      return data;
    } catch (error) {
      if (timedOut) throw new Error('本地服务响应超时，请刷新状态确认操作结果，勿连续重复创建快照。');
      if (error.name === 'AbortError') throw error;
      if (error instanceof TypeError) throw new Error('无法连接本地服务。请确认启动器仍在运行，再点击“刷新状态”重试。');
      throw error;
    } finally {
      window.clearTimeout(timer);
      if (signal) signal.removeEventListener('abort', forwardAbort);
    }
  }

  function setConnection(state, label) {
    text('connection-text', label);
    const dot = $('connection-label').querySelector('.status-dot');
    dot.className = `status-dot${state === 'error' ? ' error' : state === 'ready' ? '' : ' neutral'}`;
  }

  function rootKey(root) { return String(root || '').replace(/\//g, '\\').replace(/\\+$/, '').toLowerCase(); }
  function sameScope(a, b) {
    return rootKey(a.root) === rootKey(b.root) && a.volume_key !== null && a.volume_key !== undefined &&
      b.volume_key !== null && b.volume_key !== undefined && String(a.volume_key) === String(b.volume_key) && a.rules === b.rules;
  }
  function afterSnapshot() { return app.usable.find(snapshot => idOf(snapshot.id) === model.afterId); }
  function beforeSnapshot() { return app.usable.find(snapshot => idOf(snapshot.id) === model.beforeId); }
  function beforeCandidates(after = afterSnapshot()) {
    if (!after) return [];
    const position = app.usable.findIndex(snapshot => idOf(snapshot.id) === idOf(after.id));
    return app.usable.slice(position + 1).filter(snapshot => sameScope(after, snapshot));
  }
  function resetNavigation() { model.offset = 0; model.parent = ''; }
  function choosePair(after = app.usable[0]) {
    model.afterId = after ? idOf(after.id) : '';
    model.beforeId = after ? idOf(beforeCandidates(after)[0]?.id) : '';
    resetNavigation();
  }

  function syncAvailability() {
    const unavailable = !token || app.stopped || app.authFailed || app.migrating;
    $('scan-button').disabled = unavailable || !app.stateLoaded || app.running || app.starting || app.closing;
    text('scan-button-label', app.starting ? '正在启动…' : app.running ? '扫描进行中' : '创建快照');
    $('refresh-button').disabled = app.stateLoading || app.stopped;
    $('shutdown-button').disabled = unavailable || !app.stateLoaded || app.running || app.starting || app.closing;
    $('shutdown-button').title = app.running || app.starting ? '请先取消扫描，等待停止后再退出' : '安全停止本地服务';
    $('cancel-button').disabled = !app.running || app.cancelling || app.cancelRequested || unavailable;
    text('cancel-button', app.cancelRequested || app.cancelling ? '正在取消…' : '取消扫描');
    $('after-select').disabled = unavailable || app.usable.length === 0;
    $('before-select').disabled = unavailable || beforeCandidates().length === 0;
    $('latest-pair-button').disabled = unavailable || app.usable.length === 0;
    $('open-root-button').disabled = unavailable || !afterSnapshot();
    $('shutdown-confirm').disabled = app.closing || app.running || app.starting;
    $('shutdown-dismiss').disabled = app.closing;
    ['drive-select', 'root-input', 'label-input', 'scan-depth-select', 'filter-select', 'min-delta-input', 'search-input'].forEach(id => { $(id).disabled = app.stopped; });
    document.querySelectorAll('[data-mode], [data-metric]').forEach(button => { button.disabled = app.stopped; });
    $('depth-select').disabled = model.mode !== 'folders' || app.stopped;
    const pages = pageStats();
    $('first-page').disabled = unavailable || app.viewLoading || !app.view || pages.page <= 1;
    $('previous-page').disabled = unavailable || app.viewLoading || !app.view || pages.page <= 1;
    $('next-page').disabled = unavailable || app.viewLoading || !app.view || pages.page === 0 || pages.page >= pages.pageCount;
    $('last-page').disabled = unavailable || app.viewLoading || !app.view || pages.page === 0 || pages.page >= pages.pageCount;
  }

  function renderDrives() {
    const signature = JSON.stringify(app.drives.map(drive => [drive.path, drive.label]));
    if (signature !== app.driveSignature) {
      const previous = $('drive-select').value;
      const options = [selectOption('选择磁盘…', '')];
      app.drives.forEach(drive => {
        const name = drive.label ? `${drive.path}  ${drive.label}` : String(drive.path);
        options.push(selectOption(name, String(drive.path)));
      });
      $('drive-select').replaceChildren(...options);
      if (app.drives.some(drive => String(drive.path) === previous)) $('drive-select').value = previous;
      app.driveSignature = signature;
    }
    if (!app.rootEdited && !$('root-input').value && app.drives.length) {
      $('root-input').value = String(app.drives[0].path);
      $('drive-select').value = String(app.drives[0].path);
    }
    renderDriveDetail();
  }

  function renderDriveDetail() {
    const root = rootKey($('root-input').value.trim());
    const drive = app.drives.find(item => rootKey(item.path) === root);
    if (!drive) {
      text('drive-detail', '可输入绝对目录进行试扫；默认记录前 7 层，可在右侧调整。');
      return;
    }
    const used = isNumber(drive.total) && isNumber(drive.free) ? drive.total - drive.free : null;
    text('drive-detail', `${drive.path}  总容量 ${bytes(drive.total)} · 已用 ${bytes(used)} · 可用 ${bytes(drive.free)}`);
  }

  function snapshotOption(snapshot) {
    return selectOption(`${dateLabel(snapshot.finished || snapshot.started)} · ${snapshot.label || snapshot.root} · ${depthLabel(snapshot)}${snapshot.status === 'warnings' ? ' · 有警告' : ''}`, idOf(snapshot.id));
  }

  function renderSelectors() {
    const afterOptions = app.usable.map(snapshotOption);
    $('after-select').replaceChildren(...(afterOptions.length ? afterOptions : [selectOption('尚无可浏览的快照', '')]));
    $('after-select').value = model.afterId;
    $('before-select').replaceChildren(selectOption('不对比 · 浏览单次快照', ''), ...beforeCandidates().map(snapshotOption));
    $('before-select').value = model.beforeId;
    $('before-select').title = '仅可选择同一扫描位置、同一卷标识、同一扫描范围的较早完整或有警告快照';
    renderScope();
    syncAvailability();
  }

  function renderScope() {
    const after = afterSnapshot();
    text('comparison-root', after ? `${after.root} · ${depthLabel(after)}` : '等待创建第一份快照');
    text('comparison-context', model.beforeId ? '同一位置 · 同一磁盘卷 · 同一扫描范围' : after ? '单次浏览 · 再记录一次即可比较' : '第一次记录，也能完整浏览');
  }

  function renderHistory() {
    const starredCount = app.snapshots.filter(snapshot => snapshot.starred).length;
    text('history-count', model.starOnly ? starredCount + '/' + app.snapshots.length : app.snapshots.length);
    const starFilter = $('star-filter');
    starFilter.setAttribute('aria-pressed', String(model.starOnly));
    starFilter.classList.toggle('active', model.starOnly);
    starFilter.disabled = app.stopped || app.migrating || starredCount === 0;
    const visible = model.starOnly ? app.snapshots.filter(snapshot => snapshot.starred) : app.snapshots;
    const fragment = document.createDocumentFragment();
    if (!visible.length) {
      fragment.append(element('p', 'history-empty', model.starOnly
        ? '还没有标星的快照。\n点快照右上角的星标即可收藏。'
        : '还没有快照。\n从右侧创建第一份空间记录。'));
      $('snapshot-history').replaceChildren(fragment);
      return;
    }
    const groups = new Map();
    visible.forEach(snapshot => {
      const key = rootKey(snapshot.root) || 'unknown';
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(snapshot);
    });
    groups.forEach(unsorted => {
      const items = unsorted.slice().sort((a, b) =>
        ((b.starred ? 1 : 0) - (a.starred ? 1 : 0)) ||
        ((timestamp(b.started) || 0) - (timestamp(a.started) || 0)));
      const latest = items[0];
      const selectedId = model.afterId;
      const group = element('section', 'history-group');
      group.setAttribute('aria-label', `扫描位置 ${latest.root || '未知'}`);
      const heading = element('div', 'history-group-heading');
      const location = element('span', 'history-group-root', rootLabel(latest.root) || '位置未知');
      location.title = latest.root || '位置未知';
      location.setAttribute('aria-label', latest.root || '位置未知');
      heading.append(location, element('span', 'history-group-count', `${items.length} 份`));
      const box = element('div', 'history-group-items');
      items.forEach(snapshot => {
        const selectable = VIEWABLE.has(snapshot.status);
        const selected = idOf(snapshot.id) === selectedId;
        const button = element('button', `history-item${selected ? ' selected' : ''}${snapshot.status === 'warnings' ? ' warning' : ''}`);
        button.type = 'button';
        button.dataset.snapshotId = idOf(snapshot.id);
        button.disabled = !selectable || app.stopped || app.migrating;
        button.setAttribute('aria-pressed', String(selected));
        button.title = [snapshot.label || '未命名快照', dateLabel(snapshot.finished || snapshot.started), statusLabel(snapshot.status),
          `快照合计 ${snapshotSizeLabel(snapshot)}`, `扫描范围 ${depthLabel(snapshot)}`, snapshot.error || '',
          selectable ? '点击浏览此快照，并自动选择同位置的前一次记录' : '未完成的快照不能浏览或比较'].filter(Boolean).join('\n');
        button.append(element('strong', '', snapshot.label || '未命名快照'));
        const meta = element('span', 'history-meta');
        meta.append(element('span', '', dateLabel(snapshot.finished || snapshot.started)));
        meta.append(element('span', 'history-badge', `${selected ? 'B · ' : ''}${statusLabel(snapshot.status)}`));
        button.append(meta);
        const size = element('span', 'history-size');
        const totalText = VIEWABLE.has(snapshot.status) && isNumber(snapshot.allocated) ? `合计 ${snapshotSizeLabel(snapshot)}` : snapshotSizeLabel(snapshot);
        size.append(element('span', 'history-size-value', totalText),
          element('span', 'history-depth', depthLabel(snapshot)));
        button.append(size);
        const entry = element('div', 'history-entry' + (snapshot.starred ? ' starred' : ''));
        const actions = element('div', 'history-actions');
        const star = element('button', 'history-action star' + (snapshot.starred ? ' on' : ''));
        star.type = 'button';
        star.dataset.starId = idOf(snapshot.id);
        star.dataset.starred = snapshot.starred ? '1' : '0';
        star.setAttribute('aria-pressed', String(Boolean(snapshot.starred)));
        star.setAttribute('aria-label', snapshot.starred ? '取消标星' : '标星');
        star.title = snapshot.starred ? '取消标星' : '标星：置顶显示，并可在「只看标星」中筛选';
        star.textContent = snapshot.starred ? '★' : '☆';
        star.disabled = app.stopped || app.migrating;
        const remove = element('button', 'history-action remove');
        remove.type = 'button';
        remove.dataset.deleteId = idOf(snapshot.id);
        remove.setAttribute('aria-label', '删除快照记录');
        remove.title = '删除这份快照记录（磁盘上的文件不受影响）';
        remove.textContent = '×';
        remove.disabled = app.stopped || app.migrating || snapshot.status === 'scanning';
        actions.append(star, remove);
        entry.append(button, actions);
        box.append(entry);
      });
      group.append(heading, box);
      fragment.append(group);
    });
    $('snapshot-history').replaceChildren(fragment);
  }

  function renderMigration() {
    const migration = app.migration;
    const failed = Boolean(migration && migration.phase === 'failed');
    const banner = $('migration-banner');
    document.body.classList.toggle('migrating', app.migrating);
    banner.hidden = !app.migrating && !failed;
    if (banner.hidden) return;
    if (failed) {
      text('migration-title', '历史数据压缩失败');
      $('migration-detail').textContent = (migration.error || '未知错误') + '；原数据库保持不变，重新打开程序会再次尝试。';
      $('migration-bar').style.width = '0%';
      return;
    }
    const total = Number(migration.total) || 0;
    const processed = Number(migration.processed) || 0;
    const phase = MIGRATION_PHASES[migration.phase] || '准备中';
    text('migration-title', '正在压缩历史快照数据');
    $('migration-detail').textContent = total
      ? phase + ' · ' + integerFormatter.format(processed) + ' / ' + integerFormatter.format(total)
      : phase + ' · 首次打开需要重写存储结构，请勿关闭窗口。';
    $('migration-bar').style.width = total
      ? Math.min(100, Math.round(processed / total * 100)) + '%' : '15%';
  }

  async function toggleStar(button) {
    const id = button.dataset.starId;
    const starred = button.dataset.starred !== '1';
    button.disabled = true;
    try {
      await api('star', { method: 'POST', body: { id: Number(id), starred } });
      const snapshot = app.snapshots.find(item => idOf(item.id) === id);
      if (snapshot) snapshot.starred = starred ? 1 : 0;
      app.snapshotSignature = '';
      renderHistory();
      showMessage('star', 'success', starred ? '已标星，会置顶显示。' : '已取消标星。');
    } catch (error) {
      showMessage('star', 'error', '标星失败。' + error.message);
      button.disabled = false;
    }
  }

  function askDelete(button) {
    const snapshot = app.snapshots.find(item => idOf(item.id) === button.dataset.deleteId);
    if (!snapshot) return;
    app.pendingDelete = snapshot;
    const detail = [snapshot.label || '未命名快照',
      dateLabel(snapshot.finished || snapshot.started),
      statusLabel(snapshot.status),
      VIEWABLE.has(snapshot.status) ? '合计 ' + snapshotSizeLabel(snapshot) : ''].filter(Boolean).join(' · ');
    $('delete-description').textContent = detail +
      '\n删除后无法恢复。只删除这份记录及其明细，磁盘上的真实文件不受影响。';
    $('delete-dialog').showModal();
  }

  async function deleteSnapshot() {
    const snapshot = app.pendingDelete;
    if (!snapshot) return;
    $('delete-confirm').disabled = true;
    try {
      await api('delete', { method: 'POST', body: { id: Number(idOf(snapshot.id)) } });
      $('delete-dialog').close();
      app.pendingDelete = null;
      app.snapshotSignature = '';
      showMessage('delete', 'success', '快照记录已删除，占用的空间已回收。');
      await refreshState(true);
    } catch (error) {
      $('delete-dialog').close();
      showMessage('delete', 'error', '删除失败。' + error.message);
    } finally {
      $('delete-confirm').disabled = false;
    }
  }

  function renderScan() {
    const job = app.job;
    $('scan-progress').hidden = !job;
    if (!job) return;
    const active = app.running;
    const phase = Object.hasOwn(PHASES, job.phase) ? PHASES[job.phase] : active ? '正在扫描' : statusLabel(job.status);
    text('scan-phase', active ? phase : statusLabel(job.status));
    text('scan-progress-status', active ? `阶段：${job.phase || 'scanning'} · 扫描${depthLabel(job)} · 不估算百分比` : '已停止扫描；仅完成或有警告的快照可浏览');
    text('progress-files', count(job.files));
    text('progress-dirs', count(job.dirs));
    text('progress-bytes', bytes(job.bytes));
    text('progress-path', job.current || (active ? '等待扫描进度…' : '扫描任务已结束'));
    $('progress-path').title = job.current || '';
    $('cancel-button').hidden = !active;
    $('scan-activity-track').hidden = !active;
    $('scan-activity').classList.toggle('finished', !active);
  }

  function reportOutcome(snapshot) {
    if (!snapshot) return;
    clearMessage('cancel');
    const error = typeof snapshot.error === 'string' && snapshot.error ? ` ${snapshot.error}` : '';
    if (snapshot.status === 'complete') showMessage('scan-outcome', 'success', model.beforeId ? '快照已保存。已自动选中本次记录，并匹配同位置、同一扫描范围的较早快照。' : `快照已保存，记录范围：${depthLabel(snapshot)}。尚无同位置、同一扫描范围的较早快照，暂按单次记录展示。`);
    else if (snapshot.status === 'warnings') showMessage('scan-outcome', 'warning', `快照已保存，但有无法读取或占用不明的项目。请查看统计下方的数据质量提示；未知不等于零。${error}`);
    else if (snapshot.status === 'failed') showMessage('scan-outcome', 'error', `扫描未完成，无法用于浏览或比较。请检查路径、磁盘连接及访问权限。${error}`);
    else if (snapshot.status === 'cancelled') showMessage('scan-outcome', 'info', '扫描已取消。不完整的本次记录不会用于浏览或比较，已有快照保持不变。');
    else if (snapshot.status === 'interrupted') showMessage('scan-outcome', 'warning', `上一次扫描意外中断，不能用于比较。请重新创建快照。${error}`);
  }

  function applyState(data) {
    app.migration = data.migration || null;
    app.migrating = Boolean(app.migration && !['done', 'failed'].includes(app.migration.phase));
    renderMigration();
    const previousJobId = idOf(app.job?.id);
    const wasRunning = app.running;
    const initial = app.knownUsable === null;
    const previousPair = `${model.afterId}|${model.beforeId}`;
    app.drives = Array.isArray(data.drives) ? data.drives : [];
    app.snapshots = (Array.isArray(data.snapshots) ? data.snapshots : []).slice().sort((a, b) => {
      const timeDifference = (timestamp(b.started) || 0) - (timestamp(a.started) || 0);
      return timeDifference || idOf(b.id).localeCompare(idOf(a.id), undefined, { numeric: true });
    });
    app.usable = app.snapshots.filter(snapshot => VIEWABLE.has(snapshot.status));
    const newlyUsable = initial ? [] : app.usable.filter(snapshot => !app.knownUsable.has(idOf(snapshot.id)));
    app.job = data.job || null;
    app.running = app.job?.status === 'scanning';
    if (!app.running) app.cancelRequested = false;
    if (initial || !afterSnapshot()) choosePair();
    else if (newlyUsable.length) choosePair(newlyUsable[0]);
    else if (model.beforeId && !beforeCandidates().some(snapshot => idOf(snapshot.id) === model.beforeId)) model.beforeId = '';
    app.knownUsable = new Set(app.usable.map(snapshot => idOf(snapshot.id)));
    const signature = JSON.stringify(app.snapshots.map(s => [s.id, s.status, s.label, s.root, s.started, s.finished, s.error, s.max_depth, s.allocated]));
    const pairChanged = previousPair !== `${model.afterId}|${model.beforeId}`;
    if (signature !== app.snapshotSignature || pairChanged || initial) {
      renderSelectors();
      renderHistory();
      app.snapshotSignature = signature;
    }
    renderDrives();
    text('data-directory', data.data_dir || '未提供存储位置');
    renderScan();
    if (initial || pairChanged || newlyUsable.length) void loadView();
    const watchedId = app.awaitedJobId || (wasRunning ? previousJobId : '');
    const watched = app.snapshots.find(snapshot => idOf(snapshot.id) === watchedId);
    if (watched && watched.status !== 'scanning') {
      reportOutcome(watched);
      app.awaitedJobId = null;
    } else if (wasRunning && !app.running && app.job) reportOutcome(app.job);
    else if (initial && ['failed', 'interrupted', 'cancelled'].includes(app.snapshots[0]?.status)) reportOutcome(app.snapshots[0]);
  }

  async function refreshState(force = false) {
    if (app.statePromise) {
      if (force) { await app.statePromise; return refreshState(); }
      return app.statePromise;
    }
    if (!token || app.stopped) return;
    window.clearTimeout(app.pollTimer);
    app.stateLoading = true;
    syncAvailability();
    app.statePromise = (async () => {
      try {
        const data = await api('state');
        if (app.stopped) return;
        app.stateLoaded = true;
        app.authFailed = false;
        clearMessage('state');
        setConnection('ready', '本地服务已连接');
        applyState(data);
      } catch (error) {
        if (app.stopped) return;
        showMessage('state', 'error', error.message);
        setConnection('error', app.authFailed ? '认证失效' : '连接异常');
      } finally {
        app.stateLoading = false;
        syncAvailability();
      }
    })();
    await app.statePromise;
    app.statePromise = null;
    if ((app.running || app.migrating) && !app.stopped && !app.authFailed) app.pollTimer = window.setTimeout(() => void refreshState(), app.migrating ? 700 : 1000);
  }

  function setStat(id, value, { signed = false, absent = false, loading = false } = {}) {
    const node = $(id);
    node.textContent = loading || absent ? '—' : bytes(value, signed);
    node.className = 'stat-value';
    if (!loading && !absent && !isNumber(value)) node.classList.add('text-value');
    if (!loading && !absent && signed && isNumber(value)) {
      if (value > 0) node.classList.add('positive');
      if (value < 0) node.classList.add('negative');
    }
    node.title = !loading && !absent && isNumber(value) ? `${signed && value > 0 ? '+' : ''}${integerFormatter.format(value)} 字节` : '';
  }

  function renderSummary(summary = null) {
    const after = summary?.after || afterSnapshot();
    const before = summary ? summary.before : beforeSnapshot();
    const loading = !summary;
    const metric = model.metric === 'allocated' ? '实际占用' : '文件大小';
    const partial = summary && (positiveCount(summary.incomplete) || (model.metric === 'allocated' && positiveCount(summary.unknown)));
    setStat('stat-before', summary?.before_bytes, { absent: !before, loading });
    setStat('stat-after', summary?.after_bytes, { absent: !after, loading });
    setStat('stat-delta', summary?.delta, { absent: !before, signed: true, loading });
    setStat('stat-volume', summary?.disk_used_delta, { absent: !before, signed: true, loading });
    text('stat-before-note', !before ? '未选基线 · 单次浏览' : loading ? '正在读取快照…' : `${metric} · ${count(before.files)} 个文件${partial ? ' · 合计需核实' : ''}`);
    text('stat-after-note', !after ? '等待第一份快照' : loading ? '正在读取快照…' : `${metric} · ${count(after.files)} 个文件${partial ? ' · 合计需核实' : ''}`);
    text('stat-delta-note', !before ? '再创建一次快照，即可对比' : loading ? '正在计算变化…' : partial ? '含未知或不完整项，不是完整净变化' : `${metric} · B − A`);
    text('stat-volume-note', !before ? '两次快照后显示 · 与目录口径不同' : loading ? '正在读取卷空间…' : '系统卷已用空间 · 不代表目录归属');
    renderQuality(summary);
  }

  function renderQuality(summary) {
    const rows = [];
    if (summary) {
      const incomplete = summary.incomplete;
      const unknown = summary.unknown;
      if (positiveCount(incomplete) || positiveCount(unknown)) {
        rows.push(`当前比较包含 ${count(incomplete)} 个不完整项、${count(unknown)} 个未知项。未知不等于零；目录数字可能仅是已知部分，不能视作完整精确合计。`);
      }
      [['A', summary.before], ['B', summary.after]].forEach(([letter, snapshot]) => {
        if (!snapshot) return;
        const warnings = [];
        if (positiveCount(snapshot.incomplete)) warnings.push(`${count(snapshot.incomplete)} 项不完整`);
        if (positiveCount(snapshot.unknown)) warnings.push(`${count(snapshot.unknown)} 项占用未知`);
        if (positiveCount(snapshot.skipped)) warnings.push(`${count(snapshot.skipped)} 项已跳过`);
        if (snapshot.status === 'warnings' && !warnings.length) warnings.push('存在读取警告');
        if (warnings.length) rows.push(`${letter} 快照：${warnings.join('；')}。权限不足、被排除或无法读取的项目不会按零处理。`);
        if (snapshot.error) rows.push(`${letter} 快照提示：${snapshot.error}`);
      });
    }
    $('quality-details').hidden = rows.length === 0;
    if (!rows.length) return;
    text('quality-summary', `数据质量提示 · ${positiveCount(summary.incomplete) ? `${count(summary.incomplete)} 项不完整` : '部分项目需留意'}${positiveCount(summary.unknown) ? ` / ${count(summary.unknown)} 项未知` : ''} · 合计不一定完整`);
    $('quality-content').replaceChildren(...rows.map(row => element('p', '', row)));
  }

  function renderViewControls() {
    document.querySelectorAll('[data-mode]').forEach(button => {
      const active = button.dataset.mode === model.mode;
      button.classList.toggle('active', active);
      button.setAttribute('aria-selected', String(active));
      button.tabIndex = active ? 0 : -1;
    });
    document.querySelectorAll('[data-metric]').forEach(button => {
      const active = button.dataset.metric === model.metric;
      button.classList.toggle('active', active);
      button.setAttribute('aria-pressed', String(active));
    });
    $('result-content').setAttribute('aria-labelledby', `tab-${model.mode}`);
    $('depth-select').value = model.mode === 'folders' ? model.depth : '0';
    $('depth-select').disabled = model.mode !== 'folders' || app.stopped;
    $('depth-field').hidden = model.mode !== 'folders';
    $('depth-select').title = model.mode === 'folders' ? '仅限制目录榜单的展示层级，不改变快照记录范围' : '目录下钻不受榜单层级限制';
    $('filter-select').value = model.filter;
    $('filter-select').options[0].textContent = model.beforeId ? '仅正增长' : '全部（首次快照）';
    $('min-delta-field').hidden = !model.beforeId;
    const scope = depthLabel(afterSnapshot());
    const description = model.mode === 'folders' ? `${model.depth === '0' ? '展示全部已记录的目录层级' : `仅展示前 ${model.depth} 层目录`}，快照记录范围：${scope}。${model.beforeId ? '仅显示目录合计。' : ''}` : `按实际父子层级显示（${scope}）。点击目录名或箭头展开 / 合并。${model.beforeId ? '对比时仅显示目录。' : '单次浏览可显示文件。'}`;
    const threshold = model.beforeId && model.minDelta > 0 ? ` 仅显示差异绝对值 ≥ ${bytes(model.minDelta)}；差异未知项保留。` : '';
    text('results-description', `${description}${model.filter === 'changes' ? ' 包含新增、删除、缩小、修改与不确定项。' : ''}${threshold}`);
    text('metric-description', model.metric === 'allocated' ? '实际占用未知时不会以文件大小代替' : '文件大小为逻辑长度，不等同于磁盘实际占用');
    text('path-column-heading', model.mode === 'tree' ? '名称 / 层级' : '目录 / 相对路径');
    text('delta-column-heading', model.beforeId ? '变化 · B − A' : '变化');
    renderBreadcrumbs();
  }

  function renderBreadcrumbs() {
    const nav = $('breadcrumbs');
    nav.hidden = model.mode !== 'tree' || !model.afterId;
    if (nav.hidden) return;
    const crumbs = [{ name: afterSnapshot()?.root || '扫描根目录', path: '' }];
    const expression = /[^\\/]+/g;
    let match;
    while ((match = expression.exec(model.parent)) !== null) {
      crumbs.push({ name: match[0], path: model.parent.slice(0, match.index + match[0].length) });
    }
    const fragment = document.createDocumentFragment();
    crumbs.forEach((crumb, index) => {
      if (index) fragment.append(element('span', 'breadcrumb-separator', '/'));
      const button = element('button', '', crumb.name);
      button.type = 'button';
      button.dataset.parent = crumb.path;
      button.title = crumb.path || afterSnapshot()?.root || '扫描根目录';
      if (index === crumbs.length - 1) button.setAttribute('aria-current', 'location');
      fragment.append(button);
    });
    nav.replaceChildren(fragment);
  }

  function showResultState(kind, title, description, action = null) {
    $('table-container').hidden = true;
    $('result-state').hidden = false;
    $('result-state').classList.toggle('loading', kind === 'loading');
    text('result-state-title', title);
    text('result-state-description', description);
    app.emptyAction = action;
    $('result-state-button').hidden = !action;
    text('result-state-button', action === 'retry' ? '重新读取' : action === 'clear' ? '查看全部项目' : '创建第一份快照');
    $('onboarding-steps').hidden = kind !== 'first';
  }

  function invalidateView() {
    app.viewVersion += 1;
    if (app.viewController) app.viewController.abort();
    app.viewController = null;
  }

  function resetTree() {
    app.tree.expanded.clear();
    app.tree.children.clear();
    app.tree.loading.clear();
    app.tree.errors.clear();
  }

  async function loadView() {
    window.clearTimeout(app.searchTimer);
    window.clearTimeout(app.deltaTimer);
    invalidateView();
    resetTree();
    const version = app.viewVersion;
    app.view = null;
    app.renderedContext = null;
    renderViewControls();
    renderSummary();
    if (!model.afterId || app.stopped) {
      app.viewLoading = false;
      $('result-content').setAttribute('aria-busy', 'false');
      showResultState(app.stopped ? 'stopped' : 'first', app.stopped ? '本地服务已停止' : '先留下一份磁盘快照', app.stopped ? '快照已保存在本机。下次通过启动器打开，即可继续查看。' : '第一次看清空间分布，第二次开始发现变化。\n默认记录前 7 层目录，也可选择不限层数。', app.stopped ? null : 'scan');
      renderPagination();
      syncAvailability();
      return;
    }
    app.viewLoading = true;
    app.viewController = new AbortController();
    const context = { after: afterSnapshot()?.id, before: beforeSnapshot()?.id, beforeId: model.beforeId, metric: model.metric };
    $('result-content').setAttribute('aria-busy', 'true');
    showResultState('loading', '正在读取快照…', '从本地数据库读取，不会重新扫描磁盘。');
    text('page-info', '正在读取本页数据…');
    syncAvailability();
    const params = new URLSearchParams({
      after: model.afterId, mode: model.mode, parent: model.parent, metric: model.metric,
      depth: model.mode === 'folders' ? model.depth : '0', offset: String(model.offset), search: model.search,
      filter: model.filter, min_delta: String(model.beforeId ? model.minDelta : 0)
    });
    if (model.beforeId) params.set('before', model.beforeId);
    try {
      const data = await api(`view?${params.toString()}`, { signal: app.viewController.signal });
      if (version !== app.viewVersion || app.stopped) return;
      if (!data || !Array.isArray(data.items) || !data.summary) throw new Error('本地服务返回的快照明细不完整，请刷新状态后重试。');
      app.view = data;
      app.renderedContext = context;
      if (isNumber(data.offset)) model.offset = Math.max(0, data.offset);
      if (model.mode === 'tree' && typeof data.parent === 'string') model.parent = data.parent;
      clearMessage('view');
      renderSummary(data.summary);
      renderBreadcrumbs();
      renderRows(data.items, data.summary);
    } catch (error) {
      if (version !== app.viewVersion || error.name === 'AbortError') return;
      showMessage('view', 'error', `无法读取快照明细。${error.message}`);
      showResultState('error', '快照明细暂时无法读取', error.message, 'retry');
      text('stat-after-note', '读取失败，请重试');
      text('stat-before-note', '读取失败，请重试');
      text('stat-delta-note', '尚未取得有效统计');
      text('stat-volume-note', '尚未取得有效统计');
    } finally {
      if (version === app.viewVersion) {
        app.viewLoading = false;
        $('result-content').setAttribute('aria-busy', 'false');
        renderPagination();
        syncAvailability();
      }
    }
  }

  function numberCell(value, { delta = false, absent = false, partial = false } = {}) {
    const cell = element('td', `numeric${delta ? ' delta-cell' : ''}`);
    cell.append(element('span', '', absent ? '—' : bytes(value, delta)));
    if (!absent && !isNumber(value)) cell.classList.add('unknown-value');
    if (!absent && delta && isNumber(value)) {
      if (value > 0) cell.classList.add('positive');
      if (value < 0) cell.classList.add('negative');
    }
    if (!absent && isNumber(value)) cell.title = `${integerFormatter.format(value)} 字节${partial ? '；此目录合计可能不完整，仅供核实' : ''}`;
    if (!absent && partial && isNumber(value)) cell.append(element('small', 'partial-note', '仅已知部分'));
    return cell;
  }

  function rowAction(label, action, item, className = '') {
    const button = element('button', `row-action ${className}`, label);
    button.type = 'button';
    button.dataset.action = action;
    button.dataset.path = item.path;
    return button;
  }

  function buildResultRow(item, largestGrowth, { treeLevel = null } = {}) {
    const inTree = treeLevel !== null;
    const directory = item.kind === 'dir';
    const expanded = inTree && directory && app.tree.expanded.has(item.path);
    const row = element('tr');
    const pathCell = element('td');
    if (inTree) {
      row.classList.add('tree-row');
      pathCell.style.paddingLeft = `${17 + treeLevel * 16}px`;
    }
    const entry = element('div', 'entry');
    if (inTree) {
      const children = app.tree.children.get(item.path);
      const expandable = directory && (!children || children.total > 0 || app.tree.loading.has(item.path));
      if (expandable) {
        const toggle = element('button', `tree-toggle${expanded ? ' expanded' : ''}`);
        toggle.type = 'button';
        toggle.dataset.action = 'toggle';
        toggle.dataset.path = item.path;
        toggle.setAttribute('aria-expanded', String(expanded));
        toggle.setAttribute('aria-label', `${expanded ? '合并' : '展开'} ${item.name || item.path}`);
        toggle.title = expanded ? '合并下级目录' : '展开下级目录';
        entry.append(toggle);
      } else {
        entry.append(element('span', 'tree-toggle-placeholder'));
      }
    }
    const entryIcon = element('span', `entry-icon${directory ? ' dir' : ''}`);
    entryIcon.append(icon(directory ? 'dir' : item.kind === 'file' ? 'file' : item.kind === 'link' ? 'link' : 'unknown'));
    const copy = element('div', 'entry-copy');
    const name = element('button', 'entry-name', item.name || item.path || '扫描根目录');
    name.type = 'button';
    name.dataset.action = directory ? (inTree ? 'toggle' : 'browse') : 'open';
    name.dataset.path = item.path;
    name.title = `${item.path || '扫描根目录'}\n${directory ? (inTree ? '展开或合并下级目录' : '打开下级目录（不改变快照记录范围）') : '只在资源管理器定位，不执行文件'}`;
    name.disabled = typeof item.path !== 'string';
    if (inTree && directory) name.setAttribute('aria-expanded', String(expanded));
    copy.append(name);
    if (!inTree && item.path && item.path !== item.name) {
      const relativePath = element('span', 'entry-path', item.path || '扫描根目录');
      relativePath.title = item.path || '扫描根目录';
      copy.append(relativePath);
    }
    const notes = [];
    if (item.kind === 'link') notes.push('链接 · 未跟随');
    if (item.kind === 'excluded') notes.push('已排除 · 未扫描内容');
    if (item.kind === 'unknown') notes.push('类型未知');
    if (item.alias) notes.push('别名 / 重复引用，占用以扫描统计为准');
    if (notes.length) copy.append(element('span', 'entry-kind', notes.join(' · ')));
    if (item.warning) copy.append(element('span', 'entry-warning', item.warning));
    entry.append(entryIcon, copy);
    pathCell.append(entry);
    const partial = directory && item.status === 'unknown';
    const before = numberCell(item.before, { absent: !model.beforeId, partial });
    const after = numberCell(item.after, { partial });
    const delta = numberCell(item.delta, { delta: true, absent: !model.beforeId, partial });
    if (model.beforeId && isNumber(item.delta) && item.delta > 0 && largestGrowth > 0 && !partial) {
      const bar = element('div', 'delta-bar');
      bar.style.width = `${Math.max(3, Math.min(100, item.delta / largestGrowth * 100))}%`;
      bar.title = '相对当前列表最大正增长（不是扫描进度）';
      bar.setAttribute('aria-hidden', 'true');
      delta.append(bar);
    }
    const status = Object.hasOwn(ITEM_STATUS, item.status) ? item.status : 'unknown';
    const statusCell = element('td');
    statusCell.append(element('span', `status-badge ${status}`, ITEM_STATUS[status]));
    if (item.modified) statusCell.title = `修改时间：${dateLabel(item.modified)}`;
    const actionsCell = element('td');
    const actions = element('div', 'row-actions');
    if (directory && !inTree) {
      const browse = rowAction('打开下级', 'browse', item, 'browse');
      browse.disabled = typeof item.path !== 'string';
      actions.append(browse);
    }
    const open = rowAction('定位', 'open', item);
    open.title = item.status === 'deleted' ? '尝试定位已删除项的原路径；路径可能已不存在' : '在资源管理器定位，不执行文件';
    open.disabled = typeof item.path !== 'string';
    actions.append(open);
    actionsCell.append(actions);
    row.append(pathCell, before, after, delta, statusCell, actionsCell);
    return row;
  }

  function treeLargestGrowth(items) {
    let largest = 0;
    const visit = nodes => nodes.forEach(item => {
      if (isNumber(item.delta) && item.delta > largest) largest = item.delta;
      const children = app.tree.children.get(item.path);
      if (children) visit(children.items);
    });
    visit(items);
    return largest;
  }

  function appendTreeNotice(fragment, level, message, path = '', action = 'retry-tree') {
    const row = element('tr', 'tree-notice-row');
    const cell = element('td');
    cell.colSpan = 6;
    cell.style.paddingLeft = `${17 + level * 16}px`;
    if (path) {
      const button = element('button', 'tree-more', message);
      button.type = 'button';
      button.dataset.action = action;
      button.dataset.path = path;
      cell.append(button);
    } else {
      cell.append(element('span', '', message));
    }
    row.append(cell);
    fragment.append(row);
  }

  function appendTreeMore(fragment, level, item, state) {
    appendTreeNotice(fragment, level,
      `加载更多下级（已加载 ${state.items.length} / 共 ${state.total}）`, item.path, 'more');
  }

  function appendTreeNodes(fragment, nodes, level, largestGrowth) {
    nodes.forEach(item => {
      app.rowItems.set(item.path, item);
      fragment.append(buildResultRow(item, largestGrowth, { treeLevel: level }));
      if (item.kind !== 'dir' || !app.tree.expanded.has(item.path)) return;
      if (app.tree.loading.has(item.path)) {
        appendTreeNotice(fragment, level + 1, '正在加载下级目录…');
        return;
      }
      const error = app.tree.errors.get(item.path);
      if (error) {
        appendTreeNotice(fragment, level + 1, `下级读取失败：${error}`, item.path);
        return;
      }
      const state = app.tree.children.get(item.path);
      if (!state) return;
      if (!state.items.length) {
        appendTreeNotice(fragment, level + 1, '当前筛选下没有下级目录');
        return;
      }
      appendTreeNodes(fragment, state.items, level + 1, largestGrowth);
      if (state.loading) {
        appendTreeNotice(fragment, level + 1, '正在加载更多下级…');
      } else if (state.items.length < state.total) {
        if (state.error) appendTreeNotice(fragment, level + 1, `加载更多失败：${state.error}`, item.path, 'more');
        else appendTreeMore(fragment, level + 1, item, state);
      }
    });
  }

  function renderFlatRows(items) {
    const largestGrowth = Math.max(0, ...items.map(item => isNumber(item.delta) ? item.delta : 0));
    const fragment = document.createDocumentFragment();
    items.forEach(item => {
      app.rowItems.set(item.path, item);
      fragment.append(buildResultRow(item, largestGrowth));
    });
    $('results-body').append(fragment);
  }

  function renderTreeRows(items) {
    const fragment = document.createDocumentFragment();
    appendTreeNodes(fragment, items, 0, treeLargestGrowth(items));
    $('results-body').append(fragment);
  }

  async function loadTreeChildren(path, append = false) {
    if (!app.view || app.stopped) return;
    const version = app.viewVersion;
    const existing = app.tree.children.get(path);
    if (append) {
      if (!existing || existing.loading) return;
      existing.loading = true;
      delete existing.error;
    } else {
      app.tree.loading.add(path);
      app.tree.errors.delete(path);
    }
    renderRows(app.view.items, app.view.summary);
    try {
      const params = new URLSearchParams({
        after: model.afterId, mode: 'tree', parent: path, metric: model.metric, depth: '0',
        offset: String(append ? existing.items.length : 0), search: model.search, filter: model.filter,
        min_delta: String(model.beforeId ? model.minDelta : 0)
      });
      if (model.beforeId) params.set('before', model.beforeId);
      const data = await api(`view?${params.toString()}`);
      if (version !== app.viewVersion || app.stopped) return;
      if (!data || !Array.isArray(data.items) || !isNumber(data.total)) {
        throw new Error('本地服务返回的下级目录数据不完整，请刷新后重试。');
      }
      if (append) {
        existing.items.push(...data.items);
        existing.total = data.total;
        existing.loading = false;
      } else {
        app.tree.children.set(path, { items: data.items, total: data.total, loading: false });
      }
    } catch (error) {
      if (version !== app.viewVersion) return;
      const message = error.message || '读取失败';
      if (append) {
        existing.loading = false;
        existing.error = message;
      } else {
        app.tree.errors.set(path, message);
      }
    } finally {
      if (version === app.viewVersion) {
        app.tree.loading.delete(path);
        if (app.view) renderRows(app.view.items, app.view.summary);
      }
    }
  }

  function toggleTree(item) {
    if (!item || item.kind !== 'dir' || !app.view) return;
    if (app.tree.expanded.has(item.path)) {
      app.tree.expanded.delete(item.path);
      renderRows(app.view.items, app.view.summary);
      return;
    }
    app.tree.expanded.add(item.path);
    if (app.tree.children.has(item.path) || app.tree.loading.has(item.path)) {
      renderRows(app.view.items, app.view.summary);
    } else {
      void loadTreeChildren(item.path);
    }
  }

  function renderRows(items, summary) {
    $('results-body').replaceChildren();
    app.rowItems = new Map();
    if (!items.length) {
      const firstPage = model.offset === 0;
      let description = model.search ? '没有找到匹配此关键词的项目。试试更短的名称，或清除搜索。' : model.beforeId && model.filter === 'growth' ? '在当前层级和统计口径下没有已知的正增长。新增、删除、缩小或不确定项可在“全部项目”中查看。' : model.mode === 'tree' ? (model.beforeId ? '对比模式只显示目录；取消对比后可在目录树中查看文件。' : '当前目录没有符合条件的直接子项。被跳过的目录不代表为空，请留意数据质量提示。') : '当前筛选条件下没有项目，请切换显示范围或查看另一种统计口径。';
      if (!firstPage) description = '此页没有更多记录，可返回上一页或重置筛选。';
      showResultState('empty', model.search ? '没有匹配的项目' : '当前视图没有项目', description, 'clear');
      return;
    }
    $('result-state').hidden = true;
    $('table-container').hidden = false;
    if (model.mode === 'tree') renderTreeRows(items);
    else renderFlatRows(items);
  }

  function pageStats() {
    const total = app.view && isNumber(app.view.total) ? app.view.total : null;
    const pageCount = total === null ? 0 : Math.ceil(total / PAGE_SIZE);
    const page = pageCount ? Math.min(Math.floor(model.offset / PAGE_SIZE) + 1, pageCount) : 0;
    return { total, pageCount, page };
  }

  function goToPage(page) {
    const pages = pageStats();
    if (app.viewLoading || !app.view || !pages.pageCount) return;
    const target = Math.min(pages.pageCount, Math.max(1, page));
    const offset = (target - 1) * PAGE_SIZE;
    if (offset === model.offset) return;
    model.offset = offset;
    void loadView();
  }

  function renderPagination() {
    const items = app.view?.items || [];
    const pages = pageStats();
    text('page-number', pages.total === null ? '— / —' : `${String(pages.page).padStart(2, '0')} / ${String(pages.pageCount).padStart(2, '0')}`);
    if (!app.view || pages.total === null) {
      text('page-info', `每页最多 ${PAGE_SIZE} 项`);
      return;
    }
    const range = items.length ? `第 ${model.offset + 1}–${model.offset + items.length} 项` : '本页 0 项';
    text('page-info', `${model.mode === 'tree' ? '当前层共' : '共'} ${integerFormatter.format(pages.total)} 项 · ${range} · 每页最多 ${PAGE_SIZE} 项`);
  }

  function navigateTree(parent) {
    if (model.mode !== 'tree') model.listFilter = model.filter;
    model.mode = 'tree';
    model.parent = parent;
    model.offset = 0;
    model.filter = 'all';
    model.search = '';
    $('search-input').value = '';
    void loadView();
  }

  function changeMode(mode) {
    if (mode === model.mode) return;
    if (mode === 'tree') { navigateTree(''); return; }
    if (model.mode === 'tree') model.filter = model.listFilter;
    model.mode = mode;
    resetNavigation();
    void loadView();
  }

  async function openLocation(snapshot, path, button) {
    if (snapshot === undefined || snapshot === null || typeof path !== 'string') return;
    const key = `${snapshot}\u0000${path}`;
    if (opening.has(key)) return;
    opening.add(key);
    if (button) button.disabled = true;
    try {
      await api('open', { method: 'POST', body: { snapshot, path } });
      clearMessage('open-error');
      showMessage('open-result', 'info', '已请求在 Windows 资源管理器中定位。不会打开或执行文件；历史路径可能已经移动或删除。');
    } catch (error) {
      showMessage('open-error', 'error', `无法在资源管理器定位。${error.message}`);
    } finally {
      opening.delete(key);
      if (button?.isConnected) button.disabled = app.stopped;
      syncAvailability();
    }
  }

  async function startScan(event) {
    event.preventDefault();
    if (app.running || app.starting || app.stopped || !app.stateLoaded) return;
    const root = $('root-input').value.trim();
    const absolute = /^[a-zA-Z]:[\\/]/.test(root) || /^\\\\[^\\/]+[\\/][^\\/]+/.test(root);
    if (!absolute) {
      showMessage('scan-error', 'error', '请输入 Windows 绝对路径，例如 C:\\ 或 D:\\Projects；也可以从“选择磁盘”中填入。');
      $('root-input').focus();
      return;
    }
    const label = $('label-input').value.trim();
    const requestedDepth = Number($('scan-depth-select').value);
    const depth = Number.isInteger(requestedDepth) && requestedDepth > 0 ? requestedDepth : 0;
    app.starting = true;
    clearMessage('scan-error');
    clearMessage('scan-outcome');
    clearMessage('cancel');
    syncAvailability();
    try {
      const result = await api('scans', { method: 'POST', body: { root, label, depth } });
      app.awaitedJobId = idOf(result.id);
      app.running = true;
      app.cancelRequested = false;
      app.job = { id: result.id, status: 'scanning', phase: 'starting', depth: depth || null, files: null, dirs: null, bytes: null, current: root };
      renderScan();
      await refreshState(true);
    } catch (error) {
      showMessage('scan-error', 'error', `无法确认扫描已启动。${error.message}`);
      // Reconcile a lost POST response without starting a duplicate scan.
      if (!app.authFailed) await refreshState(true);
    } finally {
      app.starting = false;
      syncAvailability();
    }
  }

  async function cancelScan() {
    if (!app.running || app.cancelling || app.cancelRequested) return;
    app.cancelling = true;
    syncAvailability();
    try {
      await api('cancel', { method: 'POST', body: {} });
      app.cancelRequested = true;
      showMessage('cancel', 'info', '取消请求已发送，正在等待当前文件处理结束。停止之前请勿关闭本地服务。');
      await refreshState(true);
    } catch (error) {
      showMessage('cancel', 'error', `取消扫描未成功。${error.message}`);
    } finally {
      app.cancelling = false;
      syncAvailability();
    }
  }

  async function shutdown() {
    if (app.running || app.starting || app.closing) return;
    app.closing = true;
    syncAvailability();
    try {
      await api('shutdown', { method: 'POST', body: {} });
      app.stopped = true;
      app.running = false;
      window.clearTimeout(app.pollTimer);
      window.clearTimeout(app.searchTimer);
      invalidateView();
      token = '';
      try { window.sessionStorage.removeItem(TOKEN_KEY); } catch { /* Session storage may be disabled. */ }
      $('shutdown-dialog').close();
      setConnection('stopped', '本地服务已停止');
      text('shutdown-button', '已退出');
      clearMessage('state');
      clearMessage('view');
      showMessage('shutdown', 'success', '本地服务已安全停止。快照仍保存在本机，可以关闭此页面。', false);
      renderHistory();
      await loadView();
    } catch (error) {
      $('shutdown-dialog').close();
      showMessage('shutdown', 'error', `无法停止本地服务。${error.message}`);
      if (!app.authFailed) await refreshState(true);
    } finally {
      app.closing = false;
      syncAvailability();
    }
  }

  function queueSearch() {
    if (app.composing) return;
    model.search = $('search-input').value.trim();
    model.offset = 0;
    window.clearTimeout(app.searchTimer);
    invalidateView();
    app.viewLoading = true;
    app.view = null;
    app.renderedContext = null;
    $('result-content').setAttribute('aria-busy', 'true');
    showResultState('loading', '正在查找…', '按名称或相对路径查找本地记录。');
    syncAvailability();
    app.searchTimer = window.setTimeout(() => void loadView(), 300);
  }

  function registerEvents() {
    $('scan-form').addEventListener('submit', startScan);
    $('cancel-button').addEventListener('click', () => void cancelScan());
    $('refresh-button').addEventListener('click', async () => {
      await refreshState(true);
      if (model.afterId && !app.stopped) void loadView();
    });
    $('drive-select').addEventListener('change', () => {
      if ($('drive-select').value) {
        $('root-input').value = $('drive-select').value;
        app.rootEdited = true;
        renderDriveDetail();
      }
    });
    $('root-input').addEventListener('input', () => {
      app.rootEdited = true;
      const drive = app.drives.find(item => rootKey(item.path) === rootKey($('root-input').value.trim()));
      $('drive-select').value = drive ? String(drive.path) : '';
      renderDriveDetail();
    });
    $('after-select').addEventListener('change', () => {
      const selected = app.usable.find(snapshot => idOf(snapshot.id) === $('after-select').value);
      choosePair(selected);
      renderSelectors();
      renderHistory();
      void loadView();
    });
    $('before-select').addEventListener('change', () => {
      model.beforeId = $('before-select').value;
      resetNavigation();
      renderScope();
      void loadView();
    });
    $('latest-pair-button').addEventListener('click', () => {
      choosePair();
      renderSelectors();
      renderHistory();
      void loadView();
    });
    $('star-filter').addEventListener('click', () => {
      model.starOnly = !model.starOnly;
      renderHistory();
    });
    $('delete-dismiss').addEventListener('click', () => {
      app.pendingDelete = null;
      $('delete-dialog').close();
    });
    $('delete-confirm').addEventListener('click', () => void deleteSnapshot());
    $('snapshot-history').addEventListener('click', event => {
      const star = event.target.closest('[data-star-id]');
      if (star) { void toggleStar(star); return; }
      const remove = event.target.closest('[data-delete-id]');
      if (remove) { askDelete(remove); return; }
      const button = event.target.closest('[data-snapshot-id]');
      if (!button || button.disabled) return;
      const snapshot = app.usable.find(item => idOf(item.id) === button.dataset.snapshotId);
      if (!snapshot) return;
      choosePair(snapshot);
      renderSelectors();
      renderHistory();
      void loadView();
    });
    document.querySelectorAll('[data-mode]').forEach(button => button.addEventListener('click', () => changeMode(button.dataset.mode)));
    document.querySelector('.view-tabs').addEventListener('keydown', event => {
      const tabs = [...document.querySelectorAll('[data-mode]')];
      const current = tabs.indexOf(document.activeElement);
      if (current < 0 || !['ArrowRight', 'ArrowLeft', 'Home', 'End'].includes(event.key)) return;
      event.preventDefault();
      const next = event.key === 'Home' ? 0 : event.key === 'End' ? tabs.length - 1 : (current + (event.key === 'ArrowRight' ? 1 : -1) + tabs.length) % tabs.length;
      tabs[next].focus();
      changeMode(tabs[next].dataset.mode);
    });
    document.querySelectorAll('[data-metric]').forEach(button => button.addEventListener('click', () => {
      if (model.metric === button.dataset.metric) return;
      model.metric = button.dataset.metric;
      model.offset = 0;
      void loadView();
    }));
    $('depth-select').addEventListener('change', () => {
      model.depth = $('depth-select').value;
      model.offset = 0;
      void loadView();
    });
    $('filter-select').addEventListener('change', () => {
      model.filter = $('filter-select').value;
      if (model.mode !== 'tree') model.listFilter = model.filter;
      model.offset = 0;
      void loadView();
    });
    $('min-delta-input').addEventListener('input', () => {
      const mib = Number($('min-delta-input').value);
      model.minDelta = Number.isFinite(mib) && mib > 0
        ? Math.min(Math.round(mib * 1024 * 1024), Number.MAX_SAFE_INTEGER)
        : 0;
      model.offset = 0;
      window.clearTimeout(app.deltaTimer);
      app.deltaTimer = window.setTimeout(() => {
        if (!app.stopped && app.stateLoaded) void loadView();
      }, 300);
    });
    $('search-input').addEventListener('compositionstart', () => { app.composing = true; });
    $('search-input').addEventListener('compositionend', () => { app.composing = false; queueSearch(); });
    $('search-input').addEventListener('input', queueSearch);
    $('search-input').addEventListener('keydown', event => {
      if (event.key === 'Enter' && !event.isComposing && !app.composing) {
        event.preventDefault();
        model.search = $('search-input').value.trim();
        model.offset = 0;
        void loadView();
      }
    });
    $('breadcrumbs').addEventListener('click', event => {
      const button = event.target.closest('button[data-parent]');
      if (button) navigateTree(button.dataset.parent);
    });
    $('results-body').addEventListener('click', event => {
      const button = event.target.closest('button[data-action]');
      if (!button || button.disabled || app.viewLoading || !app.view || !app.renderedContext) return;
      const action = button.dataset.action;
      const path = button.dataset.path;
      if (action === 'more') {
        void loadTreeChildren(path, true);
        return;
      }
      if (action === 'retry-tree') {
        void loadTreeChildren(path);
        return;
      }
      const item = app.rowItems.get(path);
      if (!item || typeof item.path !== 'string') return;
      if (action === 'toggle') toggleTree(item);
      else if (action === 'browse' && item.kind === 'dir') navigateTree(item.path);
      else if (action === 'open') {
        const context = app.renderedContext;
        void openLocation(item.status === 'deleted' && context.before !== undefined ? context.before : context.after, item.path, button);
      }
    });
    $('open-root-button').addEventListener('click', event => {
      const after = afterSnapshot();
      if (after) void openLocation(after.id, '', event.currentTarget);
    });
    $('first-page').addEventListener('click', () => goToPage(1));
    $('previous-page').addEventListener('click', () => goToPage(pageStats().page - 1));
    $('next-page').addEventListener('click', () => goToPage(pageStats().page + 1));
    $('last-page').addEventListener('click', () => goToPage(pageStats().pageCount));
    $('result-state-button').addEventListener('click', () => {
      if (app.emptyAction === 'retry') void loadView();
      else if (app.emptyAction === 'clear') {
        model.search = '';
        model.filter = 'all';
        model.offset = 0;
        $('search-input').value = '';
        void loadView();
      } else if (app.emptyAction === 'scan') {
        $('scan-section').scrollIntoView({ behavior: 'auto', block: 'center' });
        $('root-input').focus();
      }
    });
    $('shutdown-button').addEventListener('click', () => {
      if (!app.running && !app.starting && !app.stopped) $('shutdown-dialog').showModal();
    });
    $('shutdown-dismiss').addEventListener('click', () => $('shutdown-dialog').close());
    $('shutdown-confirm').addEventListener('click', () => void shutdown());
    $('shutdown-dialog').addEventListener('cancel', event => { if (app.closing) event.preventDefault(); });
    window.addEventListener('pagehide', () => {
      window.clearTimeout(app.pollTimer);
      window.clearTimeout(app.searchTimer);
      invalidateView();
    });
    window.addEventListener('pageshow', async event => {
      if (!event.persisted || app.stopped) return;
      await refreshState(true);
      // The previous view request may have been aborted when entering bfcache.
      if (model.afterId) void loadView();
    });
  }

  initializeToken();
  registerEvents();
  syncAvailability();
  if (token) void refreshState();
})();
