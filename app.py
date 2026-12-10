import base64
import hashlib
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from flask import Flask, jsonify, request, send_from_directory

app = Flask(__name__, static_folder=".")

DEFAULT_JQL = (
    'project in (13738) AND type IN (Incidente, Sustentação, "Estória com Bug", "Dúvidas e Perguntas") '
    'AND issuetype not in subTaskIssueTypes() ORDER BY created DESC'
)

CAMPOS_JIRA = [
    "summary",
    "status",
    "issuetype",
    "priority",
    "created",
    "updated",
    "resolutiondate",
    "assignee",
    "reporter",
    "parent",
    "project",
    "labels",
    "components",
    "customfield_10021",
    "customfield_10020",
    "customfield_10016",
    "duedate",
    "customfield_11737",
    "customfield_12917",
    "customfield_11501",
]

CACHE_TTL_SEGUNDOS = 600
STALE_WHILE_REVALIDATE_SEGUNDOS = 1800
_CACHE_LOCK = threading.Lock()
_CACHE_RESPOSTAS = {}
_REFRESH_EM_ANDAMENTO = set()
_HTTP_POOL = urllib.request.build_opener()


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


def formatar_horas_minutos(segundos):
    try:
        total_min = max(0, int(round((segundos or 0) / 60)))
    except (TypeError, ValueError):
        total_min = 0
    if total_min == 0:
        return "-"
    horas, minutos = divmod(total_min, 60)
    if horas > 0 and minutos > 0:
        return f"{horas}h {minutos}m"
    if horas > 0:
        return f"{horas}h"
    return f"{minutos}m"


def _chave_cache(jira_url, email, jql, clockwork_token):
    bruto = f"{jira_url}|{email}|{jql}|{bool(clockwork_token)}"
    return hashlib.sha256(bruto.encode("utf-8")).hexdigest()


def _obter_cache_estado(chave):
    agora = time.time()
    with _CACHE_LOCK:
        entrada = _CACHE_RESPOSTAS.get(chave)
        if not entrada:
            return None, "miss"
        idade = agora - entrada["timestamp"]
        if idade <= CACHE_TTL_SEGUNDOS:
            return entrada["payload"], "fresh"
        if idade <= STALE_WHILE_REVALIDATE_SEGUNDOS:
            return entrada["payload"], "stale"
        del _CACHE_RESPOSTAS[chave]
        return None, "miss"


def _salvar_cache(chave, payload):
    with _CACHE_LOCK:
        if len(_CACHE_RESPOSTAS) > 50:
            mais_antigas = sorted(_CACHE_RESPOSTAS.items(), key=lambda item: item[1]["timestamp"])
            for k, _ in mais_antigas[:20]:
                del _CACHE_RESPOSTAS[k]
        _CACHE_RESPOSTAS[chave] = {
            "timestamp": time.time(),
            "payload": payload,
        }


def _chamar_search_jql(jira_url, headers, jql, next_page_token=None, fields=None, max_results=100):
    payload = {
        "jql": jql,
        "maxResults": max_results,
    }
    if fields is not None:
        payload["fields"] = fields
    if next_page_token:
        payload["nextPageToken"] = next_page_token

    post_headers = dict(headers)
    post_headers["Content-Type"] = "application/json"

    req = urllib.request.Request(
        f"{jira_url}/rest/api/3/search/jql",
        data=json.dumps(payload).encode("utf-8"),
        headers=post_headers,
        method="POST",
    )
    with _HTTP_POOL.open(req, timeout=18) as resp:
        return json.loads(resp.read().decode("utf-8"))


def buscar_issues_jira(jira_url, headers, jql, max_paginas=8, fields=None):
    todas_issues = []
    next_page_token = None
    campos_alvo = fields if fields is not None else CAMPOS_JIRA

    for _ in range(max_paginas):
        data = _chamar_search_jql(
            jira_url,
            headers,
            jql,
            next_page_token=next_page_token,
            fields=campos_alvo,
            max_results=100,
        )

        lote = data.get("issues") or []
        todas_issues.extend(lote)

        next_page_token = data.get("nextPageToken")
        if data.get("isLast") is True or not next_page_token or not lote:
            break

    return todas_issues


def _buscar_lote_subtarefas(jira_url, headers, bloco):
    jql_sub = f"parent in ({','.join(bloco)}) ORDER BY created ASC"
    try:
        return buscar_issues_jira(
            jira_url,
            headers,
            jql_sub,
            max_paginas=10,
            fields=["summary", "status", "issuetype", "assignee", "parent"],
        )
    except Exception:
        return []


