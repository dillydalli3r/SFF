## 2.7.2

### Fixed

* **Linux local imports now download the game** using the bundled native Steam CDN downloader (with DepotDownloaderMod fallback) and select the correct Linux depots (skipping Windows/macOS depots).
* **ACF is written from the real download result** — selected Linux depot manifests, depot sizes, build ID and actual size on disk; incomplete downloads are marked Update Required instead of falsely Fully Installed.
* Local manifests are also discovered from Steam's `depotcache/` folder.
* Linux downloads restore executable permissions on launchers/scripts after install so imported games actually start.
* Includes all 2.7.0 Linux SLSsteam/ACF/library/cloud-sync fixes and 2.7.1 Lua base-app-ID fix.
