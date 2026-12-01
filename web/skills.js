const apiToken = document.querySelector('meta[name="api-token"]')?.content || '';
const elements = {
  list: document.querySelector('#skill-list'),
  detail: document.querySelector('#skill-detail'),
  search: document.querySelector('#skill-search'),
  kind: document.querySelector('#kind-filter'),
  status: document.querySelector('#status-filter'),
  clear: document.querySelector('#clear-filters'),
  total: document.querySelector('#total-count'),
  actionable: document.querySelector('#actionable-count'),
  attention: document.querySelector('#attention-count'),
  attentionFilter: document.querySelector('#attention-filter'),
  scheduleSummary: document.querySelector('#schedule-summary'),
  scheduleDetail: document.querySelector('#schedule-detail'),
  visible: document.querySelector('#visible-count'),
  context: document.querySelector('#catalogue-context'),
  message: document.querySelector('#page-message'),
  refresh: document.querySelector('#refresh-state'),
  scheduleForm: document.querySelector('#schedule-form'),
  scheduleEnabled: document.querySelector('#schedule-enabled'),
  scheduleTime: document.querySelector('#schedule-time'),
  scheduleCount: document.querySelector('#scheduled-count'),
  scheduleNote: document.querySelector('#schedule-selection-note'),
  scheduleLoaded: document.querySelector('#schedule-loaded'),
  scheduleError: document.querySelector('#schedule-error'),
  saveSchedule: document.querySelector('#save-schedule'),
  history: document.querySelector('#history-list'),
  historyCount: document.querySelector('#history-count'),
  toast: document.querySelector('#toast'),
};

const kindLabels = {
  package: '安装包',
  git: 'Git 技能',
  research: '研究仓库',
  project: '项目技能',
  local: '本地文件',
  plugin: '宿主插件',
};
const statusLabels = {
  ready: '已就绪',
  drift: '存在漂移',
  broken: '损坏',
  missing: '缺失',
  conflict: '冲突',
  unmanaged: '未纳管',
  managed: '随所属方维护',
};
const actionLabels = { update: '更新此技能', check: '检查远端' };
const attentionStatuses = new Set(['drift', 'broken', 'missing', 'conflict', 'unmanaged']);
const historyStatusLabels = {
  success: '成功',
  ok: '成功',
  failed: '失败',
  error: '失败',
  enroll: '已纳管',
};
let currentState = { items: [], schedule: {}, history: [], warnings: [] };
let selectedId = null;
let scheduledIds = new Set();
let busyIds = new Set();
let loading = false;
let visibleLimit = 10;
let stateUnavailable = false;

function showToast(message, kind = 'neutral') {
  elements.toast.textContent = message;
  elements.toast.dataset.kind = kind;
  elements.toast.classList.add('visible');
  window.clearTimeout(showToast.timer);
  showToast.timer = window.setTimeout(() => elements.toast.classList.remove('visible'), 4600);
}

function showMessage(message, kind = 'neutral') {
  if (!message) {
    elements.message.hidden = true;
    return;
  }
  elements.message.textContent = message;
  elements.message.dataset.kind = kind;
  elements.message.hidden = false;
}

