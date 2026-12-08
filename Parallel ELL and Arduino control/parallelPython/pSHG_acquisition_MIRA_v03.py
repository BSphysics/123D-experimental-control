# -*- coding: utf-8 -*-
"""
pSHG acquisition, Mira microscope -- v03

Created on Thu Jan  6 16:00:59 2022
Diagnostics added June 2026; robustness fixes v03 December 2026

@author: BES (b.sherlock@exeter.ac.uk)

Controls a pair of Thorlabs ELL14 rotation mounts on one ELLB bus (COM5):
    address '0' = HWP, address '2' = QWP
and triggers one ScanImage frame per polarisation state through an Arduino
(COM6), which replies FRAME_DONE when the frame has been acquired.

------------------------------------------------------------------------------
CHANGES IN v03 (vs v02 "with crash diagnostics")
------------------------------------------------------------------------------
 1. Serial lines are assembled from a byte buffer and only COMPLETE ('\\n'
    terminated) lines are parsed. v02 used readline() with a 0.2 s timeout,
    which returns a half-received packet (e.g. '0PO0001') when the timeout
    expires mid-packet -> ValueError -> crash. This is the most likely cause of
    the ~1-in-20 crashes.
 2. Serial ports and log files are opened inside try/finally, so they are
    always released (no more "COM5 access denied" until the Spyder kernel is
    restarted after a failed run).
 3. Angles are read as floats (v02's int() truncated 22.5 -> 22).
 4. ELL positions are decoded as signed 32-bit (a position just below home,
    FFFFFFxx, was read as ~10^7 degrees -> false mismatch).
 5. A failed or wrong move is RETRIED and, if it still fails, the run is
    ABORTED. v02 beeped and acquired the frame anyway at the wrong
    polarisation.
 6. A late ELL reply can no longer be mistaken for the reply to a later move:
    every move is checked against its target position.
 7. Homing waits for each mount's own 'PO' reply (up to HOME_TIMEOUT_S)
    instead of taking whatever line arrives first.
 8. Any decoding / serial error is caught, logged and turned into a clean
    abort with a message, rather than a traceback with ports left open.
 9. Number of states is a setting (N_STATES, first N rows of the sheet, as v02)
    and is checked against ScanImage's LOOP acquisitions.
10. Trigger retries are recorded per frame, and the end-of-run summary says
    how many frames ScanImage may hold if a retry double-scanned.
11. Waits ARD_BOOT_WAIT_S after opening COM6 (opening the port resets an
    Arduino Uno/Nano).
12. POS_TOL tightened to 0.2 deg (a 1 deg HWP error rotates the polarisation 2 deg).
13. At the end of the run the .log/.csv are MOVED into ScanImage's save folder
    and named after the TIFF (e.g. sample_00003_pshg_diag.log). ScanImage tells
    Python where that is through the user function pshg_saveinfo.m (event
    acqModeStart), which writes scanimage_save_path.txt in the Windows temp folder. Without it,
    or if saving is off in ScanImage, the logs stay in the sequence folder.
14. Can be started any time after LOOP is pressed: the first trigger is
    repeated until ScanImage answers (missed triggers take no frame), spaced by
    more than a frame so an accepted trigger is never repeated. ScanImage's
    frame period, acquisitions per loop and frames per acquisition come from
    pshg_saveinfo.m; the run stops before the first trigger if they don't
    match the sequence.
Diagnostics as before: everything is logged to the console and to a
timestamped .log (flushed every line) plus a per-frame .csv, in the same
folder as the sequence file.
"""

import datetime
import glob
import os
import shutil
import tempfile
import time

import pandas as pd
import serial
from tqdm import tqdm

try:
    import winsound                     # Windows-only; warning beeps
except ImportError:                     # lets the script be tested off Windows
    winsound = None

# =============================================================================
# CONFIG
# =============================================================================
fullFileName = r'D:\1_software\Experimental control software\2023_06_22 new pSHG sequence MIRA\2023_06_22 new pSHG sequence MIRA.xlsx'
#fullFileName = r'D:\1_software\Experimental control software\Synthetic birefringence\0pt25 waves\delta_waves=0.250_fast_axis=110.xlsx'
# fullFileName = r'D:\1_software\Experimental control software\Synthetic birefringence\FA 50 deg\delta_waves=0.400_fast_axis=50.xlsx'
# fullFileName = r'D:\1_software\Experimental control software\Synthetic birefringence\rotating_linear_pol.xlsx'

