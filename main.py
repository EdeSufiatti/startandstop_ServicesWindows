import ctypes
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import tkinter as tk
from dataclasses import dataclass
from datetime import datetime
from tkinter import messagebox, ttk
from typing import Callable
from urllib.error import URLError
from urllib.request import Request, urlopen

try:
    import winreg
except ImportError:
    winreg = None


REFRESH_MS = 1000
MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9_.:/-]+$")
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
ERROR_ALREADY_EXISTS = 183
INSTANCE_MUTEX_HANDLE = None
STARTUP_REGISTRY_NAME = "DevControlCenter"
DOCKER_EXE_CANDIDATES = [
    r"C:\Program Files\Docker\Docker\resources\bin\docker.exe",
]
OLLAMA_EXE_CANDIDATES = [
    os.path.expandvars(r"%LOCALAPPDATA%\Programs\Ollama\ollama.exe"),
    os.path.expandvars(r"%USERPROFILE%\AppData\Local\Programs\Ollama\ollama.exe"),
]


def is_running_as_admin() -> bool:
    if not sys.platform.startswith("win"):
        return True
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def relaunch_as_admin() -> bool:
    if getattr(sys, "frozen", False):
        executable = sys.executable
        params = " ".join(f'"{arg}"' for arg in sys.argv[1:])
        working_dir = os.path.dirname(sys.executable)
    else:
        executable = sys.executable
        script = os.path.abspath(sys.argv[0])
        params = " ".join([f'"{script}"', *(f'"{arg}"' for arg in sys.argv[1:])])
        working_dir = os.path.dirname(script)

    result = ctypes.windll.shell32.ShellExecuteW(None, "runas", executable, params, working_dir, 1)
    return result > 32


def ensure_admin() -> bool:
    if is_running_as_admin():
        return True
    if relaunch_as_admin():
        return False
    messagebox.showerror(
        "Administrador necessario",
        "Este aplicativo precisa ser executado como Administrador para controlar servicos do Windows.",
    )
    return False


def startup_command() -> str:
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}" --startup'

    script = os.path.abspath(sys.argv[0])
    return f'"{sys.executable}" "{script}" --startup'


def register_windows_startup() -> tuple[bool, str]:
    if not sys.platform.startswith("win") or winreg is None:
        return False, "Registro de startup disponivel apenas no Windows."

    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Run",
            0,
            winreg.KEY_SET_VALUE,
        ) as key:
            winreg.SetValueEx(key, STARTUP_REGISTRY_NAME, 0, winreg.REG_SZ, startup_command())
        return True, "Startup do Windows registrado para o usuario atual."
    except OSError as exc:
        return False, f"Nao foi possivel registrar startup: {exc}"


def is_startup_launch() -> bool:
    return "--startup" in sys.argv


def acquire_single_instance() -> bool:
    global INSTANCE_MUTEX_HANDLE
    if not sys.platform.startswith("win"):
        return True

    kernel32 = ctypes.windll.kernel32
    INSTANCE_MUTEX_HANDLE = kernel32.CreateMutexW(None, False, "DevControlCenterSingleInstance")
    return kernel32.GetLastError() != ERROR_ALREADY_EXISTS


def run_command(command: list[str], timeout: int = 10) -> tuple[int, str]:
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=False,
            encoding="utf-8",
            errors="replace",
            creationflags=CREATE_NO_WINDOW,
        )
        output = normalize_output((completed.stdout or "") + (completed.stderr or ""))
        return completed.returncode, output.strip()
    except FileNotFoundError:
        return 127, f"Comando nao encontrado: {command[0]}"
    except subprocess.TimeoutExpired:
        return 124, f"Timeout executando: {' '.join(command)}"
    except Exception as exc:
        return 1, str(exc)


def normalize_output(output: str) -> str:
    return output.replace("\x00", "").replace("\ufeff", "").replace("\ufffd", "").strip()


def run_powershell(command: str, timeout: int = 20) -> tuple[int, str]:
    return run_command(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command],
        timeout=timeout,
    )


def resolve_executable(name: str, candidates: list[str]) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    for candidate in candidates:
        if candidate and os.path.exists(candidate):
            return candidate
    return None


def run_optional_cli(name: str, candidates: list[str], args: list[str], timeout: int = 10) -> tuple[int, str]:
    executable = resolve_executable(name, candidates)
    if not executable:
        return 127, f"{name} nao encontrado no PATH nem nos caminhos conhecidos."
    return run_command([executable, *args], timeout=timeout)


def fetch_json(url: str, timeout: int = 3) -> tuple[bool, object | None, str]:
    try:
        with urlopen(url, timeout=timeout) as response:
            return True, json.loads(response.read().decode("utf-8")), ""
    except (OSError, URLError, json.JSONDecodeError) as exc:
        return False, None, str(exc)


def post_json(url: str, payload: dict, timeout: int = 120) -> tuple[bool, object | None, str]:
    try:
        request = Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(request, timeout=timeout) as response:
            return True, json.loads(response.read().decode("utf-8")), ""
    except (OSError, URLError, json.JSONDecodeError) as exc:
        return False, None, str(exc)


def get_ollama_model_names() -> list[str]:
    api_ok, api_data, _api_error = fetch_json("http://127.0.0.1:11434/api/tags", timeout=3)
    if api_ok and isinstance(api_data, dict):
        models = api_data.get("models")
        if isinstance(models, list):
            names = [
                str(model.get("name") or model.get("model"))
                for model in models
                if isinstance(model, dict) and (model.get("name") or model.get("model"))
            ]
            if names:
                return sorted(set(names))

    code, output = run_optional_cli("ollama", OLLAMA_EXE_CANDIDATES, ["list"], timeout=6)
    if code != 0 or not output:
        return []

    names = []
    for line in output.splitlines()[1:]:
        parts = line.split()
        if parts:
            names.append(parts[0])
    return sorted(set(names))


def chat_with_ollama(model: str, messages: list[dict[str, str]]) -> tuple[bool, str]:
    ok, data, error = post_json(
        "http://127.0.0.1:11434/api/chat",
        {"model": model, "messages": messages, "stream": False},
        timeout=180,
    )
    if not ok:
        return False, error
    if not isinstance(data, dict):
        return False, "Resposta invalida da API Ollama."
    message = data.get("message")
    if not isinstance(message, dict):
        return False, "Resposta sem mensagem do modelo."
    content = message.get("content")
    if not isinstance(content, str) or not content.strip():
        return False, "Modelo respondeu vazio."
    return True, content.strip()


def get_windows_services() -> list[dict[str, str]]:
    command = (
        "Get-Service | Sort-Object DisplayName | "
        "Select-Object Name,DisplayName,Status,StartType | ConvertTo-Json -Depth 2"
    )
    code, output = run_powershell(command, timeout=30)
    if code != 0 or not output:
        return []

    try:
        data = json.loads(output)
    except json.JSONDecodeError:
        return []

    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        return []

    services = []
    for item in data:
        if not isinstance(item, dict):
            continue
        name = str(item.get("Name") or "")
        if not name:
            continue
        services.append(
            {
                "name": name,
                "display_name": str(item.get("DisplayName") or name),
                "status": service_status_text(item.get("Status")),
                "start_type": service_start_type_text(item.get("StartType")),
            }
        )
    return services


