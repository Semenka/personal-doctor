"""Send daily health summaries to the phone: the app's Telegram bot first
(see ``telegram_bot``), then WhatsApp/Telegram via the local OpenClaw gateway.

OpenClaw runs at 127.0.0.1:18789 with a WhatsApp channel already linked to the
user's number. We shell out to `openclaw message send` rather than reimplementing
the WebSocket RPC + auth + media protocol — the CLI handles all of that.

Two public entry points:
- ``send_whatsapp_advice``: 8:00 AM digest with the 1 priority + 1 backup.
- ``send_whatsapp_evening_nudge``: 21:00 reminder if any actions are still open.

Both are best-effort: any subprocess error is caught and logged, not raised.
"""
from __future__ import annotations

import logging
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from .config import SyncConfig

logger = logging.getLogger("personal-doctor.whatsapp")

# Default recipient (user's own WhatsApp, used self-chat mode in OpenClaw)
DEFAULT_TARGET = os.getenv("WHATSAPP_TARGET", "+393491913903")
# Telegram fallback target (chat id or @username); optional
TELEGRAM_TARGET = os.getenv("TELEGRAM_TARGET", "")

# WhatsApp hard limit is 4096 chars; leave headroom for the four dashboard
# sections (biomarkers + protocol + papers + reply hint) the user wants.
_MAX_MESSAGE_CHARS = 3800

# Substrings in CLI errors that mean "the gateway lost its outbound handler"
# and a kickstart is likely to fix it.
_GATEWAY_HEAL_SIGNATURES = (
    "outbound not configured",
    "no active whatsapp web listener",
    "protocol mismatch",
    "gateway closed",
    "gatewaytransporterror",
)

# The gateway self-heal used to be a once-per-process boolean latch. The
# service process lives for weeks, so the first heal consumed it forever:
# on 2026-08-21 21:00 a kickstart fired (and that night didn't help), after
# which the gateway failures of 08-22, 08-26 and 08-27 — 9 failed sends, two
# lost morning digests — never triggered another attempt, even though
# kickstart has a proven record against the 1006 transport error (06-08,
# 06-15). A time throttle keeps the original intent (no kickstart loops
# within one burst of sends) while allowing recovery across days.
_GATEWAY_HEAL_MIN_INTERVAL_S = 30 * 60
_gateway_last_heal_ts: float = 0.0

_OPENCLAW_PATH_CACHE: Optional[str] = None


def _openclaw_runs(candidate: str) -> bool:
    """True if this openclaw actually executes (right Node major/minor, deps present)."""
    try:
        probe = subprocess.run(
            [candidate, "--version"],
            capture_output=True, text=True, timeout=15, check=False,
        )
    except Exception:
        return False
    return probe.returncode == 0


def _resolve_openclaw_bin() -> Optional[str]:
    """Absolute path to an openclaw CLI that RUNS, or None.

    A bare ``which openclaw`` is NOT enough. launchd pins the service to a
    single nvm bin dir (see com.personal-doctor.plist PATH), and when the user
    upgrades node, that pin goes stale: PATH still resolves openclaw to the old
    version's shim, whose ``#!/usr/bin/env node`` then picks the OLD node and
    openclaw refuses to start ("Node.js >=24.15.0 is required (current:
    v24.14.1)"). That killed every WhatsApp send for 12+ days while email kept
    working, so it never looked like an outage.

    So we don't just find a file — we probe each candidate with ``--version``
    and take the first that exits 0. That also self-heals the next time node
    moves, without editing the plist.
    """
    global _OPENCLAW_PATH_CACHE
    if _OPENCLAW_PATH_CACHE and Path(_OPENCLAW_PATH_CACHE).exists():
        return _OPENCLAW_PATH_CACHE

    candidates: list[str] = []
    # 1) Explicit override wins.
    if env := os.getenv("OPENCLAW_BIN"):
        candidates.append(env)
    # 2) The installer's own shim — it hardcodes the node it was installed
    #    against, so it survives a stale PATH.
    candidates.append(str(Path.home() / ".openclaw/bin/openclaw"))
    # 3) Whatever PATH offers (correct in an interactive shell).
    if found := shutil.which("openclaw"):
        candidates.append(found)
    # 4) Every nvm-installed node version, newest first.
    nvm_root = Path.home() / ".nvm/versions/node"
    if nvm_root.is_dir():
        for c in sorted(nvm_root.glob("*/bin/openclaw"), reverse=True):
            candidates.append(str(c))
    # 5) Other known absolute locations.
    candidates += ["/opt/homebrew/bin/openclaw", "/usr/local/bin/openclaw"]

    seen: set[str] = set()
    for c in candidates:
        if not c or c in seen:
            continue
        seen.add(c)
        if Path(c).exists() and _openclaw_runs(c):
            if c != shutil.which("openclaw"):
                logger.info(f"Resolved openclaw to {c} (PATH copy unusable).")
            _OPENCLAW_PATH_CACHE = c
            return c
    return None