# Sequence sheet: HWP angles in column C, QWP angles in column D. The first
# FIRST_DATA_ROW rows under the header are skipped (v02 used values[idx + 2]).
HWP_COL, QWP_COL = 'C', 'D'
FIRST_DATA_ROW = 2
N_STATES = 14               # use the first N states of the sheet (as v02 did; this sheet
                            # has a 15th row that is ignored). None = use every row.
                            # Must match ScanImage's LOOP acquisitions (checked).

ELL_PORT, ARD_PORT = 'COM5', 'COM6'
HWP_ADDR, QWP_ADDR = '0', '2'

# Exact identity replies of the two mounts (serial numbers included)
ELL_ID = {
    HWP_ADDR: '0IN0E1140051420211501016800023000',
    QWP_ADDR: '2IN0E1140064920211501016800023000',
}
PULSES_PER_REV = 143360     # ELL14; also checked against the 'in' reply

POS_TOL = 0.2               # deg, allowed |position - target|
MOVE_TIMEOUT_S = 3.0        # per move attempt
MOVE_TRIES = 3              # attempts before the run is aborted
HOME_TIMEOUT_S = 10.0
QUERY_TIMEOUT_S = 1.5

REARM_DELAY = 0.4           # s between waveplates settling and the trigger
MAX_TRIG_TRIES = 4          # trigger attempts per frame (frames 2..N)
FRAME_TIME_MAX_S = 5.0      # slowest frame you ever use; only used if ScanImage
                            # didn't report its frame period (pshg_saveinfo.m)
READY_TIMEOUT_S = 180       # give up if ScanImage hasn't answered the first trigger
                            # after this long (LOOP not pressed?)
ARD_BOOT_WAIT_S = 2.0       # Arduino resets when its port is opened

# Where ScanImage's user function pshg_saveinfo.m writes its save folder/stem
# (MATLAB's tempdir and Python's tempfile.gettempdir() are the same folder for
# the same Windows user)
SI_HANDOFF_FILE = os.path.join(tempfile.gettempdir(), 'scanimage_save_path.txt')
SI_HANDOFF_MAX_AGE_S = 2 * 3600     # ignore it if GRAB/LOOP was pressed longer ago

# Diagnostics
DIAG = True                 # master switch for logging
SLOW_FRAME_S = 2.0          # flag any frame slower than this (nominal ~1.2 s)
BEEP_FREQ, BEEP_MS = 1000, 200


class SequenceAbort(Exception):
    """Something went wrong that makes the rest of the sequence worthless."""


# =============================================================================
# LOGGING
# =============================================================================
_T0 = time.perf_counter()
_logfile = None
_csvfile = None


def log(event, **fields):
    """Timestamped structured log line -> console + file, flushed immediately."""
    if not DIAG:
        return
    t = time.perf_counter() - _T0
    line = '  '.join([f'{t:9.3f}', f'{event:<22}'] + [f'{k}={v}' for k, v in fields.items()])
    print(line)
    if _logfile:
        _logfile.write(line + '\n')
        _logfile.flush()


def beep(n=3):
    if winsound:
        for _ in range(n):
            winsound.Beep(BEEP_FREQ, BEEP_MS)


def warn(msg):
    log('WARNING', msg=msg)
    print('pSHG sequence WARNING - ' + msg)
    beep(1)


# =============================================================================
# SERIAL LINE READER
# =============================================================================
class LineReader:
    """Reads complete '\\n'-terminated lines from a serial port.

    Partial packets stay in the buffer until the rest arrives, so a timeout can
    never hand back half a line (the v02 crash)."""

    def __init__(self, ser, name):
        self.ser, self.name = ser, name
        self.buf = bytearray()

    def readline(self, deadline):
        """Next complete line (bytes, incl. terminator), or None at the deadline."""
        while True:
            i = self.buf.find(b'\n')
            if i >= 0:
                raw = bytes(self.buf[:i + 1])
                del self.buf[:i + 1]
                return raw
            if time.time() >= deadline:
                return None
            n = self.ser.in_waiting
            chunk = self.ser.read(n if n else 1)    # blocks <= ser.timeout
            if chunk:
                self.buf += chunk

    def drain(self):
        """Remove and return everything unread (complete or partial)."""
        n = self.ser.in_waiting
        if n:
            self.buf += self.ser.read(n)
        data = bytes(self.buf)
        self.buf.clear()
        return data

    def write_line(self, text):
        self.ser.write((text + '\n').encode('ascii'))


