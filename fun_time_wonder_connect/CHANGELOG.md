# Changelog — Fun Time Wonder Connect

## [0.7.0] — 2026-12-09

### Changed
- **Card matching by template matching instead of pHash + HSV histogram.** On a phone (S24 Ultra, 65 px cells in the scrcpy frame) copies of one card drifted up to 16 pHash bits apart and two hearts scored 0.67 in colour, so items were split into two types: four pots read as 2 + 2 left the only linkable pair (two pots side by side) under different type IDs, and the tool waited for a reshuffle that never came, then spent a Refresh. Raising the thresholds (16 / 0.82) still split 8 items on 5 boards, and at 14-16 with the old colour floor the wreath matched the moon.
  - `GridParser._pixel_sim()`: the central 70% of one card crop (`PIXEL_KEEP`) slid over the other's centre ± 6% (`PIXEL_SLACK`, 4 px on the phone), both ways, OpenCV `TM_CCOEFF_NORMED`; same type at ≥ `PIXEL_SIM_THRESHOLD = 0.87`.
  - Measured on 6 phone boards (scrcpy frames): copies 0.93-0.998, different cards ≤ 0.80 (burger vs pot); 0 items split and 0 types mixed, against 9 split with the old thresholds. Holes (wreath, donut) and part-covering items (banana) separate well. Same board at 16M / 4M / 1M / 500K bitrate: 0.960 / 0.787 down to 0.946 / 0.800, still 0 split.
  - Board read ~200 ms instead of ~600 ms.
  - Orphan merge and triplet fix use `pixel_sim` (floor `ORPHAN_SIM_MIN = 0.70`, was `ORPHAN_COLOR_MIN` on colour).
  - Parse debug (`d`, `--parse-debug`) and the reshuffle-timeout dump print `pixel_sim` instead of `phash_dist` / `color_sim`; a lone card's dump line shows its closest other card.
- **Taps at least 50 ms apart.** One tap in ~400 links on the phone was ignored: card 2 of a pair, sent 30 ms after card 1 (`TAP_DELAY`), with card 1 sent 47 ms after the previous pair; reshuffle waits had used up the pacing budget, so pauses between pairs had dropped to 44-47 ms (lowest 10 ms). Which gap caused it is unknown (pauses under 50 ms worked 49 times out of 50), so both now have a 50 ms floor (each adb tap adds ~90 ms over Wi-Fi): `TAP_DELAY` 0.03 → 0.05 s and a new `MIN_PAIR_PAUSE = 0.05` s. 100 ms was tried first and felt too slow (half the pauses of a 14 s game sat at the floor). `--no-pacing` still uses no pause between pairs. Phone: 10 games at a 10 s target, 0 missed taps.
- **Pacing works from the clock.** Every game ran over its target, even without a reshuffle: at 14 s, 15.2-15.3 s; at 10 s, 11.4-12.0 s. The pauses were planned once at the start from `PROCESSING_PER_PAIR` (0.26 s), but on the phone over Wi-Fi a pair takes ~0.35 s, and a reshuffle wait was taken off the planned pauses rather than off what was really left. Now each pause is worked out from the clock: goal − elapsed − pairs left × the work per pair measured in this game (elapsed minus pauses and reshuffle waits; `PROCESSING_PER_PAIR` = 0.35 s is the first guess until 3 pairs are done). The goal is the target with the per-game speed factor on the pause budget, as before. `record_reshuffle()` now only notes the wait. The start line shows the goal (`goal 13.4s`), each pause line the measured work (`work/pair=352ms`). Simulated: without a reshuffle the game lands on its goal at 0.28, 0.35 or 0.42 s per pair.

