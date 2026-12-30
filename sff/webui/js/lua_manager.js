/**
 * SteaMidra — Lua Manager page
 * Lists imported/managed Luas, supports quick re-apply and clean removal.
 */

window.LuaManager = (function () {
    'use strict';

    var _initialized = false;
    var _items = [];
    var _pendingRemove = null;
    var _search = '';

    function _$(id) { return document.getElementById(id); }

    function _escape(v) {
        if (window.Components && Components.escapeHtml) return Components.escapeHtml(String(v == null ? '' : v));
        return String(v == null ? '' : v).replace(/[&<>"']/g, function (c) {
            return ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c];
        });
    }

    function _fmtBytes(n) {
        n = Number(n) || 0;
        if (n >= 1e12) return (n / 1e12).toFixed(1) + ' TB';
        if (n >= 1e9) return (n / 1e9).toFixed(1) + ' GB';
        if (n >= 1e6) return (n / 1e6).toFixed(1) + ' MB';
        if (n >= 1e3) return (n / 1e3).toFixed(0) + ' KB';
        return n + ' B';
    }

    function _badge(label, cls) {
        return '<span class="lua-badge ' + (cls || '') + '">' + _escape(label) + '</span>';
    }

    function _render() {
        var list = _$('lua-managed-list');
        var empty = _$('lua-managed-empty');
        var countEl = _$('lua-managed-count');
        if (!list) return;

        var filter = (_search || '').trim().toLowerCase();
        var items = _items.filter(function (it) {
            if (!filter) return true;
            return String(it.name || '').toLowerCase().indexOf(filter) !== -1
                || String(it.app_id || '').indexOf(filter) !== -1;
        });

        if (countEl) {
            var total = _items.length;
            countEl.textContent = total + ' imported Lua' + (total === 1 ? '' : 's')
                + (filter ? ' (' + items.length + ' shown)' : '');
        }
        if (!items.length) {
            list.innerHTML = '';
            if (empty) {
                empty.classList.remove('hidden');
                var p = empty.querySelector('p');
                if (p) {
                    p.textContent = _items.length
                        ? 'No imported Luas match your search.'
                        : 'No imported Luas yet. Drop a .lua or archive above to import one.';
                }
            }
            return;
        }
        if (empty) empty.classList.add('hidden');

        var html = '';
        items.forEach(function (it) {
            var appId = _escape(it.app_id);
            var name = _escape(it.name || ('App ' + it.app_id));
            var badges = '';
            if (it.has_saved_lua) badges += _badge('saved_lua', 'lua-badge-saved');
            if (it.has_stplug_lua) badges += _badge('stplug-in', 'lua-badge-stplug');
            if (it.in_slssteam) badges += _badge('SLSsteam', 'lua-badge-sls');
            if (it.has_acf) badges += _badge('Library ACF', 'lua-badge-acf');
            if (it.has_game_files) badges += _badge('Files installed', 'lua-badge-installed');
            if (!it.has_saved_lua && !it.has_stplug_lua && it.in_slssteam) {
                badges += _badge('stale SLSsteam entry', 'lua-badge-warn');
            }
            var meta = [];
            if (it.depot_count) meta.push(it.depot_count + ' depot' + (it.depot_count === 1 ? '' : 's'));
            if (it.key_count) meta.push(it.key_count + ' key' + (it.key_count === 1 ? '' : 's'));
            if (it.manifest_count) meta.push(it.manifests_ready + '/' + it.manifest_count + ' manifests ready');
            if (it.has_acf && it.size_on_disk) meta.push(_fmtBytes(it.size_on_disk));
            if (it.buildid && it.buildid !== '0') meta.push('build ' + it.buildid);
            var pathLine = it.lua_path ? '<div class="lua-item-path" title="' + _escape(it.lua_path) + '">' + _escape(it.lua_path) + '</div>' : '';
            var actions = '';
            if (it.lua_path) {
                actions += '<button class="btn btn-sm" data-lua-action="reapply" data-appid="' + appId + '" data-tooltip="Re-install this Lua into Steam and re-register its keys">Re-apply</button>';
            }
            actions += '<button class="btn btn-sm btn-danger" data-lua-action="remove" data-appid="' + appId + '" data-tooltip="Remove this Lua cleanly from Steam">Remove</button>';

            html += '<div class="lua-managed-item" data-appid="' + appId + '">'
                + '<div class="lua-item-main">'
                + '<div class="lua-item-title">' + name + ' <span class="lua-item-id">App ' + appId + '</span></div>'
                + '<div class="lua-item-meta">' + (meta.length ? _escape(meta.join(' · ')) : 'Registered Lua entry') + '</div>'
                + pathLine
                + '</div>'
                + '<div class="lua-item-side">'
                + '<div class="lua-item-badges">' + badges + '</div>'
                + '<div class="lua-item-actions">' + actions + '</div>'
                + '</div>'
                + '</div>';
        });
        list.innerHTML = html;
    }

    function refresh() {
        var list = _$('lua-managed-list');
        var countEl = _$('lua-managed-count');
        var empty = _$('lua-managed-empty');
        if (countEl) countEl.textContent = 'Scanning imported Luas...';
        if (empty) empty.classList.add('hidden');
        if (list && !_items.length) {
            list.innerHTML = '<div class="lua-loading">Loading imported Luas...</div>';
        }
        if (window.Bridge && Bridge.callSync) {
            Bridge.callSync('list_managed_luas', function (json) {
                var data = null;
                try { data = JSON.parse(json || '{}'); } catch (e) { data = null; }
                if (!data || !data.ok) {
                    _items = [];
                    if (countEl) countEl.textContent = 'Scan failed';
                    if (list) list.innerHTML = '';
                    if (empty) {
                        empty.classList.remove('hidden');
                        var p = empty.querySelector('p');
                        if (p) p.textContent = (data && data.error) ? data.error : 'Failed to scan imported Luas.';
                    }
                    return;
                }
                _items = data.items || [];
                _render();
            });
        }
    }

    function _openRemoveModal(item) {
        _pendingRemove = item;
        var nameEl = _$('lua-remove-name');
        if (nameEl) {
            nameEl.textContent = (item.name && item.name !== ('App ' + item.app_id))
                ? (item.name + ' (App ' + item.app_id + ')')
                : ('App ' + item.app_id);
        }
        if (window.Components && Components.showModal) Components.showModal('lua-remove-modal');
    }

    function _doRemove(mode) {
        if (!_pendingRemove) return;
        var appId = String(_pendingRemove.app_id);
        var gamePath = _pendingRemove.game_path || '';
        _pendingRemove = null;
        if (window.Components && Components.hideModal) Components.hideModal('lua-remove-modal');
        if (window.Components && Components.showToast) {
            Components.showToast('info', mode === 'full' ? 'Removing game and files...' : 'Removing Lua from Steam...');
        }
        Bridge.call('remove_managed_lua', appId, mode, gamePath);
    }

    function _wire() {
        if (_initialized) return;
        _initialized = true;

        var search = _$('lua-managed-search');
        if (search) {
            search.addEventListener('input', function () {
                _search = this.value || '';
                _render();
            });
        }
        var refreshBtn = _$('lua-managed-refresh');
        if (refreshBtn) {
            refreshBtn.addEventListener('click', function () { refresh(); });
        }
        var list = _$('lua-managed-list');
        if (list) {
            list.addEventListener('click', function (e) {
                var btn = e.target.closest('[data-lua-action]');
                if (!btn) return;
                var appId = btn.dataset.appid;
                var action = btn.dataset.luaAction;
                var item = _items.find(function (it) { return String(it.app_id) === String(appId); }) || { app_id: appId, name: 'App ' + appId };
                if (action === 'remove') {
                    _openRemoveModal(item);
                } else if (action === 'reapply') {
                    btn.disabled = true;
                    btn.textContent = 'Applying...';
                    if (window.Components && Components.showToast) {
                        Components.showToast('info', 'Re-applying Lua for App ' + appId + '...');
                    }
                    Bridge.call('reapply_managed_lua', String(appId));
                }
            });
        }

        var removeSteam = _$('lua-remove-steam');
        if (removeSteam) removeSteam.addEventListener('click', function () { _doRemove('library'); });
        var removeFull = _$('lua-remove-full');
        if (removeFull) removeFull.addEventListener('click', function () { _doRemove('full'); });
        ['lua-remove-cancel', 'lua-remove-cancel-footer'].forEach(function (id) {
            var b = _$(id);
            if (b) b.addEventListener('click', function () { _pendingRemove = null; });
        });

        if (window.Bridge && Bridge.on) {
            Bridge.on('task_finished', function (json) {
                try {
                    var data = JSON.parse(json || '{}');
                    if (data.task === 'remove_managed_lua' || data.task === 'reapply_managed_lua') {
                        refresh();
                    }
                    if (data.task === 'bulk_import' && data.success) {
                        refresh();
                    }
                } catch (e) {}
            });
        }
    }

    function init() { _wire(); }

    function onPageEnter() {
        init();
        refresh();
    }

    return {
        init: init,
        onPageEnter: onPageEnter,
        refresh: refresh
    };
})();
