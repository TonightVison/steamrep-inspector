#!/usr/bin/env python3
"""
SteamCheck Live v1.3.0 - Compact, strictly VAC-safe TF2 & CS2 lobby monitor.

Built with CustomTkinter in an obsidian/slate + indigo theme matching
SteamRep Inspector (rep.pawenjoyer.fans).

VAC-Safety Guarantee:
  ONLY reads Valve's plain-text `console.log` written by `-condebug` (`status`
  and `tf_lobby_debug`), optional pasted text, local JSON banlists, and remote
  HTTPS JSON/API endpoints. Window flashing uses FlashWindowEx ONLY on this
  app's own window handle. NEVER touches game memory, DLLs, or game processes.
"""

from __future__ import annotations

import ctypes
import datetime as _dt
import json
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

try:
    import customtkinter as ctk  # type: ignore[import-not-found]
    import tkinter as tk
    from tkinter import filedialog, messagebox
except ImportError as exc:  # pragma: no cover - headless test environments
    ctk = None  # type: ignore[assignment]
    tk = None  # type: ignore[assignment]
    filedialog = messagebox = None  # type: ignore[assignment]
    _CTK_IMPORT_ERROR = exc
else:
    _CTK_IMPORT_ERROR = None

try:
    import winsound  # type: ignore[import-not-found]
except ImportError:
    winsound = None

try:
    import winreg  # type: ignore[import-not-found]
except ImportError:
    winreg = None

try:
    from winotify import Notification as _WinotifyNotification  # type: ignore[import-not-found]
except ImportError:
    _WinotifyNotification = None


# ---------------------------------------------------------------------------
# Constants & Obsidian / Indigo Palette
# ---------------------------------------------------------------------------

APP_NAME = "SteamCheck Live"
APP_VERSION = "1.3.0"
DEFAULT_WEBSITE_URL = "https://rep.pawenjoyer.fans"
DEFAULT_WORKER_URL = "https://paw-steamrep-worker.remmyremmmyxd.workers.dev"
DEFAULT_VERSION_URL = "https://rep.pawenjoyer.fans/version.json"
STEAMID64_BASE = 76561197960265728

PALETTE = {
    "bg": "#090d16",
    "card": "#111827",
    "row": "#0f172a",
    "row_hover": "#162033",
    "border": "#1f2937",
    "border_strong": "#263248",
    "accent": "#6366f1",
    "accent_hover": "#818cf8",
    "accent_bg": "#1d2148",
    "text": "#f1f5f9",
    "text_sub": "#94a3b8",
    "text_muted": "#64748b",
    "blu": "#3b82f6",
    "blu_hdr": "#101e36",
    "blu_text": "#93c5fd",
    "red": "#ef4444",
    "red_hdr": "#2a1319",
    "red_text": "#fca5a5",
    "clean": "#10b981",
    "clean_bg": "#0c241d",
    "clean_border": "#065f46",
    "banned": "#ef4444",
    "banned_bg": "#2c1219",
    "banned_border": "#991b1b",
    "warn": "#f59e0b",
    "warn_bg": "#2c1e0c",
    "warn_border": "#92400e",
    "info": "#818cf8",
    "info_bg": "#171d3a",
    "info_border": "#3730a3",
}

DEFAULT_CONFIG: Dict[str, Any] = {
    "tf2_log_path": "",
    "cs2_log_path": "",
    "local_bans_path": "local_bans.json",
    "remote_feeds": [],
    "website_url": DEFAULT_WEBSITE_URL,
    "worker_proxy_url": DEFAULT_WORKER_URL,
    "app_version_url": DEFAULT_VERSION_URL,
    "poll_interval_ms": 1500,
    "remote_refresh_minutes": 30,
    "sound_alerts": True,
    "windows_notifications": True,
    "flash_window_alert": True,
    "auto_enrich_unknown": False,
}

SEVERITY_ORDER = {
    "vac banned": 4,
    "vac": 4,
    "cheater": 4,
    "bot": 4,
    "banned": 4,
    "sourcebans": 3,
    "scammer": 3,
    "racist": 3,
    "flagged": 3,
    "suspicious": 2,
    "caution": 2,
    "enriched": 1,
    "clean": 0,
}

# ---------------------------------------------------------------------------
# Data Models
# ---------------------------------------------------------------------------


@dataclass
class BanEntry:
    steamid64: str
    tag: str = "flagged"
    reason: str = ""
    source: str = "Local"
    last_name: str = ""
    proof: List[str] = field(default_factory=list)
    added_at: str = ""

    @property
    def severity(self) -> int:
        key = f"{self.tag} {self.source}".strip().lower()
        for label, score in SEVERITY_ORDER.items():
            if label in key:
                return score
        return 2 if self.tag.strip() else 0


@dataclass
class LobbyPlayer:
    steamid64: str
    name: str
    game: str
    team: str = "UNASSIGNED"
    raw_id: str = ""
    ping: str = ""
    connected: str = ""
    status_tag: str = "CLEAN"
    source_reason: str = ""
    severity: int = 0
    worker_note: str = ""
    last_seen: float = field(default_factory=time.time)

    @property
    def profile_url(self) -> str:
        return f"https://steamcommunity.com/profiles/{self.steamid64}"


@dataclass
class FeedState:
    name: str
    url: str
    enabled: bool = True
    etag: str = ""
    last_modified: str = ""
    last_checked: str = "Never"
    entry_count: int = 0
    status: str = "Idle"


# ---------------------------------------------------------------------------
# Pure Logic: SteamID Conversion, `status` & `tf_lobby_debug` Parsing
# ---------------------------------------------------------------------------

_RE_STEAMID64 = re.compile(r"\b(7656119\d{10})\b")
_RE_STEAM3 = re.compile(r"\[U:1:(\d+)\]", re.IGNORECASE)
_RE_STEAM2 = re.compile(r"\bSTEAM_([0-5]):([01]):(\d+)\b", re.IGNORECASE)

_RE_TF2_STATUS = re.compile(
    r'^\s*#\s*\d+\s+"(?P<name>[^"]*)"\s+'
    r'(?P<sid>\[U:1:\d+\]|STEAM_[0-5]:[01]:\d+|7656119\d{10})'
    r'(?:\s+(?P<connected>\S+))?'
    r'(?:\s+(?P<ping>\d+))?',
    re.IGNORECASE,
)

_RE_TF2_STATUS_USERID = re.compile(
    r'^\s*#\s*\d+\s+\d+\s+"(?P<name>[^"]*)"\s+'
    r'(?P<sid>\[U:1:\d+\]|STEAM_[0-5]:[01]:\d+|7656119\d{10})'
    r'(?:\s+(?P<connected>\S+))?'
    r'(?:\s+(?P<ping>\d+))?',
    re.IGNORECASE,
)

_RE_CS2_QUOTED = re.compile(
    r'^\s*(?:#\s*\d+(?:\s+\d+)?\s+)?"(?P<name>[^"]*)"\s+'
    r'(?P<sid>\[U:1:\d+\]|STEAM_[0-5]:[01]:\d+|7656119\d{10})'
    r'(?:\s+(?P<connected>\S+))?'
    r'(?:\s+(?P<ping>\d+))?',
    re.IGNORECASE,
)

_RE_CS2_SINGLE_QUOTED = re.compile(
    r"^\s*(?:#\s*)?(?:\d+\s+)*'(?P<name>[^']*)'\s+.*?"
    r"(?P<sid>\[U:1:\d+\]|STEAM_[0-5]:[01]:\d+|7656119\d{10})",
    re.IGNORECASE,
)

_RE_CS2_TRAILING_NAME = re.compile(
    r"^\s*(?:#\s*)?\d+\s+(?P<connected>\d+:\d+(?::\d+)?)\s+(?P<ping>\d+)\s+\d+\s+\S+\s+\d+\s+"
    r"(?:\S+\s+)?(?P<sid>\[U:1:\d+\]|STEAM_[0-5]:[01]:\d+|7656119\d{10})\s+"
    r"['\"](?P<name>[^'\"]*)['\"]",
    re.IGNORECASE,
)

_RE_TF_LOBBY_DEBUG = re.compile(
    r"^\s*(?:Member|Pending)\s*\[\d+\]\s+"
    r"(?P<sid>\[U:1:\d+\]|STEAM_[0-5]:[01]:\d+|7656119\d{10})\s+.*?"
    r"\bteam\s*=\s*(?P<team>TF_GC_TEAM_INVADERS|TF_GC_TEAM_DEFENDERS|TF_GC_TEAM_[A-Z_]+|BLU|BLUE|RED|2|3)\b",
    re.IGNORECASE,
)

_RE_HEADER_GAME_CS2 = re.compile(
    r"\b(?:Counter-Strike\s*2|csgo|cs2|de_mirage|de_inferno|de_dust2|de_nuke|de_ancient|de_anubis|de_overpass|de_vertigo)\b",
    re.IGNORECASE,
)
_RE_HEADER_GAME_TF2 = re.compile(
    r"\b(?:Team\s+Fortress|tf2|cp_|pl_|ctf_|koth_|mvm_|plr_|pd_|sd_|tf_lobby_debug)\b",
    re.IGNORECASE,
)


def to_steamid64(raw_id: str) -> Optional[str]:
    if not raw_id:
        return None
    text = raw_id.strip()
    if text.upper() in ("BOT", "STEAM_ID_PENDING", "STEAM_ID_LAN", "UNKNOWN", "0"):
        return None
    m64 = _RE_STEAMID64.fullmatch(text)
    if m64:
        val = int(m64.group(1))
        return str(val) if val > STEAMID64_BASE else None
    m3 = _RE_STEAM3.fullmatch(text)
    if m3:
        account_id = int(m3.group(1))
        return str(STEAMID64_BASE + account_id) if account_id > 0 else None
    m2 = _RE_STEAM2.fullmatch(text)
    if m2:
        y_bit = int(m2.group(2))
        z_num = int(m2.group(3))
        return None if (y_bit == 0 and z_num == 0) else str(STEAMID64_BASE + (z_num * 2) + y_bit)
    return None


def _normalize_team(raw_team: str) -> str:
    t = raw_team.strip().upper()
    if t in ("TF_GC_TEAM_INVADERS", "BLU", "BLUE", "3"):
        return "BLU"
    if t in ("TF_GC_TEAM_DEFENDERS", "RED", "2"):
        return "RED"
    return "UNASSIGNED"


def normalize_status_badge(tag: str, source: str = "", worker_payload: Optional[Dict[str, Any]] = None) -> str:
    if worker_payload and worker_payload.get("vac_bans"):
        try:
            if int(worker_payload["vac_bans"]) > 0:
                return "VAC BANNED"
        except (TypeError, ValueError):
            pass
    combined = f"{tag} {source}".lower()
    if "vac" in combined:
        return "VAC BANNED"
    if "bot" in tag.lower():
        return "BOT"
    if "cheater" in combined or "aimbot" in combined:
        return "CHEATER"
    if "sourcebans" in combined:
        return "SOURCEBANS"
    if "suspicious" in combined or "caution" in combined:
        return "SUSPICIOUS"
    if "ban" in combined or "scam" in combined or "flag" in combined or "racist" in combined:
        return "FLAGGED"
    return "CLEAN"


def _detect_game_hint(text: str, default_game: str = "TF2") -> str:
    if _RE_HEADER_GAME_CS2.search(text):
        return "CS2"
    if _RE_HEADER_GAME_TF2.search(text):
        return "TF2"
    return default_game


def parse_tf_lobby_debug(text: str) -> Dict[str, str]:
    teams: Dict[str, str] = {}
    for raw_line in text.splitlines():
        m = _RE_TF_LOBBY_DEBUG.match(raw_line.strip())
        if not m:
            continue
        sid64 = to_steamid64(m.group("sid"))
        if not sid64:
            continue
        team = _normalize_team(m.group("team"))
        if team != "UNASSIGNED":
            teams[sid64] = team
    return teams


