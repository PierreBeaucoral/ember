#!/usr/bin/env python3
"""A stand-in for LM Studio's `lms` CLI: ls/ps --json, load, unload, server status/start/stop, get -y.
State in $FAKE_LMS_STATE (JSON: {"server": bool, "loaded": [ids], "downloaded": [{modelKey, sizeBytes}],
"calls": [[args]]}). Nothing is downloaded unless a test puts it in "downloaded"."""
import json
import os
import sys
import time

path = os.environ["FAKE_LMS_STATE"]
st = json.load(open(path)) if os.path.exists(path) else {"server": True, "loaded": [], "calls": []}
args = sys.argv[1:]
st["calls"].append(args)
code = 0
if args[:1] == ["ps"]:
    print(json.dumps([{"modelKey": m, "identifier": m} for m in st["loaded"]]))
elif args[:1] == ["ls"]:
    print(json.dumps([{"type": "llm", **m} for m in st.get("downloaded", [])]))
elif args[:2] == ["server", "status"]:
    print(json.dumps({"running": st["server"], "port": 1234} if st["server"] else {"running": False}))
elif args[:2] == ["server", "start"]:
    st["server"] = True
elif args[:2] == ["server", "stop"]:
    st["server"] = False
elif args[:1] == ["unload"]:
    if args[1] in st["loaded"]:
        st["loaded"].remove(args[1])
    else:
        print(f"Error: no loaded model matches {args[1]}", file=sys.stderr)
        code = 1
elif args[:1] == ["load"]:
    if "--auto" in args and os.environ.get("FAKE_LMS_NO_AUTO"):
        print("Error: This option is only available when using Bionic.", file=sys.stderr)
        code = 1
    elif args[1] == "missing/model":
        print("Error: no model matches missing/model", file=sys.stderr)
        code = 1
    else:
        st["loaded"].append(args[1])
elif args[:1] == ["get"]:
    print("Searching for models with the term", args[1])
    print("Downloading 50%", flush=True)
    time.sleep(st.get("get_delay", 0))          # a test that watches the progress bar slows it down
    print("Downloading 100%")
    print("Download completed.")
json.dump(st, open(path, "w"))
sys.exit(code)