def buscar_subtarefas_por_pais(jira_url, headers, parent_keys):
    subtarefas = []
    if not parent_keys:
        return subtarefas

    lista_chaves = sorted({k.strip() for k in parent_keys if k and k.strip()})
    tamanho_lote = 75
    blocos = [lista_chaves[i : i + tamanho_lote] for i in range(0, len(lista_chaves), tamanho_lote)]

    max_workers = min(4, len(blocos)) or 1
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futuros = [pool.submit(_buscar_lote_subtarefas, jira_url, headers, bloco) for bloco in blocos]
        for fut in as_completed(futuros):
            subtarefas.extend(fut.result())

    return subtarefas


def extrair_segundos_worklog(wl):
    for campo in ("time_spent_seconds", "timeSpentSeconds", "seconds", "duration"):
        val = wl.get(campo)
        if val is not None:
            try:
                return max(0, int(float(val)))
            except (TypeError, ValueError):
                pass

    for campo in ("time_spent_minutes", "timeSpentMinutes", "minutes"):
        val = wl.get(campo)
        if val is not None:
            try:
                return max(0, int(round(float(val) * 60)))
            except (TypeError, ValueError):
                pass

    return 0


def extrair_chave_issue_worklog(wl):
    if isinstance(wl.get("issue"), dict) and wl["issue"].get("key"):
        return str(wl["issue"]["key"]).strip()
    for campo in ("issue_key", "issueKey", "key"):
        val = wl.get(campo)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def extrair_autor_worklog(wl):
    autor = wl.get("author")
    if isinstance(autor, dict):
        return (
            autor.get("displayName")
            or autor.get("display_name")
            or autor.get("name")
            or ""
        )
    if isinstance(autor, str) and autor.strip():
        return autor.strip()
    return wl.get("author_name") or wl.get("authorName") or ""


def _parsear_data_worklog(iniciado_str):
    if not iniciado_str:
        return None
    try:
        normalizado = iniciado_str.replace("Z", "+00:00")
        if len(normalizado) >= 5 and normalizado[-3] != ":" and (normalizado[-5] in ("+", "-")):
            normalizado = normalizado[:-2] + ":" + normalizado[-2:]
        dt_wl = datetime.fromisoformat(normalizado)
        if dt_wl.tzinfo is None:
            dt_wl = dt_wl.replace(tzinfo=timezone.utc)
        return dt_wl
    except ValueError:
        return None


def _buscar_worklogs_uma_issue(jira_url, headers, chave, corte_dt=None):
    itens = []
    start_at = 0

    while True:
        query = {
            "startAt": start_at,
            "maxResults": 1000,
        }
        url = f"{jira_url}/rest/api/3/issue/{urllib.parse.quote(chave)}/worklog?{urllib.parse.urlencode(query)}"
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with _HTTP_POOL.open(req, timeout=12) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except Exception:
            break

        lote = data.get("worklogs") or []
        if not lote:
            break

        for wl in lote:
            if corte_dt is not None:
                dt_wl = _parsear_data_worklog(wl.get("started") or wl.get("created") or "")
                if dt_wl is not None and dt_wl < corte_dt:
                    continue
            item_normalizado = dict(wl)
            item_normalizado["issue"] = {"key": chave}
            itens.append(item_normalizado)

        total = data.get("total")
        start_at += len(lote)
        if total is not None and start_at >= total:
            break
        if len(lote) < 1000:
            break

    return itens


def buscar_worklogs_por_issues_jira(jira_url, headers, issue_keys, dias=None):
    worklogs = []
    if not issue_keys:
        return worklogs

    corte_dt = None
    if dias is not None and dias > 0:
        corte_dt = datetime.now(timezone.utc) - timedelta(days=dias)

    chaves_unicas = sorted({k.strip() for k in issue_keys if k and k.strip()})
    max_workers = min(4, len(chaves_unicas)) or 1

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futuros = {
            pool.submit(_buscar_worklogs_uma_issue, jira_url, headers, chave, corte_dt): chave
            for chave in chaves_unicas
        }
        for fut in as_completed(futuros):
            try:
                worklogs.extend(fut.result())
            except Exception:
                pass

    return worklogs


