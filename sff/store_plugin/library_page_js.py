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

"""Steam library-page DLC section integration script (CDP injected)."""

LIBRARY_PAGE_JS = r"""
(function () {
  'use strict';
  if (window.__steamidraLibReady) return;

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
      var id = 'lib' + (++reqSeq) + '_' + Date.now();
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
  var currentStatus = null;
  var currentJob = null;
  var lastError = null;
  var busy = false;
  var statusInFlight = false;
  var pollTimer = null;
  var scanTimer = null;
  var refreshTimer = null;
  var lastBtnState = '';

  function ensureStyle() {
    if (document.getElementById('steamidra-lib-style')) return;
    var st = document.createElement('style');
    st.id = 'steamidra-lib-style';
    st.textContent =
      '.steamidra-dlc-heading{display:flex!important;align-items:center!important;' +
      'justify-content:space-between!important;width:100%!important;gap:8px!important;' +
      'box-sizing:border-box!important;}' +
      '.steamidra-dlc-btn{display:inline-flex!important;align-items:center;justify-content:center;' +
      'gap:5px;height:26px!important;line-height:26px!important;padding:0 9px!important;margin:0 0 0 auto!important;' +
      'width:auto!important;max-width:100%!important;box-sizing:border-box!important;' +
      'border-radius:2px!important;border:1px solid rgba(255,255,255,.14)!important;' +
      'background:rgba(255,255,255,.075)!important;color:#c7d5e0!important;' +
      'font-family:"Motiva Sans",Arial,sans-serif!important;font-size:11px!important;font-weight:500!important;' +
      'white-space:nowrap!important;cursor:pointer!important;vertical-align:middle!important;' +
      'transition:background .12s ease,border-color .12s ease,color .12s ease!important;}' +
      '.steamidra-dlc-btn:hover{background:rgba(255,255,255,.14)!important;' +
      'border-color:rgba(255,255,255,.24)!important;color:#e6eef5!important;}' +
      '.steamidra-dlc-btn.steamidra-dlc-primary{border-color:rgba(102,192,244,.45)!important;' +
      'color:#9bd8ff!important;background:rgba(102,192,244,.10)!important;}' +
      '.steamidra-dlc-btn.steamidra-dlc-primary:hover{background:rgba(102,192,244,.20)!important;' +
      'border-color:rgba(102,192,244,.65)!important;color:#c5e9ff!important;}' +
      '.steamidra-dlc-btn.steamidra-dlc-ok{border-color:rgba(164,208,7,.35)!important;' +
      'color:#b9dc54!important;background:rgba(164,208,7,.08)!important;cursor:default!important;}' +
      '.steamidra-dlc-btn.steamidra-dlc-busy{opacity:.78!important;cursor:progress!important;}' +
      '.steamidra-dlc-btn.steamidra-dlc-error{border-color:rgba(214,92,92,.55)!important;' +
      'color:#f0a0a0!important;background:rgba(214,92,92,.12)!important;}' +
      '.steamidra-dlc-dot{width:7px;height:7px;border-radius:50%;background:#66c0f4;display:inline-block;' +
      'box-shadow:0 0 6px rgba(102,192,244,.7);}' +
      '.steamidra-dlc-btn.steamidra-dlc-ok .steamidra-dlc-dot{background:#a4d007;box-shadow:0 0 6px rgba(164,208,7,.6);}' +
      '.steamidra-dlc-btn.steamidra-dlc-error .steamidra-dlc-dot{background:#d65c5c;box-shadow:none;}' +
      '.steamidra-dlc-btn.steamidra-dlc-busy .steamidra-dlc-dot{animation:steamidraPulse 1s ease-in-out infinite;}' +
      '@keyframes steamidraPulse{0%,100%{opacity:.35}50%{opacity:1}}';
    (document.head || document.documentElement).appendChild(st);
  }

  function extractAppIdFromSrc(src) {
    if (!src) return null;
    var m = String(src).match(/\/assets\/(\d+)\//i);
    return m ? m[1] : null;
  }

  function getLibraryAppId() {
    // Steam library hero logo image has /assets/<appid>/.../logo.png
    var logo = document.querySelector('img[src*="/assets/"][src*="/logo.png"]');
    if (logo) {
      var id = extractAppIdFromSrc(logo.getAttribute('src') || logo.src);
      if (id) return id;
    }
    // Fallback: largest visible asset image in the top hero region.
    var bestId = null;
    var bestArea = 0;
    var imgs = document.querySelectorAll('img[src*="/assets/"]');
    for (var i = 0; i < imgs.length; i++) {
      var img = imgs[i];
      var r = img.getBoundingClientRect();
      if (!r.width || !r.height) continue;
      var src = img.getAttribute('src') || img.src || '';
      // Skip tiny icons and DLC card headers in the lower page.
      if (r.width < 120 || r.height < 60) continue;
      if (r.top > 520) continue;
      var area = r.width * r.height;
      if (area > bestArea) {
        var cid = extractAppIdFromSrc(src);
        if (cid) {
          bestArea = area;
          bestId = cid;
        }
      }
    }
    if (bestId) return bestId;
    // Last resort: any logo-ish image.
    var anyLogo = document.querySelector('img[src*="/logo."]');
    if (anyLogo) return extractAppIdFromSrc(anyLogo.getAttribute('src') || anyLogo.src);
    return null;
  }

  function findDlcActionRow() {
    var buttons = document.querySelectorAll('button');
    var manageBtn = null;
    var viewBtn = null;
    for (var i = 0; i < buttons.length; i++) {
      var b = buttons[i];
      var r = b.getBoundingClientRect();
      if (!r.width || !r.height) continue;
      var t = (b.textContent || '').trim();
      if (/^Manage My .*DLC/i.test(t)) {
        manageBtn = b;
        break;
      }
      if (/^View DLC In Store/i.test(t)) viewBtn = b;
    }
    var anchor = manageBtn || viewBtn;
    if (anchor && anchor.parentElement) {
      var region = anchor.closest('[role="region"]') || anchor.parentElement.parentElement;
      var heading = null;
      if (region) {
        heading = region.querySelector('h2');
        if (!heading) {
          var candidates = region.querySelectorAll('div, span');
          for (var ci = 0; ci < candidates.length; ci++) {
            var c = candidates[ci];
            if (c.children.length === 0 && (c.textContent || '').trim() === 'DLC') {
              var parent = c.parentElement;
              heading = (parent && parent.parentElement && parent.parentElement.tagName === 'H2')
                ? parent.parentElement
                : parent;
              break;
            }
          }
        }
      }
      return {
        row: anchor.parentElement,
        anchor: anchor,
        region: region || anchor.parentElement,
        heading: heading || region || anchor.parentElement
      };
    }
    return null;
  }

  function removeButton() {
    var old = document.querySelectorAll('.steamidra-dlc-wrap, .steamidra-dlc-btn');
    for (var i = 0; i < old.length; i++) {
      try { old[i].remove(); } catch (e) {}
    }
  }

  function providerShort(status) {
    if (!status || !status.providers) return '';
    var st = status.providers;
    var parts = [];
    function one(label, p) {
      if (!p) return label + ': checking';
      if (!p.configured) return label + ': no key';
      if (!p.ok) {
        if (p.code === 'network_error') return label + ': offline';
        if (p.code === 'invalid_key') return label + ': invalid key';
        if (p.code === 'rate_limited') return label + ': rate limited';
        return label + ': unavailable';
      }
      if (p.tier === 'premium') return label + ' Premium ∞';
      if (p.remaining !== null && p.remaining !== undefined && p.daily_limit !== null && p.daily_limit !== undefined) {
        return label + ' ' + p.remaining + '/' + p.daily_limit;
      }
      if (p.tier) return label + ' ' + p.tier;
      return label + ' ready';
    }
    parts.push(one('Hubcap', st.hubcap));
    parts.push(one('Ryuu', st.ryuu));
    return parts.join(' · ');
  }

  function buildTooltip(status) {
    var lines = [];
    if (status && status.dlc) {
      var dlc = status.dlc;
      if (dlc.entries && dlc.entries.length) {
        var missing = dlc.entries.filter(function (e) { return !e.added; });
        if (missing.length) {
          lines.push('Missing: ' + missing.map(function (e) {
            return e.name + ' (' + e.app_id + ')';
          }).join(', '));
        }
        var added = dlc.entries.filter(function (e) { return e.added; });
        if (added.length) {
          var dCount = added.filter(function (e) { return !e.is_music && e.type !== 'music'; }).length;
          var mCount = added.length - dCount;
          var summaryBits = [];
          if (dCount) summaryBits.push(dCount + ' DLC');
          if (mCount) summaryBits.push(mCount + ' soundtrack' + (mCount === 1 ? '' : 's'));
          lines.push(
            'Added content: ' + added.length + '/' + (dlc.total || added.length) +
            (summaryBits.length ? ' (' + summaryBits.join(' · ') + ')' : '')
          );
          lines.push(added.map(function (e) {
            return (e.is_music || e.type === 'music' ? '♪ ' : '') +
              e.name + ' (' + e.app_id + ')' + (e.lua_path ? ' — ' + e.lua_path : '');
          }).join(', '));
        }
      }
    }
    var ps = providerShort(status);
    if (ps) lines.push(ps);
    if (status && status.provider_order && status.provider_order.length) {
      lines.push('Fallback: ' + status.provider_order.join(' → '));
    }
    if (lastError) lines.push('Last error: ' + lastError);
    return lines.join('\n');
  }

  function activeDlcJob(status, job) {
    if (job && job.appid && String(job.appid) === String(currentAppId)) return job;
    if (status && status.job && String(status.job.appid) === String(currentAppId)) return status.job;
    return null;
  }

  function jobRunning(j) {
    return !!(j && (j.state === 'queued' || j.state === 'running'));
  }

  function updateButton() {
    if (!currentAppId) return;
    var found = findDlcActionRow();
    if (!found) return;
    var dlc = currentStatus && currentStatus.dlc;
    if (!dlc || dlc.deferred || !dlc.total) {
      removeButton();
      lastBtnState = '';
      return;
    }
    ensureStyle();
    var heading = found.heading || found.region || found.row;
    heading.classList.add('steamidra-dlc-heading');
    var btn = heading.querySelector('.steamidra-dlc-btn');
    if (!btn) {
      // Remove stray copies from a previous render/card.
      var strays = document.querySelectorAll('.steamidra-dlc-btn');
      for (var si = 0; si < strays.length; si++) {
        try { strays[si].remove(); } catch (e) {}
      }
      btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'steamidra-dlc-btn';
      btn.innerHTML = '<span class="steamidra-dlc-dot"></span><span class="steamidra-dlc-label"></span>';
      btn.addEventListener('click', function (e) {
        e.preventDefault();
        e.stopPropagation();
        onDlcClick();
      });
      heading.appendChild(btn);
    }
    // Align the button's right edge with the DLC content card below the
    // heading (the card is slightly inset inside the region's padding).
    try {
      var region = found.region || heading.parentElement;
      var card = null;
      if (region && region.children) {
        for (var ci = 0; ci < region.children.length; ci++) {
          if (region.children[ci] !== heading) { card = region.children[ci]; break; }
        }
      }
      var offset = 0;
      if (card) {
        var hr = heading.getBoundingClientRect();
        var cr = card.getBoundingClientRect();
        if (hr.width > 0 && cr.width > 0) offset = Math.max(0, Math.round(hr.right - cr.right));
      }
      btn.style.setProperty('margin-right', offset + 'px', 'important');
    } catch (e) {
      btn.style.setProperty('margin-right', '10px', 'important');
    }
    var labelEl = btn.querySelector('.steamidra-dlc-label');
    var label = 'Add DLC Via SteaMidra (' + dlc.missing_count + ')';
    var cls = 'steamidra-dlc-btn steamidra-dlc-primary';
    var job = activeDlcJob(currentStatus, currentJob);
    var running = jobRunning(job);
    var failed = !running && (lastError || (job && job.state === 'error'));
    if (running) {
      var pct = job && typeof job.progress === 'number' && job.progress > 0
        ? ' ' + Math.min(100, Math.round(job.progress)) + '%'
        : '';
      label = 'Adding DLC…' + pct;
      cls = 'steamidra-dlc-btn steamidra-dlc-busy';
    } else if (failed) {
      label = 'Retry DLC (' + dlc.missing_count + ')';
      cls = 'steamidra-dlc-btn steamidra-dlc-error';
    } else if (dlc.missing_count > 0) {
      label = 'Add DLC Via SteaMidra (' + dlc.missing_count + ')';
      cls = 'steamidra-dlc-btn steamidra-dlc-primary';
    } else {
      label = 'DLC Added ✓ (' + (dlc.total || 0) + ')';
      cls = 'steamidra-dlc-btn steamidra-dlc-ok';
    }
    if (labelEl) labelEl.textContent = label;
    btn.className = cls;
    btn.title = buildTooltip(currentStatus);
    btn.disabled = running || (!failed && dlc.missing_count === 0);
    btn.style.pointerEvents = btn.disabled ? 'none' : '';
    btn.setAttribute('data-steamidra-appid', currentAppId || '');
    lastBtnState = label + '|' + cls + '|' + btn.title;
  }

  function stopPoll() {
    if (pollTimer) {
      clearTimeout(pollTimer);
      pollTimer = null;
    }
  }

  function schedulePoll(ms) {
    stopPoll();
    pollTimer = setTimeout(refreshJob, ms || 900);
  }

  function refreshJob() {
    if (!currentAppId) return;
    rpc('job', { appid: currentAppId }).then(function (resp) {
      if (!currentAppId) return;
      if (resp && resp.ok) {
        currentJob = resp.job || null;
        if (currentJob && currentJob.state === 'error') {
          lastError = currentJob.message || 'DLC add failed';
        } else if (currentJob && currentJob.state === 'done') {
          lastError = null;
        }
        updateButton();
        if (jobRunning(currentJob)) {
          schedulePoll(900);
        } else {
          stopPoll();
          refreshStatus(false);
        }
      } else {
        schedulePoll(1800);
      }
    }).catch(function () { schedulePoll(1800); });
  }

  function refreshStatus(force) {
    if (!currentAppId || statusInFlight) return;
    statusInFlight = true;
    var appid = currentAppId;
    rpc('dlc_status', { appid: appid, force: !!force }).then(function (resp) {
      statusInFlight = false;
      if (String(appid) !== String(currentAppId)) return;
      if (!resp || !resp.ok) {
        lastError = (resp && (resp.error || resp.message)) || 'SteaMidra unavailable';
        updateButton();
        return;
      }
      currentStatus = resp;
      if (resp.job) currentJob = resp.job;
      if (currentJob && currentJob.state === 'error') {
        if (!lastError) lastError = currentJob.message || 'DLC add failed';
      } else if (currentJob && currentJob.state === 'done') {
        lastError = null;
      }
      updateButton();
      if (jobRunning(activeDlcJob(currentStatus, currentJob))) {
        schedulePoll(900);
      } else {
        stopPoll();
      }
    }).catch(function () {
      statusInFlight = false;
      lastError = 'SteaMidra connection error';
      updateButton();
    });
  }

  function onDlcClick() {
    if (!currentAppId || busy) return;
    var job = activeDlcJob(currentStatus, currentJob);
    if (jobRunning(job)) return;
    var dlc = currentStatus && currentStatus.dlc;
    if (!dlc || !dlc.missing_count) return;
    busy = true;
    lastError = null;
    var appid = currentAppId;
    rpc('add_dlc', { appid: appid, source: 'auto', force: true }).then(function (resp) {
      busy = false;
      if (!resp || !resp.ok) {
        lastError = (resp && (resp.error || resp.message)) || 'Could not start DLC add';
        updateButton();
        return;
      }
      if (resp.job) currentJob = resp.job;
      if (resp.already_running && resp.job) currentJob = resp.job;
      updateButton();
      if (resp.job) schedulePoll(700);
    }).catch(function () {
      busy = false;
      lastError = 'Could not contact SteaMidra';
      updateButton();
    });
  }

  function scan() {
    try {
      var appid = getLibraryAppId();
      if (!appid) {
        if (currentAppId) {
          currentAppId = null;
          currentStatus = null;
          currentJob = null;
          lastError = null;
          removeButton();
          stopPoll();
        }
        return;
      }
      if (appid !== currentAppId) {
        currentAppId = appid;
        currentStatus = null;
        currentJob = null;
        lastError = null;
        busy = false;
        statusInFlight = false;
        removeButton();
        stopPoll();
        refreshStatus(false);
        return;
      }
      var row = findDlcActionRow();
      if (!row) {
        removeButton();
        return;
      }
      if (!currentStatus && !statusInFlight) {
        refreshStatus(false);
      } else {
        updateButton();
      }
    } catch (e) {
      // ignore SteamUI DOM churn
    }
  }

  window.__steamidraLibReady = true;
  scanTimer = setInterval(scan, 600);
  window.addEventListener('popstate', function () { setTimeout(scan, 100); });
})();
"""
