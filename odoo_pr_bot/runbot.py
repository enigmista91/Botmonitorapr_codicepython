"""Gestore Runbot effimero per GitHub Actions (Odoo 18.0, 19.0, 20.0 + Tunnel HTTPS con fallback)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import logging
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import tempfile
import time

import httpx

from odoo_pr_bot.analyzers.manifest_analyzer import extract_module_name_from_path
from odoo_pr_bot.config import BotConfig
from odoo_pr_bot.github_client import GitHubClient
from odoo_pr_bot.models import PRContext

logger = logging.getLogger(__name__)

TRYCLOUDFLARE_URL_RE = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com")
LOCALHOST_RUN_URL_RE = re.compile(r"https://[a-zA-Z0-9-]+\.lhr\.life")
SERVEO_URL_RE = re.compile(
    r"https://[a-zA-Z0-9-]+\.(?:serveo\.net|serveousercontent\.com)"
)

TUNNEL_URL_REGEXES = {
    "cloudflare": TRYCLOUDFLARE_URL_RE,
    "localhost.run": LOCALHOST_RUN_URL_RE,
    "serveo": SERVEO_URL_RE,
}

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
            if (
                workspace_dir is None
                or (workspace_dir / mod_name / "__manifest__.py").is_file()
                or (workspace_dir / "addons" / mod_name / "__manifest__.py").is_file()
            ):
                modules.add(mod_name)

    if not modules and workspace_dir and workspace_dir.is_dir():
        for manifest in workspace_dir.rglob("__manifest__.py"):
            if any(p.startswith(".") or p in ("venv", ".venv") for p in manifest.parts):
                continue
            modules.add(manifest.parent.name)

    return sorted(modules)


def extract_tunnel_url(provider: str, log_content: str) -> str | None:
    """Estrae l'URL pubblico HTTPS dall'output testuale del provider di tunnel."""
    regex = TUNNEL_URL_REGEXES.get(provider)
    if not regex:
        return None
    match = regex.search(log_content)
    return match.group(0) if match else None


def resolve_tunnel_providers(provider_setting: str = "auto") -> list[str]:
    """Restituisce l'elenco ordinato dei provider di tunnel da tentare."""
    cleaned = (provider_setting or "auto").strip().lower()
    if cleaned in ("", "auto"):
        return ["cloudflare", "localhost.run", "serveo"]
    if cleaned in TUNNEL_URL_REGEXES:
        return [cleaned]
    return ["cloudflare", "localhost.run", "serveo"]


