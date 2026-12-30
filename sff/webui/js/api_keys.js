/**
 * SteaMidra — API Keys page
 * Configure Hubcap + Ryuu keys, live daily quota status and injector health.
 */

window.ApiKeys = (function () {
    'use strict';

    var _initialized = false;
    var _settings = {};
    var _status = null;
    var _busy = {};

    function _$(id) { return document.getElementById(id); }

    function _escape(v) {
        if (window.Components && Components.escapeHtml) return Components.escapeHtml(String(v == null ? '' : v));
        return String(v == null ? '' : v).replace(/[&<>"']/g, function (c) {
            return ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c];
        });
    }

    function _toast(kind, msg) {
        if (window.Components && Components.showToast) Components.showToast(kind, msg);
    }

    function _hasSavedValue(val) {
        return !!val && (val === '[ENCRYPTED]' || String(val).trim().length > 0);
    }

    function _setState(id, text, tone) {
        var el = _$(id);
        if (!el) return;
        el.textContent = text;
        el.className = 'apikey-state' + (tone ? ' apikey-state-' + tone : '');
    }

    function _setQuota(prefix, pct, tone) {
        var fill = _$(prefix + '-quota-fill');
        if (!fill) return;
        fill.style.width = Math.max(0, Math.min(100, pct)) + '%';
        fill.className = 'apikey-quota-fill' + (tone ? ' apikey-fill-' + tone : '');
    }

    function _renderHubcap(p) {
        var stateEl = 'apikey-hubcap-state';
        var quotaText = _$('apikey-hubcap-quota-text');
        var quotaMeta = _$('apikey-hubcap-quota-meta');
        var detail = _$('apikey-hubcap-detail');
        if (!p) {
            _setState(stateEl, 'Checking…', '');
            if (quotaText) quotaText.textContent = 'No status yet';
            if (quotaMeta) quotaMeta.textContent = '';
            if (detail) detail.textContent = '';
            _setQuota('apikey-hubcap', 0, 'neutral');
            return;
        }
        if (!p.configured) {
            _setState(stateEl, 'Not configured', 'warn');
            if (quotaText) quotaText.textContent = 'No Hubcap API key saved';
            if (quotaMeta) quotaMeta.textContent = '';
            if (detail) detail.textContent = 'Paste your Hubcap key above and click Save.';
            _setQuota('apikey-hubcap', 0, 'neutral');
            return;
        }
        if (!p.ok) {
            _setState(stateEl, p.code === 'invalid_key' ? 'Invalid key' : 'Unavailable', 'err');
            if (quotaText) quotaText.textContent = p.message || p.code || 'Hubcap unavailable';
            if (quotaMeta) quotaMeta.textContent = '';
            if (detail) {
                detail.textContent = p.code === 'network_error'
                    ? 'Could not reach hubcapmanifest.com — check your connection.'
                    : (p.code === 'invalid_key' ? 'The saved key was rejected. Replace it with a fresh key.' : '');
            }
            _setQuota('apikey-hubcap', 0, 'err');
            return;
        }
        var usage = p.daily_usage;
        var limit = p.daily_limit;
        var remaining = p.remaining;
        var exhausted = p.can_make_requests === false || (remaining !== null && remaining !== undefined && remaining <= 0);
        _setState(stateEl, exhausted ? 'Limit reached' : 'Connected', exhausted ? 'warn' : 'ok');
        if (remaining !== null && remaining !== undefined && limit !== null && limit !== undefined) {
            if (quotaText) quotaText.textContent = remaining + ' / ' + limit + ' downloads left today';
            if (quotaMeta) quotaMeta.textContent = 'used ' + usage;
            _setQuota('apikey-hubcap', limit > 0 ? (remaining / limit) * 100 : 0, exhausted ? 'warn' : 'ok');
        } else {
            if (quotaText) quotaText.textContent = p.message || 'Key valid';
            if (quotaMeta) quotaMeta.textContent = '';
            _setQuota('apikey-hubcap', 100, 'ok');
        }
        var parts = [];
        if (p.tier) parts.push('Tier: ' + p.tier);
        if (p.resets_at) parts.push('Resets: ' + _formatDate(p.resets_at));
        if (p.expires_at) parts.push('Key expires: ' + _formatDate(p.expires_at));
        if (detail) detail.textContent = parts.join(' · ');
    }

    function _renderRyuu(p) {
        var stateEl = 'apikey-ryuu-state';
        var quotaText = _$('apikey-ryuu-quota-text');
        var quotaMeta = _$('apikey-ryuu-quota-meta');
        var detail = _$('apikey-ryuu-detail');
        if (!p) {
            _setState(stateEl, 'Checking…', '');
            if (quotaText) quotaText.textContent = 'No status yet';
            if (quotaMeta) quotaMeta.textContent = '';
            if (detail) detail.textContent = '';
            _setQuota('apikey-ryuu', 0, 'neutral');
            return;
        }
        if (!p.configured) {
            _setState(stateEl, 'Not configured', 'warn');
            if (quotaText) quotaText.textContent = 'No Ryuu API key saved';
            if (quotaMeta) quotaMeta.textContent = '';
            if (detail) detail.textContent = 'Paste your Ryuu premium key or auth code above and click Save.';
            _setQuota('apikey-ryuu', 0, 'neutral');
            return;
        }
        if (!p.ok) {
            _setState(stateEl, p.code === 'invalid_key' ? 'Invalid key' : 'Unavailable', 'err');
            if (quotaText) quotaText.textContent = p.message || p.code || 'Ryuu unavailable';
            if (quotaMeta) quotaMeta.textContent = '';
            if (detail) {
                detail.textContent = p.code === 'network_error'
                    ? 'Could not reach generator.ryuu.lol — check your connection.'
                    : (p.code === 'invalid_key' ? 'The saved key was rejected by Ryuu.' : '');
            }
            _setQuota('apikey-ryuu', 0, 'err');
            return;
        }
        var tier = p.tier || 'free';
        var exhausted = p.can_make_requests === false || (p.remaining !== null && p.remaining !== undefined && p.remaining <= 0);
        if (tier === 'premium') {
            _setState(stateEl, 'Premium · Unlimited', 'ok');
            if (quotaText) quotaText.textContent = 'Unlimited downloads';
            if (quotaMeta) quotaMeta.textContent = p.username ? p.username : 'Premium account';
            _setQuota('apikey-ryuu', 100, 'ok');
        } else if (p.remaining !== null && p.remaining !== undefined && p.daily_limit !== null && p.daily_limit !== undefined) {
            _setState(stateEl, exhausted ? 'Limit reached' : 'Connected · ' + tier, exhausted ? 'warn' : 'ok');
            if (quotaText) quotaText.textContent = p.remaining + ' / ' + p.daily_limit + ' downloads left today';
            if (quotaMeta) quotaMeta.textContent = 'used ' + (p.daily_usage == null ? '?' : p.daily_usage);
            _setQuota('apikey-ryuu', p.daily_limit > 0 ? (p.remaining / p.daily_limit) * 100 : 0, exhausted ? 'warn' : 'ok');
        } else {
            _setState(stateEl, 'Connected · ' + tier, 'ok');
            if (quotaText) quotaText.textContent = p.message || 'Key valid';
            if (quotaMeta) quotaMeta.textContent = p.username ? p.username : '';
            _setQuota('apikey-ryuu', 100, 'ok');
        }
        var parts = [];
        if (p.resets_at && tier !== 'premium') parts.push('Resets: ' + _formatDate(p.resets_at));
        if (p.message) parts.push(p.message);
        if (detail) detail.textContent = parts.join(' · ');
    }

    function _renderInjector(inj) {
        var stateId = 'apikey-injector-state';
        var detailEl = _$('apikey-injector-detail');
        if (!inj) {
            _setState(stateId, 'Not started', 'warn');
            if (detailEl) detailEl.textContent = 'The store-page integration service is not running.';
            return;
        }
        if (inj.cdp_available) {
            _setState(stateId, 'Active', 'ok');
            if (detailEl) {
                detailEl.textContent = 'Connected to Steam CEF · ' +
                    (inj.injected_targets || 0) + ' page target' + ((inj.injected_targets || 0) === 1 ? '' : 's') + ' active';
            }
        } else if (inj.marker_created) {
            _setState(stateId, 'Restart Steam', 'warn');
            if (detailEl) detailEl.textContent = 'Steam remote-debugging was just enabled. Restart Steam once to activate store-page buttons.';
        } else if (inj.marker_required) {
            _setState(stateId, 'Waiting for Steam', 'warn');
            if (detailEl) detailEl.textContent = 'Marker exists; waiting for Steam CEF debugging port on 127.0.0.1:8080.';
        } else {
            _setState(stateId, 'Not active', 'warn');
            if (detailEl) detailEl.textContent = inj.last_error || 'Steam path not configured.';
        }
    }

    function _formatDate(value) {
        try {
            var d = new Date(value);
            if (isNaN(d.getTime())) return String(value);
            return d.toLocaleString();
        } catch (e) { return String(value); }
    }

    function _renderStatus(data) {
        _status = data || {};
        _renderHubcap(data && data.hubcap);
        _renderRyuu(data && data.ryuu);
        _renderInjector(data && data.injector);
    }

    function _loadSettings(cb) {
        if (!window.Bridge || !Bridge.callSync) { if (cb) cb({}); return; }
        Bridge.callSync('get_all_settings', function (json) {
            var s = {};
            try { s = JSON.parse(json || '{}'); } catch (e) {}
            _settings = s;
            var hSaved = _hasSavedValue(s.morrenus_key);
            var rSaved = _hasSavedValue(s.ryuu_api_key) || _hasSavedValue(s.ryuu_key);
            var hi = _$('apikey-hubcap-input');
            var ri = _$('apikey-ryuu-input');
            if (hi) hi.placeholder = hSaved ? 'Hubcap key saved — paste a new key to replace' : 'Paste Hubcap API key (smm_...)';
            if (ri) ri.placeholder = rSaved ? 'Ryuu key saved — paste a new key to replace' : 'Paste Ryuu API key / auth code';
            if (cb) cb(s);
        });
    }

    function _refresh(force) {
        if (!window.Bridge) return;
        Bridge.call('get_api_key_status', !!force);
    }

    function _setBusy(btnId, busy, label) {
        var btn = _$(btnId);
        if (!btn) return;
        if (busy) {
            if (!btn.dataset.originalText) btn.dataset.originalText = btn.textContent;
            btn.disabled = true;
            btn.textContent = label || 'Working…';
        } else {
            btn.disabled = false;
            btn.textContent = btn.dataset.originalText || btn.textContent;
        }
    }

    function _saveHubcap() {
        var input = _$('apikey-hubcap-input');
        var val = input ? input.value.trim() : '';
        if (!val) { _toast('warning', 'Paste a Hubcap API key first'); return; }
        _setBusy('apikey-hubcap-save', true, 'Saving…');
        Bridge.call('save_hubcap_key', val);
    }

    function _saveRyuu() {
        var input = _$('apikey-ryuu-input');
        var val = input ? input.value.trim() : '';
        if (!val) { _toast('warning', 'Paste a Ryuu API key first'); return; }
        _setBusy('apikey-ryuu-save', true, 'Saving…');
        Bridge.call('save_ryuu_api_key', val);
    }

    function _wire() {
        if (_initialized) return;
        _initialized = true;

        var hSave = _$('apikey-hubcap-save');
        if (hSave) hSave.addEventListener('click', _saveHubcap);
        var rSave = _$('apikey-ryuu-save');
        if (rSave) rSave.addEventListener('click', _saveRyuu);

        var hTest = _$('apikey-hubcap-test');
        if (hTest) hTest.addEventListener('click', function () {
            _setBusy('apikey-hubcap-test', true, 'Testing…');
            _refresh(true);
        });
        var rTest = _$('apikey-ryuu-test');
        if (rTest) rTest.addEventListener('click', function () {
            _setBusy('apikey-ryuu-test', true, 'Testing…');
            _refresh(true);
        });
        var refresh = _$('apikey-refresh');
        if (refresh) refresh.addEventListener('click', function () {
            _setBusy('apikey-refresh', true, 'Refreshing…');
            _refresh(true);
            _loadSettings();
        });

        ['apikey-hubcap-input', 'apikey-ryuu-input'].forEach(function (id) {
            var el = _$(id);
            if (el) el.addEventListener('keydown', function (e) {
                if (e.key === 'Enter') {
                    e.preventDefault();
                    if (id === 'apikey-hubcap-input') _saveHubcap(); else _saveRyuu();
                }
            });
        });

        setInterval(function () {
            var page = document.getElementById('page-apikeys');
            if (page && page.classList.contains('active') &&
                document.visibilityState !== 'hidden' &&
                window.Bridge && Bridge.isReady()) {
                _refresh(true);
            }
        }, 20000);

        if (window.Bridge && Bridge.on) {
            Bridge.on('task_finished', function (json) {
                var data;
                try { data = JSON.parse(json || '{}'); } catch (e) { return; }
                if (data.task === 'hubcap_key_saved') {
                    _setBusy('apikey-hubcap-save', false);
                    if (data.success) {
                        var hi = _$('apikey-hubcap-input');
                        if (hi) hi.value = '';
                        _toast('success', 'Hubcap key saved');
                        _loadSettings();
                        _refresh(true);
                    } else {
                        _toast('error', data.message || 'Failed to save Hubcap key');
                    }
                } else if (data.task === 'ryuu_api_key_saved') {
                    _setBusy('apikey-ryuu-save', false);
                    if (data.success) {
                        var ri = _$('apikey-ryuu-input');
                        if (ri) ri.value = '';
                        _toast('success', 'Ryuu key saved');
                        _loadSettings();
                        _refresh(true);
                    } else {
                        _toast('error', data.message || 'Failed to save Ryuu key');
                    }
                } else if (data.task === 'api_key_status') {
                    _setBusy('apikey-hubcap-test', false);
                    _setBusy('apikey-ryuu-test', false);
                    _setBusy('apikey-refresh', false);
                    _renderStatus(data);
                } else if (data.task === 'test_hubcap_key') {
                    _setBusy('apikey-hubcap-test', false);
                    if (data.ok) {
                        _renderHubcap(data);
                        _toast('success', 'Hubcap key works — ' + (data.message || 'connected'));
                    } else if (data.reason === 'no_api_key') {
                        _toast('warning', 'No Hubcap API key configured');
                    } else {
                        _toast('error', 'Hubcap test failed: ' + (data.message || data.error || data.reason || 'unknown error'));
                    }
                } else if (data.task === 'test_ryuu_api_key' || data.task === 'test_ryuu_key') {
                    _setBusy('apikey-ryuu-test', false);
                    if (data.ok) {
                        _renderRyuu(data);
                        _toast('success', 'Ryuu key works — ' + (data.message || 'connected'));
                    } else if (data.reason === 'no_api_key') {
                        _toast('warning', 'No Ryuu API key configured');
                    } else {
                        _toast('error', 'Ryuu test failed: ' + (data.message || data.error || data.reason || 'unknown error'));
                    }
                } else if (
                    data.success === true && (
                        data.task === 'download_fastest' ||
                        data.task === 'download_ddmod' ||
                        data.task === 'download_dlc' ||
                        data.task === 'download_dlc_batch' ||
                        data.task === 'import_local_lua' ||
                        data.task === 'download_version'
                    )
                ) {
                    // Import consumed provider quota — refresh the cards.
                    _refresh(false);
                }
            });
        }
    }

    function init() { _wire(); }

    function onPageEnter() {
        init();
        _loadSettings();
        _refresh(false);
    }

    return {
        init: init,
        onPageEnter: onPageEnter,
        refresh: function () { _refresh(false); }
    };
})();
