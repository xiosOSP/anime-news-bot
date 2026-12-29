"""One-off idle entry point for a NEW, empty deployment. No Telegram requests.
Switch back to the production branch only after an operator verifies RESTORED.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import time
import zipfile

def log(*args):
    print("MIGRATION", *args, flush=True)

def probe():
    import requests
    from llm_protocol import LLM_PRESETS
    try:
        model = os.environ["GEMINI_MODEL"]
        r = requests.post(LLM_PRESETS["gemini"][0].rstrip("/") + "/chat/completions",
                          headers={"Authorization": "Bearer " + os.environ["GEMINI_API_KEY"]},
                          json={"model": model, "max_tokens": 64,
                                "messages": [{"role":"user", "content":"Reply with OK."}]},
                          timeout=20, allow_redirects=False)
        log("Gemini HTTP", r.status_code)
        if r.status_code != 200:
            log("regional rejection", "location is not supported" in r.text.lower())
            return False
        return bool(r.json()["choices"][0]["message"]["content"].strip())
    except Exception as exc:
        log("probe", type(exc).__name__)
        return False

def restore(root, package, live):
    digest = hashlib.sha256(package.read_bytes()).hexdigest()
    if digest != package.stem.split("-")[-1]:
        raise ValueError("checksum")
    contents = {}
    with zipfile.ZipFile(package) as z:
        if sum(i.file_size for i in z.infolist()) > 128*1024**2:
            raise ValueError("size")
        for i in z.infolist():
            name = i.filename
            if name in contents or not re.fullmatch(r"[a-zA-Z0-9_]+\.json|sent_links\.json\.lastgood|(?:bot\.log|bot_events\.jsonl|admin_audit\.jsonl)(?:\.\d+)?|crash_trace\.log",name):
                raise ValueError("name")
            data = z.read(i)
            if name.endswith((".json", ".lastgood")):
                json.loads(data)
            contents[name] = data
    needed = {"bot_settings.json","chat_moderation.json","scheduled_posts.json","pending_posts.json","sent_links.json","post_queue.json"}
    if not needed <= contents.keys():
        raise ValueError("incomplete")
    log("VERIFIED", len(contents), digest[:12])
    if package.name.startswith("check-"):
        return
    if not live:
        raise ValueError("probe")
    for name in contents:
        if (root/name).exists() or (root/name).is_symlink():
            raise FileExistsError(name)
    for name, data in contents.items():
        dest = root/name
        with dest.open("xb") as f:
            f.write(data)
        if dest.read_bytes() != data:
            raise IOError(name)
    health = root/"llm_key_health.json"
    if health.exists():
        state = json.loads(health.read_bytes())
        if state.get("slots", {}).pop("extra_gemini", None) is not None:
            tmp = root/".migration-health"
            with tmp.open("x") as f:
                json.dump(state, f)
            tmp.replace(health)
            log("Cleared previous Gemini rejection after successful live probe")
    log("RESTORED", len(contents), digest[:12])

def main():
    os.umask(0o077)
    log("IDLE - polling disabled")
    root = Path(os.environ["DATA_DIR"])
    if root != Path("/app/data"):
        raise ValueError("DATA_DIR")
    root.mkdir(exist_ok=True)
    live = probe()
    log("Gemini nonempty reply", live)
    from moderation_media import ensure_rating_models
    import threading
    def models():
        result = ensure_rating_models(root/"models")
        log("Verified moderation models", isinstance(result,tuple) and len(result)==2)
    threading.Thread(target=models,daemon=True).start()
    seen = set()
    while True:
        for p in root.glob("*.zip"):
            if not re.fullmatch(r"(?:check|restore)-[0-9a-f]{64}\.zip",p.name) or p.is_symlink():
                continue
            stat = p.stat()
            key = p.name, stat.st_mtime_ns, stat.st_size
            if key in seen or time.time()-stat.st_mtime < 2 or stat.st_size > 64*1024**2:
                continue
            seen.add(key)
            try:
                restore(root,p,live)
                p.unlink()
            except Exception as e:
                log("Package rejected",type(e).__name__)
        time.sleep(2)

if __name__ == "__main__":
    main()