def montar_mapa_tempo_subtarefas(issues_pai, subtarefas, worklogs):
    segundos_por_chave = defaultdict(int)
    autores_por_chave = defaultdict(set)

    for wl in worklogs or []:
        chave_issue = extrair_chave_issue_worklog(wl)
        if not chave_issue:
            continue
        segundos_por_chave[chave_issue] += extrair_segundos_worklog(wl)
        autor = extrair_autor_worklog(wl)
        if autor:
            autores_por_chave[chave_issue].add(autor)

    subtarefas_por_pai = defaultdict(list)
    for sub in subtarefas or []:
        campos = sub.get("fields") or {}
        chave_pai = ((campos.get("parent") or {}).get("key") or "").strip()
        if chave_pai:
            subtarefas_por_pai[chave_pai].append(sub)

    chaves_ja_vistas = {
        (s.get("key"), ((s.get("fields") or {}).get("parent") or {}).get("key"))
        for s in (subtarefas or [])
    }
    for it in issues_pai or []:
        campos = it.get("fields") or {}
        chave_pai = ((campos.get("parent") or {}).get("key") or "").strip()
        if chave_pai and (it.get("key"), chave_pai) not in chaves_ja_vistas:
            subtarefas_por_pai[chave_pai].append(it)

    resultado = {}
    for pai in issues_pai or []:
        chave_pai = pai.get("key")
        if not chave_pai:
            continue
        filhas = subtarefas_por_pai.get(chave_pai) or []
        total_seg = 0
        detalhes = []

        for sub in filhas:
            chave_sub = sub.get("key") or ""
            campos_sub = sub.get("fields") or {}
            tipo_sub = ((campos_sub.get("issuetype") or {}).get("name")) or "Subtarefa"
            resumo_sub = campos_sub.get("summary") or ""
            status_sub = ((campos_sub.get("status") or {}).get("name")) or "-"
            responsavel_sub = (
                ((campos_sub.get("assignee") or {}).get("displayName"))
                or (", ".join(sorted(autores_por_chave.get(chave_sub, set()))))
                or "Sem responsável"
            )
            seg_sub = segundos_por_chave.get(chave_sub, 0)
            total_seg += seg_sub

            detalhes.append({
                "key": chave_sub,
                "summary": resumo_sub,
                "type": tipo_sub,
                "status": status_sub,
                "assignee": responsavel_sub,
                "seconds": seg_sub,
                "formatted": formatar_horas_minutos(seg_sub),
            })

        detalhes.sort(key=lambda item: item["seconds"], reverse=True)
        resultado[chave_pai] = {
            "totalSeconds": total_seg,
            "totalFormatted": formatar_horas_minutos(total_seg),
            "subtaskCount": len(detalhes),
            "subtasks": detalhes,
        }

    return resultado


def _executar_busca_jira_completa(jira_url, headers, jql, dias_worklog, clockwork_token, incluir_worklogs=True):
    todas_issues = buscar_issues_jira(jira_url, headers, jql, max_paginas=8, fields=CAMPOS_JIRA)
    subtask_times = {}
    worklogs_lidos = 0

    if todas_issues:
        chaves_pais = [it.get("key") for it in todas_issues if it.get("key")]
        subtarefas = buscar_subtarefas_por_pais(jira_url, headers, chaves_pais)

        if incluir_worklogs:
            chaves_subtarefas = [s.get("key") for s in subtarefas if s.get("key")]
            worklogs = (
                buscar_worklogs_por_issues_jira(jira_url, headers, chaves_subtarefas, dias=dias_worklog)
                if chaves_subtarefas
                else []
            )
            worklogs_lidos = len(worklogs)
            subtask_times = montar_mapa_tempo_subtarefas(todas_issues, subtarefas, worklogs)
        else:
            subtask_times = montar_mapa_tempo_subtarefas(todas_issues, subtarefas, [])

    return {
        "issues": todas_issues,
        "total": len(todas_issues),
        "subtaskTimes": subtask_times,
        "clockworkConfigured": bool(clockwork_token),
        "worklogsCount": worklogs_lidos,
    }


def _agendar_refresh_background(chave_cache, jira_url, headers, jql, dias_worklog, clockwork_token, incluir_worklogs):
    with _CACHE_LOCK:
        if chave_cache in _REFRESH_EM_ANDAMENTO:
            return
        _REFRESH_EM_ANDAMENTO.add(chave_cache)

    def _worker():
        try:
            payload = _executar_busca_jira_completa(
                jira_url,
                headers,
                jql,
                dias_worklog,
                clockwork_token,
                incluir_worklogs=incluir_worklogs,
            )
            _salvar_cache(chave_cache, payload)
        except Exception:
            pass
        finally:
            with _CACHE_LOCK:
                _REFRESH_EM_ANDAMENTO.discard(chave_cache)

    threading.Thread(target=_worker, daemon=True).start()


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
        "clockworkConfigured": bool((os.environ.get("CLOCKWORK_API_TOKEN") or "").strip()),
        "jiraUrl": jira_url,
        "jql": (os.environ.get("JIRA_JQL") or DEFAULT_JQL).strip(),
    })


