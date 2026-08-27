#!/usr/bin/env python3
"""MAOADC cockpit — TUI de operação no terminal (não é IDE, não é o Painel Lider).

Fontes:
  - Harness: /home/administrador/maoadc-project-harness/data/harness-state.json
  - Bicos: snapshot local se existir; senão journal do maoadc-bico-watcher
  - Agentes: agentOrg + CLIs + processos vivos

Mailbox canônica /opt/agent-collab é root-only. Sem snapshot, a fila de bicos
vem do journal (status/idade/assunto), sem o JSON completo.
"""
from __future__ import annotations

import argparse
import curses
import datetime as dt
import json
import locale
import os
import pathlib
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from typing import Any

HARNESS_STATE = pathlib.Path("/home/administrador/maoadc-project-harness/data/harness-state.json")
SNAPSHOT = pathlib.Path("/home/administrador/.local/share/maoadc/mailbox-snapshot.json")
BALANCE_CACHE = pathlib.Path("/home/administrador/.local/share/maoadc/balance-cache.json")
REASONIX_ENV = pathlib.Path("/home/administrador/.reasonix/.env")
REASONIX_STATS = pathlib.Path("/home/administrador/.reasonix/stats")
BALANCE_TTL_S = 90
THIS_VPS = pathlib.Path("/etc/maoadc/THIS_VPS")
WATCHER_UNIT = "maoadc-bico-watcher.service"
COLLAB = pathlib.Path("/lider/.agent-collab/collab.py")
REFRESH_S = 5
JOURNAL_SINCE = "7 days ago"

AGENT_BINS = {
    "grok": ["/home/administrador/.local/bin/grok", "/home/administrador/.grok/bin/grok"],
    "gemini": ["/home/administrador/.local/bin/gemini"],
    "codex": ["/home/administrador/.local/bin/codex"],
    "deepseek": [
        "/usr/local/bin/deepseek",
        "/home/administrador/.local/lib/node_modules/reasonix/node_modules/@reasonix/cli-linux-x64/bin/reasonix",
        "/home/administrador/.local/bin/reasonix",
        "/home/administrador/.local/bin/dpsk",
    ],
    "muse": ["/home/administrador/.local/bin/muse"],
}

PROC_HINTS = {
    "grok": ("grok", "Grok Build"),
    "gemini": ("gemini",),
    "codex": ("codex",),
    "deepseek": ("reasonix", "deepseek"),
    "muse": ("muse",),
}

