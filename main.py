#!/usr/bin/env python3
"""
Secure SSH Transfer - v-0.1
- Fixes: "module 'paramiko' has no attribute 'DSSKey'" (Monkeypatch applied)
- Robust authentication, recursive SFTP download with real-time progress.
"""

import os
import sys
import time
import stat
import datetime
import threading
from pathlib import Path

try:
    import paramiko
    
    # --- MONKEYPATCH FOR PARAMIKO 3.0+ COMPATIBILITY ---
    if not hasattr(paramiko, "DSSKey"):
        class _DummyDSSKey: 
            pass
        paramiko.DSSKey = _DummyDSSKey

    from sshtunnel import SSHTunnelForwarder
    import questionary
    from rich.console import Console
    from rich.progress import (
        Progress,
        SpinnerColumn,
        BarColumn,
        TextColumn,
        DownloadColumn,
        TransferSpeedColumn,
        TimeRemainingColumn,
    )
    from rich.panel import Panel
    from rich.prompt import Confirm
except ImportError as e:
    print(f"Missing libraries! Error: {e}")
    print("Please run: pip install sshtunnel paramiko rich questionary")
    sys.exit(1)

# PARAMIKO: Algorithm Support 
try:
    # Attempt to re-enable older key types if the server requires them
    if hasattr(paramiko, "transport") and hasattr(paramiko.transport, "Transport"):
        preferred = (
            "ssh-ed25519",
            "ssh-rsa",
            "rsa-sha2-256",
            "rsa-sha2-512",
            "ssh-dss", 
        )
        # Only set if the library version allows access
        if hasattr(paramiko.transport.Transport, "_preferred_keys"):
            paramiko.transport.Transport._preferred_keys = preferred
except Exception:
    pass

# --- CONFIGURATION --- -> Change settings for each server case
CONF = {
    # Jump Host (Bastion)
    'jump_host': '---',
    'jump_port': 0000,
    'jump_user': '---',
    'jump_key': '---',  # relative or absolute path

    # Target Host
    'target_ip': '---',
    'target_port': 0000,
    'target_user': '---',
    'target_key': '---',

    # Settings
    'start_path': '---',
    'local_download_dir': '---',

    # Behavior
    'allow_agent': True,
    'look_for_keys': False,
    'tunnel_keepalive': 30,
    'auto_open_downloads': True,
}

console = Console()


# Utilities
def get_abs(path: str) -> str:
    return os.path.abspath(os.path.expanduser(path))


def format_bytes(size: int) -> str:
    for unit in ['B', 'KB', 'MB', 'GB', 'TB']:
        if size < 1024.0:
            return f"{size:3.1f}{unit}"
        size /= 1024.0
    return f"{size:.1f}PB"