@app.route("/api/jira", methods=["POST"])
def api_jira():
    body = request.get_json(silent=True) or {}

    email = (body.get("email") or os.environ.get("JIRA_EMAIL") or "").strip()
    token = (body.get("token") or os.environ.get("JIRA_TOKEN") or "").strip()
    jql = (body.get("jql") or os.environ.get("JIRA_JQL") or DEFAULT_JQL).strip()
    clockwork_token = (body.get("clockworkToken") or os.environ.get("CLOCKWORK_API_TOKEN") or "").strip()
    forcar_atualizacao = bool(body.get("forceRefresh") or body.get("refresh"))
    incluir_worklogs = body.get("includeWorklogs", True) is not False

    raw_dias = body.get("worklogDays")
    if raw_dias is None or str(raw_dias).strip() == "":
        raw_dias = os.environ.get("WORKLOG_DAYS")

    if raw_dias is None or str(raw_dias).strip() == "":
        dias_worklog = None
    else:
        try:
            dias_int = int(raw_dias)
            dias_worklog = None if dias_int <= 0 else min(3650, dias_int)
        except (TypeError, ValueError):
            dias_worklog = None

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

    chave_cache = _chave_cache(
        jira_url,
        email,
        f"{jql}|dias={dias_worklog}|wl={int(incluir_worklogs)}",
        clockwork_token,
    )

    cached, estado_cache = _obter_cache_estado(chave_cache)
    if cached is not None and not forcar_atualizacao:
        if estado_cache == "stale":
            _agendar_refresh_background(
                chave_cache,
                jira_url,
                headers,
                jql,
                dias_worklog,
                clockwork_token,
                incluir_worklogs,
            )
        return jsonify(cached)

    try:
        payload = _executar_busca_jira_completa(
            jira_url,
            headers,
            jql,
            dias_worklog,
            clockwork_token,
            incluir_worklogs=incluir_worklogs,
        )
        _salvar_cache(chave_cache, payload)
        return jsonify(payload)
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
        tempo_sub = item.get("tempoSubtarefas") or "-"
        linhas_chamados.append(
            f"- {item.get('key', '')} | Mês: {item.get('mes', '')} ({item.get('criadaEm', '')}) | "
            f"Cliente: {item.get('cliente', '')} | Assunto/Tipo: {assunto_ou_tipo} | "
            f"Responsável: {item.get('responsavel', '')} | Relator: {item.get('relator', '')} | "
            f"Prioridade: {item.get('prioridade', '')} | Status: {item.get('status', '')} | "
            f"Origem: {item.get('origem', '')} | Tempo subtarefas: {tempo_sub} | "
            f"Idade: {item.get('idade', 0)}d{extra_roadmap} | Resumo: {item.get('resumo', '')}"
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

    modelo = (os.environ.get("GEMINI_MODEL") or "gemini-2.5-flash").strip()
    endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{modelo}:generateContent"

    max_tentativas = 3
    for tentativa in range(max_tentativas):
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
            with _HTTP_POOL.open(req, timeout=35) as resp:
                data = json.loads(resp.read().decode("utf-8"))

            candidatos = data.get("candidates") or []
            partes = (((candidatos[0] if candidatos else {}).get("content") or {}).get("parts") or [])
            texto_resposta = "".join(p.get("text", "") for p in partes if isinstance(p, dict)).strip()

            if not texto_resposta:
                return jsonify({"error": "A IA não retornou texto."}), 502

            return jsonify({"resposta": texto_resposta, "analisados": len(amostra)})
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="replace")
            if e.code == 503 and tentativa < max_tentativas - 1:
                time.sleep(1.5 * (tentativa + 1))
                continue
            return jsonify({"error": f"Erro na API Gemini ({e.code}): {err_body}"}), e.code
        except Exception as e:
            return jsonify({"error": str(e)}), 500


if __name__ == "__main__":
    porta = int(os.environ.get("PORT", 8000))
    app.run(host="0.0.0.0", port=porta)