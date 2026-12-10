# -*- coding: utf-8 -*-
"""
pSHG_tile.py -- tiled pSHG acquisition on the Mira microscope.

@author: BES (b.sherlock@exeter.ac.uk), December 2026

For each tile of a grid, moves the Prior stage (through ScanImage), starts a
ScanImage LOOP and acquires one pSHG polarisation sequence, exactly as
pSHG_acquisition_MIRA_v03.py does for a single field. Uses v03's own functions
(waveplates, Arduino triggering, checks, logging), so keep the two files in the
same folder; the waveplate/Arduino/sequence settings are the ones in v03.

------------------------------------------------------------------------------
BEFORE THE FIRST RUN (once per MATLAB session)
------------------------------------------------------------------------------
  1. Start ScanImage. Set up imaging (zoom, frame rate, channels), Ext
     Triggering on, LOOP acquisitions = number of polarisation states (14),
     frames per acquisition = 1, Save ticked. Choose the save folder: each
     tiling run goes into a new subfolder of it.
  2. In MATLAB:  pshg_tile_server          (starts the listener)
     First time: pshg_tile_server('test')  (checks stage access; see below)
  3. Move the stage to the FIRST CORNER of the region and focus there.
     Do NOT press LOOP -- this script does that for every tile.
  4. Run this script. It shows the plan and waits for Enter before moving.

------------------------------------------------------------------------------
WHAT IT WRITES
------------------------------------------------------------------------------
  <ScanImage save folder>\\tiles_<date_time>\\
      r01_c01\\pshg_00001.tif ...     one subfolder per tile (ScanImage's TIFFs)
      r01_c01\\pshg_frames.csv        per-frame waveplate/trigger record
      tile_map.csv                   target + actual stage position per tile
      tiling_<date_time>.log         everything, flushed line by line

Tiles are numbered r(row)_c(column) from the first corner; rows step in y,
columns in x. Only x and y are ever moved: z is left where you focused (the
z in tile_map.csv is recorded, not commanded). Positions are ScanImage's
sample coordinates, so don't change the motor relative zero during a run. The grid is scanned in a serpentine (boustrophedon) order so the
stage never makes a long return move.

If a run stops part-way, it prints the three settings to resume it
(START_TILE, ORIGIN_XYZ, RUN_DIR): paste them in and run again. Earlier tiles
are skipped, the run continues in the same folder and tile_map.csv, and a tile
folder that already holds data is never overwritten (r03_c05_2 is used).
"""

import csv
import datetime
import os
import tempfile
import time
import urllib.request

import pSHG_acquisition_MIRA_v03 as p      # waveplates, Arduino, sequence, logging

# =============================================================================
# TILING CONFIG
# =============================================================================
N_COLS = 5                  # tiles along x
N_ROWS = 13                 # tiles along y
STEP_UM = 200.0             # centre-to-centre spacing; overlap = field of view - step
X_SIGN = -1                 # +1/-1: which way columns advance on the stage
Y_SIGN = -1                 # +1/-1: which way rows advance on the stage
                            # (-1/-1 on the Mira: grid runs right and down from the
                            # first corner, like a page)
ORIGIN_XYZ = None           # None = current stage position is tile r01_c01;
                            # or (x, y, z) in um to resume a run
START_TILE = 1              # 1 = start from the beginning; k = resume at tile k
                            # (k counts in acquisition order, as in the log)
RUN_DIR = None              # None = new tiles_<date_time> folder; or the folder of
                            # the run being resumed (printed when a run stops)
RETURN_TO_START = True      # move back to the first corner at the end

SETTLE_S = 0.3              # wait after each stage move before acquiring
STAGE_TOL_UM = 2.0          # actual vs target position allowed
MOVE_TIMEOUT_S = 90
IDLE_TIMEOUT_S = 30         # after the last frame, wait this long for ScanImage
                            # to finish the LOOP
POST_LOOP_WAIT_S = 3.0      # after ScanImage reports idle at the end of a tile, send it
                            # nothing for this long before the next MOVE/SETSAVE.
                            # MATLAB crash dumps (9-10 Dec) show ScanImage's DAQ data
                            # callback crashing ~0.5 s after a LOOP ends; this lets
                            # those last callbacks finish undisturbed. 0 = old behaviour.
