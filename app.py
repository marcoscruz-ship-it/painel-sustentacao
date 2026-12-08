import base64
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from flask import Flask, jsonify, request, send_from_directory

app = Flask(__name__, static_folder=".")

DEFAULT_JQL = (
    'project in (13738) AND type IN (Incidente, Sustentação, "Estória com Bug", "Dúvidas e Perguntas") '
    'AND issuetype not in subTaskIssueTypes() ORDER BY created DESC'
)


def normalizar_jira_url(valor_bruto):
    bruto = (valor_bruto or "").strip().rstrip("/")
    if not bruto:
        bruto = "https://agrotis.atlassian.net"
    bruto = bruto.replace("[", "").replace("]", "")
    if not bruto.startswith("http://") and not bruto.startswith("https://"):
        bruto = "https://" + bruto
    parsed = urllib.parse.urlparse(bruto)
    if not parsed.netloc:
        raise ValueError(f"URL do Jira inválida: {valor_bruto}")
    return f"{parsed.scheme}://{parsed.netloc}"


@app.route("/")
def index():
    return send_from_directory(".", "painel-gerenciamento-agrotisfarm.html")


@app.route("/api/status")
def status():
    tem_env = bool(
        (os.environ.get("JIRA_URL") or "").strip()
        and (os.environ.get("JIRA_EMAIL") or "").strip()
        and (os.environ.get("JIRA_TOKEN") or "").strip()
    )
    try:
        jira_url = normalizar_jira_url(os.environ.get("JIRA_URL"))
    except Exception:
        jira_url = "https://agrotis.atlassian.net"

    return jsonify({
        "serverAuthConfigured": tem_env,
        "jiraUrl": jira_url,
        "jql": (os.environ.get("JIRA_JQL") or DEFAULT_JQL).strip(),
    })


@app.route("/api/jira", methods=["POST"])
def api_jira():
    body = request.get_json(silent=True) or {}

    email = (body.get("email") or os.environ.get("JIRA_EMAIL") or "").strip()
    token = (body.get("token") or os.environ.get("JIRA_TOKEN") or "").strip()
    jql = (body.get("jql") or os.environ.get("JIRA_JQL") or DEFAULT_JQL).strip()

    try:
        jira_url = normalizar_jira_url(body.get("url") or os.environ.get("JIRA_URL"))
    except Exception as e:
        return jsonify({"error": str(e)}), 400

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