# Remote session manager
class RemoteSession:
    def __init__(self):
        self.tunnel = None
        self.ssh = None
        self.sftp = None

    def start_tunnel(self) -> bool:
        jump_key = get_abs(CONF['jump_key'])
        
        ssh_pkey = jump_key if os.path.exists(jump_key) else None
        
        if not ssh_pkey:
             console.print(f"[yellow]Warning: Jump key '{jump_key}' not found. Using SSH Agent/Password only.[/yellow]")

        try:
            self.tunnel = SSHTunnelForwarder(
                (CONF['jump_host'], CONF['jump_port']),
                ssh_username=CONF['jump_user'],
                ssh_pkey=ssh_pkey,
                remote_bind_address=(CONF['target_ip'], CONF['target_port']),
                allow_agent=CONF['allow_agent'],
                set_keepalive=CONF['tunnel_keepalive'],
                # mute_exceptions=True, # Uncomment if noise is high
                host_pkey_directories=[], 
            )
            self.tunnel.start()
            console.print(f"[green]Tunnel established -> local bind port: {self.tunnel.local_bind_port}[/green]")
            return True
        except Exception as e:
            console.print(f"[bold red]Tunnel Connection Failed:[/bold red] {e}")
            return False

    def connect_ssh(self) -> bool:
        if not self.tunnel or not self.tunnel.is_active:
            console.print("[red]Tunnel is not active; cannot connect to target.[/red]")
            return False

        port = self.tunnel.local_bind_port
        target_key = get_abs(CONF['target_key'])
        self.ssh = paramiko.SSHClient()
        self.ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())

        connect_kwargs = {
            'hostname': 'localhost',
            'port': port,
            'username': CONF['target_user'],
            'timeout': 10,
            'allow_agent': False,
            'look_for_keys': False,
            # For modern paramiko, enable legacy support if needed:
            # 'disabled_algorithms': {'pubkeys': []} 
        }

        try:
            if os.path.exists(target_key):
                connect_kwargs['key_filename'] = target_key
                try:
                    self.ssh.connect(**connect_kwargs)
                    console.print("[green]Authenticated to target using private key.[/green]")
                except paramiko.AuthenticationException:
                    console.print("[yellow]Key authentication failed; prompting for password.[/yellow]")
                    del connect_kwargs['key_filename']
                    pwd = questionary.password(f"Password for {CONF['target_user']}@target:").ask()
                    if pwd is None: return False
                    connect_kwargs['password'] = pwd
                    self.ssh.connect(**connect_kwargs)
                    console.print("[green]Authenticated to target using password.[/green]")
            else:
                pwd = questionary.password(f"Password for {CONF['target_user']}@target:").ask()
                if pwd is None: return False
                connect_kwargs['password'] = pwd
                self.ssh.connect(**connect_kwargs)
                console.print("[green]Authenticated to target using password.[/green]")

            self.sftp = self.ssh.open_sftp()
            return True

        except Exception as e:
            console.print(f"[bold red]SSH to target failed:[/bold red] {e}")
            self.close()
            return False

    def connect(self, attempts: int = 2, delay: int = 2) -> bool:
        """
        Full connect sequence: start tunnel, then ssh+ sftp.
        """
        for attempt in range(1, attempts + 1):
            console.print(f"[dim]Connection attempt {attempt}/{attempts}[/dim]")
            ok = self.start_tunnel()
            if not ok:
                console.print("[red]Tunnel logic failed.[/red]")
                if attempt < attempts:
                    time.sleep(delay)
                    continue
                return False

            if self.connect_ssh():
                return True
            else:
                self.close()
                if attempt < attempts:
                    time.sleep(delay)
                    continue
                return False

        return False

    def close(self):
        try:
            if self.sftp:
                self.sftp.close()
                self.sftp = None
        except Exception: pass
        try:
            if self.ssh:
                self.ssh.close()
                self.ssh = None
        except Exception: pass
        try:
            if self.tunnel:
                self.tunnel.stop()
                self.tunnel = None
        except Exception: pass


def browse_remote(sftp, initial_path):
    current_path = initial_path
    while True:
        try:
            entries = sftp.listdir_attr(current_path)
        except IOError as e:
            console.print(f"[red]Cannot list {current_path}: {e}[/red]")
            parent = os.path.dirname(current_path.rstrip("/"))
            if parent and parent != current_path:
                current_path = parent
                continue
            return None

        folders = []
        files = []
        for ent in entries:
            name = ent.filename
            if name.startswith('.'):
                continue
            if stat.S_ISDIR(ent.st_mode):
                folders.append((name, ent))
            else:
                files.append((name, ent))

        folders.sort(key=lambda x: x[0].lower())
        files.sort(key=lambda x: x[0].lower())

        choices = []
        folder_name = os.path.basename(current_path.rstrip("/")) or "/"
        choices.append(questionary.Choice(title=f"⬇️  Download this folder: {folder_name}/", value="__DOWNLOAD__"))
        parent = os.path.dirname(current_path.rstrip("/"))
        if parent and parent != current_path:
            choices.append(questionary.Choice(title=".. (go up)", value=parent))
        
        choices.append(questionary.Separator("--- Directories ---"))
        for name, _ in folders:
            choices.append(questionary.Choice(f"📁  {name}", value=os.path.join(current_path, name)))
        
        if files:
            choices.append(questionary.Separator("--- Files (select a folder to download) ---"))
            for name, ent in files:
                size = format_bytes(ent.st_size)
                choices.append(questionary.Choice(f"📄  {name:40} {size}", value="__NO_FILE_DOWNLOAD__"))

        console.clear()
        console.print(Panel(f"[bold blue]Remote Browser[/bold blue]\nLocation: [cyan]{current_path}[/cyan]"))
        sel = questionary.select("Navigate or Download:", choices=choices).ask()
        
        if sel is None:
            return None
        if sel == "__DOWNLOAD__":
            return current_path
        if sel == "__NO_FILE_DOWNLOAD__":
            console.print("[yellow]Please select the parent folder to download contents.[/yellow]")
            time.sleep(1.5)
            continue
        
        current_path = sel


