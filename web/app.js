const apiToken = document.querySelector('meta[name="api-token"]').content;
const workspaceRepository = document.querySelector('#workspace-repository');
const projectList = document.querySelector('#project-list');
const platformLabel = document.querySelector('#platform-label');
const manifestLabel = document.querySelector('#manifest-label');
const healthLabel = document.querySelector('#health-label');
const selectionSummary = document.querySelector('#selection-summary');
const selectAll = document.querySelector('#select-all');
const projectCount = document.querySelector('#project-count');
const logOutput = document.querySelector('#log-output');
const operationLog = document.querySelector('#operation-log');
const addForm = document.querySelector('#add-project-form');
const formMessage = document.querySelector('#form-message');
const configToggle = document.querySelector('#config-toggle');
const configFields = document.querySelector('#config-fields');
const dependencyOptions = document.querySelector('#dependency-options');
const addProjectDialog = document.querySelector('#add-project-dialog');
const confirmDialog = document.querySelector('#confirm-dialog');
const repositoryDialog = document.querySelector('#repository-dialog');
const repositoryChangeList = document.querySelector('#repository-change-list');
const repositoryDiffOutput = document.querySelector('#repository-diff-output');
const repositoryActionMessage = document.querySelector('#repository-action-message');
const toast = document.querySelector('#toast');

const commandLabels = {
  'check-all': '全面检查',
  doctor: '环境检查',
  status: '查看状态',
  plan: '预览动作',
  apply: '应用配置',
  refresh: '刷新远端状态',
  update: '更新源码',
  verify: '验证结果',
  publish: '提交并推送',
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
let openProjectName = null;
let pendingConfirmation = null;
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
  document.querySelectorAll('.rail-action, #open-add-project, #add-project-button, .repository-action').forEach((button) => {
    button.disabled = value;
  });
  document.querySelector('#repository-commit-message').disabled = value;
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

function statusSummary(workspace, projects) {
  const supported = projects.filter((project) => project.supported);
  const repositories = [workspace, ...supported];
  const healthy = repositories.filter((repository) => repository.status.kind === 'ok').length;
  if (healthy === repositories.length) return `${healthy} 个仓库正常`;
  return `${healthy}/${repositories.length} 正常`;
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

function renderWorkspace(workspace) {
  workspaceRepository.replaceChildren();

  const article = document.createElement('article');
  article.className = `project-card workspace-card status-${workspace.status.kind}`;

  const marker = document.createElement('span');
  marker.className = 'workspace-root-marker';
  marker.textContent = 'A';
  marker.setAttribute('aria-hidden', 'true');

  const identity = document.createElement('div');
  identity.className = 'project-identity';
  const title = document.createElement('h3');
  title.textContent = workspace.name;
  const path = document.createElement('p');
  path.textContent = '总控仓库 · 当前工作区';
  path.title = workspace.absolutePath;
  identity.append(title, path);

  const repository = workspace.repository;
  const tags = document.createElement('div');
  tags.className = 'project-tags';
  tags.append(makeTag(repository.branch || 'detached HEAD'));
  tags.append(makeTag('主仓库', 'action-tag'));
  if (repository.dirty) {
    tags.append(makeTag(`${repository.changeCount}${repository.changesTruncated ? '+' : ''} 个变更`, 'warning-tag'));
  }
  if (repository.ahead > 0) tags.append(makeTag(`↑ ${repository.ahead} 待推送`, 'warning-tag'));
  if (repository.behind > 0) tags.append(makeTag(`↓ ${repository.behind} 待拉取`, 'warning-tag'));

  const state = document.createElement('div');
  state.className = 'project-state';
  const stateLabel = document.createElement('strong');
  stateLabel.textContent = statusLabels[workspace.status.kind] || workspace.status.kind;
  const detail = document.createElement('span');
  detail.textContent = workspace.status.detail;
  const commit = document.createElement('small');
  commit.className = 'workspace-commit';
  if (workspace.lastCommit) {
    commit.textContent = `${workspace.lastCommit.shortHash} · ${workspace.lastCommit.subject}`;
    commit.title = `最近提交：${workspace.lastCommit.date}`;
  } else {
    commit.textContent = '暂无提交';
  }
  state.append(stateLabel, detail, commit);

  article.append(marker, identity, tags, state);
  workspaceRepository.append(article);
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
    if (project.repository.dirty) {
      tags.append(makeTag(`${project.repository.changeCount}${project.repository.changesTruncated ? '+' : ''} 个变更`, 'warning-tag'));
    }
    if (project.repository.ahead > 0) tags.append(makeTag(`↑ ${project.repository.ahead} 待推送`, 'warning-tag'));
    if (project.repository.behind > 0) tags.append(makeTag(`↓ ${project.repository.behind} 待拉取`, 'warning-tag'));
    if (!project.supported) tags.append(makeTag('当前平台不适用', 'muted-tag'));

    const state = document.createElement('div');
    state.className = 'project-state';
    const stateLabel = document.createElement('strong');
    stateLabel.textContent = statusLabels[project.status.kind] || project.status.kind;
    const detail = document.createElement('span');
    detail.textContent = project.status.detail;
    const inspectButton = document.createElement('button');
    inspectButton.type = 'button';
    inspectButton.className = 'inspect-button';
    inspectButton.textContent = '查看与同步';
    inspectButton.disabled = busy;
    inspectButton.addEventListener('click', () => openRepositoryInspector(project.name));
    state.append(stateLabel, detail, inspectButton);

    article.append(selector, identity, tags, state);
    projectList.append(article);
  });
}

