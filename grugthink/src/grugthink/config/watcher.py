#!/usr/bin/env python3
"""
Configuration Watcher

Handles hot-reloading of configuration changes. A file store is watched with
watchdog; a database store, which another replica may write, is polled for a
new revision.
"""

import os
import threading

from ..grug_structured_logger import get_logger

log = get_logger(__name__)

# Optional dependency for file watching
try:
    from watchdog.events import FileSystemEventHandler
    from watchdog.observers import Observer

    _WATCHDOG_AVAILABLE = True
except ImportError:
    FileSystemEventHandler = None
    Observer = None
    _WATCHDOG_AVAILABLE = False


if _WATCHDOG_AVAILABLE:

    class ConfigChangeHandler(FileSystemEventHandler):
        """Handles configuration file changes."""

        def __init__(self, config_manager):
            self.config_manager = config_manager

        def on_modified(self, event):
            if not event.is_directory and os.path.abspath(event.src_path) == os.path.abspath(
                self.config_manager.config_file
            ):
                self.config_manager._reload_config()
else:

    class ConfigChangeHandler:
        """Stub class when watchdog is not available."""

        def __init__(self, config_manager):
            pass


def poll_interval_seconds() -> float:
    """How often a database store is checked for another replica's write."""
    return float(os.getenv("GRUGTHINK_CONFIG_POLL_SECONDS", "3"))


class RevisionPoller(threading.Thread):
    """Reloads the config when the database store's revision moves.

    The store records the revision of its own last load or save, so a write
    from this process does not trigger a reload; a write from another replica
    does, within one interval.
    """

    def __init__(self, config_manager, interval: float):
        super().__init__(name="grugthink-config-poller", daemon=True)
        self.config_manager = config_manager
        self.interval = interval
        self._stop_event = threading.Event()

    def check_once(self) -> bool:
        """Reload if the stored revision differs from the last one seen. Returns True on reload."""
        store = self.config_manager.store
        try:
            current = store.revision()
        except Exception as e:
            log.warning("Config revision check failed", extra={"error": str(e)})
            return False
        if current is None or current == store.last_revision:
            return False
        log.info("Config revision changed", extra={"from": store.last_revision, "to": current})
        self.config_manager._reload_config()
        return True

    def run(self):
        while not self._stop_event.wait(self.interval):
            self.check_once()

    def stop(self):
        self._stop_event.set()


def _uses_revisions(config_manager) -> bool:
    return hasattr(getattr(config_manager, "store", None), "last_revision")


def start_watching(config_manager):
    """Start watching the configuration for changes."""
    if isinstance(config_manager.observer, RevisionPoller):
        config_manager.observer.start()
        log.info("Started configuration revision poller", extra={"interval_s": config_manager.observer.interval})
        return

    if not _WATCHDOG_AVAILABLE or config_manager.observer is None:
        log.info("File watching disabled (watchdog not available)")
        return

    try:
        config_dir = os.path.dirname(os.path.abspath(config_manager.config_file))
        config_manager.observer.schedule(config_manager.handler, config_dir, recursive=False)
        config_manager.observer.start()

        log.info("Started configuration file watcher", extra={"directory": config_dir})

    except Exception as e:
        log.error("Failed to start file watcher", extra={"error": str(e)})


def stop_watching(config_manager):
    """Stop the configuration watcher or poller."""
    if config_manager.observer and hasattr(config_manager.observer, "is_alive") and config_manager.observer.is_alive():
        config_manager.observer.stop()
        config_manager.observer.join()
        log.info("Configuration watcher stopped")


def is_watchdog_available() -> bool:
    """Check if watchdog is available."""
    return _WATCHDOG_AVAILABLE


def create_observer_and_handler(config_manager):
    """Create the watcher for the manager's store: a revision poller or a file observer."""
    if _uses_revisions(config_manager):
        return RevisionPoller(config_manager, poll_interval_seconds()), None
    if _WATCHDOG_AVAILABLE:
        observer = Observer()
        handler = ConfigChangeHandler(config_manager)
    else:
        observer = None
        handler = ConfigChangeHandler(config_manager)

    return observer, handler
