/**
 * SteaMidra — Lua Manager page
 * Lists imported/managed Luas, all installed Steam games/apps and DLC,
 * provider search/import (Hubcap + Ryuu), quick re-apply and clean removal.
 */

window.LuaManager = (function () {
    'use strict';

    var _initialized = false;
    var _items = [];
    var _pendingRemove = null;
    var _search = '';
    var _searchResults = [];
    var _searchStatus = '';
    var _searchQuery = '';
    var _searchSource = 'auto';
    var _searchBusy = false;
    var _importing = {};
    var _expanded = {};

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

    function _kindBadge(it) {
        var kind = it.kind || 'steam_library';
        var label = it.kind_label || kind;
        return '<span class="lua-kind-badge lua-kind-' + _escape(kind) + '">' + _escape(label) + '</span>';
    }

    function _renderDlcEntries(it) {
        var entries = it.dlc_entries || [];
        if (!entries.length) return '';
        var dlcCount = 0;
        var musicCount = 0;
        var rows = entries.map(function (e) {
            var paths = e.lua_paths || [];
            var isMusic = e.is_music || e.type === 'music' || /soundtrack/i.test(e.name || '');
            if (isMusic) musicCount++; else dlcCount++;
            var luaHtml = '';
            if (paths.length) {
                luaHtml = paths.map(function (p) {
                    var base = String(p).split(/[\\/]/).pop();
                    return '<span class="lua-dlc-lua" title="' + _escape(p) + '">' + _escape(base) + '</span>';
                }).join(' ');
            } else if (e.installed) {
                luaHtml = '<span class="lua-dlc-lua" title="Installed via Steam / no managed Lua required">installed (no Lua)</span>';
            } else {
                luaHtml = '<span class="lua-dlc-lua lua-dlc-lua-missing" title="No Lua file references this DLC">no Lua</span>';
            }
            var extra = '';
            if (isMusic) extra += ' · soundtrack';
            if (e.in_slssteam) extra += ' · SLSsteam';
            if (e.installed) extra += ' · installed';
            return '<div class="lua-dlc-row">'
                + '<span class="lua-dlc-name">' + (isMusic ? '♪ ' : '') + _escape(e.name || ('DLC ' + e.app_id)) + '</span>'
                + '<span class="lua-dlc-id">App ' + _escape(e.app_id) + extra + '</span>'
                + luaHtml
                + '</div>';
        }).join('');
        var bits = [];
        if (dlcCount) bits.push(dlcCount + ' DLC');
        if (musicCount) bits.push(musicCount + ' soundtrack' + (musicCount === 1 ? '' : 's'));
        var summary = bits.length ? ' (' + bits.join(' · ') + ')' : '';
        var title = (musicCount ? 'Content' : 'DLC') + ' added / referenced via SteaMidra — '
            + entries.length + ' entr' + (entries.length === 1 ? 'y' : 'ies') + summary;
        return '<div class="lua-dlc-list">'
            + '<div class="lua-dlc-title">' + _escape(title) + '</div>'
            + rows
            + '</div>';
    }

    function _matchesFilter(it, filter) {
        if (!filter) return true;
        var hay = [it.name, it.app_id, it.kind_label, it.lua_path].join(' ').toLowerCase();
        if (hay.indexOf(filter) !== -1) return true;
        var entries = it.dlc_entries || [];
        for (var i = 0; i < entries.length; i++) {
            var e = entries[i];
            var dhay = [e.app_id, e.name].concat(e.lua_paths || []).join(' ').toLowerCase();
            if (dhay.indexOf(filter) !== -1) return true;
        }
        return false;
    }

    function _render() {
        var list = _$('lua-managed-list');
        var empty = _$('lua-managed-empty');
        var countEl = _$('lua-managed-count');
        if (!list) return;

        var filter = (_search || '').trim().toLowerCase();
        var items = _items.filter(function (it) { return _matchesFilter(it, filter); });

        if (countEl) {
            var total = _items.length;
            var imported = _items.filter(function (it) { return it.kind === 'imported'; }).length;
            var dlcItems = _items.reduce(function (acc, it) {
                return acc + ((it.dlc_entries && it.dlc_entries.length) || 0);
            }, 0);
            countEl.textContent = total + ' added Lua entr' + (total === 1 ? 'y' : 'ies')
                + ' · ' + imported + ' imported via SteaMidra'
                + ' · ' + dlcItems + ' content entr' + (dlcItems === 1 ? 'y' : 'ies')
                + (filter ? ' (' + items.length + ' shown)' : '');
        }
        if (!items.length) {
            list.innerHTML = '';
            if (empty) {
                empty.classList.remove('hidden');
                var p = empty.querySelector('p');
                if (p) {
                    p.textContent = _items.length
                        ? 'No added Lua entries match your search.'
                        : 'No SteaMidra-added Luas yet. Drop a .lua or archive above, or search the providers above.';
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
            if (!it.has_saved_lua && !it.has_stplug_lua && it.in_slssteam && it.kind !== 'dlc_added') {
                badges += _badge('SLSsteam entry', 'lua-badge-warn');
            }
            var meta = [];
            if (it.depot_count) meta.push(it.depot_count + ' depot' + (it.depot_count === 1 ? '' : 's'));
            if (it.key_count) meta.push(it.key_count + ' key' + (it.key_count === 1 ? '' : 's'));
            if (it.manifest_count) meta.push(it.manifests_ready + '/' + it.manifest_count + ' manifests ready');
            if (it.has_acf && it.size_on_disk) meta.push(_fmtBytes(it.size_on_disk));
            if (it.buildid && it.buildid !== '0') meta.push('build ' + it.buildid);
            if (!meta.length) {
                meta.push(it.kind === 'steam_library' ? 'Installed Steam library item' : 'Registered entry');
            }
            var pathLine = it.lua_path
                ? '<div class="lua-item-path" title="' + _escape(it.lua_path) + '">' + _escape(it.lua_path) + '</div>'
                : '';
            var dlcHtml = _renderDlcEntries(it);
            var entries = it.dlc_entries || [];
            var dCount = 0, mCount = 0;
            entries.forEach(function (e) {
                if (e.is_music || e.type === 'music' || /soundtrack/i.test(e.name || '')) mCount++; else dCount++;
            });
            var shortMeta = [];
            if (entries.length) {
                var bits = [];
                if (dCount) bits.push(dCount + ' DLC');
                if (mCount) bits.push(mCount + ' soundtrack' + (mCount === 1 ? '' : 's'));
                shortMeta.push(entries.length + ' content' + (bits.length ? ' (' + bits.join(' · ') + ')' : ''));
            }
            if (it.depot_count) shortMeta.push(it.depot_count + ' depot' + (it.depot_count === 1 ? '' : 's'));
            if (it.manifest_count) shortMeta.push(it.manifests_ready + '/' + it.manifest_count + ' manifests');
            if (!shortMeta.length) {
                shortMeta.push(meta[0] || 'Registered entry');
            }
            var actions = '';
            if (it.lua_path) {
                actions += '<button class="btn btn-sm" data-lua-action="reapply" data-appid="' + appId + '" data-tooltip="Re-install this Lua into Steam and re-register its keys">Re-apply</button>';
            }
            if (it.kind === 'dlc_added') {
                actions += '<button class="btn btn-sm btn-danger" data-lua-action="remove-dlc-lua" data-appid="' + appId + '" data-tooltip="Remove the DLC Lua entries added via SteaMidra, keeping the owned game and files">Remove DLC Lua</button>';
            } else {
                actions += '<button class="btn btn-sm btn-danger" data-lua-action="remove" data-appid="' + appId + '" data-tooltip="Remove this Lua cleanly from Steam">Remove</button>';
            }
            var isExpanded = !!_expanded[String(it.app_id)];
            var arrow = isExpanded ? '▾' : '▸';
            var detailsStyle = isExpanded ? '' : ' style="display:none"';
            var details = '<div class="lua-item-details"' + detailsStyle + '>'
                + '<div class="lua-item-badges">' + badges + '</div>'
                + '<div class="lua-item-meta">' + _escape(meta.join(' · ')) + '</div>'
                + pathLine
                + dlcHtml
                + '</div>';

            html += '<div class="lua-managed-item' + (isExpanded ? ' expanded' : '') + '" data-appid="' + appId + '">'
                + '<div class="lua-item-row">'
                + '<button type="button" class="lua-expand-btn" data-lua-toggle="' + appId + '" aria-expanded="' + (isExpanded ? 'true' : 'false') + '" title="Show details">' + arrow + '</button>'
                + '<div class="lua-item-main" data-lua-toggle="' + appId + '" title="Click to show/hide details">'
                + '<div class="lua-item-title">' + _kindBadge(it) + name + ' <span class="lua-item-id">App ' + appId + '</span></div>'
                + '<div class="lua-item-meta compact">' + _escape(shortMeta.join(' · ')) + '</div>'
                + '</div>'
                + '<div class="lua-item-actions">' + actions + '</div>'
                + '</div>'
                + details
                + '</div>';
        });
        list.innerHTML = html;
    }

    function refresh() {
        var list = _$('lua-managed-list');
        var countEl = _$('lua-managed-count');
        var empty = _$('lua-managed-empty');
        if (countEl) countEl.textContent = 'Scanning Steam library and Lua files...';
        if (empty) empty.classList.add('hidden');
        if (list && !_items.length) {
            list.innerHTML = '<div class="lua-loading">Loading library and Lua entries...</div>';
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
                        if (p) p.textContent = (data && data.error) ? data.error : 'Failed to scan library and Luas.';
                    }
                    return;
                }
                _items = data.items || [];
                _render();
                _requestMissingDlcNames();
            });
        }
    }

    function _requestMissingDlcNames() {
        var ids = [];
        _items.forEach(function (it) {
            (it.dlc_entries || []).forEach(function (e) {
                var name = String(e.name || '');
                if (e.app_id && /^DLC\s+\d+$/i.test(name) && ids.indexOf(String(e.app_id)) === -1) {
                    ids.push(String(e.app_id));
                }
            });
        });
        if (!ids.length || !window.Bridge || !_initialized) return;
        Bridge.call('resolve_dlc_names', JSON.stringify(ids));
    }

    function _applyDlcNames(names, types) {
        var changed = false;
        _items.forEach(function (it) {
            (it.dlc_entries || []).forEach(function (e) {
                if (names && names[String(e.app_id)]) {
                    var newName = String(names[String(e.app_id)]);
                    if (newName && newName !== e.name) {
                        e.name = newName;
                        changed = true;
                    }
                }
                if (types && types[String(e.app_id)]) {
                    var nt = String(types[String(e.app_id)]);
                    if (nt && nt !== e.type) {
                        e.type = nt;
                        e.is_music = (nt === 'music');
                        changed = true;
                    }
                }
            });
        });
        if (changed) _render();
    }

    // ── Provider search & import ────────────────────────────────────

    function _renderProviderResults() {
        var list = _$('lua-provider-search-results');
        var status = _$('lua-provider-search-status');
        if (!list) return;
        if (status) status.textContent = _searchStatus || '';
        if (!_searchResults.length) {
            list.innerHTML = '';
            return;
        }
        var html = _searchResults.map(function (g) {
            var aid = String(g.app_id || '');
            var badges = '';
            var provs = g.providers || [];
            if (provs.indexOf('hubcap') !== -1) badges += '<span class="lua-provider-badge lua-provider-badge-hubcap">Hubcap</span>';
            if (provs.indexOf('ryuu') !== -1) badges += '<span class="lua-provider-badge lua-provider-badge-ryuu">Ryuu</span>';
            if (!provs.length) badges = '<span class="lua-provider-badge lua-provider-badge-local">catalog only</span>';
            var busy = !!_importing[aid];
            var btn = '<button class="btn btn-sm btn-primary" data-import-appid="' + _escape(aid) + '"'
                + (busy || !provs.length ? ' disabled' : '')
                + ' data-tooltip="' + (provs.length ? 'Download and import this game Lua (with DLC) through the selected provider fallback chain' : 'No provider has this game right now') + '">'
                + (busy ? 'Importing…' : (provs.length ? 'Import Lua' : 'Unavailable')) + '</button>';
            return '<div class="lua-provider-result">'
                + '<div><span class="lua-provider-result-name">' + _escape(g.name || ('App ' + aid)) + '</span>'
                + '<span class="lua-provider-result-id">App ' + _escape(aid) + '</span></div>'
                + '<div class="lua-provider-result-side">' + badges + btn + '</div>'
                + '</div>';
        }).join('');
        list.innerHTML = html;
    }

    function _runProviderSearch() {
        if (_searchBusy) return;
        var input = _$('lua-provider-search-input');
        var query = input ? input.value.trim() : '';
        if (!query) {
            _searchStatus = 'Enter a game name or App ID first.';
            _renderProviderResults();
            return;
        }
        var srcSel = _$('lua-provider-search-source');
        _searchSource = srcSel ? srcSel.value : 'auto';
        _searchQuery = query;
        _searchBusy = true;
        _searchStatus = 'Searching Hubcap and Ryuu…';
        var btn = _$('lua-provider-search-btn');
        if (btn) { btn.disabled = true; btn.textContent = 'Searching…'; }
        _renderProviderResults();
        if (window.Bridge) {
            Bridge.call('search_provider_games', query, _searchSource);
        }
    }

    function _importProviderGame(appId) {
        var aid = String(appId || '');
        if (!aid || _importing[aid]) return;
        _importing[aid] = true;
        _renderProviderResults();
        if (window.Components && Components.showToast) {
            Components.showToast('info', 'Importing App ' + aid + ' via ' + (_searchSource === 'auto' ? 'auto fallback' : _searchSource) + '…');
        }
        if (window.Bridge) {
            Bridge.call('download_game_with_source', aid, _searchSource || 'auto', '0');
        }
    }

    // ── Removal / reapply ───────────────────────────────────────────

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

    function _removeDlcLua(item) {
        var appId = String(item.app_id);
        if (window.Components && Components.showConfirm) {
            Components.showConfirm(
                'Remove DLC Lua',
                'Remove the DLC Lua entries added via SteaMidra for App ' + appId + '?\n\n'
                + 'The game and its files stay in your Steam library.',
                function () {
                    if (window.Components && Components.showToast) {
                        Components.showToast('info', 'Removing DLC Lua entries...');
                    }
                    Bridge.call('remove_managed_lua', appId, 'lua', '');
                }
            );
        }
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
                if (!btn) {
                    var toggle = e.target.closest('[data-lua-toggle]');
                    if (toggle) {
                        var tid = String(toggle.dataset.luaToggle || '');
                        if (tid) {
                            _expanded[tid] = !_expanded[tid];
                            _render();
                        }
                    }
                    return;
                }
                var appId = btn.dataset.appid;
                var action = btn.dataset.luaAction;
                var item = _items.find(function (it) { return String(it.app_id) === String(appId); })
                    || { app_id: appId, name: 'App ' + appId };
                if (action === 'remove') {
                    _openRemoveModal(item);
                } else if (action === 'remove-dlc-lua') {
                    _removeDlcLua(item);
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

        var pSearchBtn = _$('lua-provider-search-btn');
        if (pSearchBtn) pSearchBtn.addEventListener('click', _runProviderSearch);
        var pSearchInput = _$('lua-provider-search-input');
        if (pSearchInput) {
            pSearchInput.addEventListener('keydown', function (e) {
                if (e.key === 'Enter') { e.preventDefault(); _runProviderSearch(); }
            });
        }
        var pSource = _$('lua-provider-search-source');
        if (pSource) pSource.addEventListener('change', function () { _searchSource = this.value || 'auto'; });
        var pResults = _$('lua-provider-search-results');
        if (pResults) {
            pResults.addEventListener('click', function (e) {
                var btn = e.target.closest('[data-import-appid]');
                if (!btn || btn.disabled) return;
                _importProviderGame(btn.dataset.importAppid);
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
                    if (data.task === 'dlc_names') {
                        _applyDlcNames(data.names || {}, data.types || {});
                    }
                    if (data.task === 'provider_search') {
                        _searchBusy = false;
                        var sbtn = _$('lua-provider-search-btn');
                        if (sbtn) { sbtn.disabled = false; sbtn.textContent = 'Search'; }
                        if (!data.ok) {
                            _searchStatus = data.error || 'Search failed';
                            _searchResults = [];
                            _renderProviderResults();
                            return;
                        }
                        _searchResults = data.games || [];
                        var hints = [];
                        if (data.providers && !data.providers.hubcap_configured && !data.providers.ryuu_configured) {
                            hints.push('no Hubcap/Ryuu key configured yet');
                        }
                        _searchStatus = _searchResults.length
                            ? _searchResults.length + ' result' + (_searchResults.length === 1 ? '' : 's') + ' for "' + (data.query || _searchQuery) + '"'
                                + (hints.length ? ' — ' + hints.join(', ') : '')
                            : 'No results for "' + (data.query || _searchQuery) + '"'
                                + (hints.length ? ' — ' + hints.join(', ') : '');
                        _renderProviderResults();
                    }
                    if (data.task === 'download_fastest') {
                        var aid = String(data.app_id || '');
                        if (aid && _importing[aid]) {
                            delete _importing[aid];
                            _renderProviderResults();
                            if (data.success) {
                                if (window.Components && Components.showToast) {
                                    Components.showToast('success', 'App ' + aid + ' imported');
                                }
                                refresh();
                            } else {
                                if (window.Components && Components.showToast) {
                                    Components.showToast('error', 'Import failed for App ' + aid);
                                }
                            }
                        }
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
