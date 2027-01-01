# SteaMidra - Steam game setup and manifest tool (SFF)
# Copyright (c) 2025-2026 Midrag (https://github.com/Midrags)
#
# This file is part of SteaMidra.
#
# SteaMidra is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# SteaMidra is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with SteaMidra.  If not, see <https://www.gnu.org/licenses/>.

"""Content script injected into Steam store pages via CEF CDP.

Kept as a Python string so the PyInstaller/AppImage patch pipeline only has
to ship Python modules (no extra data-file entry in the CArchive).
"""

STORE_PAGE_JS = r"""
(function () {
  'use strict';
  if (window.__steamidraReady) return;

  var RPC_TIMEOUT_MS = 20000;
  var reqSeq = 0;
  var pending = {};
  window.__steamidraOutbox = window.__steamidraOutbox || {};

  window.__steamidraReceive = function (responses) {
    if (!responses || typeof responses !== 'object') return;
    Object.keys(responses).forEach(function (id) {
      var resolve = pending[id];
      if (resolve) {
        delete pending[id];
        resolve(responses[id]);
      }
    });
  };

  function rpc(method, params) {
    return new Promise(function (resolve) {
      var id = 'r' + (++reqSeq) + '_' + Date.now();
      var timer = setTimeout(function () {
        if (pending[id]) {
          delete pending[id];
          if (window.__steamidraOutbox) delete window.__steamidraOutbox[id];
          resolve({ ok: false, error: 'SteaMidra did not respond — is SteaMidra running?' });
        }
      }, RPC_TIMEOUT_MS);
      pending[id] = function (resp) {
        clearTimeout(timer);
        resolve(resp || { ok: false, error: 'Empty response from SteaMidra' });
      };
      (window.__steamidraOutbox || (window.__steamidraOutbox = {}))[id] = {
        id: id,
        method: method,
        params: params || {}
      };
    });
  }

  var currentAppId = null;
  var status = null;
  var job = null;
  var busy = false;
  var lastError = null;
  var rootEl = null;
  var statusEl = null;
  var buttonEl = null;
  var statusInFlight = false;
  var statusRetryTimer = null;
  var pollTimer = null;
  var lastHref = location.href;
  var lastSentPageOwned = null;
  var lastUiSig = '';

  function getAppId() {
    var m = location.pathname.match(/\/agecheck\/app\/(\d+)/i);
    if (m) return m[1];
    m = location.pathname.match(/\/app\/(\d+)/i);
    if (m) return m[1];
    m = location.pathname.match(/\/dlc\/(\d+)/i);
    if (m) return m[1];
    var input = document.querySelector('input[name="navdata_appid"]');
    if (input && /^\d+$/.test(input.value || '')) return input.value;
    return null;
  }

  function pageOwnsGame() {
    return !!document.querySelector(
      '.game_area_already_owned .ds_owned_flag, ' +
      '.game_area_already_owned .already_in_library, ' +
      '.game_area_play_stats .already_owned_actions, ' +
      '.game_area_already_owned_btn, ' +
      '.package_in_library_flag.in_own_library'
    );
  }

  function removeUi() {
    var leftovers = document.querySelectorAll('.steamidra-add-wrap');
    for (var i = 0; i < leftovers.length; i++) {
      try { leftovers[i].remove(); } catch (e) {}
    }
    rootEl = null;
    statusEl = null;
    buttonEl = null;
    lastUiSig = '';
  }

  function isBundleOrDlcSection(sec) {
    if (!sec) return true;
    if (sec.classList.contains('game_area_purchase_game_dropdown_subscription')) return true;
    if (sec.classList.contains('demo_above_purchase')) return true;
    if (sec.closest('#gameAreaDLCSection') || sec.closest('#dlc_purchase_action')) return true;
    var wrapper = sec.closest('.game_area_purchase_game_wrapper');
    if (wrapper) {
      if (wrapper.hasAttribute('data-ds-bundleid')) return true;
      if (wrapper.classList.contains('dynamic_bundle_description')) return true;
    }
    if (sec.querySelector('.bundle_label, [id^="bundle_purchase_label_"]')) return true;
    return false;
  }

  function findStandaloneSection() {
    var container = document.querySelector('#game_area_purchase');
    if (!container) return null;
    var sections = container.querySelectorAll('.game_area_purchase_game');
    for (var i = 0; i < sections.length; i++) {
      var sec = sections[i];
      if (!sec || !sec.isConnected) continue;
      if (isBundleOrDlcSection(sec)) continue;
      var cart = sec.querySelector('.btn_addtocart');
      if (!cart) continue;
      // Skip package-info-only containers (no Add to Cart / purchase control).
      var hasPurchaseControl = cart.querySelector(
        'a[href*="addToCart"], a[onclick*="addToCart"], a.btn_green_steamui, ' +
        'span[onclick*="AddFree"], a[href*="addBundleToCart"]'
      );
      var txt = (cart.textContent || '').replace(/\s+/g, ' ').trim();
      if (!hasPurchaseControl && !/Add to Cart|Pre-Purchase|Buy Now|Purchase|Add to Account/i.test(txt)) {
        continue;
      }
      // The first qualifying standalone section is the actual game purchase
      // area; later bundle/DLC/companion sections are intentionally skipped.
      return sec;
    }
    return null;
  }

  function ensureStyle() {
    if (document.getElementById('steamidra-store-style')) return;
    var st = document.createElement('style');
    st.id = 'steamidra-store-style';
    st.textContent =
      '.steamidra-add-wrap{display:inline-flex;flex-direction:column;align-items:flex-start;' +
      'vertical-align:top;margin-left:2px!important;margin-right:0!important;width:auto;height:32px;line-height:32px;text-align:left;' +
      'position:relative;z-index:2;}' +
      '.btn_addtocart:has(> .steamidra-add-wrap){gap:0!important;column-gap:0!important;font-size:0!important;}' +
      '.btn_addtocart:has(> .steamidra-add-wrap)>a{margin-right:0!important;font-size:15px!important;}' +
      '.btn_addtocart:has(> .steamidra-add-wrap)>.steamidra-add-wrap{margin-left:2px!important;font-size:15px!important;}' +
      '.steamidra-add-btn{display:inline-flex!important;align-items:center;justify-content:center;' +
      'white-space:nowrap;cursor:pointer;user-select:none;text-decoration:none!important;' +
      'height:32px!important;min-height:32px!important;line-height:32px!important;padding:0!important;' +
      'margin:0!important;' +
      'background:none!important;background-color:transparent!important;box-shadow:none!important;' +
      'border-radius:2px!important;}' +
      '.steamidra-add-btn>span{display:inline-flex!important;align-items:center;justify-content:center;' +
      'height:32px!important;line-height:32px!important;padding:0 15px!important;border-radius:2px!important;' +
      'font-family:"Motiva Sans",Arial,sans-serif!important;font-size:15px!important;font-weight:400!important;' +
      'white-space:nowrap!important;color:#d2efa9!important;' +
      'background:linear-gradient(to right,#75b022 5%,#588a1b 95%)!important;}' +
      '.steamidra-add-btn:hover>span{filter:brightness(1.12);}' +
      '.steamidra-add-btn.steamidra-busy{opacity:.82;cursor:progress;}' +
      '.steamidra-add-btn.steamidra-inlib>span{background:linear-gradient(to right,#3d8b4d 5%,#2c6e3b 95%)!important;' +
      'color:#e4f7e7!important;}' +
      '.steamidra-add-btn.steamidra-error>span{background:linear-gradient(to right,#b44a4a 5%,#823333 95%)!important;' +
      'color:#fff!important;}' +
      '.steamidra-sub{position:absolute;top:35px;left:0;font-size:10px;line-height:12px;color:#9fb3c8;' +
      'max-width:210px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;pointer-events:none;}' +
      '.steamidra-sub.steamidra-sub-warn{color:#e0b85c;}' +
      '.steamidra-sub.steamidra-sub-err{color:#ef7f7f;}' +
      '.steamidra-sub.steamidra-sub-ok{color:#7bd88f;}';
    (document.head || document.documentElement).appendChild(st);
  }

  function providerLabel(name) {
    if (name === 'hubcap') return 'Hubcap';
    if (name === 'ryuu') return 'Ryuu';
    if (name === 'oureveryday') return 'Free';
    return name;
  }

  function providerState(name, p) {
    if (!p) return { text: providerLabel(name) + ': checking', warn: true, unavailable: true };
    var label = providerLabel(name);
    if (!p.configured) {
      return { text: label + ': no key', warn: true, unavailable: true };
    }
    if (!p.ok) {
      var shortReason = 'unavailable';
      if (p.code === 'network_error') shortReason = 'offline';
      else if (p.code === 'invalid_key') shortReason = 'invalid key';
      else if (p.code === 'rate_limited') shortReason = 'rate limited';
      else if (p.code === 'no_key') shortReason = 'no key';
      return {
        text: label + ': ' + shortReason,
        warn: true,
        unavailable: true
      };
    }
    var hasQuota = p.remaining !== null && p.remaining !== undefined &&
      p.daily_limit !== null && p.daily_limit !== undefined;
    if (hasQuota) {
      var exhausted = p.remaining <= 0 || p.can_make_requests === false;
      return {
        text: label + ' ' + p.remaining + '/' + p.daily_limit,
        warn: exhausted,
        unavailable: exhausted
      };
    }
    if (p.can_make_requests === false) {
      return { text: label + ': limit reached', warn: true, unavailable: true };
    }
    if (p.tier === 'premium') {
      return { text: label + ' Premium ∞', warn: false, unavailable: false };
    }
    if (p.tier) {
      return { text: label + ' ' + p.tier, warn: false, unavailable: false };
    }
    return { text: label + ' ready', warn: false, unavailable: false };
  }

  function computeProviderSummary(st) {
    if (!st || !st.providers) {
      return { text: 'Checking providers…', cls: '' };
    }
    var parts = [];
    var anyAvailable = false;
    ['hubcap', 'ryuu'].forEach(function (name) {
      var info = providerState(name, st.providers[name]);
      parts.push(info.text);
      if (!info.unavailable) anyAvailable = true;
    });
    var order = st.provider_order || [];
    if (!anyAvailable && order.length && order[0] === 'oureveryday') {
      return {
        text: parts.join(' · ') + ' · Free fallback',
        cls: 'steamidra-sub-warn'
      };
    }
    return {
      text: parts.join(' · '),
      cls: anyAvailable ? '' : 'steamidra-sub-warn'
    };
  }

  function providerTooltip(st) {
    if (!st || !st.providers) return '';
    var lines = [];
    ['hubcap', 'ryuu'].forEach(function (name) {
      var p = st.providers[name];
      if (!p) return;
      var line = providerLabel(name) + ': ' + (p.message || p.code || 'unavailable');
      if (p.tier) line += ' [' + p.tier + ']';
      if (p.expires_at) line += ' · key expires ' + p.expires_at;
      if (p.resets_at && p.daily_limit) line += ' · resets ' + p.resets_at;
      lines.push(line);
    });
    if (st.provider_order && st.provider_order.length) {
      lines.push('Fallback order: ' + st.provider_order.map(providerLabel).join(' → '));
    }
    if (st.dlc && !st.dlc.deferred && st.dlc.total) {
      var bits = [];
      if (st.dlc.dlc_count) bits.push(st.dlc.dlc_count + ' DLC');
      if (st.dlc.music_count) bits.push(st.dlc.music_count + ' soundtrack' + (st.dlc.music_count === 1 ? '' : 's'));
      lines.push(
        'Store content: ' + (st.dlc.added_count || 0) + '/' + st.dlc.total + ' added' +
        (bits.length ? ' (' + bits.join(' · ') + ')' : '') +
        (st.dlc.missing_count ? ' · ' + st.dlc.missing_count + ' missing' : '')
      );
    }
    return lines.join('\n');
  }

  function ensureUi(section) {
    var cart = section.querySelector('.btn_addtocart');
    if (!cart) return false;
    var existing = section.querySelector('.steamidra-add-wrap');
    if (existing) {
      rootEl = existing;
      buttonEl = existing.querySelector('.steamidra-add-btn');
      statusEl = existing.querySelector('.steamidra-sub');
      if (!buttonEl) {
        try { existing.remove(); } catch (e) {}
        rootEl = null;
        statusEl = null;
        lastUiSig = '';
      } else {
        return true;
      }
    }
    ensureStyle();
    var wrap = document.createElement('span');
    wrap.className = 'steamidra-add-wrap';
    wrap.setAttribute('data-steamidra-appid', currentAppId || '');
    var btn = document.createElement('a');
    btn.className = 'steamidra-add-btn btn_green_steamui btn_medium';
    btn.setAttribute('role', 'button');
    btn.setAttribute('tabindex', '0');
    btn.href = 'javascript:void(0);';
    var labelSpan = document.createElement('span');
    labelSpan.className = 'steamidra-add-label';
    labelSpan.textContent = 'Add Via SteaMidra';
    btn.appendChild(labelSpan);
    btn.addEventListener('click', function (e) {
      e.preventDefault();
      e.stopPropagation();
      onAddClick();
    });
    btn.addEventListener('keydown', function (e) {
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        onAddClick();
      }
    });
    var sub = document.createElement('span');
    sub.className = 'steamidra-sub';
    sub.textContent = 'Checking providers…';
    wrap.appendChild(btn);
    wrap.appendChild(sub);
    // Drop trailing whitespace text inside .btn_addtocart so the gap matches
    // the 2px gap Steam uses between adjacent standalone buttons.
    while (cart.lastChild && cart.lastChild.nodeType === 3 &&
           !String(cart.lastChild.textContent || '').trim()) {
      cart.removeChild(cart.lastChild);
    }
    cart.appendChild(wrap);
    rootEl = wrap;
    buttonEl = btn;
    statusEl = sub;
    lastUiSig = '';
    return true;
  }

  function activeJob() {
    if (job && String(job.appid) === String(currentAppId)) return job;
    if (status && status.job && String(status.job.appid) === String(currentAppId)) return status.job;
    return null;
  }

  function jobRunning(j) {
    return !!(j && (j.state === 'queued' || j.state === 'running'));
  }

  function missingDlcCount() {
    return (status && status.dlc && !status.dlc.deferred && status.dlc.missing_count) || 0;
  }

  function updateUi() {
    if (!buttonEl) return;
    var j = activeJob();
    var running = jobRunning(j);
    var inLib = !!(status && status.in_library) || pageOwnsGame();
    var missingDlc = missingDlcCount();
    var dlcJob = !!(j && j.kind === 'dlc');
    var failed = !running && (lastError || (j && j.state === 'error'));

    var label = 'Add Via SteaMidra';
    var cls = 'steamidra-add-btn btn_green_steamui btn_medium';
    if (running) {
      var pct = j && typeof j.progress === 'number' && j.progress > 0
        ? ' ' + Math.min(100, Math.round(j.progress)) + '%'
        : '';
      label = (dlcJob ? 'Adding DLC via SteaMidra…' : 'Adding via SteaMidra…') + pct;
      cls += ' steamidra-busy';
    } else if (failed) {
      label = dlcJob && missingDlc ? 'Retry DLC Via SteaMidra (' + missingDlc + ')' : 'Retry Via SteaMidra';
      cls += ' steamidra-error';
    } else if (inLib && missingDlc > 0) {
      label = 'Add DLC Via SteaMidra (' + missingDlc + ')';
      cls += '';
    } else if (inLib) {
      label = 'In Library ✓';
      cls += ' steamidra-inlib';
    }

    var title = 'Add this game (with all DLC and soundtracks) to your Steam library using SteaMidra (Hubcap/Ryuu with automatic fallback).';
    if (failed) {
      title = lastError || (j && j.message) || 'Last add failed — click to retry.';
    } else if (inLib && missingDlc > 0) {
      title = 'Add the ' + missingDlc + ' missing DLC via SteaMidra (does not re-download the base game).';
    } else if (inLib) {
      var dlcNote = '';
      if (status && status.dlc && !status.dlc.deferred && status.dlc.total) {
        dlcNote = ' Store content added: ' + (status.dlc.added_count || 0) + '/' + status.dlc.total + '.';
      }
      title = 'Already in your Steam library.' + dlcNote +
        ' Click to re-download or repair via SteaMidra.';
    }

    var summary = computeProviderSummary(status);
    var subText = summary.text;
    var subCls = 'steamidra-sub' + (summary.cls ? ' ' + summary.cls : '');
    if (running) {
      subText = (j && j.message ? j.message : 'Starting…') +
        (summary.text ? ' · ' + summary.text : '');
      subCls = 'steamidra-sub';
    } else if (failed) {
      subText = lastError || (j && j.message) || 'Download failed';
      subCls = 'steamidra-sub steamidra-sub-err';
    } else if (inLib) {
      if (status && status.dlc && !status.dlc.deferred && status.dlc.total) {
        subText = (status.dlc.added_count || 0) + '/' + status.dlc.total + ' content added · ' + subText;
      }
      subCls = 'steamidra-sub steamidra-sub-ok';
    }
    var subTitle = providerTooltip(status) + (failed ? '\n' + (lastError || '') : '');
    // Skip DOM writes when nothing visible changed (the scan runs every 700ms).
    var sig = [label, cls, title, subText, subCls, subTitle, running ? '1' : '0'].join('\u0001');
    if (sig === lastUiSig && statusEl) return;
    lastUiSig = sig;

    var labelEl = buttonEl.querySelector('.steamidra-add-label');
    if (labelEl) {
      labelEl.textContent = label;
    } else {
      buttonEl.textContent = label;
    }
    buttonEl.className = cls;
    buttonEl.style.pointerEvents = running ? 'none' : '';
    buttonEl.setAttribute('aria-disabled', running ? 'true' : 'false');
    buttonEl.title = title;
    if (statusEl) {
      statusEl.textContent = subText;
      statusEl.className = subCls;
      statusEl.title = subTitle;
    }
  }

  function stopPoll() {
    if (pollTimer) {
      clearTimeout(pollTimer);
      pollTimer = null;
    }
  }

  function schedulePoll(delay) {
    stopPoll();
    pollTimer = setTimeout(refreshJob, delay || 900);
  }

  function refreshJob() {
    if (!currentAppId) return;
    rpc('job', { appid: currentAppId }).then(function (resp) {
      if (!currentAppId) return;
      if (resp && resp.ok) {
        job = resp.job || null;
        if (job && job.state === 'error') {
          lastError = job.message || 'Download failed';
        } else if (job && job.state === 'done') {
          lastError = null;
        }
        updateUi();
        if (jobRunning(job)) {
          schedulePoll(900);
        } else {
          stopPoll();
          refreshStatus(false);
        }
      } else {
        schedulePoll(2000);
      }
    }).catch(function () {
      schedulePoll(2000);
    });
  }

  function refreshStatus(force) {
    if (!currentAppId || statusInFlight) return;
    statusInFlight = true;
    var appid = currentAppId;
    var pageOwned = pageOwnsGame();
    lastSentPageOwned = pageOwned;
    rpc('status', { appid: appid, force: !!force, page_owned: pageOwned }).then(function (resp) {
      statusInFlight = false;
      if (String(appid) !== String(currentAppId)) return;
      if (!resp || !resp.ok) {
        lastError = (resp && (resp.error || resp.message)) || 'SteaMidra unavailable';
        updateUi();
        if (statusRetryTimer) clearTimeout(statusRetryTimer);
        statusRetryTimer = setTimeout(function () {
          statusRetryTimer = null;
          refreshStatus(false);
        }, 3000);
        return;
      }
      status = resp;
      if (resp.job) job = resp.job;
      if (status && status.job && status.job.state === 'error') {
        if (!lastError) lastError = status.job.message || 'Download failed';
      } else if (status && status.job && status.job.state === 'done') {
        lastError = null;
      }
      updateUi();
      if (resp.providers_loading) {
        if (statusRetryTimer) clearTimeout(statusRetryTimer);
        statusRetryTimer = setTimeout(function () {
          statusRetryTimer = null;
          refreshStatus(false);
        }, 1200);
      }
      if (jobRunning(activeJob())) {
        schedulePoll(900);
      } else {
        stopPoll();
      }
    }).catch(function (err) {
      statusInFlight = false;
      lastError = 'SteaMidra connection error';
      updateUi();
    });
  }

  function onAddClick() {
    if (!currentAppId || busy) return;
    if (jobRunning(activeJob())) return;
    busy = true;
    lastError = null;
    var appid = currentAppId;
    var inLib = !!(status && status.in_library) || pageOwnsGame();
    var missingDlc = missingDlcCount();
    var isDlcAdd = inLib && missingDlc > 0;
    updateUi();
    rpc(isDlcAdd ? 'add_dlc' : 'add', {
      appid: appid,
      source: 'auto',
      force: true,
      mode: isDlcAdd ? 'dlc' : 'download_install'
    }).then(function (resp) {
      busy = false;
      if (!resp || !resp.ok) {
        lastError = (resp && (resp.error || resp.message)) || 'Could not start download';
        updateUi();
        return;
      }
      if (resp.job) job = resp.job;
      if (resp.message && !resp.job) {
        // e.g. all DLC already added
        lastError = null;
        refreshStatus(true);
      }
      updateUi();
      if (resp.job) schedulePoll(700);
    }).catch(function () {
      busy = false;
      lastError = 'Could not contact SteaMidra';
      updateUi();
    });
  }

  function resetForApp(appid) {
    stopPoll();
    if (statusRetryTimer) {
      clearTimeout(statusRetryTimer);
      statusRetryTimer = null;
    }
    currentAppId = appid;
    status = null;
    job = null;
    lastError = null;
    busy = false;
    statusInFlight = false;
    removeUi();
    if (appid) {
      refreshStatus(false);
    }
  }

  function scan() {
    try {
      // Steam's store page can stay loaded in a background tab; skip the
      // DOM work while hidden. The visibility handler refreshes on return.
      if (document.visibilityState === 'hidden') return;
      var appid = getAppId();
      if (!appid) {
        if (currentAppId) resetForApp(null);
        return;
      }
      if (appid !== currentAppId) {
        resetForApp(appid);
      }
      var section = findStandaloneSection();
      if (!section) return;
      ensureUi(section);
      updateUi();
      // The ownership banner / play button can render after our first
      // status call. Re-query once so DLC availability picks up the owned
      // state even when the backend's local files don't know the license.
      var ownedNow = pageOwnsGame();
      if (status && !statusInFlight && lastSentPageOwned !== ownedNow) {
        refreshStatus(false);
      }
    } catch (e) {
      // Never let a store DOM quirk break other scripts on the page.
    }
  }

  function checkLocation() {
    if (document.visibilityState === 'hidden') return;
    if (location.href !== lastHref) {
      lastHref = location.href;
      scan();
    }
  }

  setInterval(scan, 700);
  setInterval(checkLocation, 300);
  setInterval(function () {
    if (currentAppId && document.visibilityState !== 'hidden') {
      refreshStatus(false);
    }
  }, 15000);
  document.addEventListener('visibilitychange', function () {
    if (document.visibilityState === 'visible' && currentAppId) {
      refreshStatus(false);
    }
  });
  window.addEventListener('popstate', function () { checkLocation(); scan(); });
  window.addEventListener('hashchange', function () { checkLocation(); scan(); });

  window.__steamidraReady = true;
  scan();
})();
"""
