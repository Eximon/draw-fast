#!/data/data/com.termux/files/usr/bin/bash
# One line starts everything: the page, the HTTP API and the Telegram bot, in one process.
cd "$(dirname "$0")" || exit 1
exec python3 app.py >> "$HOME/proai-studio.log" 2>&1 < /dev/null
