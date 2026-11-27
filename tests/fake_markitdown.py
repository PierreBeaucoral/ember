"""A stand-in for MarkItDown's CLI as Ember runs it: `markitdown -x EXT` with
the file's bytes on stdin. Prints a heading, a word with an accent, an HTML tag
(must come out escaped) and a table. Bytes containing BROKEN fail like a bad
file. FAKE_MARKITDOWN_LOG, when set, gets one "x" per run (cache tests).
"""
import os
import sys

data = sys.stdin.buffer.read()
log = os.environ.get("FAKE_MARKITDOWN_LOG")
if log:
    with open(log, "a") as f:
        f.write("x")
if b"BROKEN" in data:
    sys.stderr.write("Traceback (most recent call last):\nValueError: not a zip file\n")
    sys.exit(1)
sys.stdout.buffer.write(("# Report " + sys.argv[2] + "\n\nCafé <img src=x onerror=alert(1)>\n\n"
                         "| Item | Cost |\n| --- | --- |\n| Coffee | 3 |\n").encode("utf-8"))