def decode(raw):
    return raw.decode('ascii', errors='replace').strip()


# =============================================================================
# ELL14 HELPERS
# =============================================================================
def deg_to_hex(deg):
    """Degrees -> 8-digit hex absolute position, wrapped into [0, 360)."""
    deg = float(deg) % 360.0
    pulses = int(round(deg / 360.0 * PULSES_PER_REV)) % PULSES_PER_REV
    return format(pulses, '08X')


def hex_to_deg(h):
    """8-digit hex position (signed 32-bit, as the ELL reports it) -> degrees."""
    v = int(h, 16)
    if v >= 2 ** 31:
        v -= 2 ** 32
    return round(v / PULSES_PER_REV * 360.0, 3)


def parse_position(line, addr):
    """'0PO0001C000' -> degrees, or None if the line isn't a valid PO packet."""
    prefix = f'{addr}PO'
    if not line.startswith(prefix):
        return None
    h = line[len(prefix):len(prefix) + 8]
    if len(h) != 8:
        return None
    try:
        return hex_to_deg(h)
    except ValueError:
        return None


def ang_err(measured, target):
    """Wrapped angular error in deg (359.9 vs 0 -> 0.1)."""
    return abs((measured - target + 180.0) % 360.0 - 180.0)


def ell_drain(ell, context):
    stale = ell.drain()
    if stale:
        log('ELL.STALE', context=context, n=len(stale), data=repr(stale))


def ell_wait(ell, addr, timeout, context):
    """Wait for this address's PO (position) or GS (status) reply.

    Returns ('PO', degrees) or ('GS', code); ('TIMEOUT', None) if nothing valid
    arrives. Lines from the other mount, malformed lines and noise are logged
    and skipped."""
    deadline = time.time() + timeout
    while True:
        raw = ell.readline(deadline)
        if raw is None:
            return 'TIMEOUT', None
        line = decode(raw)
        log('ELL.RX', context=context, line=line, raw=repr(raw))
        pos = parse_position(line, addr)
        if pos is not None:
            return 'PO', pos
        if line.startswith(f'{addr}GS'):
            return 'GS', line[3:5]
        log('ELL.IGNORED', context=context, line=line)


def ell_query(ell, cmd, prefix, timeout=QUERY_TIMEOUT_S):
    """Send a command and return the first complete reply line starting with prefix."""
    ell_drain(ell, cmd)
    log('ELL.TX', cmd=cmd)
    ell.write_line(cmd)
    deadline = time.time() + timeout
    while True:
        raw = ell.readline(deadline)
        if raw is None:
            log('ELL.QUERY_TIMEOUT', cmd=cmd)
            return None
        line = decode(raw)
        log('ELL.RX', context=cmd, line=line, raw=repr(raw))
        if line.startswith(prefix):
            return line
        log('ELL.IGNORED', context=cmd, line=line)


def check_identity(ell, addr):
    for attempt in (1, 2):
        reply = ell_query(ell, f'{addr}in', f'{addr}IN')
        if reply == ELL_ID[addr]:
            ppr = int(reply[-8:], 16)
            if ppr != PULSES_PER_REV:
                raise SequenceAbort(f'ELL{addr} reports {ppr} pulses/rev, '
                                    f'script assumes {PULSES_PER_REV}')
            log('ELL.ID_OK', addr=addr)
            return
        log('ELL.ID_MISMATCH', addr=addr, attempt=attempt, got=repr(reply))
    raise SequenceAbort(f'Unexpected identity reply from ELL{addr}: {reply!r} '
                        f'(expected {ELL_ID[addr]!r}). Wrong device, or bus problem.')


