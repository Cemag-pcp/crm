"""Tela de respostas da pesquisa de satisfação.

A pesquisa é enviada ao cliente como https://vendascemag.onrender.com/pesquisa1/<deal_id>/<versao>
(app App-representantes). Cada opção marcada vira uma linha na tabela `respostas` do banco
configurado em DATABASES["pesquisa"]:

    respostas(id, contact_id = deal id do Ploomes, pergunta_id, resposta, submitted_at, versao)
    perguntas(id, texto, tipo, opcoes, versao)

Aqui as linhas são agrupadas em uma linha por deal + versão, e o deal é enriquecido com
cliente / título / responsável vindos do Ploomes.
"""

import csv
import logging
import time
import unicodedata
from datetime import datetime, time as dtime

import requests
from django.db import connections
from django.http import HttpResponse
from django.shortcuts import redirect, render

from .views import _ploomes_headers

logger = logging.getLogger(__name__)

PLOOMES_DEALS_URL = "https://api2.ploomes.com/Deals"
_DEAL_CACHE_TTL = 30 * 60
_deal_cache = {}  # deal_id -> (expira_em, info)


def _is_admin(request):
    return request.session.get("owner_id") and request.session.get("profile_id") == 1


def _normalizar(texto):
    texto = unicodedata.normalize("NFKD", texto or "")
    texto = "".join(c for c in texto if not unicodedata.combining(c))
    return " ".join(texto.lower().split())


def _buscar_deals_ploomes(deal_ids):
    """Retorna {deal_id: {cliente, titulo, responsavel}} buscando no Ploomes em lotes (com cache)."""
    agora = time.time()
    resultado = {}
    faltando = []
    for deal_id in deal_ids:
        cache = _deal_cache.get(deal_id)
        if cache and cache[0] > agora:
            resultado[deal_id] = cache[1]
        else:
            faltando.append(deal_id)

    for i in range(0, len(faltando), 40):
        lote = faltando[i:i + 40]
        params = {
            "$filter": " or ".join(f"Id eq {int(d)}" for d in lote),
            "$select": "Id,Title",
            "$expand": "Contact($select=Name),Owner($select=Name)",
        }
        try:
            resp = requests.get(PLOOMES_DEALS_URL, headers=_ploomes_headers(), params=params, timeout=20)
            resp.raise_for_status()
            deals = resp.json().get("value", [])
        except (requests.RequestException, ValueError) as exc:
            logger.warning("Pesquisa: falha ao buscar deals no Ploomes: %s", exc)
            continue

        for deal in deals:
            info = {
                "cliente": (deal.get("Contact") or {}).get("Name") or "",
                "titulo": deal.get("Title") or "",
                "responsavel": (deal.get("Owner") or {}).get("Name") or "",
            }
            _deal_cache[deal["Id"]] = (agora + _DEAL_CACHE_TTL, info)
            resultado[deal["Id"]] = info

        # Ids que não existem no Ploomes também vão para o cache, para não
        # serem consultados de novo a cada carregamento da tela.
        for deal_id in lote:
            if deal_id not in resultado:
                _deal_cache[deal_id] = (agora + _DEAL_CACHE_TTL, {})

    return resultado


def _parse_data(valor):
    try:
        return datetime.strptime(valor, "%Y-%m-%d").date() if valor else None
    except ValueError:
        return None


def _filtros(request):
    return {
        "versao": (request.GET.get("versao") or "").strip(),
        "q": (request.GET.get("q") or "").strip(),
        "de": _parse_data(request.GET.get("de")),
        "ate": _parse_data(request.GET.get("ate")),
    }


