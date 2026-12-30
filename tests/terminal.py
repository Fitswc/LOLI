"""WSL: cargo build && python3 tests/terminal.py [ssh -tt loopback-host].

Requires target/farsee and xev. SSH must reach the same user and filesystem.
"""

import base64
import ctypes as ct
import fcntl
import os
from pathlib import Path
import re
import select
import shlex
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import time
import zlib


def resize(fd, rows, cols):
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, cols * 8, rows * 16))


def exercise(child, master, events):
    # Emulate just the Kitty query and RGBA direct transfers on a real PTY.
    pending = bytearray()
    pixels = bytearray()
    wire = 0
    sent = None
    resized = False
    clicked = False
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if select.select([master], [], [], 0.01)[0]:
            pending.extend(os.read(master, 65536))
            while (end := pending.find(b"\x1b\\")) >= 0:
                start = pending.find(b"\x1b_G", 0, end)
                packet = pending[start + 3:end]
                del pending[:end + 2]
                if start < 0:
                    continue
                control, _, data = packet.partition(b";")
                if b"a=q" in control:
                    ident = re.search(rb"i=(\d+)", control)[1]
                    os.write(master, b"\x1b_Gi=" + ident + b";OK\x1b\\")
                elif resized and not clicked and b"c=60,r=17" in control:
                    os.write(master, b"\x1b[<35;241;137M\x1b[<2;241;137M\x1b[<2;241;137m")
                    os.write(master, b"\x1b[<64;241;137M\x1b[<65;241;137M")
                    clicked = True
                elif data and sent is None:
                    if not pixels:
                        assert b"t=d" in control and b"f=32" in control, control
                        compressed = b"o=z" in control
                        wire = 0
                    wire += len(packet) + 5
                    pixels.extend(base64.b64decode(data, validate=True))
                    if b"m=0" in control:
                        if compressed:
                            pixels[:] = zlib.decompress(pixels)
                        assert len(pixels) == 960 * 540 * 4
                        if pixels.count(b"\xff\xff\xff") > 4096:
                            # 960x540 fills 120x34 whole cells of 8x16 pixels.
                            for x, y in [(3, 3), (959, 3), (959, 543), (3, 543), (481, 273)]:
                                pos = f";{x};{y}"
                                os.write(master, f"\x1b[<35{pos}M\x1b[<0{pos}M\x1b[<0{pos}m".encode())
                            sent = time.monotonic()
                            os.write(master, b"a\r")
                        pixels.clear()
            if b"\x1b[c" in pending:
                os.write(master, b"\x1b[?1;2c")
                pending[:] = pending.replace(b"\x1b[c", b"")
        if sent and events.exists():
            log = events.read_text()
            if not resized and all(e in log for e in (
                "MotionNotify", "ButtonRelease", "KeyPress", "KeyRelease", "keysym 0x61, a",
                "keysym 0xff0d, Return"
            )):
                elapsed = (time.monotonic() - sent) * 1000
                print(f"960x540 KGP frame: {wire} B; key to xev log: {elapsed:.1f} ms")
                # Kitty keyboard protocol, press and release a held 'b'.
                os.write(master, b"\x1b[98;1:1u")
                time.sleep(0.25)
                os.write(master, b"\x1b[98;1:3u")
                resize(master, 23, 60)
                resized = True
            if clicked and "button 5," in log:
                held = re.findall(r"Key(Press|Release) event,.*\n.*time (\d+),.*\n.*keysym 0x62, b", log)
                assert held and held[0][0] == "Press" and held[-1][0] == "Release", held
                assert int(held[-1][1]) - int(held[0][1]) >= 150, held
                hits = re.findall(r"ButtonPress event,.*\n.*root:\((\d+),(\d+)\),\n.*button (\d+),", log)
                assert hits == [
                    ("2", "1", "1"), ("958", "1", "1"), ("958", "538", "1"),
                    ("2", "538", "1"), ("480", "270", "1"), ("480", "270", "3"),
                    ("480", "270", "4"), ("480", "270", "5"),
                ], hits
                os.write(master, b"\x1dq")  # Ctrl+] q
                return Path(log.splitlines()[0])
        if child.poll() is not None:
            raise AssertionError(f"terminal exited {child.returncode}: {pending[-500:]!r}")
    log = events.read_text()[-800:] if events.exists() else "missing"
    raise TimeoutError(f"PTY timeout: {pending[-200:]!r}, xev: {log}")


