"""Fault proxy for the isolated recovery demo."""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socket import SHUT_RDWR
from urllib.request import Request, urlopen


class DropProviderReply(BaseHTTPRequestHandler):
    def do_PUT(self) -> None:
        body = self.rfile.read(int(self.headers["Content-Length"]))
        request = Request(
            "http://simulator:8001" + self.path,
            data=body,
            method="PUT",
            headers={"Content-Type": "application/json"},
        )
        with urlopen(request, timeout=4) as upstream:
            result = json.load(upstream)
        if result["status"] != "SUCCEEDED":
            self.send_error(502, "Expected a committed payout")
            return
        print(f"provider_reply_dropped {result['refund_id']}", flush=True)
        self.close_connection = True
        self.connection.shutdown(SHUT_RDWR)

    def do_GET(self) -> None:
        if self.path == "/healthz":
            self.send_response(200)
            self.end_headers()
            return
        self.send_error(503, "Status lookup temporarily unavailable during the demo fault")


if __name__ == "__main__":
    with ThreadingHTTPServer(("0.0.0.0", 8010), DropProviderReply) as server:
        server.serve_forever()
