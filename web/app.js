const apiToken = document.querySelector('meta[name="api-token"]').content;
const projectList = document.querySelector('#project-list');
const platformLabel = document.querySelector('#platform-label');
const manifestLabel = document.querySelector('#manifest-label');
const healthLabel = document.querySelector('#health-label');
const selectionSummary = document.querySelector('#selection-summary');
const selectAll = document.querySelector('#select-all');
const logOutput = document.querySelector('#log-output');
const addForm = document.querySelector('#add-project-form');
const formMessage = document.querySelector('#form-message');
const configToggle = document.querySelector('#config-toggle');
const configFields = document.querySelector('#config-fields');
const dependencyOptions = document.querySelector('#dependency-options');
const confirmDialog = document.querySelector('#confirm-dialog');
const toast = document.querySelector('#toast');

const commandLabels = {
  doctor: '环境检查',
  status: '查看状态',
  plan: '预览动作',
  apply: '应用配置',
  update: '更新源码',
  verify: '验证结果',
};

const statusLabels = {
  ok: '正常',
  attention: '需处理',
  missing: '未克隆',
  blocked: '已阻止',
};

const platformLabels = {
  'wsl-ubuntu': 'WSL Ubuntu',
  ubuntu: 'Ubuntu',
  macos: 'macOS',
};

let currentState = null;
let selectedProjects = new Set();
let pendingCommand = null;
let busy = false;

function showToast(message, kind = 'neutral') {
  toast.textContent = message;
  toast.dataset.kind = kind;
  toast.classList.add('visible');
  window.clearTimeout(showToast.timeout);
  showToast.timeout = window.setTimeout(() => toast.classList.remove('visible'), 3600);
}

function setBusy(value, command = null) {
  busy = value;
  document.querySelectorAll('.rail-action, #add-project-button').forEach((button) => {
    button.disabled = value;
  });
  document.querySelectorAll('.rail-action').forEach((button) => {
    button.classList.toggle('running', value && button.dataset.command === command);
  });
}

async function request(path, options = {}) {
  const headers = { ...(options.headers || {}) };
  if (options.method === 'POST') {
    headers['Content-Type'] = 'application/json';
    headers['X-AI-Build-Up-Token'] = apiToken;
  }
  const response = await fetch(path, { ...options, headers });
  const payload = await response.json();
  if (!response.ok) {
    throw new Error(payload.error || `请求失败：HTTP ${response.status}`);
  }
  return payload;
}

function renderDependencies(projects) {
  dependencyOptions.replaceChildren();
  if (!projects.length) {
    const empty = document.createElement('small');
    empty.textContent = '暂无可选依赖';
    dependencyOptions.append(empty);
    return;
  }
  projects.forEach((project) => {
    const label = document.createElement('label');
    const input = document.createElement('input');
    input.type = 'checkbox';
    input.name = 'dependency';
    input.value = project.name;
    label.append(input, document.createTextNode(` ${project.name}`));
    dependencyOptions.append(label);
  });
}

function statusSummary(projects) {
  const supported = projects.filter((project) => project.supported);
  const healthy = supported.filter((project) => project.status.kind === 'ok').length;
  if (!supported.length) return '当前平台没有项目';
  if (healthy === supported.length) return `${healthy} 个项目正常`;
  return `${healthy}/${supported.length} 正常`;
}

function updateSelectionSummary() {
  const supported = currentState?.projects.filter((project) => project.supported) || [];
  const count = [...selectedProjects].filter((name) => supported.some((project) => project.name === name)).length;
  selectionSummary.textContent = count ? `已选择 ${count} 个项目` : '尚未选择项目';
  selectAll.checked = supported.length > 0 && count === supported.length;
  selectAll.indeterminate = count > 0 && count < supported.length;
}

function makeTag(text, className = '') {
  const tag = document.createElement('span');
  tag.className = `project-tag ${className}`.trim();
  tag.textContent = text;
  return tag;
}

