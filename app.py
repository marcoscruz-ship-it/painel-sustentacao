import base64
import json
import os
import urllib.parse
import urllib.request
from flask import Flask, jsonify, request, send_from_directory

app = Flask(__name__, static_folder=".")

DEFAULT_JQL = (
    'project in (13738) AND type IN (Incidente, Sustentação, "Estória com Bug", "Dúvidas e Perguntas") '
    'AND issuetype not in subTaskIssueTypes() ORDER BY created DESC'
)


@app.route("/")
def index():
    return send_from_directory(".", "painel-sustentacao.html")


@app.route("/api/status")
def status():
    tem_env = bool(
        (os.environ.get("JIRA_URL") or "").strip()
        and (os.environ.get("JIRA_EMAIL") or "").strip()
        and (os.environ.get("JIRA_TOKEN") or "").strip()
    )
    return jsonify({
        "serverAuthConfigured": tem_env,
        "jiraUrl": (os.environ.get("JIRA_URL") or "https://agrotis.atlassian.net").strip().rstrip("/"),
        "jql": (os.environ.get("JIRA_JQL") or DEFAULT_JQL).strip(),
    })


@app.route("/api/jira", methods=["POST"])
def api_jira():
    body = request.get_json(silent=True) or {}

    jira_url = (body.get("url") or os.environ.get("JIRA_URL") or "https://agrotis.atlassian.net").strip().rstrip("/")
    email = (body.get("email") or os.environ.get("JIRA_EMAIL") or "").strip()
    token = (body.get("token") or os.environ.get("JIRA_TOKEN") or "").strip()
    jql = (body.get("jql") or os.environ.get("JIRA_JQL") or DEFAULT_JQL).strip()

    if not jira_url or not email or not token:
        return jsonify({"error": "Credenciais do Jira não configuradas no servidor nem no navegador."}), 400

    auth_raw = f"{email}:{token}".encode("utf-8")
    auth_b64 = base64.b64encode(auth_raw).decode("ascii")
    headers = {
        "Authorization": f"Basic {auth_b64}",
        "Accept": "application/json",
    }

    todas_issues = []
    next_page_token = None
    max_paginas = 20

    try:
        for _ in range(max_paginas):
            query = {
                "jql": jql,
                "maxResults": 100,
                "fields": "*all",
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

        return jsonify({"issues": todas_issues, "total": len(todas_issues)})
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        return jsonify({"error": f"Erro {e.code}: {err_body}"}), e.code
    except Exception as e:
        return jsonify({"error": str(e)}), 500


if __name__ == "__main__":
    porta = int(os.environ.get("PORT", 8000))
    app.run(host="0.0.0.0", port=porta)