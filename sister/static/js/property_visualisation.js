(() => {
  'use strict';
  const byId = id => document.getElementById(id);
  const plan = byId('plan-inputs');
  const details = byId('details-panel').querySelector('form');
  const output = byId('area-output');
  const error = byId('workflow-error');
  details.querySelector('[type=submit]').disabled = false;
  let source;
  let revision = 0;

  function report(message) {
    error.textContent = message;
    error.hidden = false;
    error.scrollIntoView({block: 'nearest'});
  }

  function showDetails(active, navigate = true) {
    error.hidden = true;
    byId('source-panel').hidden = active;
    byId('details-panel').hidden = !active;
    const step = byId(active ? 'details-step' : 'source-step');
    if (navigate && location.pathname !== step.pathname) history.pushState(null, '', step.href);
    for (const id of ['source-step', 'details-step']) {
      const current = byId(id) === step;
      byId(id).classList.toggle('active', current);
      if (current) byId(id).setAttribute('aria-current', 'step');
      else byId(id).removeAttribute('aria-current');
    }
    const map = source?.name === 'cadastral_map_file';
    const file = source?.files[0];
    byId('selected-source').textContent = file
      ? (map ? 'Mappa catastale · ' : 'Planimetria · ') + file.name
      : 'Seleziona la sorgente al primo passaggio prima di scaricare i dati.';
    byId('map-warning').hidden = !map;
    const comparison = byId('floor-plan-result-title')?.dataset.comparison;
    const area = comparison && JSON.parse(comparison).estimated_area_m2;
    byId('area-summary').textContent = !map && area != null ? 'Superficie stimata ' + area + ' m²' : '';
    step.focus();
  }

  for (const [fileId, buttonId] of [['floor-plan-file', 'continue-plan'], ['cadastral-map-file', 'continue-map']]) {
    const input = byId(fileId);
    input.onchange = () => { source = input; };
    byId(buttonId).onclick = () => {
      if (!input.reportValidity()) return;
      source = input;
      showDetails(true);
    };
  }
  for (const id of ['source-step', 'details-step']) {
    byId(id).onclick = event => {
      if (event.ctrlKey || event.metaKey || event.shiftKey) return;
      event.preventDefault();
      showDetails(id === 'details-step');
    };
  }
  window.addEventListener('popstate', () => showDetails(location.pathname === byId('details-step').pathname, false));
  byId('back-source').onclick = () => showDetails(false);
  plan.oninput = () => {
    revision++;
    if (byId('floor-plan-result-title')) output.textContent = 'Dati modificati. Ripeti la verifica per aggiornare il confronto.';
  };

  // Keep the original file inputs mounted while the optional checker runs.
  plan.onsubmit = async event => {
    event.preventDefault();
    if (!byId('floor-plan-file').files[0].name.toLowerCase().endsWith('.pdf')) {
      return report('Per verificare la superficie seleziona un PDF.');
    }
    const version = revision;
    error.hidden = true;
    const submit = plan.querySelector('[type=submit]');
    submit.disabled = byId('continue-plan').disabled = true;
    output.textContent = 'Verifica in corso…';
    try {
      const response = await fetch(plan.action, {method: 'POST', body: new FormData(plan)});
      const page = new DOMParser().parseFromString(await response.text(), 'text/html');
      if (version !== revision) {
        output.textContent = 'Dati modificati. Ripeti la verifica.';
        return;
      }
      if (!response.ok || !page.getElementById('floor-plan-result-title')) {
        output.textContent = page.getElementById('area-error')?.textContent || 'Verifica non disponibile.';
        return;
      }
      output.replaceChildren(...page.getElementById('area-output').children);
    } catch {
      output.textContent = 'Verifica non riuscita. Riprova.';
    } finally {
      submit.disabled = byId('continue-plan').disabled = false;
    }
  };

  byId('lookup-stored-visura').onclick = async () => {
    const status = byId('stored-visura-status');
    const required = ['cadastral-province', 'cadastral-municipality', 'cadastral-parcels'];
    if (required.some(id => !byId(id).value.trim())) {
      status.textContent = 'Inserisci provincia, comune catastale, foglio e particella.';
      return;
    }
    const match = byId('cadastral-parcels').value.match(/(?:foglio\s*)?(\d[\d/]*)\s*[,; ]+\s*(?:particella|mappale)\s*(\d[\d/]*)/i)
      || byId('cadastral-parcels').value.match(/foglio\s*(\d[\d/]*)[^\d]+(?:particella|mappale)\s*(\d[\d/]*)/i);
    if (!match) {
      status.textContent = 'Inserisci la prima unità come “Foglio 12, particella 345”.';
      return;
    }
    const query = new URLSearchParams({
      provincia: byId('cadastral-province').value.trim(),
      comune: byId('cadastral-municipality').value.trim(),
      foglio: match[1], particella: match[2],
      tipo_catasto: byId('cadastral-type').value || 'F'
    });
    status.textContent = 'Ricerca negli archivi SISTER…';
    try {
      const response = await fetch('/api/property-3d/visure?' + query.toString(), {headers: {'Accept': 'application/json'}});
      const data = await response.json();
      if (!response.ok) throw new Error(data.detail || 'Ricerca non riuscita.');
      if (!data.matches.length) {
        status.textContent = 'Nessuna visura archiviata con una superficie leggibile. Puoi proseguire con i documenti .p7m.';
        return;
      }
      const found = data.matches[0];
      byId('stored-visura-request-id').value = found.request_id;
      byId('stored-visura-area').value = found.area_m2;
      status.textContent = 'Trovata visura del ' + (found.requested_at || 'data non disponibile') + ', superficie ' + found.area_m2 + ' m². Sarà inclusa nel pacchetto come riferimento.';
    } catch (error) {
      status.textContent = error.message || 'Ricerca non riuscita.';
    }
  };

  byId('photos').onchange = event => {
    const labels = byId('photo-labels');
    labels.replaceChildren();
    for (const file of Array.from(event.target.files).slice(0, 20)) {
      const label = document.createElement('label');
      label.className = 'd-block mt-2';
      label.textContent = 'Ambiente · ' + file.name;
      const room = document.createElement('input');
      room.className = 'form-control';
      room.name = 'room';
      room.maxLength = 120;
      label.append(room);
      labels.append(label);
    }
  };

  details.onsubmit = async event => {
    event.preventDefault();
    error.hidden = true;
    if (!source?.files[0]) {
      showDetails(false);
      return report('Seleziona la planimetria o la mappa. Le impostazioni 3D sono conservate.');
    }
    const body = new FormData(details);
    body.set('action', 'download_inputs');
    body.set(source.name, source.files[0]);
    const isPlan = source.name === 'floor_plan_file';
    body.set('source_type', isPlan ? 'floor_plan' : 'cadastral_map');
    if (isPlan) {
      for (const key of ['calibration_file', 'rooms_file']) {
        const file = plan.elements[key].files[0];
        if (file) body.set(key, file);
      }
      const comparison = byId('floor-plan-result-title')?.dataset.comparison;
      if (comparison) body.set('comparison', comparison);
    }
    const documents = byId('cadastral-documents').files;
    if (documents.length > 10) return report('Seleziona al massimo 10 documenti catastali.');
    if (byId('photos').files.length > 20) return report('Seleziona al massimo 20 fotografie.');
    const total = Array.from(body.values()).reduce((size, item) => size + (item.size || 0), 0);
    if (total > 30 * 1024 * 1024) return report('Il materiale supera il limite complessivo di 30 MB.');
    const button = details.querySelector('[type=submit]');
    button.disabled = true;
    try {
      const response = await fetch(details.action, {method: 'POST', body});
      if (!response.ok || response.headers.get('content-type') !== 'application/zip') {
        const page = new DOMParser().parseFromString(await response.text(), 'text/html');
        return report(page.getElementById('area-error')?.textContent || 'Controlla i file e riprova.');
      }
      const link = document.createElement('a');
      link.href = URL.createObjectURL(await response.blob());
      link.download = 'immobile-3d.zip';
      link.click();
      setTimeout(() => URL.revokeObjectURL(link.href), 60000);
    } catch {
      report('Download non riuscito. Riprova.');
    } finally {
      button.disabled = false;
    }
  };
})();