function repositoryGuidance(project) {
  const repository = project.repository;
  if (!repository.available) return '仓库尚未克隆，或路径与远端不符合清单。先运行“应用配置”或检查路径。';
  if (!repository.branchMatches) return `当前位于 ${repository.branch || 'detached HEAD'}，清单要求 ${project.branch}。工具不会自动切换分支。`;
  if (repository.changesTruncated) return '变更文件超过 200 个，清单无法完整展示。Web 界面不会发布，请先整理变更。';
  if (repository.relation === 'unknown') return '尚未读取远端分支。先刷新远端状态，再决定拉取或推送。';
  if (repository.relation === 'diverged') return '本地和远端已经分叉。工具不会自动 rebase 或强推，请先在终端人工整合。';
  if (repository.behind > 0 && repository.dirty) return '远端有新提交，同时本地有未提交修改。请先人工整合，当前不会提交或覆盖任何内容。';
  if (repository.behind > 0) return `远端领先 ${repository.behind} 个提交，可以执行安全快进。`;
  if (repository.dirty) return '本地有未提交变更。检查文件和 diff，填写提交说明后可提交并安全推送。';
  if (repository.ahead > 0) return `本地已有 ${repository.ahead} 个提交尚未推送，可以直接发布。`;
  return '本地工作树干净，并且与缓存的远端分支一致。可刷新确认远端没有新提交。';
}

function changeDescription(change) {
  if (change.code === '??') return '未跟踪';
  if (change.staged && change.unstaged) return '已暂存 + 未暂存';
  if (change.staged) return '已暂存';
  return '未暂存';
}

