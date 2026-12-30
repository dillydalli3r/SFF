## 2.7.4

### Fixed

* **Local imports now register with SLSsteam only after files + ACF are ready** — a running Steam client hot-adds the game as already installed instead of showing Install and wiping the ACF with a zero-depot update.
* **Windows/Proton depots keep their executables** — the Linux download filter no longer strips `.exe`/`.dll` files from Windows depots when a game has no native Linux build, fixing "Files Missing" / missing game downloads.
* **Steam auto-update support** — SLSsteam `DisableUpdates` is now off by default (same behaviour as LuaTools/SteamTools on Windows); imported games can be auto-detected and updated by Steam. ACF `buildid` is only marked latest when installed manifest IDs actually match Steam's latest ones, so older pinned imports show an update instead of being treated as current.
* **Reuse cached manifests** — manifest lookup now searches `steamapps/depotcache`, every library's `depotcache`, and staging, so post-update imports reuse manifests already downloaded by Steam instead of re-fetching them.
* **Removed the `h3adcr-b Client: …` popup** by stripping/removing headcrab's `notify-send` line from `steam.sh`, alongside the SLSsteam notification bits.
