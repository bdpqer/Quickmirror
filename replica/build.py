# -*- coding: utf-8 -*-
"""把复刻程序打包为单文件 exe（内嵌 scrcpy 引擎与 ADB）"""
import os
import sys
import shutil
import subprocess
from pathlib import Path

BASE = Path(__file__).resolve().parent
PY = sys.executable
OUT = BASE.parent
NAME = os.environ.get("QM_BUILD_NAME", "Infinite Screen Casting")

# 只内嵌必要运行时文件，排除许可/脚本/图片以减小体积
RUNTIME_SRC = BASE / "assets" / "runtime" / "scrcpy-win64-v5.0.1"

cmd = [
    PY, "-m", "PyInstaller",
    "--onefile",
    "--windowed",
    "--icon", str(BASE / "assets" / "app_icon.ico"),
    "--clean",
    "--noconfirm",
    "--name", NAME,
    "--distpath", str(OUT),
    "--workpath", str(BASE / "build"),
    "--specpath", str(BASE),
    "--add-data", f"{RUNTIME_SRC}{os.pathsep}assets/runtime/scrcpy-win64-v5.0.1",
    "--add-data", f"{BASE / 'assets' / 'app_icon.ico'}{os.pathsep}assets",
    "--add-data", f"{BASE / 'assets' / 'app_icon.png'}{os.pathsep}assets",
    "--add-data", f"{BASE / 'assets' / 'runtime_badge.png'}{os.pathsep}assets",
    "--hidden-import", "tkinter",
    str(BASE / "app.py"),
]

print("执行打包命令:")
print(" ".join(str(c) for c in cmd))
r = subprocess.run([str(c) for c in cmd], cwd=str(BASE))
if r.returncode != 0:
    print("打包失败")
    sys.exit(r.returncode)

exe = OUT / f"{NAME}.exe"
print(f"\n打包完成: {exe}")
print(f"大小: {exe.stat().st_size / 1024 / 1024:.1f} MB")
