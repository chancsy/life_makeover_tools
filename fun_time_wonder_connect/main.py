# Fun Time Wonder Connect — Link Card Game Assistant
#
# Dependencies:
#   pip install opencv-python numpy mss
#
# First-time setup:
#   python setup.py
#
# Usage (see README.md):
#   python main.py                       # menu, then play (scrcpy capture if found, else adb screencap)
#   python main.py --adb                 # force adb screencap (low-speed fallback)
#   python main.py --debug -s screenshot.png
#
# Note: scrcpy uses H.264/H.265 video compression. Card matching (PIXEL_SIM_THRESHOLD) was
# measured on scrcpy frames from 16M down to 500K bitrate.

import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from common.lm_adb import get_scrcpy, open_capture
from common.lm_tool import add_common_args, read_config, write_config, select_device, profile_regions

import argparse
import random
import time

import cv2
import numpy as np

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


CONFIG_PATH = os.path.join(os.path.dirname(__file__), 'config.json')


SCRCPY_WINDOW_TITLE = 'fun_time_wonder_connect'  # fixed title passed to scrcpy --window-title on launch

GRID_ROWS = 8
GRID_COLS = 6

TAP_DELAY                = 0.05  # seconds between tapping card 1 and card 2 (was 0.03)
MIN_PAIR_PAUSE           = 0.05  # shortest pause between pairs (it went down to 10 ms once reshuffle
                                  # waits used up the pacing budget). Phone 2026-12-09, ~400 links: one
                                  # card-2 tap ignored, 30 ms after card 1, which came 47 ms after the
                                  # previous pair; which gap caused it is unknown, so both are >= 50 ms
                                  # (100 ms felt too slow: half the pauses of a 14 s game sat at it).
                                  # Each adb tap adds ~90 ms over Wi-Fi on top.
LOOP_DELAY               = 0.03   # seconds after a successful link (game input processing time)
RESHUFFLE_POLL           = 0.5   # scrcpy: seconds between reshuffle polls
RESHUFFLE_TIMEOUT        = 4.0   # scrcpy: tap reshuffle button after this many seconds
RESHUFFLE_POLL_ADB       = 3.0   # adb screencap: slower poll (screencap takes ~150ms)
RESHUFFLE_TIMEOUT_ADB    = 8.0   # adb screencap: longer timeout to compensate
PIXEL_SIM_THRESHOLD      = 0.87  # min template-match score (-1..1) for two cards to be the same type.
                                  # Phone, 6 boards at scrcpy size: copies of a card 0.93-0.998, different
                                  # cards at most 0.80 (burger vs pot); 500K bitrate: 0.946 / 0.800.
                                  # Replaced pHash + HSV histogram, which split copies (pots 2+2, hearts)
PIXEL_KEEP               = 0.7   # the template is the central 70% of the card crop (the item, not the frame)
PIXEL_SLACK              = 0.06  # slide it ± 6% of the crop size (4 px at 65 px) for small misalignments
ORPHAN_SIM_MIN           = 0.70  # min pixel_sim to accept an orphan / triplet merge; skip if below
EMPTY_CELL_SIM_THRESHOLD = 0.97  # min color_sim to classify a cell as empty (vs a card)
RESHUFFLE_DIFF_THRESHOLD = 8.0   # grid mean-pixel-diff that means "reshuffled", on a fuller board
RESHUFFLE_DIFF_PER_CARD  = 0.3   # ...scaled down with the cards left: a reshuffle changes the grid by
RESHUFFLE_DIFF_MIN       = 2.0   # ~0.5-0.65 per card (phone, 29 waits: 6.2 with 12 cards, 28 with 46);
                                 # noise while waiting <= ~4 on the first poll, < 2 after

# ---------------------------------------------------------------------------
# Config helpers
# ---------------------------------------------------------------------------

def _empty_hist(profile):
    """The profile's empty-cell histogram (setup.py calibration) as cv2 arrays, or None."""
    hist = profile.get('empty_hist')
    if hist is None:
        return None
    print('  Loaded empty-cell histogram from config.')
    return [np.array(ch, dtype=np.float32).reshape(-1, 1) for ch in hist]

# ---------------------------------------------------------------------------
# Grid Parser
# ---------------------------------------------------------------------------