ARM_TIMEOUT_S = 90          # after LOOP, wait this long for ScanImage to arm
                            # (about 12 s on this system)
FILE_STEM = 'pshg'          # ScanImage file stem inside each tile folder
SERIAL_RECOVERIES = 3       # if a USB serial port drops out mid-tile: reopen it and
                            # redo the tile, up to this many times per tile
REOPEN_TIMEOUT_S = 60       # how long to wait for Windows to bring a dropped port back
STALL_RETRIES = 1           # if ScanImage stops taking frames mid-tile but is still
                            # answering (seen 10 Dec: DAQmx error -88709 when it restarts
                            # its tasks between frames): ABORT, set the partial folder
                            # aside as rXX_cYY_stalledN and redo the tile from frame 1,
                            # up to this many times per tile. 0 = abort the run instead.
STALL_WAIT_S = 5.0          # pause after that ABORT before redoing the tile
TRIG_TRIES = 2              # trigger attempts per frame before calling it a stall
                            # (the single-tile script uses 4; more don't help once
                            # ScanImage's acquisition has died)
CONFIRM = True              # show the plan and wait for Enter before moving

# --- notifications (ntfy.sh: free push messages to phone app / browser) ------
# Subscribe in the ntfy app (Android/iOS) or at https://ntfy.sh/<topic> in a browser.
# Anyone who knows the topic can read and post to it, so keep it hard to guess
# and send nothing sensitive (messages say tile numbers and times only).
# Test with:  python pSHG_tile.py --test-notify
NTFY_TOPIC = 'mira123d-82f7d383'   # None or '' = no notifications
NTFY_SERVER = 'https://ntfy.sh'
NTFY_TIMEOUT_S = 5          # never hold the run up longer than this per message

# command/reply folder shared with pshg_tile_server.m
SI_LINK_DIR = os.path.join(tempfile.gettempdir(), 'pshg_tile_link')


def _retry(fn, timeout=3.0):
    """Windows can briefly lock a file that was just written (antivirus or the
    search indexer scanning it): retry instead of failing."""
    deadline = time.time() + timeout
    while True:
        try:
            return fn()
        except PermissionError:
            if time.time() > deadline:
                raise
            time.sleep(0.05)


def _read(path):
    with open(path, encoding='utf-8', errors='replace') as fh:
        return fh.read()


