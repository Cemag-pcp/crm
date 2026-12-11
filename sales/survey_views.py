"""Tela de respostas da pesquisa de satisfação.

A pesquisa é enviada ao cliente como https://vendascemag.onrender.com/pesquisa1/<numero>/<versao>
(app App-representantes). Cada opção marcada vira uma linha na tabela `respostas` do banco
configurado em DATABASES["pesquisa"]:

    respostas(id, contact_id = número do link, pergunta_id, resposta, submitted_at, versao)
    perguntas(id, texto, tipo, opcoes, versao)

O número do link é o Id do negócio no Ploomes ou, no link "automacao", o número que fica no
fim do título do negócio (ver _buscar_deals_ploomes). As linhas são agrupadas em uma linha por
número + versão, e enriquecidas com negócio / cliente / responsável vindos do Ploomes.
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


def _consultar_deals(filtro):
    """Consulta /Deals com o filtro OData dado; retorna a lista ou None se a chamada falhar."""
    params = {
        "$filter": filtro,
        "$select": "Id,Title,CreateDate",
        "$expand": "Contact($select=Name),Owner($select=Name)",
        "$orderby": "CreateDate desc",
    }
    try:
        resp = requests.get(PLOOMES_DEALS_URL, headers=_ploomes_headers(), params=params, timeout=30)
        resp.raise_for_status()
        return resp.json().get("value", [])
    except (requests.RequestException, ValueError) as exc:
        logger.warning("Pesquisa: falha ao buscar deals no Ploomes: %s", exc)
        return None


def _info_deal(deal):
    return {
        "deal_ploomes": deal.get("Id"),
        "cliente": (deal.get("Contact") or {}).get("Name") or "",
        "titulo": deal.get("Title") or "",
        "responsavel": (deal.get("Owner") or {}).get("Name") or "",
    }


def _buscar_deals_ploomes(numeros):
    """Retorna {numero_do_link: {deal_ploomes, cliente, titulo, responsavel}} (com cache).

    O número do link da pesquisa pode ser:
      1. o Id do negócio no Ploomes (ex.: /pesquisa1/17422495/...), ou
      2. o número que fica no fim do título do negócio, como no link "automacao"
         (ex.: título "Dafonte-FortalezaCE - 99951189" -> /pesquisa1/99951189/automacao).
    Primeiro tenta pelo Id; o que não for encontrado é procurado pelo fim do título.
    Se mais de um negócio tiver o mesmo número no título, usa o mais recente.
    """
    agora = time.time()
    resultado = {}
    faltando = []
    for numero in numeros:
        cache = _deal_cache.get(numero)
        if cache and cache[0] > agora:
            if cache[1]:
                resultado[numero] = cache[1]
        else:
            faltando.append(numero)

    consultados = set()

    # 1) Pelo Id do negócio.
    for i in range(0, len(faltando), 40):
        lote = faltando[i:i + 40]
        deals = _consultar_deals(" or ".join(f"Id eq {int(n)}" for n in lote))
        if deals is None:
            continue
        consultados.update(lote)
        for deal in deals:
            resultado[deal["Id"]] = _info_deal(deal)

    # 2) Pelo número no fim do título. Só para números longos: um número curto
    #    (ex.: 23) bateria com o fim do título de muitos negócios sem relação.
    pelo_titulo = [n for n in faltando if n not in resultado and len(str(n)) >= 6]
    for i in range(0, len(pelo_titulo), 15):
        lote = pelo_titulo[i:i + 15]
        deals = _consultar_deals(" or ".join(f"endswith(Title,' {int(n)}')" for n in lote))
        if deals is None:
            consultados.difference_update(lote)
            continue
        for deal in deals:  # já vem do mais recente para o mais antigo
            titulo = (deal.get("Title") or "").rstrip()
            for n in lote:
                if n not in resultado and titulo.endswith(f" {n}"):
                    resultado[n] = _info_deal(deal)

    # Guarda no cache também os não encontrados, para não consultar de novo a
    # cada carregamento. Falhas de chamada não entram, para tentar de novo depois.
    for numero in faltando:
        if numero in resultado:
            _deal_cache[numero] = (agora + _DEAL_CACHE_TTL, resultado[numero])
        elif numero in consultados:
            _deal_cache[numero] = (agora + _DEAL_CACHE_TTL, {})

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
            "deal_ploomes": info.get("deal_ploomes"),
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
            if termo in _normalizar(
                f'{r["deal_id"]} {r["deal_ploomes"] or ""} {r["cliente"]} {r["titulo"]} {r["responsavel"]}'
            )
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
        ["Nº do link", "Id negócio Ploomes", "Cliente", "Negócio", "Responsável", "Versão", "Data da resposta"]
        + [c["texto"] for c in colunas]
    )
    for r in registros:
        writer.writerow(
            [
                r["deal_id"],
                r["deal_ploomes"] or "",
                r["cliente"],
                r["titulo"],
                r["responsavel"],
                r["versao"],
                r["data"].strftime("%d/%m/%Y %H:%M") if r["data"] else "",
            ]
            + r["valores"]
        )
    return response
