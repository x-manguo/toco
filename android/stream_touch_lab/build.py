#!/usr/bin/env python3
"""Build StreamTouchLab APK using the local Android SDK toolchain."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import zipfile

HERE = Path(__file__).resolve().parent
TOCO_ROOT = HERE.parents[1]
TOOLCHAIN_MANIFEST = TOCO_ROOT.parent / "benchmark" / ".toolchain" / "manifest.json"
DEBUG_KEYSTORE = TOCO_ROOT.parent / "benchmark" / "fixture" / "build" / "debug.keystore"


def build_apk() -> Path:
    if not TOOLCHAIN_MANIFEST.is_file():
        raise FileNotFoundError(f"Android toolchain manifest not found: {TOOLCHAIN_MANIFEST}")
    cfg = json.loads(TOOLCHAIN_MANIFEST.read_text(encoding="utf-8"))
    jdk = Path(cfg["java_home"])
    tools = Path(cfg["build_tools"])
    android_jar = Path(cfg["android_jar"])

    out = HERE / "build"
    if out.exists():
        shutil.rmtree(out)
    (out / "classes").mkdir(parents=True)
    (out / "dex").mkdir(parents=True)

    env = dict(os.environ, JAVA_HOME=str(jdk), PATH=str(jdk / "bin") + os.pathsep + os.environ.get("PATH", ""))

    def run(*args: object) -> None:
        subprocess.run([str(a) for a in args], check=True, env=env, cwd=HERE)

    java_files = sorted(HERE.glob("*.java"))
    run(jdk / "bin" / "javac", "-encoding", "UTF-8", "-source", "8", "-target", "8", "-cp", android_jar, "-d", out / "classes", *java_files)
    run(tools / "aapt2", "link", "-o", out / "base.apk", "--manifest", HERE / "AndroidManifest.xml", "-I", android_jar)
    run(tools / "d8", "--lib", android_jar, "--min-api", "30", "--output", out / "dex", *sorted((out / "classes").rglob("*.class")))
    with zipfile.ZipFile(out / "base.apk", "a") as zf:
        zf.write(out / "dex" / "classes.dex", "classes.dex")
    apk = out / "streamtouchlab.apk"
    run(tools / "zipalign", "-f", "4", out / "base.apk", apk)
    run(tools / "apksigner", "sign", "--ks", DEBUG_KEYSTORE, "--ks-pass", "pass:android", apk)
    run(tools / "apksigner", "verify", apk)
    return apk


if __name__ == "__main__":
    print(build_apk())