def decode_sixel(frame):
    lib = ct.CDLL("libsixel.so.1")
    pixels, palette = ct.c_void_p(), ct.c_void_p()
    w, h, colors = ct.c_int(), ct.c_int(), ct.c_int()
    try:
        status = lib.sixel_decode_raw(
            frame, len(frame), ct.byref(pixels), ct.byref(w), ct.byref(h),
            ct.byref(palette), ct.byref(colors), None,
        )
        assert status == 0 and pixels.value, status
        return (w.value, h.value), ct.string_at(pixels, w.value * h.value)
    finally:
        ct.CDLL(None).free(pixels)
        ct.CDLL(None).free(palette)


def exercise_sixel(child, master, events, *, pixel=False):
    # Windows OpenSSH sends placeholder PTY pixels. CSI 16 t reports 10x20 cells.
    buf = bytearray()
    frames = 0
    sent = resized = clicked = False
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if select.select([master], [], [], 0.02)[0]:
            buf.extend(os.read(master, 65536))
        if b"\x1b[c" in buf:
            assert b"\x1b[?1016$p" in buf and b"\x1b[16t" in buf
            mode = b"\x1b[?1016;2$y" if pixel else b"\x1b[?1016;0$y"
            os.write(master, mode + b"\x1b[6;20;10t\x1b[?61;4;6;7;14;21;22;23;24;28;32;42;52c")
            del buf[:buf.index(b"\x1b[c") + 3]
        assert b"\x1b_Ga=T" not in buf
        assert b"view scale " not in buf  # Extra log rows would scroll a narrow terminal.
        while (end := buf.find(b"\x1b\\")) >= 0:
            start = buf.find(b"\x1bP", 0, end)
            before = buf[:start]
            frame = bytes(buf[start:end + 2])
            del buf[:end + 2]
            if start < 0:
                continue
            size, pixels = decode_sixel(frame)
            frames += 1
            # Check each DCS, including the initial background and subsequent xev redraw.
            if size == (960, 540):
                assert before.endswith(b"\x1b[1;13H"), (frames, size, before[-80:])
            elif pixel:
                assert resized and size == (864, 486), (frames, size)
                assert before.endswith(b"\x1b[1;17H"), before[-80:]
            else:
                assert resized and size == (600, 337), (frames, size)
                assert before.endswith((b"\x1b[H", b"\x1b[1;1H")), (frames, size, before[-80:])
            if frames == 1:
                events.with_suffix(".ready").touch()
            elif not sent and events.exists() and "MapNotify" in events.read_text() and len(set(pixels)) > 1:
                assert size == (960, 540), size
                if pixel:
                    # No prior motion: a first press on the top left must hit (0, 0).
                    os.write(master, b"\x1b[<0;121;1M\x1b[<0;121;1m")
                # Same points in both protocols. Both gutters and the status row must be inert.
                for x, y in [(12, 14), (109, 14), (61, 28),
                             (13, 1), (108, 1), (108, 27), (13, 27), (61, 14)]:
                    if pixel:
                        x, y = x * 10 - 4, y * 20 - 9
                    os.write(master, f"\x1b[<0;{x};{y}M\x1b[<0;{x};{y}m".encode())
                os.write(master, b"\r")
                sent = True
            elif resized and not clicked and size != (960, 540):
                assert b"\x1b[2J" in before
                if pixel:
                    # First pixel below the raster, then exact centre after 90% zoom.
                    os.write(master, b"\x1b[<0;593;487M\x1b[<0;593;487m")
                    os.write(master, b"\x1b[<2;593;244M\x1b[<2;593;244m")
                else:
                    os.write(master, b"\x1b[<0;31;18M\x1b[<0;31;18m")
                    os.write(master, b"\x1b[<2;31;9M\x1b[<2;31;9m")
                clicked = True
        if sent and events.exists():
            log = events.read_text()
            if not resized and "keysym 0xff0d, Return" in log:
                if pixel:
                    os.write(master, b"\x1d-")
                else:
                    resize(master, 23, 60)
                resized = True
            if clicked and "button 3," in log:
                hits = re.findall(r"ButtonPress event,.*\n.*root:\((\d+),(\d+)\),\n.*button (\d+),", log)
                expected = [("0", "0", "1")] if pixel else []
                assert hits == expected + [
                    ("5", "10", "1"), ("955", "10", "1"), ("955", "530", "1"),
                    ("5", "530", "1"), ("485", "270", "1"),
                    ("480", "270", "3") if pixel else ("488", "272", "3"),
                ], hits
                os.write(master, b"\x1dq")
                print(f"Sixel {frames} frames, pixel={pixel}, centered 960x540 -> {size}, bounds and Enter OK")
                return Path(log.splitlines()[0])
        assert child.poll() is None, buf[-250:]
    log = events.read_text()[-500:] if events.exists() else "missing"
    raise TimeoutError(f"Sixel pixel={pixel}, frames={frames}, sent={sent}, "
                       f"resize={resized}, clicked={clicked}, tail={buf[-150:]!r}, xev={log}")