class GridParser:
    """
    Divides the card grid into cells and groups matching cards into type IDs by
    template matching (_pixel_sim).

    Empty cells are tracked explicitly via mark_cleared() — no colour-based
    detection.  Only cells the tool has cleared are ever treated as empty,
    so parse() is never confused by card colours that look like empty tiles.
    """

    def __init__(self, grid_region, rows, cols):
        self.grid_region = grid_region
        self.rows = rows
        self.cols = cols
        self._cleared = set()   # (r, c) cells we have successfully linked & removed
        self._empty_hist = None  # color histogram of an empty cell (learned at runtime)

    def mark_cleared(self, r1, c1, r2, c2):
        """Mark two cells as permanently empty (we just linked them)."""
        self._cleared.add((r1, c1))
        self._cleared.add((r2, c2))

    def scan_empty_cells(self, screenshot):
        """
        Scan the board once and add empty-looking cells to _cleared.
        Used when resuming a partially completed game so the tool is immediately
        aware of cells the user already linked before starting the tool.
        Requires _empty_hist to be calibrated; returns number of cells added.
        """
        if self._empty_hist is None:
            return 0
        added = 0
        for r in range(self.rows):
            for c in range(self.cols):
                if (r, c) in self._cleared:
                    continue
                crop, _ = self._cell_crop(screenshot, r, c)
                if crop.size == 0:
                    continue
                sim = self._hist_sim(self._empty_hist_compute(crop), self._empty_hist)
                if sim >= EMPTY_CELL_SIM_THRESHOLD:
                    self._cleared.add((r, c))
                    added += 1
        return added

    def _grid_px(self, img):
        h, w = img.shape[:2]
        x1p, y1p, x2p, y2p = self.grid_region
        return int(x1p * w), int(y1p * h), int(x2p * w), int(y2p * h)

    def _cell_crop(self, img, row, col):
        gx1, gy1, gx2, gy2 = self._grid_px(img)
        cell_w = (gx2 - gx1) / self.cols
        cell_h = (gy2 - gy1) / self.rows
        x1 = int(gx1 + col * cell_w)
        y1 = int(gy1 + row * cell_h)
        x2 = int(x1 + cell_w)
        y2 = int(y1 + cell_h)
        pad_x, pad_y = max(2, int(cell_w * 0.08)), max(2, int(cell_h * 0.08))
        return img[y1 + pad_y:y2 - pad_y, x1 + pad_x:x2 - pad_x], (x1, y1, x2, y2)

    def _cell_center_px(self, img, row, col):
        gx1, gy1, gx2, gy2 = self._grid_px(img)
        cell_w = (gx2 - gx1) / self.cols
        cell_h = (gy2 - gy1) / self.rows
        cx = int(gx1 + (col + 0.5) * cell_w)
        cy = int(gy1 + (row + 0.5) * cell_h)
        return cx, cy

    def _pixel_sim(self, a, b):
        """How alike two card crops are: template-match score (TM_CCOEFF_NORMED, -1..1).

        The central PIXEL_KEEP of one crop is slid over the other's centre ± PIXEL_SLACK, both ways
        round, best score kept. Copies of a card are the same sprite at the same size, so they score
        ~0.93-1.0; the card frame is left out because it is identical on every card. Colour, shape
        and holes (wreath, donut) all count, unlike pHash, which only keeps a coarse light/dark layout."""
        return max(self._match_centre(a, b), self._match_centre(b, a))

    @staticmethod
    def _match_centre(tmpl_src, target):
        h, w = tmpl_src.shape[:2]
        th, tw = max(1, int(h * PIXEL_KEEP)), max(1, int(w * PIXEL_KEEP))
        y0, x0 = (h - th) // 2, (w - tw) // 2
        s = max(1, round(min(h, w) * PIXEL_SLACK))
        tmpl = tmpl_src[y0:y0 + th, x0:x0 + tw]
        H, W = target.shape[:2]
        win = target[max(0, y0 - s):min(H, y0 + th + s), max(0, x0 - s):min(W, x0 + tw + s)]
        if win.shape[0] < th or win.shape[1] < tw:
            return -1.0
        return float(cv2.matchTemplate(win, tmpl, cv2.TM_CCOEFF_NORMED).max())

    def _empty_hist_compute(self, crop_bgr):
        """Normalized H, S, V histograms of a crop, for empty-cell detection (the full crop: empty
        cells are uniform, so the whole cell is most distinctive)."""
        hsv = cv2.cvtColor(crop_bgr, cv2.COLOR_BGR2HSV)
        hists = []
        for ch, bins in enumerate([180, 256, 256]):
            h = cv2.calcHist([hsv], [ch], None, [bins], [0, bins])
            cv2.normalize(h, h)
            hists.append(h)
        return hists

    def _hist_sim(self, h1, h2):
        # reshape b to a's shape: OpenCV 5 calcHist returns (bins,), OpenCV 4 (bins, 1); the
        # empty-cell histogram loaded from config.json must match whichever this runtime produces
        return sum(cv2.compareHist(a, b.reshape(a.shape), cv2.HISTCMP_CORREL) for a, b in zip(h1, h2)) / 3

    def _board_diff(self, img1, img2):
        """Mean pixel diff of the grid area — used for reshuffle change detection."""
        gx1, gy1, gx2, gy2 = self._grid_px(img1)
        p1 = cv2.resize(img1[gy1:gy2, gx1:gx2], (64, 64)).astype(float)
        p2 = cv2.resize(img2[gy1:gy2, gx1:gx2], (64, 64)).astype(float)
        return float(np.abs(p1 - p2).mean())

    def _parse_cells(self, screenshot):
        """
        Core cell scan: compare every non-cleared, non-empty cell with the first card of each type.
        Returns (grid, centers, reps, cell_crops) without any merge or correction passes:
        reps {type_id: crop of its first card}, cell_crops {(r,c): crop}.
        """
        centers = [[None] * self.cols for _ in range(self.rows)]
        for r in range(self.rows):
            for c in range(self.cols):
                centers[r][c] = self._cell_center_px(screenshot, r, c)

        reps       = {}   # tid -> crop of the type's first card
        cell_crops = {}   # (r,c) -> crop
        grid       = [[0] * self.cols for _ in range(self.rows)]
        next_id    = 1
        t0         = time.perf_counter()

        for r in range(self.rows):
            for c in range(self.cols):
                if (r, c) in self._cleared:
                    continue
                crop, _ = self._cell_crop(screenshot, r, c)
                if self._empty_hist is not None:
                    if self._hist_sim(self._empty_hist_compute(crop), self._empty_hist) >= EMPTY_CELL_SIM_THRESHOLD:
                        continue  # visually empty — skip before any further processing
                cell_crops[(r, c)] = crop
                matched_id = None
                for tid, rep in reps.items():
                    if self._pixel_sim(crop, rep) >= PIXEL_SIM_THRESHOLD:
                        matched_id = tid
                        break
                if matched_id is None:
                    matched_id = next_id
                    reps[matched_id] = crop
                    next_id += 1
                grid[r][c] = matched_id

        if cell_crops:
            t = time.perf_counter() - t0
            print(f'  [time] match x{len(cell_crops)}: {t*1000:5.0f} ms  ({t/len(cell_crops)*1000:.1f} ms/cell)')

        return grid, centers, reps, cell_crops

    def parse(self, screenshot):
        """
        Returns:
            grid:    2D list[rows][cols] — 0 = empty/cleared, 1+ = card type ID
            centers: 2D list[rows][cols] of (cx, cy) pixel coords
            reps:    dict {type_id: crop of its first card}

        Cleared cells (from mark_cleared) are always 0.
        All other cells are compared by _pixel_sim; identical cards share a type ID.
        """
        grid, centers, reps, cell_crops = self._parse_cells(screenshot)

        # Second pass: merge orphan singletons by best pixel similarity.
        # Game guarantees groups of 2 or 4, so any singleton must match another singleton.
        from collections import Counter
        counts = Counter(grid[r][c] for r in range(self.rows) for c in range(self.cols) if grid[r][c] != 0)
        singleton_ids = {tid for tid, n in counts.items() if n == 1}
        if singleton_ids:
            singleton_cells = [(r, c) for r in range(self.rows) for c in range(self.cols)
                               if grid[r][c] in singleton_ids]
            merged = set()
            for i, (r1, c1) in enumerate(singleton_cells):
                if (r1, c1) in merged:
                    continue
                best_sim, best_rc = -1, None
                for r2, c2 in singleton_cells[i+1:]:
                    if (r2, c2) in merged:
                        continue
                    sim = self._pixel_sim(cell_crops[(r1, c1)], cell_crops[(r2, c2)])
                    if sim > best_sim:
                        best_sim, best_rc = sim, (r2, c2)
                if best_rc and best_sim >= ORPHAN_SIM_MIN:
                    r2, c2 = best_rc
                    grid[r2][c2] = grid[r1][c1]
                    print(f'  [orphan] ({r1},{c1}) <-> ({r2},{c2}) merged (pixel_sim={best_sim:.3f})')
                    merged.add((r1, c1))
                    merged.add(best_rc)
                elif best_rc:
                    print(f'  [orphan] ({r1},{c1}) skipped — best pixel_sim={best_sim:.3f} below {ORPHAN_SIM_MIN}')
            print(f'  [orphan] total merged: {len(merged) // 2} pair(s)')

        # Third pass: singleton + triplet correction.
        # If a type has count=1 and another has count=3, one triplet cell was
        # misclassified — reassign the best-matching triplet cell to the singleton's type.
        counts = Counter(grid[r][c] for r in range(self.rows) for c in range(self.cols) if grid[r][c] != 0)
        singleton_ids = {tid for tid, n in counts.items() if n == 1}
        triplet_ids   = {tid for tid, n in counts.items() if n == 3}
        if singleton_ids and triplet_ids:
            for s_id in singleton_ids:
                s_cells = [(r, c) for r in range(self.rows) for c in range(self.cols) if grid[r][c] == s_id]
                sr, sc = s_cells[0]
                best_sim, best_rc, best_old_id = -1, None, None
                for t_id in triplet_ids:
                    for tr, tc in [(r, c) for r in range(self.rows) for c in range(self.cols) if grid[r][c] == t_id]:
                        sim = self._pixel_sim(cell_crops[(sr, sc)], cell_crops[(tr, tc)])
                        if sim > best_sim:
                            best_sim, best_rc, best_old_id = sim, (tr, tc), t_id
                if best_rc and best_sim >= ORPHAN_SIM_MIN:
                    tr, tc = best_rc
                    grid[tr][tc] = s_id
                    print(f'  [triplet-fix] ({sr},{sc}) type {s_id} <-> ({tr},{tc}) type {best_old_id} reassigned (pixel_sim={best_sim:.3f})')
                elif best_rc:
                    print(f'  [triplet-fix] ({sr},{sc}) singleton — best pixel_sim={best_sim:.3f} below {ORPHAN_SIM_MIN}, skipped')

        return grid, centers, reps

    def parse_verbose(self, screenshot):
        """
        Parse without any merge/correction passes.
        For each cell that couldn't match an existing type, logs its closest cards (pixel_sim)
        so PIXEL_SIM_THRESHOLD can be tuned.

        Returns (grid, centers, cell_crops) — raw per-cell data
        so callers can query any pair of cells directly.
        """
        from collections import Counter

        grid, centers, reps, cell_crops = self._parse_cells(screenshot)

        # Report every new-type cell with its closest candidate and why it didn't match
        print('\n  [verbose] Per-cell match details (cells that became new types):')
        for r in range(self.rows):
            for c in range(self.cols):
                if grid[r][c] == 0 or (r, c) not in cell_crops:
                    continue
                tid = grid[r][c]
                # A cell is a "new type" if no earlier type has the same ID
                # (i.e., it was the first cell to get this ID).
                # We detect this by checking if any other cell shares the same tid.
                same_type_cells = [(rr, cc) for rr in range(self.rows)
                                   for cc in range(self.cols)
                                   if grid[rr][cc] == tid and (rr, cc) != (r, c)]
                if same_type_cells:
                    continue   # matched something — not interesting
                # Singleton: show closest candidate from all other cells
                candidates = []
                for r2 in range(self.rows):
                    for c2 in range(self.cols):
                        if (r2, c2) == (r, c) or (r2, c2) not in cell_crops:
                            continue
                        sim = self._pixel_sim(cell_crops[(r, c)], cell_crops[(r2, c2)])
                        candidates.append((sim, r2, c2, grid[r2][c2]))
                candidates.sort(reverse=True)
                print(f'    ({r},{c}) type={tid}  — no match found, top candidates:')
                for sim, r2, c2, t2 in candidates[:5]:
                    flag = '  <-- above threshold vs this card (not its type\'s first card)' \
                        if sim >= PIXEL_SIM_THRESHOLD else ''
                    print(f'      vs ({r2},{c2}) type={t2}:  pixel_sim={sim:.3f}{flag}')

        counts = Counter(grid[r][c] for r in range(self.rows) for c in range(self.cols) if grid[r][c] != 0)
        singles = sum(1 for n in counts.values() if n == 1)
        pairs   = sum(1 for n in counts.values() if n == 2)
        quads   = sum(1 for n in counts.values() if n == 4)
        sixes   = sum(1 for n in counts.values() if n == 6)
        odd     = [(tid, n) for tid, n in counts.items() if n % 2 != 0]
        print(f'\n  [verbose] counts: singles={singles}  pairs={pairs}  quads={quads}  sixes={sixes}')
        if odd:
            print(f'  [verbose] odd-count types (impossible in game): {odd}')

        return grid, centers, cell_crops