def probe_gateway_whatsapp(timeout_s: int = 30) -> tuple[bool, str]:
    """Check the existing gateway without initializing a separate message sender."""
    binary = _resolve_openclaw_bin()
    if not binary:
        return False, "no runnable openclaw CLI found"
    try:
        result = subprocess.run([binary, "health", "--json"], capture_output=True,
                                text=True, timeout=timeout_s, check=False)
        if result.returncode != 0:
            return False, f"gateway health probe exited {result.returncode}"
        health = json.loads(result.stdout)
        channel = (health.get("channels") or {}).get("whatsapp") or {}
        account = (channel.get("accounts") or {}).get("default", channel)
        connected = bool(health.get("ok") and account.get("enabled") and
                         account.get("running") and account.get("connected") and
                         account.get("linked") and account.get("healthState") in {None, "healthy"})
        return connected, "" if connected else "WhatsApp gateway account is not connected and linked"
    except subprocess.TimeoutExpired:
        return False, f"gateway health probe timed out after {timeout_s}s"
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        return False, f"gateway health probe failed: {type(exc).__name__}"


def _openclaw_send_once(
    message: str, target: str, channel: str = "whatsapp", timeout_s: int = 30,
) -> tuple[bool, str]:
    """One raw `openclaw message send`. Returns (ok, stderr_or_empty)."""
    binary = _resolve_openclaw_bin()
    if not binary:
        return False, "no runnable openclaw CLI found (checked PATH, ~/.openclaw, nvm)"
    cmd = [
        binary, "message", "send",
        "--channel", channel,
        "--target", target,
        "--message", message,
    ]
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout_s, check=False,
        )
    except FileNotFoundError:
        return False, "openclaw CLI not found on PATH"
    except subprocess.TimeoutExpired:
        return False, f"timed out after {timeout_s}s"
    except Exception as exc:
        return False, str(exc)
    if result.returncode != 0:
        return False, (result.stderr or result.stdout or "").strip()[:400]
    return True, ""


def _kickstart_gateway() -> None:
    """Bounce the OpenClaw gateway LaunchAgent to re-register the outbound handler."""
    uid = os.getuid()
    try:
        subprocess.run(
            ["launchctl", "kickstart", "-k", f"gui/{uid}/ai.openclaw.gateway"],
            capture_output=True, text=True, timeout=20, check=False,
        )
        # Give it a few seconds to reconnect the WhatsApp channel.
        time.sleep(8)
    except Exception as exc:
        logger.warning(f"gateway kickstart failed: {exc}")


