"""Runs only in the disposable, network-isolated trial service."""
import json
import os
from pathlib import Path
import re
import socket
import struct
import subprocess as sp
import sys
import time


def windows(node):
    if node.get("window") or node.get("app_id"):
        yield node
    for child in node.get("nodes", []) + node.get("floating_nodes", []):
        yield from windows(child)


def enter():
    # Exercise the same private WayVNC input path as the SSH viewer.
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(3)
        client.connect(os.environ["XDG_RUNTIME_DIR"]+"/vnc.sock")
        with client.makefile("rb") as stream:
            if stream.read(12) != b"RFB 003.008\n":
                return False
            client.sendall(b"RFB 003.008\n")
            count = int.from_bytes(stream.read(1),"big")
            if 1 not in stream.read(count):
                return False
            client.sendall(b"\x01")
            if stream.read(4) != bytes(4):
                return False
            client.sendall(b"\x01")
            header = stream.read(24)
            if len(header)!=24:
                return False
            stream.read(min(4096,int.from_bytes(header[-4:],"big")))
            for pressed in (1,0):
                time.sleep(0.2)
                client.sendall(struct.pack(">BBHI",4,pressed,0,0xff0d))
            time.sleep(0.2)
            return True


def sound():
    if sys.argv[2] != "on":
        return "Not tested"
    try:
        samples = sp.check_output(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "pulse",
            "-server", "unix:"+os.environ["XDG_RUNTIME_DIR"]+"/pulse/native", "-i", "loli.monitor",
            "-t", "1", "-ac", "1", "-ar", "8000", "-f", "s16le", "-"], timeout=5)
        return "Signal detected" if any(abs(x)>32 for x in memoryview(samples).cast("h")) else "Silent sample"
    except (OSError, sp.SubprocessError):
        return "Capture failed"


def observe():
    limit = time.monotonic()+32
    frames = []
    visible = False
    sent = False
    last = None
    while time.monotonic() < limit:
        time.sleep(0.6)
        tree = json.loads(sp.check_output(["swaymsg", "-rt", "get_tree"], timeout=3))
        views = list(windows(tree))
        if any(re.search(r"\b(error|exception|crash|fatal|wine debugger)\b|错误|エラー|异常",
                         v.get("name") or "", re.I) for v in views):
            return dict(result="Possible error dialog")
        if not views:
            frames.clear()
            continue
        # Sample the largest game surface, excluding the compositor background.
        view = max(views, key=lambda v: v["rect"]["width"]*v["rect"]["height"])
        rect = view["rect"]
        if view["id"] != last:
            frames.clear()
            visible = False
            last = view["id"]
        if rect["width"] < 160 or rect["height"] < 120 or view.get("name") == "Wine":
            continue
        area = "{x},{y} {width}x{height}".format(**rect)
        ppm = sp.check_output(["grim","-t","ppm","-s","0.125","-g",area,"-"], timeout=3)
        pixels = ppm.split(b"\n",3)[-1]
        if not pixels:
            continue
        frames.append(pixels)
        visible |= sum(value > 20 for value in pixels) > len(pixels)//100
        if len(frames) == 4 and not sent and visible and view.get("window") and view.get("focused"):
            sent = enter()
        if len(frames) >= 9:
            changed = len(set(frames)) > 1
            response = sent and len(set(frames[:4])) == 1 and any(f != frames[3] for f in frames[4:])
            result = "Persistent black screen" if not visible else "Display changed" if changed else "Static display, verify manually"
            return dict(result=result, frames=len(frames), audio=sound(),
                        input="Display changed after keypress" if response else "Response unconfirmed" if sent else "Not sent")
    return dict(result="No stable window detected")


Path(sys.argv[1]).write_text(json.dumps(observe()))
