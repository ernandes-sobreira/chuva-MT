#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Chuva MT - atualização diária por município.

Fonte padrão: JAXA GSMaP v8 operational (NRT), resolução horária de 0,1 grau.
A página histórica continua usando CHIRPS. Este arquivo alimenta apenas a aba Diário / Agora.

Regras:
- autentica no Earth Engine com a mesma conta de serviço do fluxo mensal;
- considera o dia civil de Mato Grosso em UTC-4 (00:00–24:00 local = 04:00–04:00 UTC);
- só grava dias com as 24 horas distintas e dados válidos para todos os municípios;
- soma hourlyPrecipRate (mm/h) apenas em pixels com 24 horas válidas e calcula a média espacial por município;
- tenta preencher a janela recente de 365 dias, mantendo lacunas sem inventar dados;
- depois, acrescenta dias novos e recalcula os 14 dias mais recentes para incorporar revisões NRT;
- mantém uma janela móvel de até 400 dias no repositório.

Nenhum valor é estimado ou preenchido quando faltam imagens ou municípios.
"""
import datetime as dt
import json
import math
import os
import sys
import tempfile

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ARQ_MALHA = os.path.join(RAIZ, "dados", "municipios_mt.geojson")
ARQ_SAIDA = os.path.join(RAIZ, "dados", "diario.json")

COLECAO_PADRAO = "JAXA/GPM_L3/GSMaP/v8/operational"
BANDA_PADRAO = "hourlyPrecipRate"
ESCALA_M = 11132
FUSO_H = -4
DIAS_INICIAIS = 365
DIAS_RECALCULAR = 14
DIAS_MANTER = 400
LOTE_DIAS = 10


def log(msg):
    print(msg, flush=True)


def iniciar_ee():
    import ee
    chave = os.environ.get("EE_SERVICE_ACCOUNT_KEY", "").strip()
    if not chave:
        sys.exit("ERRO: defina o segredo EE_SERVICE_ACCOUNT_KEY com o JSON da chave da conta de serviço.")
    try:
        info = json.loads(chave)
    except json.JSONDecodeError:
        sys.exit("ERRO: EE_SERVICE_ACCOUNT_KEY não é um JSON válido.")
    projeto = os.environ.get("EE_PROJECT", "").strip() or info.get("project_id")
    cred = ee.ServiceAccountCredentials(info["client_email"], key_data=chave)
    ee.Initialize(cred, project=projeto)
    log("Earth Engine autenticado. Conta: %s | Projeto: %s" % (info["client_email"], projeto))
    return ee


def carregar_malha(ee):
    with open(ARQ_MALHA, encoding="utf-8") as f:
        gj = json.load(f)
    feats = []
    for ft in gj["features"]:
        feats.append({
            "type": "Feature",
            "geometry": ft["geometry"],
            "properties": {
                "CD_MUN": str(ft["properties"]["CD_MUN"]),
                "NM_MUN": ft["properties"]["NM_MUN"],
            },
        })
    if len(feats) != 142:
        sys.exit("ERRO: a malha deveria ter 142 municípios e tem %d." % len(feats))
    return feats, ee.FeatureCollection({"type": "FeatureCollection", "features": feats})


def utc_inicio_dia_local(d):
    h_utc = -FUSO_H
    return dt.datetime(d.year, d.month, d.day, h_utc, 0, tzinfo=dt.timezone.utc)


def iso_utc(x):
    return x.isoformat().replace("+00:00", "Z")


def colecao_dia(ee, colecao, d):
    ini = utc_inicio_dia_local(d)
    fim = ini + dt.timedelta(days=1)
    return ee.ImageCollection(colecao).filterDate(iso_utc(ini), iso_utc(fim))


def ultimo_instante(ee, colecao):
    ms = ee.ImageCollection(colecao).aggregate_max("system:time_start").getInfo()
    if ms is None:
        return None
    return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc)


def conferir_dia(col, d):
    """Consulta leve, antes de construir qualquer soma ou redução espacial."""
    n = col.size().getInfo()
    if n != 24:
        return n, False
    # Uma duplicata não pode compensar uma hora ausente.
    ini = utc_inicio_dia_local(d)
    esperados = {int((ini + dt.timedelta(hours=h)).timestamp() * 1000)
                 for h in range(24)}
    instantes = col.aggregate_array("system:time_start").getInfo()
    return n, instantes is not None and len(instantes) == 24 and set(instantes) == esperados


def ultimo_dia_completo(ee, colecao, ult_utc):
    local = ult_utc + dt.timedelta(hours=FUSO_H)
    d = local.date()
    for _ in range(10):
        n, completo = conferir_dia(colecao_dia(ee, colecao, d), d)
        log("  conferindo %s: %d imagens horárias; horas completas: %s" %
            (d.isoformat(), n, completo))
        if completo:
            return d
        d -= dt.timedelta(days=1)
    return None


def ler_saida():
    try:
        with open(ARQ_SAIDA, encoding="utf-8") as f:
            x = json.load(f)
    except FileNotFoundError:
        return {"_meta": {}, "dias": {}}
    # Erro de leitura ou JSON inválido deve interromper, nunca zerar a série.
    if (not isinstance(x, dict) or not isinstance(x.get("_meta"), dict)
            or not isinstance(x.get("dias"), dict)):
        raise ValueError("Formato inválido de diario.json; arquivo preservado.")
    for k in x["dias"]:
        if dt.date.fromisoformat(k).isoformat() != k:
            raise ValueError("Data inválida em diario.json: %s" % k)
    return x


def gravar_saida(saida):
    """Substitui o JSON somente depois de serializá-lo integralmente."""
    temporario = None
    try:
        with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=os.path.dirname(ARQ_SAIDA),
                prefix=".diario-", suffix=".tmp", delete=False) as f:
            temporario = f.name
            json.dump(saida, f, ensure_ascii=False, separators=(",", ":"),
                      allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporario, ARQ_SAIDA)
    finally:
        if temporario is not None and os.path.exists(temporario):
            os.unlink(temporario)


def datas_para_calcular(saida, ultimo):
    dias = saida.get("dias", {})
    existentes = set()
    for k in dias:
        try:
            existentes.add(dt.date.fromisoformat(k))
        except ValueError:
            pass

    # Tenta preencher as lacunas da janela recente de 365 dias.
    # Datas ainda indisponíveis continuam ausentes e serão tentadas novamente.
    alvo_ini = ultimo - dt.timedelta(days=DIAS_INICIAIS - 1)
    wanted = set()
    d = alvo_ini
    while d <= ultimo:
        if d not in existentes:
            wanted.add(d)
        d += dt.timedelta(days=1)

    # Os dias mais recentes são recalculados porque o produto NRT pode
    # sofrer pequenas revisões após a primeira publicação.
    ini_refresh = ultimo - dt.timedelta(days=DIAS_RECALCULAR - 1)
    d = ini_refresh
    while d <= ultimo:
        wanted.add(d)
        d += dt.timedelta(days=1)

    return sorted(wanted)


def calcular_lote(ee, colecao, banda, fc, datas):
    """Valida as horas no cliente e reduz somente dias completos em lote."""
    tudo = None
    counts = {}
    elegiveis = set()
    for d in datas:
        col = colecao_dia(ee, colecao, d)
        data_txt = d.isoformat()
        nimg, completo = conferir_dia(col, d)
        counts[data_txt] = nimg
        if not completo:
            log("    %s ignorado: %d imagens; não contém as 24 horas distintas." %
                (data_txt, nimg))
            continue
        elegiveis.add(data_txt)
        chuva = col.select(banda)
        # sum() ignora pixels mascarados. Exclua totais parciais antes da
        # média espacial, sem preencher os pixels de chuva com zero.
        img = chuva.sum().updateMask(chuva.count().eq(24)).rename("chuva_mm")
        red = img.reduceRegions(
            collection=fc,
            reducer=ee.Reducer.mean().setOutputs(["chuva_mm"]),
            scale=ESCALA_M,
            tileScale=4,
        )

        def marcar(f):
            return f.set({"data": data_txt, "n_img": nimg})

        red = red.map(marcar)
        tudo = red if tudo is None else tudo.merge(red)

    if tudo is None:
        return {}, counts

    info = tudo.select(
        ["CD_MUN", "NM_MUN", "chuva_mm", "data", "n_img"],
        retainGeometry=False,
    ).getInfo()
    out = {}
    vistos = set()
    duplicados = set()
    for ft in info.get("features", []):
        p = ft.get("properties", {})
        data = str(p.get("data", ""))
        if data not in elegiveis or p.get("n_img") != 24:
            continue
        cod = p.get("CD_MUN")
        if cod is None or not str(cod).strip():
            continue
        cod = str(cod)
        chave = (data, cod)
        if chave in vistos:
            duplicados.add(data)
            continue
        vistos.add(chave)
        val = p.get("chuva_mm")
        if val is None or isinstance(val, bool):
            continue
        try:
            val = float(val)
        except (TypeError, ValueError, OverflowError):
            continue
        if not math.isfinite(val) or val < 0:
            continue
        out.setdefault(data, {})[cod] = round(val, 2)
    for data in duplicados:
        log("    %s ignorado: município duplicado na redução." % data)
        out.pop(data, None)
    return out, counts


def main():
    ee = iniciar_ee()
    colecao = os.environ.get("DIARIO_COLECAO", "").strip() or COLECAO_PADRAO
    banda = os.environ.get("DIARIO_BANDA", "").strip() or BANDA_PADRAO
    saida = ler_saida()
    feats, fc = carregar_malha(ee)
    codigos = {ft["properties"]["CD_MUN"] for ft in feats}
    if len(codigos) != len(feats):
        raise ValueError("Códigos municipais duplicados na malha.")

    ult_utc = ultimo_instante(ee, colecao)
    if ult_utc is None:
        log("AVISO: coleção sem imagens; arquivo diário preservado.")
        return
    log("Coleção diária: %s | banda: %s | último instante disponível: %s" %
        (colecao, banda, iso_utc(ult_utc)))
    ultimo = ultimo_dia_completo(ee, colecao, ult_utc)
    if ultimo is None:
        log("AVISO: nenhum dia completo nos últimos 10 dias da fonte; arquivo diário preservado.")
        return
    log("Último dia completo em Mato Grosso (UTC-4): %s" % ultimo.isoformat())

    dias = saida["dias"].copy()
    ultimo_salvo_antes = max(dias, default=None)
    datas = datas_para_calcular(saida, ultimo)
    if ultimo_salvo_antes is not None:
        corte_atual = dt.date.fromisoformat(ultimo_salvo_antes) - dt.timedelta(days=DIAS_MANTER - 1)
        datas = [d for d in datas if d >= corte_atual]
    if datas:
        log("Dias a calcular/recalcular: %d (%s a %s)" %
            (len(datas), datas[0].isoformat(), datas[-1].isoformat()))
    else:
        log("Nenhum dia novo para calcular.")

    n_gravados = 0
    for i in range(0, len(datas), LOTE_DIAS):
        lote = datas[i:i + LOTE_DIAS]
        log("  lote %s a %s" % (lote[0].isoformat(), lote[-1].isoformat()))
        vals, counts = calcular_lote(ee, colecao, banda, fc, lote)
        for d in lote:
            k = d.isoformat()
            nimg = counts.get(k, 0)
            v = vals.get(k, {})
            if nimg != 24:
                log("    %s incompleto (%d imagens); não gravado." % (k, nimg))
                continue
            if set(v) != codigos:
                log("    %s devolveu %d de %d municípios esperados (ou códigos divergentes); não gravado." %
                    (k, len(set(v) & codigos), len(codigos)))
                continue
            dias[k] = {
                "v": v,
                "n": len(v),
                "n_imagens": nimg,
                "fonte": "GSMaP v8 operational / Earth Engine",
                "banda": banda,
                "preliminar": True,
            }
            n_gravados += 1
            media = sum(v.values()) / len(v)
            log("    %s gravado: %d municípios, média simples %.1f mm, mínimo %.1f, máximo %.1f" %
                (k, len(v), media, min(v.values()), max(v.values())))

    if not n_gravados:
        log("AVISO: nenhum dia validado nesta execução; arquivo diário preservado.")
        return

    # A retenção só avança quando um dia mais recente foi efetivamente
    # gravado. Uma fonte atrasada/incompleta não pode apagar registros novos.
    ultimo_salvo = max(dias)
    if ultimo_salvo_antes is None or ultimo_salvo > ultimo_salvo_antes:
        corte = dt.date.fromisoformat(ultimo_salvo) - dt.timedelta(days=DIAS_MANTER - 1)
        dias = {k: v for k, v in dias.items() if k >= corte.isoformat()}

    agora = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    meta = {
        **saida["_meta"],
        "fonte": "JAXA GSMaP v8 operational (NRT)",
        "colecao": colecao,
        "banda": banda,
        "unidade_origem": "mm/h; soma das 24 imagens horárias do dia local",
        "fuso_dia": "UTC-4 (Mato Grosso)",
        "verificado_em": agora,
        "ultimo_instante_disponivel_utc": iso_utc(ult_utc),
        "ultimo_dia_completo_local": ultimo_salvo,
        "ultimo_dia_completo_na_fonte_local": ultimo.isoformat(),
        "dias_armazenados": len(dias),
        "janela_max_dias": DIAS_MANTER,
        "observacao": "Série diária separada da série histórica CHIRPS; produto NRT/provisório, sujeito a revisões.",
    }
    gravar_saida({**saida, "_meta": meta, "dias": dict(sorted(dias.items()))})
    log("Concluído. %d dias disponíveis na aba diária." % len(dias))


if __name__ == "__main__":
    main()
