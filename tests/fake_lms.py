#!/usr/bin/env python3
"""A stand-in for LM Studio's `lms` CLI: ps --json, load, server status/start, get -y.
State in $FAKE_LMS_STATE (JSON: {"server": bool, "loaded": [ids], "calls": [[args]]})."""
import json
import os
import sys

path = os.environ["FAKE_LMS_STATE"]
st = json.load(open(path)) if os.path.exists(path) else {"server": True, "loaded": [], "calls": []}
args = sys.argv[1:]
st["calls"].append(args)
code = 0
if args[:1] == ["ps"]:
    print(json.dumps([{"modelKey": m, "identifier": m} for m in st["loaded"]]))
elif args[:2] == ["server", "start"]:
    st["server"] = True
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
    print("Downloading 50%")
    print("Downloading 100%")
    print("Download completed.")
json.dump(st, open(path, "w"))
sys.exit(code)