class SIClient:
    """Link to pshg_tile_server.m inside ScanImage, through command/reply files
    in <tempdir>\\pshg_tile_link (no MATLAB toolboxes needed). One line per
    command, one reply line back."""

    def __init__(self, link_dir=None):
        self.dir = link_dir or SI_LINK_DIR
        os.makedirs(self.dir, exist_ok=True)
        for f in os.listdir(self.dir):                 # replies left by an earlier run
            if f.startswith('reply_'):
                try:
                    os.remove(os.path.join(self.dir, f))
                except OSError:
                    pass
        self.n = int(time.time() * 1000) % 10 ** 9     # unique ids across runs
        try:
            self.cmd('PING', timeout=3)
        except p.SequenceAbort:
            raise p.SequenceAbort('ScanImage is not answering: start the listener in '
                                  'MATLAB with  pshg_tile_server')

    def cmd(self, text, timeout=10.0):
        self.n += 1
        cid = f'{self.n:09d}'
        p.log('SI.TX', cmd=text)
        tmp = os.path.join(self.dir, f'cmd_{cid}.tmp')
        with open(tmp, 'w', encoding='utf-8') as fh:
            fh.write(text + '\n')
        _retry(lambda: os.replace(tmp, os.path.join(self.dir, f'cmd_{cid}.txt')))  # appears complete
        reply_path = os.path.join(self.dir, f'reply_{cid}.txt')
        deadline = time.time() + timeout
        while not os.path.exists(reply_path):
            if time.time() > deadline:
                try:                                   # don't leave it to run later
                    os.remove(os.path.join(self.dir, f'cmd_{cid}.txt'))
                except OSError:
                    pass
                raise p.SequenceAbort(f'ScanImage did not answer "{text}" within {timeout} s')
            time.sleep(0.02)
        reply = _retry(lambda: _read(reply_path)).strip()
        try:
            _retry(lambda: os.remove(reply_path))
        except OSError:
            pass                        # ids are unique, and leftovers are cleared next run
        p.log('SI.RX', reply=reply)
        if reply.startswith('ERR'):
            raise p.SequenceAbort(f'ScanImage: {reply[4:]} (command: {text})')
        return reply

    def pos(self):
        return tuple(float(v) for v in self.cmd('POS').split()[1:4])

    def settings(self):
        body = self.cmd('SETTINGS').partition(' ')[2]
        return dict(kv.split('=', 1) for kv in body.split('|') if '=' in kv)

    def state(self):
        return self.cmd('STATE').partition(' ')[2].strip()

    def wait_idle(self, timeout):
        t0 = time.time()
        while time.time() - t0 < timeout:
            if self.state().lower() == 'idle':
                return
            time.sleep(0.2)
        raise p.SequenceAbort(f'ScanImage still busy {timeout} s after the last frame')

    def start_loop(self):
        """Press LOOP and wait until ScanImage has armed (its STATE reply only
        comes once startLoop has returned inside MATLAB)."""
        t0 = time.time()
        self.cmd('LOOP')
        while True:
            reply = self.cmd('STATE', timeout=ARM_TIMEOUT_S)
            if ' ERR ' in reply:
                raise p.SequenceAbort('ScanImage could not start LOOP: '
                                      + reply.split(' ERR ', 1)[1])
            if reply.split()[1].lower() != 'idle':
                p.log('SI.LOOP_ARMED', after_s=round(time.time() - t0, 1))
                return
            if time.time() - t0 > ARM_TIMEOUT_S:
                raise p.SequenceAbort(f'ScanImage did not start LOOP within {ARM_TIMEOUT_S} s')
            time.sleep(0.2)

    def move(self, x, y):
        """Move x, y only (z is sent as nan, which ScanImage leaves where it is)."""
        reply = self.cmd(f'MOVE {x:.3f} {y:.3f} nan', timeout=MOVE_TIMEOUT_S)
        return tuple(float(v) for v in reply.split()[1:4])

    def close(self):
        pass


def plan_grid(x0, y0, z0):
    """Serpentine order: row 1 left->right, row 2 right->left, ..."""
    tiles = []
    for r in range(N_ROWS):
        cols = range(N_COLS) if r % 2 == 0 else range(N_COLS - 1, -1, -1)
        for c in cols:
            tiles.append(dict(order=len(tiles) + 1, row=r + 1, col=c + 1,
                              x=x0 + X_SIGN * c * STEP_UM, y=y0 + Y_SIGN * r * STEP_UM, z=z0))
    return tiles


class TileStall(p.SequenceAbort):
    """ScanImage stopped taking frames mid-tile but still answers commands."""


def notify(title, message, priority='default', tags=''):
    """Push a message to NTFY_TOPIC. Never raises: a network problem must not
    affect the run. Returns True if the server accepted it."""
    if not NTFY_TOPIC:
        return False
    try:
        req = urllib.request.Request(
            f"{NTFY_SERVER.rstrip('/')}/{NTFY_TOPIC}",
            data=message.encode('utf-8'), method='POST',
            headers={'Title': title.encode('ascii', 'replace').decode(),
                     'Priority': priority, 'Tags': tags})
        with urllib.request.urlopen(req, timeout=NTFY_TIMEOUT_S) as r:
            ok = 200 <= r.status < 300
        p.log('NOTIFY.SENT' if ok else 'NOTIFY.FAILED', title=title, status=r.status)
        return ok
    except Exception as e:                       # noqa: anything at all -> just log it
        p.log('NOTIFY.FAILED', title=title, error=f'{type(e).__name__}: {e}')
        return False


def new_tile_folder(run_dir, row, col):
    """r03_c05, or r03_c05_2, _3 ... if that folder already holds TIFFs."""
    base = os.path.join(run_dir, f'r{row:02d}_c{col:02d}')
    folder, n = base, 1
    while os.path.isdir(folder) and any(f.lower().endswith(('.tif', '.tiff'))
                                        for f in os.listdir(folder)):
        n += 1
        folder = f'{base}_{n}'
    return folder