def count_remote(sftp, remote_dir):
    total_files = 0
    total_size = 0

    def _walk(rpath):
        nonlocal total_files, total_size
        try:
            for ent in sftp.listdir_attr(rpath):
                if ent.filename in ('.', '..'): continue
                path = os.path.join(rpath, ent.filename)
                if stat.S_ISDIR(ent.st_mode):
                    _walk(path)
                elif stat.S_ISREG(ent.st_mode):
                    total_files += 1
                    total_size += ent.st_size
        except IOError:
            pass

    _walk(remote_dir)
    return total_files, total_size


def download_recursive(sftp, remote_path):
    remote_path = remote_path.rstrip('/')
    folder_name = os.path.basename(remote_path) or "root"
    timestamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    local_base = Path(get_abs(CONF['local_download_dir']))
    local_dest = local_base / f"{folder_name}_{timestamp}"
    local_dest.mkdir(parents=True, exist_ok=True)

    console.print(f"[cyan]Scanning remote tree to compute total size...[/cyan]")
    with console.status("[green]Scanning remote...[/green]"):
        total_files, total_size = count_remote(sftp, remote_path)

    console.print(f"Found [bold]{total_files}[/bold] files — total {bold_bytes(total_size)}")
    if total_files == 0:
        console.print("[yellow]Nothing to download.[/yellow]")
        return

    if not Confirm.ask("Start download?", default=True):
        return

    progress = Progress(
        SpinnerColumn(),
        TextColumn("{task.fields[filename]}"),
        BarColumn(bar_width=None),
        TextColumn("[progress.percentage]{task.percentage:>3.0f}%"),
        "•",
        DownloadColumn(),
        "•",
        TransferSpeedColumn(),
        "•",
        TimeRemainingColumn(),
    )

    lock = threading.Lock()

    with progress:
        task_total = progress.add_task("total", total=total_size, filename=f"Total ({format_bytes(total_size)})")
        task_file = progress.add_task("file", total=0, filename="Waiting...")

        stack = [(remote_path, str(local_dest))]
        while stack:
            rdir, ldir = stack.pop()
            try:
                entries = sftp.listdir_attr(rdir)
            except IOError as e:
                console.print(f"[red]Skipping {rdir}: {e}[/red]")
                continue

            Path(ldir).mkdir(parents=True, exist_ok=True)

            for ent in entries:
                if ent.filename in ('.', '..'): continue
                rpath = os.path.join(rdir, ent.filename)
                lpath = os.path.join(ldir, ent.filename)

                if stat.S_ISDIR(ent.st_mode):
                    stack.append((rpath, lpath))
                    continue

                file_size = ent.st_size
                progress.update(task_file, total=file_size, completed=0, filename=ent.filename)
                
                transferred_so_far = {'value': 0}

                def cb(transferred, total):
                    with lock:
                        delta = transferred - transferred_so_far['value']
                        transferred_so_far['value'] = transferred
                        if delta > 0:
                            progress.advance(task_total, advance=delta)
                            progress.update(task_file, completed=transferred)

                try:
                    sftp.get(rpath, lpath, callback=cb)
                except Exception as e:
                    console.print(f"[red]Failed to download {rpath}: {e}[/red]")

        progress.update(task_total, completed=total_size)
        progress.update(task_file, completed=progress.tasks[task_file].total or 0, filename="Done")

    console.print(Panel(f"[bold green]Download complete[/bold green]\nSaved to: {local_dest}"))

    if CONF.get('auto_open_downloads', True):
        try:
            if sys.platform.startswith("win"):
                os.startfile(local_dest)
            elif sys.platform == "darwin":
                os.system(f"open '{local_dest}'")
            else:
                os.system(f"xdg-open '{local_dest}'")
        except Exception:
            pass


def bold_bytes(n):
    return f"[bold]{format_bytes(n)}[/bold]"

def main():
    console.clear()
    console.print(Panel.fit("[bold magenta]Secure SSH Transfer - V-0.1[/bold magenta]"))

    session = RemoteSession()
    if not session.connect(attempts=2, delay=2):
        console.print("[red]Could not connect. Exiting.[/red]")
        return

    try:
        selected = browse_remote(session.sftp, CONF['start_path'])
        if not selected:
            console.print("[yellow]Cancelled by user.[/yellow]")
            return

        download_recursive(session.sftp, selected)

    except KeyboardInterrupt:
        console.print("\n[red]Interrupted by user.[/red]")
    finally:
        console.print("[dim]Cleaning up connections...[/dim]")
        session.close()


if __name__ == "__main__":
    main()