@app.route("/api/ia", methods=["POST"])
def api_ia():
    api_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    if not api_key:
        return jsonify({"error": "GEMINI_API_KEY não configurada no servidor."}), 400

    body = request.get_json(silent=True) or {}
    pergunta = (body.get("pergunta") or "").strip()
    contexto = (body.get("contexto") or "").strip()
    resumo_exato = body.get("resumoExato") or {}
    historico = body.get("historico") or []
    chamados = body.get("chamados") or []

    if not chamados and not resumo_exato:
        return jsonify({"error": "Nenhum chamado filtrado para analisar."}), 400

    amostra = chamados[:140]
    linhas_chamados = []
    for item in amostra:
        assunto_ou_tipo = item.get("funcionalidade") or item.get("tipo") or item.get("assunto") or ""
        extra_roadmap = ""
        if item.get("sprint") or item.get("dataLimite"):
            extra_roadmap = f" | Sprint: {item.get('sprint', '-')} | Prazo: {item.get('dataLimite', '-')}"
        linhas_chamados.append(
            f"- {item.get('key', '')} | Mês: {item.get('mes', '')} ({item.get('criadaEm', '')}) | "
            f"Cliente: {item.get('cliente', '')} | Assunto/Tipo: {assunto_ou_tipo} | "
            f"Responsável: {item.get('responsavel', '')} | Relator: {item.get('relator', '')} | "
            f"Prioridade: {item.get('prioridade', '')} | Status: {item.get('status', '')} | "
            f"Origem: {item.get('origem', '')} | Idade: {item.get('idade', 0)}d{extra_roadmap} | "
            f"Resumo: {item.get('resumo', '')}"
        )

    instrucao_usuario = (
        pergunta
        if pergunta
        else (
            "Faça um diagnóstico objetivo com base nestes itens filtrados: "
            "1) Principais padrões/recorrências; 2) Clientes ou módulos/tipos em destaque; "
            "3) Pontos de atenção (ex.: itens abertos antigos/aging); 4) Ações práticas sugeridas."
        )
    )

    instrucao_sistema = (
        "Você é um analista de dados e operações de software do time Agrotis SEM. "
        "Responda sempre em português claro, objetivo e direto, mantendo o contexto da conversa anterior.\n"
        "REGRAS OBRIGATÓRIAS DE NÚMEROS E CÁLCULOS:\n"
        "1. Use `resumoExato` como fonte única da verdade para totais, contagens mensais (`porMes`, `porMesECategoria`, `porMesETipoIssue`, `porMesECliente`, `porMesEStatus`), clientes, responsáveis, status e prioridades — ele cobre 100% dos itens filtrados.\n"
        "2. Nunca diga que não há dados de um mês se esse mês aparecer em `resumoExato.porMes` ou nos cruzamentos mensais.\n"
        "3. Em comparações percentuais (ex.: setembro vs. outubro), mostre os valores exatos de cada período, a diferença absoluta e a variação percentual (`((novo - anterior) / anterior) * 100`), avisando se algum mês for `parcial: true`.\n"
        "4. Use `amostraChamados` apenas para citar exemplos reais (chaves, resumos, idades, responsáveis) e nunca como base de contagem total."
    )

    contents = []
    for turn in historico[-8:]:
        role = "model" if turn.get("role") == "assistant" else "user"
        txt = (turn.get("text") or "").strip()
        if txt:
            contents.append({"role": role, "parts": [{"text": txt[:4000]}]})

    total_filtrado = (
        resumo_exato.get("totalFiltrados")
        if isinstance(resumo_exato, dict) and resumo_exato.get("totalFiltrados") is not None
        else len(chamados)
    )
    resumo_json = json.dumps(resumo_exato, ensure_ascii=False) if resumo_exato else "{}"

    prompt_atual = (
        f"Contexto do filtro atual: {contexto}\n"
        f"Resumo exato (100% dos {total_filtrado} itens filtrados): {resumo_json}\n\n"
        f"Pedido atual: {instrucao_usuario}\n\n"
        f"Amostra detalhada ({len(amostra)} de {total_filtrado} filtrados):\n"
        + "\n".join(linhas_chamados)
    )
    contents.append({"role": "user", "parts": [{"text": prompt_atual}]})

    payload = {
        "systemInstruction": {"parts": [{"text": instrucao_sistema}]},
        "contents": contents,
        "generationConfig": {"temperature": 0.2},
    }

    modelo = (os.environ.get("GEMINI_MODEL") or "gemini-3.5-flash-lite").strip()
    endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{modelo}:generateContent"

    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=35) as resp:
            data = json.loads(resp.read().decode("utf-8"))

        candidatos = data.get("candidates") or []
        partes = (((candidatos[0] if candidatos else {}).get("content") or {}).get("parts") or [])
        texto_resposta = "".join(p.get("text", "") for p in partes if isinstance(p, dict)).strip()

        if not texto_resposta:
            return jsonify({"error": "A IA não retornou texto."}), 502

        return jsonify({"resposta": texto_resposta, "analisados": len(amostra)})
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        return jsonify({"error": f"Erro na API Gemini ({e.code}): {err_body}"}), e.code
    except Exception as e:
        return jsonify({"error": str(e)}), 500


if __name__ == "__main__":
    porta = int(os.environ.get("PORT", 8000))
    app.run(host="0.0.0.0", port=porta)