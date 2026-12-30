"""WSL: python3 tests/audio.py [ssh loopback-host] after building story.exe."""

import array
import cmath
import math
import os
from pathlib import Path
import select
import shlex
import shutil
import subprocess as sp
import sys
import tempfile
import time
import wave

from story import play


def tone(path, frequency):
    with wave.open(str(path), "wb") as wav:
        wav.setparams((1, 2, 48000, 0, "NONE", ""))
        wav.writeframes(array.array("h", (int(6000 * math.sin(math.tau * frequency * i / 48000))
                                           for i in range(48000))).tobytes())


def capture(cmd, menu_home=None):
    with sp.Popen(cmd, stdout=sp.PIPE) as stream:
        try:
            data = bytearray()
            end = time.monotonic() + 8
            if menu_home:
                waiting = Path(os.environ["XDG_RUNTIME_DIR"], "loli-game/pulse/player.sock")
                while not waiting.is_socket():
                    assert time.monotonic() < end and stream.poll() is None
                    time.sleep(0.05)
                assert not select.select([stream.stdout], [], [], 0.1)[0]
                play(menu_home, [], menu=[("Running  story", "m\n"), ("Player notified", "q")])
                end = time.monotonic() + 8
            while data.count(b"OggS") < 30:
                assert time.monotonic() < end, "Opus stream stalled"
                if select.select([stream.stdout], [], [], 0.2)[0]:
                    block = os.read(stream.stdout.fileno(), 65536)
                    assert block, (stream.poll(), data[:80])
                    data.extend(block)
            assert data.startswith(b"OggS") and b"OpusHead" in data
            busy = sp.run(["target/debug/loli", "audio"], capture_output=True, timeout=3)
            assert busy.returncode == 1 and not busy.stdout and "Audio already connected".encode() in busy.stderr
        finally:
            stream.stdout.close()
            stream.wait(timeout=5)
    pcm = sp.check_output(["ffmpeg", "-loglevel", "error", "-i", "pipe:0", "-ac", "1",
                           "-ar", "48000", "-f", "s16le", "pipe:1"], input=data, timeout=5)
    samples = array.array("h", pcm)
    assert len(samples) > 24000
    def amplitude(freq):
        # Short windows tolerate resampling and the loop boundary.
        basis = [cmath.exp(1j * math.tau * freq * j / 48000) for j in range(2400)]
        return sum(abs(sum(s * b for s, b in zip(samples[i:i + 2400], basis)))
                   for i in range(0, len(samples) - 2400, 2400))

    game, other = amplitude(440), amplitude(1200)
    print("440 Hz game / 1200 Hz other:", round(game), round(other))
    assert game > 1e6 and game > 10 * other


if __name__ == "__main__":
    cmd = ["target/debug/loli", "audio"]
    if sys.argv[1:]:
        remote = f'cd {shlex.quote(os.getcwd())} && PATH="$PWD/target:$PATH" exec {shlex.join(cmd)}'
        cmd = [sys.argv[1], "-T", *sys.argv[2:], remote]
        sys.argv.insert(2, "-tt")
    assert b"ActiveState=inactive" in sp.check_output(["target/debug/loli", "status"])
    with tempfile.TemporaryDirectory() as home:
        shutil.copyfile("target/story.exe", Path(home, "story.exe"))
        tone(Path(home, "test.wav"), 440)
        play(home, [((32, 48, 96), b"\r"), ((24, 96, 128), b"\x1dq")], "--test-audio", audio=True)
        try:
            server = f'unix:{os.environ["XDG_RUNTIME_DIR"]}/loli-game/pulse/native'
            env = dict(os.environ, PULSE_SERVER=server)
            sp.run(["pactl", "load-module", "module-null-sink", "sink_name=other"], env=env, check=True)
            with sp.Popen(["ffmpeg", "-v", "error", "-re", "-f", "lavfi", "-i", "sine=frequency=1200",
                           "-f", "pulse", "-device", "other", "other"], env=env) as other:
                try:
                    capture(cmd)
                    assert other.poll() is None
                    sinks = sp.check_output(["pactl", "list", "short", "sinks"], env=env)
                    assert any(b"\tother\t" in row and b"RUNNING" in row for row in sinks.splitlines()), sinks
                    if sys.argv[1:]:
                        capture([*cmd[:-1], cmd[-1].removesuffix("audio") + "menu"], home)
                    else:
                        capture(cmd)
                finally:
                    other.terminate()
        finally:
            play(home, [((24, 96, 128), b"q")], attach=True)
        # The SSH viewer may exit while systemd is still stopping the audio service.
        deadline = time.monotonic() + 5
        while b"ActiveState=deactivating" in (state := sp.check_output(["target/debug/loli", "status"])):
            assert time.monotonic() < deadline, state
            time.sleep(0.1)
        assert b"ActiveState=inactive" in state, state
        stopped = sp.run(["target/debug/loli", "audio"], capture_output=True, timeout=3)
        assert stopped.returncode == 1 and not stopped.stdout