# ---------------------------------------------------------------------------
# Link Checker
# ---------------------------------------------------------------------------

class LinkChecker:
    """
    Checks whether two cards can be linked with <= 2 bends through empty cells.
    The virtual grid is extended by 1 cell on all sides so paths can go outside.
    """

    def __init__(self, rows, cols):
        self.rows = rows
        self.cols = cols

    def _is_passable(self, grid, r, c, endpoint_a, endpoint_b):
        if (r, c) == endpoint_a or (r, c) == endpoint_b:
            return True
        if r < 0 or r >= self.rows or c < 0 or c >= self.cols:
            return True
        return grid[r][c] == 0

    def _line_clear(self, grid, r1, c1, r2, c2, ep_a, ep_b):
        if r1 != r2 and c1 != c2:
            return False
        if r1 == r2:
            for c in range(min(c1, c2), max(c1, c2) + 1):
                if not self._is_passable(grid, r1, c, ep_a, ep_b):
                    return False
        else:
            for r in range(min(r1, r2), max(r1, r2) + 1):
                if not self._is_passable(grid, r, c1, ep_a, ep_b):
                    return False
        return True

    def can_connect(self, grid, r1, c1, r2, c2):
        """Return True if (r1,c1) and (r2,c2) can be linked with <= 2 bends."""
        ep_a, ep_b = (r1, c1), (r2, c2)

        if self._line_clear(grid, r1, c1, r2, c2, ep_a, ep_b):
            return True

        for cr, cc in [(r1, c2), (r2, c1)]:
            if self._is_passable(grid, cr, cc, ep_a, ep_b):
                if (self._line_clear(grid, r1, c1, cr, cc, ep_a, ep_b) and
                        self._line_clear(grid, cr, cc, r2, c2, ep_a, ep_b)):
                    return True

        # Form 1: vert -> horiz -> vert
        for rmid in range(-1, self.rows + 1):
            via1, via2 = (rmid, c1), (rmid, c2)
            if (self._line_clear(grid, r1, c1, *via1, ep_a, ep_b) and
                    self._line_clear(grid, *via1, *via2, ep_a, ep_b) and
                    self._line_clear(grid, *via2, r2, c2, ep_a, ep_b)):
                return True

        # Form 2: horiz -> vert -> horiz
        for cmid in range(-1, self.cols + 1):
            via1, via2 = (r1, cmid), (r2, cmid)
            if (self._line_clear(grid, r1, c1, *via1, ep_a, ep_b) and
                    self._line_clear(grid, *via1, *via2, ep_a, ep_b) and
                    self._line_clear(grid, *via2, r2, c2, ep_a, ep_b)):
                return True

        return False

    def find_path(self, grid, r1, c1, r2, c2):
        """Return list of (r,c) waypoints for the path, or [] if none."""
        ep_a, ep_b = (r1, c1), (r2, c2)
        if self._line_clear(grid, r1, c1, r2, c2, ep_a, ep_b):
            return [(r1, c1), (r2, c2)]
        for cr, cc in [(r1, c2), (r2, c1)]:
            if self._is_passable(grid, cr, cc, ep_a, ep_b):
                if (self._line_clear(grid, r1, c1, cr, cc, ep_a, ep_b) and
                        self._line_clear(grid, cr, cc, r2, c2, ep_a, ep_b)):
                    return [(r1, c1), (cr, cc), (r2, c2)]
        for rmid in range(-1, self.rows + 1):
            via1, via2 = (rmid, c1), (rmid, c2)
            if (self._line_clear(grid, r1, c1, *via1, ep_a, ep_b) and
                    self._line_clear(grid, *via1, *via2, ep_a, ep_b) and
                    self._line_clear(grid, *via2, r2, c2, ep_a, ep_b)):
                return [(r1, c1), via1, via2, (r2, c2)]
        for cmid in range(-1, self.cols + 1):
            via1, via2 = (r1, cmid), (r2, cmid)
            if (self._line_clear(grid, r1, c1, *via1, ep_a, ep_b) and
                    self._line_clear(grid, *via1, *via2, ep_a, ep_b) and
                    self._line_clear(grid, *via2, r2, c2, ep_a, ep_b)):
                return [(r1, c1), via1, via2, (r2, c2)]
        return []

    def find_all_pairs(self, grid):
        """Return list of ((r1,c1),(r2,c2)) for all valid linkable pairs."""
        pairs = []
        cells = [(r, c) for r in range(self.rows) for c in range(self.cols)
                 if grid[r][c] != 0]
        for i, (r1, c1) in enumerate(cells):
            for r2, c2 in cells[i + 1:]:
                if grid[r1][c1] == grid[r2][c2]:
                    if self.can_connect(grid, r1, c1, r2, c2):
                        pairs.append(((r1, c1), (r2, c2)))
        return pairs

