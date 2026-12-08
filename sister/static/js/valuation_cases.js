(function () {
    'use strict';

    function text(parent, tag, className, value) {
        var element = document.createElement(tag);
        if (className) element.className = className;
        element.textContent = value == null ? '' : String(value);
        parent.appendChild(element);
        return element;
    }

    function formatProperty(item) {
        var identity = item.identity || {};
        var place = [identity.municipality, identity.province].filter(Boolean).join(' · ');
        var cadastre = [identity.section ? 'Sez. ' + identity.section : '',
            identity.sheet ? 'Fg. ' + identity.sheet : '',
            identity.parcel ? 'Part. ' + identity.parcel : '',
            identity.subunit ? 'Sub. ' + identity.subunit : ''].filter(Boolean).join(' · ');
        return [item.kind === 'lands' ? 'Terreno' : 'Fabbricato', place, cadastre].filter(Boolean).join(' · ');
    }

    function sourceKey() {
        var source = document.querySelector('[data-subject-page-json-url]');
        var match = source && source.dataset.subjectPageJsonUrl.match(/\/subject-page-data\/([a-f0-9]{32})\.json(?:\?|$)/);
        return match ? match[1] : '';
    }

    function bootSubjectCases() {
        var root = document.querySelector('[data-valuation-case-selector]');
        var dialog = document.querySelector('[data-valuation-case-dialog]');
        var cards = document.querySelector('[data-manual-property-valuation-items]');
        if (!root || !dialog || !cards || root.dataset.ready) return;
        var pageDataNode = document.querySelector('[data-subject-page-json]');
        var pageData;
        try { pageData = JSON.parse((pageDataNode && pageDataNode.textContent) || '{}'); } catch (error) { pageData = {}; }
        var assets = pageData.valuation_case_assets || [];
        if (!Array.isArray(assets) || !assets.length) return;
        var byKey = {};
        assets.forEach(function (item) { if (item && item.asset_key) byKey[item.asset_key] = item; });
        var selected = new Set();
        var openButton = root.querySelector('[data-valuation-case-open]');
        var count = root.querySelector('[data-valuation-case-count]');
        var selectionList = dialog.querySelector('[data-valuation-case-selection-list]');
        var form = dialog.querySelector('[data-valuation-case-create-form]');
        var error = dialog.querySelector('[data-valuation-case-error]');
        var submit = dialog.querySelector('[data-valuation-case-submit]');
        var source = sourceKey();
        if (!source) return;
        root.dataset.ready = 'true';

        function selectedItems() {
            return Array.from(selected).map(function (key) { return byKey[key]; }).filter(Boolean);
        }

        function updateSelection() {
            var size = selected.size;
            openButton.disabled = size === 0;
            count.textContent = size + (size === 1 ? ' bene selezionato' : ' beni selezionati');
            if (!dialog.open) return;
            selectionList.replaceChildren();
            var items = selectedItems();
            text(selectionList, 'div', 'fw-semibold mb-1', 'Beni inclusi nel fascicolo (' + items.length + ')');
            var list = document.createElement('ul');
            list.className = 'mb-0 ps-3';
            items.forEach(function (item) { text(list, 'li', '', formatProperty(item)); });
            selectionList.appendChild(list);
        }

        cards.querySelectorAll('[data-valuation-case-asset-key]').forEach(function (card) {
            var key = card.dataset.valuationCaseAssetKey;
            var item = byKey[key];
            if (!key || !item || card.querySelector('[data-valuation-case-checkbox]')) return;
            var label = document.createElement('label');
            label.className = 'd-flex align-items-center gap-2 small text-primary mb-2';
            var checkbox = document.createElement('input');
            checkbox.type = 'checkbox';
            checkbox.className = 'form-check-input m-0';
            checkbox.value = key;
            checkbox.dataset.valuationCaseCheckbox = 'true';
            checkbox.setAttribute('aria-label', 'Seleziona per il fascicolo: ' + formatProperty(item));
            label.appendChild(checkbox);
            text(label, 'span', '', 'Includi nel fascicolo');
            var summary = card.querySelector('summary');
            if (summary) summary.insertAdjacentElement('afterend', label);
            else card.prepend(label);
            checkbox.addEventListener('change', function () {
                if (checkbox.checked) selected.add(key); else selected.delete(key);
                updateSelection();
            });
        });

        var referenceDate = form.elements.namedItem('reference_date');
        if (referenceDate && !referenceDate.value) {
            referenceDate.value = new Date(Date.now() - new Date().getTimezoneOffset() * 60000).toISOString().slice(0, 10);
        }
        openButton.addEventListener('click', function () {
            if (typeof dialog.showModal === 'function') dialog.showModal();
            updateSelection();
        });
        dialog.querySelector('[data-valuation-case-close]').addEventListener('click', function () { dialog.close(); });
        dialog.addEventListener('click', function (event) {
            if (event.target === dialog) dialog.close();
        });
        form.addEventListener('submit', async function (event) {
            event.preventDefault();
            if (!form.reportValidity() || !selected.size) return;
            error.hidden = true;
            submit.disabled = true;
            var body = {
                source_key: source,
                asset_keys: Array.from(selected),
                title: form.elements.namedItem('title').value,
                purpose: form.elements.namedItem('purpose').value,
                reference_date: referenceDate.value,
                scenario_title: form.elements.namedItem('scenario_title').value,
                assumptions: form.elements.namedItem('assumptions').value,
                conclusion_min: form.elements.namedItem('conclusion_min').value || null,
                conclusion_max: form.elements.namedItem('conclusion_max').value || null
            };
            try {
                var response = await fetch('/valuation/cases', {
                    method: 'POST',
                    credentials: 'same-origin',
                    headers: {'Content-Type': 'application/json', 'Accept': 'application/json'},
                    body: JSON.stringify(body)
                });
                var result = {};
                try { result = await response.json(); } catch (ignored) { /* response detail is optional */ }
                if (!response.ok) throw new Error(result.detail || 'Non è stato possibile creare il fascicolo.');
                window.location.assign(result.url);
            } catch (exception) {
                error.textContent = exception.message || 'Non è stato possibile creare il fascicolo.';
                error.hidden = false;
                submit.disabled = false;
            }
        });
        updateSelection();
    }

    function bootCaseDetail() {
        var root = document.querySelector('[data-valuation-case-detail]');
        if (!root || root.dataset.ready) return;
        root.dataset.ready = 'true';
        var error = root.querySelector('[data-valuation-case-action-error]');

        async function send(form, url, method, body, redirect) {
            var button = form.querySelector('button[type="submit"]');
            if (button) button.disabled = true;
            if (error) error.hidden = true;
            try {
                var response = await fetch(url, {
                    method: method,
                    credentials: 'same-origin',
                    headers: {'Content-Type': 'application/json', 'Accept': 'application/json'},
                    body: JSON.stringify(body)
                });
                var result = {};
                try { result = await response.json(); } catch (ignored) { /* response detail is optional */ }
                if (!response.ok) throw new Error(result.detail || 'Salvataggio non riuscito.');
                if (redirect) window.location.assign(redirect);
                else window.location.reload();
            } catch (exception) {
                if (error) {
                    error.textContent = exception.message || 'Salvataggio non riuscito.';
                    error.hidden = false;
                }
                if (button) button.disabled = false;
            }
        }

        var scenarioForm = root.querySelector('[data-valuation-case-scenario-form]');
        if (scenarioForm) scenarioForm.addEventListener('submit', function (event) {
            event.preventDefault();
            if (!scenarioForm.reportValidity()) return;
            send(scenarioForm, scenarioForm.dataset.action, 'POST', {
                title: scenarioForm.elements.namedItem('title').value,
                reference_date: scenarioForm.elements.namedItem('reference_date').value,
                assumptions: scenarioForm.elements.namedItem('assumptions').value,
                conclusion_min: scenarioForm.elements.namedItem('conclusion_min').value || null,
                conclusion_max: scenarioForm.elements.namedItem('conclusion_max').value || null
            });
        });
        var statusForm = root.querySelector('[data-valuation-case-status-form]');
        if (statusForm) statusForm.addEventListener('submit', function (event) {
            event.preventDefault();
            send(statusForm, statusForm.dataset.action, 'PUT', {
                status: statusForm.elements.namedItem('status').value
            });
        });
    }

    function boot() {
        bootSubjectCases();
        bootCaseDetail();
    }
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot, {once: true});
    else boot();
    document.addEventListener('subject-page-data-ready', boot);
    document.addEventListener('manual-property-valuation-items-ready', bootSubjectCases);
})();
