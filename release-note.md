SteaMidra 2.8.7

* Adding games and DLC to the library is now near-instant: SteaMidra only prepares the Lua, depot decryption keys and depot manifests, then marks the app update-required so Steam downloads the game files itself. No more waiting on a full game download during "Add Via SteaMidra" or DLC add.
* DLC adds reuse the known missing-DLC list, resolve depot keys locally/bundled where possible, fetch only the needed DLC depot manifests, patch the parent ACF for a pending Steam update, and skip all content downloads (including the DLC Check modal path).
* The injected store-page "Add Via SteaMidra" button now sits right next to Add to Cart with a tighter 2px gap.
* GitHub release assets now include the `.AppImage` directly alongside the Linux zip and Windows downloads.