# ---------------------------------------------------------------------------
# Pacing Controller
# ---------------------------------------------------------------------------

class PacingController:
    """
    Human-like inter-pair timing to avoid bot detection.

    Strategy:
      - Pairs 1-5   : fast (getting started)
      - Pairs 6-N-6 : slow (working through the board)
      - Last 6 pairs: fast (finishing up)

    Total game time aims at `target` seconds (default 14, changeable from the
    main menu, saved in config.json), moved by one random speed factor per game
    (SPEED_RANGE, applied to the pause budget). Before each pause the controller
    looks at the clock: time left = goal - elapsed - remaining pairs x the work
    per pair measured so far in this game (PROCESSING_PER_PAIR until 3 pairs are
    done). That time is shared over the pauses still to come by weight, ±3%
    jitter. So a slow device or connection, and reshuffle waits, are made up
    from the pauses still to come. No pause is shorter than MIN_PAIR_PAUSE.
    """

    FAST_START = 5
    FAST_END   = 6
    DEFAULT_TARGET      = 14.0
    PROCESSING_PER_PAIR = 0.35            # first guess only; phone over Wi-Fi measured 0.34-0.36 s
                                          # (screenshot/parse + 2 adb taps + TAP_DELAY 0.05)
    MEASURE_AFTER       = 3               # pairs done before the measured work per pair is used
    SPEED_RANGE         = (0.857, 1.071)  # per-game factor on the pause budget

    @classmethod
    def _weights(cls, total):
        """Pause weight per pair: fast start, slow middle, fast end."""
        return [0.4 if n <= cls.FAST_START else 0.6 if n > total - cls.FAST_END else 3.0
                for n in range(1, total + 1)]

    @classmethod
    def expected_range(cls, target, pairs=24):
        """(min, max) total seconds a game of `pairs` pairs should take for `target` with the first-guess
        work per pair, before reshuffles (each pause at least MIN_PAIR_PAUSE)."""
        work = pairs * cls.PROCESSING_PER_PAIR
        budget = max(0.0, target - work)
        weights = cls._weights(pairs)
        total_w = sum(weights)
        return tuple(work + sum(max(MIN_PAIR_PAUSE, budget * w / total_w * s) for w in weights)
                     for s in cls.SPEED_RANGE)

    def __init__(self, total_pairs, target=DEFAULT_TARGET, processing_per_pair=PROCESSING_PER_PAIR,
                 start=None):
        self._total = max(1, total_pairs)
        self._pair  = 0
        self._weights_list = self._weights(self._total)
        self._work_guess = processing_per_pair
        # Global speed factor chosen once per game — drives total-time variance.
        # Per-pair jitter alone averages out over 24 pairs; this does not.
        self._speed = random.uniform(*self.SPEED_RANGE)
        budget = max(0.0, target - self._total * processing_per_pair)
        self._goal  = target + budget * (self._speed - 1.0)   # this game's total, in seconds
        self._start = time.perf_counter() if start is None else start
        self._paused = 0.0    # pauses handed out so far
        self._waited = 0.0    # reshuffle waits so far

    def record_reshuffle(self, seconds_lost):
        """Note time spent waiting for a reshuffle: it is not work, and the clock makes it up."""
        self._waited += seconds_lost
        print(f'  [pacing] reshuffle -{seconds_lost:.1f}s, made up from the pauses still to come')

    def work_per_pair(self):
        """Work per pair measured in this game (elapsed minus pauses and waits), or the first guess."""
        if self._pair < self.MEASURE_AFTER:
            return self._work_guess
        work = time.perf_counter() - self._start - self._paused - self._waited
        return max(0.0, work / self._pair)

    def next_delay(self):
        """Pause after the pair just tapped."""
        self._pair = min(self._pair + 1, self._total)
        elapsed   = time.perf_counter() - self._start
        work_left = (self._total - self._pair) * self.work_per_pair()
        time_left = self._goal - elapsed - work_left
        weights   = self._weights_list[self._pair - 1:]
        d = max(0.0, time_left) * weights[0] / sum(weights) * random.uniform(0.97, 1.03)
        d = max(MIN_PAIR_PAUSE, d)
        self._paused += d
        return d

    @property
    def pair_num(self):
        return self._pair


# ---------------------------------------------------------------------------
# Game Assistant
# ---------------------------------------------------------------------------