def format_runbot_ready_comment(
    pr: PRContext,
    public_url: str,
    db_name: str,
    series: str,
    installed_modules: list[str],
    duration_minutes: int,
    command_prefix: str = "/ocabot",
    tunnel_provider: str = "cloudflare",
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
        f"| **Provider Tunnel** | `{tunnel_provider}` |\n"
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
    stage: str = "installazione moduli",
) -> str:
    """Genera il commento di errore se l'avvio del Runbot o del tunnel fallisce."""
    mods_str = ", ".join(f"`{m}`" for m in modules) if modules else "`base`"
    snippet = error_log[-2500:] if len(error_log) > 2500 else error_log
    return (
        f"## ❌ Errore Avvio Runbot Odoo `{series}` (PR #{pr.pr_number})\n\n"
        f"Si è verificato un errore durante la fase di **{stage}** per i moduli {mods_str}:\n\n"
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
    data_volume = f"runbot_data_{pr.pr_number}"
    cmd_prefix = config.command_prefixes[0] if config.command_prefixes else "/ocabot"

    modules = detect_pr_addon_names(pr, workspace_dir)
    tunnel_proc: subprocess.Popen | None = None
    temp_checkout_dir: str | None = None

    try:
        # 0. Prepara la cartella con i moduli esatti del branch della PR
        addons_mount_dir, temp_checkout_dir = _prepare_pr_addons_dir(
            pr, config, workspace_dir
        )
        modules = detect_pr_addon_names(pr, addons_mount_dir)
        init_modules_csv = ",".join(["base"] + modules) if modules else "base"

        # Pulizia preventiva di eventuali container/volumi residui
        _cleanup_containers(pg_container, odoo_container, net_name, data_volume)

        # 1. Creazione rete Docker, volume filestore e avvio PostgreSQL
        _run_cmd(["docker", "network", "create", net_name], check=True)
        _run_cmd(["docker", "volume", "create", data_volume], check=True)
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
        for _ in range(25):
            res = _run_cmd(
                ["docker", "exec", pg_container, "pg_isready", "-U", "odoo"]
            )
            if res.returncode == 0:
                break
            await asyncio.sleep(1)

        # Assicura permessi di lettura sui moduli montati (inclusa la directory temporanea padre)
        if temp_checkout_dir:
            _run_cmd(["chmod", "-R", "a+rX", temp_checkout_dir])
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
                "-v",
                f"{data_volume}:/var/lib/odoo",
                "-e",
                f"HOST={pg_container}",
                "-e",
                "USER=odoo",
                "-e",
                "PASSWORD=odoo",
                odoo_image,
                "--",
                "--addons-path=/usr/lib/python3/dist-packages/odoo/addons,/mnt/extra-addons",
                "-d",
                db_name,
                "-i",
                init_modules_csv,
                "--stop-after-init",
            ]
        )

        combined_init_logs = f"{init_res.stdout}\n{init_res.stderr}"
        if init_res.returncode != 0 or "CRITICAL" in combined_init_logs:
            await gh.post_issue_comment(
                pr.repo_full_name,
                pr.pr_number,
                format_runbot_failed_comment(
                    pr, series, modules, combined_init_logs, stage="installazione moduli"
                ),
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
                "-v",
                f"{data_volume}:/var/lib/odoo",
                "-e",
                f"HOST={pg_container}",
                "-e",
                "USER=odoo",
                "-e",
                "PASSWORD=odoo",
                odoo_image,
                "--",
                "--addons-path=/usr/lib/python3/dist-packages/odoo/addons,/mnt/extra-addons",
                f"--db-filter=^{db_name}$",
                "--proxy-mode",
            ],
            check=True,
        )

        # Attendi che Odoo risponda davvero su http://127.0.0.1:8069 prima di aprire il tunnel
        odoo_ready, odoo_err_logs = await _wait_for_odoo_ready(
            odoo_container, local_port=8069, timeout_seconds=45
        )
        if not odoo_ready:
            await gh.post_issue_comment(
                pr.repo_full_name,
                pr.pr_number,
                format_runbot_failed_comment(
                    pr,
                    series,
                    modules,
                    odoo_err_logs or "Odoo non ha risposto sulla porta 8069 entro 45 secondi.",
                    stage="avvio server Odoo",
                ),
            )
            return 1

        # 4. Avvio Tunnel HTTPS pubblico (Cloudflare HTTP/2 + fallback automatico localhost.run / serveo)
        tunnel_proc, public_url, provider_used, tunnel_diag = await _start_public_tunnel(
            provider_setting=config.runbot_tunnel_provider,
            local_port=8069,
        )

        if not public_url or not tunnel_proc:
            error_msg = (
                "Impossibile ottenere un URL pubblico HTTPS da nessuno dei provider di tunnel.\n\n"
                f"{tunnel_diag}"
            )
            print(error_msg, flush=True)
            await gh.post_issue_comment(
                pr.repo_full_name,
                pr.pr_number,
                format_runbot_failed_comment(
                    pr,
                    series,
                    modules,
                    error_msg,
                    stage="apertura tunnel HTTPS",
                ),
            )
            raise RuntimeError(error_msg)

        # 5. Pubblica il commento con URL e credenziali sulla PR
        ready_msg = format_runbot_ready_comment(
            pr=pr,
            public_url=public_url,
            db_name=db_name,
            series=series,
            installed_modules=modules,
            duration_minutes=duration_minutes,
            command_prefix=cmd_prefix,
            tunnel_provider=provider_used or "cloudflare",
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
            try:
                tunnel_proc.wait(timeout=5)
            except Exception:
                tunnel_proc.kill()
        _cleanup_containers(pg_container, odoo_container, net_name, data_volume)
        if temp_checkout_dir:
            shutil.rmtree(temp_checkout_dir, ignore_errors=True)


async def _wait_for_odoo_ready(
    odoo_container: str,
    local_port: int = 8069,
    timeout_seconds: int = 45,
) -> tuple[bool, str]:
    """Attende che Odoo risponda su HTTP locale e verifica che il container non si sia arrestato."""
    urls = (
        f"http://127.0.0.1:{local_port}/web/health",
        f"http://127.0.0.1:{local_port}/web/login",
    )
    async with httpx.AsyncClient(timeout=3.0) as client:
        for _ in range(timeout_seconds):
            insp = _run_cmd(
                ["docker", "inspect", "-f", "{{.State.Running}}", odoo_container]
            )
            if insp.returncode == 0 and insp.stdout.strip().lower() == "false":
                logs = _run_cmd(["docker", "logs", "--tail", "80", odoo_container])
                return False, f"{logs.stdout}\n{logs.stderr}".strip()

            for url in urls:
                try:
                    resp = await client.get(url)
                    if resp.status_code < 500:
                        return True, ""
                except Exception:
                    pass
            await asyncio.sleep(1)

    logs = _run_cmd(["docker", "logs", "--tail", "80", odoo_container])
    return False, f"{logs.stdout}\n{logs.stderr}".strip()


async def _start_public_tunnel(
    provider_setting: str = "auto",
    local_port: int = 8069,
) -> tuple[subprocess.Popen | None, str | None, str | None, str]:
    """Avvia il tunnel HTTPS provando i provider configurati con fallback automatico."""
    providers = resolve_tunnel_providers(provider_setting)
    diagnostics: list[str] = []

    for provider in providers:
        print(f"[runbot] Tentativo apertura tunnel HTTPS con provider '{provider}'...", flush=True)
        proc, url, log_text = await _start_single_tunnel(
            provider=provider,
            local_port=local_port,
            timeout_seconds=35 if provider == "cloudflare" else 25,
        )
        if proc and url:
            print(f"[runbot] Tunnel attivo ({provider}): {url}", flush=True)
            return proc, url, provider, ""

        tail = log_text.strip()[-800:] if log_text else "(nessun output)"
        diag_entry = f"--- Provider: {provider} ---\n{tail}"
        diagnostics.append(diag_entry)
        print(f"[runbot] Provider '{provider}' fallito:\n{tail}", flush=True)

    return None, None, None, "\n\n".join(diagnostics)


async def _start_single_tunnel(
    provider: str,
    local_port: int,
    timeout_seconds: int = 30,
) -> tuple[subprocess.Popen | None, str | None, str]:
    """Avvia un singolo provider di tunnel e attende l'emissione dell'URL HTTPS nei log."""
    cmd: list[str]
    try:
        if provider == "cloudflare":
            cloudflared_bin = _ensure_cloudflared_binary()
            # --protocol http2 evita timeout QUIC/UDP 7844 nei runner GitHub Actions;
            # 127.0.0.1 evita mismatch IPv6 (::1) vs IPv4 di Docker.
            cmd = [
                cloudflared_bin,
                "tunnel",
                "--no-autoupdate",
                "--protocol",
                "http2",
                "--url",
                f"http://127.0.0.1:{local_port}",
            ]
        elif provider == "localhost.run":
            ssh_bin = shutil.which("ssh")
            if not ssh_bin:
                return None, None, "Client 'ssh' non installato nel runner."
            cmd = [
                ssh_bin,
                "-o",
                "BatchMode=yes",
                "-o",
                "StrictHostKeyChecking=no",
                "-o",
                "UserKnownHostsFile=/dev/null",
                "-o",
                "ConnectTimeout=15",
                "-o",
                "ServerAliveInterval=30",
                "-o",
                "ServerAliveCountMax=3",
                "-T",
                "-R",
                f"80:127.0.0.1:{local_port}",
                "nokey@localhost.run",
            ]
        elif provider == "serveo":
            ssh_bin = shutil.which("ssh")
            if not ssh_bin:
                return None, None, "Client 'ssh' non installato nel runner."
            cmd = [
                ssh_bin,
                "-o",
                "BatchMode=yes",
                "-o",
                "StrictHostKeyChecking=no",
                "-o",
                "UserKnownHostsFile=/dev/null",
                "-o",
                "ConnectTimeout=15",
                "-o",
                "ServerAliveInterval=30",
                "-o",
                "ServerAliveCountMax=3",
                "-T",
                "-R",
                f"80:127.0.0.1:{local_port}",
                "serveo.net",
            ]
        else:
            return None, None, f"Provider tunnel sconosciuto: {provider}"
    except Exception as exc:
        return None, None, f"Errore preparazione provider '{provider}': {exc}"

    log_fd, log_path_str = tempfile.mkstemp(
        prefix=f"runbot_tunnel_{provider}_", suffix=".log"
    )
    log_path = Path(log_path_str)
    log_file = os.fdopen(log_fd, "w+", encoding="utf-8")

    proc: subprocess.Popen | None = None
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )

        for _ in range(timeout_seconds):
            await asyncio.sleep(1)
            log_file.flush()
            content = log_path.read_text(encoding="utf-8", errors="replace")
            url = extract_tunnel_url(provider, content)
            if url:
                # Breve controllo che il processo non sia terminato immediatamente
                await asyncio.sleep(1)
                if proc.poll() is None:
                    log_file.close()
                    return proc, url, content
                break
            if proc.poll() is not None:
                break

        log_file.flush()
        content = log_path.read_text(encoding="utf-8", errors="replace")
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except Exception:
                proc.kill()
        log_file.close()
        return None, None, content
    except Exception as exc:
        if proc and proc.poll() is None:
            proc.kill()
        try:
            log_file.close()
        except Exception:
            pass
        return None, None, str(exc)