### Fixed
- **False "Reshuffle detected" at every dead end.** On "No pairs" the reshuffle wait compared new frames with the frame of the *last full board read*, from before every pair cleared since, so the first poll (board_diff ~15-20) reported those cleared cards as a reshuffle, re-read the unchanged board, found no pairs again and waited a second time. The baseline is now a fresh frame (one pair clearing changes the grid by only ~1.7, threshold 8). Phone, 5 games: each dead end is one stall and one read, real reshuffle seen 2.6 s after "No pairs" (before: two stalls per dead end, 1-1.6 s after a wasted re-read).
- **Reshuffle missed with few cards left.** The game reshuffled 2.6 s after "No pairs" with 12 cards left, but the grid changed by only 6.2, under the fixed threshold of 8.0, so the tool waited 4 s and spent a Refresh for nothing (one 14 s game took 19.1 s). Over 29 waits on the phone a reshuffle changed the grid by ~0.5-0.65 per card left (6.2 with 12 cards, 28 with 46), while the noise while waiting stayed under ~4. The threshold is now 0.3 per card left (`RESHUFFLE_DIFF_PER_CARD`), between 2.0 (`RESHUFFLE_DIFF_MIN`) and 8.0 (`RESHUFFLE_DIFF_THRESHOLD`); a full board keeps 8.0. The wait prints it: `[reshuffle] 12 cards left -> board_diff threshold 3.6`.

### Removed
- `HASH_THRESHOLD`, `COLOR_SIM_THRESHOLD`, `ORPHAN_COLOR_MIN`, `GridParser._phash` / `_color_hist` / `_center_crop`; `imagehash` dependency (requirements.txt). The HSV histogram stays for empty-cell detection.

---

## [0.6.1] — 2026-11-18

### Changed
- **scrcpy capture whenever scrcpy is found** (config `exe`, else PATH), unless `--adb` — `main.py` and the `setup.py` calibration used to need a `"scrcpy"` section in `common/config.json`, and silently used adb screencap without one. Shared with Vvanna Quiz via `common/lm_adb.py` `open_capture()`.
- **Shared code moved to `common/`** (no behaviour change): config files and device profiles, the common command-line options, `setup.py` device registration now come from `common/lm_tool.py` / `common/lm_adb.py`, shared with Vvanna Quiz; region taps use lib-utils `AdbUtils.tap_in_fraction_region()`. `config.json` is read and written with lib-utils `read_json_file` / `write_json_file` (UTF-8, final newline). `ADB_PATH` constant removed (use `--adb-path`).
- `setup.py` calibration uses `GridParser`'s cell crop and histogram from `main.py` instead of its own copies (same values); `GridParser._color_hist` reuses `_empty_hist_compute`.

---

## [0.6.0] — 2026-11-17

### Added
- **Target game time in the main menu** — `t  Target time: 14.0s  (full board ~12.9-14.6s)`: enter a new target in seconds; the menu shows the full-board finish window it gives (pause budget × the per-game speed factor, before reshuffle waits). Saved in `config.json` as `"pacing": {"target": ...}`; default 14 s. Below ~6.2 s (pure processing time for 24 pairs) there are no pauses. Ignored with `--no-pacing`
- `PacingController.DEFAULT_TARGET`, `PROCESSING_PER_PAIR`, `SPEED_RANGE` constants and `expected_range(target, pairs=24)`; `[pacing]` start line prints the target

### Fixed
- **`--debug` without `-s` tapped for real**: it opened the menu, and "Start game" ignored the flag, playing a normal game. Now the menu run honours `--debug`: it parses the live board, saves `screenshot_debug_connect.png` and stops before any tap
- Game start crashed on OpenCV 5 (`compareHist` assert) when `config.json` had a calibrated empty-cell histogram: OpenCV 5 `calcHist` returns `(bins,)`, the loaded histogram was `(bins, 1)` (commit `a719c71`)
- `PacingController` docstring described ±25% jitter and a 10-18 s target; now matches the code (±3% jitter, per-game speed factor)

---

## [0.5.0] — 2026-06-23

### Added
- **Common scrcpy config** — exe/bitrate now stored in `common/config.json` via `setup_scrcpy()` from `common.lm_adb`; no longer duplicated per plugin
- `setup.py` calls `setup_scrcpy()` on first run, skipped if already in common config; `--redo` re-prompts

### Changed
- `main.py` reads scrcpy availability from `read_common_config()` merged with plugin cfg

