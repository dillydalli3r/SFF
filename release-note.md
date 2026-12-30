## 2.7.0

Linux-focused maintenance release for CachyOS / 64-bit Steam.

### Highlights

* **Fixed Linux game imports with SLSsteam** — new imports are registered in SLSsteam, manifests are staged in `depotcache`, depot keys are written to `config.vdf`, and the ACF is written to the correct Steam library.
* **Fixed install-folder / ACF mismatches** — existing folders with different punctuation (for example `JOHN_GLEEP` vs `JOHN GLEEP`) are detected and reused, keeping Steam and DepotDownloader pointed at the real game files.
* **Fixed SLSsteam + CloudRedirect local cloud sync** — `DisableCloud: no` is maintained, the `steam.sh` CloudRedirect preload survives setup repairs, and 64-bit CloudRedirect support syncs saves, achievements, and playtime through the configured local folder.
* **Updated update checks** to this fork's releases.

Full details are in `CHANGELOG.md`.
