## 2.8.3

* Removed the pinned-manifest-version prompt; SteaMidra never writes or applies manifest pins for automatic imports/DLC/updates.
* Fixed DLC missing on first store/in-app import (provider Lua DLC lines are no longer pruned by the auto manifest-override step).
* Hubcap/Ryuu daily counters now update after each import (cache invalidated on download success, 2s worker check, 30s periodic refresh, API Keys page auto-refresh).
* Lua Manager entries are now compact, collapsible rows with an arrow to expand details, Lua paths and DLC/soundtrack entries.
