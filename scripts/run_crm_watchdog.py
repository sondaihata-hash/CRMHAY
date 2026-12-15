import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

BASE_DIR = Path(__file__).resolve().parents[1]
INSTANCE_DIR = BASE_DIR / "instance"
DEPLOYMENT_LOCK = INSTANCE_DIR / "deployment_in_progress"
WATCHDOG_LOG = INSTANCE_DIR / "server.watchdog.log"
SERVER_SCRIPT = BASE_DIR / "scripts" / "serve_crm.py"
HEALTH_URL = "http://127.0.0.1:5000/healthz"
OLLAMA_HEALTH_URL = "http://127.0.0.1:11434/api/tags"
OLLAMA_LOG = INSTANCE_DIR / "ollama.watchdog.log"
CHECK_INTERVAL = 5
MAX_UNHEALTHY_CHECKS = 3
STARTUP_GRACE_SECONDS = 90
STALE_LOCK_SECONDS = 3600


def write_log(message):
    with WATCHDOG_LOG.open("a", encoding="utf-8") as log_file:
        log_file.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}\n")


def acquire_singleton():
    if os.name != "nt":
        return None

    import msvcrt

    lock_file = (INSTANCE_DIR / "watchdog.lock").open("a+b")
    lock_file.seek(0, os.SEEK_END)
    if lock_file.tell() == 0:
        lock_file.write(b"\0")
        lock_file.flush()
    lock_file.seek(0)
    try:
        msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        lock_file.close()
        return None
    return lock_file


def is_deployment_in_progress():
    try:
        modified_at = DEPLOYMENT_LOCK.stat().st_mtime
    except FileNotFoundError:
        return False

    if time.time() - modified_at > STALE_LOCK_SECONDS:
        try:
            DEPLOYMENT_LOCK.unlink()
        except FileNotFoundError:
            return False
        write_log("Removed a stale deployment lock.")
        return False
    return True


def is_server_healthy():
    try:
        with urlopen(HEALTH_URL, timeout=3) as response:
            return response.status == 200
    except (OSError, URLError):
        return False


def is_ollama_healthy():
    try:
        with urlopen(OLLAMA_HEALTH_URL, timeout=3) as response:
            return response.status == 200
    except (OSError, URLError):
        return False


def start_ollama():
    """Start the local Ollama API once; the app is never exposed publicly."""
    executable = shutil.which('ollama')
    if not executable:
        write_log('Ollama executable was not found; CRM will run without local AI.')
        return None
    creation_flags = (
        getattr(subprocess, "CREATE_NO_WINDOW", 0)
        | getattr(subprocess, "DETACHED_PROCESS", 0)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    )
    ollama_env = os.environ.copy()
    configured_models_dir = ollama_env.get('OLLAMA_MODELS')
    if configured_models_dir and not Path(configured_models_dir).is_dir():
        fallback_models_dir = Path(
            ollama_env.get('LOCALAPPDATA', str(Path.home() / 'AppData' / 'Local'))
        ) / 'Ollama' / 'models'
        fallback_models_dir.mkdir(parents=True, exist_ok=True)
        ollama_env['OLLAMA_MODELS'] = str(fallback_models_dir)
        write_log(
            f'Ignoring unavailable OLLAMA_MODELS path; using {fallback_models_dir}.'
        )
    with OLLAMA_LOG.open("a", encoding="utf-8") as log_file:
        try:
            process = subprocess.Popen(
                [executable, 'serve'],
                cwd=BASE_DIR,
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                creationflags=creation_flags,
                env=ollama_env,
            )
        except OSError as error:
            write_log(f"Could not start Ollama: {type(error).__name__}.")
            return None
    for _ in range(20):
        if is_ollama_healthy():
            write_log(f"Ollama API is ready (process {process.pid}).")
            return process
        time.sleep(1)
    write_log('Ollama did not become ready; CRM will continue without local AI.')
    return process


def start_server():
    if not is_ollama_healthy():
        start_ollama()
    creation_flags = (
        getattr(subprocess, "CREATE_NO_WINDOW", 0)
        | getattr(subprocess, "DETACHED_PROCESS", 0)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    )
    with WATCHDOG_LOG.open("a", encoding="utf-8") as log_file:
        return subprocess.Popen(
            [sys.executable, "-u", str(SERVER_SCRIPT)],
            cwd=BASE_DIR,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            creationflags=creation_flags,
        )


def stop_server(server_process):
    if server_process.poll() is None:
        server_process.terminate()
    try:
        server_process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        server_process.kill()
        server_process.wait()


def supervise_once(server_process, unhealthy_checks, server_started_at):
    if is_deployment_in_progress():
        return server_process, unhealthy_checks, server_started_at

    if is_server_healthy():
        if server_process is not None and server_process.poll() is not None:
            return None, 0, None
        return server_process, 0, server_started_at

    if server_process is not None and server_process.poll() is None:
        if (
            server_started_at is not None
            and time.monotonic() - server_started_at < STARTUP_GRACE_SECONDS
        ):
            return server_process, 0, server_started_at
        unhealthy_checks += 1
        if unhealthy_checks < MAX_UNHEALTHY_CHECKS:
            return server_process, unhealthy_checks, server_started_at
        stop_server(server_process)
        write_log(
            f"Restarting CRM server process {server_process.pid} "
            "after repeated health-check failures."
        )
        return None, 0, None

    if server_process is not None:
        write_log(
            f"CRM server process {server_process.pid} exited with "
            f"code {server_process.returncode}."
        )

    try:
        server_process = start_server()
        server_started_at = time.monotonic()
        write_log(f"Started CRM server process {server_process.pid}.")
        return server_process, 0, server_started_at
    except OSError as error:
        write_log(f"Could not start CRM server: {type(error).__name__}.")
        return None, 0, None


def main():
    INSTANCE_DIR.mkdir(parents=True, exist_ok=True)
    singleton = acquire_singleton()
    if os.name == "nt" and singleton is None:
        return

    if not is_ollama_healthy():
        start_ollama()

    server_process = None
    unhealthy_checks = 0
    server_started_at = None
    while True:
        server_process, unhealthy_checks, server_started_at = supervise_once(
            server_process,
            unhealthy_checks,
            server_started_at,
        )
        time.sleep(CHECK_INTERVAL)


if __name__ == "__main__":
    main()
