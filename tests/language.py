"""Linux PTY tests for automatic menu language. Optional: ssh -tt loopback-host."""
import os
from pathlib import Path
import select
import shlex
import subprocess
import sys
import tempfile
import termios
import time


def menu(home, response, chinese, locale="C.UTF-8", term="xterm-256color", language="auto"):
    master, slave = os.openpty()
    original = termios.tcgetattr(slave)
    cmd = ["env", f"LOLI_UI_LANG={language}", "NO_COLOR=1", f"XDG_DATA_HOME={home}", f"TERM={term}",
           f"LC_ALL={locale}", "target/debug/loli"]
    if sys.argv[1:]:
        cmd = [*sys.argv[1:], f"cd {shlex.quote(os.getcwd())} && exec {shlex.join(cmd)}"]
    proc = subprocess.Popen(cmd, stdin=slave, stdout=slave, stderr=slave)
    output = bytearray()

    def wait_for(prompt):
        end = time.monotonic() + 8
        while prompt.encode() not in output:
            assert time.monotonic() < end and proc.poll() is None, output[-500:]
            if select.select([master], [], [], 0.1)[0]:
                output.extend(os.read(master, 8192))

    try:
        if response is not None:
            wait_for("\033[6n")
            if response:
                os.write(master, response)
            output.clear()
        en, zh = "Select a game or action > ", "选择游戏或操作 > "
        wait_for(zh if chinese else en)
        assert b"[Z] EN/ZH" in output
        assert b"\033[6n" not in output
        if not chinese:
            assert output.isascii(), output[-500:]
        else:
            os.write(master, b"c\n1\n")
            wait_for("选择管理操作 > ")
            assert "自动寻找配置".encode() in output
            os.write(master, b"l\n")
            wait_for("原始报告")
            assert "画面变化".encode() in output
            os.write(master, b"f\n3\n2\n")
            wait_for("帧率上限  15")
            os.write(master, b"b\n")
        output.clear()
        os.write(master, b"z\n")
        wait_for(en if chinese else zh)
        if chinese:
            output.clear()
            os.write(master, b"c\n1\nl\n")
            wait_for("Raw report")
            assert b"FPS cap  15" in output and b"Display changed" in output
            os.write(master, b"b\n")
        os.write(master, b"q\n")
        assert proc.wait(timeout=5) == 0
        assert termios.tcgetattr(slave) == original
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        os.close(master)
        os.close(slave)


with tempfile.TemporaryDirectory() as tmp:
    home = Path(tmp)
    (home/"loli/games").mkdir(parents=True)
    (home/"story.exe").touch()
    (home/"loli/reports").mkdir()
    report = home/"loli/reports/story.json"
    report.write_text('{"state":"试配中","attempts":[{"label":"当前配置","result":"画面变化"}]}')
    original = report.read_bytes()
    (home/"loli/games/story.toml").write_text(f'exe = "{home}/story.exe"\nsize = "960x540"\naudio = false\n')
    menu(home, b"\033[7;5R", True)
    assert report.read_bytes() == original
    menu(home, b"\033[7;3R", False)
    menu(home, b"\033[0;5R", False)
    menu(home, b"", False)
    menu(home, None, False, locale="C")
    menu(home, None, False, term="dumb")
    menu(home, None, False, language="en")
    menu(home, None, True, language="zh")
    assert report.read_bytes() == original
print("Language: wide, narrow, timeout, C locale, dumb terminal and manual switch OK")
