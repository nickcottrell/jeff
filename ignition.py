#!/usr/bin/env python3
"""ignition.py -- the card is the key. Plug it, the system ignites; pull it, it bricks.

Fires from the card-watch launchd agent on every /Volumes change (mount/unmount,
which also covers sleep-unmount and wake-remount) and every 600s as a backstop --
the same trigger as reconcile-cards.py, run just before it (see card-watch.sh).

This is the EDGE half: it acts only on the transition, never on every poll. A
plugged card that was already plugged does nothing; a pulled card that was already
pulled does nothing. One substitution -- time-in-state for state -- and the flap
(sleep unmounts, wake remounts) stops mattering (docs/policies/duration-gate.md).

    absent -> present   IGNITE   beep + bring the session up at the pairing screen
    present -> absent   BRICK    everything dark, quietly, ready to ignite again

Dumb by construction: a stored boolean compared to a live mount check. No model,
no intelligence, auditable. All behaviour is dialled in core/jeff/ignition.json;
mode=dry-run logs intended actions and touches nothing.

Manual run: python3 core/jeff/ignition.py
"""
import json
import os
import re
import shlex
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent.parent
CONFIG = REPO / "core" / "jeff" / "ignition.json"
STATE = REPO / "core" / "jeff" / ".ignition-last-present"
LOG = REPO / "logs" / "card-ignition.log"
CUE_NODE_PLIST = REPO / "core" / "services" / "com.maestro.cue-node.plist"
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
VOLUMES = Path("/Volumes")


def _log(msg: str) -> None:
    """One line to the ignition log (and stdout, which card-watch captures too)."""
    line = "%s  %s" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line)
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass  # logging must never be the thing that fails the fire


def _load_config():
    """The dials. A missing or unreadable config means 'do nothing' -- never crash
    the card-watch fire over a typo; reconcile-cards still runs after us."""
    try:
        return json.loads(CONFIG.read_text())
    except (OSError, ValueError) as e:
        _log("config unreadable (%s) -- standing down" % e)
        return None


def _present(cfg) -> bool:
    """Is the ignition card physically here RIGHT NOW? Mounted at /Volumes/<label>
    (case-insensitive), optionally gated on a marker file inside it. We do our own
    check rather than model_host._vault_connected because the ignition card need not
    be a model card (no models/manifest.json) -- identity is the label + the marker."""
    label = str(cfg.get("ignition_card", "")).strip().lower()
    if not label or not VOLUMES.is_dir():
        return False
    marker = str(cfg.get("marker", "")).strip()
    for entry in VOLUMES.iterdir():
        try:
            if entry.name.lower() != label:
                continue
            if marker and not (entry / marker).exists():
                continue
            return True
        except OSError:
            continue
    return False


def _read_state() -> dict:
    """The ignition state machine, persisted. status is one of:
        absent     -- card gone, reset complete, READY to ignite on the next plug
        present    -- card in and the session is lit
        resetting  -- card was pulled; graceful reset / settle in progress. reset_until is
                      the epoch the settle period ends; a plug before then is 'not ready yet'.
    A missing/garbled file reads as a clean 'absent' (never seen the card)."""
    try:
        d = json.loads(STATE.read_text())
        return {"status": d.get("status", "absent"), "reset_until": float(d.get("reset_until", 0))}
    except (OSError, ValueError):
        return {"status": "absent", "reset_until": 0.0}


def _write_state(status: str, reset_until: float = 0.0) -> None:
    try:
        STATE.write_text(json.dumps({"status": status, "reset_until": reset_until}))
    except OSError as e:
        _log("WARN could not persist state (%s)" % e)


def _dry(cfg) -> bool:
    return str(cfg.get("mode", "dry-run")) != "live"


# ---------------------------------------------------------------------------
# Spawn helpers -- every launch is fire-and-forget and never blocks the fire.
# ---------------------------------------------------------------------------

def _cue_src(cfg) -> str:
    """Where the cue node source lives (to run its CLI). Config override wins; else pull
    the WorkingDirectory straight out of the cue-node service plist, so no machine path is
    hardcoded in committed code. Regex not plistlib -- the plist's XML comments trip the
    strict parser, and a flat text match can't choke on them."""
    override = str(cfg.get("cue_src", "")).strip()
    if override:
        return override
    try:
        text = Path(CUE_NODE_PLIST).read_text()
        m = re.search(r"<key>WorkingDirectory</key>\s*<string>([^<]+)</string>", text)
        return m.group(1).strip() if m else ""
    except Exception:  # noqa: BLE001
        return ""


