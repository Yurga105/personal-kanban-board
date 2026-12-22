"use strict";

const state = {
  board: null,
  filters: { project: "all", type: "", tag: "", search: "" },
  currentStory: null,
  dragData: null,
  suppressClick: false,
  logTimer: null,
  searchTimer: null,
  projectNames: new Map(),
};

const els = {};
const $ = (id) => document.getElementById(id);

function cacheElements() {
  [
    "quickAddForm", "quickProject", "quickTitle", "projectFilter", "typeFilter",
    "tagFilter", "searchFilter", "statusBar", "errorPanel", "board", "storyModal",
    "modalProject", "modalHeading", "editorTab", "logTab", "storyForm", "fieldTitle",
    "fieldType", "fieldPriority", "fieldAssignee", "fieldEstimate", "fieldTags",
    "fieldBranch", "fieldBlockedBy", "systemInfo", "fieldBody", "moveColumn",
    "moveButton", "copyPromptButton", "runAgentButton", "refreshLogButton",
    "logMeta", "logOutput", "toast",
  ].forEach((id) => { els[id] = $(id); });
}

function escapeHTML(value) {
  return String(value ?? "").replace(/[&<>"']/g, (char) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[char]));
}

function formatDate(value) {
  if (!value) return "—";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString("ru-RU", { dateStyle: "short", timeStyle: "short" });
}

async function api(path, options = {}) {
  const response = await fetch(path, {
    ...options,
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(data?.error?.message || `HTTP ${response.status}`);
    error.status = response.status;
    error.code = data?.error?.code;
    error.details = data?.error?.details;
    throw error;
  }
  return data;
}

let toastTimer;
function toast(message, kind = "success") {
  clearTimeout(toastTimer);
  els.toast.textContent = message;
  els.toast.className = `toast visible ${kind}`;
  toastTimer = setTimeout(() => els.toast.classList.remove("visible"), 4200);
}

function setStatus(text) { els.statusBar.textContent = text; }

function buildBoardUrl() {
  const params = new URLSearchParams();
  params.set("project", state.filters.project || "all");
  if (state.filters.type) params.set("type", state.filters.type);
  if (state.filters.tag) params.set("tag", state.filters.tag);
  if (state.filters.search) params.set("search", state.filters.search);
  return `/api/board?${params.toString()}`;
}

async function loadBoard(silent = false) {
  if (!silent) setStatus("Загрузка доски…");
  try {
    state.board = await api(buildBoardUrl());
    renderProjectSelectors();
    renderErrors();
    renderBoard();
    const cards = state.board.columns.reduce((sum, column) => sum + column.visible_count, 0);
    const projects = state.board.projects.filter((project) => project.available).length;
    setStatus(`Показано карточек: ${cards} · доступно проектов: ${projects} · обновлено ${formatDate(new Date().toISOString())}`);
  } catch (error) {
    setStatus("Не удалось загрузить доску");
    renderFatalError(error);
  }
}

function renderProjectSelectors() {
  const projects = state.board?.projects || [];
  const available = projects.filter((project) => project.available);
  state.projectNames = new Map(projects.map((project) => [project.id, project.name]));

  const previous = els.projectFilter.value || state.filters.project;
  els.projectFilter.innerHTML = '<option value="all">Все проекты</option>' + projects.map((project) => (
    `<option value="${escapeHTML(project.id)}" ${project.available ? "" : "disabled"}>${escapeHTML(project.name)}${project.available ? "" : " (недоступен)"}</option>`
  )).join("");
  els.projectFilter.value = [...els.projectFilter.options].some((option) => option.value === previous) ? previous : "all";
  state.filters.project = els.projectFilter.value;

  const previousQuick = els.quickProject.value;
  els.quickProject.innerHTML = available.length
    ? available.map((project) => `<option value="${escapeHTML(project.id)}">${escapeHTML(project.name)}</option>`).join("")
    : '<option value="">Нет доступных проектов</option>';
  if ([...els.quickProject.options].some((option) => option.value === previousQuick)) {
    els.quickProject.value = previousQuick;
  }
  els.quickProject.disabled = !available.length;
  els.quickTitle.disabled = !available.length;
}

function renderErrors() {
  const errors = state.board?.errors || [];
  els.errorPanel.hidden = !errors.length;
  els.errorPanel.innerHTML = errors.map((error) => (
    `<div><strong>${escapeHTML(error.project || "Конфигурация")}:</strong> ${escapeHTML(error.message)}${error.file ? ` · ${escapeHTML(error.file)}` : ""}</div>`
  )).join("");
}

function renderFatalError(error) {
  els.board.innerHTML = `<div class="board-loading error-text">${escapeHTML(error.message)}</div>`;
  toast(error.message, "error");
}

function renderBoard() {
  if (!state.board) return;
  els.board.innerHTML = "";
  state.board.columns.forEach((column) => {
    const element = document.createElement("section");
    element.className = `kanban-column${column.over_limit ? " over-limit" : ""}`;
    element.dataset.column = column.id;
    element.innerHTML = `
      <header class="column-header">
        <div>
          <h2 class="column-title">${escapeHTML(column.title)}</h2>
          <div class="wip">WIP: <span class="wip-limit">${column.wip_count}</span><span>/ ${column.wip_limit ?? "∞"}</span></div>
        </div>
        ${column.over_limit ? '<div class="wip-warning">Лимит<br>превышен</div>' : ""}
      </header>
      <div class="column-cards"></div>`;
    const cardsElement = element.querySelector(".column-cards");
    if (!column.cards.length) {
      cardsElement.innerHTML = '<div class="empty-column">Перетащите карточку сюда</div>';
    } else {
      column.cards.forEach((card) => cardsElement.appendChild(renderCard(card)));
    }
    bindColumnDnD(element);
    els.board.appendChild(element);
  });
}

function renderCard(card) {
  const element = document.createElement("article");
  element.className = `story-card${card.is_stale || card.age_days > 14 ? " stale" : ""}`;
  element.draggable = true;
  element.dataset.project = card.project;
  element.dataset.story = card.id;
  element.tabIndex = 0;
  const showProject = state.filters.project === "all";
  const progress = card.criteria_progress || { done: 0, total: 0 };
  element.innerHTML = `
    <div class="card-top">
      <span class="story-id">${escapeHTML(card.id)}</span>
      ${showProject ? `<span class="project-badge" title="${escapeHTML(state.projectNames.get(card.project) || card.project)}">${escapeHTML(card.project)}</span>` : ""}
      <span class="badge type-${escapeHTML(card.type)}">${escapeHTML(card.type)}</span>
      <span class="badge priority-${escapeHTML(card.priority)}">${escapeHTML(card.priority)}</span>
      <span class="badge size">${escapeHTML(card.estimate_size)}</span>
    </div>
    <h3 class="story-title">${escapeHTML(card.title)}</h3>
    <div class="card-meta">
      <span class="progress-pill" title="Критерии приёмки">✓ ${progress.done}/${progress.total}</span>
      ${card.blocked_by?.length ? `<span class="blocked" title="Зависит от: ${escapeHTML(card.blocked_by.join(", "))}">⛔ ${card.blocked_by.length}</span>` : ""}
      <span class="agent agent-${escapeHTML(card.agent_status)}" title="Статус агента">● ${escapeHTML(card.agent_status)}</span>
      ${card.metrics?.lead_time_days != null ? `<span>Lead: ${card.metrics.lead_time_days} дн.</span>` : ""}
      ${card.is_stale || card.age_days > 14 ? `<span class="stale-mark" title="Не обновлялась больше 14 дней">◷ ${Math.floor(card.age_days)} дн. без движения</span>` : ""}
    </div>
    ${card.tags?.length ? `<div class="tags">${card.tags.map((tag) => `<span class="tag">${escapeHTML(tag)}</span>`).join("")}</div>` : ""}`;

  element.addEventListener("click", () => {
    if (!state.suppressClick) openStory(card.project, card.id);
  });
  element.addEventListener("keydown", (event) => {
    if ((event.key === "Enter" || event.key === " ") && !state.suppressClick) {
      event.preventDefault();
      openStory(card.project, card.id);
    }
  });
  element.addEventListener("dragstart", (event) => {
    state.dragData = { project: card.project, story: card.id, source: card.column };
    event.dataTransfer.effectAllowed = "move";
    event.dataTransfer.setData("text/plain", JSON.stringify(state.dragData));
    element.classList.add("dragging");
  });
  element.addEventListener("dragend", () => {
    element.classList.remove("dragging");
    state.dragData = null;
    state.suppressClick = true;
    setTimeout(() => { state.suppressClick = false; }, 80);
  });
  return element;
}

function bindColumnDnD(columnElement) {
  columnElement.addEventListener("dragover", (event) => {
    if (!state.dragData) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = "move";
    columnElement.classList.add("drag-over");
  });
  columnElement.addEventListener("dragleave", () => columnElement.classList.remove("drag-over"));
  columnElement.addEventListener("drop", (event) => {
    event.preventDefault();
    columnElement.classList.remove("drag-over");
    let data = state.dragData;
    try {
      data = data || JSON.parse(event.dataTransfer.getData("text/plain"));
    } catch {
      data = null;
    }
    if (!data) return;
    const target = columnElement.dataset.column;
    if (data.source !== target) moveStory(data.project, data.story, target, false);
  });
}

async function moveStory(project, storyId, targetColumn, confirmed) {
  try {
    const result = await api(`/api/stories/${encodeURIComponent(project)}/${encodeURIComponent(storyId)}/move`, {
      method: "PATCH",
      body: JSON.stringify({ column: targetColumn, confirm_wip: confirmed }),
    });
    if (result.agent_run?.status === "error") {
      toast(result.agent_run.message, "error");
    } else {
      toast(`${storyId}: карточка перемещена`);
    }
    await loadBoard(true);
    if (state.currentStory?.frontmatter?.id === storyId && state.currentStory?.frontmatter?.project === project) {
      fillStoryForm(result.story);
    }
  } catch (error) {
    if (error.status === 409 && error.code === "wip_limit_confirmation" && !confirmed) {
      const current = error.details?.current_count ?? "?";
      const limit = error.details?.limit ?? "?";
      if (window.confirm(`Колонка уже имеет WIP ${current}/${limit}. Перенести карточку с превышением лимита?`)) {
        return moveStory(project, storyId, targetColumn, true);
      }
      return;
    }
    if (error.status === 422 && error.details?.violations) {
      toast(error.details.violations.join("\n"), "error");
    } else {
      toast(error.message, "error");
    }
  }
}

async function openStory(project, storyId) {
  try {
    const data = await api(`/api/stories/${encodeURIComponent(project)}/${encodeURIComponent(storyId)}`);
    fillStoryForm(data.story);
    els.storyModal.hidden = false;
    switchTab("editor");
  } catch (error) {
    toast(error.message, "error");
  }
}

function fillStoryForm(story) {
  state.currentStory = story;
  const frontmatter = story.frontmatter;
  els.modalProject.textContent = `${frontmatter.project} · ${frontmatter.id}`;
  els.modalHeading.textContent = frontmatter.title;
  els.fieldTitle.value = frontmatter.title;
  els.fieldType.value = frontmatter.type;
  els.fieldPriority.value = frontmatter.priority;
  els.fieldAssignee.value = frontmatter.assignee;
  els.fieldEstimate.value = frontmatter.estimate_size;
  els.fieldTags.value = (frontmatter.tags || []).join(", ");
  els.fieldBranch.value = frontmatter.branch || "";
  els.fieldBlockedBy.value = (frontmatter.blocked_by || []).join(", ");
  els.fieldBody.value = story.body;
  els.moveColumn.value = frontmatter.column;
  els.runAgentButton.disabled = frontmatter.column !== "implement" || frontmatter.agent_status === "running";
  els.runAgentButton.title = frontmatter.column === "implement"
    ? "Запустить локальную agent_command"
    : "Перенесите карточку в implement, чтобы запустить агента";

  const lead = story.metrics?.lead_time_days;
  const cycle = story.metrics?.cycle_time_days;
  const activeCycle = story.metrics?.active_cycle_days;
  els.systemInfo.innerHTML = `
    <div>ID / колонка<strong>${escapeHTML(frontmatter.id)} / ${escapeHTML(frontmatter.column)}</strong></div>
    <div>Создана / обновлена<strong>${escapeHTML(formatDate(frontmatter.created_at))}<br>${escapeHTML(formatDate(frontmatter.updated_at))}</strong></div>
    <div>Started / completed<strong>${escapeHTML(formatDate(frontmatter.started_at))}<br>${escapeHTML(formatDate(frontmatter.completed_at))}</strong></div>
    <div>Lead Time<strong>${lead != null ? `${lead} дн.` : "—"}</strong></div>
    <div>Cycle Time<strong>${cycle != null ? `${cycle} дн.` : (activeCycle != null ? `${activeCycle} дн. (идёт)` : "—")}</strong></div>
    <div>Статус агента<strong>${escapeHTML(frontmatter.agent_status)}</strong></div>`;
}

function splitList(value) {
  return value.split(",").map((item) => item.trim()).filter(Boolean);
}

async function saveStory() {
  if (!state.currentStory) return;
  const story = state.currentStory;
  const project = story.frontmatter.project;
  const storyId = story.frontmatter.id;
  els.storyForm.querySelectorAll("button, input, select, textarea").forEach((element) => { element.disabled = true; });
  try {
    const data = await api(`/api/stories/${encodeURIComponent(project)}/${encodeURIComponent(storyId)}`, {
      method: "PUT",
      body: JSON.stringify({
        fields: {
          title: els.fieldTitle.value,
          type: els.fieldType.value,
          priority: els.fieldPriority.value,
          assignee: els.fieldAssignee.value,
          estimate_size: els.fieldEstimate.value,
          tags: splitList(els.fieldTags.value),
          branch: els.fieldBranch.value,
          blocked_by: splitList(els.fieldBlockedBy.value),
        },
        body: els.fieldBody.value,
      }),
    });
    fillStoryForm(data.story);
    toast(`${storyId}: изменения сохранены`);
    await loadBoard(true);
  } catch (error) {
    toast(error.message, "error");
  } finally {
    els.storyForm.querySelectorAll("button, input, select, textarea").forEach((element) => { element.disabled = false; });
    fillRuntimeControlState();
  }
}

function fillRuntimeControlState() {
  if (!state.currentStory) return;
  els.runAgentButton.disabled = state.currentStory.frontmatter.column !== "implement"
    || state.currentStory.frontmatter.agent_status === "running";
}

function buildAgentPrompt(story) {
  const frontmatter = story.frontmatter;
  return [
    `Реализуй User Story ${frontmatter.id} из проекта ${frontmatter.project}.`,
    `Заголовок: ${frontmatter.title}`,
    `Тип: ${frontmatter.type}; приоритет: ${frontmatter.priority}; размер: ${frontmatter.estimate_size}.`,
    frontmatter.branch ? `Работай в ветке: ${frontmatter.branch}.` : "Ветка не указана — выбери безопасное имя ветки.",
    "",
    "Полное описание карточки:",
    story.body,
    "",
    "Инструкции для агента:",
    "1. Внеси минимальные изменения, необходимые для выполнения критериев приёмки.",
    "2. Соблюдай архитектуру и стили существующего проекта.",
    "3. Проверь результат доступными локальными командами и тестами.",
    "4. Не отправляй изменения во внешние сервисы и не выполняй деструктивных операций.",
    "5. В отчёте кратко перечисли изменённые файлы, проверки и оставшиеся риски.",
  ].join("\n");
}

async function copyAgentPrompt() {
  if (!state.currentStory) return;
  const text = buildAgentPrompt(state.currentStory);
  try {
    await navigator.clipboard.writeText(text);
    toast("Промпт для агента скопирован");
  } catch {
    const helper = document.createElement("textarea");
    helper.value = text;
    helper.style.position = "fixed";
    helper.style.opacity = "0";
    document.body.appendChild(helper);
    helper.select();
    document.execCommand("copy");
    helper.remove();
    toast("Промпт для агента скопирован");
  }
}

async function refreshCurrentStory() {
  if (!state.currentStory || els.storyModal.hidden) return;
  const project = state.currentStory.frontmatter.project;
  const storyId = state.currentStory.frontmatter.id;
  const data = await api(`/api/stories/${encodeURIComponent(project)}/${encodeURIComponent(storyId)}`);
  fillStoryForm(data.story);
}

async function runCurrentAgent() {
  if (!state.currentStory) return;
  if (state.currentStory.frontmatter.column !== "implement") {
    toast("Агента можно запускать только из колонки implement", "error");
    return;
  }
  els.runAgentButton.disabled = true;
  try {
    const project = state.currentStory.frontmatter.project;
    const storyId = state.currentStory.frontmatter.id;
    const data = await api(`/api/stories/${encodeURIComponent(project)}/${encodeURIComponent(storyId)}/run`, { method: "POST", body: "{}" });
    fillStoryForm(data.story);
    toast(`${storyId}: агент запущен`);
    switchTab("log");
    await refreshLog();
    startLogPolling();
    await loadBoard(true);
  } catch (error) {
    toast(error.message, "error");
    fillRuntimeControlState();
  }
}

async function refreshLog() {
  if (!state.currentStory) return;
  const project = state.currentStory.frontmatter.project;
  const storyId = state.currentStory.frontmatter.id;
  try {
    const data = await api(`/api/stories/${encodeURIComponent(project)}/${encodeURIComponent(storyId)}/log`);
    els.logOutput.textContent = data.log || "(Лог пуст)";
    els.logMeta.textContent = `${data.path} · обновлён ${formatDate(data.updated_at)}`;
  } catch (error) {
    if (error.status === 404) {
      els.logOutput.textContent = "Лог пока отсутствует. Запустите агента.";
      els.logMeta.textContent = "Лог не найден";
    } else {
      els.logOutput.textContent = error.message;
      els.logMeta.textContent = "Ошибка чтения лога";
    }
  }
}

function startLogPolling() {
  clearInterval(state.logTimer);
  state.logTimer = setInterval(async () => {
    if (!state.currentStory || els.storyModal.hidden) {
      clearInterval(state.logTimer);
      return;
    }
    await refreshCurrentStory();
    await refreshLog();
    if (state.currentStory.frontmatter.agent_status !== "running") {
      clearInterval(state.logTimer);
      await loadBoard(true);
    }
  }, 1000);
}

function switchTab(tab) {
  document.querySelectorAll(".tab").forEach((button) => {
    button.classList.toggle("active", button.dataset.tab === tab);
  });
  els.editorTab.hidden = tab !== "editor";
  els.logTab.hidden = tab !== "log";
  if (tab === "log") {
    refreshLog();
    if (state.currentStory?.frontmatter?.agent_status === "running") startLogPolling();
  }
}

function closeStoryModal() {
  els.storyModal.hidden = true;
  state.currentStory = null;
  clearInterval(state.logTimer);
}

function applyFilters() {
  state.filters.project = els.projectFilter.value;
  state.filters.type = els.typeFilter.value;
  state.filters.tag = els.tagFilter.value.trim();
  loadBoard(true);
}

function bindEvents() {
  els.quickAddForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const project = els.quickProject.value;
    const title = els.quickTitle.value.trim();
    if (!project || !title) return;
    const submit = els.quickAddForm.querySelector("button[type='submit']");
    submit.disabled = true;
    try {
      const data = await api("/api/stories", {
        method: "POST",
        body: JSON.stringify({ project, title }),
      });
      els.quickTitle.value = "";
      toast(`${data.story.frontmatter.id}: идея добавлена в Inbox`);
      await loadBoard(true);
    } catch (error) {
      toast(error.message, "error");
    } finally {
      submit.disabled = false;
      els.quickTitle.focus();
    }
  });

  els.projectFilter.addEventListener("change", applyFilters);
  els.typeFilter.addEventListener("change", applyFilters);
  els.tagFilter.addEventListener("change", applyFilters);
  els.searchFilter.addEventListener("input", () => {
    clearTimeout(state.searchTimer);
    state.searchTimer = setTimeout(() => {
      state.filters.search = els.searchFilter.value.trim();
      loadBoard(true);
    }, 250);
  });

  document.querySelectorAll(".tab").forEach((button) => {
    button.addEventListener("click", () => switchTab(button.dataset.tab));
  });
  document.querySelectorAll("[data-close-modal]").forEach((element) => {
    element.addEventListener("click", closeStoryModal);
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !els.storyModal.hidden) closeStoryModal();
  });

  els.storyForm.addEventListener("submit", (event) => {
    event.preventDefault();
    saveStory();
  });
  els.moveButton.addEventListener("click", () => {
    if (!state.currentStory) return;
    const project = state.currentStory.frontmatter.project;
    const storyId = state.currentStory.frontmatter.id;
    moveStory(project, storyId, els.moveColumn.value, false);
  });
  els.copyPromptButton.addEventListener("click", copyAgentPrompt);
  els.runAgentButton.addEventListener("click", runCurrentAgent);
  els.refreshLogButton.addEventListener("click", refreshLog);
}

function initialize() {
  cacheElements();
  bindEvents();
  loadBoard(false);
  setInterval(() => {
    if (!document.hidden) loadBoard(true);
  }, 10000);
}

document.addEventListener("DOMContentLoaded", initialize);