MAP_FIELDS = ['order', 'row', 'col', 'x_target_um', 'y_target_um', 'z_target_um',
              'x_actual_um', 'y_actual_um', 'z_actual_um', 'folder', 'start', 'end',
              'trigger_retries', 'status']


def main():
    stamp = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
    si = None
    hw = dict(ell_ser=None, ard_ser=None, ell=None, ard=None)
    current = dict(tile=None, started=None, stalls=0, tiles_done=0, reason=None)
    host = os.environ.get('COMPUTERNAME', 'Mira PC')

    def close_hw():
        for k in ('ell_ser', 'ard_ser'):
            if hw[k] is not None:
                try:
                    hw[k].close()
                except Exception:
                    pass
                hw[k] = None

    orig = None
    origin = None
    completed = False
    map_fh = None
    try:
        sequence = p.load_sequence(p.fullFileName)
        si = SIClient()
        si.cmd('PING')
        s = si.settings()
        orig = (s.get('stem', ''), s.get('path', ''))
        # --- checks before anything moves -----------------------------------
        if s.get('state', '').lower() != 'idle':
            raise p.SequenceAbort(f"ScanImage is not idle ({s.get('state')}): stop it first "
                                  '(this script presses LOOP itself)')
        if s.get('logging') != '1':
            raise p.SequenceAbort('Saving is off in ScanImage: tick Save first')
        if not os.path.isdir(orig[1]):
            raise p.SequenceAbort(f'ScanImage save folder not found: {orig[1]!r}')
        acqs = p._num(s, 'acqs_per_loop')
        if acqs is not None and int(acqs) != len(sequence):
            raise p.SequenceAbort(f'ScanImage LOOP is set to {int(acqs)} acquisitions but the '
                                  f'sequence has {len(sequence)} states')
        fpa = p._num(s, 'frames_per_acq')
        if fpa is not None and int(fpa) != 1:
            raise p.SequenceAbort(f'ScanImage takes {int(fpa)} frames per trigger; set 1')
        period = p._num(s, 'frame_period')
        frame_s = period if period else p.FRAME_TIME_MAX_S

        p.MAX_TRIG_TRIES = TRIG_TRIES
        origin = tuple(ORIGIN_XYZ) if ORIGIN_XYZ else si.pos()
        tiles = plan_grid(*origin)
        run_dir = RUN_DIR or os.path.join(orig[1], f'tiles_{stamp}')
        os.makedirs(run_dir, exist_ok=True)
        p._logfile = open(os.path.join(run_dir, f'tiling_{stamp}.log'), 'w', encoding='utf-8')
        p.log('TILING.START', run_dir=run_dir, origin=origin, cols=N_COLS, rows=N_ROWS,
              step_um=STEP_UM, x_sign=X_SIGN, y_sign=Y_SIGN, start_tile=START_TILE,
              sequence_file=os.path.basename(p.fullFileName), states=len(sequence),
              frame_period=period, post_loop_wait_s=POST_LOOP_WAIT_S,
              trig_tries=TRIG_TRIES, stall_retries=STALL_RETRIES)
        p.log('SEQUENCE', n=len(sequence), states=sequence)

        todo = tiles[START_TILE - 1:]
        est_min = len(todo) * (len(sequence) * 1.25 + 18) / 60   # incl. ~12 s arming/tile
        print(f'\nTiling plan: {N_COLS} x {N_ROWS} tiles, {STEP_UM:g} um step')
        print(f'  first corner (r01_c01): x={origin[0]:.1f}  y={origin[1]:.1f}  z={origin[2]:.1f} um')
        print(f'  far corner   (r{N_ROWS:02d}_c{N_COLS:02d}): '
              f'x={origin[0] + X_SIGN * (N_COLS - 1) * STEP_UM:.1f}  '
              f'y={origin[1] + Y_SIGN * (N_ROWS - 1) * STEP_UM:.1f} um')
        print(f'  tiles to acquire: {len(todo)} (from tile {START_TILE}), '
              f'{len(sequence)} states each, about {est_min:.0f} min')
        print(f'  saving to {run_dir}')
        if CONFIRM:
            input('\nCheck the far corner is where you expect. Press Enter to start '
                  '(Ctrl+C to cancel) ... ')
        current['started'] = time.time()
        eta = datetime.datetime.now() + datetime.timedelta(minutes=est_min)
        notify('Mira tiling started',
               f'{len(todo)} tiles ({N_COLS}x{N_ROWS}, from tile {START_TILE}), '
               f'expected to finish about {eta:%H:%M}.\n'
               f'Run: {os.path.basename(run_dir)} on {host}.\n'
               f'If no finish/abort message by then, go and look.', tags='microscope')

        # --- hardware ---------------------------------------------------------
        def open_hw():
            hw['ell_ser'] = p.serial.Serial(port=p.ELL_PORT, baudrate=9600,
                                            parity=p.serial.PARITY_NONE,
                                            stopbits=p.serial.STOPBITS_ONE, timeout=0.05)
            hw['ard_ser'] = p.serial.Serial(port=p.ARD_PORT, baudrate=9600, timeout=0.05)
            t_ard_open = time.time()
            hw['ell'] = p.LineReader(hw['ell_ser'], 'ELL')
            hw['ard'] = p.LineReader(hw['ard_ser'], 'ARD')
            hw['ell_ser'].reset_input_buffer()
            p.check_identity(hw['ell'], p.HWP_ADDR)
            p.check_identity(hw['ell'], p.QWP_ADDR)
            p.home(hw['ell'], p.HWP_ADDR)
            p.home(hw['ell'], p.QWP_ADDR)
            time.sleep(max(0.0, p.ARD_BOOT_WAIT_S - (time.time() - t_ard_open)))
            boot = hw['ard'].drain()
            if boot:
                p.log('ARD.BOOT_OUTPUT', data=repr(boot))

        def recover_serial(err, t):
            """A USB serial port vanished (Windows: 'ClearCommError ... Access is
            denied'): stop ScanImage, wait for the port to come back, reopen, re-home."""
            print(f'\n*** Serial port lost ({err}). Recovering, then redoing tile {t["order"]} ...')
            p.log('SERIAL.LOST', tile=t['order'], error=str(err))
            p.beep(1)
            try:
                si.cmd('ABORT')
                si.wait_idle(IDLE_TIMEOUT_S)
            except p.SequenceAbort as e:
                p.log('SERIAL.LOST', note=f'ScanImage abort: {e}')
            close_hw()
            deadline = time.time() + REOPEN_TIMEOUT_S
            while True:
                time.sleep(2)
                try:
                    open_hw()
                    break
                except (p.serial.SerialException, OSError, p.SequenceAbort) as e:
                    close_hw()
                    if time.time() > deadline:
                        raise p.SequenceAbort(f'serial port did not come back within '
                                              f'{REOPEN_TIMEOUT_S} s ({e})')
                    p.log('SERIAL.REOPEN_FAILED', error=str(e))
            p.log('SERIAL.RECOVERED', tile=t['order'])
            print('*** Ports reopened and waveplates re-homed.')

        def recover_stall(err, t, n):
            """ScanImage stopped taking frames but still answers: stop the LOOP,
            set this attempt's folder aside, and let the caller redo the tile."""
            print(f'\n*** ScanImage stopped taking frames ({err}).\n'
                  f'*** Aborting the LOOP and redoing tile {t["order"]} '
                  f'(attempt {n + 1}) ...')
            p.log('TILE.STALL', tile=t['order'], attempt=n, error=str(err))
            p.beep(1)
            si.cmd('ABORT', timeout=30)
            si.wait_idle(IDLE_TIMEOUT_S)          # raises if ScanImage stays busy
            time.sleep(STALL_WAIT_S)
            folder = current.get('folder')
            if folder and os.path.isdir(folder):
                aside = f'{folder}_stalled{n}'
                try:
                    _retry(lambda: os.rename(folder, aside), timeout=10.0)
                    p.log('TILE.SET_ASIDE', tile=t['order'], folder=os.path.basename(aside))
                except OSError as e:
                    # still locked: the retry simply gets the next free name (_2)
                    p.log('TILE.SET_ASIDE_FAILED', tile=t['order'], error=str(e))
            hw['ell'].drain()
            hw['ard'].drain()
            p.log('TILE.RETRY', order=t['order'], after_stall=n)

        open_hw()

        map_path = os.path.join(run_dir, 'tile_map.csv')
        new_map = not os.path.exists(map_path)
        map_fh = open(map_path, 'a', newline='', encoding='utf-8')
        mapw = csv.DictWriter(map_fh, fieldnames=MAP_FIELDS)
        if new_map:
            mapw.writeheader()

        def run_tile(t):
            """Move, start LOOP, acquire the sequence. Writes this attempt's row to
            tile_map.csv (status ok or failed) whatever happens."""
            tile_csv = None
            row = dict(order=t['order'], row=t['row'], col=t['col'],
                       x_target_um=f"{t['x']:.3f}", y_target_um=f"{t['y']:.3f}",
                       z_target_um=f"{t['z']:.3f}",
                       start=datetime.datetime.now().isoformat(timespec='seconds'),
                       status='failed')
            try:
                actual = si.move(t['x'], t['y'])
                row.update(x_actual_um=f'{actual[0]:.3f}', y_actual_um=f'{actual[1]:.3f}',
                           z_actual_um=f'{actual[2]:.3f}')
                err = max(abs(actual[0] - t['x']), abs(actual[1] - t['y']))
                if err > STAGE_TOL_UM:
                    raise p.SequenceAbort(f'stage at {actual}, {err:.1f} um from target')
                time.sleep(SETTLE_S)

                folder = new_tile_folder(run_dir, t['row'], t['col'])
                current['folder'] = folder
                row['folder'] = os.path.relpath(folder, run_dir)
                si.cmd(f'SETSAVE {FILE_STEM}|{folder}')
                os.makedirs(folder, exist_ok=True)
                tile_csv = open(os.path.join(folder, 'pshg_frames.csv'), 'w', encoding='utf-8')
                tile_csv.write('frame,hwp_cmd,qwp_cmd,hwp_pos,qwp_pos,hwp_err,qwp_err,'
                               't_hwp_s,t_qwp_s,t_trig_s,t_total_s,trig_attempts,flags\n')

                si.start_loop()
                try:
                    retries = p.run_sequence(hw['ell'], hw['ard'], sequence, tile_csv, frame_s)
                except p.SequenceAbort as e:
                    # say what ScanImage was doing when the triggers stopped working
                    try:
                        st = si.cmd('STATE', timeout=5).partition(' ')[2]
                    except p.SequenceAbort:
                        st = 'no answer'
                    msg = f'{e} [ScanImage state then: {st}]'
                    if str(e).startswith('No FRAME_DONE') and st.startswith('loop'):
                        raise TileStall(msg)      # MATLAB alive: worth redoing the tile
                    raise p.SequenceAbort(msg)
                si.wait_idle(IDLE_TIMEOUT_S)
                if POST_LOOP_WAIT_S > 0:
                    time.sleep(POST_LOOP_WAIT_S)
                row.update(trigger_retries=';'.join(map(str, retries)), status='ok')
                p.log('TILE.END', order=t['order'], folder=row['folder'], retries=retries)
                if retries:
                    p.warn(f"tile r{t['row']:02d}_c{t['col']:02d}: trigger retried for "
                           f'frame(s) {retries} -- check its frame count')
            finally:
                row['end'] = datetime.datetime.now().isoformat(timespec='seconds')
                mapw.writerow(row)
                map_fh.flush()
                if tile_csv:
                    tile_csv.close()

        for t in todo:
            current['tile'] = t
            print(f"\n=== Tile {t['order']}/{len(tiles)}: r{t['row']:02d}_c{t['col']:02d} ===")
            p.log('TILE.START', **{k: t[k] for k in ('order', 'row', 'col', 'x', 'y', 'z')})
            recoveries = 0
            stalls = 0
            while True:
                try:
                    run_tile(t)
                    break
                except TileStall as e:
                    if stalls >= STALL_RETRIES:
                        raise
                    stalls += 1
                    current['stalls'] += 1
                    recover_stall(e, t, stalls)
                except p.serial.SerialException as e:
                    if recoveries >= SERIAL_RECOVERIES:
                        raise
                    recoveries += 1
                    recover_serial(e, t)
                    p.log('TILE.RETRY', order=t['order'], after_serial_recovery=recoveries)
            current['tiles_done'] += 1
        completed = True
        p.log('TILING.END', tiles=len(todo))
        print(f'\nAll {len(todo)} tiles done. Data in {run_dir}')

    except p.SequenceAbort as e:
        current['reason'] = str(e)
        p.log('ABORT', reason=str(e))
        print(f'\n*** Tiling ABORTED: {e}')
    except (p.serial.SerialException, OSError) as e:
        current['reason'] = f'serial/file error: {type(e).__name__}: {e}'
        p.log('ABORT', reason=f'{type(e).__name__}: {e}')
        print(f'\n*** Tiling ABORTED (serial/file error): {e}')
    except KeyboardInterrupt:
        current['reason'] = 'stopped by user (Ctrl+C)'
        p.log('ABORT', reason='stopped by user')
        print('\n*** Tiling stopped by user')
    finally:
        close_hw()
        if not completed and current['tile'] is not None and origin is not None:
            print(f"*** Stopped at tile {current['tile']['order']}. To resume, set:\n"
                  f"    START_TILE = {current['tile']['order']}\n"
                  f"    ORIGIN_XYZ = ({origin[0]:.3f}, {origin[1]:.3f}, {origin[2]:.3f})\n"
                  f"    RUN_DIR = r'{run_dir}'")
        if si is not None:
            try:
                if completed:
                    si.wait_idle(IDLE_TIMEOUT_S)
                # Always ABORT at the end: stops a LOOP after a failure, and after a
                # good run (ScanImage already idle) resets the main window, which
                # otherwise keeps showing only ABORT when LOOP was started by script.
                si.cmd('ABORT')
                if orig:
                    si.cmd(f'SETSAVE {orig[0]}|{orig[1]}|keep')
                if RETURN_TO_START and origin is not None:
                    si.wait_idle(IDLE_TIMEOUT_S)
                    si.move(origin[0], origin[1])
                    print('Stage returned to the first corner.')
            except p.SequenceAbort as e:
                p.log('CLEANUP', problem=str(e))
                print(f'(clean-up: {e})')
            si.close()
        if not completed:
            p.beep(3)
        if current['started'] is not None:          # only once the run really began
            mins = (time.time() - current['started']) / 60
            n = current['stalls']
            stall_txt = (f", {n} ScanImage stall(s), tile redone automatically"
                         if n else '')
            if n and not completed:
                stall_txt = f' ({n} automatic tile redo(s) were tried first)'
            if completed:
                notify('Mira tiling finished',
                       f"All {current['tiles_done']} tiles done in {mins:.0f} min{stall_txt}.\n"
                       f'Run: {os.path.basename(run_dir)} on {host}.',
                       tags='white_check_mark')
            else:
                t = current['tile']
                where = (f"at tile {t['order']}/{len(tiles)} (r{t['row']:02d}_c{t['col']:02d})"
                         if t else 'before the first tile')
                notify('Mira tiling STOPPED',
                       f"Stopped {where} after {mins:.0f} min: "
                       f"{current['reason'] or 'unexpected error'}{stall_txt}.\n"
                       f"{current['tiles_done']} tiles completed. "
                       f"Resume with START_TILE = {t['order'] if t else START_TILE} "
                       f"(settings printed on the lab PC).\n"
                       f'Run: {os.path.basename(run_dir)} on {host}.',
                       priority='high', tags='warning')
        p.log('SESSION.END', completed=completed)
        for fh in (map_fh, p._logfile):
            if fh:
                fh.close()
        p._logfile = None
    if completed and p.winsound:
        p.winsound.Beep(1000, 300)
        time.sleep(0.1)
        p.winsound.Beep(600, 300)
    return completed


if __name__ == '__main__':
    import sys
    if '--test-notify' in sys.argv[1:]:
        if not NTFY_TOPIC:
            sys.exit('NTFY_TOPIC is not set')
        ok = notify('Mira tiling: test', 'Test message from pSHG_tile.py. '
                    'If you can read this, notifications work.', tags='bell')
        print(f'Sent to {NTFY_SERVER}/{NTFY_TOPIC}' if ok else
              'FAILED to send (see the error above / is outbound HTTPS blocked?)')
    else:
        main()
