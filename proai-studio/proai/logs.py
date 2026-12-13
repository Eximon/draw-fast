"""One log file for the one program, with a tag per part.

Studio and the bot used to keep separate logs (~/proai-studio.log and ~/telegram.log). The
merged program writes one file, so a single `tail -f` shows the page, the engine and the bot
in order.
"""

import os
import sys
import threading
import time

from . import config

LOG_FILE = os.environ.get("PROAI_LOG_FILE") or os.path.join(config.HOME_DIR, "proai-studio.log")
_lock = threading.Lock()


def log(tag, message):
    line = "[%s] [%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), tag, message)
    with _lock:
        try:
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass
        try:
            print(line, file=sys.stdout, flush=True)
        except Exception:
            pass