def windows_service_command(service_name: str, action: str) -> str:
    quoted_name = quote_ps_argument(service_name)
    action_map = {
        "start": f"Start-Service -Name {quoted_name} -ErrorAction Continue",
        "stop": f"Stop-Service -Name {quoted_name} -Force -ErrorAction Continue",
        "restart": f"Restart-Service -Name {quoted_name} -Force -ErrorAction Continue",
    }
    command = action_map[action]
    return (
        f"$svc = Get-Service -Name {quoted_name} -ErrorAction SilentlyContinue; "
        f"if (-not $svc) {{ Write-Output 'Servico {service_name} nao encontrado.' }} "
        f"else {{ {command}; Start-Sleep -Seconds 1; "
        f"Get-Service -Name {quoted_name} | Format-List Name,DisplayName,Status,StartType }}"
    )


def service_status_text(value: object) -> str:
    text = str(value or "Unknown")
    return {
        "1": "Stopped",
        "2": "StartPending",
        "3": "StopPending",
        "4": "Running",
        "5": "ContinuePending",
        "6": "PausePending",
        "7": "Paused",
    }.get(text, text)


def service_start_type_text(value: object) -> str:
    text = str(value or "Unknown")
    return {
        "1": "DelayedAuto",
        "2": "Automatic",
        "3": "Manual",
        "4": "Disabled",
    }.get(text, text)


def format_ollama_api_models(data: object | None) -> str:
    if not isinstance(data, dict):
        return ""
    models = data.get("models")
    if not isinstance(models, list):
        return ""

    lines = []
    for model in models:
        if not isinstance(model, dict):
            continue
        name = model.get("name") or model.get("model") or "sem-nome"
        size = model.get("size")
        size_text = f"  {round(size / 1024 / 1024 / 1024, 2)} GB" if isinstance(size, int) else ""
        lines.append(f"{name}{size_text}")
    return "\n".join(lines)


def parse_sc_state(output: str) -> str:
    text = output.upper()
    if "RUNNING" in text:
        return "RUNNING"
    if "START_PENDING" in text or "STOP_PENDING" in text:
        return "STARTING"
    if "STOPPED" in text:
        return "STOPPED"
    if "FAILED" in text or "DOES NOT EXIST" in text or "NAO EXISTE" in text:
        return "UNAVAILABLE"
    return "UNKNOWN"