function renderProjects(projects) {
  projectList.replaceChildren();
  projects.forEach((project) => {
    const article = document.createElement('article');
    article.className = `project-card status-${project.status.kind}`;
    if (!project.supported) article.classList.add('unsupported');

    const selector = document.createElement('label');
    selector.className = 'project-selector';
    const checkbox = document.createElement('input');
    checkbox.type = 'checkbox';
    checkbox.value = project.name;
    checkbox.checked = selectedProjects.has(project.name);
    checkbox.disabled = !project.supported || busy;
    checkbox.setAttribute('aria-label', `选择 ${project.name}`);
    checkbox.addEventListener('change', () => {
      if (checkbox.checked) selectedProjects.add(project.name);
      else selectedProjects.delete(project.name);
      updateSelectionSummary();
    });
    const connector = document.createElement('span');
    connector.className = 'project-connector';
    connector.setAttribute('aria-hidden', 'true');
    selector.append(checkbox, connector);

    const identity = document.createElement('div');
    identity.className = 'project-identity';
    const title = document.createElement('h3');
    title.textContent = project.name;
    const path = document.createElement('p');
    path.textContent = project.path;
    path.title = project.absolutePath;
    identity.append(title, path);

    const tags = document.createElement('div');
    tags.className = 'project-tags';
    tags.append(makeTag(project.branch));
    if (project.hasApply) tags.append(makeTag('可应用', 'action-tag'));
    else tags.append(makeTag('仅源码'));
    if (!project.supported) tags.append(makeTag('当前平台不适用', 'muted-tag'));

    const state = document.createElement('div');
    state.className = 'project-state';
    const stateLabel = document.createElement('strong');
    stateLabel.textContent = statusLabels[project.status.kind] || project.status.kind;
    const detail = document.createElement('span');
    detail.textContent = project.status.detail;
    state.append(stateLabel, detail);

    article.append(selector, identity, tags, state);
    projectList.append(article);
  });
}

async function loadState({ preserveSelection = true } = {}) {
  const payload = await request('/api/state');
  currentState = payload.state;
  const supportedNames = currentState.projects.filter((project) => project.supported).map((project) => project.name);
  if (!preserveSelection || selectedProjects.size === 0) {
    selectedProjects = new Set(supportedNames);
  } else {
    selectedProjects = new Set([...selectedProjects].filter((name) => currentState.projects.some((project) => project.name === name)));
  }
  platformLabel.textContent = platformLabels[currentState.platform] || currentState.platform;
  manifestLabel.textContent = currentState.manifestPath;
  manifestLabel.title = currentState.manifestPath;
  healthLabel.textContent = statusSummary(currentState.projects);
  renderProjects(currentState.projects);
  renderDependencies(currentState.projects);
  updateSelectionSummary();
}

function selectedNames() {
  return [...selectedProjects].filter((name) => currentState.projects.some((project) => project.name === name && project.supported));
}

function appendLog(command, output, exitCode) {
  const timestamp = new Intl.DateTimeFormat('zh-CN', { hour: '2-digit', minute: '2-digit', second: '2-digit' }).format(new Date());
  const heading = `[${timestamp}] ${commandLabels[command]} · exit ${exitCode}`;
  logOutput.textContent = `${heading}\n${output.trim() || '(没有输出)'}\n\n${logOutput.textContent}`;
}

async function executeCommand(command) {
  const projects = selectedNames();
  if (!projects.length) {
    showToast('请先选择至少一个适用于当前平台的项目。', 'warning');
    return;
  }
  setBusy(true, command);
  logOutput.textContent = `正在执行 ${commandLabels[command]}…\n\n${logOutput.textContent}`;
  try {
    const result = await request('/api/run', {
      method: 'POST',
      body: JSON.stringify({ command, projects }),
    });
    appendLog(command, result.output, result.exitCode);
    showToast(result.ok ? `${commandLabels[command]}已完成。` : `${commandLabels[command]}完成，但有项目需要处理。`, result.ok ? 'success' : 'warning');
    await loadState();
  } catch (error) {
    appendLog(command, error.message, 'request-error');
    showToast(error.message, 'error');
  } finally {
    setBusy(false);
    renderProjects(currentState.projects);
  }
}