def parse_status_text(text: str, default_game: str = "TF2") -> List[LobbyPlayer]:
    players_by_id: Dict[str, LobbyPlayer] = {}
    team_map = parse_tf_lobby_debug(text)
    current_game = _detect_game_hint(text, default_game)
    now = time.time()

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("hostname:") or line.startswith("map     :") or line.startswith("map:"):
            current_game = _detect_game_hint(line, current_game)
            continue

        name: Optional[str] = None
        raw_sid: Optional[str] = None
        connected = ""
        ping = ""

        m = _RE_TF2_STATUS.match(line)
        if m:
            name, raw_sid = m.group("name"), m.group("sid")
            connected, ping = m.group("connected") or "", m.group("ping") or ""
        else:
            m = _RE_CS2_TRAILING_NAME.match(line)
            if m:
                name, raw_sid = m.group("name"), m.group("sid")
                connected, ping = m.group("connected") or "", m.group("ping") or ""
                current_game = "CS2"
            else:
                m = _RE_TF2_STATUS_USERID.match(line)
                if m:
                    name, raw_sid = m.group("name"), m.group("sid")
                    connected, ping = m.group("connected") or "", m.group("ping") or ""
                else:
                    m = _RE_CS2_QUOTED.match(line)
                    if m:
                        name, raw_sid = m.group("name"), m.group("sid")
                        connected, ping = m.group("connected") or "", m.group("ping") or ""
                    else:
                        m = _RE_CS2_SINGLE_QUOTED.match(line)
                        if m:
                            name, raw_sid = m.group("name"), m.group("sid")

        if not raw_sid and line.startswith("#"):
            if "BOT" in line.upper():
                continue
            sid_match = (
                _RE_STEAM3.search(line)
                or _RE_STEAM2.search(line)
                or _RE_STEAMID64.search(line)
            )
            if sid_match:
                raw_sid = sid_match.group(0)
                q_match = re.search(r'"([^"]*)"', line) or re.search(r"'([^']*)'", line)
                name = q_match.group(1) if q_match else f"Player {raw_sid}"

        if not raw_sid:
            continue
        sid64 = to_steamid64(raw_sid)
        if not sid64:
            continue

        players_by_id[sid64] = LobbyPlayer(
            steamid64=sid64,
            name=(name or "Unknown").strip() or "Unknown",
            game=current_game,
            team=team_map.get(sid64, "UNASSIGNED"),
            raw_id=raw_sid,
            ping=ping,
            connected=connected,
            last_seen=now,
        )

    return list(players_by_id.values())


def parse_version_tuple(version_str: str) -> Tuple[int, ...]:
    parts = re.findall(r"\d+", version_str.strip().lstrip("vV"))
    return tuple(int(p) for p in parts[:4]) if parts else (0,)


def is_newer_version(remote_version: str, current_version: str = APP_VERSION) -> bool:
    r = parse_version_tuple(remote_version)
    c = parse_version_tuple(current_version)
    m = max(len(r), len(c))
    return r + (0,) * (m - len(r)) > c + (0,) * (m - len(c))


def validate_pe_header(file_path: Path) -> bool:
    """Return True if file exists, is non-empty, and starts with Windows PE 'MZ' magic bytes."""
    try:
        if not file_path.is_file() or file_path.stat().st_size < 2:
            return False
        with file_path.open("rb") as fh:
            return fh.read(2) == b"MZ"
    except OSError:
        return False


def build_windows_updater_bat(current_exe: Path, new_exe: Path) -> str:
    """Generate a safe batch script that swaps the running .exe after exit, relaunches, and deletes itself."""
    cur = str(current_exe)
    new = str(new_exe)
    return (
        "@echo off\r\n"
        "setlocal\r\n"
        "timeout /t 2 /nobreak >nul\r\n"
        "set RETRIES=10\r\n"
        ":retry\r\n"
        f'move /Y "{new}" "{cur}" >nul 2>&1\r\n'
        "if errorlevel 1 (\r\n"
        "  set /a RETRIES-=1\r\n"
        "  if %RETRIES% GTR 0 (\r\n"
        "    timeout /t 1 /nobreak >nul\r\n"
        "    goto retry\r\n"
        "  )\r\n"
        "  exit /b 1\r\n"
        ")\r\n"
        f'start "" "{cur}"\r\n'
        'del "%~f0"\r\n'
    )


# ---------------------------------------------------------------------------
# Banlist Loading & Merging
# ---------------------------------------------------------------------------


def parse_banlist_payload(data: Any, source_name: str = "Local") -> Dict[str, BanEntry]:
    entries: Dict[str, BanEntry] = {}

    def _add(
        raw_sid: Any,
        tag: str = "flagged",
        reason: str = "",
        last_name: str = "",
        proof: Optional[Iterable[str]] = None,
        added_at: str = "",
    ) -> None:
        sid64 = to_steamid64(str(raw_sid)) if raw_sid is not None else None
        if not sid64:
            return
        proof_list = [str(p) for p in proof if p] if proof else []
        reason_text = str(reason or "").strip() or (", ".join(proof_list[:2]) if proof_list else "")
        entry = BanEntry(
            steamid64=sid64,
            tag=str(tag or "flagged").strip() or "flagged",
            reason=reason_text,
            source=source_name,
            last_name=str(last_name or "").strip(),
            proof=proof_list,
            added_at=str(added_at or "").strip(),
        )
        existing = entries.get(sid64)
        if existing is None or entry.severity >= existing.severity:
            entries[sid64] = entry

    def _ingest_record(rec: Dict[str, Any], fallback_sid: Optional[str] = None) -> None:
        raw_sid = (
            rec.get("steamid64")
            or rec.get("steamid")
            or rec.get("steamId")
            or rec.get("steam_id")
            or rec.get("id")
            or fallback_sid
        )
        attrs = rec.get("attributes")
        if isinstance(attrs, list) and attrs:
            tag = ", ".join(str(a) for a in attrs if a)
        else:
            tag = rec.get("tag") or rec.get("status") or rec.get("category") or rec.get("label") or "flagged"
        proof = rec.get("proof")
        proof_list = proof if isinstance(proof, list) else ([proof] if isinstance(proof, str) and proof else [])
        reason = rec.get("reason") or rec.get("note") or rec.get("notes") or rec.get("comment") or rec.get("description") or ""
        last_seen = rec.get("last_seen")
        if isinstance(last_seen, dict):
            last_name = str(last_seen.get("player_name") or last_seen.get("name") or "")
            added_at = str(last_seen.get("time") or "")
        else:
            last_name = str(rec.get("name") or rec.get("player_name") or rec.get("alias") or "")
            added_at = str(rec.get("added_at") or rec.get("timestamp") or rec.get("date") or "")
        _add(raw_sid, str(tag), str(reason), last_name, proof_list, added_at)

    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict):
                _ingest_record(item)
            elif isinstance(item, (str, int)):
                _add(item, tag="banned", reason=f"Listed in {source_name}")
        return entries

    if not isinstance(data, dict):
        return entries

    for key in ("players", "bans"):
        if isinstance(data.get(key), list):
            for item in data[key]:
                if isinstance(item, dict):
                    _ingest_record(item)
                elif isinstance(item, (str, int)):
                    _add(item, tag="banned", reason=f"Listed in {source_name}")
            return entries
        if isinstance(data.get(key), dict):
            for k, v in data[key].items():
                if isinstance(v, dict):
                    _ingest_record(v, fallback_sid=k)
                elif isinstance(v, str):
                    _add(k, tag="banned", reason=v)
            return entries

    for k, v in data.items():
        if str(k).startswith("$") or k in ("file_info", "version", "updated_at"):
            continue
        if isinstance(v, dict):
            _ingest_record(v, fallback_sid=k)
        elif isinstance(v, str):
            _add(k, tag="banned", reason=v)
        elif isinstance(v, bool) and v:
            _add(k, tag="banned", reason=f"Listed in {source_name}")

    return entries


def merge_ban_maps(*maps: Dict[str, BanEntry]) -> Dict[str, BanEntry]:
    merged: Dict[str, BanEntry] = {}
    for mp in maps:
        for sid, entry in mp.items():
            prev = merged.get(sid)
            if prev is None or entry.severity > prev.severity:
                merged[sid] = entry
            elif entry.severity == prev.severity and entry.source == "Local Bans":
                merged[sid] = entry
    return merged


# ---------------------------------------------------------------------------
# Steam Auto-Detection & Alerts (Sound, Toast, Own-Window Flash)
# ---------------------------------------------------------------------------


def _parse_libraryfolders_vdf(vdf_path: Path) -> List[Path]:
    roots: List[Path] = []
    try:
        content = vdf_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return roots
    for m in re.finditer(r'"path"\s+"([^"]+)"', content, re.IGNORECASE):
        p = Path(m.group(1).replace("\\\\", "\\"))
        if p.exists():
            roots.append(p)
    return roots