def home(ell, addr):
    ell_drain(ell, f'{addr}ho')
    log('ELL.TX', cmd=f'{addr}ho')
    ell.write_line(f'{addr}ho')
    kind, val = ell_wait(ell, addr, HOME_TIMEOUT_S, f'{addr}ho')
    if kind != 'PO':
        raise SequenceAbort(f'ELL{addr} homing failed ({kind} {val})')
    log('ELL.HOMED', addr=addr, pos=val)
    return val


def move_ell(ell, addr, target, frame):
    """Move to target (deg), verify the reported position, retry, else abort.

    Returns (position_deg, attempts)."""
    cmd = f'{addr}ma{deg_to_hex(target)}'
    for attempt in range(1, MOVE_TRIES + 1):
        ell_drain(ell, cmd)
        log('ELL.TX', frame=frame, addr=addr, deg=target, attempt=attempt, cmd=cmd)
        t0 = time.time()
        ell.write_line(cmd)
        kind, val = ell_wait(ell, addr, MOVE_TIMEOUT_S, cmd)
        dt = round(time.time() - t0, 3)
        if kind == 'PO':
            err = ang_err(val, target)
            log('ELL.DONE', frame=frame, addr=addr, pos=val, err=round(err, 3), dt=dt)
            if err <= POS_TOL:
                return val, attempt
            log('ELL.MISMATCH', frame=frame, addr=addr, pos=val, want=target,
                err=round(err, 3), attempt=attempt)
        elif kind == 'GS':
            log('ELL.STATUS', frame=frame, addr=addr, code=val, attempt=attempt)
        else:
            log('ELL.TIMEOUT', frame=frame, addr=addr, deg=target, waited=dt,
                attempt=attempt)
        time.sleep(0.2)                  # let a late reply arrive; drained next attempt
    raise SequenceAbort(f'ELL{addr} could not reach {target} deg in {MOVE_TRIES} '
                        f'attempts (frame {frame})')


# =============================================================================
# ARDUINO / SCANIMAGE TRIGGER
# =============================================================================
def wait_for_frame_done(ard, timeout):
    deadline = time.time() + timeout
    start = time.time()
    while True:
        raw = ard.readline(deadline)
        if raw is None:
            return False
        msg = decode(raw)
        log('ARD.RX', msg=msg, raw=repr(raw), t=round(time.time() - start, 3))
        if msg == 'FRAME_DONE':
            return True


def fire_trigger(ard, frame, attempt):
    stale = ard.drain()
    if stale:
        log('ARD.STALE_PRE_TRIG', frame=frame, attempt=attempt, data=repr(stale))
    log('ARD.TRIG', frame=frame, attempt=attempt)
    t0 = time.time()
    ard.write_line('on')
    time.sleep(0.05)
    ard.write_line('off')
    return t0


def wait_for_scanimage(ard, probe_wait):
    """First frame: repeat the trigger until ScanImage answers.

    A trigger that arrives before ScanImage has armed is ignored and takes no
    frame, so it is safe to repeat -- as long as the repeats are spaced by more
    than a frame (probe_wait), so a trigger that WAS accepted is never repeated.
    Returns (attempts, trigger-to-FRAME_DONE time)."""
    t_start = time.time()
    attempt = 0
    while time.time() - t_start < READY_TIMEOUT_S:
        attempt += 1
        t0 = fire_trigger(ard, 1, attempt)
        if wait_for_frame_done(ard, probe_wait):
            dt = time.time() - t0
            log('ARD.FRAME_DONE', frame=1, attempt=attempt, dt=round(dt, 3),
                waited_for_scanimage=round(t0 - t_start, 1))
            if attempt > 1:
                print(f'ScanImage ready after {t0 - t_start:.0f} s.')
            return attempt, dt
        if attempt == 1:
            print('Waiting for ScanImage to be ready (LOOP pressed? shutter open?) ...')
        log('ARD.NOT_READY', attempt=attempt, waited=round(time.time() - t_start, 1))
    raise SequenceAbort(f'ScanImage did not answer the first trigger within '
                        f'{READY_TIMEOUT_S} s -- is LOOP running with external triggering?')


