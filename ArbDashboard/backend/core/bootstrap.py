import logging
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime
from logging.handlers import RotatingFileHandler

# [AI-2026-12-07] 修复启动崩溃：本文件顶层 import arbcore，但 sys.path 注入原在下方
# setup_logging_and_paths()(:142) 里，晚于顶层 import；runback.bat 又清空 PYTHONPATH，
# 导致从干净 cmd 启动时 `from arbcore.utils import ...` 直接 ModuleNotFoundError。
# 这里在顶层 import 前提前注入 arbcore 父目录（= backend/../../ = LOFarb/src），一劳永逸。
_ARBCORE_PARENT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))
if os.path.isdir(os.path.join(_ARBCORE_PARENT, "arbcore")) and _ARBCORE_PARENT not in sys.path:
    sys.path.insert(0, _ARBCORE_PARENT)

from arbcore.utils import silent_failures


def require_project_venv(entry_file: str) -> None:
    """Windows 开发机强制使用 ArbDashboard/.venv 启动；Linux / DASHBOARD_MODE=1 跳过。"""
    if sys.platform != "win32" or os.environ.get("ARB_DASHBOARD_MODE", "0") == "1":
        return
    if ".venv" in sys.executable.lower():
        return
    venv_py = os.path.abspath(
        os.path.join(os.path.dirname(os.path.abspath(entry_file)), "..", ".venv", "Scripts", "python.exe")
    )
    if os.path.exists(venv_py):
        sys.stderr.write("[venv] 检测到非项目 .venv 解释器，自动重定向到 .venv 启动...\n")
        try:
            os.execv(venv_py, [venv_py, os.path.abspath(entry_file)] + sys.argv[1:])
        except Exception as e:
            sys.stderr.write(f"[venv] 重定向失败: {e}\n")
    sys.stderr.write(
        "\n\033[1;91m[致命] 后端必须用项目虚拟环境启动，但未找到 ArbDashboard/.venv/Scripts/python.exe\033[0m\n"
        "[致命] 请先创建虚拟环境，或改用 ArbDashboard/backend/runback.bat 启动\n\n"
    )
    sys.exit(2)


def enforce_single_instance() -> None:
    return


class ColorFormatter(logging.Formatter):
    COLORS = {
        "DEBUG": "\033[94m",
        "INFO": "\033[92m",
        "WARNING": "\033[93m",
        "ERROR": "\033[91m",
        "CRITICAL": "\033[1;91m",
    }
    RESET = "\033[0m"

    def format(self, record):
        original_levelname = record.levelname
        color = self.COLORS.get(original_levelname, self.RESET)
        record.levelname = f"{color}{original_levelname}{self.RESET}"
        formatted = super().format(record)
        record.levelname = original_levelname
        return formatted


class _TeeStream:
    """原样透传控制台，同时把内容抄写进日志文件。"""

    def __init__(self, primary, secondary, lock, name):
        self._primary = primary
        self._secondary = secondary
        self._lock = lock
        self._name = name
        self._buf = []

    def write(self, data):
        if not isinstance(data, str):
            data = str(data)
        try:
            with self._lock:
                self._buf.append(data)
                if "\n" in data:
                    line = "".join(self._buf)
                    self._buf = []
                    self._secondary.write(line)
                    self._secondary.flush()
        except Exception as e:
            silent_failures.note('core.bootstrap.write', e)
        try:
            self._primary.write(data)
        except (UnicodeEncodeError, OSError) as e:
            silent_failures.note('core.bootstrap.write', e)
        return len(data)

    def flush(self):
        try:
            with self._lock:
                if self._buf:
                    self._secondary.write("".join(self._buf))
                    self._buf = []
                self._secondary.flush()
        except Exception as e:
            silent_failures.note('core.bootstrap.flush', e)
        try:
            self._primary.flush()
        except Exception as e:
            silent_failures.note('core.bootstrap.flush', e)

    def __getattr__(self, item):
        return getattr(self._primary, item)


