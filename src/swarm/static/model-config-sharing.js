/* Publish and import Pi model configuration between trusted Swarm backends. */
(function (root) {
  'use strict';

  const LOCAL = '__swarm_local_backend__';
  const endpoint = source => source === LOCAL
    ? '/api/model-config-sharing'
    : `/api/federation/${encodeURIComponent(source)}/proxy/api/model-config-sharing`;

  class ModelConfigSharingController {
    constructor({query = selector => document.querySelector(selector), api, currentSwarm, currentGeneration, sources, ownerName, confirm = message => root.confirm(message), toast = () => {}}) {
      this.query = query; this.api = api; this.currentSwarm = currentSwarm; this.currentGeneration = currentGeneration;
      this.sources = sources; this.ownerName = ownerName; this.confirm = confirm; this.toast = toast;
      this.dialog = query('#settings-dialog'); this.section = query('#model-config-sharing-section');
      this.enabled = query('#model-config-publish-enabled'); this.save = query('#model-config-publish-save');
      this.source = query('#model-config-source'); this.providers = query('#model-config-providers');
      this.includeSettings = query('#model-config-include-settings'); this.mode = query('#model-config-import-mode');
      this.importButton = query('#model-config-import'); this.status = query('#model-config-sharing-status');
      this.error = query('#model-config-sharing-error'); this.busy = false; this.loadedDestination = null; this.generation = 0;
      this.section.addEventListener('toggle', () => this.section.open ? this.open() : this.deactivate());
      this.dialog.addEventListener('close', () => this.deactivate());
      this.save.addEventListener('click', () => this.publish());
      this.source.addEventListener('change', () => this.loadSource());
      this.importButton.addEventListener('click', () => this.importSelected());
    }

    active() { return this.dialog.open && this.section.open; }
    route(source) { return source === 'local' ? LOCAL : source; }
    deactivate() {
      this.generation += 1; this.busy = false; this.loadedDestination = null;
      this.enabled.checked = false; this.status.textContent = ''; this.providers.replaceChildren(); this.error.textContent = '';
      this.renderBusy();
    }
    selected() { return [...this.providers.querySelectorAll('input[type=checkbox]:checked')].map(input => input.value); }
    renderBusy() { this.save.disabled = this.busy || this.loadedDestination !== this.currentSwarm(); this.importButton.disabled = this.busy || !this.selected().length; }

    refreshSources() {
      const current = this.source.value;
      this.source.replaceChildren();
      for (const item of this.sources()) {
        if (item.id === this.currentSwarm()) continue;
        const option = document.createElement('option'); option.value = this.route(item.id); option.textContent = item.name; this.source.append(option);
      }
      if ([...this.source.options].some(option => option.value === current)) this.source.value = current;
    }

    async open() {
      this.refreshSources(); this.error.textContent = ''; this.status.textContent = 'Loading publication settings…';
      this.loadedDestination = null; this.enabled.checked = false; this.renderBusy();
      const token = ++this.generation, context = this.currentGeneration(), destination = this.currentSwarm();
      try {
        const value = await this.api(endpoint(this.route(destination)));
        if (token !== this.generation || context !== this.currentGeneration() || !this.active()) return;
        this.loadedDestination = destination; this.enabled.checked = !!value.enabled;
        this.status.textContent = value.enabled
          ? `Published by ${this.ownerName(destination)}. API keys are included only in an explicit import.`
          : `Not published by ${this.ownerName(destination)}.`;
        this.renderBusy(); await this.loadSource();
      } catch (error) {
        if (token === this.generation && this.active()) { this.error.textContent = error.message; this.status.textContent = ''; this.renderBusy(); }
      }
    }

    async publish() {
      if (this.busy || this.loadedDestination !== this.currentSwarm()) return;
      const enabled = this.enabled.checked;
      if (enabled && !this.confirm('Publish this Swarm’s Pi model configuration to authenticated trusted peers?\n\nExplicit imports can copy API keys and OAuth credentials. Relay operators and connected controllers are trusted.')) {
        this.enabled.checked = false; return;
      }
      this.busy = true; this.error.textContent = ''; this.renderBusy();
      const token = ++this.generation, context = this.currentGeneration(), destination = this.currentSwarm();
      try {
        const value = await this.api(`${endpoint(this.route(destination))}/publish`, 'POST', {enabled});
        if (token !== this.generation || context !== this.currentGeneration() || !this.active()) return;
        this.enabled.checked = !!value.enabled;
        this.status.textContent = value.enabled ? `Published by ${this.ownerName(destination)}.` : `Not published by ${this.ownerName(destination)}.`;
        await this.loadSource();
      } catch (error) {
        if (token === this.generation && this.active()) this.error.textContent = error.message;
      } finally { if (token === this.generation) { this.busy = false; this.renderBusy(); } }
    }

    async loadSource() {
      const source = this.source.value;
      this.providers.replaceChildren(); this.error.textContent = '';
      if (!source) { this.providers.textContent = 'Connect another Swarm to import configuration.'; this.renderBusy(); return; }
      const token = ++this.generation, context = this.currentGeneration();
      this.providers.textContent = 'Loading published providers…';
      try {
        const value = await this.api(endpoint(source));
        if (token !== this.generation || context !== this.currentGeneration() || !this.active() || source !== this.source.value) return;
        this.providers.replaceChildren();
        if (!value.enabled) { this.providers.textContent = `${this.ownerName(source === LOCAL ? 'local' : source)} has not published its Pi model configuration.`; this.renderBusy(); return; }
        this.includeSettings.disabled = !value.has_settings; this.includeSettings.checked = !!value.has_settings;
        for (const provider of value.providers) {
          const label = document.createElement('label'); label.className = 'model-config-provider checkbox';
          const input = document.createElement('input'); input.type = 'checkbox'; input.value = provider.name; input.checked = true;
          input.addEventListener('change', () => this.renderBusy());
          const summary = document.createElement('span');
          const flags = [provider.has_models ? `${provider.model_count} custom model${provider.model_count === 1 ? '' : 's'}` : null, provider.has_auth ? 'credentials' : null, provider.is_default ? 'default' : null].filter(Boolean);
          summary.textContent = `${provider.name}${flags.length ? ` — ${flags.join(', ')}` : ''}`;
          label.append(input, summary); this.providers.append(label);
        }
        if (!value.providers.length) this.providers.textContent = 'No custom providers or stored credentials are available.';
      } catch (error) {
        if (token === this.generation && this.active()) { this.providers.replaceChildren(); this.error.textContent = error.message; }
      }
      this.renderBusy();
    }

    async importSelected() {
      const providers = this.selected(), source = this.source.value, destination = this.currentSwarm();
      if (this.busy || !source || !providers.length) return;
      const sourceName = this.ownerName(source === LOCAL ? 'local' : source), mode = this.mode.value;
      const warning = mode === 'replace'
        ? `Replace the complete Pi model configuration on ${this.ownerName(destination)} with ${providers.length} selected provider(s) from ${sourceName}? All other provider definitions, model settings, API keys, and OAuth credentials will be deleted.`
        : `Import ${providers.length} selected provider(s), including their stored credentials, from ${sourceName} into ${this.ownerName(destination)}?`;
      if (!this.confirm(`${warning}\n\nExisting Pi sessions may keep cached credentials until restarted. Review both backends before continuing.`)) return;
      this.busy = true; this.error.textContent = ''; this.renderBusy();
      const token = ++this.generation, context = this.currentGeneration();
      try {
        const packageValue = await this.api(`${endpoint(source)}/export`, 'POST', {providers, include_settings: this.includeSettings.checked});
        if (token !== this.generation || context !== this.currentGeneration() || !this.active()) return;
        const result = await this.api(`${endpoint(this.route(destination))}/import`, 'POST', {mode, package: packageValue});
        if (token !== this.generation || context !== this.currentGeneration() || !this.active()) return;
        this.toast(`Imported ${result.imported_providers.length} Pi provider configuration(s) into ${this.ownerName(destination)}.`);
        this.status.textContent = 'Import complete. Reopen /model or restart existing Pi sessions to reload credentials.';
      } catch (error) {
        if (token === this.generation && this.active()) this.error.textContent = error.message;
      } finally { if (token === this.generation) { this.busy = false; this.renderBusy(); } }
    }
  }

  if (typeof module === 'object' && module.exports) module.exports = {ModelConfigSharingController, endpoint, LOCAL};
  else root.SwarmModelConfigSharing = {ModelConfigSharingController, endpoint, LOCAL};
})(globalThis);