---

## [0.4.0] — 2026-06-22

### Added
- **`PacingController`** — human-like timing to avoid bot detection
  - Targets 14s completion (±1s/−2s tolerance) via a per-game global speed factor `random.uniform(0.857, 1.071)` drawn once at start — avoids law-of-large-numbers averaging that made per-pair jitter too consistent
  - Small per-pair jitter (`±3%`) on top for natural tap rhythm variation
  - Fast first 5 pairs (weight 0.4×), slow middle, fast last 6 (weight 0.6×), slow middle weight 3.0×
  - `record_reshuffle(seconds_lost)` scales down remaining delays proportionally when reshuffle eats time
  - `processing_per_pair=0.26s` calibrated from `--no-pacing` baseline run (6.2s / 24 pairs)
- **`--no-pacing`** flag — bypasses all inter-pair delays for baseline timing measurement
- **Timing summary** printed at end of each run: START, RESHUFFLE WAIT, RESUME, END timestamps
- **Interactive startup menu** — terminal controls: launch scrcpy, start game, parse debug, exit keeping or stopping scrcpy
- **Reshuffle timeout debug dump** (`_save_screenshot_debug`) — triggered only on reshuffle timeout (not normal runs):
  - Saves `debug_timeout_<ts>.png`
  - Prints per-cell hash and type ID table
  - Prints pairwise `hash_dist` + `color_sim` for every type group with OK/FAIL verdict

### Changed
- Normal-run screenshot saving disabled (`_save_screenshot` no longer called on start or post-reshuffle)
- Speed factor printed at game start: `[pacing] speed factor=X.XXX`

---

## [0.3.0] — 2026-06-22

### Added
- **scrcpy window capture** — `ScrcpyCapture` class replaces slow `adb screencap`
  - `get_scrcpy()` launches scrcpy with `--always-on-top --no-audio --window-title <name>`; waits 2s after window appears for video stream to start
  - `ScrcpyCapture.is_running()`, `.stop()`, `.launched_by_us` for lifecycle management
  - `--adb` flag forces adb screencap fallback
- **Coordinate mapping** — `_to_device(cx, cy)` converts scrcpy window pixels to device pixels for ADB tap; capture size tracked per screenshot via `_capture_size`
- **Client-area capture** — `capture_window()` uses `GetClientRect + ClientToScreen` (no DPI mode change) to exclude title bar; avoids black-frame bug from `SetProcessDpiAwareness` mid-run

### Changed
- `COLOR_SIM_THRESHOLD` lowered to `0.74` (from 0.95) to accommodate H.264 histogram compression artifacts
- `ORPHAN_COLOR_MIN` lowered to `0.70`
- `ScrcpyCapture` no longer resizes to device resolution — normalized coords work at any capture size
- `_tap_reshuffle_btn` no longer takes `ref_img` argument

---

## [0.2.0] — 2026-06-21

### Added
- **Reshuffle detection** — polls board pixel-diff after no valid pairs found; auto-taps reshuffle button on timeout (`RESHUFFLE_TIMEOUT=4.0s`)
- **Empty-cell histogram** — learned from user-specified cleared cells during `setup.py`; `scan_empty_cells()` detects pre-cleared cells at game start so partially completed games resume correctly
- Multi-device config (`config.json` keyed by device serial)

---

## [0.1.0] — 2026-06-21

### Added
- `setup.py` — guided region setup; defines grid bounding box and reshuffle button; saved per device serial in `config.json`
- `main.py` — full game automation:
  - `GridParser`: divides grid into cells, crops each card, computes perceptual hash to identify matching pairs; detects empty cells by background similarity
  - `LinkChecker`: path-finding algorithm — checks connectivity between two cells with ≤2 bends through empty cells; virtual 1-cell border allows paths outside the grid
  - `GameAssistant`: game loop — screenshot → parse grid → find valid pairs → tap in sequence → wait for animation → repeat; pauses on reshuffle detection
  - CLI args: `--debug` / `-s PATH` for annotated PNG output without tapping; `--adb-path` to override ADB location
