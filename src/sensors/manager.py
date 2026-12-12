"""
Sensor Manager — passive environment monitoring.

Sensors watch the world without making model calls.
They feed raw signals into the drive engine.
"""

import asyncio
import fnmatch
import json
import logging
import os
import re
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler, FileSystemEvent

import aiohttp

from pulse.src.core.config import PulseConfig

logger = logging.getLogger("pulse.sensors")


class SensorManager:
    """Coordinates all sensor modules."""

    def __init__(self, config: PulseConfig):
        self.config = config
        self.sensors: List[BaseSensor] = []
        self._last_readings: Dict[str, dict] = {}

        # Register enabled sensors
        if config.sensors.filesystem.enabled:
            self.sensors.append(FileSystemSensor(config))
        if config.sensors.system.enabled:
            self.sensors.append(SystemSensor(config))
        # Conversation sensor always on (feeds evaluator suppression)
        self.sensors.append(ConversationSensor(config))
        # Phase 3: Discord sensor
        if getattr(config.sensors, "discord", None) and config.sensors.discord.enabled:
            if config.sensors.discord.channels:
                from pulse.src.sensors.discord_sensor import DiscordSensor
                self.sensors.append(DiscordSensor(config))
            else:
                logger.warning(
                    "Discord sensor enabled but no channels configured — "
                    "add sensors.discord.channels in pulse.yaml"
                )
        # Phase 3: X/Twitter sensor
        if getattr(config.sensors, "twitter", None) and config.sensors.twitter.enabled:
            if config.sensors.twitter.username:
                from pulse.src.sensors.twitter_sensor import TwitterSensor
                self.sensors.append(TwitterSensor(config))
            else:
                logger.warning(
                    "X/Twitter sensor enabled but no username configured — "
                    "add sensors.twitter.username in pulse.yaml"
                )
        # Phase 3: Git sensor
        if getattr(config.sensors, "git", None) and config.sensors.git.enabled:
            if config.sensors.git.repos:
                from pulse.src.sensors.git_sensor import GitSensor
                self.sensors.append(GitSensor(config))
            else:
                logger.warning(
                    "Git sensor enabled but no repos configured — "
                    "add sensors.git.repos in pulse.yaml"
                )
        # Passive local-only check for a stale verified OpenClaw private backup.
        rb = getattr(config.sensors, "runtime_backup", None)
        if rb and rb.enabled:
            from pulse.src.sensors.runtime_backup_sensor import RuntimeBackupSensor
            self.sensors.append(RuntimeBackupSensor(
                config,
                runtime=rb.runtime_path,
                provenance=rb.provenance_path,
                backup=rb.backup_path,
                pressure_spike=rb.pressure_spike,
            ))
        # Phase 3: Web sensor (RSS/Atom feed monitoring)
        if getattr(config.sensors, "web", None) and config.sensors.web.enabled:
            if config.sensors.web.feeds:
                from pulse.src.sensors.web_sensor import WebSensor
                self.sensors.append(WebSensor(config))
            else:
                logger.warning(
                    "Web sensor enabled but no feeds configured — "
                    "add sensors.web.feeds in pulse.yaml"
                )
        # Phase 3: Calendar sensor (Apple Calendar / ICS)
        if getattr(config.sensors, "calendar", None) and config.sensors.calendar.enabled:
            backend = config.sensors.calendar.backend
            has_ics = bool(getattr(config.sensors.calendar, "ics_paths", []))
            if backend in ("auto", "macos") or (backend == "ics" and has_ics):
                from pulse.src.sensors.calendar_sensor import CalendarSensor
                self.sensors.append(CalendarSensor(config))
            else:
                logger.warning(
                    "Calendar sensor enabled but no ICS paths configured and backend='ics' — "
                    "add sensors.calendar.ics_paths or set backend='auto'/'macos' in pulse.yaml"
                )
        # Logos sensor — backlog pressure from task engine
        if getattr(config.sensors, "logos", None) and config.sensors.logos.enabled:
            from pulse.src.sensors.logos_sensor import LogosSensor
            self.sensors.append(LogosSensor(config))

    async def start(self):
        """Initialize all sensors."""
        for sensor in self.sensors:
            await sensor.initialize()
        logger.info(f"Started {len(self.sensors)} sensors")

    async def stop(self):
        """Stop all sensors."""
        for sensor in self.sensors:
            try:
                await sensor.stop()
            except Exception as e:
                logger.warning(f"Error stopping sensor '{sensor.name}': {e}")
        logger.info("All sensors stopped")

    def add_sensor(self, sensor: "BaseSensor"):
        """Dynamically register a new sensor at runtime."""
        self.sensors.append(sensor)
        logger.info(f"PARIETAL: registered sensor '{sensor.name}'")

    async def read(self) -> dict:
        """Read all sensors and return combined data."""
        readings = {}
        for sensor in self.sensors:
            try:
                data = await sensor.read()
                readings[sensor.name] = data
            except Exception as e:
                logger.warning(f"Sensor '{sensor.name}' error: {e}")
                readings[sensor.name] = {"error": str(e)}

        self._last_readings = readings
        return readings


