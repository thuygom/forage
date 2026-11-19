#!/usr/bin/env python3
"""Run the dedicated WebSearch resource manager sidecar."""
import logging
import os
import signal
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core.resource_manager import ManagerMCPClient, OpenAIPlanner, ResourceManager
from core.manager_notifications import ManagerNotifier


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    stop = threading.Event()
    for signum in [signal.SIGINT, signal.SIGTERM]:
        signal.signal(signum, lambda *_: stop.set())
    state_path = Path(os.getenv("WEB_SEARCH_MANAGER_STATE_PATH", "/manager-state/state.json"))
    notifier = ManagerNotifier(state_path.parent / "notifications")
    notifier.start()
    manager = ResourceManager(ManagerMCPClient(os.getenv("WEB_SEARCH_MANAGER_TARGET_URL", "http://websearch-agent:9101")),
                              OpenAIPlanner(), state_path, notifier=notifier)
    try:
        while not stop.is_set():
            try:
                manager.tick()
            except Exception as exc:
                logging.warning("Manager monitoring unavailable: %s", type(exc).__name__)
                manager.close_episode()
                manager.save("monitor_unavailable", last_error_type=type(exc).__name__)
            stop.wait(10)
    finally:
        manager.close()
        notifier.close()


if __name__ == "__main__":
    main()
