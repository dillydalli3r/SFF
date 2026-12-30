## 2.7.1

### Fixed

* Fixed importing Lua/archive files whose keyed depots come before the main app line (e.g. `5279840.zip` -> **SCRAPSCRAP** now imports as app `5279840`, not depot `5279842`).
* Local imports now consistently use the parsed base app ID for SLSsteam registration, saved Lua, Steam library entries, ACF files and update defaults.
* Existing 2.7.0 Linux SLSsteam, ACF, library and local cloud-sync fixes are included.
