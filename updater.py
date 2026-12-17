"""Vicky.exe updates itself from the repository's GitHub Releases ("/update" in the local chat).

Each Windows build is published as a release "vicky-b<build number>" with Vicky-windows.zip (public, no
sign-in needed). /update downloads the newest one, unpacks it next to the program, and a small batch file
swaps in the new Vicky.exe and _internal after this process exits, then starts Vicky again.
Your files (.env, obk_ref_bundle.json, bim_index.db, documents.xlsx, results, admin_jobs.json) are untouched.
"""
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import zipfile

from app_paths import APP_DIR, FROZEN, RESOURCE_DIR

log = logging.getLogger("vicky")

REPO = os.getenv("VICKY_UPDATE_REPO", "keur1234/AniChan_RealAI")
LATEST_API = f"https://api.github.com/repos/{REPO}/releases/latest"
ASSET_NAME = "Vicky-windows.zip"
BUILD_INFO = os.path.join(RESOURCE_DIR, "build_info.json")
UPDATE_DIR = os.path.join(APP_DIR, "_update")


def current_build():
    """{'build': int, 'sha': str, 'date': str} written by the build, or {} when running from source."""
    try:
        with open(BUILD_INFO, encoding="utf-8") as f:
            info = json.load(f)
        info["build"] = int(info.get("build", 0))
        return info
    except (OSError, ValueError):
        return {}


def latest_release():
    """{'build', 'tag', 'url', 'notes', 'date'} of the newest release, or raises."""
    import requests
    r = requests.get(LATEST_API, headers={"Accept": "application/vnd.github+json", "User-Agent": "vicky-updater"},
                     timeout=20)
    r.raise_for_status()
    rel = r.json()
    asset = next((a for a in rel.get("assets", []) if a.get("name") == ASSET_NAME), None)
    if not asset:
        raise RuntimeError(f"release {rel.get('tag_name')} has no {ASSET_NAME}")
    m = re.search(r"(\d+)$", rel.get("tag_name", ""))
    return {"build": int(m.group(1)) if m else 0, "tag": rel.get("tag_name", ""), "url": asset["browser_download_url"],
            "notes": (rel.get("body") or "").strip(), "date": (rel.get("published_at") or "")[:10]}


def status_text():
    cur = current_build()
    lines = [f"Vicky build ปัจจุบัน: {cur['build']} ({cur.get('date', '')})" if cur else "รันจาก Python (ไม่ใช่ Vicky.exe)"]
    try:
        new = latest_release()
    except Exception as e:
        return "\n".join(lines + [f"เช็กรุ่นใหม่ไม่ได้: {e}"])
    if cur and new["build"] > cur["build"]:
        lines.append(f"มีรุ่นใหม่: build {new['build']} ({new['date']}) พิมพ์ /update เพื่ออัปเดต")
        if new["notes"]:
            lines.append("มีอะไรใหม่: " + new["notes"].splitlines()[0][:200])
    elif cur:
        lines.append(f"เป็นรุ่นล่าสุดแล้ว (build ล่าสุด {new['build']})")
    else:
        lines.append(f"build ล่าสุดบน GitHub: {new['build']} ({new['date']})")
    return "\n".join(lines)


def newer_available():
    """The newest release if it is newer than this program, else None (no network errors raised)."""
    cur = current_build()
    if not cur:
        return None
    try:
        new = latest_release()
    except Exception as e:
        log.info("Update check failed: %s", e)
        return None
    return new if new["build"] > cur["build"] else None


def download_and_stage(release, progress=None):
    """Download and unpack the release into _update/new. Returns the folder with the new Vicky.exe."""
    import requests
    shutil.rmtree(UPDATE_DIR, ignore_errors=True)
    os.makedirs(UPDATE_DIR, exist_ok=True)
    zip_path = os.path.join(UPDATE_DIR, ASSET_NAME)
    with requests.get(release["url"], stream=True, timeout=60, headers={"User-Agent": "vicky-updater"}) as r:
        r.raise_for_status()
        with open(zip_path, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                f.write(chunk)
    new_dir = os.path.join(UPDATE_DIR, "new")
    with zipfile.ZipFile(zip_path) as z:
        for name in z.namelist():                      # never write outside the update folder
            target = os.path.realpath(os.path.join(new_dir, name))
            if not target.startswith(os.path.realpath(new_dir) + os.sep):
                raise RuntimeError(f"unexpected path in the update: {name}")
        z.extractall(new_dir)
    if not os.path.isfile(os.path.join(new_dir, "Vicky.exe")):
        raise RuntimeError("Vicky.exe not found in the update")
    return new_dir


def apply_and_restart(new_dir, port):
    """Write and start the batch file that replaces the program once this process has exited."""
    pid = os.getpid()
    bat = os.path.join(UPDATE_DIR, "apply_update.bat")
    with open(bat, "w", encoding="utf-8") as f:
        f.write(f"""@echo off
chcp 65001 >nul
echo กำลังอัปเดต Vicky... รอโปรแกรมเดิมปิด
:wait
tasklist /FI "PID eq {pid}" 2>nul | find "{pid}" >nul && (timeout /t 1 /nobreak >nul & goto wait)
rmdir /s /q "{APP_DIR}\\_internal"
robocopy "{new_dir}" "{APP_DIR}" /E /NFL /NDL /NJH /NJS /NP >nul
start "" "{APP_DIR}\\Vicky.exe" --no-browser --port {port}
""")
    subprocess.Popen(["cmd", "/c", bat], cwd=APP_DIR, creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))
    log.info("Update staged; restarting")
    os._exit(0)


def update(port, notify):
    """Background job for /update: download, stage, then restart into the new build."""
    try:
        release = newer_available()
        if not release:
            notify("เป็นรุ่นล่าสุดแล้วค่ะ ไม่ต้องอัปเดต")
            return
        notify(f"กำลังโหลด build {release['build']}...")
        new_dir = download_and_stage(release)
        notify(f"โหลด build {release['build']} เสร็จแล้ว กำลังเปิดโปรแกรมใหม่ หน้าแชทจะรีเฟรชเองในไม่กี่วินาที")
        import threading
        threading.Timer(2.0, apply_and_restart, [new_dir, port]).start()   # let the page get the message first
    except Exception as e:
        log.exception("Update failed")
        notify(f"อัปเดตไม่สำเร็จ: {e}")


def cleanup_after_update():
    """Remove the unpacked update left from a previous /update (the batch file itself may still be there)."""
    if FROZEN:
        shutil.rmtree(os.path.join(UPDATE_DIR, "new"), ignore_errors=True)
        try:
            os.remove(os.path.join(UPDATE_DIR, ASSET_NAME))
        except OSError:
            pass


if __name__ == "__main__":                      # python updater.py: show the versions
    print(status_text())
    sys.exit(0)
