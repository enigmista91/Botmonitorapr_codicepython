"""Gestore Runbot effimero per GitHub Actions (Odoo 18.0, 19.0, 20.0 + Cloudflare HTTPS Tunnel)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time

from odoo_pr_bot.analyzers.manifest_analyzer import extract_module_name_from_path
from odoo_pr_bot.config import BotConfig
from odoo_pr_bot.github_client import GitHubClient
from odoo_pr_bot.models import PRContext

logger = logging.getLogger(__name__)

TRYCLOUDFLARE_URL_RE = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com")

# Mappa immagini Docker ufficiali / community per le serie supportate
ODOO_DOCKER_IMAGES = {
    "18.0": os.getenv("ODOO_IMAGE_18", "odoo:18.0"),
    "19.0": os.getenv("ODOO_IMAGE_19", "odoo:19.0"),
    "20.0": os.getenv("ODOO_IMAGE_20", "odoo:20.0"),
}


def detect_pr_addon_names(pr: PRContext, workspace_dir: Path | None = None) -> list[str]:
    """Individua i nomi tecnici dei moduli Odoo toccati nella PR (o presenti nella workspace)."""
    modules: set[str] = set()
    for cf in pr.changed_files:
        if cf.status == "removed":
            continue
        mod_name, _ = extract_module_name_from_path(cf.filename)
        if mod_name and not mod_name.startswith("."):
            if workspace_dir is None or (workspace_dir / mod_name / "__manifest__.py").is_file() or (
                workspace_dir / "addons" / mod_name / "__manifest__.py"
            ).is_file():
                modules.add(mod_name)

    if not modules and workspace_dir and workspace_dir.is_dir():
        for manifest in workspace_dir.rglob("__manifest__.py"):
            if any(p.startswith(".") or p in ("venv", ".venv") for p in manifest.parts):
                continue
            modules.add(manifest.parent.name)

    return sorted(modules)


def format_runbot_ready_comment(
    pr: PRContext,
    public_url: str,
    db_name: str,
    series: str,
    installed_modules: list[str],
    duration_minutes: int,
    command_prefix: str = "/ocabot",
) -> str:
    """Genera il commento Markdown con il link e le credenziali del Runbot per la review funzionale."""
    expires_at = (
        datetime.now(timezone.utc) + timedelta(minutes=duration_minutes)
    ).strftime("%H:%M UTC")
    mods_str = ", ".join(f"`{m}`" for m in installed_modules) if installed_modules else "`base`"
    login_url = f"{public_url.rstrip('/')}/web/login?db={db_name}"

    return (
        f"## 🚀 Runbot Odoo `{series}` Attivo — Review Funzionale PR #{pr.pr_number}\n\n"
        f"L'ambiente di test interattivo con i moduli di questa PR pre-installati e con dati demo è pronto!\n\n"
        f"### 👉 [**Clicca qui per aprire Odoo nel Browser ({login_url})**]({login_url})\n\n"
        "| Parametro | Valore |\n"
        "| :--- | :--- |\n"
        f"| **URL Runbot (HTTPS)** | {login_url} |\n"
        f"| **Versione Odoo** | `{series}` |\n"
        f"| **Database** | `{db_name}` |\n"
        f"| **Moduli Installati** | {mods_str} |\n"
        "| **Utente Admin** | `admin` / password: `admin` |\n"
        "| **Utente Demo (standard)** | `demo` / password: `demo` |\n"
        f"| **Durata Sessione** | **{duration_minutes} minuti** (attivo fino alle `{expires_at}`) |\n\n"
        f"> 💡 *Quando la sessione termina, puoi riavviare un nuovo Runbot in qualsiasi momento commentando `{command_prefix} runbot` (oppure `{command_prefix} runbot 45` per 45 minuti).*"
    )


def format_runbot_failed_comment(
    pr: PRContext,
    series: str,
    modules: list[str],
    error_log: str,
) -> str:
    """Genera il commento di errore se l'installazione del modulo nel Runbot fallisce."""
    mods_str = ", ".join(f"`{m}`" for m in modules) if modules else "`base`"
    snippet = error_log[-2500:] if len(error_log) > 2500 else error_log
    return (
        f"## ❌ Errore Avvio Runbot Odoo `{series}` (PR #{pr.pr_number})\n\n"
        f"L'installazione dei moduli {mods_str} sul database di test ha restituito un errore:\n\n"
        f"```text\n{snippet}\n```\n"
    )