def _run_openclaw_send(
    message: str,
    target: str = DEFAULT_TARGET,
    reply_markup: Optional[Dict[str, Any]] = None,
) -> bool:
    """Deliver a message with retry, gateway self-heal, and channel fallback.

    Order of attempts:
      0. The app's own Telegram bot (``TELEGRAM_BOT_TOKEN``), when configured —
         independent of the OpenClaw gateway, and the only channel that can
         carry ``reply_markup`` (the action checkboxes).
      1. WhatsApp send.
      2. If it failed with a gateway-handler signature, kickstart the gateway
         once (per process) and retry WhatsApp.
      3. If WhatsApp still fails, fall back to Telegram (if TELEGRAM_TARGET set).

    Returns True if any channel accepted the message. Best-effort: never raises.
    """
    global _gateway_last_heal_ts

    if not message.strip():
        return False
    if target == DEFAULT_TARGET:
        from . import telegram_bot

        if telegram_bot.configured():
            if telegram_bot.send_message(message, reply_markup):
                return True
            logger.warning("Telegram bot send failed — trying OpenClaw channels.")
    if len(message) > _MAX_MESSAGE_CHARS:
        message = message[: _MAX_MESSAGE_CHARS - 3] + "..."

    ok, err = _openclaw_send_once(message, target)
    if ok:
        return True
    logger.warning(f"WhatsApp send failed: {err}")

    # Self-heal: if the gateway lost its outbound handler, kickstart + retry —
    # at most once per _GATEWAY_HEAL_MIN_INTERVAL_S across the process.
    heal_due = (time.time() - _gateway_last_heal_ts) >= _GATEWAY_HEAL_MIN_INTERVAL_S
    if (heal_due
            and any(sig in err.lower() for sig in _GATEWAY_HEAL_SIGNATURES)):
        logger.warning("Gateway handler error — kickstarting OpenClaw gateway and retrying.")
        _gateway_last_heal_ts = time.time()
        _kickstart_gateway()
        ok, err = _openclaw_send_once(message, target)
        if ok:
            logger.info("WhatsApp send succeeded after gateway kickstart.")
            return True
        logger.warning(f"WhatsApp send still failing post-kickstart: {err}")

    # Fallback channel: Telegram (shows connected; separate transport).
    if TELEGRAM_TARGET:
        tg_ok, tg_err = _openclaw_send_once(message, TELEGRAM_TARGET, channel="telegram")
        if tg_ok:
            logger.info("Delivered via Telegram fallback.")
            return True
        logger.warning(f"Telegram fallback failed: {tg_err}")

    return False


def daily_email_mode() -> str:
    """``DAILY_EMAIL``: "fallback" (default) mails the daily plan only when no
    chat channel delivered the digest; "always" restores the daily email;
    "never" turns it off entirely."""
    mode = os.getenv("DAILY_EMAIL", "fallback").strip().lower()
    return mode if mode in ("fallback", "always", "never") else "fallback"


def send_via_email_fallback(config: SyncConfig, subject: str, body: str) -> bool:
    """Last-resort delivery: a plain email so a message is never silently dropped.

    Used by callers that want a hard guarantee (e.g. the morning plan). Reuses
    the SMTP path from email_sender.
    """
    if not (config.email_to and config.smtp_host):
        return False
    try:
        from email.mime.text import MIMEText
        import smtplib
        import ssl

        msg = MIMEText(body, "plain", "utf-8")
        msg["Subject"] = subject
        msg["From"] = config.smtp_user or f"health-advisor@{config.smtp_host}"
        msg["To"] = config.email_to
        port = config.smtp_port or 465
        ctx = ssl.create_default_context()
        # smtplib defaults to the global socket timeout, which is None — a
        # stalled connection would block this scheduled job forever and hold
        # an APScheduler worker thread indefinitely.
        timeout_s = 30
        if port == 465:
            with smtplib.SMTP_SSL(
                config.smtp_host, port, context=ctx, timeout=timeout_s
            ) as s:
                if config.smtp_user and config.smtp_password:
                    s.login(config.smtp_user, config.smtp_password)
                s.sendmail(msg["From"], [config.email_to], msg.as_string())
        else:
            with smtplib.SMTP(config.smtp_host, port, timeout=timeout_s) as s:
                s.ehlo()
                if port != 25:
                    s.starttls(context=ctx)
                    s.ehlo()
                if config.smtp_user and config.smtp_password:
                    s.login(config.smtp_user, config.smtp_password)
                s.sendmail(msg["From"], [config.email_to], msg.as_string())
        logger.info("Delivered via email fallback.")
        return True
    except Exception as exc:
        logger.warning(f"Email fallback failed: {exc}")
        return False