function renderRepositoryInspector(project, { preserveMessage = false } = {}) {
  const repository = project.repository;
  document.querySelector('#repository-dialog-title').textContent = project.name;
  document.querySelector('#repository-dialog-path').textContent = project.absolutePath;
  document.querySelector('#repository-branch').textContent = repository.branch || `预期 ${project.branch}`;
  document.querySelector('#repository-worktree').textContent = repository.dirty
    ? `${repository.changeCount}${repository.changesTruncated ? '+' : ''} 个变更`
    : '干净';
  document.querySelector('#repository-ahead').textContent = repository.ahead === null ? '待刷新' : `${repository.ahead} 个提交`;
  document.querySelector('#repository-behind').textContent = repository.behind === null ? '待刷新' : `${repository.behind} 个提交`;
  document.querySelector('#repository-sync-guidance').textContent = repositoryGuidance(project);

  repositoryChangeList.replaceChildren();
  if (!repository.available) {
    const item = document.createElement('li');
    item.className = 'change-empty';
    item.textContent = '当前没有可读取的 Git 工作树。';
    repositoryChangeList.append(item);
  } else if (!repository.changes.length) {
    const item = document.createElement('li');
    item.className = 'change-empty';
    item.textContent = '没有未提交变更。';
    repositoryChangeList.append(item);
  } else {
    repository.changes.forEach((change) => {
      const item = document.createElement('li');
      const code = document.createElement('code');
      code.textContent = change.code;
      const path = document.createElement('span');
      path.textContent = change.path;
      const stage = document.createElement('small');
      stage.textContent = changeDescription(change);
      item.append(code, path, stage);
      repositoryChangeList.append(item);
    });
  }

  repositoryDiffOutput.hidden = true;
  repositoryDiffOutput.textContent = '';
  repositoryActionMessage.textContent = '';
  repositoryActionMessage.dataset.kind = 'neutral';

  const refreshButton = document.querySelector('#repository-refresh-button');
  const pullButton = document.querySelector('#repository-pull-button');
  const publishButton = document.querySelector('#repository-publish-button');
  const messageField = document.querySelector('#repository-commit-message');
  const messageContainer = messageField.closest('.publish-message-field');
  refreshButton.disabled = busy || !repository.available || !repository.branchMatches || !project.supported;
  pullButton.disabled = busy
    || !project.supported
    || !repository.available
    || !repository.branchMatches
    || repository.dirty
    || repository.ahead !== 0
    || !(repository.behind > 0);

  messageContainer.hidden = !repository.dirty;
  if (!preserveMessage) messageField.value = '';
  if (repository.dirty) {
    publishButton.textContent = '提交并推送全部变更';
  } else if (repository.ahead > 0) {
    publishButton.textContent = `推送 ${repository.ahead} 个本地提交`;
  } else {
    publishButton.textContent = '已与远端同步';
  }
  publishButton.disabled = busy
    || !project.supported
    || !repository.available
    || !repository.branchMatches
    || repository.relation === 'unknown'
    || repository.relation === 'diverged'
    || repository.behind > 0
    || repository.changesTruncated
    || (!repository.dirty && !(repository.ahead > 0));
  document.querySelector('#repository-diff-button').disabled = busy || !repository.dirty;
}

function openRepositoryInspector(projectName) {
  const project = currentState.projects.find((item) => item.name === projectName);
  if (!project) return;
  openProjectName = projectName;
  renderRepositoryInspector(project);
  repositoryDialog.showModal();
}

function refreshOpenRepositoryInspector(options = {}) {
  if (!repositoryDialog.open || !openProjectName) return;
  const project = currentState.projects.find((item) => item.name === openProjectName);
  if (project) renderRepositoryInspector(project, options);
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
  healthLabel.textContent = statusSummary(currentState.workspace, currentState.projects);
  projectCount.textContent = `1 主仓库 · ${currentState.projects.length} 个子项目`;
  renderWorkspace(currentState.workspace);
  renderProjects(currentState.projects);
  renderDependencies(currentState.projects);
  updateSelectionSummary();
}

function selectedNames() {
  return [...selectedProjects].filter((name) => currentState.projects.some((project) => project.name === name && project.supported));
}

function appendLog(command, output, exitCode) {
  operationLog.open = true;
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
  operationLog.open = true;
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
    refreshOpenRepositoryInspector({ preserveMessage: true });
  }
}

async function executeFullCheck() {
  operationLog.open = true;
  setBusy(true, 'check-all');
  logOutput.textContent = `正在执行${commandLabels['check-all']}…\n\n${logOutput.textContent}`;
  try {
    const result = await request('/api/check-all', {
      method: 'POST',
      body: JSON.stringify({}),
    });
    appendLog('check-all', result.output, result.exitCode);
    showToast(result.ok ? '全部检查通过。' : '检查完成，有仓库或配置需要处理。', result.ok ? 'success' : 'warning');
    await loadState();
  } catch (error) {
    appendLog('check-all', error.message, 'request-error');
    showToast(error.message, 'error');
  } finally {
    setBusy(false);
    if (currentState) {
      renderWorkspace(currentState.workspace);
      renderProjects(currentState.projects);
      refreshOpenRepositoryInspector({ preserveMessage: true });
    }
  }
}

