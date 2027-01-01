SteaMidra 2.8.10

* Fixed the app update section end-to-end: Settings → Updates now checks GitHub asynchronously, reports up-to-date / update-available status, asks before installing, shows download progress and install status, and restarts using the proper platform updater.
* Removed the duplicate `run_game_action check_updates` call that ran the CLI updater twice and mixed CLI prompts into the web UI.
* Added a shared packaged self-update flow: Windows replaces its install after exit and relaunches; frozen Linux AppImages atomically replace themselves and relaunch, with an installer-script fallback for other Linux packages. Source checkouts now point to the release download instead of trying to apply a packaged archive.
* Startup update popup now downloads/installs on a background thread with error feedback.
* Update checks are more robust (safe GitHub request handling/timeouts, reuse release body for notes, fewer API calls).
* Release workflow/installer build: Windows builder no longer pauses interactively in CI and build jobs have a 45-minute timeout.