class GameAssistant:
    def __init__(self, adb, parser, checker, reshuffle_btn=None, capture=None, device_size=None):
        self.adb = adb
        self.parser = parser
        self.checker = checker
        self.reshuffle_btn = reshuffle_btn  # normalized (x1p,y1p,x2p,y2p) or None
        self._capture = capture or adb     # ScrcpyCapture or fallback to adb
        self._device_size = device_size    # (w, h) in device pixels — for tap coordinate mapping
        self._capture_size = None          # (w, h) of last screenshot — set by _take_screenshot
        # Use slower poll/timeout when falling back to adb screencap (capture param is None)
        self._reshuffle_poll    = RESHUFFLE_POLL    if capture else RESHUFFLE_POLL_ADB
        self._reshuffle_timeout = RESHUFFLE_TIMEOUT if capture else RESHUFFLE_TIMEOUT_ADB

    def _to_device(self, cx, cy):
        """Convert screenshot pixel coords to device pixel coords for ADB tap."""
        if self._device_size is None or self._capture_size is None:
            return cx, cy  # fallback: adb screencap is already in device pixels
        sw, sh = self._capture_size
        dw, dh = self._device_size
        return int(cx / sw * dw), int(cy / sh * dh)

    def _tap_reshuffle_btn(self):
        if self.reshuffle_btn is None:
            print('  [reshuffle] no button region configured, skipping tap.')
            return
        size = self._device_size or self._capture_size
        if not size:
            print('  [reshuffle] no size info for tap, skipping.')
            return
        self.adb.tap_in_fraction_region(self.reshuffle_btn, size)
        print('  [reshuffle] tapped reshuffle button.')

    def _tap_cell(self, centers, r, c):
        cx, cy = centers[r][c]
        cx, cy = self._to_device(cx, cy)
        self.adb.tap_in_region(cx - 10, cy - 10, cx + 10, cy + 10)

    def _cell_px(self, screenshot, r, c):
        """Pixel centre of a cell, extrapolating for virtual border positions."""
        gx1, gy1, gx2, gy2 = self.parser._grid_px(screenshot)
        cell_w = (gx2 - gx1) / self.parser.cols
        cell_h = (gy2 - gy1) / self.parser.rows
        return (int(gx1 + (c + 0.5) * cell_w),
                int(gy1 + (r + 0.5) * cell_h))

    def _save_debug_image(self, screenshot, grid, centers, pairs, chosen, screenshot_path):
        img = screenshot.copy()

        for r in range(self.parser.rows):
            for c in range(self.parser.cols):
                _, bbox = self.parser._cell_crop(screenshot, r, c)
                x1, y1, x2, y2 = bbox
                tid = grid[r][c]
                color = (60, 60, 60) if tid == 0 else (160, 160, 160)
                cv2.rectangle(img, (x1, y1), (x2, y2), color, 1)
                if tid != 0:
                    cx2_, cy2_ = (x1 + x2) // 2, (y1 + y2) // 2
                    cv2.putText(img, str(tid), (cx2_ - 6, cy2_ + 5),
                                cv2.FONT_HERSHEY_SIMPLEX, 0.4, (0, 200, 255), 1)

        for (r1, c1), (r2, c2) in pairs:
            for r, c in [(r1, c1), (r2, c2)]:
                cx, cy = centers[r][c]
                cv2.circle(img, (cx, cy), 14, (60, 180, 60), 1)

        if chosen:
            (r1, c1), (r2, c2) = chosen
            path = self.checker.find_path(grid, r1, c1, r2, c2)
            if path:
                pts = [self._cell_px(screenshot, pr, pc) for pr, pc in path]
                for i in range(len(pts) - 1):
                    cv2.line(img, pts[i], pts[i + 1], (50, 200, 50), 2)
                for pt in pts[1:-1]:
                    cv2.circle(img, pt, 5, (50, 200, 50), -1)
            for r, c in [(r1, c1), (r2, c2)]:
                cx, cy = centers[r][c]
                cv2.circle(img, (cx, cy), 20, (50, 50, 230), 3)
                cv2.line(img, (cx - 14, cy), (cx + 14, cy), (50, 50, 230), 2)
                cv2.line(img, (cx, cy - 14), (cx, cy + 14), (50, 50, 230), 2)
            path_str = ' -> '.join(str(p) for p in path) if path else 'none'
            print(f'  Path: {path_str}')

        info = [
            '[DEBUG] Wonder Connect',
            f'Valid pairs: {len(pairs)}',
            f'Chosen: {chosen}',
        ]
        y = 36
        for line in info:
            cv2.putText(img, line, (12, y), cv2.FONT_HERSHEY_SIMPLEX, 0.65, (0, 0, 0), 4)
            cv2.putText(img, line, (12, y), cv2.FONT_HERSHEY_SIMPLEX, 0.65, (255, 255, 255), 2)
            y += 28

        src = screenshot_path or 'screenshot'
        out_path = f'{os.path.splitext(src)[0]}_debug_connect.png'
        cv2.imwrite(out_path, img)
        print(f'Debug image -> {out_path}')

    def _save_screenshot(self, screenshot, grid, label):
        """Save annotated screenshot with type IDs overlaid and a timestamped label."""
        img = screenshot.copy()
        for r in range(self.parser.rows):
            for c in range(self.parser.cols):
                _, bbox = self.parser._cell_crop(screenshot, r, c)
                x1, y1, x2, y2 = bbox
                tid = grid[r][c]
                if tid != 0:
                    cx_ = (x1 + x2) // 2
                    cy_ = (y1 + y2) // 2
                    cv2.putText(img, str(tid), (cx_ - 6, cy_ + 5),
                                cv2.FONT_HERSHEY_SIMPLEX, 0.4, (0, 200, 255), 1)
        ts = time.strftime('%Y%m%d_%H%M%S')
        path = f'game_{ts}_{label}.png'
        cv2.imwrite(path, img)
        print(f'  [saved] {path}')

    def _save_screenshot_debug(self, screenshot, grid):
        """Triggered only on reshuffle timeout. Saves screenshot and dumps per-cell diagnostics."""
        ts = time.strftime('%Y%m%d_%H%M%S')
        path = f'debug_timeout_{ts}.png'
        img = screenshot.copy()
        print(f'\n═══ RESHUFFLE TIMEOUT DEBUG  {ts} ═══')
        print(f'  PIXEL_SIM_THRESHOLD={PIXEL_SIM_THRESHOLD}  ORPHAN_SIM_MIN={ORPHAN_SIM_MIN}')

        # Collect per-cell data
        cell_data = {}  # (r,c) -> (tid, crop)
        for r in range(self.parser.rows):
            for c in range(self.parser.cols):
                crop, bbox = self.parser._cell_crop(screenshot, r, c)
                x1, y1, x2, y2 = bbox
                tid = grid[r][c]
                if crop.size == 0:
                    continue
                cell_data[(r, c)] = (tid, crop)
                cx_ = (x1 + x2) // 2
                cy_ = (y1 + y2) // 2
                cv2.putText(img, str(tid), (cx_ - 6, cy_ + 5),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.4, (0, 80, 255), 1)

        # Per-type-group: pairwise pixel_sim between members, and each type's closest other card
        from collections import defaultdict
        by_type = defaultdict(list)
        for (r, c), (tid, crop) in cell_data.items():
            if tid != 0:
                by_type[tid].append(((r, c), crop))
        print(f'\n  Per-type pairwise diagnostics:')
        for tid in sorted(by_type):
            members = by_type[tid]
            if len(members) < 2:
                (ca, crop_a), = members
                best = max(((self.parser._pixel_sim(crop_a, crop_b), cb, t2)
                            for t2, ms in by_type.items() if t2 != tid for cb, crop_b in ms),
                           default=None)
                extra = f'  closest: {best[1]} type {best[2]} pixel_sim={best[0]:.3f}' if best else ''
                print(f'  type {tid:>3}: SINGLETON  {ca}{extra}')
                continue
            for i in range(len(members)):
                for j in range(i + 1, len(members)):
                    ca, crop_a = members[i]
                    cb, crop_b = members[j]
                    sim = self.parser._pixel_sim(crop_a, crop_b)
                    ok = 'OK' if sim >= PIXEL_SIM_THRESHOLD else 'FAIL'
                    print(f'  type {tid:>3}: {ca}<->{cb}  pixel_sim={sim:.3f}  [{ok}]')

        cv2.imwrite(path, img)
        print(f'\n  [saved] {path}')
        print('═══════════════════════════════════════\n')

    def _print_grid(self, grid):
        from collections import Counter
        print('  Grid (type IDs, 0=empty):')
        for r in range(self.parser.rows):
            row_str = ' '.join(f'{grid[r][c]:3d}' for c in range(self.parser.cols))
            print(f'    row {r}: {row_str}')
        counts = Counter(grid[r][c] for r in range(self.parser.rows)
                         for c in range(self.parser.cols) if grid[r][c] != 0)
        singles = sum(1 for n in counts.values() if n == 1)
        pairs   = sum(1 for n in counts.values() if n == 2)
        quads   = sum(1 for n in counts.values() if n == 4)
        sixes   = sum(1 for n in counts.values() if n == 6)
        odd     = sum(1 for n in counts.values() if n % 2 != 0)
        over6   = sum(1 for n in counts.values() if n > 6)
        print(f'  singles={singles}  pairs={pairs}  quads={quads}  sixes={sixes}  odd={odd}  >6={over6}')

    def _take_screenshot(self):
        t0 = time.perf_counter()
        img = self._capture.take_screenshot()
        print(f'  [time] screenshot: {(time.perf_counter()-t0)*1000:5.0f} ms')
        if img is not None:
            self._capture_size = (img.shape[1], img.shape[0])  # (w, h)
        return img

    def _parse(self, screenshot):
        t0 = time.perf_counter()
        grid, centers, reps = self.parser.parse(screenshot)
        print(f'  [time] parse total:{(time.perf_counter()-t0)*1000:5.0f} ms')
        return grid, centers, reps

    def run(self, debug=False, screenshot_path=None, no_pacing=False,
            pacing_target=PacingController.DEFAULT_TARGET):
        grid = None
        centers = None
        pacing = None
        game_started = False
        t_game_start = None
        timing_log = []   # list of (label, t_relative) for end-of-game summary

        while True:
            # ── Take a fresh screenshot only on first run or when requested ──
            need_fresh = grid is None

            if debug and screenshot_path:
                screenshot = cv2.imread(screenshot_path)
                if screenshot is None:
                    print(f'Cannot read {screenshot_path}')
                    break
                need_fresh = True
            elif need_fresh:
                screenshot = self._take_screenshot()
                if screenshot is None:
                    print('Screenshot failed, retrying...')
                    time.sleep(1)
                    continue

            if need_fresh:
                grid, centers, _ = self._parse(screenshot)
                if not game_started:
                    game_started = True
                    t_game_start = time.perf_counter()
                    timing_log.append(('START', 0.0))
                    occupied = sum(1 for r in range(self.parser.rows)
                                   for c in range(self.parser.cols) if grid[r][c] != 0)
                    pacing = PacingController(occupied // 2, target=pacing_target, start=t_game_start)
                    print(f'  [pacing] target={pacing_target:.1f}s  speed factor={pacing._speed:.3f}  '
                          f'(budget ×{pacing._speed:.0%}, goal {pacing._goal:.1f}s)')
                    self._print_grid(grid)

            # ── Board clear? ──
            occupied = sum(1 for r in range(self.parser.rows)
                           for c in range(self.parser.cols) if grid[r][c] != 0)
            if occupied == 0:
                t_end = time.perf_counter() - t_game_start
                timing_log.append(('END', t_end))
                print('Board cleared!')
                break

            # ── Find valid pairs ──
            t0 = time.perf_counter()
            pairs = self.checker.find_all_pairs(grid)
            print(f'  [time] find_pairs: {(time.perf_counter()-t0)*1000:5.0f} ms  '
                  f'({len(pairs)} found, {occupied} occupied cells)')

            if not pairs:
                if debug:
                    print('No valid pairs found.')
                    self._save_debug_image(screenshot, grid, centers, [], None, screenshot_path)
                    break

                # If exactly 2 cells remain they must be the last pair — force link
                if occupied == 2:
                    remaining = [(r, c) for r in range(self.parser.rows)
                                 for c in range(self.parser.cols) if grid[r][c] != 0]
                    (r1, c1), (r2, c2) = remaining
                    print(f'Force-linking last 2 cells ({r1},{c1}) <-> ({r2},{c2})  [type ids: {grid[r1][c1]}, {grid[r2][c2]}]')
                    self._tap_cell(centers, r1, c1)
                    time.sleep(TAP_DELAY)
                    self._tap_cell(centers, r2, c2)
                    d = 0.0 if no_pacing else (pacing.next_delay() if pacing else LOOP_DELAY)
                    print(f'  [pacing] pair {pacing.pair_num}/{pacing._total}  delay={d*1000:.0f}ms  '
                  f'work/pair={pacing.work_per_pair()*1000:.0f}ms')
                    time.sleep(d)
                    grid[r1][c1] = 0
                    grid[r2][c2] = 0
                    self.parser.mark_cleared(r1, c1, r2, c2)
                    continue

                self._print_grid(grid)
                print('No pairs -- waiting for reshuffle...')
                # Baseline = a fresh frame. `screenshot` is from the last full board read, before the
                # pairs cleared since then, so comparing with it reported those cleared cards as a
                # reshuffle (board_diff ~15-20), re-read the unchanged board and waited again.
                # Clearing one pair changes the grid by only ~1.7, so a clear animation still
                # running in this frame stays under the threshold, except on a nearly empty board,
                # where a false "reshuffle" only costs a re-read and a second wait.
                reshuffle_threshold = min(RESHUFFLE_DIFF_THRESHOLD,
                                          max(RESHUFFLE_DIFF_MIN, RESHUFFLE_DIFF_PER_CARD * occupied))
                print(f'  [reshuffle] {occupied} cards left -> board_diff threshold {reshuffle_threshold:.1f}')
                prev_board = self._take_screenshot()
                if prev_board is None:
                    prev_board = screenshot
                t_wait_start = time.perf_counter()
                timing_log.append((f'RESHUFFLE WAIT (pair {pacing.pair_num if pacing else "?"})',
                                   t_wait_start - t_game_start))
                while True:
                    time.sleep(self._reshuffle_poll)
                    new_board = self._take_screenshot()
                    elapsed = time.perf_counter() - t_wait_start
                    diff = self.parser._board_diff(prev_board, new_board)
                    print(f'  [board_diff] {diff:.2f}  elapsed={elapsed:.1f}s')
                    if diff > reshuffle_threshold:
                        print('Reshuffle detected (large diff), resuming...')
                        if pacing:
                            pacing.record_reshuffle(elapsed)
                        timing_log.append((f'  RESUME (waited {elapsed:.1f}s)',
                                           time.perf_counter() - t_game_start))
                        screenshot = new_board
                        grid, centers, _ = self._parse(screenshot)
                        self._print_grid(grid)
                        break
                    if elapsed >= self._reshuffle_timeout:
                        print(f'Reshuffle timeout -- tapping button and waiting 1s (diff={diff:.2f}).')
                        if pacing:
                            pacing.record_reshuffle(elapsed + 1.0)
                        self._tap_reshuffle_btn()
                        time.sleep(1.0)
                        timing_log.append((f'  RESUME via button (waited {elapsed+1.0:.1f}s)',
                                           time.perf_counter() - t_game_start))
                        screenshot = self._take_screenshot()
                        grid, centers, _ = self._parse(screenshot)
                        self._print_grid(grid)
                        self._save_screenshot_debug(screenshot, grid)
                        break
                    prev_board = new_board
                continue

            chosen = pairs[0]
            (r1, c1), (r2, c2) = chosen
            path = self.checker.find_path(grid, r1, c1, r2, c2)
            path_str = ' -> '.join(str(p) for p in path)
            print(f'Linking ({r1},{c1}) <-> ({r2},{c2})  [type {grid[r1][c1]}]  {path_str}')

            if debug:
                self._save_debug_image(screenshot, grid, centers, pairs, chosen, screenshot_path)
                break

            self._tap_cell(centers, r1, c1)
            time.sleep(TAP_DELAY)
            self._tap_cell(centers, r2, c2)
            d = 0.0 if no_pacing else (pacing.next_delay() if pacing else LOOP_DELAY)
            print(f'  [pacing] pair {pacing.pair_num}/{pacing._total}  delay={d*1000:.0f}ms  '
                  f'work/pair={pacing.work_per_pair()*1000:.0f}ms')
            time.sleep(d)

            # ── Update local grid — mark cells as cleared, skip screenshot ──
            grid[r1][c1] = 0
            grid[r2][c2] = 0
            self.parser.mark_cleared(r1, c1, r2, c2)

        if timing_log and not debug:
            print('\n─── Timing summary ───')
            for label, t in timing_log:
                print(f'  {t:6.1f}s  {label}')
            total = next((t for label, t in reversed(timing_log) if label == 'END'), None)
            if total is not None:
                print(f'  Total: {total:.1f}s')
            print('──────────────────────')

    def run_parse_debug(self):
        """
        Parse-debug mode: no merge/correction logic, full metric output.
        After showing raw results, prompts for known correct pairs so we can
        print their actual pixel_sim to help tune PIXEL_SIM_THRESHOLD.
        Saves a grid overlay image for visual position verification.
        """
        print('Taking screenshot...')
        screenshot = self._take_screenshot()
        if screenshot is None:
            print('Screenshot failed.')
            return

        h, w = screenshot.shape[:2]
        print(f'  Screenshot size: {w}x{h}')

        # Save grid overlay immediately so cell positions can be verified visually
        ts = time.strftime('%Y%m%d_%H%M%S')
        grid_img = screenshot.copy()
        gx1, gy1, gx2, gy2 = self.parser._grid_px(screenshot)
        cv2.rectangle(grid_img, (gx1, gy1), (gx2, gy2), (0, 255, 0), 2)
        cell_w = (gx2 - gx1) / self.parser.cols
        cell_h = (gy2 - gy1) / self.parser.rows
        for r in range(self.parser.rows):
            for c in range(self.parser.cols):
                x1 = int(gx1 + c * cell_w)
                y1 = int(gy1 + r * cell_h)
                x2 = int(x1 + cell_w)
                y2 = int(y1 + cell_h)
                cv2.rectangle(grid_img, (x1, y1), (x2, y2), (160, 160, 160), 1)
                cv2.putText(grid_img, f'{r},{c}', (x1 + 4, y1 + 14),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.3, (0, 220, 255), 1)
        grid_path = f'grid_check_{ts}.png'
        cv2.imwrite(grid_path, grid_img)
        print(f'  Grid overlay saved -> {grid_path}  (verify cell borders align with cards)')

        print('\n--- Raw parse (no orphan/triplet correction) ---')
        grid, centers, cell_crops = self.parser.parse_verbose(screenshot)

        print('\n  Grid (type IDs, 0=empty):')
        for r in range(self.parser.rows):
            row_str = ' '.join(f'{grid[r][c]:3d}' for c in range(self.parser.cols))
            print(f'    row {r}: {row_str}')

        # Report odd-count types and ask user to confirm correct pairings
        from collections import Counter
        counts = Counter(grid[r][c] for r in range(self.parser.rows)
                         for c in range(self.parser.cols) if grid[r][c] != 0)
        odd_types = {tid: n for tid, n in counts.items() if n % 2 != 0}
        if odd_types:
            print('\n--- Odd-count types (need user confirmation) ---')
            for tid, n in sorted(odd_types.items()):
                cells = [(r, c) for r in range(self.parser.rows)
                         for c in range(self.parser.cols) if grid[r][c] == tid]
                print(f'  type {tid:3d}  count={n}  cells: {cells}')
        else:
            print('\n  All type counts are even — no obvious mismatches.')

        print('\n--- Manual pair verification ---')
        print('For each pair you know is correct, enter both cells (e.g.  5,0 6,1).')
        print('Press Enter with no input to finish.\n')
        while True:
            raw = input('  Pair: ').strip()
            if not raw:
                break
            parts = raw.replace(',', ' ').split()
            if len(parts) != 4:
                print('  Need exactly two cells: row1,col1 row2,col2')
                continue
            try:
                r1, c1, r2, c2 = int(parts[0]), int(parts[1]), int(parts[2]), int(parts[3])
            except ValueError:
                print('  Invalid numbers.')
                continue
            if (r1, c1) not in cell_crops or (r2, c2) not in cell_crops:
                print(f'  ({r1},{c1}) or ({r2},{c2}) not found in parsed cells (empty/cleared?).')
                continue
            sim = self.parser._pixel_sim(cell_crops[(r1, c1)], cell_crops[(r2, c2)])
            tid1, tid2 = grid[r1][c1], grid[r2][c2]
            print(f'  ({r1},{c1}) type={tid1}  vs  ({r2},{c2}) type={tid2}')
            print(f'    pixel_sim={sim:.4f}  (PIXEL_SIM_THRESHOLD={PIXEL_SIM_THRESHOLD})')
            if sim >= PIXEL_SIM_THRESHOLD:
                print(f'    -> WOULD match with the current threshold (same type now: {tid1 == tid2})')
            else:
                print(f'    -> below the threshold (need PIXEL_SIM_THRESHOLD <= {sim:.4f})')
            print()

# ---------------------------------------------------------------------------

def _menu(use_scrcpy, capture, pacing_target, no_pacing=False):
    """
    Interactive startup menu. Returns one of:
      'launch'          — (re)launch scrcpy
      'start'           — start game (scans board for empty cells, then plays)
      'parse_debug'     — enter parse-debug mode
      'target'          — change the target game time
      ('exit', 'keep')  — exit, leave scrcpy running
      ('exit', 'stop')  — exit, stop scrcpy (only if we launched it)
    """
    while True:
        if use_scrcpy:
            up = capture is not None and capture.is_running()
            owned = capture is not None and capture.launched_by_us
            status = ('running (this tool)' if owned else 'running (external)') if up else 'not running'
            print(f'\n=== Wonder Connect ===  scrcpy: {status}\n')
        else:
            print('\n=== Wonder Connect ===  (adb screencap mode)\n')
            up = True

        opts = {}
        if use_scrcpy and not up:
            print('  s  Launch scrcpy')
            opts['s'] = 'launch'

        if up:
            print('  n  Start game')
            print('  d  Parse debug')
            opts['n'] = 'start'
            opts['d'] = 'parse_debug'

        lo, hi = PacingController.expected_range(pacing_target)
        note = '  [ignored: --no-pacing]' if no_pacing else ''
        print(f'  t  Target time: {pacing_target:.1f}s  (full board ~{lo:.1f}-{hi:.1f}s){note}')
        opts['t'] = 'target'

        if use_scrcpy and up and owned:
            print('  q  Exit  (keep scrcpy)')
            print('  x  Exit  (stop scrcpy)')
            opts['q'] = ('exit', 'keep')
            opts['x'] = ('exit', 'stop')
        else:
            print('  q  Exit')
            opts['q'] = ('exit', 'keep')

        choice = input('\n  Choice: ').strip().lower()
        if choice in opts:
            return opts[choice]
        print('  Invalid choice.')


def _ask_target(current):
    """Prompt for a new target game time; returns the new value, or `current` if unchanged / invalid."""
    min_total = PacingController.expected_range(0)[0]   # processing time + the minimum pauses
    raw = input(f'  New target in seconds (Enter = keep {current:.1f}): ').strip()
    if not raw:
        return current
    try:
        target = float(raw)
    except ValueError:
        print('  Not a number - unchanged.')
        return current
    if not 0 < target <= 300:
        print('  Must be between 0 and 300 seconds - unchanged.')
        return current
    if target <= min_total:
        print(f'  Note: below ~{min_total:.1f}s only the minimum {MIN_PAIR_PAUSE:.2f}s pauses are left - '
              f'the game runs as fast as it can.')
    lo, hi = PacingController.expected_range(target)
    print(f'  Target set to {target:.1f}s (full board ~{lo:.1f}-{hi:.1f}s; reshuffle waits are made up from later pauses where they can be).')
    return target


def _save_pacing_target(target):
    """Store the target in this tool's config.json (re-read first, so other keys are kept)."""
    cfg = read_config(CONFIG_PATH)
    cfg.setdefault('pacing', {})['target'] = target
    write_config(CONFIG_PATH, cfg)


def main():
    parser = argparse.ArgumentParser(description='Life Makeover -- Wonder Connect assistant')
    add_common_args(parser)
    parser.add_argument('--parse-debug', action='store_true',
                        help='Parse-debug mode: raw metrics, no merge logic, interactive pair verification')
    parser.add_argument('--no-pacing', action='store_true',
                        help='Disable inter-pair delays (baseline timing run to measure raw processing speed).')
    args = parser.parse_args()

    debug = args.debug or bool(args.screenshot)
    screenshot_path = args.screenshot

    cfg, adb, profile = select_device(args, CONFIG_PATH)   # --debug -s: adb None, first profile
    regions = profile_regions(profile)
    empty_hist = _empty_hist(profile) if adb is not None else None

    grid_region = regions['grid']
    grid_parser = GridParser(grid_region, GRID_ROWS, GRID_COLS)
    if not debug and empty_hist is not None:
        grid_parser._empty_hist = empty_hist
    link_checker = LinkChecker(GRID_ROWS, GRID_COLS)
    device_size = adb.get_screen_size() if adb is not None else None

    capture = None
    if not (debug and screenshot_path):
        capture = open_capture(cfg, adb, SCRCPY_WINDOW_TITLE, force_adb=args.adb)
    use_scrcpy = capture is not None

    # Debug/parse-debug bypass the menu — run once and exit
    if args.parse_debug or (debug and screenshot_path):
        assistant = GameAssistant(adb, grid_parser, link_checker,
                                  reshuffle_btn=regions.get('reshuffle_btn'),
                                  capture=capture, device_size=device_size)
        if args.parse_debug:
            assistant.run_parse_debug()
        else:
            assistant.run(debug=True, screenshot_path=screenshot_path)
        return

    pacing_target = float(cfg.get('pacing', {}).get('target', PacingController.DEFAULT_TARGET))

    while True:
        action = _menu(use_scrcpy, capture, pacing_target, no_pacing=args.no_pacing)

        if action == 'target':
            new = _ask_target(pacing_target)
            if new != pacing_target:
                pacing_target = new
                _save_pacing_target(new)
                print('  Saved to config.json.')

        elif action == 'launch':
            capture = get_scrcpy(cfg, serial=adb.device, adb=adb, window_title=SCRCPY_WINDOW_TITLE)

        elif action == 'start':
            grid_parser._cleared.clear()
            assistant = GameAssistant(adb, grid_parser, link_checker,
                                      reshuffle_btn=regions.get('reshuffle_btn'),
                                      capture=capture, device_size=device_size)
            if grid_parser._empty_hist is not None:
                print('  Scanning board for pre-cleared cells...')
                screenshot = assistant._take_screenshot()
                if screenshot is not None:
                    n = grid_parser.scan_empty_cells(screenshot)
                    print(f'  Found {n} pre-cleared cell(s).')
            # debug: parse the live board, save screenshot_debug_connect.png, stop before any tap
            assistant.run(debug=debug, no_pacing=args.no_pacing, pacing_target=pacing_target)

        elif action == 'parse_debug':
            assistant = GameAssistant(adb, grid_parser, link_checker,
                                      reshuffle_btn=regions.get('reshuffle_btn'),
                                      capture=capture, device_size=device_size)
            assistant.run_parse_debug()

        elif isinstance(action, tuple) and action[0] == 'exit':
            if action[1] == 'stop' and capture is not None:
                capture.stop()
                print('scrcpy stopped.')
            break


if __name__ == '__main__':
    main()