function requestCommand(command) {
  if (busy) return;
  if (command === 'check-all') {
    executeFullCheck();
    return;
  }
  if (!['apply', 'update'].includes(command)) {
    executeCommand(command);
    return;
  }
  const projects = selectedNames();
  if (!projects.length) {
    showToast('请先选择至少一个项目。', 'warning');
    return;
  }
  const copy = command === 'update'
    ? '将访问远程仓库，并且只对干净、未分叉的项目执行快进。遇到本地改动会停止。'
    : '将克隆缺失仓库，并执行子项目声明的安装动作。已有仓库不会被自动更新。';
  showConfirmation(`确认${commandLabels[command]}`, copy, projects, () => executeCommand(command));
}

function showConfirmation(title, copy, projects, action) {
  pendingConfirmation = action;
  document.querySelector('#confirm-title').textContent = title;
  document.querySelector('#confirm-copy').textContent = copy;
  const projectContainer = document.querySelector('#confirm-projects');
  projectContainer.replaceChildren(...projects.map((name) => makeTag(name)));
  confirmDialog.showModal();
}

document.querySelectorAll('.rail-action').forEach((button) => {
  button.addEventListener('click', () => requestCommand(button.dataset.command));
});

document.querySelector('#confirm-run').addEventListener('click', (event) => {
  event.preventDefault();
  const action = pendingConfirmation;
  pendingConfirmation = null;
  confirmDialog.close();
  if (action) action();
});

async function executeRepositoryCommand(command) {
  const projectName = openProjectName;
  if (!projectName || busy) return;
  let outcome = '';
  let outcomeKind = 'neutral';
  setBusy(true, command);
  repositoryActionMessage.textContent = `正在${commandLabels[command]}…`;
  try {
    const result = await request('/api/run', {
      method: 'POST',
      body: JSON.stringify({ command, projects: [projectName] }),
    });
    appendLog(command, result.output, result.exitCode);
    outcome = result.ok ? `${commandLabels[command]}已完成。` : `${commandLabels[command]}停止，请阅读操作记录。`;
    outcomeKind = result.ok ? 'success' : 'error';
    showToast(outcome, result.ok ? 'success' : 'warning');
    await loadState();
  } catch (error) {
    appendLog(command, error.message, 'request-error');
    outcome = error.message;
    outcomeKind = 'error';
    showToast(error.message, 'error');
  } finally {
    setBusy(false);
    renderProjects(currentState.projects);
    refreshOpenRepositoryInspector({ preserveMessage: true });
    repositoryActionMessage.textContent = outcome;
    repositoryActionMessage.dataset.kind = outcomeKind;
  }
}

async function loadRepositoryDiff() {
  if (!openProjectName || busy) return;
  const button = document.querySelector('#repository-diff-button');
  button.disabled = true;
  button.textContent = '正在读取…';
  try {
    const result = await request('/api/diff', {
      method: 'POST',
      body: JSON.stringify({ project: openProjectName }),
    });
    repositoryDiffOutput.textContent = result.diff;
    repositoryDiffOutput.hidden = false;
    repositoryDiffOutput.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
  } catch (error) {
    repositoryActionMessage.textContent = error.message;
    repositoryActionMessage.dataset.kind = 'error';
  } finally {
    button.textContent = '查看原始 diff';
    const project = currentState.projects.find((item) => item.name === openProjectName);
    button.disabled = !project?.repository.dirty;
  }
}