def _extract_priority_and_backup(advice_text: str) -> Dict[str, Any]:
    """Parse the advisor markdown to get the priority + backup + micro-wins.

    The system prompt enforces a specific structure:
      ### Priority (do this one thing)
      1. **[Title]** ...
      ### Backup (if priority won't happen)
      2. **[Title]** ...
      ### 3 Micro-wins ...
      - **[...]** — ...

    This function is tolerant: if the structure is partly off, it falls back to
    whatever numbered actions it can find.
    """
    result: Dict[str, Any] = {"priority": None, "backup": None, "micro_wins": []}

    # Pull the first two numbered bold actions as priority + backup
    action_pattern = re.compile(r"^\s*(\d+)\.\s+\*\*(.+?)\*\*", re.MULTILINE)
    found = action_pattern.findall(advice_text or "")
    if found:
        result["priority"] = found[0][1].strip()
    if len(found) >= 2:
        result["backup"] = found[1][1].strip()

    # Pull bullet micro-wins from the "Micro-wins" section if present
    mw_match = re.search(
        r"###\s*3?\s*Micro[- ]?wins.*?(?=\n###|\Z)",
        advice_text or "",
        re.IGNORECASE | re.DOTALL,
    )
    if mw_match:
        section = mw_match.group(0)
        for m in re.finditer(r"^\s*-\s+\*\*(.+?)\*\*", section, re.MULTILINE):
            result["micro_wins"].append(m.group(1).strip())
        # Fallback: plain bullets without bold
        if not result["micro_wins"]:
            for m in re.finditer(r"^\s*-\s+(.+)$", section, re.MULTILINE):
                line = m.group(1).strip()
                if line and not line.lower().startswith("skip"):
                    result["micro_wins"].append(line[:80])
    result["micro_wins"] = result["micro_wins"][:3]
    return result


_GOAL_ICON = {"energy": "⚡", "fertility": "🌱", "both": "⚡🌱"}


def _extract_top_actions(advice_text: str, limit: int = 3) -> List[Dict[str, str]]:
    """The day's numbered actions: number, title, goal, when, first step.

    Current plans carry "| Goal: Energy/Fertility/Both |" on each action's
    header line; older Priority/Backup plans have no goal and get ''.
    """
    out: List[Dict[str, str]] = []
    for m in re.finditer(
        r"^\s*(\d+)\.\s+\*\*([^*\n]+?)\*\*([^\n]*)", advice_text or "", re.MULTILINE
    ):
        number = int(m.group(1))
        goal = re.search(r"Goal:\s*\**\s*(Energy|Fertility|Both)", m.group(3), re.IGNORECASE)
        detail = _action_when_and_step(advice_text, number)
        out.append({
            "number": str(number), "title": m.group(2).strip(),
            "goal": goal.group(1).capitalize() if goal else "",
            "when": detail["when"], "step": detail["step"],
        })
        if len(out) >= limit:
            break
    return out


def _action_when_and_step(advice_text: str, number: int) -> Dict[str, str]:
    """Pull the **When:** time and step a) for numbered action ``number``.

    The phone digest used to show titles only ("Lunch Antioxidant Motility
    Stack"), which forced a trip to the email to learn WHAT to take and WHEN.
    The advisor's enforced structure carries both, so surface them inline.
    """
    out = {"when": "", "step": ""}
    block = re.search(
        rf"^\s*{number}\.\s+\*\*.+?(?=^\s*\d+\.\s+\*\*|^###|\Z)",
        advice_text or "",
        re.MULTILINE | re.DOTALL,
    )
    if not block:
        return out
    text = block.group(0)
    when = re.search(r"\*\*When:\*\*\s*(.+)", text)
    if when:
        out["when"] = when.group(1).strip().rstrip(" \\")
    step = re.search(r"^\s*a\)\s*(.+)", text, re.MULTILINE)
    if step:
        out["step"] = step.group(1).strip().rstrip(" \\")[:140]
    return out