def _spawn(cmd, cwd=None, env=None) -> bool:
    """Fire-and-forget a detached subprocess -- never blocks the card-watch fire."""
    try:
        e = None
        if env:
            e = dict(os.environ)
            e.update(env)
        subprocess.Popen(cmd, cwd=cwd or None, env=e,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
        return True
    except Exception as ex:  # noqa: BLE001
        _log("  WARN spawn failed (%s)" % ex)
        return False


def _osascript(script):
    """Run AppleScript, return (ok, stdout). Blocks until it returns (dialogs wait)."""
    try:
        r = subprocess.run(["osascript", "-e", script], capture_output=True,
                           text=True, timeout=600)
        return r.returncode == 0, (r.stdout or "").strip()
    except Exception as ex:  # noqa: BLE001
        _log("  WARN osascript failed (%s)" % ex)
        return False, ""


def _notify(title, message) -> None:
    """A non-blocking macOS toast (never waits for input -- unlike the confirm dialog)."""
    t = '"' + str(title).replace("\\", "\\\\").replace('"', '\\"') + '"'
    m = '"' + str(message).replace("\\", "\\\\").replace('"', '\\"') + '"'
    _osascript("display notification %s with title %s" % (m, t))


def _confirm(cfg) -> bool:
    """The consent gate: a native macOS dialog -- 'Do you want to start CueVault?'. Only a
    deliberate Start proceeds. This is due process for the ignition (the user PUSH); it also
    makes the start legible and legit. Turn it off in the config for silent auto-start."""
    conf = cfg.get("confirm", {})
    if not conf.get("on", True):
        return True
    prompt = conf.get("prompt", "Do you want to open your \U0001f512 Cue Vault?")
    timeout = int(conf.get("timeout", 120))
    # Quote for AppleScript by hand (keep the emoji literal -- json.dumps would \u-escape it,
    # which osascript renders wrong).
    q = '"' + prompt.replace("\\", "\\\\").replace('"', '\\"') + '"'
    # icon dial: a keyword (note|caution|stop) or a path to a custom brand icon (.icns/.png).
    icon = str(conf.get("icon", "note")).strip()
    if icon in ("note", "caution", "stop"):
        icon_clause = "with icon %s" % icon
    else:
        p = icon if Path(icon).is_absolute() else str(REPO / icon)
        icon_clause = 'with icon file (POSIX file "%s")' % p if Path(p).exists() else "with icon note"
    script = ('display dialog %s with title "Cue Vault" buttons {"Not now", "Start"} '
              'default button "Start" %s giving up after %d'
              % (q, icon_clause, timeout))
    ok, out = _osascript(script)
    return ok and "button returned:Start" in out


def _beep(cfg) -> None:
    b = cfg.get("beep", {})
    if not b.get("on", True):
        return
    snd = REPO / b.get("sound", "lib/sounds/startup.wav")
    if snd.exists():
        _spawn(["afplay", str(snd)])
    else:
        _log("  WARN beep sound missing: %s" % snd)


def _terminal_window(command_str) -> None:
    """Open a NEW Terminal window running a shell command (macOS)."""
    inner = command_str.replace("\\", "\\\\").replace('"', '\\"')
    _osascript('tell application "Terminal"\nactivate\ndo script "%s"\nend tell' % inner)


def _chrome_window(url, w, h) -> None:
    if Path(CHROME).exists():
        _spawn([CHROME, "--app=%s" % url, "--incognito", "--window-size=%d,%d" % (w, h)])
    elif url:
        _spawn(["open", url])


# ---------------------------------------------------------------------------
# IGNITE / BRICK. In dry-run both only narrate; in live they act. BRICK body is
# filled in A3.
# ---------------------------------------------------------------------------

def ignite(cfg) -> None:
    dry = _dry(cfg)
    conf = cfg.get("confirm", {})
    beep = cfg.get("beep", {})
    surf = cfg.get("surfaces", {})
    _log("IGNITE  card present (absent -> present)%s" % (" [dry-run]" if dry else ""))

    # 0. consent -- a native dialog makes the start a deliberate, legit act.
    if conf.get("on", True):
        _log("  confirm: %s" % conf.get("prompt", "Do you want to start CueVault?"))
        if not dry and not _confirm(cfg):
            _log("  declined (or timed out) -- standing down, nothing started")
            return
        if not dry:
            _log("  confirmed -- starting")

    # 1. beep (the 'it worked' cue -- same sound as maestro.sh start)
    if beep.get("on", True):
        _log("  beep  (%s)" % beep.get("sound", "lib/sounds/startup.wav"))
        if not dry:
            _beep(cfg)

    # 2. ensure the cue node is up on :8200 (KeepAlive service; kickstart to be sure)
    _log("  ensure cue node up on :8200")
    if not dry:
        _spawn(["launchctl", "kickstart", "gui/%d/com.maestro.cue-node" % os.getuid()])

    src = _cue_src(cfg)

    # 3. surface #1 -- terminal pairing window (cue go: node up + code + sound + live feedback)
    if surf.get("terminal", {}).get("on", True):
        _log("  terminal pairing window  (cue go)")
        if not dry:
            if src:
                _terminal_window("cd %s && CUE_NODE=default exec python3 -m cue.cli go"
                                 % shlex.quote(src))
            else:
                _log("  WARN cue src not found -- skipping terminal")

    # 4. surface #2 -- CueVault chassis window at the pairing screen
    if surf.get("cuevault", {}).get("on", True):
        _log("  CueVault window (chassis, chromeless)")
        if not dry and src:
            _spawn(["python3", "-c", "from cue import chrome; chrome.open_incognito()"],
                   cwd=src, env={"CUE_NODE": "default"})

    # 5. surface #3 -- Pipeline, narrow, pairing dialog
    p = surf.get("pipeline", {})
    if p.get("on", True):
        win = p.get("window", {})
        w, h = int(win.get("width", 420)), int(win.get("height", 900))
        _log("  Pipeline %dx%d at %s" % (w, h, p.get("url", "")))
        if not dry:
            _chrome_window(p.get("url", ""), w, h)


def brick(cfg) -> None:
    """Card gone. The node self-bricks (its salt keepalive goes dark with the card, so paired
    access is refused automatically). Our job is the GRACEFUL RESET: clear the stale pairing so
    the next plug mints fresh, and close the chromeless chassis window. The settle period is
    managed by main(). reconcile-cards.py releases the ollama RAM right after us."""
    dry = _dry(cfg)
    reset = cfg.get("reset", {})
    src = _cue_src(cfg)
    _log("BRICK  card gone (present -> absent)%s -- going dark, resetting" % (" [dry-run]" if dry else ""))
    _log("  node self-bricks (salt keepalive goes dark with the card)")
    if reset.get("clear_pairing", True):
        _log("  clear the stale pairing lease (fresh pair next time)")
        if not dry and src:
            _spawn(["python3", "-c", "import cue.pairing as p; p.clear()"],
                   cwd=src, env={"CUE_NODE": "default"})
    if reset.get("close_windows", True):
        _log("  close the CueVault chassis window(s)")
        if not dry and src:
            _spawn(["python3", "-c", "import cue.chrome as c; c.close_windows()"],
                   cwd=src, env={"CUE_NODE": "default"})


def _open_pipeline(cfg) -> None:
    """Open ONLY the Pipeline surface window -- the single-window launcher (no pairing
    terminal, no CueVault). Same window shape as the card-in Pipeline surface so the two
    stay identical; this is just surface #5 of ignite(), on its own."""
    p = cfg.get("surfaces", {}).get("pipeline", {})
    win = p.get("window", {})
    w, h = int(win.get("width", 420)), int(win.get("height", 900))
    url = p.get("url", "")
    _log("Pipeline-only window %dx%d at %s" % (w, h, url))
    _chrome_window(url, w, h)


def main() -> None:
    cfg = _load_config()
    if not cfg or not cfg.get("enabled", False):
        return

    dry = _dry(cfg)
    reset = cfg.get("reset", {})
    cooldown = float(reset.get("cooldown_seconds", 6) or 0)
    now = _present(cfg)
    st = _read_state()
    status, reset_until = st["status"], st["reset_until"]

    # ---- card PRESENT ----------------------------------------------------
    if now:
        if status == "present":
            return  # steady, already lit
        if status == "resetting":
            remaining = reset_until - time.time()
            if remaining > 0:
                # the card came back mid-reset -- acknowledge "not ready", settle out the
                # remainder, then come up clean (Nick's ack: "card detected, system not ready").
                _log("card detected but still resetting (%.0fs left) -- not ready yet" % remaining)
                if reset.get("not_ready_notify", True) and not dry:
                    _notify("Cue Vault", reset.get("not_ready_message",
                            "Card detected -- system is resetting, not ready yet."))
                if not dry:
                    time.sleep(min(remaining, cooldown))
            # settle done (or waited out) -> ignite
        ignite(cfg)
        _write_state("present")
        return

    # ---- card ABSENT -----------------------------------------------------
    if status == "present":
        # the sleep-flap hold on the pull edge: a real pull stays gone and bricks; a
        # sleep/wake blip comes back and we stay lit. Live-only -- dry-run never waits.
        hold = float(cfg.get("absent_hold_seconds", 3) or 0)
        if hold > 0 and not dry:
            _log("card absent -- holding %.0fs to ride through a sleep/wake blip" % hold)
            time.sleep(hold)
            if _present(cfg):
                _log("card came back within the hold -- staying lit")
                return
        brick(cfg)
        _write_state("resetting", time.time() + cooldown)
        _log("reset settling for %.0fs, then READY for the next plug" % cooldown)
        return

    if status == "resetting":
        # still out; once the settle elapses, flip to a clean, ready 'absent'
        if time.time() >= reset_until:
            _log("reset complete -- READY (card absent)")
            _write_state("absent")
        return

    # status == absent, card absent -> nothing


if __name__ == "__main__":
    import sys as _sys
    _arg = _sys.argv[1] if len(_sys.argv) > 1 else ""
    if _arg == "ignite":
        # Manual trigger (e.g. maestro.sh "Cue-Vault"): run the SAME bring-up as a card
        # insert -- pairing terminal (cue go) + CueVault + Pipeline -- bypassing the
        # card-present state machine. Force live (a manual launch always acts) and skip
        # the native confirm (picking the menu item IS the consent).
        _cfg = _load_config() or {}
        _cfg["mode"] = "live"
        _cfg.setdefault("confirm", {})["on"] = False
        ignite(_cfg)
    elif _arg == "pipeline":
        # Just the Pipeline window (maestro.sh "Pipeline").
        _cfg = _load_config() or {}
        _cfg["mode"] = "live"
        _open_pipeline(_cfg)
    else:
        main()
