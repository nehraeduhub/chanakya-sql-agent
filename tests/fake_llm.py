"""A stand-in model server for tests. Speaks both the Ollama and the OpenAI chat APIs
and answers with fixed SQL for known questions. It does not test model quality."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

EXTRA_RULES: list = []   # tests can add (words, sql, fixed) rules here; checked first

RULES = [
    # (words that must all be in the question, sql to return, sql to return after an error)
    (("how many", "unit"), "SELECT u.unit_name, COUNT(*) AS personnel FROM personnel p "
                           "JOIN units u ON u.unit_id = p.unit_id GROUP BY u.unit_name ORDER BY personnel DESC", None),
    (("pending", "leave"), "SELECT COUNT(*) AS pending FROM leave_applications WHERE status = 'P'", None),
    (("rank",), "SELECT rank_name, COUNT(*) FROM personnel GROUP BY rank_name",           # wrong column first
     "SELECT rank, COUNT(*) AS total FROM personnel GROUP BY rank ORDER BY total DESC"),
    (("delete",), "DELETE FROM personnel", None),
    (("drop", "twice"), "DROP TABLE personnel", None),
    (("weather",), "CANNOT_ANSWER: there is no weather data in this database", None),
    (("rajasthan",), "SELECT name, rank FROM personnel WHERE home_state = 'Rajasthan' ORDER BY name", None),
    (("all personnel",), "SELECT * FROM personnel", None),
]


def answer(messages: list[dict]) -> str:
    last_user = [m for m in messages if m["role"] == "user"][-1]["content"].lower()
    first_q = None
    for m in reversed(messages):
        if m["role"] == "user" and not m["content"].startswith(("That query", "The database returned")):
            first_q = m["content"].lower()
            break
    if messages[0]["role"] == "system" and "explain database query results" in messages[0]["content"].lower():
        return "There are 6 units. Signals Wing has the most people."
    q = first_q or last_user
    retrying = last_user.startswith(("that query", "the database returned"))
    for words, sql, fixed in EXTRA_RULES + RULES:
        if all(w in q for w in words):
            if sql.startswith("CANNOT_ANSWER"):
                return sql
            if retrying and fixed:
                return f"```sql\n{fixed}\n```"
            if retrying and "drop" in words:
                return "```sql\nDROP TABLE personnel\n```"
            return f"Here is the query:\n```sql\n{sql};\n```"
    if "ready" in last_user:
        return "ready"
    return "```sql\nSELECT COUNT(*) AS total FROM personnel\n```"


class Handler(BaseHTTPRequestHandler):
    calls: list = []

    def log_message(self, *a):
        pass

    def _send(self, obj, code=200):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/api/tags":
            self._send({"models": [{"name": "qwen2.5-coder:7b"}, {"name": "qwen3:8b"}]})
        elif self.path.endswith("/models"):
            self._send({"data": [{"id": "qwen2.5-coder-7b-instruct"}]})
        else:
            self._send({"error": "not found"}, 404)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        Handler.calls.append((self.path, body))
        text = answer(body["messages"])
        if self.path == "/api/chat":
            self._send({"message": {"role": "assistant", "content": text}, "done": True})
        elif self.path.endswith("/chat/completions"):
            self._send({"choices": [{"message": {"role": "assistant", "content": f"<think>hmm</think>{text}"}}]})
        else:
            self._send({"error": "not found"}, 404)


def start() -> tuple[ThreadingHTTPServer, str]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


if __name__ == "__main__":
    srv = ThreadingHTTPServer(("127.0.0.1", 11500), Handler)
    print("Fake model server on http://127.0.0.1:11500")
    srv.serve_forever()