def _yesterday_activity_line(config: SyncConfig, day: str) -> str:
    """One truthful wearable line for the morning digest.

    At 08:00 today's file is an upload-lag stub ("Steps: 12"), which is
    noise. Yesterday's file is finalized by the 07:40 backfill, so that is the
    number that actually informs the morning. Includes sleep only when a
    device measured it (sporadic ring or bridge sleep) — zeros mean absent.
    """
    import json
    from datetime import date, timedelta

    try:
        yday = (date.fromisoformat(day) - timedelta(days=1)).isoformat()
    except ValueError:
        return ""
    fb: Dict[str, Any] = {}
    oura: Dict[str, Any] = {}
    for name, target in ((f"fitbit_{yday}.json", "fb"), (f"daily_{yday}.json", "oura")):
        path = config.data_dir / name
        if path.exists():
            try:
                loaded = json.loads(path.read_text())
                if target == "fb":
                    fb = loaded
                else:
                    oura = loaded
            except Exception:
                pass
    steps = fb.get("steps") or 0
    if steps < 500 and not (oura.get("sleep_hours") or 0):
        return ""
    parts = []
    if steps >= 500:
        parts.append(f"{steps:,} steps")
        if fb.get("active_minutes"):
            parts.append(f"{fb['active_minutes']} active min")
    sleep = fb.get("sleep_hours") or oura.get("sleep_hours") or 0
    if sleep:
        src = "ring" if not fb.get("sleep_hours") and oura.get("sleep_hours") else "watch"
        parts.append(f"sleep {sleep:.1f}h ({src})")
    hrv = fb.get("hrv") or oura.get("hrv") or 0
    if hrv:
        parts.append(f"HRV {hrv:.0f}")
    rhr = fb.get("resting_hr") or oura.get("resting_hr") or 0
    if rhr:
        parts.append(f"RHR {rhr:.0f}")
    return "⌚ Yesterday: " + " · ".join(parts) if parts else ""


def _completion_footer(config: SyncConfig) -> str:
    """Truthful 'how to mark done' line: the tracker Sheet (one tap on the
    phone), with the reply flow mentioned only if it is actually bound."""
    try:
        from .sheets_tracker import get_tracker_sheet_url_cached

        url = get_tracker_sheet_url_cached(config)
    except Exception:
        url = None
    if url:
        return f"✅ Tick actions done (1 tap): {url}"
    return "✅ Mark actions done via the buttons in today's email."


def _short_when(when: str) -> str:
    """'12:30–12:38 PM, Paris time.' → '12:30–12:38 PM'."""
    return re.sub(r",?\s*Paris time", "", when or "", flags=re.IGNORECASE).strip().rstrip(".")


def _overdue_line(config: SyncConfig, day: str) -> str:
    """The overdue check-ups in one line, the fertility test named first."""
    from datetime import date

    from .checkup_schedule import overdue_lab_visits

    overdue = overdue_lab_visits(config, date.fromisoformat(day))
    if not overdue:
        return ""
    # The hormone panel is filed under fertility too; the spermogram is the
    # test the conception goal turns on, so it leads when it is overdue.
    lead = next((v for v in overdue if v.get("key") == "sperm_analysis"), None) or next(
        (v for v in overdue if v.get("category") == "fertility"), None
    )
    if lead is None:  # otherwise the one that slipped most recently
        lead = min(overdue, key=lambda v: v.get("days_overdue", 0))
    name = str(lead.get("name") or lead.get("key") or "check-up").split(" (")[0]
    line = f"🧪 Overdue: {name} ({lead.get('days_overdue', '?')} d)"
    rest = len(overdue) - 1
    if rest:
        line += f" and {rest} other check-up{'s' if rest != 1 else ''}"
    return line + " — book one lab visit"


def _watch_warning(config: SyncConfig, advice: Dict[str, Any]) -> str:
    """One line when a watch has stopped reporting ('' when all are)."""
    summary = advice.get("context_summary") or {}
    if not isinstance(summary, dict):
        return ""
    stale_days = summary.get("fitbit_stale_days") or 0
    silent_days = summary.get("watch_silent_days") or 0
    if stale_days:
        return f"⚠️ Fitbit Air not synced ({stale_days}d) — check Fitbit + Health Connect"
    if not (silent_days or summary.get("watch_devices")):
        return ""
    # Phone steps still arrive, so the old check stays green; a watch itself
    # is silent. Name each silent device and its one-line fix.
    what = summary.get("watch_devices") or f"Watch silent {silent_days}d"
    fixes = []
    if "Fitbit" in what:
        link_url = f"{getattr(config, 'server_url', '') or 'http://localhost:8000'}/auth/google-health"
        fixes.append(
            f"Fitbit: link the cloud from this phone {link_url} "
            "(= google_health_api_auth) or fix Health Connect sync"
        )
    if "Pebble" in what:
        fixes.append("Pebble app → Settings → Health → Sync to Health Connect")
    if silent_days:
        # Every watch is quiet: sleep/HRV really are missing.
        line = f"⚠️ {what} (phone steps only, no sleep/HRV)"
    else:
        # One watch is quiet, another reported — 2026-09-26 said "no
        # sleep/HRV" above a footer showing sleep 8.6h and HRV 20.
        line = f"ℹ️ {what} — the other watch is reporting"
    return line + (" — " + "; ".join(fixes) if fixes else "")


