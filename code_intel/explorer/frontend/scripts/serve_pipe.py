"""Serve code-intel's real ``create_serve_app`` over stdin/stdout JSON lines, with no socket.

Used by ``replay.mjs``. Why a pipe and not a port: the replay must measure the app, not the network, and it must
run where binding a local port is not allowed (sandboxes, some CI runners). One JSON request per line in
(``{id, method, path, headers, body}``, body base64), one JSON response per line out.

usage: python serve_pipe.py <graph.db>
"""

from __future__ import annotations

import base64
import json
import sys
from pathlib import Path


def main() -> None:
    proto = sys.stdout
    sys.stdout = sys.stderr  # anything the app prints must not corrupt the protocol stream
    from starlette.testclient import TestClient

    from code_intel.explorer.app import create_serve_app

    app = create_serve_app(Path(sys.argv[1]))
    with TestClient(app, base_url="http://localhost:8765") as client:
        proto.write(json.dumps({"ready": True}) + "\n")
        proto.flush()
        for line in sys.stdin:
            req = json.loads(line)
            body = base64.b64decode(req.get("body") or "")
            headers = {k: v for k, v in (req.get("headers") or {}).items() if k.lower() in ("content-type", "accept")}
            r = client.request(req["method"], req["path"], content=body or None, headers=headers)
            out = {"id": req["id"], "status": r.status_code, "body": base64.b64encode(r.content).decode()}
            proto.write(json.dumps(out) + "\n")
            proto.flush()


if __name__ == "__main__":
    main()
