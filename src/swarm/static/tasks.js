'use strict';

// A Task is a snapshot used to fill the form, not a reference on the new agent.
globalThis.SwarmTasks = class {
  constructor({api, context, showDialog, setFolder}) {
    Object.assign(this, {api, context, showDialog, setFolder});
    const $ = id => document.getElementById(id);
    this.library = $('tasks-dialog'); this.editor = $('task-editor-dialog');
    this.editorForm = $('task-editor-form'); this.list = $('task-list'); this.search = $('task-search');
    this.create = $('create-dialog'); this.createForm = $('create-form');
    this.select = $('create-task'); this.parameters = $('create-task-parameters'); this.status = $('create-task-status');
    this.parameterDialog = $('task-parameters-dialog'); this.parameterForm = $('task-parameters-form');
    this.parameterFields = $('task-parameter-fields'); this.delete = $('task-delete');
    this.listVersion = 0; this.createVersion = 0; this.pickVersion = 0; this.editorVersion = 0;
    $('tasks-button').addEventListener('click', () => {
      this.search.value = ''; this.showDialog('#tasks-dialog'); this.loadList();
    });
    this.search.addEventListener('input', () => {
      // Invalidate immediately so a response for an older search cannot flash.
      this.listVersion++;
      clearTimeout(this.searchTimer);
      this.searchTimer = setTimeout(() => { if (this.library.open) this.loadList(); }, 180);
    });
    $('task-add').addEventListener('click', () => this.openEditor(null));
    this.editorForm.addEventListener('submit', event => { event.preventDefault(); this.save(false); });
    this.delete.addEventListener('click', () => {
      if (confirm(`Delete Task “${this.editing?.name}”? Existing agents are not affected.`)) this.save(true);
    });
    this.select.addEventListener('change', () => this.selectTask());
    this.parameters.addEventListener('click', () => this.openParameters());
    this.parameterForm.addEventListener('submit', event => { event.preventDefault(); this.applyParameters(); });
  }

  static paths(text) { return text.split(/\r?\n/).map(line => line.trim()).filter(Boolean); }
  static fields = ['name', 'goal', 'folder', 'input_files', 'cleanup_prompt', 'create_folder'];
  error(dialog, message = '') { dialog.querySelector('.form-error').textContent = message; }
  hint(message = '') { this.status.textContent = message; this.status.hidden = !message; }
  clearPendingError() {
    const error = this.createForm.querySelector('.form-error');
    if (error.textContent === SwarmTasks.pendingMessage) error.textContent = '';
  }

  async loadList() {
    const context = this.context(), version = ++this.listVersion;
    const current = () => this.library.open && this.context() === context && this.listVersion === version;
    this.error(this.library); this.list.textContent = 'Loading Tasks…';
    try {
      const {tasks} = await this.api(`/api/tasks?q=${encodeURIComponent(this.search.value)}`);
      if (!current()) return;
      this.list.replaceChildren();
      for (const task of tasks) {
        const entry = document.createElement('button');
        entry.type = 'button'; entry.className = 'folder-entry';
        entry.textContent = task.read_only ? `${task.name} (bundled)` : task.name;
        entry.addEventListener('click', () => this.openEditor(task));
        this.list.append(entry);
      }
      if (!tasks.length) this.list.textContent = 'No Tasks found.';
    } catch (error) {
      if (current()) { this.list.replaceChildren(); this.error(this.library, error.message); }
    }
  }

  openEditor(task) {
    this.editing = task; this.editorVersion++;
    const readOnly = task?.read_only === true;
    this.editorForm.reset();
    const submit = this.editorForm.querySelector('[type=submit]');
    submit.hidden = readOnly; submit.disabled = readOnly;
    this.delete.hidden = !task || readOnly; this.delete.disabled = readOnly;
    this.editorForm.elements.create_folder.checked = task?.create_folder === true;
    this.editorForm.elements.create_folder.disabled = readOnly;
    for (const field of ['name', 'agent_name', 'prompt', 'folder', 'input_files', 'cleanup_prompt']) {
      this.editorForm.elements[field].readOnly = readOnly;
    }
    document.getElementById('task-editor-title').textContent = readOnly ? 'Bundled Task (read only)' : task ? 'Edit Task' : 'Add Task';
    if (task) {
      for (const field of ['name', 'agent_name', 'prompt', 'folder', 'cleanup_prompt']) this.editorForm.elements[field].value = task[field] ?? '';
      this.editorForm.elements.input_files.value = task.input_files.join('\n');
    }
    this.showDialog('#task-editor-dialog');
  }

  async save(remove) {
    const task = this.editing, context = this.context(), version = this.editorVersion;
    const current = () => this.editor.open && this.context() === context && this.editorVersion === version;
    const submit = this.editorForm.querySelector('[type=submit]');
    if (submit.disabled || task?.read_only || (remove && !task)) return;
    const body = Object.fromEntries(new FormData(this.editorForm));
    body.input_files = SwarmTasks.paths(body.input_files); body.cleanup_prompt ||= null;
    body.create_folder = this.editorForm.elements.create_folder.checked;
    submit.disabled = true; this.delete.disabled = true; this.error(this.editor);
    try {
      await this.api(task ? `/api/tasks/${task.id}` : '/api/tasks', remove ? 'DELETE' : task ? 'PATCH' : 'POST', remove ? undefined : body);
      if (current()) this.editor.close();
      if (this.library.open && this.context() === context) this.loadList();
    } catch (error) {
      if (current()) this.error(this.editor, error.message);
    } finally {
      if (current()) { submit.disabled = false; this.delete.disabled = false; }
    }
  }

  async openCreate() {
    const context = this.context(), version = ++this.createVersion;
    const current = () => this.create.open && this.context() === context && this.createVersion === version;
    this.pickVersion++; this.tasks = new Map(); this.task = null; this.values = null;
    this.pending = false; this.needsParameters = false; this.last = {}; this.base = {};
    this.select.replaceChildren(new Option('No Task', '')); this.select.disabled = true;
    this.parameters.disabled = true; this.hint();
    try {
      const {tasks} = await this.api('/api/tasks');
      if (!current()) return;
      for (const task of tasks) {
        this.tasks.set(task.id, task); this.select.add(new Option(task.name, task.id));
      }
    } catch (error) {
      if (current()) this.hint(`Could not load Tasks: ${error.message}`);
    } finally {
      if (current()) this.select.disabled = false;
    }
  }

  fill(task, preserveEdits, onlyDefined = false) {
    const name = this.createForm.elements.name;
    const agentName = task ? (task.agent_name || task.name) : '';
    const values = task ? {name: agentName.length <= name.maxLength ? agentName : '',
      goal: task.prompt, folder: task.folder, input_files: task.input_files.join('\n'),
      cleanup_prompt: task.cleanup_prompt ?? '', create_folder: task.create_folder || undefined} : {};
    for (const field of SwarmTasks.fields) {
      const input = this.createForm.elements[field];
      const isCheckbox = input.type === 'checkbox';
      const current = isCheckbox ? input.checked : input.value;
      if (preserveEdits && (!Object.hasOwn(this.last, field) || current !== this.last[field])) continue;
      if (onlyDefined && (!values[field] || (field === 'name' && current))) continue;
      if (!Object.hasOwn(this.base, field)) this.base[field] = current;
      const value = values[field] ?? this.base[field];
      if (isCheckbox) input.checked = value;
      else if (field === 'folder') this.setFolder(value);
      else input.value = value;
      this.last[field] = isCheckbox ? input.checked : input.value;
    }
  }

  selectTask() {
    this.pickVersion++; this.pending = false;
    this.clearPendingError();
    this.fill(null, true); this.last = {}; this.base = {};
    this.task = this.tasks.get(this.select.value) || null; this.values = null;
    this.parameters.disabled = !this.task?.parameters.length;
    this.needsParameters = !!this.task?.parameters.length;
    this.hint();
    if (!this.task) return;
    this.fill(this.task, false, true);
    if (!this.needsParameters) return;
    if (this.task.parameters.every(param => param.default !== null)) this.render({});
    else this.hint('Set required Task parameters before launching.');
  }

  openParameters() {
    if (!this.task?.parameters.length || this.pending) return;
    this.parameterFields.replaceChildren();
    this.parameterForm.querySelector('[type=submit]').disabled = false;
    for (const {name, default: fallback} of this.task.parameters) {
      const label = document.createElement('label'); label.textContent = name;
      const input = document.createElement('input'); input.name = name;
      input.required = fallback === null; input.value = this.values?.[name] ?? fallback ?? '';
      label.append(input); this.parameterFields.append(label);
    }
    this.showDialog('#task-parameters-dialog');
  }

  async applyParameters() {
    const submit = this.parameterForm.querySelector('[type=submit]');
    const version = this.pickVersion, context = this.context();
    this.error(this.parameterDialog); submit.disabled = true;
    try {
      await this.render(Object.fromEntries(new FormData(this.parameterForm)), true);
      if (version === this.pickVersion && context === this.context()) this.parameterDialog.close();
    } catch (error) {
      if (version === this.pickVersion && context === this.context() && this.parameterDialog.open) this.error(this.parameterDialog, error.message);
    } finally {
      if (version === this.pickVersion && context === this.context()) submit.disabled = false;
    }
  }

  async render(values, fromDialog = false) {
    const context = this.context(), version = this.pickVersion;
    const current = () => this.create.open && this.context() === context && this.pickVersion === version;
    this.pending = true; this.parameters.disabled = true; this.hint('Rendering Task…');
    try {
      const result = await this.api(`/api/tasks/${this.task.id}/render`, 'POST', {values});
      if (!current()) return;
      this.fill(result, true); this.values = Object.assign(Object.create(null), values);
      this.needsParameters = false; this.hint(); this.clearPendingError();
    } catch (error) {
      if (!current()) return;
      this.hint(`Could not apply Task parameters: ${error.message}`);
      if (fromDialog) throw error;
    } finally {
      if (current()) { this.pending = false; this.parameters.disabled = false; }
    }
  }

  static pendingMessage = 'Apply the selected Task’s parameters before launching.';

  prepareCreate(data) {
    if (this.pending || this.needsParameters) throw new Error(SwarmTasks.pendingMessage);
    data.input_files = SwarmTasks.paths(data.input_files);
    data.cleanup_prompt ||= null;
  }
};
