"""Refresh fixtures/parse_cache (the doc-parser cache seed demo.py copies into every fresh world).

    docker exec <ctr> python scripts/smoke_hosted_demo.py --base http://127.0.0.1:7860 --token <T> --skip-crash
    docker exec <ctr> python scripts/capture_parse_cache.py /tmp/pc && docker cp <ctr>:/tmp/pc/. fixtures/parse_cache/

Run it with TERN_PARSE_CACHE=0 on the container so every parse is real. After a full smoke: copy the doc-parser cache (pointers + record blobs + EML attachment
blobs) out of /tmp/tern-demo/blobs into OUT, preserving the blob layout. `latest` pointers are not copied."""
import json, shutil, sys
from pathlib import Path
src, out = Path("/tmp/tern-demo/blobs"), Path(sys.argv[1])
def blob(aid):
    hx = aid.removeprefix("sha256:"); return Path(hx[:2]) / hx
n = 0
for ptr in (src / "_idx/doc_parser").glob("*/*"):
    if ptr.parent.name == "latest" or ".tmp" in ptr.name: continue
    rid = ptr.read_text().strip()
    rec = json.loads((src / blob(rid)).read_bytes())
    files = [ptr.relative_to(src), blob(rid)]
    for a in (rec.get("parsed") or {}).get("attachments") or []:
        files.append(blob(a["artifact_id"]))
    for f in files:
        (out / f).parent.mkdir(parents=True, exist_ok=True); shutil.copy2(src / f, out / f)
    n += 1
print("pointers", n)