def format_runbot_expired_comment(
    pr: PRContext,
    duration_minutes: int,
    command_prefix: str = "/ocabot",
) -> str:
    """Genera il commento di chiusura quando il tempo del Runbot termina."""
    return (
        f"⏹️ **Sessione Runbot terminata** (dopo {duration_minutes} minuti) per la PR #{pr.pr_number}.\n"
        f"Per avviare una nuova istanza di test funzionale, scrivi `{command_prefix} runbot` nei commenti."
    )


async def launch_ephemeral_runbot(
    pr: PRContext,
    config: BotConfig,
    workspace_dir: Path,
    duration_minutes: int = 30,
) -> int:
    """Avvia PostgreSQL + Odoo in Docker, installa i moduli della PR, apre il tunnel HTTPS e posta il link."""
    gh = GitHubClient(config)
    series = config.resolve_series_for_branch(pr.base_branch)
    odoo_image = ODOO_DOCKER_IMAGES.get(series, f"odoo:{series}")
    db_name = f"runbot_pr_{pr.pr_number}"
    net_name = f"runbot_net_{pr.pr_number}"
    pg_container = f"runbot_pg_{pr.pr_number}"
    odoo_container = f"runbot_odoo_{pr.pr_number}"
    cmd_prefix = config.command_prefixes[0] if config.command_prefixes else "/ocabot"

    modules = detect_pr_addon_names(pr, workspace_dir)
    init_modules_csv = ",".join(["base"] + modules) if modules else "base"

    tunnel_proc: subprocess.Popen | None = None
    temp_checkout_dir: str | None = None

    try:
        # 0. Prepara la cartella con i moduli esatti del branch della PR
        addons_mount_dir, temp_checkout_dir = _prepare_pr_addons_dir(
            pr, config, workspace_dir
        )
        modules = detect_pr_addon_names(pr, addons_mount_dir)
        init_modules_csv = ",".join(["base"] + modules) if modules else "base"

        # Pulizia preventiva di eventuali container residui
        _cleanup_containers(pg_container, odoo_container, net_name)

        # 1. Creazione rete Docker e avvio PostgreSQL
        _run_cmd(["docker", "network", "create", net_name], check=True)
        _run_cmd(
            [
                "docker",
                "run",
                "-d",
                "--name",
                pg_container,
                "--network",
                net_name,
                "-e",
                "POSTGRES_USER=odoo",
                "-e",
                "POSTGRES_PASSWORD=odoo",
                "-e",
                "POSTGRES_DB=postgres",
                "postgres:16-alpine",
            ],
            check=True,
        )

        # Attendi che PostgreSQL sia pronto
        for _ in range(20):
            res = _run_cmd(
                ["docker", "exec", pg_container, "pg_isready", "-U", "odoo"]
            )
            if res.returncode == 0:
                break
            await asyncio.sleep(1)

        # Assicura permessi di lettura sui moduli montati
        _run_cmd(["chmod", "-R", "a+rX", str(addons_mount_dir)])

        # 2. Inizializzazione DB e installazione moduli della PR (--stop-after-init)
        init_res = _run_cmd(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                net_name,
                "-v",
                f"{addons_mount_dir}:/mnt/extra-addons:ro",
                "-e",
                f"HOST={pg_container}",
                "-e",
                "USER=odoo",
                "-e",
                "PASSWORD=odoo",
                odoo_image,
                "odoo",
                "--addons-path=/mnt/extra-addons",
                "-d",
                db_name,
                "-i",
                init_modules_csv,
                "--without-demo=False",
                "--stop-after-init",
            ]
        )

        combined_init_logs = f"{init_res.stdout}\n{init_res.stderr}"
        if init_res.returncode != 0 or "CRITICAL" in combined_init_logs:
            await gh.post_issue_comment(
                pr.repo_full_name,
                pr.pr_number,
                format_runbot_failed_comment(pr, series, modules, combined_init_logs),
            )
            return 1

        # 3. Avvio del server Odoo in background sulla porta 8069 (--proxy-mode)
        _run_cmd(
            [
                "docker",
                "run",
                "-d",
                "--name",
                odoo_container,
                "--network",
                net_name,
                "-p",
                "8069:8069",
                "-v",
                f"{addons_mount_dir}:/mnt/extra-addons:ro",
                "-e",
                f"HOST={pg_container}",
                "-e",
                "USER=odoo",
                "-e",
                "PASSWORD=odoo",
                odoo_image,
                "odoo",
                "--addons-path=/mnt/extra-addons",
                f"--db-filter=^{db_name}$",
                "--proxy-mode",
            ],
            check=True,
        )

        # 4. Avvio Cloudflare Quick Tunnel per esporre http://localhost:8069 in HTTPS
        cloudflared_bin = _ensure_cloudflared_binary()
        tunnel_log_path = workspace_dir / ".runbot_tunnel.log"
        tunnel_log_file = open(tunnel_log_path, "w+", encoding="utf-8")
        tunnel_proc = subprocess.Popen(
            [
                cloudflared_bin,
                "tunnel",
                "--url",
                "http://localhost:8069",
                "--no-autoupdate",
            ],
            stdout=tunnel_log_file,
            stderr=subprocess.STDOUT,
        )

        public_url: str | None = None
        for _ in range(30):
            await asyncio.sleep(1)
            tunnel_log_file.flush()
            content = tunnel_log_path.read_text(encoding="utf-8", errors="replace")
            match = TRYCLOUDFLARE_URL_RE.search(content)
            if match:
                public_url = match.group(0)
                break

        if not public_url:
            raise RuntimeError(
                "Impossibile ottenere l'URL pubblico HTTPS da cloudflared."
            )

        # 5. Pubblica il commento con URL e credenziali sulla PR
        ready_msg = format_runbot_ready_comment(
            pr=pr,
            public_url=public_url,
            db_name=db_name,
            series=series,
            installed_modules=modules,
            duration_minutes=duration_minutes,
            command_prefix=cmd_prefix,
        )
        await gh.post_issue_comment(pr.repo_full_name, pr.pr_number, ready_msg)

        # 6. Mantieni viva l'istanza per `duration_minutes` minuti
        end_time = time.monotonic() + (duration_minutes * 60)
        while time.monotonic() < end_time:
            await asyncio.sleep(15)
            if tunnel_proc.poll() is not None:
                break

        await gh.post_issue_comment(
            pr.repo_full_name,
            pr.pr_number,
            format_runbot_expired_comment(pr, duration_minutes, cmd_prefix),
        )
        return 0

    finally:
        if tunnel_proc and tunnel_proc.poll() is None:
            tunnel_proc.terminate()
        _cleanup_containers(pg_container, odoo_container, net_name)
        if temp_checkout_dir:
            shutil.rmtree(temp_checkout_dir, ignore_errors=True)