class BaseSensor:
    """Base class for sensors."""

    name: str = "base"

    async def initialize(self):
        pass

    async def read(self) -> dict:
        raise NotImplementedError

    async def stop(self):
        """Cleanup resources on shutdown."""
        pass


class _WatchdogHandler(FileSystemEventHandler):
    """Collects file events from watchdog into a thread-safe buffer."""

    def __init__(self, ignore_patterns: List[str], ignore_self_writes: bool):
        super().__init__()
        self._ignore_patterns = ignore_patterns
        self._ignore_self_writes = ignore_self_writes
        self._lock = threading.Lock()
        self._buffer: List[dict] = []
        # Track paths we wrote ourselves (set by Pulse state persistence)
        self.self_write_paths: set = set()

    def _should_ignore(self, path: str) -> bool:
        name = Path(path).name
        for pattern in self._ignore_patterns:
            if "*" in pattern or "?" in pattern:
                if fnmatch.fnmatch(name, pattern) or fnmatch.fnmatch(path, pattern):
                    return True
            else:
                if pattern in path:
                    return True
        resolved = str(Path(path).resolve())
        if self._ignore_self_writes and resolved in self.self_write_paths:
            self.self_write_paths.discard(resolved)
            return True
        return False

    def on_any_event(self, event: FileSystemEvent):
        if event.is_directory:
            return
        src = event.src_path
        if self._should_ignore(src):
            return
        # Map watchdog event types to our format
        etype = {
            "created": "created",
            "modified": "modified",
            "deleted": "deleted",
            "moved": "modified",
            "closed": "modified",
        }.get(event.event_type)
        if not etype:
            return
        with self._lock:
            self._buffer.append({"path": src, "type": etype})

    def drain(self) -> List[dict]:
        """Drain buffered events (thread-safe)."""
        with self._lock:
            events = self._buffer
            self._buffer = []
        # Deduplicate: keep last event per path
        seen: Dict[str, dict] = {}
        for e in events:
            seen[e["path"]] = e
        return list(seen.values())