def setup_logging_and_paths(backend_dir: str):
    """初始化日志目录、文件/控制台双输出、stdout/stderr 落盘，并返回路径上下文与 logger。"""
    workspace_root = os.path.abspath(os.path.join(backend_dir, ".."))
    repo_root = os.path.abspath(os.path.join(workspace_root, "..", ".."))
    logs_dir = os.path.abspath(os.path.join(repo_root, "logs"))
    os.makedirs(logs_dir, exist_ok=True)

    log_filename = datetime.now().strftime("%Y-%m-%d_%H%M%S.log")
    log_filepath = os.path.join(logs_dir, log_filename)
    log_format = "%(asctime)s - %(levelname)s - %(message)s - %(name)s"

    file_handler = RotatingFileHandler(
        log_filepath, maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8"
    )
    file_handler.setFormatter(logging.Formatter(log_format))

    orig_stdout = sys.stdout
    orig_stderr = sys.stderr

    console_handler = logging.StreamHandler(orig_stderr)
    console_handler.setFormatter(ColorFormatter(log_format))

    logging.basicConfig(level=logging.INFO, handlers=[file_handler, console_handler])
    logger = logging.getLogger("ArbTest")

    try:
        stdout_log_path = os.path.join(
            logs_dir, datetime.now().strftime("stdout_%Y-%m-%d_%H%M%S.log")
        )
        stdout_log_fh = open(stdout_log_path, "a", encoding="utf-8", errors="replace")
        tee_lock = threading.Lock()
        sys.stdout = _TeeStream(orig_stdout, stdout_log_fh, tee_lock, "stdout")
        sys.stderr = _TeeStream(orig_stderr, stdout_log_fh, tee_lock, "stderr")
        logger.info(f"📝 stdout/stderr 已同步落盘: {stdout_log_path}")
    except Exception as e:
        logger.warning(f"⚠️ stdout/stderr 落盘初始化失败（不影响主流程）: {e}")

    arbcore_parent = os.path.normpath(os.path.join(backend_dir, "..", ".."))
    arbcore_dir = os.path.join(arbcore_parent, "arbcore")
    if os.path.exists(arbcore_dir):
        if arbcore_parent not in sys.path:
            sys.path.insert(0, arbcore_parent)
        logger.info(f"使用 arbcore 目录: {arbcore_dir} (父目录: {arbcore_parent})")
    else:
        fallback_dir = os.path.join(backend_dir, "core")
        if os.path.exists(fallback_dir):
            if fallback_dir not in sys.path:
                sys.path.insert(0, fallback_dir)
            logger.warning(f"arbcore 目录不存在，使用降级目录: {fallback_dir}")
        else:
            raise RuntimeError(f"既找不到 {arbcore_dir}，也找不到 {fallback_dir}")

    return {
        "backend_dir": backend_dir,
        "workspace_root": workspace_root,
        "project_root": workspace_root,
        "repo_root": repo_root,
        "logs_dir": logs_dir,
        "logger": logger,
    }


def kill_port_owner(port: int, logger: logging.Logger = None) -> None:
    """[Windows 强力补丁] 启动前强行终止占用指定端口的旧残留进程，防止端口冲突闪退。"""
    if sys.platform != "win32":
        return
    log = logger or logging.getLogger("ArbTest")
    try:
        output = subprocess.check_output(
            f"netstat -ano | findstr LISTENING | findstr :{port}", shell=True
        ).decode("utf-8", errors="replace")
        for line in output.strip().split("\n"):
            if not line:
                continue
            parts = re.split(r"\s+", line.strip())
            if len(parts) >= 5 and parts[-2] == "LISTENING":
                pid = int(parts[-1])
                if pid > 0 and pid != os.getpid():
                    log.info(f"🚨 [端口防护] 检测到端口 {port} 被旧进程 (PID: {pid}) 占用，正在强行终止释放端口...")
                    subprocess.run(
                        f"taskkill /F /PID {pid}",
                        shell=True,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    log.info(f"✅ [端口防护] 成功终止旧进程 {pid}，端口 {port} 已释放。")
                    time.sleep(1)
    except subprocess.CalledProcessError as e:
        silent_failures.note('core.bootstrap.kill_port_owner', e)
    except Exception as e:
        log.error(f"⚠️ [端口防护] 清理端口 {port} 残留进程失败: {e}")


def is_script_running(script_name: str, logger: logging.Logger = None) -> bool:
    """Best-effort process guard for background scripts."""
    log = logger or logging.getLogger("ArbTest")
    try:
        if sys.platform == "win32":
            output = subprocess.check_output(
                [
                    "powershell", "-NoProfile", "-Command",
                    "Get-CimInstance Win32_Process | Select-Object -ExpandProperty CommandLine",
                ],
                text=True,
                errors="replace",
                stderr=subprocess.DEVNULL,
                timeout=5,
            )
        else:
            output = subprocess.check_output(["ps", "axo", "command"], text=True, errors="replace", timeout=5)
        current_pid = str(os.getpid())
        for line in output.splitlines():
            if script_name in line and current_pid not in line:
                return True
    except Exception as e:
        log.debug(f"Process guard failed for {script_name}: {e}")
    return False


def popen_script_once(cmd, cwd, script_name: str, logger: logging.Logger = None, on_duplicate=None) -> bool:
    log = logger or logging.getLogger("ArbTest")
    if is_script_running(script_name, log):
        log.info(f"{script_name} is already running, skip duplicate launch")
        if on_duplicate is not None:
            try:
                on_duplicate(script_name)
            except Exception as e:
                silent_failures.note('core.bootstrap.popen_script_once', e)
        return False
    subprocess.Popen(cmd, cwd=cwd)
    return True
