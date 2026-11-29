"""Look for AI provider keys you already have on this computer (environment variables and .env
files in your project folders). Prints where each was found and its length - never the value.
With --import, stores them in Windows Credential Manager for JARVIS.
Run: python tests/find_keys.py [--import]"""
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from jarvis import secrets  # noqa: E402

NAMES = {
    "gemini": ["GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENERATIVE_AI_API_KEY", "GOOGLE_AI_API_KEY", "GENAI_API_KEY"],
    "openrouter": ["OPENROUTER_API_KEY", "OPEN_ROUTER_API_KEY"],
    "cerebras": ["CEREBRAS_API_KEY"],
    "groq": ["GROQ_API_KEY"],
}
SHAPE = {"gemini": r"AIza[0-9A-Za-z_\-]{30,}", "openrouter": r"sk-or-[0-9A-Za-z_\-]{20,}",
         "cerebras": r"csk-[0-9A-Za-z_\-]{20,}", "groq": r"gsk_[0-9A-Za-z]{30,}"}
SKIP = {"node_modules", "appdata", ".git", "venv", ".venv", "__pycache__", "windows", "program files",
        "program files (x86)", "programdata", "$recycle.bin", "site-packages", "games", "epic games"}
ROOTS = [os.path.expanduser("~"), "D:\\"]


def env_files():
    for root in ROOTS:
        base_depth = root.rstrip("\\").count("\\")
        for dirpath, dirs, files in os.walk(root):
            depth = dirpath.rstrip("\\").count("\\") - base_depth
            dirs[:] = [d for d in dirs if d.lower() not in SKIP and not d.startswith("$")] if depth < 5 else []
            for f in files:
                low = f.lower()
                if low == ".env" or low.startswith(".env.") or low.endswith(".env") or low in ("secrets.toml", "config.env"):
                    yield os.path.join(dirpath, f)


def main():
    found = {}
    for provider, names in NAMES.items():
        for n in names:
            v = os.environ.get(n, "").strip().strip('"').strip("'")
            if v and re.fullmatch(SHAPE[provider], v):
                found.setdefault(provider, []).append((f"environment variable {n}", v))
    for path in env_files():
        try:
            if os.path.getsize(path) > 200_000:
                continue
            text = open(path, encoding="utf-8", errors="replace").read()
        except OSError:
            continue
        for provider, names in NAMES.items():
            for n in names:
                m = re.search(rf"^\s*(?:export\s+)?{n}\s*=\s*[\"']?([^\s\"'#]+)", text, re.M)
                if m and re.fullmatch(SHAPE[provider], m.group(1)):
                    found.setdefault(provider, []).append((f"{path} ({n})", m.group(1)))
    for provider in ("cerebras", "gemini", "openrouter", "groq"):
        hits = found.get(provider, [])
        stored = secrets.has_secret(f"ai/{provider}")
        print(f"{provider:11} already in JARVIS: {stored} | found on disk: {len(hits)}")
        for where, value in hits[:6]:
            print(f"     - {where}  [{len(value)} chars]")
        if "--import" in sys.argv and hits and not stored:
            secrets.set_secret(f"ai/{provider}", hits[0][1])
            print(f"     imported from: {hits[0][0]}")


if __name__ == "__main__":
    main()