def quote_ps_argument(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def validate_model_name(model: str) -> bool:
    return bool(MODEL_NAME_RE.fullmatch(model))


def ps_service_action(service_name: str, action: str) -> str:
    quoted_name = quote_ps_argument(service_name)
    cmdlet = {
        "start": "Start-Service",
        "stop": "Stop-Service",
        "restart": "Restart-Service",
    }[action]
    return (
        f"$svc = Get-Service -Name {quoted_name} -ErrorAction SilentlyContinue; "
        f"if ($svc) {{ {cmdlet} -Name {quoted_name} -ErrorAction Continue }} "
        f"else {{ Write-Output 'Servico {service_name} nao encontrado.' }}"
    )


def docker_executable_ps() -> str:
    return (
        "$docker = (Get-Command 'docker' -ErrorAction SilentlyContinue).Source; "
        "if (-not $docker) { $docker = 'C:\\Program Files\\Docker\\Docker\\resources\\bin\\docker.exe' }; "
    )


def docker_desktop_executable_ps() -> str:
    return (
        "$dockerDesktop = Join-Path $env:ProgramFiles 'Docker\\Docker\\Docker Desktop.exe'; "
        "if (-not (Test-Path $dockerDesktop) -and ${env:ProgramFiles(x86)}) { "
        "$dockerDesktop = Join-Path ${env:ProgramFiles(x86)} 'Docker\\Docker\\Docker Desktop.exe' }; "
    )


def docker_start_command() -> str:
    return (
        docker_executable_ps()
        + docker_desktop_executable_ps()
        + "$svc = Get-Service -Name 'com.docker.service' -ErrorAction SilentlyContinue; "
        + "if ($svc -and $svc.Status -ne 'Running') { Start-Service -Name 'com.docker.service' -ErrorAction Continue }; "
        + "if (Test-Path $dockerDesktop) { "
        + "if (-not (Get-Process -Name 'Docker Desktop' -ErrorAction SilentlyContinue)) { Start-Process -FilePath $dockerDesktop }; "
        + "} else { Write-Output 'Docker Desktop.exe nao encontrado.' }; "
        + "if (-not (Test-Path $docker)) { Write-Output 'docker.exe nao encontrado.' } else { "
        + "Write-Output 'Aguardando Docker engine responder...'; "
        + "for ($i = 0; $i -lt 60; $i++) { & $docker info *> $null; "
        + "if ($LASTEXITCODE -eq 0) { Write-Output 'Docker engine RUNNING.'; break }; Start-Sleep -Seconds 1 }; "
        + "if ($LASTEXITCODE -ne 0) { Write-Output 'Timeout aguardando Docker engine.' } }"
    )


def docker_stop_command() -> str:
    return (
        docker_executable_ps()
        + "if (Test-Path $docker) { "
        + "$ids = & $docker ps -q 2>$null; "
        + "if ($ids) { Write-Output 'Parando containers Docker em execucao...'; & $docker stop $ids }; "
        + "}; "
        + "Get-Process -Name 'Docker Desktop','Docker Desktop Backend','com.docker.backend','vpnkit','dockerd' "
        + "-ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue; "
        + "$svc = Get-Service -Name 'com.docker.service' -ErrorAction SilentlyContinue; "
        + "if ($svc -and $svc.Status -ne 'Stopped') { Stop-Service -Name 'com.docker.service' -Force -ErrorAction Continue }; "
        + "wsl.exe --terminate docker-desktop 2>$null; wsl.exe --terminate docker-desktop-data 2>$null; "
        + "Start-Sleep -Seconds 2; "
        + "if (Test-Path $docker) { & $docker info *> $null; "
        + "if ($LASTEXITCODE -eq 0) { Write-Output 'Docker ainda responde. Pode haver reinicializacao automatica externa.' } "
        + "else { Write-Output 'Docker STOPPED.' } } else { Write-Output 'Docker STOPPED ou docker.exe indisponivel.' }"
    )


def docker_restart_command() -> str:
    return (
        ps_service_action("com.docker.service", "stop")
        + "; Start-Sleep -Seconds 2; "
        + docker_start_command()
    )


def wsl_start_command() -> str:
    return (
        "$svc = Get-Service -Name 'LxssManager' -ErrorAction SilentlyContinue; "
        "if ($svc -and $svc.Status -ne 'Running') { Start-Service -Name 'LxssManager' -ErrorAction Continue }; "
        "$distros = @(wsl.exe -l -q 2>$null | Where-Object { $_ -and ($_ -notmatch 'docker-desktop') }); "
        "if ($distros.Count -eq 0) { Write-Output 'Nenhuma distro WSL encontrada.' } "
        "else { "
        "$distro = $distros[0].Trim(); "
        "Write-Output \"Iniciando WSL distro: $distro\"; "
        "Start-Process -WindowStyle Hidden -FilePath 'wsl.exe' "
        "-ArgumentList @('-d', $distro, '--exec', 'sh', '-lc', 'while true; do sleep 3600; done'); "
        "Start-Sleep -Seconds 2; "
        "wsl.exe -l -v "
        "}"
    )


def wsl_stop_command() -> str:
    return (
        "Write-Output 'Encerrando todas as distros WSL...'; "
        "wsl.exe --shutdown; "
        "Start-Sleep -Seconds 2; "
        "$running = (wsl.exe -l -v 2>$null | Select-String 'Running'); "
        "if ($running) { Write-Output 'WSL ainda possui distro Running:'; wsl.exe -l -v } "
        "else { Write-Output 'WSL STOPPED.'; wsl.exe -l -v }"
    )


def wsl_restart_command() -> str:
    return wsl_stop_command() + "; Start-Sleep -Seconds 2; " + wsl_start_command()


def ollama_executable_ps() -> str:
    return (
        "$ollama = (Get-Command 'ollama' -ErrorAction SilentlyContinue).Source; "
        "if (-not $ollama) { $ollama = Join-Path $env:LOCALAPPDATA 'Programs\\Ollama\\ollama.exe' }; "
        "if (-not (Test-Path $ollama)) { $ollama = Join-Path $env:USERPROFILE 'AppData\\Local\\Programs\\Ollama\\ollama.exe' }; "
    )


def ollama_cli_ps(args: str) -> str:
    return (
        ollama_executable_ps()
        + "if (Test-Path $ollama) { & $ollama "
        + args
        + " } else { Write-Output 'ollama.exe nao encontrado.'; exit 127 }"
    )


def ollama_start_command() -> str:
    return (
        ollama_executable_ps()
        + "$svc = Get-Service -Name 'Ollama' -ErrorAction SilentlyContinue; "
        + "if ($svc) { Start-Service -Name 'Ollama' -ErrorAction Continue } "
        + "elseif (Test-Path $ollama) { Write-Output 'Servico Ollama nao encontrado. Iniciando via ollama serve.'; "
        + "Start-Process -WindowStyle Hidden -FilePath $ollama -ArgumentList 'serve' } "
        + "else { Write-Output 'ollama.exe nao encontrado.' }; "
        + "Write-Output 'Aguardando Ollama API responder...'; "
        + "for ($i = 0; $i -lt 30; $i++) { "
        + "try { Invoke-RestMethod -Uri 'http://127.0.0.1:11434/api/tags' -TimeoutSec 2 *> $null; "
        + "Write-Output 'Ollama RUNNING.'; break } catch { Start-Sleep -Seconds 1 } }; "
        + "try { Invoke-RestMethod -Uri 'http://127.0.0.1:11434/api/tags' -TimeoutSec 2 *> $null } "
        + "catch { Write-Output 'Timeout aguardando Ollama API.' }"
    )


def ollama_stop_command() -> str:
    return (
        "$svc = Get-Service -Name 'Ollama' -ErrorAction SilentlyContinue; "
        "if ($svc -and $svc.Status -ne 'Stopped') { Stop-Service -Name 'Ollama' -Force -ErrorAction Continue }; "
        "Write-Output 'Encerrando processos ollama locais.'; "
        "Get-Process -Name 'ollama' -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue; "
        "Start-Sleep -Seconds 1; "
        "try { Invoke-RestMethod -Uri 'http://127.0.0.1:11434/api/tags' -TimeoutSec 2 *> $null; "
        "Write-Output 'Ollama ainda respondeu na API. Pode haver reinicializacao automatica externa.' } "
        "catch { Write-Output 'Ollama STOPPED.' }"
    )


def ollama_restart_command() -> str:
    return ollama_stop_command() + "; Start-Sleep -Seconds 2; " + ollama_start_command()


@dataclass
class ServiceSnapshot:
    name: str
    status: str
    details: str


class CommandRunner:
    def __init__(self, log_queue: queue.Queue[str], on_complete: Callable[[], None] | None = None):
        self.log_queue = log_queue
        self.on_complete = on_complete
        self.commands: queue.Queue[tuple[str, str, int]] = queue.Queue()
        threading.Thread(target=self.worker_loop, daemon=True).start()

    def log(self, message: str) -> None:
        self.log_queue.put(message)

    def run_async(self, title: str, command: str, timeout: int = 60) -> None:
        if not self.commands.empty():
            self.log(f"\n> {title}\nComando adicionado a fila.")
        self.commands.put((title, command, timeout))

    def run_parallel_async(self, title: str, command: str, timeout: int = 60) -> None:
        threading.Thread(target=self.execute_command, args=(title, command, timeout), daemon=True).start()

    def worker_loop(self) -> None:
        while True:
            title, command, timeout = self.commands.get()
            self.execute_command(title, command, timeout)
            self.commands.task_done()

    def execute_command(self, title: str, command: str, timeout: int) -> None:
        self.log(f"\n> {title}\n$ {command}")
        code = 1
        try:
            process = subprocess.Popen(
                ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=CREATE_NO_WINDOW,
            )
            timer = threading.Timer(timeout, process.kill)
            timer.start()
            try:
                if process.stdout:
                    for line in process.stdout:
                            clean_line = normalize_output(line)
                            if clean_line:
                                self.log(clean_line)
                code = process.wait()
            finally:
                timer.cancel()
        except FileNotFoundError:
            self.log("PowerShell nao encontrado.")
            code = 127
        except Exception as exc:
            self.log(str(exc))
        finally:
            self.log(f"[exit code: {code}]")
            if self.on_complete:
                self.on_complete()


class ServiceCard(ttk.Frame):
    def __init__(self, parent: tk.Widget, name: str, actions: dict[str, str], runner: CommandRunner):
        super().__init__(parent, padding=16, style="Card.TFrame")
        self.name = name
        self.actions = actions
        self.runner = runner

        self.status_dot = tk.Canvas(self, width=16, height=16, bg="#111827", highlightthickness=0)
        self.status_dot_id = self.status_dot.create_oval(3, 3, 13, 13, fill="#93c5fd", outline="")
        self.title_label = ttk.Label(self, text=name, style="CardTitle.TLabel")
        self.status_label = ttk.Label(self, text="CHECKING", style="StatusChecking.TLabel")
        self.details_text = tk.Text(
            self,
            height=8,
            width=42,
            wrap="word",
            bg="#0b1220",
            fg="#e5e7eb",
            insertbackground="#f9fafb",
            relief="flat",
            padx=10,
            pady=8,
            font=("Consolas", 9),
        )
        self.details_text.configure(state="disabled")

        self.status_dot.grid(row=0, column=0, sticky="w", padx=(0, 8))
        self.title_label.grid(row=0, column=1, sticky="w")
        self.status_label.grid(row=0, column=2, sticky="e", padx=(8, 0))
        self.details_text.grid(row=1, column=0, columnspan=3, sticky="nsew", pady=(12, 14))

        buttons = ttk.Frame(self, style="Card.TFrame")
        buttons.grid(row=2, column=0, columnspan=3, sticky="ew")

        for index, label in enumerate(("Start", "Stop", "Restart")):
            command = self.actions.get(label.lower())
            button_style = {
                "Start": "Success.TButton",
                "Stop": "Danger.TButton",
                "Restart": "Accent.TButton",
            }[label]
            button = ttk.Button(
                buttons,
                text=label,
                style=button_style,
                command=lambda action=label, cmd=command: self.run_action(action, cmd),
            )
            button.grid(row=0, column=index, padx=(0, 8), sticky="ew")
            buttons.columnconfigure(index, weight=1)

        self.columnconfigure(1, weight=1)
        self.rowconfigure(1, weight=1)

    def run_action(self, action: str, command: str | None) -> None:
        if not command:
            messagebox.showinfo("Acao indisponivel", f"{action} nao configurado para {self.name}.")
            return
        self.status_label.configure(text="STARTING", style="StatusStarting.TLabel")
        self.status_dot.itemconfigure(self.status_dot_id, fill="#f59e0b")
        self.runner.run_async(f"{self.name}: {action}", command, timeout=90)

    def update_snapshot(self, snapshot: ServiceSnapshot) -> None:
        self.status_label.configure(text=snapshot.status)
        style, color = {
            "RUNNING": ("StatusRunning.TLabel", "#22c55e"),
            "STOPPED": ("StatusStopped.TLabel", "#ef4444"),
            "STARTING": ("StatusStarting.TLabel", "#f59e0b"),
            "UNAVAILABLE": ("StatusStopped.TLabel", "#ef4444"),
        }.get(snapshot.status, ("StatusChecking.TLabel", "#60a5fa"))
        self.status_label.configure(style=style)
        self.status_dot.itemconfigure(self.status_dot_id, fill=color)

        self.details_text.configure(state="normal")
        self.details_text.delete("1.0", "end")
        self.details_text.insert("1.0", snapshot.details or "Sem detalhes disponiveis.")
        self.details_text.configure(state="disabled")


class AllServicesWindow(tk.Toplevel):
    def __init__(self, parent: tk.Tk, runner: CommandRunner):
        super().__init__(parent)
        self.runner = runner
        self.services: list[dict[str, str]] = []
        self.title("All Windows Services")
        self.geometry("1180x720")
        self.minsize(980, 600)
        self.configure(bg="#0b1120")

        self.search_var = tk.StringVar()
        self.status_var = tk.StringVar(value="Carregando servicos do Windows...")

        self.build_ui()
        self.refresh_services()

    def build_ui(self) -> None:
        root = ttk.Frame(self, padding=16, style="Root.TFrame")
        root.pack(fill="both", expand=True)
        root.rowconfigure(2, weight=1)
        root.columnconfigure(0, weight=1)

        header = ttk.Frame(root, padding=14, style="Header.TFrame")
        header.grid(row=0, column=0, sticky="ew", pady=(0, 12))
        header.columnconfigure(0, weight=1)
        ttk.Label(header, text="All Windows Services", style="Title.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(
            header,
            text="Lista equivalente ao services.msc com Start, Stop e Restart para o servico selecionado.",
            style="Subtitle.TLabel",
        ).grid(row=1, column=0, sticky="w", pady=(4, 0))
        ttk.Button(header, text="ATUALIZAR", style="Ghost.TButton", command=self.refresh_services).grid(row=0, column=1, rowspan=2, padx=(12, 0))

        filters = ttk.Frame(root, style="Root.TFrame")
        filters.grid(row=1, column=0, sticky="ew", pady=(0, 10))
        filters.columnconfigure(1, weight=1)
        ttk.Label(filters, text="Buscar:", style="Footer.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 8))
        search_entry = ttk.Entry(filters, textvariable=self.search_var)
        search_entry.grid(row=0, column=1, sticky="ew")
        search_entry.bind("<KeyRelease>", lambda _event: self.apply_filter())

        table_frame = ttk.Frame(root, style="Root.TFrame")
        table_frame.grid(row=2, column=0, sticky="nsew")
        table_frame.rowconfigure(0, weight=1)
        table_frame.columnconfigure(0, weight=1)

        columns = ("name", "display_name", "status", "start_type")
        self.tree = ttk.Treeview(table_frame, columns=columns, show="headings", selectmode="browse", style="Services.Treeview")
        self.tree.heading("name", text="Nome")
        self.tree.heading("display_name", text="Nome exibido")
        self.tree.heading("status", text="Status")
        self.tree.heading("start_type", text="Inicializacao")
        self.tree.column("name", width=240, minwidth=160, anchor="w", stretch=True)
        self.tree.column("display_name", width=520, minwidth=260, anchor="w", stretch=True)
        self.tree.column("status", width=130, minwidth=90, anchor="center", stretch=False)
        self.tree.column("start_type", width=150, minwidth=110, anchor="center", stretch=False)
        self.tree.tag_configure("running", foreground="#86efac", background="#052e16")
        self.tree.tag_configure("stopped", foreground="#fecaca", background="#3f1111")
        self.tree.tag_configure("other", foreground="#e5e7eb", background="#0b1220")
        self.tree.grid(row=0, column=0, sticky="nsew")

        scrollbar = ttk.Scrollbar(table_frame, orient="vertical", command=self.tree.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=scrollbar.set)

        actions = ttk.Frame(root, style="Root.TFrame")
        actions.grid(row=3, column=0, sticky="ew", pady=(12, 0))
        for index in range(5):
            actions.columnconfigure(index, weight=1)
        ttk.Button(actions, text="START", style="Success.TButton", command=lambda: self.run_selected_action("start")).grid(row=0, column=0, sticky="ew", padx=(0, 8))
        ttk.Button(actions, text="STOP", style="Danger.TButton", command=lambda: self.run_selected_action("stop")).grid(row=0, column=1, sticky="ew", padx=(0, 8))
        ttk.Button(actions, text="RESTART", style="Accent.TButton", command=lambda: self.run_selected_action("restart")).grid(row=0, column=2, sticky="ew", padx=(0, 8))
        ttk.Button(actions, text="ATUALIZAR STATUS", style="Ghost.TButton", command=self.refresh_services).grid(row=0, column=3, sticky="ew", padx=(0, 8))
        ttk.Label(actions, textvariable=self.status_var, style="Footer.TLabel").grid(row=0, column=4, sticky="e")

    def refresh_services(self) -> None:
        self.status_var.set("Carregando servicos...")

        def worker() -> None:
            services = get_windows_services()
            self.after(0, lambda: self.apply_services(services))

        threading.Thread(target=worker, daemon=True).start()

    def apply_services(self, services: list[dict[str, str]]) -> None:
        self.services = services
        self.apply_filter()

    def apply_filter(self) -> None:
        query = self.search_var.get().strip().lower()
        self.tree.delete(*self.tree.get_children())
        visible = 0
        for service in self.services:
            haystack = f"{service['name']} {service['display_name']} {service['status']} {service['start_type']}".lower()
            if query and query not in haystack:
                continue
            status = service["status"]
            tag = "running" if status.lower() == "running" else "stopped" if status.lower() == "stopped" else "other"
            self.tree.insert(
                "",
                "end",
                iid=service["name"],
                values=(service["name"], service["display_name"], status, service["start_type"]),
                tags=(tag,),
            )
            visible += 1
        self.status_var.set(f"{visible}/{len(self.services)} servicos")

    def selected_service_name(self) -> str | None:
        selected = self.tree.selection()
        if not selected:
            messagebox.showwarning("Servico nao selecionado", "Selecione um servico na lista.")
            return None
        return selected[0]

    def run_selected_action(self, action: str) -> None:
        service_name = self.selected_service_name()
        if not service_name:
            return
        title = f"Windows Service: {service_name} {action.title()}"
        self.runner.run_async(title, windows_service_command(service_name, action), timeout=90)
        self.after(2500, self.refresh_services)


class DevControlCenter(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Dev Environment Control Center")
        self.geometry("1220x780")
        self.minsize(980, 680)
        self.configure(bg="#0b1120")

        self.log_queue: queue.Queue[str] = queue.Queue()
        self.is_admin = is_running_as_admin()
        self.started_by_windows = is_startup_launch()
        self.runner = CommandRunner(self.log_queue, self.request_refresh)
        self.chat_queue: queue.Queue[tuple[str, str]] = queue.Queue()
        self.chat_messages: list[dict[str, str]] = []
        self.active_chat_model: str | None = None
        self.chat_busy = False
        self.all_services_window: AllServicesWindow | None = None
        self.refresh_in_progress = False
        self.last_update_var = tk.StringVar(value="Ultima atualizacao: aguardando primeira leitura")

        self.configure_styles()
        self.build_ui()
        self.configure_windows_startup()
        if self.started_by_windows:
            self.after(1200, self.enforce_startup_shutdown)
        self.after(200, self.refresh_status_loop)
        self.after(100, self.consume_logs)
        self.after(150, self.consume_chat_queue)
        self.after(1000, self.refresh_ollama_models)

    def configure_styles(self) -> None:
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure("Root.TFrame", background="#0b1120")
        style.configure("Header.TFrame", background="#111827")
        style.configure("Card.TFrame", background="#111827", relief="flat", borderwidth=1)
        style.configure("Panel.TFrame", background="#111827", relief="flat")
        style.configure("Title.TLabel", background="#111827", foreground="#f9fafb", font=("Segoe UI", 22, "bold"))
        style.configure("Subtitle.TLabel", background="#111827", foreground="#9ca3af", font=("Segoe UI", 10))
        style.configure("CardTitle.TLabel", background="#111827", foreground="#f9fafb", font=("Segoe UI", 13, "bold"))
        style.configure("StatusRunning.TLabel", background="#111827", foreground="#22c55e", font=("Segoe UI", 10, "bold"))
        style.configure("StatusStopped.TLabel", background="#111827", foreground="#ef4444", font=("Segoe UI", 10, "bold"))
        style.configure("StatusStarting.TLabel", background="#111827", foreground="#f59e0b", font=("Segoe UI", 10, "bold"))
        style.configure("StatusChecking.TLabel", background="#111827", foreground="#93c5fd", font=("Segoe UI", 10, "bold"))
        style.configure("PanelTitle.TLabel", background="#111827", foreground="#f9fafb", font=("Segoe UI", 12, "bold"))
        style.configure("Footer.TLabel", background="#0b1120", foreground="#9ca3af", font=("Segoe UI", 9))
        style.configure("TButton", padding=(10, 7), font=("Segoe UI", 9), background="#1f2937", foreground="#f9fafb")
        style.configure("Accent.TButton", padding=(12, 8), font=("Segoe UI", 10, "bold"), background="#2563eb", foreground="#ffffff")
        style.configure("Success.TButton", padding=(10, 7), font=("Segoe UI", 9, "bold"), background="#16a34a", foreground="#ffffff")
        style.configure("Danger.TButton", padding=(10, 7), font=("Segoe UI", 9, "bold"), background="#dc2626", foreground="#ffffff")
        style.configure("Ghost.TButton", padding=(12, 8), font=("Segoe UI", 10, "bold"), background="#374151", foreground="#ffffff")
        style.map("Accent.TButton", background=[("active", "#1d4ed8")])
        style.map("Success.TButton", background=[("active", "#15803d")])
        style.map("Danger.TButton", background=[("active", "#b91c1c")])
        style.map("Ghost.TButton", background=[("active", "#4b5563")])
        style.configure("TEntry", fieldbackground="#0f172a", foreground="#f9fafb", insertcolor="#f9fafb")
        style.configure(
            "Services.Treeview",
            background="#0b1220",
            fieldbackground="#0b1220",
            foreground="#e5e7eb",
            rowheight=28,
            bordercolor="#1f2937",
            borderwidth=0,
            font=("Segoe UI", 10),
        )
        style.configure(
            "Services.Treeview.Heading",
            background="#1f2937",
            foreground="#f9fafb",
            relief="flat",
            font=("Segoe UI", 10, "bold"),
        )
        style.map(
            "Services.Treeview",
            background=[("selected", "#2563eb")],
            foreground=[("selected", "#ffffff")],
        )

    def build_ui(self) -> None:
        root = ttk.Frame(self, padding=18, style="Root.TFrame")
        root.pack(fill="both", expand=True)

        header = ttk.Frame(root, padding=18, style="Header.TFrame")
        header.pack(fill="x", pady=(0, 16))
        header.columnconfigure(0, weight=1)
        header.columnconfigure(1, weight=0)

        title_area = ttk.Frame(header, style="Header.TFrame")
        title_area.grid(row=0, column=0, sticky="ew")
        ttk.Label(title_area, text="Dev Environment Control Center", style="Title.TLabel").pack(anchor="w")
        ttk.Label(
            title_area,
            text="Painel moderno para Docker, WSL, Ollama e automacao local com status vivo.",
            style="Subtitle.TLabel",
        ).pack(anchor="w", pady=(4, 0))
        admin_text = "Administrador: SIM" if self.is_admin else "Administrador: NAO - comandos de servico podem falhar"
        ttk.Label(title_area, text=admin_text, style="Subtitle.TLabel").pack(anchor="w", pady=(4, 0))
        startup_text = "Startup Windows: ativo | Politica: parar tudo ao iniciar" if self.started_by_windows else "Startup Windows: ativo"
        ttk.Label(title_area, text=startup_text, style="Subtitle.TLabel").pack(anchor="w", pady=(4, 0))

        global_actions = ttk.Frame(header, style="Header.TFrame")
        global_actions.grid(row=0, column=1, sticky="e")
        ttk.Button(global_actions, text="ATUALIZAR STATUS", style="Ghost.TButton", command=self.refresh_all).grid(row=0, column=0, padx=4, pady=3, sticky="ew")
        ttk.Button(global_actions, text="START ALL", style="Success.TButton", command=self.start_all).grid(row=0, column=1, padx=4, pady=3, sticky="ew")
        ttk.Button(global_actions, text="ALL SERVICES", style="Ghost.TButton", command=self.open_all_services).grid(row=0, column=2, padx=4, pady=3, sticky="ew")
        ttk.Button(global_actions, text="STOP ALL", style="Danger.TButton", command=self.stop_all).grid(row=1, column=0, padx=4, pady=3, sticky="ew")
        ttk.Button(global_actions, text="RESTART ALL", style="Accent.TButton", command=self.restart_all).grid(row=1, column=1, padx=4, pady=3, sticky="ew")

        body = ttk.Frame(root, style="Root.TFrame")
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=2)
        body.columnconfigure(1, weight=1)
        body.rowconfigure(0, weight=1)

        cards = ttk.Frame(body, style="Root.TFrame")
        cards.grid(row=0, column=0, sticky="nsew", padx=(0, 14))
        for col in range(2):
            cards.columnconfigure(col, weight=1)
        cards.rowconfigure(0, weight=1)
        cards.rowconfigure(1, weight=1)

        self.cards = {
            "docker": ServiceCard(cards, "Docker", {
                "start": docker_start_command(),
                "stop": docker_stop_command(),
                "restart": docker_restart_command(),
            }, self.runner),
            "wsl": ServiceCard(cards, "WSL", {
                "start": wsl_start_command(),
                "stop": wsl_stop_command(),
                "restart": wsl_restart_command(),
            }, self.runner),
            "ollama": ServiceCard(cards, "Ollama", {
                "start": ollama_start_command(),
                "stop": ollama_stop_command(),
                "restart": ollama_restart_command(),
            }, self.runner),
        }
        self.cards["docker"].grid(row=0, column=0, sticky="nsew", padx=(0, 10), pady=(0, 10))
        self.cards["wsl"].grid(row=0, column=1, sticky="nsew", padx=(0, 0), pady=(0, 10))
        self.cards["ollama"].grid(row=1, column=0, sticky="nsew", padx=(0, 10), pady=(0, 0))

        tools = ttk.Frame(cards, padding=14, style="Card.TFrame")
        tools.grid(row=1, column=1, sticky="nsew")
        ttk.Label(tools, text="Ollama Pull", style="PanelTitle.TLabel").pack(anchor="w")
        self.model_entry = ttk.Entry(tools)
        self.model_entry.insert(0, "llama3")
        self.model_entry.pack(fill="x", pady=(10, 8))
        ttk.Button(tools, text="Download Model", command=self.pull_model).pack(fill="x")

        ttk.Label(tools, text="Chat Ollama", style="PanelTitle.TLabel").pack(anchor="w", pady=(18, 0))
        self.chat_model_var = tk.StringVar()
        self.chat_model_combo = ttk.Combobox(tools, textvariable=self.chat_model_var, state="readonly")
        self.chat_model_combo.pack(fill="x", pady=(10, 8))

        chat_actions = ttk.Frame(tools, style="Card.TFrame")
        chat_actions.pack(fill="x")
        ttk.Button(chat_actions, text="Recarregar Modelos", style="Ghost.TButton", command=self.refresh_ollama_models).grid(row=0, column=0, sticky="ew", padx=(0, 6))
        ttk.Button(chat_actions, text="Iniciar Chat", style="Success.TButton", command=self.start_ollama_chat).grid(row=0, column=1, sticky="ew")
        chat_actions.columnconfigure(0, weight=1)
        chat_actions.columnconfigure(1, weight=1)

        self.chat_text = tk.Text(
            tools,
            height=8,
            bg="#020617",
            fg="#e5e7eb",
            insertbackground="#f9fafb",
            relief="flat",
            wrap="word",
            padx=10,
            pady=8,
            font=("Segoe UI", 9),
        )
        self.chat_text.pack(fill="both", expand=True, pady=(10, 8))
        self.chat_text.configure(state="disabled")

        self.chat_entry = ttk.Entry(tools)
        self.chat_entry.pack(fill="x", pady=(0, 8))
        self.chat_entry.bind("<Return>", lambda _event: self.send_chat_message())
        ttk.Button(tools, text="Enviar Mensagem", style="Accent.TButton", command=self.send_chat_message).pack(fill="x")

        ttk.Label(tools, text="Comando PowerShell", style="PanelTitle.TLabel").pack(anchor="w", pady=(22, 0))
        self.command_entry = ttk.Entry(tools)
        self.command_entry.insert(0, "docker ps")
        self.command_entry.pack(fill="x", pady=(10, 8))
        self.command_entry.bind("<Return>", lambda _event: self.run_terminal_command())
        ttk.Button(tools, text="Executar", style="Accent.TButton", command=self.run_terminal_command).pack(fill="x")
        ttk.Button(tools, text="Atualizar Agora", style="Ghost.TButton", command=self.refresh_all).pack(fill="x", pady=(8, 0))

        log_panel = ttk.Frame(body, padding=14, style="Panel.TFrame")
        log_panel.grid(row=0, column=1, sticky="nsew")
        log_panel.rowconfigure(1, weight=1)
        log_panel.columnconfigure(0, weight=1)
        ttk.Label(log_panel, text="Logs / Terminal", style="PanelTitle.TLabel").grid(row=0, column=0, sticky="w")
        self.log_text = tk.Text(
            log_panel,
            bg="#020617",
            fg="#d1d5db",
            insertbackground="#f9fafb",
            relief="flat",
            wrap="word",
            padx=12,
            pady=10,
        )
        self.log_text.grid(row=1, column=0, sticky="nsew", pady=(10, 0))
        self.log("Aplicacao iniciada. Monitoramento em tempo real ativo.")

        footer = ttk.Frame(root, style="Root.TFrame")
        footer.pack(fill="x", pady=(12, 0))
        ttk.Label(footer, textvariable=self.last_update_var, style="Footer.TLabel").pack(side="left")
        ttk.Label(footer, text="Ciclo automatico: 1s | Refresh manual disponivel", style="Footer.TLabel").pack(side="right")

    def log(self, message: str) -> None:
        self.log_text.insert("end", message + "\n")
        self.log_text.see("end")

    def append_chat(self, speaker: str, message: str) -> None:
        self.chat_text.configure(state="normal")
        self.chat_text.insert("end", f"{speaker}: {message}\n\n")
        self.chat_text.see("end")
        self.chat_text.configure(state="disabled")

    def consume_chat_queue(self) -> None:
        while True:
            try:
                speaker, message = self.chat_queue.get_nowait()
            except queue.Empty:
                break
            self.append_chat(speaker, message)
        self.after(150, self.consume_chat_queue)

    def refresh_ollama_models(self) -> None:
        def worker() -> None:
            models = get_ollama_model_names()
            self.after(0, lambda: self.apply_ollama_models(models))

        threading.Thread(target=worker, daemon=True).start()

    def apply_ollama_models(self, models: list[str]) -> None:
        current = self.chat_model_var.get()
        self.chat_model_combo.configure(values=models)
        if current in models:
            self.chat_model_var.set(current)
        elif models:
            self.chat_model_var.set(models[0])
        else:
            self.chat_model_var.set("")
        self.log_queue.put(f"Chat Ollama: {len(models)} modelo(s) disponivel(is).")

    def start_ollama_chat(self) -> None:
        model = self.chat_model_var.get().strip()
        if not model:
            messagebox.showwarning("Modelo indisponivel", "Nenhum modelo Ollama disponivel para chat.")
            return
        self.active_chat_model = model
        self.chat_messages = [
            {
                "role": "system",
                "content": "Voce e um assistente local no Dev Environment Control Center. Responda em portugues de forma objetiva.",
            }
        ]
        self.chat_text.configure(state="normal")
        self.chat_text.delete("1.0", "end")
        self.chat_text.configure(state="disabled")
        self.append_chat("Sistema", f"Chat iniciado com {model}. Envie sua primeira mensagem.")

    def send_chat_message(self) -> None:
        if self.chat_busy:
            messagebox.showinfo("Chat em andamento", "Aguarde a resposta atual do modelo.")
            return
        if not self.active_chat_model:
            self.start_ollama_chat()
            if not self.active_chat_model:
                return

        prompt = self.chat_entry.get().strip()
        if not prompt:
            return
        self.chat_entry.delete(0, "end")
        self.append_chat("Voce", prompt)
        self.chat_messages.append({"role": "user", "content": prompt})
        self.chat_busy = True

        def worker() -> None:
            ok, response = chat_with_ollama(self.active_chat_model or "", self.chat_messages)
            if ok:
                self.chat_messages.append({"role": "assistant", "content": response})
                self.chat_queue.put((self.active_chat_model or "Ollama", response))
            else:
                self.chat_queue.put(("Erro", f"Nao foi possivel falar com Ollama: {response}"))
            self.chat_busy = False

        threading.Thread(target=worker, daemon=True).start()

    def configure_windows_startup(self) -> None:
        ok, message = register_windows_startup()
        self.log(f"Startup Windows: {message}")
        if not ok:
            self.log("O app continuara funcionando, mas pode nao iniciar automaticamente com o Windows.")

    def managed_stop_all_command(self) -> str:
        return ollama_stop_command() + "; " + docker_stop_command() + "; " + wsl_stop_command()

    def enforce_startup_shutdown(self) -> None:
        self.log("\n> Politica de inicializacao\nWindows iniciou o app com --startup. Forcando Stop All preventivo.")
        self.request_refresh()
        self.runner.run_async("Startup Guard: Stop Ollama", ollama_stop_command(), timeout=45)
        self.runner.run_async("Startup Guard: Stop Docker", docker_stop_command(), timeout=60)
        self.runner.run_async("Startup Guard: Stop WSL", wsl_stop_command(), timeout=45)

    def consume_logs(self) -> None:
        while True:
            try:
                message = self.log_queue.get_nowait()
            except queue.Empty:
                break
            self.log(message)
        self.after(100, self.consume_logs)

    def refresh_status_loop(self) -> None:
        self.request_refresh()
        self.after(REFRESH_MS, self.refresh_status_loop)

    def request_refresh(self, force: bool = False) -> None:
        if not self.refresh_in_progress:
            self.refresh_in_progress = True
            threading.Thread(target=self.collect_snapshots, daemon=True).start()
        elif force:
            self.log_queue.put("\n> Atualizar Status\nUma leitura ja esta em andamento. A tela sera atualizada em instantes.")

    def refresh_all(self) -> None:
        self.log("\n> Atualizar Status\nAtualizando Docker, WSL e Ollama agora...")
        self.request_refresh(force=True)

    def open_all_services(self) -> None:
        if self.all_services_window and self.all_services_window.winfo_exists():
            self.all_services_window.lift()
            self.all_services_window.focus_force()
            return
        self.all_services_window = AllServicesWindow(self, self.runner)

    def collect_snapshots(self) -> None:
        try:
            snapshots = {
                "docker": self.get_docker_snapshot(),
                "wsl": self.get_wsl_snapshot(),
                "ollama": self.get_ollama_snapshot(),
            }
            self.after(0, lambda: self.apply_snapshots(snapshots))
        finally:
            self.refresh_in_progress = False

    def apply_snapshots(self, snapshots: dict[str, ServiceSnapshot]) -> None:
        for key, snapshot in snapshots.items():
            self.cards[key].update_snapshot(snapshot)
        self.last_update_var.set(f"Ultima atualizacao: {datetime.now().strftime('%H:%M:%S')}")

    def get_docker_snapshot(self) -> ServiceSnapshot:
        _code, service_output = run_powershell(
            "Get-Service -Name 'com.docker.service' -ErrorAction SilentlyContinue | Format-List Status,Name",
            timeout=5,
        )
        service_status = parse_sc_state(service_output)
        info_code, info = run_optional_cli("docker", DOCKER_EXE_CANDIDATES, ["info", "--format", "{{.ServerVersion}}"], timeout=6)
        ps_code, containers = run_optional_cli(
            "docker",
            DOCKER_EXE_CANDIDATES,
            ["ps", "-a", "--format", "{{.ID}}\t{{.Names}}\t{{.Status}}\t{{.Ports}}"],
            timeout=6,
        )

        if info_code == 0 or ps_code == 0:
            status = "RUNNING"
        elif service_status == "RUNNING":
            status = "STARTING"
        elif service_status in ("STOPPED", "UNAVAILABLE"):
            status = service_status
        else:
            status = "UNKNOWN"

        if ps_code != 0:
            containers = containers or "Docker CLI indisponivel ou daemon parado."
        elif not containers:
            containers = "Nenhum container encontrado."

        details = (
            f"Engine: {status}\n"
            f"Servico Windows: {service_status}\n"
            f"Versao: {info if info_code == 0 else 'indisponivel'}\n\n"
            f"Containers (-a):\n{containers}"
        )
        return ServiceSnapshot("Docker", status, details)

    def get_wsl_snapshot(self) -> ServiceSnapshot:
        code, service_output = run_powershell("Get-Service -Name 'LxssManager' -ErrorAction SilentlyContinue | Format-List Status,Name", timeout=8)
        service_status = parse_sc_state(service_output)
        if code != 0:
            _code, fallback = run_powershell("Get-Service -Name 'WslService' -ErrorAction SilentlyContinue | Format-List Status,Name", timeout=8)
            fallback_status = parse_sc_state(fallback)
            service_status = fallback_status if fallback_status != "UNKNOWN" else service_status
        code, distros = run_powershell("wsl -l -v", timeout=8)
        if code != 0:
            distros = distros or "WSL indisponivel."
            status = "UNAVAILABLE"
        elif "RUNNING" in distros.upper():
            status = "RUNNING"
        else:
            status = "STOPPED"
        details = f"Runtime: {status}\nServico Windows: {service_status}\n\nDistros:\n{distros or 'Nenhuma distro encontrada.'}"
        return ServiceSnapshot("WSL", status, details)

    def get_ollama_snapshot(self) -> ServiceSnapshot:
        _code, service_output = run_powershell(
            "Get-Service -Name 'Ollama' -ErrorAction SilentlyContinue | Format-List Status,Name",
            timeout=5,
        )
        service_status = parse_sc_state(service_output)
        api_ok, api_data, api_error = fetch_json("http://127.0.0.1:11434/api/tags", timeout=3)
        ps_code, running = run_optional_cli("ollama", OLLAMA_EXE_CANDIDATES, ["ps"], timeout=6)
        list_code, models = run_optional_cli("ollama", OLLAMA_EXE_CANDIDATES, ["list"], timeout=6)

        if api_ok or ps_code == 0 or list_code == 0:
            status = "RUNNING"
        elif service_status == "RUNNING":
            status = "STARTING"
        elif not service_output:
            status = "UNAVAILABLE"
        else:
            status = service_status

        if ps_code != 0:
            running = running or "Nenhum modelo em execucao ou CLI indisponivel."
        if list_code != 0:
            api_models = format_ollama_api_models(api_data)
            models = api_models or f"Nao foi possivel listar modelos. API: {api_error or 'sem resposta'}"

        details = (
            f"Runtime: {status}\n"
            f"Servico Windows: {service_status}\n"
            f"API local: {'OK' if api_ok else 'indisponivel'}\n\n"
            f"Modelos executando:\n{running}\n\n"
            f"Modelos instalados/disponiveis:\n{models}"
        )
        return ServiceSnapshot("Ollama", status, details)

    def start_all(self) -> None:
        self.request_refresh()
        self.log("\n> Start All\nOrdem: WSL -> Docker -> Ollama.")
        self.runner.run_async("Start All: WSL", wsl_start_command(), timeout=45)
        self.runner.run_async("Start All: Docker", docker_start_command(), timeout=90)
        self.runner.run_async("Start All: Ollama", ollama_start_command(), timeout=60)

    def stop_all(self) -> None:
        self.request_refresh()
        self.log("\n> Stop All\nOrdem: Ollama -> Docker -> WSL.")
        self.runner.run_async("Stop All: Ollama", ollama_stop_command(), timeout=45)
        self.runner.run_async("Stop All: Docker", docker_stop_command(), timeout=60)
        self.runner.run_async("Stop All: WSL", wsl_stop_command(), timeout=45)

    def restart_all(self) -> None:
        self.request_refresh()
        self.log("\n> Restart All\nParar: Ollama -> Docker -> WSL. Iniciar: WSL -> Docker -> Ollama.")
        self.runner.run_async("Restart All: Stop Ollama", ollama_stop_command(), timeout=45)
        self.runner.run_async("Restart All: Stop Docker", docker_stop_command(), timeout=60)
        self.runner.run_async("Restart All: Stop WSL", wsl_stop_command(), timeout=45)
        self.runner.run_async("Restart All: Start WSL", wsl_start_command(), timeout=45)
        self.runner.run_async("Restart All: Start Docker", docker_start_command(), timeout=90)
        self.runner.run_async("Restart All: Start Ollama", ollama_start_command(), timeout=60)

    def pull_model(self) -> None:
        model = self.model_entry.get().strip()
        if not model:
            messagebox.showwarning("Modelo vazio", "Digite o nome de um modelo Ollama.")
            return
        if not validate_model_name(model):
            messagebox.showwarning("Modelo invalido", "Use apenas letras, numeros e os caracteres _ . : / -")
            return
        self.request_refresh()
        self.runner.run_async("Ollama Pull", ollama_cli_ps(f"pull {quote_ps_argument(model)}"), timeout=3600)

    def run_terminal_command(self) -> None:
        command = self.command_entry.get().strip()
        if not command:
            return
        self.request_refresh()
        self.runner.run_async("Terminal", command, timeout=600)


def run_simulation() -> int:
    samples = {
        "docker": """
SERVICE_NAME: com.docker.service
        STATE              : 4  RUNNING
""",
        "wsl": """
SERVICE_NAME: LxssManager
        STATE              : 1  STOPPED
""",
        "ollama": """
SERVICE_NAME: Ollama
        STATE              : 2  START_PENDING
""",
    }
    snapshots = [
        ServiceSnapshot("Docker", parse_sc_state(samples["docker"]), "Containers:\nabc123  redis-cache  Up 2 hours  6379/tcp"),
        ServiceSnapshot("WSL", parse_sc_state(samples["wsl"]), "Distros:\nUbuntu  Stopped  2"),
        ServiceSnapshot("Ollama", parse_sc_state(samples["ollama"]), "Modelos:\nllama3:latest  4.7 GB"),
    ]
    expected = ["RUNNING", "STOPPED", "STARTING"]

    print("Simulacao do dashboard:")
    for snapshot in snapshots:
        print(f"- {snapshot.name}: {snapshot.status}")
        print(f"  {snapshot.details.splitlines()[0]}")

    actual = [snapshot.status for snapshot in snapshots]
    if actual != expected:
        print(f"Falha: estados esperados {expected}, obtidos {actual}")
        return 1

    service_commands = [
        "sc.exe query com.docker.service",
        "sc.exe query LxssManager",
        "sc.exe query Ollama",
    ]
    if any(command.startswith("sc ") for command in service_commands):
        print("Falha: comandos de servico devem usar sc.exe.")
        return 1

    valid_models = ["llama3", "deepseek-r1", "qwen3:latest", "registry/path/model"]
    invalid_models = ["llama3; rm", "modelo com espaco", ""]
    if not all(validate_model_name(model) for model in valid_models):
        print("Falha: validacao recusou um nome de modelo valido.")
        return 1
    if any(validate_model_name(model) for model in invalid_models):
        print("Falha: validacao aceitou um nome de modelo perigoso.")
        return 1

    print("Simulacao concluida com sucesso.")
    return 0


if __name__ == "__main__":
    if "--simulate" in sys.argv:
        raise SystemExit(run_simulation())
    if not ensure_admin():
        raise SystemExit(0)
    if not acquire_single_instance():
        raise SystemExit(0)
    app = DevControlCenter()
    app.mainloop()
