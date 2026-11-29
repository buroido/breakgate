# external_process.py
"""休憩中に動かすスクリプト / アプリの起動と停止"""
import os
import shutil
import subprocess
import sys
import time

# stop_external() の戻り値
STOPPED = "stopped"                # 停止できた
ALREADY_EXITED = "already_exited"  # 停止する前に終了していた
FAILED = "failed"                  # 停止できなかった

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _is_windows():
    return sys.platform.startswith("win")


def _child_env():
    """子プロセス用の環境変数。
    exe 版では PyInstaller の一時フォルダが PATH や Qt の設定に入っており、
    そのまま渡すと別の Python / アプリが誤った DLL を読み込むため取り除く。"""
    env = os.environ.copy()
    bundle = getattr(sys, "_MEIPASS", None)
    if not bundle:
        return env
    prefix = os.path.normcase(os.path.abspath(bundle))
    for key, value in list(env.items()):
        if key.startswith("_PYI_"):
            del env[key]
            continue
        parts = value.split(os.pathsep)
        kept = [p for p in parts if not os.path.normcase(p).startswith(prefix)]
        if len(kept) == len(parts):
            continue
        if any(kept):
            env[key] = os.pathsep.join(kept)
        else:
            del env[key]
    return env


def _popen(args, **kwargs):
    """exe 版の DLL 検索先を子プロセスへ引き継がせずに起動する"""
    bundle = getattr(sys, "_MEIPASS", None)
    kernel32 = None
    if bundle and _is_windows():
        import ctypes
        kernel32 = ctypes.windll.kernel32
        kernel32.SetDllDirectoryW(None)
    try:
        return subprocess.Popen(args, env=_child_env(), **kwargs)
    finally:
        if kernel32:
            kernel32.SetDllDirectoryW(bundle)


def _works_as_python(command):
    """実際に Python として動くか（Microsoft Store へ誘導するだけの python.exe を除く）"""
    try:
        proc = _popen(
            command + ["-c", "import sys"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, creationflags=_NO_WINDOW,
        )
    except OSError:
        return False
    try:
        return proc.wait(timeout=10) == 0
    except subprocess.TimeoutExpired:
        proc.kill()
        return False


def find_python_command():
    """スクリプトを実行する Python のコマンド。見つからなければ None。
    exe 版の sys.executable は Python ではなくアプリ自身なので、PC 内の Python を探す。"""
    if not getattr(sys, "frozen", False):
        return [sys.executable]
    path = _child_env().get("PATH")
    for name, options in (("python", []), ("py", ["-3"]), ("python3", [])):
        exe = shutil.which(name, path=path)
        if exe and _works_as_python([exe] + options):
            return [exe] + options
    return None


def launch_script(python_command, script_path):
    return {"proc": _popen(python_command + [script_path]), "app_name": None}


def launch_app(path):
    """Windows は .exe を直接、macOS は .app を open 経由で起動する"""
    if sys.platform == "darwin":
        app_name = os.path.basename(path)
        if app_name.lower().endswith(".app"):
            app_name = app_name[:-4]
        return {"proc": _popen(["open", path]), "app_name": app_name}
    return {"proc": _popen([path]), "app_name": None}


def stop_external(run):
    """launch_* の戻り値を受けて停止する。結果（STOPPED など）を返す。"""
    if run["app_name"]:
        return _stop_mac_app(run["app_name"])

    proc = run["proc"]
    if proc.poll() is not None:
        return ALREADY_EXITED
    try:
        if _is_windows():
            # py.exe 経由の Python など、子プロセスも含めて停止する
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, creationflags=_NO_WINDOW, timeout=10,
            )
        else:
            proc.terminate()
        proc.wait(timeout=5)
    except (OSError, subprocess.SubprocessError):
        try:
            proc.kill()
            proc.wait(timeout=2)
        except (OSError, subprocess.SubprocessError):
            pass
    return STOPPED if proc.poll() is not None else FAILED


def _stop_mac_app(app_name):
    try:
        subprocess.run(
            ["osascript", "-e", f'tell application "{app_name}" to quit'],
            check=False,
        )
        time.sleep(1.0)
        # まだ残っている場合の保険
        if shutil.which("pkill"):
            subprocess.run(["pkill", "-x", app_name], check=False)
    except OSError:
        return FAILED
    return STOPPED
