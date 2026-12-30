"""Run with the same loopback SSH arguments and story fixture as tests/story.py."""

import subprocess
import tempfile

from story import play

title, pier, light = (32, 48, 96), (24, 96, 128), (104, 56, 136)
with tempfile.TemporaryDirectory() as home:
    for size in [(960, 540), (1280, 720)]:
        assert b"ActiveState=inactive" in subprocess.check_output(["target/debug/loli", "status"])
        # Warm up on the title, then alternate forward and back after each decoded scene.
        steps = [(title, b"\r")] + [(pier, b"\r"), (light, b"\x7f")] * 15 + [(pier, b"q")]
        samples = []
        play(home, steps, size=size, samples=samples)
        assert len(samples) == 31
        delays, sizes = zip(*samples[1:])
        print(f"{size}: 30/30 Sixel responses, p95 {sorted(delays)[28]:.1f} ms, "
              f"{sum(sizes)} PTY bytes, max {max(delays):.1f} ms", flush=True)
