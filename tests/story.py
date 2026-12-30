"""WSL: python3 tests/story.py [ssh -tt loopback-host] after building target/story.exe."""

import os
from pathlib import Path
import re
import select
import shlex
import signal
import subprocess
import sys
import tempfile
import time

from terminal import decode_sixel, resize


def background(frame, size):
    (width, height), pixels = decode_sixel(frame)
    assert (width, height) == size
    index = pixels[height // 4 * width + width // 4]
    color = re.search(rb"#%d;2;(\d+);(\d+);(\d+)" % index, frame)
    return tuple(round(int(v) * 255 / 100) for v in color.groups()) if color else ()


def play(home, steps, *args, attach=False, duplicate=False, expected_exit=0, audio=False, menu=None,
         size=(960, 540), samples=None):
    master, slave = os.openpty()
    resize(slave, size[1] // 20 + 3, size[0] // 8)
    env = dict(os.environ, XDG_DATA_HOME=home, TERM="dumb",
               PATH=f"{Path('target').resolve()}:{os.environ['PATH']}")
    exe = Path(home, "story.exe") if audio else Path("target/story.exe")
    cmd = ["target/debug/loli", "play", "story", "--size", "%dx%d" % size, "--",
           str(exe.resolve(strict=True)), *args]
    if audio:
        cmd.append("-audio_on")
    if attach:
        cmd = ["target/debug/loli", "attach"]
    if menu is not None:
        cmd = ["target/debug/loli"]
    if sys.argv[1:]:
        remote = (f'cd {shlex.quote(os.getcwd())} && PATH="$PWD/target:$PATH" '
                  f'XDG_DATA_HOME={shlex.quote(home)} exec {shlex.join(cmd)}')
        cmd = [*sys.argv[1:], remote]
    child = subprocess.Popen(cmd, env=env, pass_fds=(slave,), preexec_fn=lambda: os.login_tty(slave))
    try:
        buf = bytearray()
        prompts = bytearray()
        deadline = time.monotonic() + 90  # Wine may need to initialize the prefix.
        seen = ()
        sent = None
        received = 0
        while child.poll() is None:
            if time.monotonic() > deadline:
                raise TimeoutError(f"remaining={steps}, last color={seen}, output={buf[-300:]!r}")
            if not select.select([master], [], [], 0.1)[0]:
                continue
            block = os.read(master, 65536)
            received += len(block)
            buf.extend(block)
            if menu is not None:
                prompts.extend(block)
                if "Finished. Press Enter to go back > ".encode() in prompts:
                    os.write(master, b"\n")
                    prompts[:] = prompts.replace("Finished. Press Enter to go back > ".encode(), b"")
                assert "Action failed. Press Enter to go back".encode() not in prompts, prompts[-1200:]
                if "Select a game or action > ".encode() in prompts:
                    assert menu, prompts[-800:]
                    expected, keys = menu.pop(0)
                    assert expected.encode() in prompts, (expected, prompts[-800:])
                    os.write(master, (keys + "\n").encode())
                    prompts.clear()
                    buf.clear()
                    continue
                del prompts[:-4096]
            if b"\x1b[c" in buf:
                os.write(master, b"\x1b[6;20;10t\x1b[?61;4;6;7;14;21;22;23;24;28;32;42;52c")
                del buf[:buf.index(b"\x1b[c") + 3]
            while (end := buf.find(b"\x1b\\")) >= 0:
                start = buf.find(b"\x1bP", 0, end)
                frame = bytes(buf[start:end + 2])
                del buf[:end + 2]
                if start < 0 or not steps:
                    continue
                seen = background(frame, size)
                expected, key = steps[0]
                if seen and all(abs(a - b) <= 10 for a, b in zip(seen, expected)):
                    if samples is None:
                        print(f"scene {seen}, sending {key!r}", flush=True)
                    elif sent is not None:
                        samples.append(((time.monotonic() - sent) * 1000, received))
                    steps.pop(0)
                    if key is None:
                        busy = subprocess.run(["target/debug/loli", "attach"], capture_output=True)
                        assert busy.returncode == 1 and "Another terminal".encode() in busy.stderr, busy
                        # Drop the entire foreground PTY without a viewer quit command.
                        os.killpg(child.pid, signal.SIGHUP)
                        child.wait(timeout=5)
                        return
                    sent = time.monotonic()
                    received = 0
                    os.write(master, key)
                    deadline = time.monotonic() + 15
        if duplicate:
            assert child.returncode == 1 and b"loli attach" in buf, buf[-500:]
        else:
            assert child.returncode == expected_exit and not steps and not menu, (child.returncode, steps, menu, buf[-300:])
    finally:
        os.close(master)
        os.close(slave)
        if child.poll() is None:
            os.killpg(child.pid, signal.SIGKILL)
            child.wait()


def wait_inactive():
    # The viewer may exit while systemd is still reaping Wine processes.
    deadline = time.monotonic() + 5
    while b"ActiveState=deactivating" in (state := subprocess.check_output(["target/debug/loli", "status"], timeout=3)):
        assert time.monotonic() < deadline, state
        time.sleep(0.1)
    assert b"ActiveState=inactive" in state, state


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as home:
        title, pier, signal_scene = (32, 48, 96), (24, 96, 128), (104, 56, 136)
        status = ["target/debug/loli", "status"]
        assert b"ActiveState=inactive" in subprocess.check_output(status)
        play(home, [(title, b"\r"), (pier, None)], "-audio_off")
        silent = subprocess.run(["target/debug/loli", "audio"], capture_output=True, timeout=3)
        assert silent.returncode == 1 and not silent.stdout
        state = subprocess.check_output(status)
        assert b"ActiveState=active" in state and b"StatusText=story" in state, state
        play(home, [], duplicate=True)
        play(home, [(pier, b"\r"), (signal_scene, b"\x1dq")], attach=True)
        play(home, [
            (signal_scene, b"\x7f"),
            (pier, b"\r"), (signal_scene, b"\r"), ((128, 72, 24), b"2"),
            ((144, 48, 72), b"s"), ((72, 96, 24), b"q"),
        ], attach=True)
        wait_inactive()
        assert not Path(os.environ["XDG_RUNTIME_DIR"], "loli-game").exists()
        assert subprocess.run(["target/debug/loli", "attach"], capture_output=True).returncode == 1
        prefix = Path(home, "loli/prefixes/story")
        assert (prefix / "drive_c/Game").readlink() == Path("target").resolve()
        saves = list(prefix.glob("drive_c/users/*/AppData/Local/LOLI-Story.sav"))
        assert len(saves) == 1 and saves[0].read_bytes() == b"2", saves
        # A per-game runner must reach the systemd worker and reuse the same save.
        runner = Path(home, "wine test")
        runner.write_text('#!/bin/sh\nprintf "%s\\n" "$WINEPREFIX" "$@" > "$0.args"\nexec wine "$@"\n')
        runner.chmod(0o700)
        for game, program in [("story", runner), ("other", "/bin/false")]:
            subprocess.run(["target/debug/loli", "wine", game, program],
                           env=dict(os.environ, XDG_DATA_HOME=home), check=True)
        play(home, [(title, b"l"), ((176, 64, 112), b"q")])
        wait_inactive()
        assert runner.with_suffix(".args").read_text().splitlines() == [str(prefix), r"C:\Game\story.exe"]
        subprocess.run(["target/debug/loli", "cwd", "story", "game"],
                       env=dict(os.environ, XDG_DATA_HOME=home), check=True)
        play(home, [(title, b"l"), ((176, 64, 112), b"q")], "--check-game-cwd")
        wait_inactive()
        assert runner.with_suffix(".args").read_text().splitlines() == [
            str(prefix), "start", "/wait", "/d", r"C:\Game", r"C:\Game\story.exe", "--check-game-cwd"]
        runner.write_text("#!/bin/sh\nsleep 1\nexit 17\n")
        play(home, [], expected_exit=17)
        wait_inactive()
        print("Wine + Sixel: disconnect, reconnect, exclusivity, story, save/load and cleanup OK")