class FileSystemSensor(BaseSensor):
    """Watch filesystem for changes using watchdog (event-driven, not polling)."""

    name = "filesystem"

    def __init__(self, config: PulseConfig):
        self.config = config
        self._observer: Optional[Observer] = None
        self._handler: Optional[_WatchdogHandler] = None

    async def initialize(self):
        """Start watchdog observer on configured paths."""
        fs_cfg = self.config.sensors.filesystem
        self._handler = _WatchdogHandler(
            ignore_patterns=fs_cfg.ignore_patterns,
            ignore_self_writes=fs_cfg.ignore_self_writes,
        )
        self._observer = Observer()

        watched = 0
        for watch_path in fs_cfg.watch_paths:
            resolved = Path(watch_path).expanduser()
            if resolved.exists():
                self._observer.schedule(self._handler, str(resolved), recursive=True)
                watched += 1
            else:
                logger.warning(f"Watch path does not exist: {resolved}")

        self._observer.daemon = True
        self._observer.start()
        logger.info(f"FileSystem sensor watching {watched} paths via watchdog")

    async def read(self) -> dict:
        """Drain buffered file events since last read."""
        if not self._handler:
            return {"changes": []}
        changes = self._handler.drain()
        if changes:
            logger.debug(f"FileSystem: {len(changes)} changes detected")
        return {"changes": changes}

    async def stop(self):
        """Stop the watchdog observer."""
        if self._observer:
            self._observer.stop()
            self._observer.join(timeout=5)
            logger.info("FileSystem sensor stopped")

    def mark_self_write(self, path: str):
        """Mark a path as written by Pulse (so we don't trigger on our own writes)."""
        if self._handler:
            self._handler.self_write_paths.add(str(Path(path).resolve()))