def trigger_and_wait(ard, frame, timeout):
    """Fire the trigger; retry only if no FRAME_DONE came back. Returns attempts."""
    for attempt in range(1, MAX_TRIG_TRIES + 1):
        t0 = fire_trigger(ard, frame, attempt)
        if wait_for_frame_done(ard, timeout):
            log('ARD.FRAME_DONE', frame=frame, attempt=attempt,
                dt=round(time.time() - t0, 3), leftover=ard.ser.in_waiting + len(ard.buf))
            return attempt
        log('ARD.DROP', frame=frame, attempt=attempt)
        time.sleep(REARM_DELAY)
        # a FRAME_DONE that arrived just after the timeout means the frame WAS taken
        if wait_for_frame_done(ard, 0.05):
            log('ARD.LATE_FRAME_DONE', frame=frame, attempt=attempt)
            return attempt
    raise SequenceAbort(f'No FRAME_DONE for frame {frame} after {MAX_TRIG_TRIES} triggers')


# =============================================================================
# SEQUENCE
# =============================================================================
def load_sequence(path):
    hwp = pd.read_excel(path, usecols=HWP_COL).iloc[FIRST_DATA_ROW:, 0]
    qwp = pd.read_excel(path, usecols=QWP_COL).iloc[FIRST_DATA_ROW:, 0]
    hwp = pd.to_numeric(hwp, errors='coerce').dropna().astype(float).tolist()
    qwp = pd.to_numeric(qwp, errors='coerce').dropna().astype(float).tolist()
    if len(hwp) != len(qwp):
        raise SequenceAbort(f'Sequence has {len(hwp)} HWP angles but {len(qwp)} QWP angles')
    seq = list(zip(hwp, qwp))
    if N_STATES is not None:
        if len(seq) < N_STATES:
            raise SequenceAbort(f'Sequence has only {len(seq)} states, N_STATES = {N_STATES}')
        if len(seq) > N_STATES:
            log('SEQUENCE.TRUNCATED', rows=len(seq), used=N_STATES, ignored=seq[N_STATES:])
        seq = seq[:N_STATES]
    return seq


def run_sequence(ell, ard, sequence, csv, frame_s):
    """frame_s: time ScanImage needs per trigger (frame period x frames per
    acquisition), or FRAME_TIME_MAX_S if unknown."""
    probe_wait = 2 * frame_s + 0.5
    timeout = max(3.0, 2 * frame_s + 2.0)
    retries = []
    for idx in tqdm(range(len(sequence))):
        frame = idx + 1
        hwp, qwp = sequence[idx]
        f_t0 = time.perf_counter()
        log('FRAME.START', frame=frame, hwp=hwp, qwp=qwp)

        s = time.perf_counter()
        pos0, a0 = move_ell(ell, HWP_ADDR, hwp, frame)
        t_hwp = time.perf_counter() - s

        s = time.perf_counter()
        pos2, a2 = move_ell(ell, QWP_ADDR, qwp, frame)
        t_qwp = time.perf_counter() - s

        time.sleep(REARM_DELAY)
        s = time.perf_counter()
        if idx == 0:
            trig_attempts, dt_first = wait_for_scanimage(ard, probe_wait)
            # later frames: also allow 3x the measured trigger-to-FRAME_DONE time
            timeout = max(timeout, 3 * dt_first + 1.0)
        else:
            trig_attempts = trigger_and_wait(ard, frame, timeout)
            if trig_attempts > 1:
                retries.append(frame)
        t_trig = time.perf_counter() - s

        t_total = time.perf_counter() - f_t0
        flags = []
        if t_total > SLOW_FRAME_S:
            flags.append('SLOW')
        if a0 > 1:
            flags.append(f'HWP_RETRY{a0}')
        if a2 > 1:
            flags.append(f'QWP_RETRY{a2}')
        if trig_attempts > 1:
            flags.append(f'WAITED_FOR_SI{trig_attempts}' if idx == 0
                         else f'TRIG_RETRY{trig_attempts}')
        flagstr = ';'.join(flags) if flags else 'ok'
        log('FRAME.END', frame=frame, t_total=round(t_total, 3), t_hwp=round(t_hwp, 3),
            t_qwp=round(t_qwp, 3), t_trig=round(t_trig, 3), flags=flagstr)
        if csv:
            csv.write(f'{frame},{hwp},{qwp},{pos0},{pos2},'
                      f'{ang_err(pos0, hwp):.3f},{ang_err(pos2, qwp):.3f},'
                      f'{t_hwp:.3f},{t_qwp:.3f},{t_trig:.3f},{t_total:.3f},'
                      f'{trig_attempts},{flagstr}\n')
            csv.flush()
    return retries