function requestCommand(command) {
  if (busy) return;
  if (!['apply', 'update'].includes(command)) {
    executeCommand(command);
    return;
  }
  const projects = selectedNames();
  if (!projects.length) {
    showToast('请先选择至少一个项目。', 'warning');
    return;
  }
  pendingCommand = command;
  document.querySelector('#confirm-title').textContent = `确认${commandLabels[command]}`;
  document.querySelector('#confirm-copy').textContent = command === 'update'
    ? '将访问远程仓库，并且只对干净、未分叉的项目执行快进。遇到本地改动会停止。'
    : '将克隆缺失仓库，并执行子项目声明的安装动作。已有仓库不会被自动更新。';
  const projectContainer = document.querySelector('#confirm-projects');
  projectContainer.replaceChildren(...projects.map((name) => makeTag(name)));
  confirmDialog.showModal();
}

document.querySelectorAll('.rail-action').forEach((button) => {
  button.addEventListener('click', () => requestCommand(button.dataset.command));
});

document.querySelector('#confirm-run').addEventListener('click', (event) => {
  event.preventDefault();
  const command = pendingCommand;
  pendingCommand = null;
  confirmDialog.close();
  if (command) executeCommand(command);
});

selectAll.addEventListener('change', () => {
  currentState.projects.filter((project) => project.supported).forEach((project) => {
    if (selectAll.checked) selectedProjects.add(project.name);
    else selectedProjects.delete(project.name);
  });
  renderProjects(currentState.projects);
  updateSelectionSummary();
});

document.querySelector('#clear-log').addEventListener('click', () => {
  logOutput.textContent = '显示已清空。新的操作结果会出现在这里。';
});

configToggle.addEventListener('change', () => {
  configFields.hidden = !configToggle.checked;
});

function deriveRepositoryFields() {
  const value = document.querySelector('#repo-url').value.trim();
  const match = value.match(/github\.com[/:]([^/]+)\/([^/#?]+?)(?:\.git)?\/?$/i);
  if (!match) return;
  const repository = match[2].replace(/\.git$/i, '');
  const nameField = document.querySelector('#repo-name');
  const pathField = document.querySelector('#repo-path');
  const identifier = repository.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '');
  if (!nameField.value) nameField.value = identifier;
  if (!pathField.value) pathField.value = `repos/${repository}`;
}

document.querySelector('#repo-url').addEventListener('change', deriveRepositoryFields);
document.querySelector('#repo-url').addEventListener('blur', deriveRepositoryFields);

addForm.addEventListener('submit', async (event) => {
  event.preventDefault();
  if (busy) return;
  const platforms = [...addForm.querySelectorAll('input[name="platform"]:checked')].map((input) => input.value);
  const dependsOn = [...addForm.querySelectorAll('input[name="dependency"]:checked')].map((input) => input.value);
  const payload = {
    url: document.querySelector('#repo-url').value,
    name: document.querySelector('#repo-name').value,
    path: document.querySelector('#repo-path').value,
    branch: document.querySelector('#repo-branch').value,
    platforms,
    profiles: ['core'],
    dependsOn,
    checkCommand: configToggle.checked ? document.querySelector('#check-command').value : '',
    applyCommand: configToggle.checked ? document.querySelector('#apply-command').value : '',
  };
  setBusy(true);
  formMessage.textContent = '正在检查并保存清单…';
  formMessage.dataset.kind = 'neutral';
  try {
    const result = await request('/api/projects', { method: 'POST', body: JSON.stringify(payload) });
    formMessage.textContent = result.message;
    formMessage.dataset.kind = 'success';
    showToast(result.message, 'success');
    addForm.reset();
    document.querySelector('#repo-branch').value = 'main';
    configFields.hidden = true;
    selectedProjects.add(result.project.name);
    await loadState();
  } catch (error) {
    formMessage.textContent = error.message;
    formMessage.dataset.kind = 'error';
    showToast(error.message, 'error');
  } finally {
    setBusy(false);
    renderProjects(currentState.projects);
  }
});

loadState({ preserveSelection: false }).catch((error) => {
  projectList.replaceChildren();
  const errorCard = document.createElement('div');
  errorCard.className = 'error-card';
  errorCard.textContent = `无法读取项目：${error.message}`;
  projectList.append(errorCard);
  healthLabel.textContent = '读取失败';
});
