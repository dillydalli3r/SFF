SteaMidra 2.8.11

* Fixed games getting stuck at 0 B after being added (e.g. JOHN GLEEP): if Steam does not start downloading the prepared depots, SteaMidra now downloads them natively and writes the finished ACF instead of leaving a 0 B stub.
* The automatic fallback covers store-page adds, local Lua/archive imports, and bulk imports.
* Base game installs now exclude DLC/demo depots that do not belong to the base app, preventing bad `InstalledDepots` entries in the ACF.
* Add tasks now show whether Steam or SteaMidra is downloading the files.