MSG_ID = r"(msg_[A-Za-z0-9_]+)"
PENDING_RE = re.compile(
    rf"Detectado bico pendente {MSG_ID} de (\S+) para (\S+) \(Assunto: '(.*)'\)"
)
SPAWN_RE = re.compile(rf"Bico {MSG_ID}: spawn (\S+) modo=(\S+) timeout=(\d+)s")
START_RE = re.compile(rf"Iniciando execução do agente (\S+) em background para bico {MSG_ID}")
DONE_RE = re.compile(rf"Bico {MSG_ID} finalizado pelo watcher com status (\S+)\.")
TIMEOUT_RE = re.compile(rf"Tempo limite expirado \((\d+)s\) para o agente (\S+) no bico {MSG_ID}")
BLOCKED_RE = re.compile(rf"Bico {MSG_ID}: blocked após")
TS_RE = re.compile(r"\[(\d{4}-\d{2}-\d{2}T[^\]]+)\]")
FAIL_RE = re.compile(
    rf"Agente (\S+) falhou \(código (\d+)\) sem resposta para bico {MSG_ID}\.(?: Stderr: (.*))?"
)
INVALID_RE = re.compile(rf"Destinatário (\S+) inválido ou não suportado para bico {MSG_ID}")
STALE_HOURS = 24


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def parse_iso(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def age_label(ts: dt.datetime | None, now: dt.datetime | None = None) -> str:
    if ts is None:
        return "—"
    now = now or now_utc()
    sec = max(0, int((now - ts).total_seconds()))
    if sec < 90:
        return f"{sec}s"
    if sec < 3600:
        return f"{sec // 60}m"
    if sec < 86400:
        return f"{sec // 3600}h{((sec % 3600) // 60):02d}m"
    return f"{sec // 86400}d"


def classify_fail(stderr: str, code: str) -> str:
    text = (stderr or "").lower()
    if "not signed in" in text:
        return "grok sem login (watcher root)"
    if "fatalauthenticationerror" in text or "manual authorization" in text:
        return "gemini sem auth no watcher"
    if "cjs/loader" in text or "cannot find module" in text:
        return "codex binário/node no watcher"
    if "destinatário inválido" in text:
        return "destinatário inválido no watcher"
    if stderr:
        return clip(stderr.strip().splitlines()[0], 72)
    return f"exit {code}"


def is_fresh(row: dict[str, Any], now: dt.datetime | None = None) -> bool:
    """Inbox = recado enviado há <24h. Fechar hoje um bico de 5d não o mantém."""
    if (row.get("status") or "") == "archived":
        return False
    now = now or now_utc()
    if row.get("status") == "processing" and isinstance(row.get("started_at"), dt.datetime):
        if (now - row["started_at"]).total_seconds() <= 2 * 3600:
            return True
    sent = row.get("timestamp")
    if not isinstance(sent, dt.datetime):
        return False
    return (now - sent).total_seconds() <= STALE_HOURS * 3600


def clip(text: str, width: int) -> str:
    if width <= 0:
        return ""
    if len(text) <= width:
        return text
    if width <= 1:
        return text[:width]
    return text[: width - 1] + "…"


def vps_name() -> str:
    if THIS_VPS.is_file():
        return THIS_VPS.read_text(encoding="utf-8").strip() or "desconhecida"
    return "desconhecida"


def load_harness() -> dict[str, Any]:
    if not HARNESS_STATE.is_file():
        return {"projects": [], "policy": {}, "updatedAt": None}
    return json.loads(HARNESS_STATE.read_text(encoding="utf-8"))


def load_snapshot() -> dict[str, Any] | None:
    if not SNAPSHOT.is_file():
        return None
    try:
        data = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    updated = parse_iso(data.get("updatedAt"))
    data["_age"] = age_label(updated)
    data["_stale"] = True
    if updated is not None:
        data["_stale"] = (now_utc() - updated).total_seconds() > 120
    return data


def journal_lines() -> list[str]:
    try:
        proc = subprocess.run(
            [
                "journalctl",
                "-u",
                WATCHER_UNIT,
                "--since",
                JOURNAL_SINCE,
                "--no-pager",
                "-o",
                "cat",
            ],
            capture_output=True,
            text=True,
            timeout=8,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if proc.returncode != 0:
        return []
    return proc.stdout.splitlines()


def parse_journal(lines: list[str]) -> dict[str, dict[str, Any]]:
    items: dict[str, dict[str, Any]] = {}

    def rec(msg_id: str) -> dict[str, Any]:
        row = items.get(msg_id)
        if row is None:
            row = {
                "id": msg_id,
                "sender": "",
                "recipient": "",
                "subject": "",
                "status": "unknown",
                "modo": "",
                "timeout_s": None,
                "timestamp": None,
                "started_at": None,
                "ended_at": None,
                "error": "",
                "source": "journal",
            }
            items[msg_id] = row
        return row

    for line in lines:
        ts = None
        mts = TS_RE.search(line)
        if mts:
            ts = parse_iso(mts.group(1))
        body = line
        if mts:
            body = line[mts.end() :].strip()

        m = PENDING_RE.search(body)
        if m:
            row = rec(m.group(1))
            row["sender"] = m.group(2)
            row["recipient"] = m.group(3)
            row["subject"] = m.group(4)
            if row["status"] in {"unknown", "pending"}:
                row["status"] = "pending"
            row["timestamp"] = ts or row["timestamp"]
            continue
        m = SPAWN_RE.search(body)
        if m:
            row = rec(m.group(1))
            row["recipient"] = m.group(2)
            row["modo"] = m.group(3)
            row["timeout_s"] = int(m.group(4))
            row["status"] = "processing"
            row["started_at"] = ts or row["started_at"]
            continue
        m = START_RE.search(body)
        if m:
            row = rec(m.group(2))
            row["recipient"] = m.group(1)
            row["status"] = "processing"
            row["started_at"] = ts or row["started_at"]
            continue
        m = DONE_RE.search(body)
        if m:
            row = rec(m.group(1))
            row["status"] = m.group(2).rstrip(".")
            row["ended_at"] = ts
            continue
        m = TIMEOUT_RE.search(body)
        if m:
            row = rec(m.group(3))
            row["recipient"] = m.group(2)
            row["timeout_s"] = int(m.group(1))
            row["error"] = f"timeout {m.group(1)}s"
            if row["status"] != "blocked":
                row["status"] = "processing"
            continue
        m = BLOCKED_RE.search(body)
        if m:
            row = rec(m.group(1))
            row["status"] = "blocked"
            row["ended_at"] = ts
            continue
        m = FAIL_RE.search(body)
        if m:
            row = rec(m.group(3))
            row["recipient"] = m.group(1)
            row["status"] = "error"
            row["error"] = classify_fail(m.group(4) or "", m.group(2))
            row["ended_at"] = ts
            continue
        m = INVALID_RE.search(body)
        if m:
            row = rec(m.group(2))
            row["recipient"] = m.group(1)
            row["status"] = "error"
            row["error"] = "destinatário inválido no watcher"
            row["ended_at"] = ts
    return items


def snapshot_messages(snap: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    if not snap:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for raw in snap.get("messages") or []:
        msg_id = raw.get("id")
        if not msg_id:
            continue
        out[msg_id] = {
            "id": msg_id,
            "sender": raw.get("sender") or "",
            "recipient": raw.get("recipient") or "",
            "subject": raw.get("subject") or "",
            "status": raw.get("status") or "unknown",
            "modo": raw.get("modo") or "",
            "timeout_s": raw.get("timeout_s"),
            "timestamp": parse_iso(raw.get("timestamp")),
            "started_at": parse_iso(raw.get("started_at")),
            "ended_at": parse_iso(raw.get("completed_at") or raw.get("blocked_at")),
            "error": raw.get("error") or "",
            "source": "snapshot",
        }
    return out


def merge_bicos(journal: dict[str, dict[str, Any]], snap: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    merged = dict(journal)
    for msg_id, row in snap.items():
        if msg_id not in merged:
            merged[msg_id] = row
            continue
        cur = merged[msg_id]
        for key in ("sender", "recipient", "subject", "modo", "error"):
            if not cur.get(key) and row.get(key):
                cur[key] = row[key]
        rank = {
            "unknown": 0,
            "pending": 1,
            "processing": 2,
            "error": 3,
            "blocked": 4,
            "completed": 4,
            "replied": 3,
        }
        if rank.get(row["status"], 0) >= rank.get(cur["status"], 0):
            cur["status"] = row["status"]
        if row.get("started_at") and not cur.get("started_at"):
            cur["started_at"] = row["started_at"]
        if row.get("ended_at"):
            cur["ended_at"] = row["ended_at"]
        if row.get("timeout_s") is not None:
            cur["timeout_s"] = row["timeout_s"]
        cur["source"] = "snapshot+journal"
    rows = list(merged.values())

    def sort_key(item: dict[str, Any]) -> tuple:
        ts = item.get("ended_at") or item.get("started_at") or item.get("timestamp")
        epoch = ts.timestamp() if isinstance(ts, dt.datetime) else 0.0
        live = 0 if item.get("status") in {"processing", "pending"} else 1
        return (live, -epoch)

    rows.sort(key=sort_key)
    return rows


def live_procs() -> dict[str, list[str]]:
    try:
        proc = subprocess.run(["ps", "-eo", "pid,etime,comm,args"], capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    found: dict[str, list[str]] = {k: [] for k in PROC_HINTS}
    for line in proc.stdout.splitlines()[1:]:
        low = line.lower()
        if "maoadc-cockpit" in low or "cockpit.py" in low:
            continue
        for agent, hints in PROC_HINTS.items():
            if any(h.lower() in low for h in hints):
                found[agent].append(clip(line.strip(), 80))
                break
    return found


def bin_ok(agent: str) -> bool:
    return any(pathlib.Path(p).exists() for p in AGENT_BINS.get(agent, []))


def _read_env_key(path: pathlib.Path, name: str) -> str | None:
    if not path.is_file():
        return None
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.startswith(name + "="):
                return line.split("=", 1)[1].strip().strip('"').strip("'") or None
    except OSError:
        return None
    return None


def reasonix_today_usage() -> dict[str, Any]:
    day = now_utc().date().isoformat()
    path = REASONIX_STATS / f"{day}.jsonl"
    tokens = 0
    cost = 0.0
    currency = "USD"
    n = 0
    if not path.is_file():
        return {"tokens": 0, "cost": 0.0, "currency": currency, "requests": 0}
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if row.get("turn") and "total" not in row:
                continue
            if "total" not in row:
                continue
            tokens += int(row.get("total") or 0)
            cost += float(row.get("cost_amount") or 0)
            currency = str(row.get("cost_currency") or currency)
            n += int(row.get("requests") or 1)
    except OSError:
        pass
    return {"tokens": tokens, "cost": cost, "currency": currency, "requests": n}


def fetch_deepseek_balance(force: bool = False) -> dict[str, Any]:
    if not force and BALANCE_CACHE.is_file():
        try:
            cached = json.loads(BALANCE_CACHE.read_text(encoding="utf-8"))
            at = parse_iso(cached.get("at"))
            if at and (now_utc() - at).total_seconds() < BALANCE_TTL_S:
                return cached
        except (OSError, json.JSONDecodeError):
            pass
    key = _read_env_key(REASONIX_ENV, "DEEPSEEK_API_KEY")
    usage = reasonix_today_usage()
    payload: dict[str, Any] = {
        "at": now_utc().replace(microsecond=0).isoformat(),
        "agent": "deepseek",
        "usage_today": usage,
    }
    if not key:
        payload["ok"] = False
        payload["label"] = "sem DEEPSEEK_API_KEY"
        return payload
    req = urllib.request.Request(
        "https://api.deepseek.com/user/balance",
        headers={"Authorization": f"Bearer {key}", "Accept": "application/json"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
        payload["ok"] = False
        payload["label"] = f"saldo erro: {type(exc).__name__}"
        return payload
    infos = data.get("balance_infos") or []
    usd = next((item for item in infos if item.get("currency") == "USD"), infos[0] if infos else {})
    total = str(usd.get("total_balance") or "?")
    currency = str(usd.get("currency") or "USD")
    available = bool(data.get("is_available"))
    payload.update(
        {
            "ok": True,
            "available": available,
            "currency": currency,
            "total": total,
            "granted": str(usd.get("granted_balance") or "0"),
            "topped_up": str(usd.get("topped_up_balance") or "0"),
            "label": f"{currency} {total}" + ("" if available else " INSUFICIENTE"),
        }
    )
    try:
        BALANCE_CACHE.parent.mkdir(parents=True, exist_ok=True)
        BALANCE_CACHE.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.chmod(BALANCE_CACHE, 0o600)
    except OSError:
        pass
    return payload


def agent_wallet(agent: str, force: bool = False) -> dict[str, Any]:
    if agent == "deepseek":
        return fetch_deepseek_balance(force=force)
    labels = {
        "grok": "conta Grok (sem carteira API)",
        "gemini": "cota Google (sem saldo $)",
        "codex": "assinatura Codex (sem saldo $)",
        "muse": "sem endpoint de saldo",
    }
    return {"ok": False, "label": labels.get(agent, "sem saldo"), "kind": "none"}


def open_blockers(project: dict[str, Any]) -> list[dict[str, Any]]:
    closed = {"resolved", "closed", "done", "passed", "completed"}
    out = []
    for item in project.get("blockers") or []:
        status = str(item.get("status") or "open").lower()
        if status not in closed:
            out.append(item)
    return out


def blocker_objetivo(item: dict[str, Any]) -> str:
    text = str(item.get("objetivo") or "").strip()
    if text:
        return text
    summary = str(item.get("summary") or item.get("title") or "").strip()
    if not summary:
        return str(item.get("id") or "")
    first = summary.split(".")[0].strip()
    return first.replace("\n", " ")[:160]


def all_pendencias(harness: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for proj in harness.get("projects") or []:
        pid = str(proj.get("id") or "")
        for item in open_blockers(proj):
            rows.append(
                {
                    "project": pid,
                    "project_name": proj.get("name") or pid,
                    "project_status": proj.get("status"),
                    "id": item.get("id"),
                    "status": item.get("status") or "open",
                    "summary": item.get("summary") or "",
                    "objetivo": blocker_objetivo(item),
                    "actor": item.get("actor"),
                    "updatedAt": item.get("updatedAt"),
                }
            )
    return rows


def collect_local_mailbox() -> list[dict[str, Any]]:
    base = pathlib.Path(os.path.expanduser("~")) / ".agent-collab" / "mailbox"
    messages = []
    if not base.is_dir():
        return []
    for folder in ["pending", "completed", "blocked"]:
        folder_path = base / folder
        if not folder_path.is_dir():
            continue
        for path in folder_path.glob("*.json"):
            try:
                with path.open("r", encoding="utf-8") as f:
                    msg = json.load(f)
                    msg["_folder"] = folder
                    msg["_path"] = str(path)
                    messages.append(msg)
            except Exception:
                continue
    # Ordenar por data (at) descendente
    messages.sort(key=lambda x: str(x.get("at", "")), reverse=True)
    return messages


def collect(force_balance: bool = False) -> dict[str, Any]:
    harness = load_harness()
    snap = load_snapshot()
    journal = parse_journal(journal_lines())
    bicos = merge_bicos(journal, snapshot_messages(snap))
    counts = {"processing": 0, "pending": 0, "blocked": 0, "completed": 0, "error": 0, "other": 0}
    stale = {"error": 0, "blocked": 0, "completed": 0}
    now = now_utc()
    for row in bicos:
        key = row.get("status") or "other"
        if key not in counts:
            key = "other"
        if is_fresh(row, now):
            counts[key] += 1
        elif key in stale:
            stale[key] += 1
    mailbox_note = "journal"
    if snap:
        mailbox_note = f"snapshot {snap.get('_age')}"
        if snap.get("_stale"):
            mailbox_note += " STALE"
        mailbox_note += " + journal"
    else:
        mailbox_note = "journal (mailbox root-only; rode: maoadc snapshot)"
    return {
        "at": now_utc(),
        "vps": vps_name(),
        "harness": harness,
        "bicos": bicos,
        "counts": counts,
        "stale": stale,
        "mailbox_note": mailbox_note,
        "procs": live_procs(),
        "pendencias": all_pendencias(harness),
        "correio": collect_local_mailbox(),
        "org": (harness.get("policy") or {}).get("agentOrg") or [],
        "wallets": {
            agent: agent_wallet(agent, force=force_balance and agent == "deepseek")
            for agent in ("codex", "gemini", "grok", "muse", "deepseek")
        },
    }


SHORT_HELP = (
    "1 bicos  2 pendências  3 agentes  4 correio   j/k navega   enter detalhe   r refresh   : comando   q sai"
)
COMMANDS = (
    "comandos: list | all | recent | read <id> | saldo | whereami | harness | snapshot | help | q"
)


def format_bico_line(row: dict[str, Any], width: int) -> str:
    status = (row.get("status") or "?").upper()
    route = f"{row.get('sender') or '?'}→{row.get('recipient') or '?'}"
    modo = row.get("modo") or ""
    when = row.get("started_at") or row.get("timestamp") or row.get("ended_at")
    age = age_label(when)
    limit = f"/{row['timeout_s']}s" if row.get("timeout_s") else ""
    head = f"{status:<11} {clip(row.get('id',''), 28):<28} {clip(route, 18):<18} {age}{limit}"
    if modo:
        head += f" {modo}"
    if (row.get("status") or "") in {"error", "blocked"}:
        subj = row.get("error") or row.get("subject") or ""
    else:
        subj = row.get("subject") or row.get("error") or ""
    line = f"{head}  {subj}"
    return clip(line, width)


PENDENCIA_PROJ = {
    "maoadc-project-harness": "harness",
    "painel-fornecedor": "fornecedor",
    "projeto-rh": "rh",
    "painel-lider": "lider",
}


def format_pendencia_line(row: dict[str, Any], width: int) -> str:
    raw = str(row.get("project") or "")
    proj = PENDENCIA_PROJ.get(raw, clip(raw, 12))
    objetivo = row.get("objetivo") or blocker_objetivo(row)
    return clip(f"{proj:<12}  {objetivo}", width)


def format_correio_line(row: dict[str, Any], width: int) -> str:
    status = "[NOVA]" if row.get("_folder") == "pending" else "      "
    at = row.get("at") or ""
    sender = clip(str(row.get("from") or ""), 10)
    subject = clip(str(row.get("subject") or ""), 50)
    return f"{status} {sender:<10}  {subject:<50}  {at[:16]}"


def format_once(data: dict[str, Any]) -> str:
    at = data["at"].strftime("%Y-%m-%d %H:%M:%S UTC")
    lines = [
        f"M  MAOADC  cockpit    {data['vps']}    {at}",
        f"fonte: {data['mailbox_note']}",
        "",
        "BICOS",
        f"  processing {data['counts']['processing']}  pending {data['counts']['pending']}  "
        f"blocked {data['counts']['blocked']}  error {data['counts']['error']}  "
        f"completed {data['counts']['completed']}",
    ]
    visible = [row for row in data["bicos"] if is_fresh(row, data["at"])]
    for row in visible[:12]:
        lines.append("  " + format_bico_line(row, 118))
    if not visible:
        lines.append("  (nenhum bico fresco no journal/snapshot)")
    lines += ["", "HARNESS"]
    for proj in data["harness"].get("projects") or []:
        phase = proj.get("phase") or {}
        hb = proj.get("heartbeat") or {}
        nblock = len(open_blockers(proj))
        lines.append(
            f"  {clip(str(proj.get('id')), 22):<22} {clip(str(proj.get('status')), 16):<16} "
            f"fase={clip(str(phase.get('id') or phase.get('name') or '—'), 28)}  "
            f"hb {age_label(parse_iso(hb.get('at')))}  blockers={nblock}"
        )
    pend = data.get("pendencias") or []
    lines += ["", f"PENDENCIAS  {len(pend)} abertas"]
    lines.append(f"  {'projeto':<12}  o que se ganha ao resolver")
    if not pend:
        lines.append("  (nenhuma)")
    for row in pend:
        lines.append("  " + format_pendencia_line(row, 118))
    lines += ["", "AGENTES"]
    org = {item.get("agent"): item for item in data["org"]}
    procs = data["procs"]
    wallets = data.get("wallets") or {}
    for agent in ("codex", "gemini", "grok", "muse", "deepseek"):
        meta = org.get(agent) or {"title": "?", "domain": ""}
        live = "LIVE" if procs.get(agent) else "—"
        cli = "cli" if bin_ok(agent) else "sem-cli"
        wallet = (wallets.get(agent) or {}).get("label") or "—"
        extra = ""
        usage = (wallets.get(agent) or {}).get("usage_today") or {}
        if usage.get("tokens"):
            extra = f"  hoje {usage['tokens']} tok / {usage.get('currency','USD')} {usage.get('cost',0):.2f}"
        lines.append(
            f"  {agent:<10} {clip(str(meta.get('title')), 22):<22} {cli:<8} {live:<4}  {wallet}{extra}"
        )
    lines += ["", SHORT_HELP, COMMANDS]
    return "\n".join(lines) + "\n"


class Cockpit:
    def __init__(self, stdscr: curses.window) -> None:
        self.stdscr = stdscr
        self.view = 0  # 0 bicos 1 harness 2 agentes 3 correio
        self.selected = 0
        self.detail_offset = 0
        self.data = collect()
        self.status = SHORT_HELP
        self.cmd: str | None = None
        self.detail = False
        self.show_all = False
        self.last_refresh = time.time()

    def refresh_data(self) -> None:
        self.data = collect()
        self.last_refresh = time.time()
        n = self._rows()
        if self.selected >= len(n):
            self.selected = max(0, len(n) - 1)
        self.detail_offset = 0

    def _rows(self) -> list[Any]:
        if self.view == 0:
            if self.show_all:
                return self.data["bicos"]
            return [row for row in self.data["bicos"] if is_fresh(row, self.data["at"])]
        if self.view == 1:
            return self.data.get("pendencias") or []
        if self.view == 3:
            return self.data.get("correio") or []
        org = {item.get("agent"): item for item in self.data["org"]}
        return [
            {"agent": a, **(org.get(a) or {"title": "—", "domain": ""})}
            for a in ("codex", "gemini", "grok", "muse", "deepseek")
        ]

    def run(self) -> None:
        curses.curs_set(0)
        self.stdscr.nodelay(True)
        self.stdscr.timeout(200)
        while True:
            if time.time() - self.last_refresh >= REFRESH_S and self.cmd is None:
                self.refresh_data()
            self.draw()
            try:
                key = self.stdscr.get_wch()
            except curses.error:
                continue
            if key == curses.KEY_RESIZE:
                continue
            if self.cmd is not None:
                self._cmd_key(key)
                continue
            if key in ("q", "Q"):
                return
            if key in ("r", "R"):
                self.refresh_data()
                self.status = "refresh"
            elif key in ("1",):
                self.view, self.selected, self.detail, self.detail_offset = 0, 0, False, 0
            elif key in ("2",):
                self.view, self.selected, self.detail, self.detail_offset = 1, 0, False, 0
            elif key in ("3",):
                self.view, self.selected, self.detail, self.detail_offset = 2, 0, False, 0
            elif key in ("4",):
                self.view, self.selected, self.detail, self.detail_offset = 3, 0, False, 0
            elif key in ("j", curses.KEY_DOWN):
                if self.detail:
                    self.detail_offset += 1
                else:
                    self.selected = min(self.selected + 1, max(0, len(self._rows()) - 1))
                    self.detail_offset = 0
            elif key in ("k", curses.KEY_UP):
                if self.detail:
                    self.detail_offset = max(0, self.detail_offset - 1)
                else:
                    self.selected = max(0, self.selected - 1)
                    self.detail_offset = 0
            elif key in ("\n", curses.KEY_ENTER):
                self.detail = not self.detail
                self.detail_offset = 0
            elif key == ":":
                self.cmd = ""
                curses.curs_set(1)
            elif key in ("h", "?"):
                self.status = COMMANDS

    def _cmd_key(self, key: Any) -> None:
        if key in ("\x1b",):
            self.cmd = None
            curses.curs_set(0)
            return
        if key in ("\n", curses.KEY_ENTER):
            line = (self.cmd or "").strip()
            self.cmd = None
            curses.curs_set(0)
            self.status = self.exec_cmd(line)
            return
        if key in (curses.KEY_BACKSPACE, "\x7f", "\b"):
            self.cmd = (self.cmd or "")[:-1]
            return
        if isinstance(key, str) and key.isprintable():
            self.cmd = (self.cmd or "") + key

    def exec_cmd(self, line: str) -> str:
        if not line or line in {"q", "quit"}:
            if line.startswith("q"):
                raise SystemExit(0)
            return SHORT_HELP
        parts = line.split()
        cmd = parts[0]
        if cmd in {"help", "h"}:
            return COMMANDS
        if cmd == "list":
            self.view = 0
            self.refresh_data()
            return f"{len(self._rows())} bicos visíveis"
        if cmd == "all":
            self.show_all = True
            self.view = 0
            self.selected = 0
            return f"histórico: {len(self.data['bicos'])} bicos (7d)"
        if cmd in {"recent", "fresh"}:
            self.show_all = False
            self.view = 0
            self.selected = 0
            return f"só <{STALE_HOURS}h (pending/processing velhos saem)"
        if cmd == "r" or cmd == "refresh":
            self.refresh_data()
            return "refresh"
        if cmd == "1":
            self.view = 0
            return "view bicos"
        if cmd == "2":
            self.view = 1
            return "view harness"
        if cmd == "3":
            self.view = 2
            return "view agentes"
        if cmd == "4":
            self.view = 3
            return "view correio"
        if cmd in {"saldo", "balance", "tokens"}:
            self.data = collect(force_balance=True)
            self.last_refresh = time.time()
            self.view = 2
            wallet = (self.data.get("wallets") or {}).get("deepseek") or {}
            return f"deepseek {wallet.get('label') or '—'}"
        if cmd == "snapshot":
            return "sudo /home/administrador/.local/bin/maoadc-snapshot-mailbox"
        if cmd == "whereami":
            return self._run(["whereami"])
        if cmd == "harness":
            return self._run(
                ["python3", "/home/administrador/maoadc-project-harness/harness.py", "status"]
            )
        if cmd == "read":
            if len(parts) < 2:
                return "uso: read msg_..."
            return self._read_bico(parts[1])
        if cmd == "send":
            return "mailbox root-only. sudo python3 /opt/agent-collab/collab.py mailbox send --from grok --to <agente> --subject ... --content -"
        return f"comando desconhecido: {cmd}"

    def _run(self, argv: list[str]) -> str:
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=8)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return f"falha: {exc}"
        text = (proc.stdout or proc.stderr or "").strip().replace("\n", " | ")
        return clip(text, 240) or f"exit {proc.returncode}"

    def _read_bico(self, msg_id: str) -> str:
        row = next((b for b in self.data["bicos"] if b.get("id") == msg_id or b.get("id", "").endswith(msg_id)), None)
        if row is None:
            return f"não vi {msg_id} no journal/snapshot"
        bits = [
            row.get("id"),
            row.get("status"),
            f"{row.get('sender')}→{row.get('recipient')}",
            row.get("modo") or "",
            row.get("subject") or "",
            row.get("error") or "",
        ]
        return clip("  ".join(x for x in bits if x), 240)

    def _colors(self) -> dict[str, int]:
        if not curses.has_colors():
            return {k: 0 for k in ("title", "muted", "ok", "warn", "bad", "sel", "mark", "nav", "plain")}
        curses.start_color()
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_CYAN, -1)
        curses.init_pair(2, curses.COLOR_WHITE, -1)
        curses.init_pair(3, curses.COLOR_GREEN, -1)
        curses.init_pair(4, curses.COLOR_YELLOW, -1)
        curses.init_pair(5, curses.COLOR_RED, -1)
        curses.init_pair(6, curses.COLOR_BLACK, curses.COLOR_CYAN)
        curses.init_pair(7, curses.COLOR_WHITE, curses.COLOR_CYAN)
        curses.init_pair(8, curses.COLOR_CYAN, curses.COLOR_BLACK)
        return {
            "title": curses.color_pair(1) | curses.A_BOLD,
            "muted": curses.color_pair(2) | curses.A_DIM,
            "plain": curses.color_pair(2),
            "ok": curses.color_pair(3) | curses.A_BOLD,
            "warn": curses.color_pair(4) | curses.A_BOLD,
            "bad": curses.color_pair(5) | curses.A_BOLD,
            "sel": curses.color_pair(6),
            "mark": curses.color_pair(7) | curses.A_BOLD,
            "nav": curses.color_pair(8),
        }

    def _add(self, y: int, x: int, text: str, attr: int = 0) -> None:
        h, w = self.stdscr.getmaxyx()
        if y < 0 or y >= h or x >= w:
            return
        text = clip(text, max(0, w - x - 1))
        try:
            self.stdscr.addstr(y, x, text, attr)
        except curses.error:
            pass

    def draw(self) -> None:
        self.stdscr.erase()
        h, w = self.stdscr.getmaxyx()
        c = self._colors()
        at = self.data["at"].strftime("%H:%M:%S UTC")
        self._add(0, 1, " M ", c["mark"])
        self._add(0, 5, "MAOADC  cockpit", c["title"])
        right = f"{self.data['vps']}  {at}"
        self._add(0, max(5, w - len(right) - 2), right, c["plain"])
        self._add(1, 1, clip(f"fonte: {self.data['mailbox_note']}", w - 2), c["plain"])
        self._hline(2, c["muted"])

        nav_w = 16
        views = ["1 Bicos", "2 Pendências", "3 Agentes", "4 Correio"]
        for i, label in enumerate(views):
            attr = c["sel"] if i == self.view else c["nav"]
            mark = "▸ " if i == self.view else "  "
            self._add(4 + i * 2, 1, clip(mark + label, nav_w - 1), attr)

        counts = self.data["counts"]
        self._add(12, 1, f"run {counts['processing']}", c["warn"])
        self._add(13, 1, f"pend {counts['pending']}", c["title"])
        self._add(14, 1, f"blk {counts['blocked']}", c["bad"])
        self._add(15, 1, f"ok {counts['completed']}", c["ok"])

        col = nav_w + 2
        self._vline(3, col - 1, h - 4, c["muted"])
        if self.detail:
            self._draw_detail(3, col, h - 5, w - col - 1, c)
        else:
            self._draw_list(3, col, h - 5, w - col - 1, c)

        self._hline(h - 2, c["muted"])
        if self.cmd is not None:
            self._add(h - 2, 1, clip(": " + self.cmd, w - 2), c["title"])
        else:
            self._add(h - 2, 1, clip(self.status, w - 2), c["plain"])
        self._add(h - 1, 1, clip(SHORT_HELP, w - 2), c["plain"])
        self.stdscr.refresh()

    def _hline(self, y: int, attr: int) -> None:
        _, w = self.stdscr.getmaxyx()
        self._add(y, 0, "─" * max(0, w - 1), attr)

    def _vline(self, y: int, x: int, height: int, attr: int) -> None:
        for i in range(height):
            self._add(y + i, x, "│", attr)

    def _status_attr(self, status: str, c: dict[str, int]) -> int:
        status = (status or "").lower()
        if status in {"completed", "passed", "ok"}:
            return c["ok"]
        if status in {"processing", "running", "pending"}:
            return c["warn"]
        if status in {"blocked", "error", "failed"}:
            return c["bad"]
        return c["muted"]

    def _draw_list(self, y: int, x: int, height: int, width: int, c: dict[str, int]) -> None:
        rows = self._rows()
        if self.view == 0:
            stale = self.data.get("stale") or {}
            extra = ""
            if not self.show_all and (stale.get("error") or stale.get("blocked")):
                extra = f"   ocultos {stale.get('error', 0)} error+{stale.get('blocked', 0)} blk  :all"
            self._add(
                y,
                x,
                clip(
                    f"processing {self.data['counts']['processing']}   pending {self.data['counts']['pending']}   "
                    f"blocked {self.data['counts']['blocked']}   error {self.data['counts']['error']}{extra}",
                    width,
                ),
                c["title"],
            )
        elif self.view == 1:
            n = len(self.data.get("pendencias") or [])
            self._add(
                y,
                x,
                clip(f"pendências {n}  projeto | o que se ganha ao resolver", width),
                c["title"],
            )
        elif self.view == 3:
            n = len(self.data.get("correio") or [])
            self._add(
                y,
                x,
                clip(f"correio {n}  de | assunto | data", width),
                c["title"],
            )
        else:
            self._add(y, x, clip("org + CLI + processo vivo", width), c["title"])
        start = 0
        body_h = max(1, height - 2)
        if self.selected >= start + body_h:
            start = self.selected - body_h + 1
        for i in range(body_h):
            idx = start + i
            if idx >= len(rows):
                break
            row = rows[idx]
            selected = idx == self.selected
            attr = c["sel"] if selected else c["plain"]
            if self.view == 0:
                if not selected:
                    attr = self._status_attr(str(row.get("status")), c)
                text = format_bico_line(row, width)
            elif self.view == 1:
                text = format_pendencia_line(row, width - 2)
                if not selected:
                    attr = c["bad"]
            elif self.view == 3:
                text = format_correio_line(row, width - 2)
                if not selected and row.get("_folder") == "pending":
                    attr = c["warn"]
            else:
                live = "LIVE" if self.data["procs"].get(row.get("agent")) else "—"
                cli = "cli" if bin_ok(str(row.get("agent"))) else "sem-cli"
                if not selected:
                    attr = c["ok"] if live == "LIVE" else c["plain"]
                wallet = ((self.data.get("wallets") or {}).get(row.get("agent")) or {}).get("label") or "—"
                text = (
                    f"{clip(str(row.get('agent')), 10):<10} {clip(str(row.get('title')), 22):<22} "
                    f"{cli:<8} {live:<4}  {wallet}"
                )
            prefix = "▸ " if selected else "  "
            self._add(y + 2 + i, x, clip(prefix + text, width), attr)
        if not rows:
            self._add(y + 2, x, clip("(vazio nesta fonte)", width), c["plain"])

    def _draw_detail(self, y: int, x: int, height: int, width: int, c: dict[str, int]) -> None:
        rows = self._rows()
        if not rows:
            self._add(y, x, "sem seleção", c["muted"])
            return
        row = rows[self.selected]
        lines: list[tuple[str, int]] = []
        if self.view == 0:
            lines = [
                (f"BICO  {row.get('id')}", c["title"]),
                (f"status {row.get('status')}   modo {row.get('modo') or '—'}   timeout {row.get('timeout_s') or '—'}", self._status_attr(str(row.get("status")), c)),
                (f"{row.get('sender')} → {row.get('recipient')}", c["plain"]),
                (f"assunto: {row.get('subject') or '—'}", c["plain"]),
                (f"erro: {row.get('error') or '—'}", c["bad"] if row.get("error") else c["plain"]),
                (f"fonte: {row.get('source')}", c["muted"]),
                ("corpo completo exige snapshot/mailbox (sudo maoadc-snapshot-mailbox)", c["warn"]),
            ]
        elif self.view == 1:
            lines = [
                (f"PENDENCIA  {row.get('id')}", c["title"]),
                (f"projeto  {row.get('project')}  ({row.get('project_status') or '—'})", c["plain"]),
                (f"objetivo  {row.get('objetivo') or '—'}", c["ok"]),
                (f"tecnico  {clip(str(row.get('summary') or ''), width)}", c["plain"]),
                (f"actor {row.get('actor') or '—'}  atualizado {row.get('updatedAt') or '—'}", c["muted"]),
            ]
        elif self.view == 3:
            lines = [
                (f"CORREIO  {row.get('id') or '—'}", c["title"]),
                (f"de {row.get('from')}   para {row.get('to')}   data {row.get('at')}", c["plain"]),
                (f"assunto: {row.get('subject') or '—'}", c["ok"]),
                ("", c["plain"]),
            ]
            content = str(row.get("content") or row.get("message") or "")
            for line in content.splitlines():
                lines.append((line, c["plain"]))
        else:
            live_lines = self.data["procs"].get(row.get("agent")) or []
            wallet = (self.data.get("wallets") or {}).get(row.get("agent")) or {}
            usage = wallet.get("usage_today") or {}
            lines = [
                (f"AGENTE  {row.get('agent')}  {row.get('title')}", c["title"]),
                (str(row.get("domain") or ""), c["plain"]),
                (f"CLI {'ok' if bin_ok(str(row.get('agent'))) else 'ausente'}", c["ok"] if bin_ok(str(row.get('agent'))) else c["bad"]),
                (f"saldo  {wallet.get('label') or '—'}", c["ok"] if wallet.get("ok") else c["plain"]),
            ]

            if wallet.get("ok"):
                lines.append(
                    (
                        f"carteira  total {wallet.get('total')} {wallet.get('currency')}  "
                        f"granted {wallet.get('granted')}  topped {wallet.get('topped_up')}",
                        c["title"],
                    )
                )
            if usage.get("tokens"):
                lines.append(
                    (
                        f"uso hoje  {usage.get('tokens')} tok  "
                        f"{usage.get('currency','USD')} {float(usage.get('cost') or 0):.4f}  "
                        f"{usage.get('requests')} req  (: saldo atualiza)",
                        c["plain"],
                    )
                )
            if live_lines:
                for item in live_lines[:4]:
                    lines.append((item, c["ok"]))
            else:
                lines.append(("sem processo vivo", c["muted"]))
        if self.detail_offset >= len(lines):
            self.detail_offset = max(0, len(lines) - 1)
        visible_lines = lines[self.detail_offset : self.detail_offset + height]
        for i, (text, attr) in enumerate(visible_lines):
            self._add(y + i, x, clip(text, width), attr)


def tui(stdscr: curses.window) -> None:
    app = Cockpit(stdscr)
    app.run()


def write_snapshot_from_collab() -> int:
    """Usado pelo helper root. Lista mailbox e grava metadados sem corpo."""
    SNAPSHOT.parent.mkdir(parents=True, exist_ok=True)
    collab = pathlib.Path("/opt/agent-collab/collab.py")
    if not collab.is_file():
        collab = COLLAB
    proc = subprocess.run(
        ["python3", str(collab), "mailbox", "list"],
        capture_output=True,
        text=True,
        timeout=20,
    )
    if proc.returncode != 0:
        raise SystemExit(proc.stderr or proc.stdout or "mailbox list falhou")
    raw = json.loads(proc.stdout)
    messages = []
    for msg in raw:
        messages.append(
            {
                "id": msg.get("id"),
                "sender": msg.get("sender"),
                "recipient": msg.get("recipient"),
                "subject": msg.get("subject"),
                "status": msg.get("status"),
                "timestamp": msg.get("timestamp"),
                "started_at": msg.get("started_at"),
                "completed_at": msg.get("completed_at"),
                "blocked_at": msg.get("blocked_at"),
                "modo": msg.get("modo"),
                "error": msg.get("error"),
                "timeout_s": msg.get("timeout_s"),
            }
        )
    payload = {
        "updatedAt": now_utc().replace(microsecond=0).isoformat(),
        "source": str(collab),
        "messages": messages,
    }
    SNAPSHOT.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(SNAPSHOT, 0o644)
    print(json.dumps({"ok": True, "path": str(SNAPSHOT), "n": len(messages)}, ensure_ascii=False))
    return 0


def main() -> int:
    locale.setlocale(locale.LC_ALL, "")
    parser = argparse.ArgumentParser(description="MAOADC cockpit (terminal)")
    parser.add_argument("--once", action="store_true", help="dump texto e sai (sem TTY)")
    parser.add_argument("--snapshot-write", action="store_true", help="grava snapshot da mailbox (root)")
    args = parser.parse_args()
    if args.snapshot_write:
        return write_snapshot_from_collab()
    data = collect()
    if args.once or not os.isatty(0) or os.environ.get("TERM") in {None, "", "dumb"}:
        print(format_once(data), end="")
        return 0
    curses.wrapper(tui)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
