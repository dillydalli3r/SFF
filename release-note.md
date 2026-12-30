## 2.8.1

* Fixed adding missing DLC on owned games (for example Risk of Rain 2): the DLC button now uses the provider Lua fallback chain to merge every missing DLC app id, depot key and manifest into the parent Lua/SLSsteam config in one pass instead of stalling on per-DLC Steam CM appinfo lookups.
* Automatic provider selection now prefers active Ryuu Premium (unlimited), then Hubcap, then the free fallback.