def carregar_respostas(filtros):
    """Retorna (registros, colunas_perguntas, versoes)."""
    where, params = [], []
    if filtros["versao"]:
        where.append("r.versao = %s")
        params.append(filtros["versao"])
    if filtros["de"]:
        where.append("r.submitted_at >= %s")
        params.append(datetime.combine(filtros["de"], dtime.min))
    if filtros["ate"]:
        where.append("r.submitted_at <= %s")
        params.append(datetime.combine(filtros["ate"], dtime.max))

    sql = f"""
        SELECT r.contact_id, r.versao, r.submitted_at, r.pergunta_id, r.resposta,
               p.texto, p.tipo
        FROM respostas r
        LEFT JOIN perguntas p ON p.id = r.pergunta_id
        {"WHERE " + " AND ".join(where) if where else ""}
        ORDER BY r.contact_id, r.pergunta_id, r.id
    """
    with connections["pesquisa"].cursor() as cur:
        cur.execute(sql, params)
        linhas = cur.fetchall()
        cur.execute("SELECT DISTINCT versao FROM respostas WHERE versao IS NOT NULL ORDER BY versao")
        versoes = [r[0] for r in cur.fetchall()]
        cur.execute("SELECT id, texto FROM perguntas")
        perguntas = cur.fetchall()

    # As versões v1 e v2 têm perguntas iguais com ids diferentes: junta pelo texto.
    # A ordem da coluna é o menor id daquele texto em toda a tabela `perguntas`,
    # para que ela não mude conforme o filtro aplicado.
    ordem_por_texto = {}
    for pid, texto in perguntas:
        chave = _normalizar(texto)
        ordem_por_texto[chave] = min(ordem_por_texto.get(chave, pid), pid)

    colunas = {}  # chave normalizada -> {"chave", "texto", "ordem"}
    agrupado = {}
    for deal_id, versao, enviado_em, pergunta_id, resposta, texto, tipo in linhas:
        texto = texto or f"Pergunta {pergunta_id}"
        chave = _normalizar(texto)
        colunas.setdefault(chave, {
            "chave": chave,
            "texto": texto,
            "ordem": ordem_por_texto.get(chave, pergunta_id),
        })

        item = agrupado.setdefault((deal_id, versao), {
            "deal_id": deal_id,
            "versao": versao or "",
            "data": None,
            "respostas": {},
        })
        if enviado_em and (item["data"] is None or enviado_em < item["data"]):
            item["data"] = enviado_em
        if resposta:
            item["respostas"].setdefault(chave, []).append(resposta.strip())

    colunas_ordenadas = sorted(colunas.values(), key=lambda c: c["ordem"])
    deals = _buscar_deals_ploomes(sorted({deal_id for deal_id, _ in agrupado}))

    registros = []
    for item in agrupado.values():
        info = deals.get(item["deal_id"], {})
        item.update({
            "cliente": info.get("cliente", ""),
            "titulo": info.get("titulo", ""),
            "responsavel": info.get("responsavel", ""),
        })
        item["valores"] = ["; ".join(item["respostas"].get(c["chave"], [])) for c in colunas_ordenadas]
        registros.append(item)

    termo = _normalizar(filtros["q"])
    if termo:
        registros = [
            r for r in registros
            if termo in _normalizar(f'{r["deal_id"]} {r["cliente"]} {r["titulo"]} {r["responsavel"]}')
        ]

    registros.sort(key=lambda r: (r["data"] or datetime.min, r["deal_id"]), reverse=True)
    return registros, colunas_ordenadas, versoes


def survey_responses(request):
    if not request.session.get("owner_id"):
        return redirect("login")
    if not _is_admin(request):
        return render(request, "sales/survey_responses.html", {"forbidden": True}, status=403)

    filtros = _filtros(request)
    erro = None
    try:
        registros, colunas, versoes = carregar_respostas(filtros)
    except Exception as exc:  # banco da pesquisa fora do ar, credenciais, etc.
        logger.exception("Pesquisa: erro ao carregar respostas")
        registros, colunas, versoes, erro = [], [], [], str(exc)

    return render(request, "sales/survey_responses.html", {
        "registros": registros,
        "colunas": colunas,
        "versoes": versoes,
        "filtros": filtros,
        "query_string": request.GET.urlencode(),
        "erro": erro,
        "user_name": request.session.get("user_name", "Usuário"),
    })


def survey_responses_csv(request):
    if not _is_admin(request):
        return HttpResponse("Acesso negado.", status=403)

    filtros = _filtros(request)
    registros, colunas, _ = carregar_respostas(filtros)

    nome = f"pesquisa_satisfacao_{datetime.now():%Y%m%d_%H%M}.csv"
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{nome}"'
    response.write("﻿")  # BOM: Excel abre com acentuação correta

    writer = csv.writer(response, delimiter=";")
    writer.writerow(
        ["Deal ID", "Cliente", "Negócio", "Responsável", "Versão", "Data da resposta"]
        + [c["texto"] for c in colunas]
    )
    for r in registros:
        writer.writerow(
            [
                r["deal_id"],
                r["cliente"],
                r["titulo"],
                r["responsavel"],
                r["versao"],
                r["data"].strftime("%d/%m/%Y %H:%M") if r["data"] else "",
            ]
            + r["valores"]
        )
    return response