def _key_now_lines(config: SyncConfig, advice: Dict[str, Any], day: str, limit: int = 3) -> List[str]:
    """What needs him today beyond the routine: a silent watch, an anomaly
    with its researched fix, overdue tests. Empty on an unremarkable day."""
    out: List[str] = []
    try:
        warn = _watch_warning(config, advice)
        if warn:
            out.append(warn)
    except Exception as exc:
        logger.warning(f"watch warning line failed: {exc}")
    try:
        from datetime import date as _date

        from .anomaly_research import digest_lines

        out += digest_lines(config, _date.fromisoformat(day))[:2]
    except Exception:
        pass
    try:
        line = _overdue_line(config, day)
        if line:
            out.append(line)
    except Exception as exc:
        logger.warning(f"overdue line failed: {exc}")
    return out[:limit]


def send_whatsapp_advice(
    config: SyncConfig, advice: Dict[str, Any], email_fallback: bool = False
) -> bool:
    """Send the morning 8 AM digest to the phone (Telegram bot, else OpenClaw).

    Returns True if a chat channel took it. Email is the caller's call
    (``daily_email_mode``): the scheduler mails the full plan instead when this
    returns False, so a failed morning never produces two emails.

    Message shape — short, what matters first (2026-11-22: the digest had
    grown to 38 lines, most of them a lab dashboard and paper list that were
    identical every morning, while the one thing that could not wait — an
    overdue spermogram — was not in it at all):
        🩺 Daily Plan — YYYY-MM-DD
        ❗ Key now                       (only when there is something)
        • <anomaly> → <researched corrective action>
        • 🧪 Overdue: <check-up> (N d) and M others — book one lab visit
        Top 3 today
        ⚡ 1. <title> — <when>
        🌱 2. <title> — <when>
        ⚡🌱 3. <title> — <when>
        📊 labs: one snapshot line       (full dashboard the week results arrive)
        ⌚ Yesterday: <steps / active min / sleep / HRV / RHR>
        ✅ Tap an action below when it's done. Steps and reasons: /plan

    If the advice is a stale-wearable short-circuit, send a different short message.
    """
    day = advice.get("date", "today")
    model = advice.get("model", "")
    advice_text = advice.get("advice", "")

    if model == "stale-data-short-circuit":
        message = (
            f"🩺 {day} — Fitbit Air data stale\n\n"
            "No fresh HRV / sleep data for 3+ days. Today's plan is skipped.\n\n"
            "Fix: open Fitbit and Health Connect, then confirm data sharing is active."
        )
        return _run_openclaw_send(message)

    top = _extract_top_actions(advice_text)
    has_goals = any(a["goal"] for a in top)

    lines = [f"🩺 Daily Plan — {day}"]

    # What cannot wait goes above the routine list.
    key = _key_now_lines(config, advice, str(day))
    if key:
        lines.append("❗ Key now")
        lines += [f"• {k}" for k in key]

    # One line per action. Steps and reasons are a tap away (/plan on the
    # bot, or the email), so they no longer ride along every morning.
    # Markdown bold is stripped — the phone shows it as literal asterisks.
    if top:
        lines.append("Top 3 today" if has_goals else "Today")
    for i, action in enumerate(top):
        if has_goals:
            icon = _GOAL_ICON.get(action["goal"].lower(), "🎯")
            label = f"{i + 1}."
        else:  # plans written before the Top 3 format
            icon, label = (("🎯", "Priority:"), ("🔁", "Backup:"), ("➕", "Also:"))[i]
        head = f"{icon} {label} {action['title']}"
        when = _short_when(action["when"])
        if when:
            head += f" — {when}"
        lines.append(head.replace("**", ""))
    if not top:
        lines.append("🎯 Priority: (see email)")

    # Labs: one snapshot line, or the dashboard in the week new results
    # arrive (render_whatsapp_summary decides).
    try:
        from .biomarker_dashboard import render_whatsapp_summary

        bm = render_whatsapp_summary(config, per_group=3)
        if bm:
            lines.append(bm)
    except Exception as exc:
        logger.warning(f"biomarker WhatsApp summary failed: {exc}")

    # Protocol (today's actions). On the app's Telegram bot each action is a
    # checkbox button under the message, so the text list would only repeat it.
    from . import telegram_bot

    actions: List[Dict[str, Any]] = []
    try:
        from .action_tracker import load_actions_with_sheets

        actions = load_actions_with_sheets(config, day)
    except Exception as exc:
        logger.warning(f"loading today's actions failed: {exc}")
    keyboard = telegram_bot.action_keyboard(day, actions) if telegram_bot.configured() else None
    if not keyboard:
        try:
            from .biomarker_dashboard import render_whatsapp_protocol

            proto = render_whatsapp_protocol(actions, day=day)
            if proto:
                lines.append("")
                lines.append(proto)
        except Exception as exc:
            logger.warning(f"protocol WhatsApp block failed: {exc}")

    # Wearable line: yesterday's FINALIZED day, not today's 08:00 stub
    # ("Steps: 12"). The device line appears only when a worn watch missed days.
    try:
        yline = _yesterday_activity_line(config, day)
        if yline:
            lines.append(yline)
        from datetime import date as _ddate

        from .device_dashboard import render_phone_line

        dline = render_phone_line(config, _ddate.fromisoformat(str(day)), only_if_issue=True)
        if dline:
            lines.append(dline)
    except Exception as exc:
        logger.warning(f"wearable WhatsApp line failed: {exc}")

    # Completion footer — must be TRUTHFUL. WhatsApp inbound is bound to the
    # general OpenClaw agent, so "reply 1/2/done" never reached this app (the
    # only /whatsapp/inbound hits ever were a local test on 2026-04-18). Point
    # at the tracker Sheet, which works from the phone with one tap.
    if keyboard:
        lines.append("✅ Tap an action below when it's done. Steps and reasons: /plan")
    else:
        lines.append(_completion_footer(config))

    message = "\n".join(lines)
    ok = _run_openclaw_send(message, reply_markup=keyboard)
    if ok:
        logger.info(f"Sent phone digest for {day}")
    elif email_fallback:
        if send_via_email_fallback(config, f"🩺 Daily Plan — {day}", message):
            logger.info(f"Morning digest delivered via email fallback for {day}")
    return ok