def _prepare_pr_addons_dir(
    pr: PRContext,
    config: BotConfig,
    workspace_dir: Path,
) -> tuple[Path, str | None]:
    """Assicura che i file montati in Odoo appartengano al commit/branch della PR."""
    if pr.head_branch and pr.repo_full_name and config.github_token:
        tmpdir = tempfile.mkdtemp(prefix=f"runbot_pr_{pr.pr_number}_")
        head_repo = pr.head_repo_full_name or pr.repo_full_name
        clone_url = (
            f"https://x-access-token:{config.github_token}@github.com/{head_repo}.git"
        )
        res = _run_cmd(
            [
                "git",
                "clone",
                "--depth=1",
                "--branch",
                pr.head_branch,
                clone_url,
                tmpdir,
            ]
        )
        if res.returncode == 0:
            cloned_path = Path(tmpdir).resolve()
            if (cloned_path / "addons").is_dir():
                return (cloned_path / "addons").resolve(), tmpdir
            return cloned_path, tmpdir
        shutil.rmtree(tmpdir, ignore_errors=True)

    resolved = workspace_dir.resolve()
    if (resolved / "addons").is_dir():
        return (resolved / "addons").resolve(), None
    return resolved, None


def _ensure_cloudflared_binary() -> str:
    """Restituisce il percorso del binario `cloudflared`, scaricandolo se non è presente."""
    existing = shutil.which("cloudflared")
    if existing:
        return existing

    target = Path("/tmp/cloudflared")
    if target.exists():
        return str(target)

    url = "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64"
    _run_cmd(["curl", "-sSL", url, "-o", str(target)], check=True)
    _run_cmd(["chmod", "+x", str(target)], check=True)
    return str(target)


def _cleanup_containers(pg_container: str, odoo_container: str, net_name: str) -> None:
    """Rimuove container e rete Docker del Runbot."""
    _run_cmd(["docker", "rm", "-f", odoo_container, pg_container])
    _run_cmd(["docker", "network", "rm", net_name])


def _run_cmd(
    args: list[str],
    check: bool = False,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        args,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        universal_newlines=True,
        check=check,
    )