function makeElement(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

async function request(path, options = {}) {
  const headers = { ...(options.headers || {}) };
  if (options.method === 'POST') {
    headers['Content-Type'] = 'application/json';
    headers['X-AI-Build-Up-Token'] = apiToken;
  }
  let response;
  try {
    response = await fetch(path, { ...options, headers });
  } catch (error) {
    throw new Error('无法连接本机服务。请确认 AI Build Up 服务仍在运行后重试。');
  }
  let payload = {};
  try {
    payload = await response.json();
  } catch (error) {
    throw new Error(`服务返回了无法识别的响应（HTTP ${response.status}）。`);
  }
  if (!response.ok || payload.ok === false)
    throw new Error(payload.message || payload.error || `请求失败：HTTP ${response.status}`);
  return payload;
}

function filteredItems() {
  const query = elements.search.value.trim().toLocaleLowerCase();
  return currentState.items
    .filter((item) => {
      const sourceText = [item.name, item.source, item.sourceKey, item.path, ...(item.aliases || [])]
        .filter(Boolean)
        .join(' ')
        .toLocaleLowerCase();
      return (
        (!query || sourceText.includes(query)) &&
        (!elements.kind.value || item.kind === elements.kind.value) &&
        (!elements.status.value ||
          (elements.status.value === 'attention'
            ? attentionStatuses.has(item.status)
            : item.status === elements.status.value))
      );
    })
    .sort((left, right) => {
      const actionOrder = Number(Boolean(right.action)) - Number(Boolean(left.action));
      if (actionOrder) return actionOrder;
      const attentionOrder =
        Number(attentionStatuses.has(right.status)) - Number(attentionStatuses.has(left.status));
      if (attentionOrder) return attentionOrder;
      return String(left.name || left.id).localeCompare(String(right.name || right.id), 'zh-CN');
    });
}

function updateFilterControl() {
  const active = Boolean(elements.search.value || elements.kind.value || elements.status.value);
  elements.clear.hidden = !active;
}

function syncSelection(items, { preferFirst = false } = {}) {
  if (!items.length) {
    selectedId = null;
    return;
  }
  let selectedIndex = items.findIndex((item) => item.id === selectedId);
  if (selectedIndex === -1) {
    selectedId = items[0].id;
    selectedIndex = 0;
  }
  if (selectedIndex >= visibleLimit) {
    if (preferFirst) {
      selectedId = items[0].id;
      selectedIndex = 0;
    } else visibleLimit = Math.ceil((selectedIndex + 1) / 10) * 10;
  }
}

function returnToSelectedRow() {
  const row = elements.list.querySelector('.skill-select[aria-pressed="true"]');
  if (!row) return;
  row.focus({ preventScroll: true });
  row.scrollIntoView({ block: 'center', behavior: 'smooth' });
}

function focusDetailOnMobile() {
  if (!window.matchMedia('(max-width: 960px)').matches) return;
  window.requestAnimationFrame(() => {
    const title = elements.detail.querySelector('#detail-title');
    if (!title) return;
    title.focus({ preventScroll: true });
    elements.detail.scrollIntoView({ block: 'start', behavior: 'smooth' });
  });
}

function activateSkill(item, { focusDetail = false } = {}) {
  selectedId = item.id;
  renderList();
  renderDetail();
  if (focusDetail) focusDetailOnMobile();
}

function applyFilters() {
  visibleLimit = 10;
  syncSelection(filteredItems(), { preferFirst: true });
  renderOverview();
  renderList();
  renderDetail();
}

function renderOverview() {
  const items = currentState.items;
  const actionable = items.filter((item) => item.action).length;
  const attention = items.filter((item) => attentionStatuses.has(item.status)).length;
  const schedule = currentState.schedule || {};
  elements.total.textContent = String(items.length);
  elements.actionable.textContent = String(actionable);
  elements.attention.textContent = String(attention);
  elements.scheduleSummary.textContent = schedule.enabled ? `每天 ${schedule.time || '—'}` : '未启用';
  elements.scheduleDetail.textContent = schedule.enabled
    ? `${(schedule.ids || []).length} 项已登记`
    : '仅在你保存后启用';
  if (stateUnavailable) {
    elements.scheduleSummary.textContent = '状态未读取';
    elements.scheduleDetail.textContent = '请恢复本机服务后重试';
  }
  elements.attentionFilter.setAttribute('aria-pressed', String(elements.status.value === 'attention'));
  elements.context.textContent = items.length
    ? `当前列出 ${items.length} 项；结果以本次读取为准。`
    : '当前未发现可展示的本机 Skill。';
}

function statusNode(item) {
  const node = makeElement(
    'span',
    `status-label status-${item.status}`,
    statusLabels[item.status] || item.status || '未知',
  );
  return node;
}

function renderList() {
  const items = filteredItems();
  syncSelection(items);
  const shownItems = items.slice(0, visibleLimit);
  elements.list.replaceChildren();
  elements.visible.textContent =
    items.length > shownItems.length
      ? `${shownItems.length} / ${items.length} 项`
      : `${items.length} 项`;
  updateFilterControl();
  if (!items.length) {
    const empty = makeElement('div', 'empty-list');
    const text = makeElement(
      'p',
      '',
      currentState.items.length ? '没有符合当前筛选条件的技能。' : '尚未发现可展示的技能。',
    );
    empty.append(text);
    elements.list.append(empty);
    return;
  }
  shownItems.forEach((item) => {
    const row = makeElement('article', 'skill-row');
    row.dataset.id = item.id;
    row.dataset.selected = String(item.id === selectedId);
    const identity = makeElement('div', 'skill-identity');
    const titleLine = makeElement('div', 'skill-name-line');
    titleLine.append(
      makeElement('span', 'skill-name', item.name || item.id),
      makeElement('span', 'kind-mark', kindLabels[item.kind] || item.kind || '其他'),
    );
    const source = makeElement('p', 'skill-source', item.source || item.sourceKey || '未记录来源');
    source.title = item.source || item.sourceKey || '';
    identity.append(titleLine, source);
    const state = makeElement('div', 'skill-state');
    state.append(statusNode(item), makeElement('span', 'state-reason', item.reason || '未提供状态说明'));
    const select = makeElement('button', 'skill-select');
    select.type = 'button';
    select.setAttribute('aria-pressed', String(item.id === selectedId));
    select.setAttribute('aria-label', `查看 ${item.name || item.id} 的详情`);
    select.append(identity, state);
    select.addEventListener('click', () => activateSkill(item, { focusDetail: true }));
    const plan = makeElement('label', 'row-plan');
    const checkbox = document.createElement('input');
    checkbox.type = 'checkbox';
    checkbox.checked = scheduledIds.has(item.id);
    checkbox.disabled = !item.schedulable;
    checkbox.setAttribute('aria-label', `${item.name || item.id} 加入自动维护`);
    checkbox.addEventListener('change', () => {
      if (checkbox.checked) scheduledIds.add(item.id);
      else scheduledIds.delete(item.id);
      renderScheduleDraft();
    });
    plan.append(checkbox, document.createTextNode(item.schedulable ? '自动维护' : '不可计划'));
    row.append(select, plan);
    elements.list.append(row);
  });
  if (items.length > shownItems.length) {
    const more = makeElement('div', 'load-more');
    const button = makeElement(
      'button',
      'quiet-button',
      `显示更多（还有 ${items.length - shownItems.length} 项）`,
    );
    button.type = 'button';
    button.addEventListener('click', () => {
      visibleLimit += 10;
      renderList();
    });
    more.append(button);
    elements.list.append(more);
  }
}

function detailFact(label, value, className = '') {
  const wrapper = document.createElement('div');
  const term = makeElement('dt', '', label);
  const description = makeElement('dd', className, value || '—');
  wrapper.append(term, description);
  return wrapper;
}

function renderDetail() {
  const item = currentState.items.find((candidate) => candidate.id === selectedId);
  elements.detail.replaceChildren();
  if (!item) {
    const empty = makeElement('div', 'detail-empty');
    const title = makeElement('h2', '', '选择一个技能');
    title.id = 'detail-title';
    title.tabIndex = -1;
    empty.append(
      makeElement('p', 'eyebrow', '技能详情'),
      title,
      makeElement('p', '', '查看来源、实际路径和可执行的维护操作。'),
    );
    elements.detail.append(empty);
    return;
  }
  const header = makeElement('header', 'detail-header');
  const title = makeElement('h2', '', item.name || item.id);
  title.id = 'detail-title';
  title.tabIndex = -1;
  header.append(makeElement('p', 'eyebrow', kindLabels[item.kind] || item.kind || '技能'), title);
  const state = makeElement('div', 'detail-status');
  state.append(statusNode(item));
  header.append(state);
  const returnButton = makeElement('button', 'quiet-button detail-return', '返回所选技能');
  returnButton.type = 'button';
  returnButton.addEventListener('click', returnToSelectedRow);
  header.append(returnButton);
  const reason = makeElement('section', 'detail-section');
  reason.append(
    makeElement('h3', '', '当前状态'),
    makeElement('p', 'detail-reason', item.reason || '服务未提供更多说明。'),
  );
  const factsSection = makeElement('section', 'detail-section');
  factsSection.append(makeElement('h3', '', '来源与范围'));
  const facts = makeElement('dl', 'detail-facts');
  facts.append(
    detailFact('来源', item.source || item.sourceKey),
    detailFact('真实路径', item.path, 'path-value'),
  );
  if (item.revision) facts.append(detailFact('版本 / 提交', item.revision, 'path-value'));
  factsSection.append(facts);
  const aliasesSection = makeElement('section', 'detail-section');
  aliasesSection.append(makeElement('h3', '', '可见别名'));
  if (item.aliases?.length) {
    const aliases = makeElement('ul', 'alias-list');
    item.aliases.forEach((alias) => aliases.append(makeElement('li', '', alias)));
    aliasesSection.append(aliases);
  } else aliasesSection.append(makeElement('p', 'detail-no-action', '未记录其他别名。'));
  const action = makeElement('section', 'detail-section detail-action');
  action.append(makeElement('h3', '', '维护操作'));
  if (item.kind === 'package' && item.enrolled && item.action === 'update') {
    action.append(
      makeElement(
        'p',
        'enroll-note',
        '如需以当前本机内容替换已记录的基线，可重新确认；这会替换旧基线，并在下一次成功的手动维护前取消自动维护资格。',
      ),
    );
    const reconfirm = makeElement(
      'button',
      'quiet-button',
      busyIds.has(item.id) ? '正在确认…' : '重新确认基线',
    );
    reconfirm.type = 'button';
    reconfirm.disabled = busyIds.has(item.id);
    reconfirm.addEventListener('click', () => runAction('/api/skills/enroll', item));
    action.append(reconfirm);
  }
  if (item.kind === 'package' && !item.enrolled && item.action === 'update') {
    action.append(
      makeElement(
        'p',
        'enroll-note',
        '首次纳管会记录当前内容作为本机基线；之后的包更新可能替换该基线覆盖的内容。',
      ),
    );
    const enroll = makeElement(
      'button',
      'primary-button',
      busyIds.has(item.id) ? '正在纳管…' : '纳入管理',
    );
    enroll.type = 'button';
    enroll.disabled = busyIds.has(item.id);
    enroll.addEventListener('click', () => runAction('/api/skills/enroll', item, enroll));
    action.append(enroll);
  } else if (item.action) {
    action.append(
      makeElement(
        'p',
        '',
        item.action === 'check'
          ? '仅检查远端状态，不改写研究仓库或 Git 引用。'
          : '服务会在执行前重新核验此对象的实际位置和来源。',
      ),
    );
    const run = makeElement(
      'button',
      'primary-button',
      busyIds.has(item.id) ? '正在执行…' : actionLabels[item.action] || '执行维护',
    );
    run.type = 'button';
    run.disabled = busyIds.has(item.id);
    run.addEventListener('click', () => runAction('/api/skills/run', item, run));
    action.append(run);
  } else if (!(item.kind === 'package' && item.enrolled && item.action === 'update'))
    action.append(
      makeElement(
        'p',
        'detail-no-action',
        '这个对象由其所属项目或宿主管理，当前没有可从此处执行的操作。',
      ),
    );
  elements.detail.append(header, reason, factsSection, aliasesSection, action);
}

function renderScheduleDraft() {
  const supported = currentState.items.filter((item) => item.schedulable);
  for (const id of [...scheduledIds])
    if (!supported.some((item) => item.id === id)) scheduledIds.delete(id);
  elements.scheduleCount.textContent = String(scheduledIds.size);
  elements.scheduleNote.textContent = supported.length
    ? `共 ${supported.length} 项支持自动维护`
    : '当前没有支持自动维护的对象';
  const schedule = currentState.schedule || {};
  let planStatus = '未登记';
  if (stateUnavailable) planStatus = '计划状态未读取';
  else if (schedule.supported === false) planStatus = '当前系统不支持';
  else if (schedule.loaded) planStatus = '系统已加载';
  else if (schedule.enabled) planStatus = '系统未加载，请重新保存';
  elements.scheduleLoaded.textContent = planStatus;
  elements.scheduleLoaded.dataset.ready = String(
    schedule.loaded !== false && schedule.supported !== false,
  );
  elements.saveSchedule.disabled = loading || stateUnavailable || schedule.supported === false;
}

function renderHistory() {
  const history = Array.isArray(currentState.history) ? currentState.history : [];
  elements.history.replaceChildren();
  elements.historyCount.textContent = `${history.length} 条`;
  if (!history.length) {
    elements.history.append(
      makeElement('p', 'history-empty', '暂无运行记录。手动执行或计划运行后会在这里显示结果。'),
    );
    return;
  }
  history
    .slice()
    .sort((left, right) => new Date(right.when || 0) - new Date(left.when || 0))
    .slice(0, 8)
    .forEach((entry) => {
      const line = makeElement('article', 'history-entry');
      const copy = document.createElement('div');
      copy.append(
        makeElement('h3', '', entry.name || entry.id || '未命名技能'),
        makeElement('p', '', entry.message || '未提供运行说明'),
      );
      const meta = makeElement('div', 'history-meta');
      const label = makeElement(
        'span',
        'history-status',
        historyStatusLabels[entry.status] || entry.status || '未知',
      );
      label.dataset.status = entry.status || '';
      meta.append(
        label,
        makeElement('span', '', entry.trigger === 'scheduled' ? '自动计划' : '手动执行'),
        makeElement('span', '', formatWhen(entry.when)),
      );
      line.append(copy, meta);
      elements.history.append(line);
    });
}

function formatWhen(value) {
  if (!value) return '时间未记录';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  return new Intl.DateTimeFormat('zh-CN', {
    month: 'numeric',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  }).format(date);
}

function render() {
  renderOverview();
  renderList();
  renderDetail();
  renderScheduleDraft();
  renderHistory();
}

async function loadState({ announce = false, preserveSchedule = false } = {}) {
  loading = true;
  elements.refresh.disabled = true;
  elements.refresh.textContent = '正在盘点…';
  const draft = preserveSchedule
    ? {
        ids: new Set(scheduledIds),
        enabled: elements.scheduleEnabled.checked,
        time: elements.scheduleTime.value,
      }
    : null;
  try {
    const payload = await request('/api/skills');
    const host = { macos: 'macOS', ubuntu: 'Ubuntu', 'wsl-ubuntu': 'WSL Ubuntu' }[payload.platform];
    document.querySelector('#skill-host').textContent = host ? `本机 · ${host}` : '仅本机';
    stateUnavailable = false;
    currentState = {
      items: Array.isArray(payload.items) ? payload.items : [],
      schedule: payload.schedule || {},
      history: payload.history || [],
      warnings: payload.warnings || [],
    };
    if (!currentState.items.some((item) => item.id === selectedId))
      selectedId =
        currentState.items.find((item) => item.action)?.id || currentState.items[0]?.id || null;
    scheduledIds = new Set(
      (draft ? [...draft.ids] : currentState.schedule.ids || []).filter((id) =>
        currentState.items.some((item) => item.id === id && item.schedulable),
      ),
    );
    elements.scheduleEnabled.checked = draft ? draft.enabled : Boolean(currentState.schedule.enabled);
    elements.scheduleTime.value = draft?.time || currentState.schedule.time || '10:00';
    elements.scheduleError.hidden = true;
    syncSelection(filteredItems(), { preferFirst: true });
    render();
    const warnings = currentState.warnings.filter(Boolean);
    showMessage(warnings.length ? warnings.join('；') : '', warnings.length ? 'warning' : 'neutral');
    if (announce) showToast('已重新读取 Skill 清单。');
  } catch (error) {
    stateUnavailable = true;
    currentState = { items: [], schedule: {}, history: [], warnings: [] };
    selectedId = null;
    scheduledIds = new Set();
    elements.scheduleEnabled.checked = false;
    elements.scheduleTime.value = '10:00';
    render();
    showMessage(error.message, 'error');
    elements.list.replaceChildren(
      makeElement('div', 'empty-list', '无法读取 Skill 状态。请检查本机服务后重试。'),
    );
  } finally {
    loading = false;
    elements.refresh.disabled = false;
    elements.refresh.textContent = '刷新盘点';
    renderScheduleDraft();
  }
}

async function runAction(path, item) {
  let failureMessage = '';
  busyIds.add(item.id);
  renderDetail();
  renderList();
  try {
    const payload = await request(path, { method: 'POST', body: JSON.stringify({ id: item.id }) });
    showToast(payload.message || `${item.name || item.id} 已完成操作。`);
  } catch (error) {
    failureMessage = `${item.name || item.id}：${error.message}`;
    showMessage(failureMessage, 'error');
    showToast(error.message, 'error');
  } finally {
    busyIds.delete(item.id);
    await loadState({ preserveSchedule: true });
    if (failureMessage) showMessage(failureMessage, 'error');
    renderDetail();
    renderList();
  }
}

async function saveSchedule(event) {
  event.preventDefault();
  elements.scheduleError.hidden = true;
  const time = elements.scheduleTime.value;
  if (!/^\d{2}:\d{2}$/.test(time)) {
    elements.scheduleError.textContent = '请选择有效的每日执行时间。';
    elements.scheduleError.hidden = false;
    return;
  }
  elements.saveSchedule.disabled = true;
  elements.saveSchedule.textContent = '正在保存…';
  try {
    const payload = await request('/api/skills/schedule', {
      method: 'POST',
      body: JSON.stringify({ enabled: elements.scheduleEnabled.checked, time, ids: [...scheduledIds] }),
    });
    showToast(payload.message || '自动维护设置已保存。');
    await loadState();
  } catch (error) {
    elements.scheduleError.textContent = error.message;
    elements.scheduleError.hidden = false;
    showToast(error.message, 'error');
  } finally {
    elements.saveSchedule.textContent = '保存自动维护';
    renderScheduleDraft();
  }
}

function bindEvents() {
  [elements.search, elements.kind, elements.status].forEach((field) =>
    field.addEventListener('input', () => {
      applyFilters();
    }),
  );
  elements.clear.addEventListener('click', () => {
    elements.search.value = '';
    elements.kind.value = '';
    elements.status.value = '';
    applyFilters();
    elements.search.focus();
  });
  elements.attentionFilter.addEventListener('click', () => {
    const isAttentionView = elements.status.value === 'attention';
    elements.search.value = '';
    elements.kind.value = '';
    elements.status.value = isAttentionView ? '' : 'attention';
    applyFilters();
    elements.status.focus();
  });
  document.querySelector('#filter-form').addEventListener('submit', (event) => event.preventDefault());
  elements.refresh.addEventListener('click', () =>
    loadState({ announce: true, preserveSchedule: true }),
  );
  elements.scheduleForm.addEventListener('submit', saveSchedule);
}

bindEvents();
loadState();