# =============================================================================
# MOVE LOGS NEXT TO THE SCANIMAGE DATA
# =============================================================================
def read_handoff(session_start):
    """Read pshg_saveinfo.m's hand-off file. Returns (dict, '') or (None, reason)."""
    f = SI_HANDOFF_FILE
    if not os.path.exists(f):
        return None, 'no ScanImage hand-off file (is pshg_saveinfo set up in ScanImage?)'
    if os.path.getmtime(f) < session_start - SI_HANDOFF_MAX_AGE_S:
        return None, 'ScanImage hand-off file is old (GRAB/LOOP not pressed for this run?)'
    info = {}
    with open(f, encoding='utf-8', errors='replace') as fh:
        for line in fh:
            if '=' in line:
                k, v = line.rstrip('\r\n').split('=', 1)
                info[k.strip()] = v.strip()
    return info, ''


def _num(info, key):
    try:
        v = float(info.get(key, 'nan'))
    except ValueError:
        return None
    return v if v == v else None          # NaN -> None


def check_scanimage_settings(session_start, n_frames):
    """Compare ScanImage's LOOP settings with the sequence before any trigger.
    Returns the time ScanImage needs per trigger (s)."""
    info, why = read_handoff(session_start)
    if info is None:
        print(f'Note: {why}. Cannot check ScanImage settings; assuming frames up to '
              f'{FRAME_TIME_MAX_S} s.')
        log('SI.SETTINGS', status='unknown', why=why)
        return FRAME_TIME_MAX_S
    period = _num(info, 'frame_period')
    acqs = _num(info, 'acqs_per_loop')
    fpa = _num(info, 'frames_per_acq')
    log('SI.SETTINGS', frame_period=period, acqs_per_loop=acqs, frames_per_acq=fpa,
        logging=info.get('logging'), path=info.get('path'))
    if acqs is not None and int(acqs) != n_frames:
        raise SequenceAbort(f'ScanImage LOOP is set to {int(acqs)} acquisitions but the '
                            f'sequence has {n_frames} states. Fix it in ScanImage and '
                            'press LOOP again.')
    if fpa is not None and int(fpa) != 1:
        raise SequenceAbort(f'ScanImage takes {int(fpa)} frames per trigger; the Arduino '
                            'reports every frame, so the waveplates would move during '
                            'the acquisition. Set frames per acquisition to 1.')
    if period is None:
        return FRAME_TIME_MAX_S
    return period * (fpa or 1)


def scanimage_save_info(session_start):
    """Hand-off info for moving the logs (needs saving on and a real folder)."""
    info, why = read_handoff(session_start)
    if info is None:
        return None, why
    if info.get('logging') != '1':
        return None, 'saving is switched off in ScanImage'
    if not info.get('path') or not os.path.isdir(info['path']):
        return None, f"ScanImage save folder not found: {info.get('path')!r}"
    return info, ''


def move_logs_to_data(paths, session_start):
    """Move the run's .log/.csv into ScanImage's save folder, named after the
    TIFF written during this run. Leaves them where they are if that fails."""
    info, why = scanimage_save_info(session_start)
    if info is None:
        print(f'Logs left in the sequence folder: {why}')
        return
    folder = info['path']
    # name after the newest TIFF written since this run started, if there is one
    tifs = [t for t in glob.glob(os.path.join(folder, '*.tif'))
            if os.path.getmtime(t) >= session_start - 60]
    if tifs:
        base = os.path.splitext(os.path.basename(max(tifs, key=os.path.getmtime)))[0]
    else:
        base = info.get('stem') or 'pshg'
    stamp = os.path.basename(paths[0]).replace('pshg_diag_', '').rsplit('.', 1)[0]
    for p in paths:
        if not p or not os.path.exists(p):
            continue
        ext = os.path.splitext(p)[1]
        dest = os.path.join(folder, f'{base}_pshg_diag{ext}')
        if os.path.exists(dest):                # don't overwrite an earlier run's log
            dest = os.path.join(folder, f'{base}_pshg_diag_{stamp}{ext}')
        try:
            shutil.move(p, dest)
            print(f'Log moved to {dest}')
        except OSError as e:
            print(f'(could not move {p} to {folder}: {e})')


