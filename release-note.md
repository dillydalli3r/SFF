SteaMidra 2.8.9

* Faster imports: lazy-load the 67 MB fallback depot-key database, ignore stale `setManifestid` pins in local imports, scan only selected depot manifests, hash bulk archives once, prefetch bulk metadata concurrently, and reuse cached appinfo/store details with a short negative cache.
* Store page: removed the extra gap/margin between Add to Cart and the injected SteaMidra button so the buttons sit flush, prevented inherited margins on the injected button, and cut unnecessary DOM rewrites/hidden-tab polling.
* Performance: longer store-status library cache (still invalidated after adds), persistent on-disk DLC name/type cache, one-pass manifest readiness scan in the Lua Manager, faster library folder matching, and hidden Downloads tab no longer rebuilds tables.
* Fixes: thread-safe/persistent API cache flushing, thread-safe settings loading, companion Lua detection for bulk manifest imports, consistent pin stripping/saved-Lua path for local imports, no duplicate DLC depot resolution, and DLC batch state cleanup.