class ConversationSensor(BaseSensor):
    """Detect when a human is actively chatting with the agent.

    Watches OpenClaw's session directory for recent human messages.
    This feeds the evaluator's suppress_during_conversation logic.
    """

    name = "conversation"
    LISA_STATE_DECAY_INTERVAL_SECONDS = 30 * 60

    def __init__(self, config: PulseConfig):
        self.config = config
        workspace = Path(config.workspace.root).expanduser()
        owner = Path.home().name
        self.LISA_STATE_WRITER = workspace / "scripts" / f"update-{owner}-state.mjs"
        self.LISA_STATE_PATH = workspace / "pulse" / "self" / f"{owner}-state.json"
        self._last_human_activity: float = 0.0
        self._last_lisa_state_signal_written: float = 0.0
        self._last_lisa_state_decay: float = 0.0

    async def initialize(self):
        """Check for OpenClaw session directory."""
        session_dir = self._session_dir()
        if session_dir and session_dir.exists():
            logger.info(f"Conversation sensor watching: {session_dir}")
        else:
            logger.info("Conversation sensor: will use webhook API fallback")

    def _session_dir(self) -> Optional[Path]:
        """Find the OpenClaw data directory."""
        # OpenClaw stores session data in ~/.openclaw/data/
        candidates = [
            Path("~/.openclaw/data").expanduser(),
            Path(self.config.workspace.root).expanduser().parent / "data",
        ]
        for c in candidates:
            if c.exists():
                return c
        return None

    def _latest_session_file(self) -> Optional[Path]:
        """Return the newest ordinary OpenClaw session file.

        Trajectory files are runtime traces, not conversation transcripts. Topic
        and direct sessions are both allowed; the actual human check happens by
        parsing the file and verifying the sender.
        """
        candidates = [
            Path("~/.openclaw/agents/main/sessions").expanduser(),
            Path("~/.openclaw/workspace").expanduser(),
        ]
        newest: Optional[Path] = None
        newest_mtime = 0.0
        for session_dir in candidates:
            if not session_dir.exists():
                continue
            try:
                for path in session_dir.iterdir():
                    if not path.is_file() or path.suffix != ".jsonl":
                        continue
                    if path.name.startswith("probe-") or path.name.endswith(".trajectory.jsonl"):
                        continue
                    try:
                        mtime = path.stat().st_mtime
                    except OSError:
                        continue
                    if mtime > newest_mtime:
                        newest = path
                        newest_mtime = mtime
            except OSError:
                continue
        return newest

    @staticmethod
    def _parse_isoish_ts(value: str) -> Optional[float]:
        try:
            if value.endswith("Z"):
                value = value[:-1] + "+00:00"
            return datetime.fromisoformat(value).timestamp()
        except Exception:
            return None

    def _latest_lisa_user_activity(self, path: Path) -> Optional[float]:
        """Return timestamp of the latest user message from Lisa in a session.

        This deliberately does not treat heartbeat/webhook/cron turns as human
        activity: those either have no OpenClaw runtime-context sender metadata,
        or their sender is not Lisa. Group sessions are fine when the sender is
        Lisa herself.
        """
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-80:]
        except OSError:
            return None

        pending_user_ts: Optional[float] = None
        latest_lisa_ts: Optional[float] = None

        for line in lines:
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue

            if item.get("type") == "message":
                msg = item.get("message") or {}
                if msg.get("role") == "user":
                    ts = msg.get("timestamp")
                    if isinstance(ts, (int, float)):
                        pending_user_ts = float(ts) / 1000.0
                    elif isinstance(item.get("timestamp"), str):
                        pending_user_ts = self._parse_isoish_ts(item["timestamp"])
                    else:
                        pending_user_ts = None
                else:
                    pending_user_ts = None
                continue

            if item.get("type") != "custom_message":
                continue
            if item.get("customType") != "openclaw.runtime-context":
                continue
            if pending_user_ts is None:
                continue

            content = item.get("content") or ""
            if '"sender_id": "312058326"' in content or '"sender_id":"312058326"' in content:
                latest_lisa_ts = pending_user_ts
            pending_user_ts = None

        return latest_lisa_ts

    @staticmethod
    def _format_ts(timestamp: float) -> str:
        return datetime.fromtimestamp(timestamp).astimezone().isoformat(timespec="seconds")

    def _current_lisa_state_signal_ts(self) -> float:
        try:
            data = json.loads(self.LISA_STATE_PATH.read_text(encoding="utf-8"))
            value = data.get("last_human_signal_at")
            if isinstance(value, str):
                return self._parse_isoish_ts(value) or 0.0
        except Exception:
            return 0.0
        return 0.0

    def _run_lisa_state_writer(self, *args: str) -> bool:
        if not self.LISA_STATE_WRITER.exists():
            return False
        try:
            subprocess.run(
                ["node", str(self.LISA_STATE_WRITER), *args],
                check=True,
                capture_output=True,
                text=True,
                timeout=10,
            )
            return True
        except Exception as exc:
            logger.debug("User state writer skipped/failed: %s", exc)
            return False

    def _maybe_update_lisa_state_awake(self, lisa_activity: Optional[float]) -> None:
        if not lisa_activity:
            return
        if lisa_activity <= self._last_lisa_state_signal_written + 0.001:
            return
        if lisa_activity <= self._current_lisa_state_signal_ts() + 0.001:
            self._last_lisa_state_signal_written = lisa_activity
            return

        if self._run_lisa_state_writer(
            "--awake-from-message",
            "--signal-at",
            self._format_ts(lisa_activity),
            "--reason",
            "ConversationSensor saw a fresh Lisa message; awake/not asleep at message time",
        ):
            self._last_lisa_state_signal_written = lisa_activity

    def _maybe_decay_lisa_state_from_silence(self, *, now: float, in_cooldown: bool) -> None:
        if in_cooldown:
            return
        if now - self._last_lisa_state_decay < self.LISA_STATE_DECAY_INTERVAL_SECONDS:
            return

        if self._run_lisa_state_writer(
            "--decay-from-silence",
            "--updated-at",
            self._format_ts(now),
        ):
            self._last_lisa_state_decay = now

    async def read(self) -> dict:
        """Check for recent human conversation activity.

        Uses the newest ordinary session transcript, then verifies that the
        latest user message in it is from Lisa. Heartbeats, cron, Pulse webhook
        turns, assistant writes, and messages from other people do not update
        human activity.
        """
        now = time.time()
        active = False
        last_activity = self._last_human_activity

        latest_file = self._latest_session_file()
        lisa_activity = self._latest_lisa_user_activity(latest_file) if latest_file else None
        if lisa_activity and (now - lisa_activity) < 120:  # 2 min window
            active = True
            self._last_human_activity = max(last_activity, lisa_activity)
            self._maybe_update_lisa_state_awake(lisa_activity)

        cooldown_sec = self.config.evaluator.rules.conversation_cooldown_minutes * 60
        in_cooldown = (
            (now - self._last_human_activity) < cooldown_sec
            if self._last_human_activity
            else False
        )
        self._maybe_decay_lisa_state_from_silence(now=now, in_cooldown=in_cooldown)

        return {
            "active": active,
            "in_cooldown": in_cooldown,
            "last_human_activity": self._last_human_activity,
            "seconds_since": (
                round(now - self._last_human_activity)
                if self._last_human_activity
                else None
            ),
        }


