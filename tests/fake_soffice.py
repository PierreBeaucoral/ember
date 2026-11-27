"""A stand-in for LibreOffice's soffice as Ember runs it:
`soffice -env:UserInstallation=… --headless … --convert-to pdf --outdir DIR FILE`.
Writes a tiny valid one-page PDF named after FILE into DIR. FAKE_SOFFICE_LOG,
when set, gets one JSON line per run with the argv (cache tests). A file whose
bytes contain BROKEN fails like an unreadable deck (exit 1, no PDF).
"""
import json
import os
import sys

args = sys.argv[1:]
log = os.environ.get("FAKE_SOFFICE_LOG")
if log:
    with open(log, "a") as f:
        f.write(json.dumps(args) + "\n")
outdir, src = args[args.index("--outdir") + 1], args[-1]
with open(src, "rb") as f:
    if b"BROKEN" in f.read():
        sys.stderr.write("Error: source file could not be loaded\n")
        sys.exit(1)

objs = [b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 720 405] >>"]
out, offsets = b"%PDF-1.4\n", []
for i, o in enumerate(objs, 1):
    offsets.append(len(out))
    out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
xref = len(out)
out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
out += b"".join(b"%010d 00000 n \n" % x for x in offsets)
out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
os.makedirs(outdir, exist_ok=True)
with open(os.path.join(outdir, os.path.splitext(os.path.basename(src))[0] + ".pdf"), "wb") as f:
    f.write(out)
