'use strict';

globalThis.SwarmStoredProcedures = class {
  constructor({api, context, showDialog, isLocal = () => true}) {
    const $ = id => document.getElementById(id);
    const library = $('stored-procedures-dialog'), details = $('stored-procedure-dialog');
    const search = $('stored-procedures-search'), list = $('stored-procedures-list');
    const serving = $('stored-procedures-serving'), remoteEnabled = $('stored-procedures-remote-enabled');
    const servingStatus = $('stored-procedures-serving-status');
    const error = dialog => dialog.querySelector('.form-error');
    let listVersion = 0, detailVersion = 0, servingVersion = 0, timer, servingBusy = false;

    function renderServing(value) {
      remoteEnabled.checked = !!value.enabled;
      remoteEnabled.disabled = servingBusy;
      servingStatus.textContent = value.error || (value.enabled
        ? value.relay_connected ? 'Serving is enabled and advertised to connected Swarms.' : 'Serving is enabled. Connect this backend to a relay to accept remote requests.'
        : 'Remote procedure execution is disabled.');
    }

    async function loadServing() {
      const generation = context(), version = ++servingVersion;
      const current = () => library.open && generation === context() && version === servingVersion;
      serving.hidden = !isLocal();
      if (serving.hidden) return;
      servingBusy = true; remoteEnabled.disabled = true; servingStatus.textContent = 'Loading remote serving setting…';
      try {
        const value = await api('/api/stored-procedures/remote-serving');
        if (current()) { servingBusy = false; renderServing(value); }
      } catch (e) {
        if (current()) { servingBusy = false; remoteEnabled.disabled = true; servingStatus.textContent = ''; error(library).textContent = e.message; }
      }
    }

    async function saveServing() {
      if (servingBusy || serving.hidden) return;
      const enabled = remoteEnabled.checked, version = ++servingVersion;
      servingBusy = true; remoteEnabled.disabled = true; servingStatus.textContent = enabled ? 'Enabling remote serving…' : 'Disabling remote serving…';
      try {
        const value = await api('/api/stored-procedures/remote-serving', 'POST', {enabled});
        if (library.open && version === servingVersion) { servingBusy = false; renderServing(value); }
      } catch (e) {
        if (library.open && version === servingVersion) {
          servingBusy = false; remoteEnabled.checked = !enabled; remoteEnabled.disabled = false; error(library).textContent = e.message;
        }
      }
    }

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
      clearTimeout(timer); search.value = ''; showDialog('#stored-procedures-dialog');
      error(library).textContent = ''; load(); loadServing();
    });
    remoteEnabled.addEventListener('change', saveServing);
    search.addEventListener('input', () => {
      listVersion++; clearTimeout(timer);
      timer = setTimeout(() => { if (library.open) load(); }, 180);
    });
  }
};