def _prepare_pr_addons_dir(
    pr: PRContext,
    config: BotConfig,
    workspace_dir: Path,
) -> tuple[Path, str | None]:
    """Assicura che i file montati in Odoo appartengano al commit/branch della PR (anche da fork)."""
    if pr.repo_full_name and config.github_token:
        tmpdir = tempfile.mkdtemp(prefix=f"runbot_pr_{pr.pr_number}_")
        cloned_ok = False

        # 1. Prova prima il ref PR diretto sul repo base (funziona sia su branch interni sia su fork)
        if pr.pr_number:
            base_url = (
                f"https://x-access-token:{config.github_token}@github.com/{pr.repo_full_name}.git"
            )
            init_res = _run_cmd(["git", "init", tmpdir])
            if init_res.returncode == 0:
                fetch_res = _run_cmd(
                    [
                        "git",
                        "-C",
                        tmpdir,
                        "fetch",
                        "--depth=1",
                        base_url,
                        f"pull/{pr.pr_number}/head:pr_head",
                    ]
                )
                if fetch_res.returncode == 0:
                    co_res = _run_cmd(["git", "-C", tmpdir, "checkout", "pr_head"])
                    cloned_ok = co_res.returncode == 0

        # 2. Fallback: clone diretto del branch head
        if not cloned_ok and pr.head_branch:
            shutil.rmtree(tmpdir, ignore_errors=True)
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
            cloned_ok = res.returncode == 0

        if cloned_ok:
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
    """Restituisce il percorso del binario `cloudflared`, scaricandolo in modo sicuro se manca."""
    existing = shutil.which("cloudflared")
    if existing:
        return existing

    target = Path(tempfile.gettempdir()) / "cloudflared"
    if target.is_file() and target.stat().st_size > 1_000_000 and os.access(str(target), os.X_OK):
        return str(target)

    machine = platform.machine().lower()
    arch = "arm64" if machine in ("aarch64", "arm64") else "amd64"
    url = f"https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-{arch}"

    tmp_download = Path(tempfile.gettempdir()) / f"cloudflared.download.{os.getpid()}"
    res = _run_cmd(
        ["curl", "-fsSL", "--retry", "3", "--retry-delay", "2", url, "-o", str(tmp_download)]
    )
    if res.returncode != 0 or not tmp_download.is_file() or tmp_download.stat().st_size < 1_000_000:
        if tmp_download.exists():
            tmp_download.unlink()
        raise RuntimeError(
            f"Download di cloudflared fallito ({url}): {res.stderr.strip()}"
        )

    _run_cmd(["chmod", "+x", str(tmp_download)], check=True)
    tmp_download.replace(target)
    return str(target)


def _cleanup_containers(
    pg_container: str,
    odoo_container: str,
    net_name: str,
    data_volume: str | None = None,
) -> None:
    """Rimuove container, rete e volume Docker del Runbot."""
    _run_cmd(["docker", "rm", "-f", odoo_container, pg_container])
    _run_cmd(["docker", "network", "rm", net_name])
    if data_volume:
        _run_cmd(["docker", "volume", "rm", "-f", data_volume])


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
