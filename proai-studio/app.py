#!/data/data/com.termux/files/usr/bin/python3
"""ProAI Studio: the page, the HTTP API and the private Telegram bot in one program, one process.

Start it once:
    cd ~/ProAI-Studio && setsid nohup python3 app.py >> ~/proai-studio.log 2>&1 < /dev/null &

The page is on http://127.0.0.1:8090, the local model engine on 127.0.0.1:8088, and the bot
long-polls Telegram. One log: ~/proai-studio.log, tagged [web], [bot], [engine].
"""

import os
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from proai import bot as botmod  # noqa: E402
from proai import config, engine, logs, system, web  # noqa: E402


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    want_web = "--no-web" not in argv
    want_bot = "--no-bot" not in argv

    logs.log("app", "starting ProAI Studio (project %s, data %s)" % (config.PROJECT_DIR, config.DATA_DIR))

    threading.Thread(target=engine.ENGINE.watchdog_loop, name="engine-watchdog", daemon=True).start()
    threading.Thread(target=system.n8n_watchdog_loop, name="n8n-watchdog", daemon=True).start()

    if want_bot:
        if botmod.BOT.load_token():
            threading.Thread(target=botmod.BOT.run_forever, name="telegram-bot", daemon=True).start()
        else:
            logs.log("bot", "no Telegram token at %s - bot stays off, the page still runs" % botmod.TOKEN_FILE)

    if want_web:
        web.serve()
    else:
        threading.Event().wait()


if __name__ == "__main__":
    main()
