import json
import urllib.parse
import urllib.request
import base64
from http.server import HTTPServer, SimpleHTTPRequestHandler

class ProxyHandler(SimpleHTTPRequestHandler):
    def do_POST(self):
        if self.path != "/api/jira":
            self.send_response(404)
            self.end_headers()
            return

        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length).decode("utf-8"))

        jira_url = body["url"].rstrip("/")
        email = body["email"]
        token = body["token"]
        jql = body.get("jql") or 'project in (13738) AND type IN (Incidente, Sustentação, "Estória com Bug", "Dúvidas e Perguntas") AND issuetype not in subTaskIssueTypes() ORDER BY created DESC'

        auth_raw = f"{email}:{token}".encode("utf-8")
        auth_b64 = base64.b64encode(auth_raw).decode("ascii")
        headers = {
            "Authorization": f"Basic {auth_b64}",
            "Accept": "application/json"
        }

        todas_issues = []
        next_page_token = None
        max_paginas = 20

        try:
            for _ in range(max_paginas):
                query = {
                    "jql": jql,
                    "maxResults": 100,
                    "fields": "*all"
                }
                if next_page_token:
                    query["nextPageToken"] = next_page_token

                req_url = f"{jira_url}/rest/api/3/search/jql?{urllib.parse.urlencode(query)}"
                req = urllib.request.Request(req_url, headers=headers, method="GET")

                with urllib.request.urlopen(req, timeout=25) as resp:
                    data = json.loads(resp.read().decode("utf-8"))

                lote = data.get("issues") or []
                todas_issues.extend(lote)

                next_page_token = data.get("nextPageToken")
                if not next_page_token or not lote:
                    break

            resultado = json.dumps({"issues": todas_issues, "total": len(todas_issues)}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(resultado)
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="replace")
            self.send_response(e.code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps({"error": f"Erro {e.code}: {err_body}"}).encode("utf-8"))
        except Exception as e:
            self.send_response(500)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps({"error": str(e)}).encode("utf-8"))

if __name__ == "__main__":
    print("A correr em http://localhost:8000/painel-sustentacao.html", flush=True)
    HTTPServer(("localhost", 8000), ProxyHandler).serve_forever()