import shlex
import json
import os
import re
import secrets
import subprocess
import time
from . import config, actions

PENDING = {}

READONLY_PREFIXES = ("pwd", "ls", "date", "whoami", "uname", "df", "du", "free", "cat", "head", "tail", "grep", "rg", "find", "stat", "file", "wc", "git status", "git log")
REVERSIBLE_PREFIXES = ("termux-volume", "termux-brightness", "termux-wifi-enable", "am start")
BLOCK_PATTERNS = (r"\brm\b", r"\brmdir\b", r"\bmv\b", r"\bchmod\b", r"\bchown\b", r"\bpm (?:clear|uninstall|install)\b", r"\bsvc data\b", r"\btermux-sms-send\b", r"\bcurl\b.*\|", r">\s*/", r"\bsu\b")

def classify(cmd):
    c=cmd.strip().lower()
    if not c or len(c)>300 or "\x00" in c: return "invalid"
    if any(re.search(p,c) for p in BLOCK_PATTERNS): return "risky"
    if any(c == p or c.startswith(p+" ") for p in READONLY_PREFIXES): return "safe"
    if any(c == p or c.startswith(p+" ") for p in REVERSIBLE_PREFIXES): return "reversible"
    return "risky"

def request(cmd):
    cmd=cmd.strip()
    c=cmd.lower()
    mode=config.load_config().get("execution_mode","review")
    kind=classify(cmd)
    if kind == "invalid":return "الأمر غير صالح."
    if c.startswith("install-app "):
        pkg=c[len("install-app "):].strip()
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*){1,8}",pkg): return "معرّف التطبيق غير صالح."
        mode=config.load_config().get("execution_mode","review")
        if mode == "review":
            ident=secrets.token_urlsafe(12);PENDING[ident]={"kind":"install_app","package":pkg,"at":time.time()}
            return json.dumps({"approval_required":True,"id":ident,"action":"install_app","package":pkg,"message":"عايز تفتح مثبّت أندرويد للتطبيق؟"},ensure_ascii=False)
        return install_app(pkg)
    if mode == "turbo":
        if kind == "risky":
            ident=secrets.token_urlsafe(12);PENDING[ident]={"cmd":cmd,"at":time.time()}
            return json.dumps({"approval_required":True,"id":ident,"command":cmd,"message":"تربو لا يشغّل الأمر الخطر هذا بدون موافقة."},ensure_ascii=False)
        return run(cmd)
    if mode == "safe" and kind in ("safe", "reversible"):
        return run(cmd)
    if mode == "review":
        ident=secrets.token_urlsafe(12)
        PENDING[ident]={"cmd":cmd,"at":time.time()}
        return json.dumps({"approval_required":True,"id":ident,"command":cmd,"message":"مراجعة: الأمر واقف لحد ما توافق."},ensure_ascii=False)
    if mode == "safe" and kind not in ("safe","reversible"):
        ident=secrets.token_urlsafe(12);PENDING[ident]={"cmd":cmd,"at":time.time()}
        return json.dumps({"approval_required":True,"id":ident,"command":cmd,"message":"الأمر مش قراءة أو عكسي بوضوح، محتاج موافقتك."},ensure_ascii=False)
    return run(cmd)

def approve(ident):
    item=PENDING.pop(ident,None)
    if not item:return {"ok":False,"error":"not_pending"}
    if item.get("kind")=="install_app":return {"ok":True,"package":item["package"],"result":install_app(item["package"])}
    return {"ok":True,"command":item["cmd"],"result":run(item["cmd"])}

def install_app(package_id):
    """Install the newest locally built APK through Shizuku's package manager (the path that works on this phone)."""
    import glob,os
    files=glob.glob(os.path.join(config.DATA_DIR,"studio-*.apk"))
    if not files:return "مفيش APK متبني للتثبيت."
    latest=max(files,key=os.path.getmtime)
    size=os.path.getsize(latest)
    try:
        p=subprocess.run(["rish","-c","cat %s | pm install -r -S %d" % (shlex.quote(latest), size)],capture_output=True,text=True,timeout=120)
    except (OSError,subprocess.SubprocessError) as exc:
        return "ما قدرتش أوصل للمثبّت: %s"%type(exc).__name__
    out=(p.stdout or "")+(p.stderr or "")
    if "Success" in out:return "اتثبّت التطبيق %s بنجاح."%package_id
    return "التثبيت ما اتمش: %s"%(out.strip()[-160:] or "سبب غير معروف")

def run(cmd):
    out,code=actions.run_shell(cmd,timeout=30,max_out=2000)
    return json.dumps({"code":code,"output":out},ensure_ascii=False)
