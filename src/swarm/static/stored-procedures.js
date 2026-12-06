'use strict';

globalThis.SwarmStoredProcedures = class {
  constructor({api, context, showDialog}) {
    const $ = id => document.getElementById(id);
    const library = $('stored-procedures-dialog'), details = $('stored-procedure-dialog');
    const search = $('stored-procedures-search'), list = $('stored-procedures-list');
    const error = dialog => dialog.querySelector('.form-error');
    let listVersion = 0, detailVersion = 0, timer;

    async function openDetails(script) {
      const generation = context(), version = ++detailVersion;
      const current = () => details.open && generation === context() && version === detailVersion;
      $('stored-procedure-title').textContent = script;
      $('stored-procedure-summary').textContent = 'Loading…';
      $('stored-procedure-doc').textContent = '';
      $('stored-procedure-source').textContent = '';
      showDialog('#stored-procedure-dialog');
      try {
        const procedure = await api(`/api/stored-procedures/${encodeURIComponent(script)}`);
        if (!current()) return;
        $('stored-procedure-title').textContent = procedure.name;
        $('stored-procedure-summary').textContent = `${procedure.script} — ${procedure.summary}`;
        $('stored-procedure-doc').textContent = procedure.documentation ??
          'No sidecar documentation. Review the source for usage and any --help option. Swarm does not run scripts to retrieve help.';
        $('stored-procedure-source').textContent = procedure.source;
      } catch (e) {
        if (current()) { $('stored-procedure-summary').textContent = ''; error(details).textContent = e.message; }
      }
    }

    async function load() {
      const generation = context(), version = ++listVersion;
      const current = () => library.open && generation === context() && version === listVersion;
      error(library).textContent = '';
      list.textContent = 'Loading procedures…';
      try {
        const {procedures} = await api(`/api/stored-procedures?q=${encodeURIComponent(search.value)}`);
        if (!current()) return;
        list.replaceChildren();
        for (const {name, summary, script} of procedures) {
          const entry = document.createElement('button');
          entry.type = 'button'; entry.className = 'folder-entry';
          entry.textContent = `${name} — ${summary}`;
          entry.addEventListener('click', () => openDetails(script));
          list.append(entry);
        }
        if (!procedures.length) list.textContent = 'No stored procedures found.';
      } catch (e) {
        if (current()) { list.replaceChildren(); error(library).textContent = e.message; }
      }
    }
    $('stored-procedures-button').addEventListener('click', () => {
      clearTimeout(timer); search.value = ''; showDialog('#stored-procedures-dialog'); load();
    });
    search.addEventListener('input', () => {
      listVersion++; clearTimeout(timer);
      timer = setTimeout(() => { if (library.open) load(); }, 180);
    });
  }
};