def main(directory, check, **options):
    events = Path(directory, "events")
    master, slave = os.openpty()
    resize(slave, 40, 120)
    original = termios.tcgetattr(slave)
    env = dict(os.environ, TERM="xterm-kitty", PATH=f"{Path('target').resolve()}:{os.environ['PATH']}")
    cmd = [
        "target/debug/loli", "terminal", "--size", "960x540", "--", "sh", "-c",
        'echo "$XDG_RUNTIME_DIR" > "$1"; exec xev -event structure -event keyboard -event mouse >> "$1"',
        "test", str(events),
    ]
    if check is exercise_sixel:
        env["LOLI_SIXEL_PIXEL_MOUSE"] = "1"  # Must not override terminal negotiation.
        cmd[-3] = 'while [ ! -f "$1.ready" ]; do sleep 0.05; done; ' + cmd[-3]
    if sys.argv[1:]:  # Optional loopback SSH prefix; both sides share the same filesystem.
        remote = f'cd {shlex.quote(os.getcwd())} && PATH="$PWD/target:$PATH" exec {shlex.join(cmd)}'
        cmd = [*sys.argv[1:], remote]
    child = subprocess.Popen(
        cmd,
        env=env, pass_fds=(slave,), preexec_fn=lambda: os.login_tty(slave),
    )
    try:
        runtime = check(child, master, events, **options)
        deadline = time.monotonic() + 5
        while child.poll() is None and time.monotonic() < deadline:
            if select.select([master], [], [], 0.05)[0]:
                os.read(master, 65536)
        assert child.poll() == 0, f"quit failed: {child.returncode}"
        assert termios.tcgetattr(slave) == original, "TTY attributes not restored"
        deadline = time.monotonic() + 5
        while runtime.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not runtime.exists(), "session directory survived exit"
    finally:
        os.close(master)
        os.close(slave)
        if child.poll() is None:
            os.killpg(child.pid, signal.SIGKILL)
            child.wait()


if __name__ == "__main__":
    for check, options in [(exercise, {}), (exercise_sixel, {}), (exercise_sixel, {"pixel": True})]:
        with tempfile.TemporaryDirectory() as directory:
            main(directory, check, **options)
