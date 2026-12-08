# Wonder Connect — Game Rules & Tool Behavior

## Game Rules

### Board
- 8 rows × 6 columns = 48 cells total
- Cards appear in identical groups of exactly **2, 4, or 6** — never an odd count

### Linking
- Select two identical cards to link and clear them from the board
- A valid link requires a path with **at most 2 direction changes** (bends)
- Paths may extend **1 cell outside the board boundary**

### Cleared Cells
- Cleared cells stay at their exact positions permanently — they do not move
- **After reshuffle: cleared cell positions are unchanged**
- Only the remaining (uncleared) cards are reshuffled into new positions

### Reshuffle
- Game auto-reshuffles when no valid pair can be linked
- Shuffle animation takes ~3 seconds
- When the board is mostly empty, the per-pixel visual change is small — diff-based
  detection becomes unreliable because empty space dominates the grid area
- After reshuffle: same remaining cards, new positions; cleared cells stay in place

---

## Tool Behavior

Values below are the constants at the top of `main.py` (as of 2026-12-09); the code is the reference.

### Card Identification (per parse)
1. Each cell is cropped (8% border trimmed) and compared with the **first card of each type** found
   so far, in scan order (top-left to bottom-right)
2. **Template matching** (`_pixel_sim`): the central `PIXEL_KEEP=0.7` of one crop (the item, not
   the card frame) is slid over the other's centre ± `PIXEL_SLACK=0.06` of the crop size (4 px on a
   65 px phone crop), both ways round; OpenCV `TM_CCOEFF_NORMED`, best score kept
3. Score ≥ `PIXEL_SIM_THRESHOLD=0.87` → same type. Measured on the phone (6 boards, scrcpy frames):
   copies of a card 0.93–0.998, different cards at most 0.80 (burger vs pot); unchanged down to
   500K bitrate (0.946 / 0.800). Holes (wreath, donut) and items covering part of the card
   (banana) match well: the white card showing through is the same in every copy
4. Replaced pHash + HSV histogram (2026-12-09): copies drifted up to 16 hash bits apart on the
   phone's small cards and hearts scored 0.67 in colour, so items were split into two types and the
   tool waited for reshuffles that never came

### Mismatch Correction (post-parse passes)
- **Orphan merge** (singleton + singleton): two count-1 types paired by best `pixel_sim`,
  floor `ORPHAN_SIM_MIN=0.70` — skipped if below the floor
- **Triplet fix** (singleton + triplet): one misclassified cell from a count-3 type is
  reassigned to the singleton type using best `pixel_sim`, same floor
- An item can appear 2, 4 or 6 times on a board (6 seen 2026-12-09)

### Empty Cell Tracking
- `_cleared` set: cells the tool has successfully linked — always skipped in parse
- **`_cleared` is never reset on reshuffle** — cleared positions are stable
- `_empty_hist` (full-cell HSV histogram from the setup calibration, `empty_hist` in `config.json`):
  a cell with similarity ≥ `EMPTY_CELL_SIM_THRESHOLD=0.97` is treated as empty. Covers cells not in
  `_cleared`: cleared before the tool started (scanned once at game start) or not cleared by the tool

### Reshuffle Flow
1. No pairs found → start polling for reshuffle immediately
   (every `RESHUFFLE_POLL=0.5s` with scrcpy, `RESHUFFLE_POLL_ADB=3.0s` with adb screencap)
2. If the grid's mean pixel difference from a frame taken when "No pairs" was found
   > the threshold → reshuffle detected, re-parse. The threshold is 0.3 per card left
   (`RESHUFFLE_DIFF_PER_CARD`), at least 2.0 (`RESHUFFLE_DIFF_MIN`) and at most 8.0
   (`RESHUFFLE_DIFF_THRESHOLD`): a reshuffle changes the grid by ~0.5-0.65 per card left (6.2 with
   12 cards, 28 with 46), so a fixed 8.0 missed it late in a game. (The baseline is not the last board
   read's frame: the pairs cleared since then made that look like a reshuffle. One pair clearing
   changes the grid by ~1.7.)
   On the phone the game's own reshuffle shows up ~2.6 s after "No pairs"
3. If `RESHUFFLE_TIMEOUT=4.0s` (adb: `RESHUFFLE_TIMEOUT_ADB=8.0s`) passes without a large diff
   (board mostly empty) → tap the reshuffle button, wait 1 s for the animation, re-parse, and save a
   `debug_timeout_<time>.png` with a per-cell dump
4. `_cleared` is kept unchanged through all of the above
5. Time spent waiting is made up from the pacing pauses still to come (the pacing works from the clock)

### Path Finding
- Tries, in order: a straight line, the two 1-bend (L) routes, then every 2-bend route through a
  middle row, then through a middle column (Z / S / U shapes)
- Virtual border cells (row -1, row 8, col -1, col 6) are always passable
- Pairs are taken in board order (first valid pair found)

### Force-Link (last 2 cells)
- If exactly 2 occupied cells remain and no valid path exists:
  force-link them unconditionally — the game guarantees they are the last matching pair

### Tap Timing
- `TAP_DELAY=0.05s` between tapping card 1 and card 2 (and at least `MIN_PAIR_PAUSE=0.05s` between pairs); each tap lands at a random point within
  ~5 px of the cell centre
- After each pair, a pause from `PacingController` (target game time, menu `t`; see the README's
  *Pacing* section). `--no-pacing` removes the pauses
