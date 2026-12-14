#!/data/data/com.termux/files/usr/bin/bash
# AgentCore deep inspection (stage 2). READ-ONLY. Secrets are masked in all output.
# Usage: bash agentcore-inspect.sh   (AC_DIR overrides ~/agentcore)

AC="${AC_DIR:-$HOME/agentcore}"; ST="$HOME/.agentcore"
OUT="$HOME/.agentcore_diag/inspect-$(date +%Y%m%d-%H%M%S).txt"; mkdir -p "$(dirname "$OUT")"
T() { timeout "${2:-8}" bash -c "$1" 2>&1; }
hdr() { printf '\n== %s ==\n' "$1"; }
MASK='s/(AIza[0-9A-Za-z_-]{20,}|sk-[A-Za-z0-9_-]{16,}|gsk_[A-Za-z0-9]{16,}|hf_[A-Za-z0-9]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|ya29\.[A-Za-z0-9._-]+|eyJ[A-Za-z0-9._-]{20,})/<MASKED>/g; s/((KEY|TOKEN|SECRET|PASSWORD)[A-Z_]*["'\'' ]*[=:]["'\'' ]*)[^"'\'' ,}]+/\1<MASKED>/gI'

{
echo "AgentCore Inspect  $(date '+%F %T')  dir=$AC"

hdr "VERSION"
grep -rhE '^\s*(__version__|version)\s*[=:]' "$AC"/pyproject.toml "$AC"/setup.py "$AC"/setup.cfg "$AC"/agentcore/__init__.py "$AC"/package.json 2>/dev/null | head -3
T "cd '$AC' && git log -1 --format='git: %h %cs %s'" 4

hdr "LAYOUT (depth 2)"
find "$AC" -maxdepth 2 \( -name .git -o -name node_modules -o -name __pycache__ -o -name .venv -o -name venv \) -prune -o -print 2>/dev/null \
  | sed "s|^$AC/||" | sort | head -120

hdr "CLI"
T "cd '$AC' && python3 -m agentcore --help" 10 | head -40

hdr "SERVER :8787 (bind + routes)"
ps -eo args 2>/dev/null | grep -E 'agentcore (serve|sched)' | grep -v grep
grep -rnE '0\.0\.0\.0|host\s*=|--host' "$AC" --include='*.py' --include='*.toml' --include='*.yaml' --include='*.json' --include='*.sh' \
  --exclude-dir=node_modules --exclude-dir=.git --exclude-dir=.venv 2>/dev/null | head -10
for p in / /health /api/health /status /openapi.json /mcp; do
  printf '  GET %-14s -> %s\n' "$p" "$(curl -s -o /dev/null -w '%{http_code}' -m 4 "http://127.0.0.1:8787$p")"; done
curl -s -m 4 http://127.0.0.1:8787/openapi.json 2>/dev/null | jq -r '.paths|keys[]' 2>/dev/null | head -60 | sed 's/^/  route: /'

hdr "CONFIG FILES (names; key values masked)"
for d in "$ST" "$HOME/.config/agentcore" "$HOME/.config/instinct" "$AC"; do
  find "$d" -maxdepth 2 -type f \( -name '*.env' -o -name '.env' -o -name '*.toml' -o -name '*.yaml' -o -name '*.yml' -o -name 'config*.json' -o -name 'settings*.json' \) \
    -not -path '*/node_modules/*' -not -path '*/.git/*' 2>/dev/null | head -15 | while read f; do
      echo "  -- $f"; grep -vE '^\s*(#|$)' "$f" 2>/dev/null | head -40 | sed -E 's/^/     /'; done
done

hdr "STATE DIR ~/.agentcore"
ls -la "$ST" 2>/dev/null | head -40
echo "  relay-watchdog.sh:"; head -30 "$ST/relay-watchdog.sh" 2>/dev/null | sed 's/^/     /'

hdr "LOG ERRORS (last 25)"
for l in "$ST"/logs/*.log; do [ -f "$l" ] || continue
  echo "  -- $(basename "$l") ($(du -h "$l" | cut -f1))"
  grep -iE 'error|traceback|exception|fail|429|quota|denied' "$l" | tail -25 | cut -c1-200 | sed 's/^/     /'; done

hdr "PYTHON PACKAGES (relevant)"
T "pip list 2>/dev/null" 20 | grep -iE 'fastapi|uvicorn|flask|aiohttp|mcp|google|genai|openai|litellm|anthropic|groq|playwright|selenium|httpx|pydantic|sqlite|chroma|faiss|sentence|llama|uiautomator|adb' | sed 's/^/  /'

hdr "GEMINI CLI"
T "gemini --version" 8 | head -2 | sed 's/^/  version: /'
jq -c '{auth: (.security.auth.selectedType // .selectedAuthType), model: (.model.name // .model)}' "$HOME/.gemini/settings.json" 2>/dev/null | sed 's/^/  settings: /'
ls "$HOME/.gemini" 2>/dev/null | tr '\n' ' ' | sed 's/^/  files: /'; echo

hdr "PHONE BRIDGES"
T "adb devices -l" 5 | sed 's/^/  /'
echo "  rish: $(command -v rish) | dex: $(ls "$(dirname "$(command -v rish 2>/dev/null)")"/rish_shizuku.dex 2>/dev/null || echo missing)"
T "rish -c 'id'" 6 | head -2 | sed 's/^/  rish -> /'
T "adb shell id" 6 | head -1 | sed 's/^/  adb  -> /'
T "adb shell dumpsys thermalservice | grep -iE 'Thermal Status|mValue' | head -6" 8 | sed 's/^/  thermal: /'
T "adb shell cat /proc/loadavg" 4 | sed 's/^/  loadavg(adb): /'
} 2>&1 | sed -E "$MASK" | tee "$OUT"
echo "saved: $OUT"

# Optional: upload report as a SECRET gist if gh is logged in (one-time: pkg install gh && gh auth login)
if command -v gh >/dev/null 2>&1 && gh auth status >/dev/null 2>&1; then
  URL=$(gh gist create --secret --desc "AgentCore inspect $(date +%F_%H%M)" "$OUT" 2>/dev/null) && echo "GIST: $URL" || echo "gist upload failed"
else
  echo "gist skipped: run 'pkg install gh' then 'gh auth login' once"
fi
