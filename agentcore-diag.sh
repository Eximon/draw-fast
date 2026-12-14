#!/data/data/com.termux/files/usr/bin/bash
# AgentCore one-shot diagnostic for Termux (no root). READ-ONLY:
# deletes nothing, installs nothing, opens no ports, never prints key values.
# Usage: bash agentcore-diag.sh        -> report on screen + ~/.agentcore_diag/report-<ts>.txt

OUT_DIR="$HOME/.agentcore_diag"; mkdir -p "$OUT_DIR"
OUT="$OUT_DIR/report-$(date +%Y%m%d-%H%M%S).txt"
T() { timeout "${2:-5}" bash -c "$1" 2>/dev/null; }
ok()  { printf '  [OK]   %-22s %s\n' "$1" "$2"; }
no()  { printf '  [--]   %-22s %s\n' "$1" "$2"; }
hdr() { printf '\n== %s ==\n' "$1"; }
has() { command -v "$1" >/dev/null 2>&1; }
ver() { T "$1 2>&1 | head -1" 4 | cut -c1-60; }

{
echo "AgentCore Diagnostic  $(date '+%F %T')"

hdr "DEVICE"
echo "  model: $(getprop ro.product.marketname 2>/dev/null || getprop ro.product.model) | android $(getprop ro.build.version.release) (sdk $(getprop ro.build.version.sdk)) | soc $(getprop ro.soc.model) | abi $(getprop ro.product.cpu.abi)"
echo "  termux: ${TERMUX_VERSION:-?} | arch $(uname -m) | kernel $(uname -r)"

hdr "RESOURCES"
MT=$(awk '/MemTotal/{print int($2/1024)}' /proc/meminfo); MA=$(awk '/MemAvailable/{print int($2/1024)}' /proc/meminfo)
SW=$(awk '/SwapFree/{print int($2/1024)}' /proc/meminfo)
echo "  RAM: ${MA}/${MT} MB free | swap free ${SW} MB | cores $(nproc) | load $(cut -d' ' -f1-3 /proc/loadavg 2>/dev/null || echo n/a)"
echo "  storage \$HOME: $(df -h "$HOME" | awk 'NR==2{print $4" free of "$2}')"
if has termux-battery-status; then
  B=$(T termux-battery-status 8)
  echo "  battery: $(echo "$B" | grep -o '"percentage": [0-9]*' | grep -o '[0-9]*')% | temp $(echo "$B" | grep -o '"temperature": [0-9.]*' | grep -o '[0-9.]*$')C | $(echo "$B" | grep -o '"status": "[A-Z_]*"' | cut -d'"' -f4)"
else echo "  battery: n/a (Termux:API missing)"; fi
TZ_MAX=$(for f in /sys/class/thermal/thermal_zone*/temp; do cat "$f" 2>/dev/null; done | sort -n | tail -1)
[ -n "$TZ_MAX" ] && echo "  thermal max zone: $((TZ_MAX/1000))C" || echo "  thermal: sysfs blocked (use Shizuku: dumpsys thermalservice)"

hdr "CORE TOOLS"
for t in python node npm git clang make cmake rustc go java javac kotlinc gradle aapt2 apksigner d8 sqlite3 jq curl proot-distro tmux; do
  has $t && ok "$t" "$(ver "$( [ $t = go ] && echo "go version" || echo "$t --version")")" || no "$t" "missing"; done

hdr "ANDROID CONTROL (no root)"
for t in termux-api-start termux-notification-list termux-clipboard-get termux-tts-speak termux-speech-to-text; do
  has $t && ok "$t" "present" || no "$t" "missing (pkg install termux-api + Termux:API app)"; done
if has rish; then
  R=$(T "rish -c id" 6); echo "$R" | grep -q 'uid=2000' && ok "Shizuku/rish" "shell uid OK -> input/screencap/uiautomator usable" || no "Shizuku/rish" "rish present but not authorized/running"
else no "Shizuku/rish" "not exported to Termux (Shizuku app > 'Use in terminal apps')"; fi
has adb && ok "adb" "$(T 'adb devices' 5 | grep -c 'device$') device(s) attached" || no "adb" "missing (pkg install android-tools)"
[ -d "$HOME/.termux/boot" ] || [ -d /data/data/com.termux.boot ] && ok "Termux:Boot" "present (autoresume possible)" || no "Termux:Boot" "missing (needed for resume after reboot)"

hdr "AGENTCORE / INSTINCT"
ROOTS=${AC_DIR:-$(find "$HOME" "$HOME/storage/shared" -maxdepth 4 -type d \( -iname 'agentcore*' -o -iname 'instinct*' \) 2>/dev/null | grep -v node_modules | head -5)}
if [ -z "$ROOTS" ]; then no "project dir" "not found under ~ or shared storage (maxdepth 4)"; else
  for R in $ROOTS; do
    V=$(grep -hoE '"version"\s*:\s*"[^"]+"|^version\s*=\s*"[^"]+"' "$R"/package.json "$R"/pyproject.toml 2>/dev/null | head -1 | grep -oE '[0-9]+\.[0-9]+\.[0-9]+')
    echo "  dir: $R  version: ${V:-$(cat "$R"/VERSION 2>/dev/null || echo ?)}  size: $(du -sh "$R" 2>/dev/null | cut -f1)"
    for comp in "mcp" "task.?bridge" "group.?chat" "browser|playwright|puppeteer" "memory|vector|sqlite" "router|model.?router" "gemini" "shizuku|rish|adb|accessibility" "resource|guard|thermal"; do
      N=$(grep -rliE "$comp" "$R" --include='*.py' --include='*.js' --include='*.ts' --include='*.json' --include='*.toml' --include='*.yaml' --include='*.yml' --include='*.sh' --exclude-dir=node_modules --exclude-dir=.git --exclude-dir=.venv 2>/dev/null | wc -l)
      [ "$N" -gt 0 ] && ok "$comp" "$N files" || no "$comp" "no references"
    done
    ls "$R"/*.env "$R"/.env 2>/dev/null | sed 's/^/  env file: /'
  done
fi
P=$(ps -eo pid,rss,args 2>/dev/null | grep -iE 'agentcore|instinct|mcp|gemini|ollama|llama' | grep -v grep | head -8)
[ -n "$P" ] && { echo "  running:"; echo "$P" | awk '{printf "    pid %s rss %dMB %s\n",$1,$2/1024,substr($0,index($0,$3),70)}'; } || echo "  running: none"

hdr "MODELS - LOCAL"
has gemini && ok "gemini-cli" "$(ver 'gemini --version')" || no "gemini-cli" "missing (npm i -g @google/gemini-cli)"
has ollama && { ok "ollama" "$(ver 'ollama --version')"; T "ollama list" 6 | tail -n +2 | awk '{print "    - "$1" "$3$4}'; } || no "ollama" "missing"
for t in llama-cli llama-server; do has $t && ok "$t" "present" || no "$t" "missing (pkg install llama-cpp)"; done
G=$(find "$HOME" "$HOME/storage/shared" -maxdepth 5 -iname '*.gguf' -size +10M 2>/dev/null | head -8)
[ -n "$G" ] && echo "$G" | while read f; do echo "    gguf: $(du -h "$f" | cut -f1) $(basename "$f")"; done || echo "  gguf files: none"

hdr "MODELS - CLOUD (keys: set/unset only, values never printed)"
for k in GEMINI_API_KEY GOOGLE_API_KEY OPENROUTER_API_KEY GROQ_API_KEY CEREBRAS_API_KEY MISTRAL_API_KEY HF_TOKEN GITHUB_TOKEN CLOUDFLARE_API_TOKEN; do
  [ -n "${!k}" ] && ok "$k" "set" || no "$k" "unset"; done
[ -f "$HOME/.gemini/oauth_creds.json" ] && ok "gemini oauth" "logged in (Google account free tier)" || no "gemini oauth" "not logged in"
for h in generativelanguage.googleapis.com openrouter.ai api.groq.com api.cerebras.ai huggingface.co; do
  C=$(curl -s -o /dev/null -w '%{http_code}' -m 6 "https://$h" 2>/dev/null); [ "$C" != "000" ] && ok "$h" "reachable ($C)" || no "$h" "unreachable"; done
if [ -n "$GEMINI_API_KEY" ]; then
  C=$(curl -s -o /dev/null -w '%{http_code}' -m 8 -H "x-goog-api-key: $GEMINI_API_KEY" https://generativelanguage.googleapis.com/v1beta/models)
  [ "$C" = 200 ] && ok "gemini key" "valid" || no "gemini key" "HTTP $C"
fi

hdr "VERDICT"
[ "${MA:-0}" -lt 1500 ] && echo "  ! RAM low: local LLMs >1B unsafe now"
[ "${MA:-0}" -ge 4000 ] && echo "  + RAM ok for 3-4B Q4 gguf (llama.cpp, ctx<=4k)"
has rish || echo "  ! No Shizuku bridge: phone control blocked"
[ -z "$ROOTS" ] && echo "  ! AgentCore dir not located: pass path manually: AC_DIR=... bash $0"
echo "  report: $OUT"
} 2>&1 | tee "$OUT"

# Optional: upload report as a SECRET gist if gh is logged in (one-time: pkg install gh && gh auth login)
if command -v gh >/dev/null 2>&1 && gh auth status >/dev/null 2>&1; then
  URL=$(gh gist create --secret --desc "AgentCore diag $(date +%F_%H%M)" "$OUT" 2>/dev/null) && echo "GIST: $URL" || echo "gist upload failed"
else
  echo "gist skipped: run 'pkg install gh' then 'gh auth login' once"
fi
