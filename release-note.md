SteaMidra 2.8.5

* Fixed multi-platform games (e.g. CRACK / 4312190) showing 0 B installed: ACF InstalledDepots now only include the OS depots actually installed and each depot gets its real manifest size.
* Added Settings → "Launch on boot minimized to the system tray" using the per-user KDE/freedesktop autostart entry with a hidden `--tray` launch; tray/second-instance activation restores the window.
* Faster game/DLC adds and imports: removed the ~10s failing GitHub manifest-tree scrape from the install path, resolve current manifests from fast appinfo/local provider manifests, race manifest fallbacks with short timeouts, bound fallback waits, and update download progress continuously instead of stalling at 30%.
