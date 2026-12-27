"""Runs on the machine of a worker's daemon (`python3 -I - <json>`, sent by adapter.py). coderplex holds a session's
messages once the user has written there. This types one line from the boss into that agent's input, unless something is
in the input already (the user's draft, or a permission prompt), and prints what the user wrote there since the hold.

In: {"sid", "pane" ("agent-1:claude"), "line"}. Out: {"typed", "why", "user": [{"at", "text"}]}.
"""
import glob
import json
import os
import re
import subprocess
import sys
import time

SYSTEM = ("<", "[coderplex msg", "[Earlier usage-limit", "This session is being continued", "From the boss", "Your claude.ai usage limit")


def in_box(screen):
    """What is typed in the input box, '' when empty or only a dim suggestion, None when no box is seen."""
    rows = [r for r in screen.split("\n") if "❯" in re.sub(r"\x1b\[[0-9;]*m", "", r)[:4]]
    if not rows:
        return None
    text = re.sub(r"\x1b\[(?:[0-9;]*;)?2m.*?(?=\x1b\[(?:0|22|39)?m|$)", "", rows[-1].split("❯", 1)[1])
    return re.sub(r"\x1b\[[0-9;]*m", "", text).replace("\xa0", " ").strip()


def user_words(path, since):
    """The user's own prompts in a Claude transcript from epoch second *since* on, oldest first."""
    out, seen = [], set()
    for line in open(path, errors="replace"):
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if d.get("type") == "queue-operation" and d.get("operation") == "enqueue":
            text = d.get("content") or ""
        elif d.get("type") == "user" and not d.get("isMeta") and not d.get("isCompactSummary") and not d.get("isSidechain"):
            c = (d.get("message") or {}).get("content")
            text = c if isinstance(c, str) else " ".join(x.get("text", "") for x in c or [] if isinstance(x, dict) and x.get("type") == "text")
        else:
            continue
        text, at = text.strip() if isinstance(text, str) else "", (d.get("timestamp") or "")[:19]
        if text and not text.startswith(SYSTEM) and text not in seen and at >= time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(since)):
            seen.add(text)
            out.append({"at": at + "Z", "text": text[:600]})
    return out


def tmux(*args):
    return subprocess.run(["tmux", *args], capture_output=True, text=True, timeout=10)


def main(a):
    home = os.path.expanduser("~")
    since = 0
    for p in glob.glob(f"{home}/.coderplex/messages/{a['sid']}/state.json") + glob.glob(f"{home}/.coderplex/*/messages/{a['sid']}/state.json"):
        since = json.load(open(p)).get("panes", {}).get(a["pane"], {}).get("at", 0) / 1000
    logs = sorted(glob.glob(f"{home}/.claude/projects/*{a['sid']}*/*.jsonl"), key=os.path.getmtime)
    out = {"typed": False, "why": "", "user": user_words(logs[-1], since - 60) if logs and since else []}
    pane = f"coderplex-{a['sid']}-tab-{a['pane'].replace(':', '-')}"
    box = in_box(tmux("capture-pane", "-p", "-e", "-t", pane).stdout)
    if box is None:
        out["why"] = "no input box on its screen"
    elif box:
        out["why"] = "something is in its input: the user's draft or a question"
    else:
        tmux("send-keys", "-t", pane, "-l", a["line"])
        time.sleep(0.4)
        tmux("send-keys", "-t", pane, "Enter")
        time.sleep(1.5)
        left = in_box(tmux("capture-pane", "-p", "-e", "-t", pane).stdout)
        out["typed"] = not (left or "").startswith("From the boss")
        out["why"] = "" if out["typed"] else "typed, but still in its input"
    return out


if __name__ == "__main__":
    print(json.dumps(main(json.loads(sys.argv[1]))))
