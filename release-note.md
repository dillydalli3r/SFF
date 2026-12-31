SteaMidra 2.8.8

* Fixed 0 B installs (e.g. Detroit: Become Human): depot-only adds now write the selected depots (manifest GID + size) into `InstalledDepots` while keeping the ACF Update Required. Steam verifies the expected files against disk and downloads the missing game content instead of finishing with "no changes" and 0 B.
* Local `.lua`/`.zip` imports now only prepare depot manifests/keys and write the pending ACF; importing Lua files is near-instant and Steam handles the content download.
* Lua/depot add & import tasks no longer show progress bars or meaningless percentages in Downloads — the UI shows status text only; bulk/backup/restart events stay out of Downloads, completion updates the right app row, and a single dropped Lua no longer shows an aggregate progress bar.