def detect_steam_console_logs() -> Tuple[str, str]:
    candidate_roots: List[Path] = []
    if winreg is not None:
        for root_key, subkey, value_name in (
            (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam", "InstallPath"),
        ):
            try:
                with winreg.OpenKey(root_key, subkey) as key:
                    val, _ = winreg.QueryValueEx(key, value_name)
                    if val:
                        candidate_roots.append(Path(val))
            except OSError:
                continue

    if sys.platform == "win32":
        for p_str in (
            r"C:\Program Files (x86)\Steam",
            r"C:\Program Files\Steam",
            r"D:\SteamLibrary",
            r"D:\Steam",
            r"E:\SteamLibrary",
            r"E:\Steam",
            r"F:\SteamLibrary",
        ):
            candidate_roots.append(Path(p_str))
    else:
        home = Path.home()
        candidate_roots.extend([home / ".local" / "share" / "Steam", home / ".steam" / "steam"])

    expanded: List[Path] = []
    seen: set[str] = set()
    for root in candidate_roots:
        key = str(root).lower()
        if key not in seen and root.exists():
            seen.add(key)
            expanded.append(root)
            vdf = root / "steamapps" / "libraryfolders.vdf"
            if vdf.exists():
                for lib in _parse_libraryfolders_vdf(vdf):
                    lkey = str(lib).lower()
                    if lkey not in seen:
                        seen.add(lkey)
                        expanded.append(lib)

    tf2_log = ""
    cs2_log = ""
    for lib in expanded:
        tf2_c = lib / "steamapps" / "common" / "Team Fortress 2" / "tf" / "console.log"
        cs2_c = lib / "steamapps" / "common" / "Counter-Strike Global Offensive" / "game" / "csgo" / "console.log"
        if not tf2_log and tf2_c.exists():
            tf2_log = str(tf2_c)
        if not cs2_log and cs2_c.exists():
            cs2_log = str(cs2_c)
    return tf2_log, cs2_log


def play_alert_sound() -> None:
    if sys.platform != "win32" or winsound is None:
        return

    def _chime() -> None:
        try:
            winsound.Beep(880, 100)
            winsound.Beep(1175, 130)
        except Exception:
            try:
                winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
            except Exception:
                pass

    threading.Thread(target=_chime, daemon=True).start()


def flash_own_window(root: Any) -> None:
    """Flash ONLY this application's own taskbar button on Windows (100% VAC-safe)."""
    if sys.platform == "win32":
        try:
            hwnd = root.winfo_id()
            user32 = ctypes.windll.user32

            class FLASHWINFO(ctypes.Structure):
                _fields_ = [
                    ("cbSize", ctypes.c_uint),
                    ("hwnd", ctypes.c_void_p),
                    ("dwFlags", ctypes.c_uint),
                    ("uCount", ctypes.c_uint),
                    ("dwTimeout", ctypes.c_uint),
                ]

            parent = user32.GetParent(hwnd) or hwnd
            # FLASHW_ALL (3) | FLASHW_TIMERNOFG (12)
            info = FLASHWINFO(ctypes.sizeof(FLASHWINFO), parent, 3 | 12, 4, 0)
            user32.FlashWindowEx(ctypes.byref(info))
            return
        except Exception:
            pass
    try:
        root.bell()
    except Exception:
        pass


def send_windows_notification(title: str, message: str) -> None:
    if sys.platform != "win32":
        return

    def _emit() -> None:
        if _WinotifyNotification is not None:
            try:
                _WinotifyNotification(app_id=APP_NAME, title=title, msg=message).show()
                return
            except Exception:
                pass
        safe_title = title.replace("'", "''")[:120]
        safe_msg = message.replace("'", "''")[:240]
        ps = (
            "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null;"
            "$t = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent("
            "[Windows.UI.Notifications.ToastTemplateType]::ToastText02);"
            "$nodes = $t.GetElementsByTagName('text');"
            f"$nodes.Item(0).AppendChild($t.CreateTextNode('{safe_title}')) > $null;"
            f"$nodes.Item(1).AppendChild($t.CreateTextNode('{safe_msg}')) > $null;"
            "$toast = [Windows.UI.Notifications.ToastNotification]::new($t);"
            f"[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{APP_NAME}').Show($toast);"
        )
        try:
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            subprocess.Popen(
                ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=flags,
            )
        except Exception:
            pass

    threading.Thread(target=_emit, daemon=True).start()


class ConsoleLogTailer:
    def __init__(self, path: str, game: str) -> None:
        self.path = path
        self.game = game
        self.offset = 0
        self.initialized = False

    def set_path(self, new_path: str) -> None:
        if new_path != self.path:
            self.path = new_path
            self.offset = 0
            self.initialized = False

    def poll_new_text(self) -> str:
        if not self.path:
            return ""
        p = Path(self.path)
        if not p.is_file():
            return ""
        try:
            size = p.stat().st_size
            if not self.initialized:
                self.offset = max(0, size - 65536)
                self.initialized = True
            elif size < self.offset:
                self.offset = 0
            if size == self.offset:
                return ""
            with p.open("rb") as fh:
                fh.seek(self.offset)
                chunk = fh.read()
                self.offset = fh.tell()
            return chunk.decode("utf-8", errors="replace")
        except OSError:
            return ""


def get_app_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def _severity_visuals(severity: int) -> Tuple[str, str, str, str]:
    if severity >= 3:
        return PALETTE["banned_bg"], PALETTE["banned_border"], PALETTE["banned"], "#fecaca"
    if severity == 2:
        return PALETTE["warn_bg"], PALETTE["warn_border"], PALETTE["warn"], "#fde68a"
    if severity == 1:
        return PALETTE["info_bg"], PALETTE["info_border"], PALETTE["info"], "#c7d2fe"
    return PALETTE["row"], PALETTE["border"], PALETTE["clean"], "#a7f3d0"


def _truncate_name(name: str, limit: int = 20) -> str:
    return name if len(name) <= limit else name[: limit - 1] + "…"


# ---------------------------------------------------------------------------
# Compact CustomTkinter Desktop GUI (Single-Line Rows for Full 12v12)
# ---------------------------------------------------------------------------


class SteamCheckLiveApp:
    def __init__(self, root: "ctk.CTk") -> None:
        self.root = root
        self.app_dir = get_app_dir()
        self.config_path = self.app_dir / "steamcheck_config.json"
        self.cache_dir = self.app_dir / "cache"
        self.cache_dir.mkdir(parents=True, exist_ok=True)

        self.config = self._load_config()
        if not self.config.get("tf2_log_path") or not self.config.get("cs2_log_path"):
            det_tf2, det_cs2 = detect_steam_console_logs()
            if not self.config.get("tf2_log_path") and det_tf2:
                self.config["tf2_log_path"] = det_tf2
            if not self.config.get("cs2_log_path") and det_cs2:
                self.config["cs2_log_path"] = det_cs2

        self.local_bans: Dict[str, BanEntry] = {}
        self.remote_bans: Dict[str, Dict[str, BanEntry]] = {}
        self.merged_bans: Dict[str, BanEntry] = {}
        self.feeds: List[FeedState] = []
        self.lobby: Dict[str, LobbyPlayer] = {}
        self.known_teams: Dict[str, str] = {}
        self.worker_cache: Dict[str, Dict[str, Any]] = {}
        self.alerted_ids: set[str] = set()
        self._last_alert_text = ""
        self._last_sound_ts = 0.0
        self._watching = True
        self._selected_sid: Optional[str] = None
        self._card_widgets: Dict[str, Tuple["ctk.CTkFrame", str]] = {}
        self._update_status_text = f"v{APP_VERSION}  |  Up to date"
        self._ui_queue: "queue.Queue[Callable[[], None]]" = queue.Queue()

        self.tf2_tailer = ConsoleLogTailer(self.config.get("tf2_log_path", ""), "TF2")
        self.cs2_tailer = ConsoleLogTailer(self.config.get("cs2_log_path", ""), "CS2")

        self._init_feeds_from_config()
        self._load_local_bans()
        self._rebuild_merged_bans()

        self._build_ui()
        self._refresh_lobby_cards()

        self._log("Started SteamCheck Live v1.3.0 (VAC-safe compact mode).")
        if self.config.get("tf2_log_path"):
            self._log(f"TF2 log: {self.config['tf2_log_path']}")
        if self.config.get("cs2_log_path"):
            self._log(f"CS2 log: {self.config['cs2_log_path']}")

        self.root.after(150, self._drain_ui_queue)
        self.root.after(int(self.config.get("poll_interval_ms", 1500)), self._poll_logs)
        self.root.after(700, self.refresh_all_remote_feeds)
        self.root.after(2000, self._schedule_periodic_feed_refresh)
        if self.config.get("app_version_url"):
            self.root.after(1300, lambda: self.check_app_update(silent_if_current=True))

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    # -- Persistence --

    def _load_config(self) -> Dict[str, Any]:
        cfg = json.loads(json.dumps(DEFAULT_CONFIG))
        if self.config_path.is_file():
            try:
                loaded = json.loads(self.config_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    cfg.update(loaded)
            except Exception:
                pass
        if not cfg.get("worker_proxy_url"):
            cfg["worker_proxy_url"] = DEFAULT_WORKER_URL
        if not cfg.get("website_url"):
            cfg["website_url"] = DEFAULT_WEBSITE_URL
        if not cfg.get("app_version_url"):
            cfg["app_version_url"] = DEFAULT_VERSION_URL
        return cfg

    def _save_config(self) -> None:
        try:
            self.config_path.write_text(json.dumps(self.config, indent=2), encoding="utf-8")
        except OSError as exc:
            self._log(f"Could not save config: {exc}")

    def _get_local_bans_path(self) -> Path:
        raw = self.config.get("local_bans_path", "local_bans.json")
        p = Path(raw)
        return p if p.is_absolute() else self.app_dir / p

    def _init_feeds_from_config(self) -> None:
        self.feeds = []
        for item in self.config.get("remote_feeds", []):
            if not isinstance(item, dict):
                continue
            url = str(item.get("url", "")).strip()
            if not url:
                continue
            fs = FeedState(
                name=str(item.get("name") or url),
                url=url,
                enabled=bool(item.get("enabled", True)),
                etag=str(item.get("etag", "")),
                last_modified=str(item.get("last_modified", "")),
                last_checked=str(item.get("last_checked", "Never")),
            )
            cache_file = self._feed_cache_file(url)
            if cache_file.is_file():
                try:
                    raw = json.loads(cache_file.read_text(encoding="utf-8"))
                    parsed = parse_banlist_payload(raw, source_name=fs.name)
                    self.remote_bans[url] = parsed
                    fs.entry_count = len(parsed)
                    fs.status = "Cached"
                except Exception:
                    pass
            self.feeds.append(fs)

    def _feed_cache_file(self, url: str) -> Path:
        safe = re.sub(r"[^a-zA-Z0-9_-]+", "_", url)[-80:]
        return self.cache_dir / f"feed_{safe}.json"

    def _load_local_bans(self) -> None:
        path = self._get_local_bans_path()
        if not path.is_file():
            self.local_bans = {}
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            self.local_bans = parse_banlist_payload(data, source_name="Local Bans")
        except Exception as exc:
            self.local_bans = {}
            self._log(f"Failed to read local bans ({path.name}): {exc}")

    def _save_local_bans(self) -> None:
        path = self._get_local_bans_path()
        payload: Dict[str, Dict[str, Any]] = {}
        for sid, entry in sorted(self.local_bans.items()):
            payload[sid] = {
                "steamid64": sid,
                "name": entry.last_name,
                "tag": entry.tag,
                "reason": entry.reason,
                "added_at": entry.added_at or _dt.datetime.now().isoformat(timespec="seconds"),
            }
        try:
            path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        except OSError as exc:
            messagebox.showerror(APP_NAME, f"Failed to save local bans:\n{exc}")

    def _rebuild_merged_bans(self) -> None:
        maps: List[Dict[str, BanEntry]] = [self.local_bans]
        for feed in self.feeds:
            if feed.enabled and feed.url in self.remote_bans:
                maps.append(self.remote_bans[feed.url])
        self.merged_bans = merge_ban_maps(*maps)
        if hasattr(self, "pill_db"):
            self._update_header_and_banner()

    # -- UI Build (Ultra-Compact Layout) --

    def _build_ui(self) -> None:
        ctk.set_appearance_mode("dark")
        self.root.title(f"{APP_NAME} v{APP_VERSION}")
        self.root.geometry("1180x760")
        self.root.minsize(960, 600)
        self.root.configure(fg_color=PALETTE["bg"])

        shell = ctk.CTkFrame(self.root, fg_color="transparent")
        shell.pack(fill="both", expand=True, padx=10, pady=8)

        # Compact Header Bar
        header = ctk.CTkFrame(
            shell, fg_color=PALETTE["card"], border_color=PALETTE["border"], border_width=1, corner_radius=9
        )
        header.pack(fill="x", pady=(0, 6))

        h_left = ctk.CTkFrame(header, fg_color="transparent")
        h_left.pack(side="left", padx=10, pady=6)
        ctk.CTkLabel(
            h_left, text=APP_NAME, font=ctk.CTkFont(family="Segoe UI", size=15, weight="bold"), text_color=PALETTE["text"]
        ).pack(side="left")
        ctk.CTkLabel(
            h_left,
            text=f"v{APP_VERSION}",
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"),
            fg_color=PALETTE["accent_bg"],
            text_color=PALETTE["info"],
            corner_radius=999,
            padx=7,
            pady=1,
        ).pack(side="left", padx=(7, 0))
        ctk.CTkLabel(
            h_left,
            text="VAC-SAFE",
            font=ctk.CTkFont(family="Segoe UI", size=9, weight="bold"),
            fg_color=PALETTE["row"],
            text_color=PALETTE["text_sub"],
            corner_radius=999,
            padx=7,
            pady=1,
        ).pack(side="left", padx=(5, 0))

        h_right = ctk.CTkFrame(header, fg_color="transparent")
        h_right.pack(side="right", padx=10, pady=6)

        self.pill_watch = ctk.CTkFrame(
            h_right, fg_color=PALETTE["clean_bg"], border_color=PALETTE["clean_border"], border_width=1, corner_radius=999
        )
        self.pill_watch.pack(side="left", padx=(0, 6))
        self.lbl_watch_dot = ctk.CTkLabel(
            self.pill_watch, text="O", font=ctk.CTkFont(size=7, weight="bold"), text_color=PALETTE["clean"], width=8
        )
        self.lbl_watch_dot.pack(side="left", padx=(8, 2), pady=1)
        self.lbl_watch_text = ctk.CTkLabel(
            self.pill_watch, text="Watching", font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"), text_color="#a7f3d0"
        )
        self.lbl_watch_text.pack(side="left", padx=(0, 8), pady=1)

        self.pill_db = ctk.CTkLabel(
            h_right,
            text="DB: 0 | 0 feeds",
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"),
            fg_color=PALETTE["row"],
            text_color=PALETTE["text_sub"],
            corner_radius=999,
            padx=9,
            pady=2,
        )
        self.pill_db.pack(side="left", padx=(0, 6))

        self.btn_update_pill = ctk.CTkButton(
            h_right,
            text=self._update_status_text,
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"),
            fg_color=PALETTE["row"],
            hover_color=PALETTE["row_hover"],
            border_color=PALETTE["border_strong"],
            border_width=1,
            text_color=PALETTE["text_sub"],
            corner_radius=999,
            height=22,
            command=lambda: self.check_app_update(silent_if_current=False),
        )
        self.btn_update_pill.pack(side="left")

        # Compact Lobby Alert Banner
        self.banner = ctk.CTkFrame(
            shell, fg_color=PALETTE["clean_bg"], border_color=PALETTE["clean_border"], border_width=1, corner_radius=8
        )
        self.banner.pack(fill="x", pady=(0, 6))
        self.lbl_banner_title = ctk.CTkLabel(
            self.banner, text="LOBBY CLEAN", font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"), text_color="#a7f3d0"
        )
        self.lbl_banner_title.pack(side="left", padx=(11, 8), pady=5)
        self.lbl_banner_sub = ctk.CTkLabel(
            self.banner,
            text="No flagged or banned players detected.",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=PALETTE["text"],
        )
        self.lbl_banner_sub.pack(side="left", pady=5)
        self.lbl_banner_counts = ctk.CTkLabel(
            self.banner,
            text="BLU: 0  RED: 0  UN: 0",
            font=ctk.CTkFont(family="Consolas", size=10, weight="bold"),
            text_color=PALETTE["text_sub"],
        )
        self.lbl_banner_counts.pack(side="right", padx=11, pady=5)

        # Nav Bar Row (Segmented tabs + quick live controls right beside it)
        nav_row = ctk.CTkFrame(shell, fg_color="transparent")
        nav_row.pack(fill="x", pady=(0, 6))

        self.seg_nav = ctk.CTkSegmentedButton(
            nav_row,
            values=["Live Lobby", "Banlists & Feeds", "Paths & Settings"],
            command=self._switch_tab,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            fg_color=PALETTE["card"],
            unselected_color=PALETTE["card"],
            unselected_hover_color=PALETTE["row_hover"],
            selected_color=PALETTE["accent"],
            selected_hover_color=PALETTE["accent_hover"],
            text_color=PALETTE["text"],
            corner_radius=7,
            height=28,
        )
        self.seg_nav.pack(side="left")
        self.seg_nav.set("Live Lobby")

        self.var_search = tk.StringVar()
        self.var_search.trace_add("write", lambda *_: self._refresh_lobby_cards())
        ctk.CTkEntry(
            nav_row,
            textvariable=self.var_search,
            placeholder_text="Filter name / ID / tag...",
            fg_color=PALETTE["card"],
            border_color=PALETTE["border_strong"],
            corner_radius=7,
            width=190,
            height=28,
        ).pack(side="right")

        ctk.CTkButton(
            nav_row,
            text="Clear",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            fg_color=PALETTE["card"],
            hover_color=PALETTE["row_hover"],
            border_color=PALETTE["border_strong"],
            border_width=1,
            corner_radius=7,
            width=60,
            height=28,
            command=self._clear_lobby,
        ).pack(side="right", padx=(0, 6))

        ctk.CTkButton(
            nav_row,
            text="Paste status / tf_lobby_debug",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            fg_color=PALETTE["card"],
            hover_color=PALETTE["row_hover"],
            border_color=PALETTE["border_strong"],
            border_width=1,
            corner_radius=7,
            height=28,
            command=self._open_paste_dialog,
        ).pack(side="right", padx=(0, 6))

        self.btn_watch_toggle = ctk.CTkButton(
            nav_row,
            text="Pause",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            fg_color=PALETTE["accent"],
            hover_color=PALETTE["accent_hover"],
            corner_radius=7,
            width=66,
            height=28,
            command=self._toggle_watch,
        )
        self.btn_watch_toggle.pack(side="right", padx=(0, 6))

        # Pages
        self.page_container = ctk.CTkFrame(shell, fg_color="transparent")
        self.page_container.pack(fill="both", expand=True)

        self.page_lobby = ctk.CTkFrame(self.page_container, fg_color="transparent")
        self.page_lists = ctk.CTkFrame(self.page_container, fg_color="transparent")
        self.page_settings = ctk.CTkFrame(self.page_container, fg_color="transparent")

        self._build_context_menu()
        self._build_lobby_page()
        self._build_lists_page()
        self._build_settings_page()
        self._switch_tab("Live Lobby")
        self._update_header_and_banner()

    def _build_context_menu(self) -> None:
        self.ctx_menu = tk.Menu(
            self.root,
            tearoff=0,
            bg=PALETTE["card"],
            fg=PALETTE["text"],
            activebackground=PALETTE["accent"],
            activeforeground="#ffffff",
            relief="flat",
        )
        self.ctx_menu.add_command(label="Inspect on rep.pawenjoyer.fans", command=self._action_open_website)
        self.ctx_menu.add_command(label="Open SteamHistory", command=self._action_open_steamhistory)
        self.ctx_menu.add_command(label="Open Steam Profile", command=self._action_open_steam)
        self.ctx_menu.add_command(label="Open CSRep", command=self._action_open_csrep)
        self.ctx_menu.add_command(label="Copy SteamID64", command=self._action_copy_id)
        self.ctx_menu.add_separator()
        self.ctx_menu.add_command(label="Move to BLU", command=lambda: self._move_selected_team("BLU"))
        self.ctx_menu.add_command(label="Move to RED", command=lambda: self._move_selected_team("RED"))
        self.ctx_menu.add_separator()
        self.ctx_menu.add_command(label="Enrich via Worker", command=self._action_enrich_selected)
        self.ctx_menu.add_command(label="Flag / Add to Local Bans", command=self._action_add_local_ban)

    def _switch_tab(self, name: str) -> None:
        for frame in (self.page_lobby, self.page_lists, self.page_settings):
            frame.pack_forget()
        if name == "Live Lobby":
            self.page_lobby.pack(fill="both", expand=True)
        elif name == "Banlists & Feeds":
            self.page_lists.pack(fill="both", expand=True)
        else:
            self.page_settings.pack(fill="both", expand=True)

    # -- Live Lobby Page (Razor-Sharp Single-Line 12v12 Rows) --

    def _build_lobby_page(self) -> None:
        split = ctk.CTkFrame(self.page_lobby, fg_color="transparent")
        split.pack(fill="both", expand=True)
        split.columnconfigure(0, weight=1, uniform="teams")
        split.columnconfigure(1, weight=1, uniform="teams")
        split.rowconfigure(0, weight=1)

        # BLU Panel
        blu_card = ctk.CTkFrame(
            split, fg_color=PALETTE["card"], border_color=PALETTE["border"], border_width=1, corner_radius=9
        )
        blu_card.grid(row=0, column=0, sticky="nsew", padx=(0, 4))
        blu_hdr = ctk.CTkFrame(blu_card, fg_color=PALETTE["blu_hdr"], corner_radius=7, height=28)
        blu_hdr.pack(fill="x", padx=5, pady=(5, 2))
        blu_hdr.pack_propagate(False)
        ctk.CTkFrame(blu_hdr, fg_color=PALETTE["blu"], width=3, height=16, corner_radius=2).pack(side="left", padx=(6, 6))
        ctk.CTkLabel(
            blu_hdr, text="BLU TEAM", font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"), text_color=PALETTE["blu_text"]
        ).pack(side="left")
        self.lbl_blu_count = ctk.CTkLabel(
            blu_hdr, text="0", font=ctk.CTkFont(family="Consolas", size=10, weight="bold"), text_color=PALETTE["text_sub"]
        )
        self.lbl_blu_count.pack(side="right", padx=10)
        self.scroll_blu = ctk.CTkScrollableFrame(
            blu_card, fg_color="transparent", scrollbar_button_color=PALETTE["border_strong"], scrollbar_button_hover_color=PALETTE["accent"]
        )
        self.scroll_blu.pack(fill="both", expand=True, padx=3, pady=(0, 3))

        # RED Panel
        red_card = ctk.CTkFrame(
            split, fg_color=PALETTE["card"], border_color=PALETTE["border"], border_width=1, corner_radius=9
        )
        red_card.grid(row=0, column=1, sticky="nsew", padx=(4, 0))
        red_hdr = ctk.CTkFrame(red_card, fg_color=PALETTE["red_hdr"], corner_radius=7, height=28)
        red_hdr.pack(fill="x", padx=5, pady=(5, 2))
        red_hdr.pack_propagate(False)
        ctk.CTkFrame(red_hdr, fg_color=PALETTE["red"], width=3, height=16, corner_radius=2).pack(side="left", padx=(6, 6))
        ctk.CTkLabel(
            red_hdr, text="RED TEAM", font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"), text_color=PALETTE["red_text"]
        ).pack(side="left")
        self.lbl_red_count = ctk.CTkLabel(
            red_hdr, text="0", font=ctk.CTkFont(family="Consolas", size=10, weight="bold"), text_color=PALETTE["text_sub"]
        )
        self.lbl_red_count.pack(side="right", padx=10)
        self.scroll_red = ctk.CTkScrollableFrame(
            red_card, fg_color="transparent", scrollbar_button_color=PALETTE["border_strong"], scrollbar_button_hover_color=PALETTE["accent"]
        )
        self.scroll_red.pack(fill="both", expand=True, padx=3, pady=(0, 3))

        # Compact Unassigned strip
        self.unassigned_card = ctk.CTkFrame(
            self.page_lobby, fg_color=PALETTE["card"], border_color=PALETTE["border"], border_width=1, corner_radius=8
        )
        un_hdr = ctk.CTkFrame(self.unassigned_card, fg_color="transparent", height=22)
        un_hdr.pack(fill="x", padx=8, pady=(3, 1))
        un_hdr.pack_propagate(False)
        ctk.CTkLabel(
            un_hdr,
            text='UNASSIGNED  (TF2: bind f8 "status; tf_lobby_debug"  |  or click BLU / RED)',
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"),
            text_color=PALETTE["text_muted"],
        ).pack(side="left")
        self.lbl_un_count = ctk.CTkLabel(
            un_hdr, text="0", font=ctk.CTkFont(family="Consolas", size=10), text_color=PALETTE["text_muted"]
        )
        self.lbl_un_count.pack(side="right")
        self.scroll_unassigned = ctk.CTkScrollableFrame(
            self.unassigned_card, fg_color="transparent", height=62, scrollbar_button_color=PALETTE["border_strong"]
        )
        self.scroll_unassigned.pack(fill="x", padx=3, pady=(0, 3))
        self.unassigned_card.pack(fill="x", pady=(5, 0))

        # Selected Player Inspector Strip (shows full reason/source cleanly!)
        inspector = ctk.CTkFrame(
            self.page_lobby, fg_color=PALETTE["card"], border_color=PALETTE["border_strong"], border_width=1, corner_radius=8
        )
        inspector.pack(fill="x", pady=(5, 0))

        self.lbl_inspector = ctk.CTkLabel(
            inspector,
            text="Select any player row above to view reason/source and inspect actions.",
            font=ctk.CTkFont(family="Consolas", size=10),
            text_color=PALETTE["text_sub"],
            anchor="w",
        )
        self.lbl_inspector.pack(fill="x", padx=10, pady=4)

        # Compact Bottom Action Bar
        action_bar = ctk.CTkFrame(
            self.page_lobby, fg_color=PALETTE["card"], border_color=PALETTE["border"], border_width=1, corner_radius=8
        )
        action_bar.pack(fill="x", pady=(4, 4))

        left_a = ctk.CTkFrame(action_bar, fg_color="transparent")
        left_a.pack(side="left", padx=6, pady=5)
        ctk.CTkButton(
            left_a,
            text="Inspect on rep.pawenjoyer.fans",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            fg_color=PALETTE["accent"],
            hover_color=PALETTE["accent_hover"],
            corner_radius=6,
            height=26,
            command=self._action_open_website,
        ).pack(side="left", padx=(0, 5))
        ctk.CTkButton(
            left_a,
            text="Open SteamHistory",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            fg_color=PALETTE["row"],
            hover_color=PALETTE["row_hover"],
            border_color=PALETTE["border_strong"],
            border_width=1,
            corner_radius=6,
            height=26,
            command=self._action_open_steamhistory,
        ).pack(side="left", padx=(0, 5))
        ctk.CTkButton(
            left_a,
            text="Open Steam",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            fg_color=PALETTE["row"],
            hover_color=PALETTE["row_hover"],
            border_color=PALETTE["border_strong"],
            border_width=1,
            corner_radius=6,
            height=26,
            width=82,
            command=self._action_open_steam,
        ).pack(side="left", padx=(0, 5))
        ctk.CTkButton(
            left_a,
            text="Open CSRep",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            fg_color=PALETTE["row"],
            hover_color=PALETTE["row_hover"],
            border_color=PALETTE["border_strong"],
            border_width=1,
            corner_radius=6,
            height=26,
            width=82,
            command=self._action_open_csrep,
        ).pack(side="left", padx=(0, 5))
        ctk.CTkButton(
            left_a,
            text="Copy ID64",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            fg_color=PALETTE["row"],
            hover_color=PALETTE["row_hover"],
            border_color=PALETTE["border_strong"],
            border_width=1,
            corner_radius=6,
            height=26,
            width=74,
            command=self._action_copy_id,
        ).pack(side="left")

        right_a = ctk.CTkFrame(action_bar, fg_color="transparent")
        right_a.pack(side="right", padx=6, pady=5)
        ctk.CTkButton(
            right_a,
            text="Enrich",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            fg_color=PALETTE["row"],
            hover_color=PALETTE["row_hover"],
            border_color=PALETTE["border_strong"],
            border_width=1,
            corner_radius=6,
            height=26,
            width=60,
            command=self._action_enrich_selected,
        ).pack(side="left", padx=(0, 5))
        ctk.CTkButton(
            right_a,
            text="Flag / Add to Local Bans",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            fg_color="#7f1d1d",
            hover_color="#991b1b",
            border_color=PALETTE["banned"],
            border_width=1,
            corner_radius=6,
            height=26,
            command=self._action_add_local_ban,
        ).pack(side="left")

        # Slim Activity Log
        log_card = ctk.CTkFrame(
            self.page_lobby, fg_color=PALETTE["card"], border_color=PALETTE["border"], border_width=1, corner_radius=8
        )
        log_card.pack(fill="x")
        self.txt_log = ctk.CTkTextbox(
            log_card,
            height=54,
            fg_color=PALETTE["row"],
            text_color=PALETTE["text_sub"],
            font=ctk.CTkFont(family="Consolas", size=10),
            corner_radius=6,
            wrap="word",
            state="disabled",
        )
        self.txt_log.pack(fill="x", padx=4, pady=4)

    def _build_player_row(self, parent: Any, p: LobbyPlayer, compact_unassigned: bool = False) -> None:
        row_bg, border_col, accent_col, badge_fg = _severity_visuals(p.severity)
        is_sel = p.steamid64 == self._selected_sid
        row = ctk.CTkFrame(
            parent,
            fg_color=row_bg,
            border_color=PALETTE["accent"] if is_sel else border_col,
            border_width=2 if is_sel else 1,
            corner_radius=6,
            height=30,
            cursor="hand2",
        )
        row.pack(fill="x", padx=2, pady=1)
        row.pack_propagate(False)
        self._card_widgets[p.steamid64] = (row, border_col)

        bar = ctk.CTkFrame(row, fg_color=accent_col, width=3, height=20, corner_radius=2)
        bar.pack(side="left", padx=(4, 6), pady=4)

        name_lbl = ctk.CTkLabel(
            row,
            text=_truncate_name(p.name, 19),
            width=145,
            anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold" if p.severity >= 2 else "normal"),
            text_color=PALETTE["text"],
        )
        name_lbl.pack(side="left")

        sid_lbl = ctk.CTkLabel(
            row,
            text=p.steamid64,
            anchor="w",
            font=ctk.CTkFont(family="Consolas", size=10),
            text_color=PALETTE["text_muted"],
        )
        sid_lbl.pack(side="left", padx=(4, 4))

        if compact_unassigned:
            ctk.CTkButton(
                row,
                text="RED",
                width=36,
                height=20,
                corner_radius=4,
                fg_color=PALETTE["red_hdr"],
                hover_color=PALETTE["red"],
                text_color=PALETTE["red_text"],
                font=ctk.CTkFont(size=9, weight="bold"),
                command=lambda sid=p.steamid64: self._move_player_team(sid, "RED"),
            ).pack(side="right", padx=(2, 5))
            ctk.CTkButton(
                row,
                text="BLU",
                width=36,
                height=20,
                corner_radius=4,
                fg_color=PALETTE["blu_hdr"],
                hover_color=PALETTE["blu"],
                text_color=PALETTE["blu_text"],
                font=ctk.CTkFont(size=9, weight="bold"),
                command=lambda sid=p.steamid64: self._move_player_team(sid, "BLU"),
            ).pack(side="right", padx=(4, 0))

        badge = ctk.CTkLabel(
            row,
            text=p.status_tag,
            font=ctk.CTkFont(family="Segoe UI", size=9, weight="bold"),
            fg_color=accent_col if p.severity >= 2 else PALETTE["card"],
            text_color="#0b0f17" if p.severity == 2 else ("#ffffff" if p.severity >= 3 else badge_fg),
            corner_radius=999,
            padx=7,
            pady=0,
            height=18,
        )
        badge.pack(side="right", padx=(4, 6))

        def _bind(w: Any) -> None:
            w.bind("<Button-1>", lambda _e, sid=p.steamid64: self._select_player(sid))
            w.bind("<Button-3>", lambda e, sid=p.steamid64: self._show_ctx(e, sid))
            w.bind("<Double-Button-1>", lambda _e, sid=p.steamid64: (self._select_player(sid), self._action_open_website()))

        for widget in (row, bar, name_lbl, sid_lbl, badge):
            _bind(widget)

    def _show_ctx(self, event: Any, steamid64: str) -> None:
        self._select_player(steamid64)
        self.ctx_menu.tk_popup(event.x_root, event.y_root)

    def _select_player(self, steamid64: str) -> None:
        self._selected_sid = steamid64
        for sid, (row, base_border) in self._card_widgets.items():
            row.configure(
                border_color=PALETTE["accent"] if sid == steamid64 else base_border,
                border_width=2 if sid == steamid64 else 1,
            )
        p = self.lobby.get(steamid64)
        if p:
            detail = p.source_reason or "No local/feed ban flags matched."
            self.lbl_inspector.configure(
                text=f"{p.name}  |  {p.steamid64}  |  {p.team}  |  [{p.status_tag}]  |  {detail}",
                text_color="#fecaca" if p.severity >= 3 else ("#fde68a" if p.severity == 2 else PALETTE["text"]),
            )

    def _move_selected_team(self, new_team: str) -> None:
        if self._selected_sid:
            self._move_player_team(self._selected_sid, new_team)

    def _move_player_team(self, steamid64: str, new_team: str) -> None:
        p = self.lobby.get(steamid64)
        if not p:
            return
        p.team = new_team
        if new_team == "UNASSIGNED":
            self.known_teams.pop(steamid64, None)
        else:
            self.known_teams[steamid64] = new_team
        self._refresh_lobby_cards()
        self._log(f"Moved {p.name} to {new_team}.")

    # -- Banlists & Feeds Page --

    def _build_lists_page(self) -> None:
        local_card = ctk.CTkFrame(
            self.page_lists, fg_color=PALETTE["card"], border_color=PALETTE["border"], border_width=1, corner_radius=10
        )
        local_card.pack(fill="x", pady=(0, 8))
        ctk.CTkLabel(
            local_card,
            text="Local Bans (SteamRep Inspector & TF2BD v3 Compatible)",
            font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
            text_color=PALETTE["text"],
        ).pack(anchor="w", padx=12, pady=(10, 2))
        self.lbl_local_info = ctk.CTkLabel(
            local_card, text="", font=ctk.CTkFont(family="Consolas", size=10), text_color=PALETTE["text_sub"]
        )
        self.lbl_local_info.pack(anchor="w", padx=12, pady=(0, 8))

        lbtns = ctk.CTkFrame(local_card, fg_color="transparent")
        lbtns.pack(fill="x", padx=12, pady=(0, 10))
        for text, cmd in (
            ("Import JSON (Merge)", self._import_local_bans),
            ("Reload Local Bans", self._reload_local_bans),
            ("Export Local Bans", self._export_local_bans),
        ):
            ctk.CTkButton(
                lbtns,
                text=text,
                fg_color=PALETTE["row"],
                hover_color=PALETTE["row_hover"],
                border_color=PALETTE["border_strong"],
                border_width=1,
                corner_radius=7,
                height=28,
                command=cmd,
            ).pack(side="left", padx=(0, 6))

        feeds_card = ctk.CTkFrame(
            self.page_lists, fg_color=PALETTE["card"], border_color=PALETTE["border"], border_width=1, corner_radius=10
        )
        feeds_card.pack(fill="both", expand=True)

        f_top = ctk.CTkFrame(feeds_card, fg_color="transparent")
        f_top.pack(fill="x", padx=12, pady=(10, 4))
        ctk.CTkLabel(
            f_top,
            text="Remote Auto-Updating Banlist Feeds",
            font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
            text_color=PALETTE["text"],
        ).pack(side="left")
        ctk.CTkButton(
            f_top, text="Refresh All Now", fg_color=PALETTE["accent"], hover_color=PALETTE["accent_hover"], height=28, command=self.refresh_all_remote_feeds
        ).pack(side="right")
        ctk.CTkButton(
            f_top,
            text="Add Feed",
            fg_color=PALETTE["row"],
            hover_color=PALETTE["row_hover"],
            border_color=PALETTE["border_strong"],
            border_width=1,
            height=28,
            command=self._add_feed_dialog,
        ).pack(side="right", padx=(0, 6))

        self.scroll_feeds = ctk.CTkScrollableFrame(feeds_card, fg_color="transparent")
        self.scroll_feeds.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        self._refresh_feed_cards()

    def _refresh_feed_cards(self) -> None:
        if not hasattr(self, "scroll_feeds"):
            return
        for w in self.scroll_feeds.winfo_children():
            w.destroy()
        if not self.feeds:
            ctk.CTkLabel(
                self.scroll_feeds,
                text="No remote feeds configured yet. Click 'Add Feed' to add a TF2BD v3 or SteamRep JSON URL.",
                text_color=PALETTE["text_muted"],
            ).pack(pady=20)
            return
        for idx, f in enumerate(self.feeds):
            row = ctk.CTkFrame(
                self.scroll_feeds, fg_color=PALETTE["row"], border_color=PALETTE["border"], border_width=1, corner_radius=7
            )
            row.pack(fill="x", padx=3, pady=2)
            info = ctk.CTkFrame(row, fg_color="transparent")
            info.pack(side="left", fill="x", expand=True, padx=10, pady=6)
            ctk.CTkLabel(
                info,
                text=f"{f.name}  ({f.entry_count:,} | {f.status})",
                font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
                text_color=PALETTE["text"] if f.enabled else PALETTE["text_muted"],
            ).pack(anchor="w")
            ctk.CTkLabel(
                info, text=f"{f.url}  |  {f.last_checked}", font=ctk.CTkFont(family="Consolas", size=9), text_color=PALETTE["text_sub"]
            ).pack(anchor="w")
            actions = ctk.CTkFrame(row, fg_color="transparent")
            actions.pack(side="right", padx=8)
            ctk.CTkButton(
                actions,
                text="On" if f.enabled else "Off",
                width=46,
                height=22,
                fg_color=PALETTE["clean_bg"] if f.enabled else PALETTE["card"],
                text_color="#a7f3d0" if f.enabled else PALETTE["text_muted"],
                command=lambda i=idx: self._toggle_feed(i),
            ).pack(side="left", padx=(0, 4))
            ctk.CTkButton(
                actions,
                text="Remove",
                width=58,
                height=22,
                fg_color=PALETTE["banned_bg"],
                hover_color="#7f1d1d",
                text_color=PALETTE["red_text"],
                command=lambda i=idx: self._remove_feed(i),
            ).pack(side="left")

    # -- Paths & Settings Page --

    def _build_settings_page(self) -> None:
        scroll = ctk.CTkScrollableFrame(self.page_settings, fg_color="transparent")
        scroll.pack(fill="both", expand=True)

        self.var_tf2_path = tk.StringVar(value=self.config.get("tf2_log_path", ""))
        self.var_cs2_path = tk.StringVar(value=self.config.get("cs2_log_path", ""))
        self.var_website_url = tk.StringVar(value=self.config.get("website_url", DEFAULT_WEBSITE_URL))
        self.var_worker_url = tk.StringVar(value=self.config.get("worker_proxy_url", DEFAULT_WORKER_URL))
        self.var_version_url = tk.StringVar(value=self.config.get("app_version_url", ""))
        self.var_refresh_mins = tk.StringVar(value=str(self.config.get("remote_refresh_minutes", 30)))
        self.var_sound = tk.BooleanVar(value=bool(self.config.get("sound_alerts", True)))
        self.var_toast = tk.BooleanVar(value=bool(self.config.get("windows_notifications", True)))
        self.var_flash = tk.BooleanVar(value=bool(self.config.get("flash_window_alert", True)))
        self.var_auto_enrich = tk.BooleanVar(value=bool(self.config.get("auto_enrich_unknown", False)))

        p_card = ctk.CTkFrame(
            scroll, fg_color=PALETTE["card"], border_color=PALETTE["border"], border_width=1, corner_radius=10
        )
        p_card.pack(fill="x", pady=(0, 8))
        ctk.CTkLabel(
            p_card, text="Console Log Paths (-condebug)", font=ctk.CTkFont(size=13, weight="bold"), text_color=PALETTE["text"]
        ).pack(anchor="w", padx=12, pady=(10, 6))
        for lbl_txt, var, is_tf2 in (("TF2 console.log", self.var_tf2_path, True), ("CS2 console.log", self.var_cs2_path, False)):
            r = ctk.CTkFrame(p_card, fg_color="transparent")
            r.pack(fill="x", padx=12, pady=3)
            ctk.CTkLabel(r, text=lbl_txt, width=140, anchor="w", text_color=PALETTE["text_sub"]).pack(side="left")
            ctk.CTkEntry(r, textvariable=var, fg_color=PALETTE["row"], border_color=PALETTE["border_strong"]).pack(
                side="left", fill="x", expand=True, padx=(0, 6)
            )
            ctk.CTkButton(r, text="Browse", width=72, height=26, fg_color=PALETTE["row"], command=lambda v=var, t=is_tf2: self._browse_log(v, t)).pack(side="left")
        ctk.CTkButton(p_card, text="Auto-Detect Steam Paths", height=26, fg_color=PALETTE["row"], command=self._auto_detect_paths).pack(
            anchor="w", padx=12, pady=(6, 10)
        )

        n_card = ctk.CTkFrame(
            scroll, fg_color=PALETTE["card"], border_color=PALETTE["border"], border_width=1, corner_radius=10
        )
        n_card.pack(fill="x", pady=(0, 8))
        ctk.CTkLabel(
            n_card, text="Website, Cloudflare Worker & Updates", font=ctk.CTkFont(size=13, weight="bold"), text_color=PALETTE["text"]
        ).pack(anchor="w", padx=12, pady=(10, 6))
        for lbl_txt, var, with_check in (
            ("Website URL", self.var_website_url, False),
            ("Worker Proxy URL", self.var_worker_url, False),
            ("App version.json URL", self.var_version_url, True),
            ("Feed refresh (min)", self.var_refresh_mins, False),
        ):
            r = ctk.CTkFrame(n_card, fg_color="transparent")
            r.pack(fill="x", padx=12, pady=3)
            ctk.CTkLabel(r, text=lbl_txt, width=140, anchor="w", text_color=PALETTE["text_sub"]).pack(side="left")
            ctk.CTkEntry(r, textvariable=var, fg_color=PALETTE["row"], border_color=PALETTE["border_strong"]).pack(
                side="left", fill="x", expand=True, padx=(0, 6 if with_check else 0)
            )
            if with_check:
                ctk.CTkButton(
                    r, text="Check Now", width=80, height=26, fg_color=PALETTE["row"], command=lambda: self.check_app_update(silent_if_current=False)
                ).pack(side="left")
        ctk.CTkFrame(n_card, fg_color="transparent", height=6).pack()

        a_card = ctk.CTkFrame(
            scroll, fg_color=PALETTE["card"], border_color=PALETTE["border"], border_width=1, corner_radius=10
        )
        a_card.pack(fill="x", pady=(0, 8))
        ctk.CTkLabel(
            a_card, text="Cheater-Join Alerts", font=ctk.CTkFont(size=13, weight="bold"), text_color=PALETTE["text"]
        ).pack(anchor="w", padx=12, pady=(10, 6))
        for txt, var in (
            ("Play dual-tone Windows alert chime when a new cheater/flagged player joins", self.var_sound),
            ("Show Windows desktop toast notification on flagged player join", self.var_toast),
            ("Flash SteamCheck Live taskbar button (own window only, VAC-safe)", self.var_flash),
            ("Auto-enrich unknown players via Cloudflare Worker URL", self.var_auto_enrich),
        ):
            ctk.CTkSwitch(
                a_card, text=txt, variable=var, progress_color=PALETTE["accent"], button_color=PALETTE["text"], text_color=PALETTE["text"]
            ).pack(anchor="w", padx=12, pady=4)
        ctk.CTkFrame(a_card, fg_color="transparent", height=6).pack()

        ctk.CTkButton(
            scroll,
            text="Save Settings",
            font=ctk.CTkFont(size=12, weight="bold"),
            fg_color=PALETTE["accent"],
            hover_color=PALETTE["accent_hover"],
            height=30,
            command=self._apply_settings,
        ).pack(anchor="w", pady=(2, 8))

    # -- Logging & Queue --

    def _log(self, msg: str) -> None:
        stamp = _dt.datetime.now().strftime("%H:%M:%S")
        line = f"[{stamp}] {msg}\n"

        def _append() -> None:
            if not hasattr(self, "txt_log"):
                return
            self.txt_log.configure(state="normal")
            self.txt_log.insert("end", line)
            self.txt_log.see("end")
            self.txt_log.configure(state="disabled")

        if threading.current_thread() is threading.main_thread():
            _append()
        else:
            self._ui_queue.put(_append)

    def _drain_ui_queue(self) -> None:
        try:
            while True:
                self._ui_queue.get_nowait()()
        except queue.Empty:
            pass
        self.root.after(150, self._drain_ui_queue)

    def _update_header_and_banner(self) -> None:
        active_feeds = sum(1 for f in self.feeds if f.enabled)
        self.pill_db.configure(text=f"DB: {len(self.merged_bans):,} | {active_feeds} feeds")
        self.btn_update_pill.configure(text=self._update_status_text)

        if self._watching:
            self.pill_watch.configure(fg_color=PALETTE["clean_bg"], border_color=PALETTE["clean_border"])
            self.lbl_watch_dot.configure(text_color=PALETTE["clean"])
            self.lbl_watch_text.configure(text="Watching", text_color="#a7f3d0")
        else:
            self.pill_watch.configure(fg_color=PALETTE["warn_bg"], border_color=PALETTE["warn_border"])
            self.lbl_watch_dot.configure(text_color=PALETTE["warn"])
            self.lbl_watch_text.configure(text="Paused", text_color="#fde68a")

        if hasattr(self, "lbl_local_info"):
            self.lbl_local_info.configure(text=f"File: {self._get_local_bans_path()} ({len(self.local_bans):,} entries)")

        flagged = [p for p in self.lobby.values() if p.severity >= 2]
        severe = [p for p in flagged if p.severity >= 3]
        blu_cnt = sum(1 for p in self.lobby.values() if p.team == "BLU")
        red_cnt = sum(1 for p in self.lobby.values() if p.team == "RED")
        un_cnt = sum(1 for p in self.lobby.values() if p.team == "UNASSIGNED")

        if severe:
            self.banner.configure(fg_color=PALETTE["banned_bg"], border_color=PALETTE["banned"])
            title = f"{len(flagged)} FLAGGED"
            sub = self._last_alert_text or f"Match: {', '.join(p.name for p in flagged[:3])}"
            self.lbl_banner_title.configure(text=title, text_color="#fecaca")
            self.lbl_banner_sub.configure(text=sub)
        elif flagged:
            self.banner.configure(fg_color=PALETTE["warn_bg"], border_color=PALETTE["warn"])
            self.lbl_banner_title.configure(text=f"{len(flagged)} SUSPICIOUS", text_color="#fde68a")
            self.lbl_banner_sub.configure(text=self._last_alert_text or f"Review: {', '.join(p.name for p in flagged[:3])}")
        else:
            self.banner.configure(fg_color=PALETTE["clean_bg"], border_color=PALETTE["clean_border"])
            self.lbl_banner_title.configure(text="LOBBY CLEAN", text_color="#a7f3d0")
            self.lbl_banner_sub.configure(text="No flagged or banned players detected.")

        self.lbl_banner_counts.configure(text=f"BLU: {blu_cnt}  RED: {red_cnt}  UN: {un_cnt}")

    # -- Polling & Ingestion --

    def _toggle_watch(self) -> None:
        self._watching = not self._watching
        self.btn_watch_toggle.configure(text="Pause" if self._watching else "Resume")
        self._update_header_and_banner()
        self._log("Watching resumed." if self._watching else "Watching paused.")

    def _poll_logs(self) -> None:
        if self._watching:
            for tailer in (self.tf2_tailer, self.cs2_tailer):
                chunk = tailer.poll_new_text()
                if chunk:
                    self._process_console_chunk(chunk, default_game=tailer.game, origin=f"{tailer.game} console.log")
        self.root.after(max(400, int(self.config.get("poll_interval_ms", 1500))), self._poll_logs)

    def _process_console_chunk(self, chunk: str, default_game: str, origin: str) -> None:
        team_updates = parse_tf_lobby_debug(chunk)
        if team_updates:
            self.known_teams.update(team_updates)
            changed = 0
            for sid, team in team_updates.items():
                if sid in self.lobby and self.lobby[sid].team != team:
                    self.lobby[sid].team = team
                    changed += 1
            if changed:
                self._refresh_lobby_cards()
                self._log(f"Updated {changed} team assignment(s) from tf_lobby_debug.")

        parsed = parse_status_text(chunk, default_game=default_game)
        if parsed:
            self._ingest_players(parsed, origin=origin)

    def _ingest_players(self, players: Sequence[LobbyPlayer], origin: str) -> None:
        newly_flagged: List[LobbyPlayer] = []
        for p in players:
            if p.team == "UNASSIGNED" and p.steamid64 in self.known_teams:
                p.team = self.known_teams[p.steamid64]
            elif p.team != "UNASSIGNED":
                self.known_teams[p.steamid64] = p.team
            elif p.steamid64 in self.lobby and self.lobby[p.steamid64].team != "UNASSIGNED":
                p.team = self.lobby[p.steamid64].team

            self._apply_ban_match(p)
            self.lobby[p.steamid64] = p
            if p.severity >= 2 and p.steamid64 not in self.alerted_ids:
                self.alerted_ids.add(p.steamid64)
                newly_flagged.append(p)
            elif (
                p.severity == 0
                and self.config.get("auto_enrich_unknown")
                and self.config.get("worker_proxy_url")
                and p.steamid64 not in self.worker_cache
            ):
                self._enrich_player_async(p.steamid64)

        if newly_flagged:
            top = newly_flagged[0]
            team_label = top.team if top.team != "UNASSIGNED" else top.game
            self._last_alert_text = f"ALERT: {top.name} [{top.status_tag}] detected on {team_label}"
            if len(newly_flagged) > 1:
                self._last_alert_text += f" (+{len(newly_flagged) - 1} more)"
            self._log(self._last_alert_text)

            now = time.time()
            if self.config.get("sound_alerts") and (now - self._last_sound_ts >= 3.0):
                self._last_sound_ts = now
                play_alert_sound()
            if self.config.get("flash_window_alert"):
                flash_own_window(self.root)
            if self.config.get("windows_notifications"):
                send_windows_notification(f"{APP_NAME} Alert", self._last_alert_text)

        self._refresh_lobby_cards()
        self._log(f"Parsed {len(players)} player(s) from {origin}.")

    def _apply_ban_match(self, p: LobbyPlayer) -> None:
        entry = self.merged_bans.get(p.steamid64)
        worker_payload = self.worker_cache.get(p.steamid64)
        if entry:
            p.status_tag = normalize_status_badge(entry.tag, entry.source, worker_payload)
            p.source_reason = f"[{entry.source}] {entry.reason or 'Listed'}"
            p.severity = entry.severity
        elif worker_payload and (worker_payload.get("vac_bans") or worker_payload.get("game_bans")):
            p.status_tag = normalize_status_badge("flagged", "Worker", worker_payload)
            p.source_reason = p.worker_note
            p.severity = 4 if worker_payload.get("vac_bans") else 3
        else:
            p.status_tag = "CLEAN"
            p.source_reason = p.worker_note or ""
            p.severity = 1 if p.worker_note else 0

    def _refresh_lobby_cards(self) -> None:
        if not hasattr(self, "scroll_blu"):
            return
        for parent in (self.scroll_blu, self.scroll_red, self.scroll_unassigned):
            for w in parent.winfo_children():
                w.destroy()
        self._card_widgets.clear()

        query = self.var_search.get().strip().lower() if hasattr(self, "var_search") else ""
        rows = sorted(self.lobby.values(), key=lambda p: (-p.severity, p.name.lower()))
        counts = {"BLU": 0, "RED": 0, "UNASSIGNED": 0}

        for p in rows:
            haystack = f"{p.name} {p.steamid64} {p.game} {p.team} {p.status_tag} {p.source_reason}".lower()
            if query and query not in haystack:
                continue
            counts[p.team] = counts.get(p.team, 0) + 1
            if p.team == "BLU":
                self._build_player_row(self.scroll_blu, p)
            elif p.team == "RED":
                self._build_player_row(self.scroll_red, p)
            else:
                self._build_player_row(self.scroll_unassigned, p, compact_unassigned=True)

        self.lbl_blu_count.configure(text=str(counts["BLU"]))
        self.lbl_red_count.configure(text=str(counts["RED"]))
        self.lbl_un_count.configure(text=str(counts["UNASSIGNED"]))
        self._update_header_and_banner()

    def _clear_lobby(self) -> None:
        self.lobby.clear()
        self.known_teams.clear()
        self.alerted_ids.clear()
        self._last_alert_text = ""
        self._selected_sid = None
        self.lbl_inspector.configure(
            text="Select any player row above to view reason/source and inspect actions.", text_color=PALETTE["text_sub"]
        )
        self._refresh_lobby_cards()
        self._log("Cleared lobby.")

    # -- Actions --

    def _selected_player(self) -> Optional[LobbyPlayer]:
        return self.lobby.get(self._selected_sid) if self._selected_sid else None

    def _action_copy_id(self) -> None:
        p = self._selected_player()
        if p:
            self.root.clipboard_clear()
            self.root.clipboard_append(p.steamid64)
            self._log(f"Copied SteamID64: {p.steamid64} ({p.name})")

    def _action_open_website(self) -> None:
        p = self._selected_player()
        if not p:
            return
        base = str(self.config.get("website_url", DEFAULT_WEBSITE_URL)).strip().rstrip("/")
        webbrowser.open(f"{base}/?steamid={urllib.parse.quote(p.steamid64)}")

    def _action_open_steam(self) -> None:
        p = self._selected_player()
        if p:
            webbrowser.open(p.profile_url)

    def _action_open_csrep(self) -> None:
        p = self._selected_player()
        if p:
            webbrowser.open(f"https://csrep.gg/player/{p.steamid64}")

    def _action_open_steamhistory(self) -> None:
        p = self._selected_player()
        if p:
            webbrowser.open(f"https://steamhistory.net/id/{p.steamid64}")

    def _action_enrich_selected(self) -> None:
        p = self._selected_player()
        if not p:
            return
        if not self.config.get("worker_proxy_url"):
            messagebox.showinfo(APP_NAME, "Set a Cloudflare Worker URL in Paths & Settings first.")
            return
        self._enrich_player_async(p.steamid64)

    def _action_add_local_ban(self) -> None:
        p = self._selected_player()
        if not p:
            return
        dlg = ctk.CTkToplevel(self.root)
        dlg.title(f"Flag Player - {p.name}")
        dlg.geometry("410x235")
        dlg.configure(fg_color=PALETTE["bg"])
        dlg.transient(self.root)
        dlg.grab_set()

        card = ctk.CTkFrame(
            dlg, fg_color=PALETTE["card"], border_color=PALETTE["border_strong"], border_width=1, corner_radius=10
        )
        card.pack(fill="both", expand=True, padx=12, pady=12)
        ctk.CTkLabel(
            card, text=f"{p.name} ({p.steamid64})", font=ctk.CTkFont(size=13, weight="bold"), text_color=PALETTE["text"]
        ).pack(anchor="w", padx=12, pady=(10, 8))

        tag_var = tk.StringVar(value="cheater")
        reason_var = tk.StringVar(value="")

        ctk.CTkLabel(card, text="Tag", text_color=PALETTE["text_sub"]).pack(anchor="w", padx=12)
        ctk.CTkOptionMenu(
            card,
            variable=tag_var,
            values=["cheater", "vac banned", "bot", "sourcebans", "flagged", "suspicious"],
            fg_color=PALETTE["row"],
            button_color=PALETTE["accent"],
        ).pack(fill="x", padx=12, pady=(2, 6))

        ctk.CTkLabel(card, text="Reason", text_color=PALETTE["text_sub"]).pack(anchor="w", padx=12)
        ctk.CTkEntry(
            card, textvariable=reason_var, placeholder_text="Reason or proof...", fg_color=PALETTE["row"], border_color=PALETTE["border_strong"]
        ).pack(fill="x", padx=12, pady=(2, 10))

        def _save() -> None:
            self.local_bans[p.steamid64] = BanEntry(
                steamid64=p.steamid64,
                tag=tag_var.get().strip() or "cheater",
                reason=reason_var.get().strip() or "Added manually",
                source="Local Bans",
                last_name=p.name,
                added_at=_dt.datetime.now().isoformat(timespec="seconds"),
            )
            self._save_local_bans()
            self._rebuild_merged_bans()
            self._apply_ban_match(p)
            self._last_alert_text = f"ALERT: {p.name} [{p.status_tag}] flagged on {p.team}"
            self._refresh_lobby_cards()
            self._select_player(p.steamid64)
            self._log(f"Flagged {p.name} as [{p.status_tag}].")
            dlg.destroy()

        btns = ctk.CTkFrame(card, fg_color="transparent")
        btns.pack(fill="x", padx=12, pady=(0, 10))
        ctk.CTkButton(btns, text="Save Ban", fg_color="#7f1d1d", hover_color="#991b1b", height=28, command=_save).pack(side="right")
        ctk.CTkButton(btns, text="Cancel", fg_color=PALETTE["row"], height=28, command=dlg.destroy).pack(side="right", padx=(0, 6))

    def _open_paste_dialog(self) -> None:
        dlg = ctk.CTkToplevel(self.root)
        dlg.title("Paste status / tf_lobby_debug")
        dlg.geometry("680x420")
        dlg.configure(fg_color=PALETTE["bg"])
        dlg.transient(self.root)
        dlg.grab_set()

        card = ctk.CTkFrame(
            dlg, fg_color=PALETTE["card"], border_color=PALETTE["border_strong"], border_width=1, corner_radius=10
        )
        card.pack(fill="both", expand=True, padx=12, pady=12)
        txt = ctk.CTkTextbox(card, fg_color=PALETTE["row"], text_color=PALETTE["text"], font=ctk.CTkFont(family="Consolas", size=11))
        txt.pack(fill="both", expand=True, padx=12, pady=(12, 8))
        try:
            clip = self.root.clipboard_get()
            if clip:
                txt.insert("1.0", clip)
        except Exception:
            pass

        btns = ctk.CTkFrame(card, fg_color="transparent")
        btns.pack(fill="x", padx=12, pady=(0, 10))
        game_var = tk.StringVar(value="TF2")
        ctk.CTkSegmentedButton(btns, values=["TF2", "CS2"], variable=game_var, selected_color=PALETTE["accent"]).pack(side="left")

        def _parse() -> None:
            raw = txt.get("1.0", "end")
            if raw.strip():
                self._process_console_chunk(raw, default_game=game_var.get(), origin="pasted console text")
            dlg.destroy()

        ctk.CTkButton(btns, text="Parse & Match", fg_color=PALETTE["accent"], height=28, command=_parse).pack(side="right")
        ctk.CTkButton(btns, text="Cancel", fg_color=PALETTE["row"], height=28, command=dlg.destroy).pack(side="right", padx=(0, 6))

    # -- Local Bans & Remote Feeds --

    def _import_local_bans(self) -> None:
        fp = filedialog.askopenfilename(title="Import Local Bans JSON", filetypes=[("JSON files", "*.json"), ("All files", "*.*")])
        if not fp:
            return
        try:
            data = json.loads(Path(fp).read_text(encoding="utf-8"))
            parsed = parse_banlist_payload(data, source_name="Local Bans")
        except Exception as exc:
            messagebox.showerror(APP_NAME, f"Could not parse JSON file:\n{exc}")
            return
        self.local_bans = merge_ban_maps(self.local_bans, parsed)
        self._save_local_bans()
        self._rebuild_merged_bans()
        for p in self.lobby.values():
            self._apply_ban_match(p)
        self._refresh_lobby_cards()
        self._log(f"Imported {len(parsed):,} entries (local total: {len(self.local_bans):,}).")

    def _reload_local_bans(self) -> None:
        self._load_local_bans()
        self._rebuild_merged_bans()
        for p in self.lobby.values():
            self._apply_ban_match(p)
        self._refresh_lobby_cards()
        self._log(f"Reloaded Local Bans ({len(self.local_bans):,}).")

    def _export_local_bans(self) -> None:
        fp = filedialog.asksaveasfilename(
            title="Export Local Bans JSON", defaultextension=".json", filetypes=[("JSON files", "*.json")], initialfile="local_bans_export.json"
        )
        if not fp:
            return
        src = self._get_local_bans_path()
        if not src.is_file():
            self._save_local_bans()
        try:
            shutil.copyfile(src, fp)
            self._log(f"Exported Local Bans to {fp}.")
        except OSError as exc:
            messagebox.showerror(APP_NAME, f"Export failed:\n{exc}")

    def _persist_feeds_to_config(self) -> None:
        self.config["remote_feeds"] = [
            {"name": f.name, "url": f.url, "enabled": f.enabled, "etag": f.etag, "last_modified": f.last_modified, "last_checked": f.last_checked}
            for f in self.feeds
        ]
        self._save_config()

    def _add_feed_dialog(self) -> None:
        name = ctk.CTkInputDialog(text="Feed display name:", title="Add Banlist Feed").get_input()
        if not name:
            return
        url = ctk.CTkInputDialog(text="Raw HTTPS JSON URL (TF2BD v3 or SteamRep format):", title="Add Banlist Feed").get_input()
        if not url or not url.strip().startswith(("http://", "https://")):
            return
        feed = FeedState(name=name.strip(), url=url.strip(), enabled=True)
        self.feeds.append(feed)
        self._persist_feeds_to_config()
        self._refresh_feed_cards()
        self._fetch_feed_async(feed)

    def _toggle_feed(self, idx: int) -> None:
        self.feeds[idx].enabled = not self.feeds[idx].enabled
        self._persist_feeds_to_config()
        self._rebuild_merged_bans()
        for p in self.lobby.values():
            self._apply_ban_match(p)
        self._refresh_lobby_cards()
        self._refresh_feed_cards()

    def _remove_feed(self, idx: int) -> None:
        removed = self.feeds.pop(idx)
        self.remote_bans.pop(removed.url, None)
        self._persist_feeds_to_config()
        self._rebuild_merged_bans()
        self._refresh_feed_cards()
        self._log(f"Removed feed: {removed.name}")

    def _schedule_periodic_feed_refresh(self) -> None:
        mins = max(5, int(self.config.get("remote_refresh_minutes", 30)))
        self.root.after(mins * 60 * 1000, self._periodic_feed_tick)

    def _periodic_feed_tick(self) -> None:
        self.refresh_all_remote_feeds()
        self._schedule_periodic_feed_refresh()

    def refresh_all_remote_feeds(self) -> None:
        for feed in self.feeds:
            if feed.enabled:
                self._fetch_feed_async(feed)

    def _fetch_feed_async(self, feed: FeedState) -> None:
        feed.status = "Updating..."
        self._refresh_feed_cards()

        def _worker() -> None:
            headers = {"User-Agent": f"{APP_NAME}/{APP_VERSION}"}
            if feed.etag:
                headers["If-None-Match"] = feed.etag
            if feed.last_modified:
                headers["If-Modified-Since"] = feed.last_modified
            req = urllib.request.Request(feed.url, headers=headers)
            stamp = _dt.datetime.now().strftime("%Y-%m-%d %H:%M")
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    body = resp.read().decode("utf-8", errors="replace")
                    data = json.loads(body)
                    parsed = parse_banlist_payload(data, source_name=feed.name)
                    new_etag, new_lm = resp.headers.get("ETag", ""), resp.headers.get("Last-Modified", "")
                    self._feed_cache_file(feed.url).write_text(body, encoding="utf-8")

                    def _ok() -> None:
                        feed.etag, feed.last_modified = new_etag or feed.etag, new_lm or feed.last_modified
                        feed.last_checked, feed.entry_count, feed.status = stamp, len(parsed), "Updated"
                        self.remote_bans[feed.url] = parsed
                        self._persist_feeds_to_config()
                        self._rebuild_merged_bans()
                        for p in self.lobby.values():
                            self._apply_ban_match(p)
                        self._refresh_lobby_cards()
                        self._refresh_feed_cards()
                        self._log(f"Updated feed '{feed.name}' ({len(parsed):,}).")

                    self._ui_queue.put(_ok)
            except urllib.error.HTTPError as exc:
                if exc.code == 304:
                    def _304() -> None:
                        feed.last_checked, feed.status = stamp, "Up to date (304)"
                        self._persist_feeds_to_config()
                        self._refresh_feed_cards()

                    self._ui_queue.put(_304)
                else:
                    msg = f"HTTP {exc.code}"
                    def _err() -> None:
                        feed.last_checked, feed.status = stamp, msg
                        self._refresh_feed_cards()
                        self._log(f"Feed '{feed.name}' failed: {msg}")

                    self._ui_queue.put(_err)
            except Exception as exc:
                err = str(exc)[:40]
                def _exc() -> None:
                    feed.last_checked, feed.status = stamp, "Error"
                    self._refresh_feed_cards()
                    self._log(f"Feed '{feed.name}' error: {err}")

                self._ui_queue.put(_exc)

        threading.Thread(target=_worker, daemon=True).start()

    # -- Worker Enrichment & App Auto-Update --

    def _enrich_player_async(self, steamid64: str) -> None:
        base_url = str(self.config.get("worker_proxy_url", "")).strip()
        if not base_url:
            return
        sep = "&" if "?" in base_url else "?"
        url = f"{base_url}{sep}steamid={urllib.parse.quote(steamid64)}"

        def _worker() -> None:
            req = urllib.request.Request(url, headers={"User-Agent": f"{APP_NAME}/{APP_VERSION}"})
            try:
                with urllib.request.urlopen(req, timeout=10) as resp:
                    payload = json.loads(resp.read().decode("utf-8", errors="replace"))
                if not isinstance(payload, dict):
                    return
                parts: List[str] = []
                if payload.get("vac_bans"):
                    parts.append(f"VAC:{payload['vac_bans']}")
                if payload.get("game_bans"):
                    parts.append(f"GB:{payload['game_bans']}")
                if payload.get("steamhistory"):
                    parts.append(f"SH:{payload['steamhistory']}")
                if payload.get("leetify"):
                    parts.append(f"Leetify:{payload['leetify']}")
                if payload.get("faceit"):
                    parts.append(f"FACEIT:{payload['faceit']}")
                if payload.get("note"):
                    parts.append(str(payload["note"]))
                summary = " | ".join(parts) or "No flags returned"

                def _apply() -> None:
                    self.worker_cache[steamid64] = payload
                    p = self.lobby.get(steamid64)
                    if p:
                        p.worker_note = f"[Worker] {summary}"
                        self._apply_ban_match(p)
                        self._refresh_lobby_cards()
                        if self._selected_sid == steamid64:
                            self._select_player(steamid64)
                    self._log(f"Enriched {steamid64}: {summary}")

                self._ui_queue.put(_apply)
            except Exception as exc:
                self._log(f"Worker enrichment failed for {steamid64}: {exc}")

        threading.Thread(target=_worker, daemon=True).start()

    def check_app_update(self, silent_if_current: bool = True) -> None:
        url = str(self.config.get("app_version_url", DEFAULT_VERSION_URL)).strip()
        if not url:
            if not silent_if_current:
                messagebox.showinfo(APP_NAME, "Set an App version.json URL in Paths & Settings first.")
            return

        def _worker() -> None:
            req = urllib.request.Request(url, headers={"User-Agent": f"{APP_NAME}/{APP_VERSION}"})
            try:
                with urllib.request.urlopen(req, timeout=10) as resp:
                    data = json.loads(resp.read().decode("utf-8", errors="replace"))
                remote_ver = str(data.get("version", "")).strip()
                exe_url = str(data.get("exe_url") or data.get("download_url") or "").strip()
                notes = str(data.get("notes", "")).strip()

                def _notify() -> None:
                    if remote_ver and is_newer_version(remote_ver, APP_VERSION):
                        self._update_status_text = f"Update: v{remote_ver}"
                        self._update_header_and_banner()
                        self._show_update_modal(remote_ver, exe_url, notes)
                    else:
                        self._update_status_text = f"v{APP_VERSION}  |  Up to date"
                        self._update_header_and_banner()
                        if not silent_if_current:
                            messagebox.showinfo(APP_NAME, f"You are up to date (v{APP_VERSION}).")

                self._ui_queue.put(_notify)
            except Exception as exc:
                if not silent_if_current:
                    self._ui_queue.put(lambda: messagebox.showwarning(APP_NAME, f"Update check failed:\n{exc}"))

        threading.Thread(target=_worker, daemon=True).start()

    def _show_update_modal(self, remote_ver: str, exe_url: str, notes: str) -> None:
        is_frozen = bool(getattr(sys, "frozen", False))
        dlg = ctk.CTkToplevel(self.root)
        dlg.title(f"{APP_NAME} Update Available")
        dlg.geometry("460x260")
        dlg.configure(fg_color=PALETTE["bg"])
        dlg.transient(self.root)
        dlg.grab_set()

        card = ctk.CTkFrame(
            dlg, fg_color=PALETTE["card"], border_color=PALETTE["accent"], border_width=1, corner_radius=10
        )
        card.pack(fill="both", expand=True, padx=12, pady=12)

        ctk.CTkLabel(
            card,
            text=f"Update Available: v{APP_VERSION}  ->  v{remote_ver}",
            font=ctk.CTkFont(family="Segoe UI", size=14, weight="bold"),
            text_color=PALETTE["text"],
        ).pack(anchor="w", padx=14, pady=(12, 4))

        ctk.CTkLabel(
            card,
            text=notes or "Bug fixes and improvements.",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=PALETTE["text_sub"],
            wraplength=410,
            justify="left",
        ).pack(anchor="w", padx=14, pady=(0, 10))

        mode_hint = (
            "Will safely download SteamCheckLive.exe, verify PE header, replace, and relaunch."
            if is_frozen
            else "Running from source (.py): clicking Update Now opens the release download in your browser."
        )
        lbl_status = ctk.CTkLabel(
            card,
            text=mode_hint,
            font=ctk.CTkFont(family="Segoe UI", size=10),
            text_color=PALETTE["text_muted"],
            wraplength=410,
            justify="left",
        )
        lbl_status.pack(anchor="w", padx=14, pady=(0, 6))

        progress = ctk.CTkProgressBar(card, progress_color=PALETTE["accent"], fg_color=PALETTE["row"])
        progress.set(0)
        progress.pack(fill="x", padx=14, pady=(0, 12))

        btns = ctk.CTkFrame(card, fg_color="transparent")
        btns.pack(fill="x", padx=14, pady=(0, 12))

        btn_update = ctk.CTkButton(
            btns,
            text="Update Now",
            fg_color=PALETTE["accent"],
            hover_color=PALETTE["accent_hover"],
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            height=28,
        )
        btn_update.pack(side="right")

        ctk.CTkButton(
            btns,
            text="Later",
            fg_color=PALETTE["row"],
            hover_color=PALETTE["row_hover"],
            height=28,
            command=dlg.destroy,
        ).pack(side="right", padx=(0, 8))

        def _start_update() -> None:
            if not exe_url or not exe_url.lower().startswith("https://"):
                messagebox.showwarning(APP_NAME, "No valid HTTPS download URL was provided in version.json.", parent=dlg)
                return
            if not is_frozen:
                webbrowser.open(exe_url)
                dlg.destroy()
                return

            btn_update.configure(state="disabled", text="Downloading...")
            lbl_status.configure(text="Downloading new executable over HTTPS...")

            def _dl_worker() -> None:
                current_exe = Path(sys.executable).resolve()
                tmp_exe = current_exe.parent / "SteamCheckLive_new.exe"
                bat_path = current_exe.parent / "_update_steamcheck.bat"
                try:
                    req = urllib.request.Request(exe_url, headers={"User-Agent": f"{APP_NAME}/{APP_VERSION}"})
                    with urllib.request.urlopen(req, timeout=45) as resp:
                        total = int(resp.headers.get("Content-Length") or 0)
                        downloaded = 0
                        with tmp_exe.open("wb") as out:
                            while True:
                                chunk = resp.read(65536)
                                if not chunk:
                                    break
                                out.write(chunk)
                                downloaded += len(chunk)
                                if total > 0:
                                    frac = min(1.0, downloaded / total)
                                    self._ui_queue.put(lambda f=frac: progress.set(f))

                    if not validate_pe_header(tmp_exe):
                        try:
                            tmp_exe.unlink(missing_ok=True)
                        except OSError:
                            pass
                        raise ValueError("Downloaded file failed Windows PE ('MZ') header verification.")

                    bat_path.write_text(build_windows_updater_bat(current_exe, tmp_exe), encoding="utf-8")

                    def _launch_swap() -> None:
                        lbl_status.configure(text="Verified! Restarting to apply update...")
                        self._save_config()
                        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
                        subprocess.Popen(["cmd", "/c", str(bat_path)], creationflags=flags)
                        self.root.destroy()

                    self._ui_queue.put(_launch_swap)
                except Exception as exc:
                    def _fail() -> None:
                        btn_update.configure(state="normal", text="Update Now")
                        lbl_status.configure(text=f"Update failed: {exc}", text_color="#fca5a5")

                    self._ui_queue.put(_fail)

            threading.Thread(target=_dl_worker, daemon=True).start()

        btn_update.configure(command=_start_update)

    # -- Settings --

    def _browse_log(self, var: "tk.StringVar", is_tf2: bool) -> None:
        title = "Select TF2 tf/console.log" if is_tf2 else "Select CS2 game/csgo/console.log"
        fp = filedialog.askopenfilename(title=title, filetypes=[("Console log", "*.log"), ("Text files", "*.txt"), ("All files", "*.*")])
        if fp:
            var.set(fp)

    def _auto_detect_paths(self) -> None:
        det_tf2, det_cs2 = detect_steam_console_logs()
        if det_tf2:
            self.var_tf2_path.set(det_tf2)
        if det_cs2:
            self.var_cs2_path.set(det_cs2)
        if not det_tf2 and not det_cs2:
            messagebox.showinfo(APP_NAME, "No console.log files found. Verify -condebug is set or use Browse.")
        else:
            self._log("Auto-detected Steam console.log paths.")

    def _apply_settings(self) -> None:
        self.config["tf2_log_path"] = self.var_tf2_path.get().strip()
        self.config["cs2_log_path"] = self.var_cs2_path.get().strip()
        self.config["website_url"] = self.var_website_url.get().strip() or DEFAULT_WEBSITE_URL
        self.config["worker_proxy_url"] = self.var_worker_url.get().strip()
        self.config["app_version_url"] = self.var_version_url.get().strip()
        try:
            self.config["remote_refresh_minutes"] = max(5, int(self.var_refresh_mins.get().strip()))
        except ValueError:
            self.config["remote_refresh_minutes"] = 30
        self.config["sound_alerts"] = bool(self.var_sound.get())
        self.config["windows_notifications"] = bool(self.var_toast.get())
        self.config["flash_window_alert"] = bool(self.var_flash.get())
        self.config["auto_enrich_unknown"] = bool(self.var_auto_enrich.get())
        self.tf2_tailer.set_path(self.config["tf2_log_path"])
        self.cs2_tailer.set_path(self.config["cs2_log_path"])
        self._save_config()
        self._log("Settings saved.")

    def _on_close(self) -> None:
        self._save_config()
        self.root.destroy()


def main() -> int:
    if ctk is None:
        print(
            f"customtkinter is required for SteamCheck Live v{APP_VERSION} ({_CTK_IMPORT_ERROR}).\n"
            "Install it with:\n  python -m pip install customtkinter",
            file=sys.stderr,
        )
        return 1
    root = ctk.CTk()
    SteamCheckLiveApp(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
