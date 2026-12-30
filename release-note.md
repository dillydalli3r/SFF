## 2.7.3

### Fixed

* **Lua/ZIP import recognition** — archives with multiple keyless DLC/OST App IDs (for example `3948120.zip`) now resolve to the real base game App ID instead of the first depot. Archive reading also tolerates non-UTF-8 Lua, BOMs, nested paths and Windows backslash separators.
* **Fast automatic imports** — imports no longer fall back to a 35-second Steam CM lookup or prompt for the game name; metadata now comes from cache/local catalog with a short HTTP timeout. Concurrent drops no longer hit `drain re-entered`, and the same file can be re-imported after a completed batch.
* **Linux depot selection fallback** — Windows/Proton-only games no longer import only their DLC/OST depots; the importer falls back to Windows depots when no native Linux depot exists.
* **Clean Lua removal** — removing an imported game now deletes stplug-in/saved_lua copies, SLSsteam `AdditionalApps`/`DlcData`/tokens, config.vdf depot keys, manifests, ACF and library entry (with optional game-file deletion), applying live to running Steam without a restart.
* **New Lua Manager page** — dedicated sidebar page with multi-file `.lua`/archive import, drag-and-drop, automatic processing, searchable imported-Lua list, re-apply and clean remove actions. Home also links to it.
* **Bulk Windows fix** — archives are no longer copied into `stplug-in/<appid>.lua` as ZIP binaries; the canonical Lua text is written first.
