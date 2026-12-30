SteaMidra 2.8.6

* Fixed incomplete installs where Linux Unity games (e.g. CRACK) were missing Managed/*.dll files: the native downloader no longer strips .dll/.exe files from manifests, and existing mismatched files are resized, verified and repaired on the next add/re-import.
* Fixed Steam launch error 51 "compatibility tool configuration failed" for newly added native Linux games by ensuring Steam's native compatibility-tool mapping for native-Linux apps and backfilling existing SteaMidra-added games on startup (explicit Proton overrides are preserved).
* Tightened DLC/manifest handling so only keyed depots are queued and DLC metadata is merged for proper OS filtering and ACF sizes.
