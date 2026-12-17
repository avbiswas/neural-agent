#!/usr/bin/env python3
"""UserPromptSubmit hook: while jobs run, tell the agent which, before it reads
each message. Prints nothing when none are running, or when the harness can't
be reached. Not in a job itself (its prompts start with "[Job #")."""
import json
import os
import sys
import urllib.request

try:
    prompt = json.load(sys.stdin).get("prompt", "")
except ValueError:
    prompt = ""
if isinstance(prompt, str) and prompt.startswith("[Job #"):
    sys.exit(0)
try:
    with urllib.request.urlopen(os.environ.get("JOBS_URL", "http://127.0.0.1:8001/jobs"), timeout=3) as page:
        text = page.read().decode()
except OSError:
    sys.exit(0)
if text.strip():
    print(text)