async function publishOpenRepository() {
  const projectName = openProjectName;
  if (!projectName || busy) return;
  const message = document.querySelector('#repository-commit-message').value.trim();
  let outcome = '';
  let outcomeKind = 'neutral';
  setBusy(true, 'publish');
  repositoryActionMessage.textContent = '正在刷新远端、提交并推送…';
  try {
    const result = await request('/api/publish', {
      method: 'POST',
      body: JSON.stringify({ project: projectName, message }),
    });
    appendLog('publish', result.output, result.exitCode);
    outcome = result.ok ? '提交与推送已完成。' : '发布停止，本地内容已保留；请阅读操作记录。';
    outcomeKind = result.ok ? 'success' : 'error';
    showToast(outcome, result.ok ? 'success' : 'warning');
    await loadState();
  } catch (error) {
    appendLog('publish', error.message, 'request-error');
    outcome = error.message;
    outcomeKind = 'error';
    showToast(error.message, 'error');
  } finally {
    setBusy(false);
    renderProjects(currentState.projects);
    refreshOpenRepositoryInspector({ preserveMessage: true });
    repositoryActionMessage.textContent = outcome;
    repositoryActionMessage.dataset.kind = outcomeKind;
  }
}

document.querySelector('#repository-dialog-close').addEventListener('click', () => repositoryDialog.close());
repositoryDialog.addEventListener('close', () => {
  openProjectName = null;
});
document.querySelector('#repository-diff-button').addEventListener('click', loadRepositoryDiff);
document.querySelector('#repository-refresh-button').addEventListener('click', () => executeRepositoryCommand('refresh'));
document.querySelector('#repository-pull-button').addEventListener('click', () => {
  if (!openProjectName) return;
  showConfirmation(
    '确认安全拉取',
    '将再次刷新远端，并且只在工作树干净、本地没有独有提交时执行快进。不会 stash、reset 或覆盖本地内容。',
    [openProjectName],
    () => executeRepositoryCommand('update'),
  );
});
document.querySelector('#repository-publish-button').addEventListener('click', () => {
  if (!openProjectName) return;
  const project = currentState.projects.find((item) => item.name === openProjectName);
  const messageField = document.querySelector('#repository-commit-message');
  if (project.repository.dirty && !messageField.value.trim()) {
    repositoryActionMessage.textContent = '先填写提交说明。';
    repositoryActionMessage.dataset.kind = 'error';
    messageField.focus();
    return;
  }
  const copy = project.repository.dirty
    ? `将提交上方列出的全部 ${project.repository.changeCount} 个变更，然后执行普通 push。未跟踪文件也会包含；远端领先或分叉时会在提交前停止。`
    : `将把本地领先的 ${project.repository.ahead} 个提交普通推送到 origin/${project.branch}。远端有新提交时 push 会安全失败，绝不强推。`;
  showConfirmation(
    '确认提交并推送',
    copy,
    [openProjectName],
    publishOpenRepository,
  );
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

document.querySelector('#open-add-project').addEventListener('click', () => {
  formMessage.textContent = '';
  formMessage.dataset.kind = 'neutral';
  addProjectDialog.showModal();
  document.querySelector('#repo-url').focus();
});

document.querySelector('#add-project-close').addEventListener('click', () => addProjectDialog.close());
document.querySelector('#add-project-cancel').addEventListener('click', () => addProjectDialog.close());
addProjectDialog.addEventListener('close', () => {
  addForm.reset();
  document.querySelector('#repo-branch').value = 'main';
  configFields.hidden = true;
  document.querySelector('.advanced-fields').open = false;
  formMessage.textContent = '';
  formMessage.dataset.kind = 'neutral';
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
  deriveRepositoryFields();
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
    selectedProjects.add(result.project.name);
    await loadState();
    addProjectDialog.close();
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
  workspaceRepository.replaceChildren();
  projectList.replaceChildren();
  const errorCard = document.createElement('div');
  errorCard.className = 'error-card';
  errorCard.textContent = `无法读取项目：${error.message}`;
  const workspaceErrorCard = errorCard.cloneNode(true);
  workspaceErrorCard.textContent = `无法读取主仓库：${error.message}`;
  workspaceRepository.append(workspaceErrorCard);
  projectList.append(errorCard);
  projectCount.textContent = '读取失败';
  healthLabel.textContent = '读取失败';
});
