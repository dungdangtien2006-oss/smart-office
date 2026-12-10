"""
PlatformIO Pre/Post Upload Hook:
Tự động yêu cầu PC Gateway (gateway_app.py) tạm nhả cổng COM6 trước khi nạp firmware
và tự động kết nối lại ngay sau khi nạp xong -> Không bao giờ xung đột cổng COM6!
"""

import time
import urllib.request

Import("env")  # type: ignore
from SCons.Script import COMMAND_LINE_TARGETS  # type: ignore

GATEWAY_BASE = "http://127.0.0.1:5000"


def _pause_gateway_serial(seconds: int = 120) -> None:
    try:
        with urllib.request.urlopen(f"{GATEWAY_BASE}/api/serial/pause?seconds={seconds}", timeout=1.5) as resp:
            if resp.status == 200:
                print("[Gateway Sync] Da tam nha cong COM6 tren gateway_app.py de upload...")
                time.sleep(0.5)
    except Exception:
        pass


def before_upload(source, target, env):
    _pause_gateway_serial(90)


def after_upload(source, target, env):
    try:
        time.sleep(1.2)
        with urllib.request.urlopen(f"{GATEWAY_BASE}/api/serial/resume", timeout=1.5) as resp:
            if resp.status == 200:
                print("[Gateway Sync] Upload xong -> gateway_app.py da ket noi lai COM6!")
    except Exception:
        pass


# Nhả cổng ngay từ đầu nếu lệnh hiện tại có chứa target 'upload'
if "upload" in COMMAND_LINE_TARGETS:
    _pause_gateway_serial(120)

env.AddPreAction("upload", before_upload)
env.AddPostAction("upload", after_upload)