class SystemSensor(BaseSensor):
    """Monitor system health."""

    name = "system"

    def __init__(self, config: PulseConfig):
        self.config = config

    async def read(self) -> dict:
        """Check system health metrics using async subprocesses."""
        alerts = []

        # Memory pressure check (macOS) — async
        # Uses vm_stat and counts ALL reclaimable pages (free + inactive + speculative +
        # purgeable) as "available" memory, not just Pages free alone. macOS aggressively
        # uses free RAM as disk cache; "Pages inactive" can always be reclaimed on demand,
        # so treating only "Pages free" as available produces catastrophically wrong alerts.
        try:
            proc = await asyncio.create_subprocess_exec(
                "vm_stat",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=5)
            if proc.returncode == 0:
                lines = stdout.decode().strip().split("\n")
                page_size = 16384  # default ARM64
                if lines and "page size of" in lines[0]:
                    m = re.search(r"page size of (\d+)", lines[0])
                    if m:
                        page_size = int(m.group(1))

                # Collect page counts for all reclaimable categories
                page_counts: dict[str, int] = {}
                for line in lines:
                    for key in ("Pages free", "Pages inactive", "Pages speculative", "Pages purgeable"):
                        if line.strip().startswith(key):
                            try:
                                val = int(line.split(":")[1].strip().rstrip("."))
                                page_counts[key] = val
                            except (ValueError, IndexError):
                                pass

                if page_counts:
                    available_pages = sum(page_counts.values())
                    available_mb = (available_pages * page_size) / (1024 * 1024)
                    free_mb = (page_counts.get("Pages free", 0) * page_size) / (1024 * 1024)
                    # Only alert when truly available (reclaimable) memory is low — threshold 500MB
                    if available_mb < 500:
                        alerts.append(
                            {
                                "type": "memory_pressure",
                                "free_mb": round(free_mb),
                                "available_mb": round(available_mb),
                                "severity": "critical" if available_mb < 200 else "high",
                            }
                        )
        except (asyncio.TimeoutError, OSError):
            pass

        # Disk free check — uses shutil for cross-platform correctness
        try:
            import shutil
            usage = shutil.disk_usage("/")
            disk_free_gb = usage.free / (1024 ** 3)
            if disk_free_gb < 5.0:
                alerts.append(
                    {
                        "type": "disk_space_low",
                        "disk_free_gb": round(disk_free_gb, 2),
                        "severity": "critical" if disk_free_gb < 2.0 else "high",
                    }
                )
        except OSError:
            pass

        # Process health check — async
        for proc_name in self.config.sensors.system.watch_processes:
            try:
                proc = await asyncio.create_subprocess_exec(
                    "pgrep",
                    "-f",
                    proc_name,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                await asyncio.wait_for(proc.communicate(), timeout=5)
                if proc.returncode != 0:
                    alerts.append(
                        {
                            "type": "process_down",
                            "process": proc_name,
                            "severity": "medium",
                        }
                    )
            except (asyncio.TimeoutError, OSError):
                pass

        return {"alerts": alerts}