def send_whatsapp_evening_nudge(
    config: SyncConfig, day: str, actions: List[Dict[str, Any]]
) -> bool:
    """21:00 reminder for today's actions that are STILL doable.

    Expired tasks (window passed, e.g. a 13:00 lunch supplement) are no
    longer nudged — asking for them at 21:00 was noise.
    """
    from datetime import datetime as _dt

    from .action_lifecycle import action_state, enrich

    now = _dt.now(tz=config.timezone)
    open_actions = [
        a for a in (enrich(dict(x)) for x in actions)
        if action_state(a, day, now) == "open"
    ]
    if not open_actions:
        return False

    # The day's Top 3 that are still open
    top = open_actions[:3]
    lines = [
        f"🌙 {day} — still open:",
        "",
    ]
    for i, a in enumerate(top, start=1):
        due = f" — by {a['due_end']}" if a.get("due_end") else ""
        lines.append(f"{i}. {a.get('title', '?')}{due}")
    lines.append("")
    from . import telegram_bot

    keyboard = telegram_bot.action_keyboard(day, top) if telegram_bot.configured() else None
    if keyboard:
        lines.append("Want to knock one out tonight? Tap it below when done.")
    else:
        lines.append(
            "Want to knock one out tonight? " + _completion_footer(config)
        )

    message = "\n".join(lines)
    ok = _run_openclaw_send(message, reply_markup=keyboard)
    if ok:
        logger.info(f"Sent evening nudge for {day} ({len(top)} open)")
    return ok