def main():
    global _logfile, _csvfile
    log_dir = os.path.dirname(fullFileName) or os.getcwd()
    stamp = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
    log_path = os.path.join(log_dir, f'pshg_diag_{stamp}.log')
    csv_path = os.path.join(log_dir, f'pshg_diag_{stamp}.csv')

    session_start = time.time()
    ell_ser = ard_ser = None
    completed = False
    n_frames = 0
    try:
        if DIAG:
            _logfile = open(log_path, 'w', encoding='utf-8')
            _csvfile = open(csv_path, 'w', encoding='utf-8')
            _csvfile.write('frame,hwp_cmd,qwp_cmd,hwp_pos,qwp_pos,hwp_err,qwp_err,'
                           't_hwp_s,t_qwp_s,t_trig_s,t_total_s,trig_attempts,flags\n')
            _csvfile.flush()
        log('SESSION.START', log=log_path, csv=csv_path, file=os.path.basename(fullFileName))

        sequence = load_sequence(fullFileName)
        n_frames = len(sequence)
        log('SEQUENCE', n=n_frames, states=sequence)
        frame_s = check_scanimage_settings(session_start, n_frames)

        ell_ser = serial.Serial(port=ELL_PORT, baudrate=9600, parity=serial.PARITY_NONE,
                                stopbits=serial.STOPBITS_ONE, timeout=0.05)
        ard_ser = serial.Serial(port=ARD_PORT, baudrate=9600, timeout=0.05)
        t_ard_open = time.time()
        ell, ard = LineReader(ell_ser, 'ELL'), LineReader(ard_ser, 'ARD')
        ell_ser.reset_input_buffer()

        check_identity(ell, HWP_ADDR)
        check_identity(ell, QWP_ADDR)
        print(f'Starting position of HWP = {home(ell, HWP_ADDR)} deg')
        print(f'Starting position of QWP = {home(ell, QWP_ADDR)} deg\n')

        # Arduino reset on port open: make sure it has booted, then clear its output
        time.sleep(max(0.0, ARD_BOOT_WAIT_S - (time.time() - t_ard_open)))
        stale = ard.drain()
        if stale:
            log('ARD.BOOT_OUTPUT', data=repr(stale))

        print('Loop starts\n')
        log('LOOP.START')
        retries = run_sequence(ell, ard, sequence, _csvfile, frame_s)
        completed = True

        log('LOOP.END', frames=n_frames, trigger_retries=retries)
        if retries:
            warn(f'Trigger was retried for frame(s) {retries}. If a missing FRAME_DONE '
                 f'was really a lost message, ScanImage holds up to '
                 f'{n_frames + len(retries)} frames instead of {n_frames}: check the '
                 'count, and drop the extra frame after each retried one.')

    except SequenceAbort as e:
        log('ABORT', reason=str(e))
        print(f'\n*** pSHG sequence ABORTED: {e}')
    except (serial.SerialException, OSError) as e:
        log('ABORT', reason=f'{type(e).__name__}: {e}')
        print(f'\n*** pSHG sequence ABORTED (serial/file error): {e}')
        print('*** If a port is busy, close other programs using it; in Spyder, '
              'Consoles > Restart kernel.')
    except KeyboardInterrupt:
        log('ABORT', reason='stopped by user')
        print('\n*** pSHG sequence stopped by user')
    finally:
        for s in (ell_ser, ard_ser):
            if s is not None:
                try:
                    s.close()
                except Exception:
                    pass
        if not completed:
            print('*** ScanImage is probably still waiting for triggers: stop the '
                  'acquisition there before re-running.')
            beep(3)
        log('SESSION.END', completed=completed)
        for f in (_csvfile, _logfile):
            if f:
                f.close()
        if _logfile:
            move_logs_to_data([log_path, csv_path], session_start)
        _csvfile = _logfile = None

    if completed:
        if winsound:
            winsound.Beep(1000, 300)
            time.sleep(0.1)
            winsound.Beep(600, 300)
    return completed


if __name__ == '__main__':
    main()
