#!/usr/bin/env python3
"""Auditoria diária de disponibilidade CHIRPS v3 preliminar/final (fonte oficial CHC).

NÃO rotula valores antigos como definitivos só porque uma versão final passou
a existir na origem. Disponibilidade da fonte e processamento municipal são
estados independentes. Nunca mistura CHIRPS v2 com CHIRPS v3.
"""
import calendar
import datetime as dt
import html.parser
import json
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import chirps_checkpoint as cp

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "dados" / "status_chirps.json"
MONTHS = ROOT / "dados" / "meses.json"
BASE = "https://data.chc.ucsb.edu/products/CHIRPS/v3.0/daily"
USER_AGENT = "Chuva-MT-status-monitor/1.1 (daily metadata check)"
LISTING_LIMIT = 450000


class Links(html.parser.HTMLParser):
    def __init__(self):
        super().__init__()
        self.urls = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            href = dict(attrs).get("href")
            if href:
                self.urls.append(href)


def directory_listing(url):
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=45) as r:
        if r.status != 200:
            raise RuntimeError("HTTP %s em %s" % (r.status, url))
        raw = r.read(LISTING_LIMIT + 1)
        size = r.headers.get("Content-Length")
        if len(raw) > LISTING_LIMIT or (size is not None and len(raw) != int(size)):
            raise ValueError(f"Listagem truncada ou acima do limite: {url}")
        body = raw.decode("utf-8", errors="replace")
    parser = Links()
    parser.feed(body)
    parser.close()
    if not parser.urls:
        raise ValueError(f"Resposta sem links de diretório: {url}")
    return parser.urls


def parse_daily_names(links, year, kind):
    pat = re.compile(r"^chirps-v3\.0\." + ("sat" if kind == "final" else "prelim") + r"\.(%04d)\.(\d{2})\.(\d{2})\.tif$" % year)
    found = set()
    for link in links:
        name = link.split("/")[-1].split("?")[0]
        m = pat.match(name)
        if m:
            try:
                found.add(dt.date(year, int(m.group(2)), int(m.group(3))).isoformat())
            except ValueError:
                pass
    return found


def load_months():
    if not MONTHS.exists():
        return {}
    with MONTHS.open(encoding="utf-8") as f:
        return json.load(f)


def read_listing(state, url):
    """Uma consulta por vez. Não dormir durante bloqueios da origem."""
    if not cp.may_request(state):
        control = cp.load_control(state)
        if control.get("reason") == "minimum_interval":
            delay = (cp.parse_time(control["not_before"]) - cp.now_utc()).total_seconds()
            if 0 < delay <= cp.MIN_INTERVAL_SECONDS:
                time.sleep(delay)
        if not cp.may_request(state):
            raise RuntimeError("CHIRPS em pausa até " + control["not_before"])
    cp.mark_request(state)
    try:
        return directory_listing(url)
    except urllib.error.HTTPError as exc:
        if exc.code == 403:
            cp.stop_forbidden(state, url, exc)
        if exc.code in (429, 503):
            retry = exc.headers.get("Retry-After") if exc.headers else None
            until = cp.defer_origin(state, retry, exc.code)
            raise RuntimeError(f"HTTP {exc.code} em {url}. Pausa até {cp.iso(until)}") from exc
        if exc.code == 404:
            return []  # Diretório anual ainda inexistente. Conferir histórico abaixo.
        raise
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            raise TimeoutError(str(exc.reason)) from exc
        raise


def audit(now=None):
    today = now or cp.now_utc().date()
    # Últimos seis meses, incluindo o mês corrente, atravessando anos.
    first_y = today.year - (today.month <= 5)
    first_m = (today.month - 6) % 12 + 1
    first = dt.date(first_y, first_m, 1)
    months = []
    cursor = first
    while cursor <= today:
        months.append((cursor.year, cursor.month))
        cursor = dt.date(cursor.year + (cursor.month == 12), cursor.month % 12 + 1, 1)

    years = sorted(set(y for y, _ in months))
    state = ROOT / ".state" / "chirps-v3"
    sources = {}
    retry_available = True  # Uma única repetição em toda a auditoria.
    for year in years:
        for kind in ("final", "prelim"):
            url = "%s/%s/sat/%d/" % (BASE, kind, year)
            while True:
                print(f"Consultando {url}", flush=True)
                try:
                    links = read_listing(state, url)
                    break
                except TimeoutError as exc:
                    if not retry_available:
                        raise TimeoutError(f"Tempo esgotado em {url}. Auditoria descartada.") from exc
                    retry_available = False
                    print(f"Tempo esgotado em {url}. Nova tentativa em {cp.MIN_INTERVAL_SECONDS} s.",
                          file=sys.stderr, flush=True)
                    time.sleep(cp.MIN_INTERVAL_SECONDS)
            sources[kind, year] = parse_daily_names(links, year, kind)

    previous = json.loads(OUT.read_text(encoding="utf-8"))["meses"] if OUT.exists() else {}
    data = load_months()
    output = {}
    for y, m in months:
        count = calendar.monthrange(y, m)[1]
        days = [dt.date(y, m, day).isoformat() for day in range(1, count + 1)]
        nf = sum(d in sources["final", y] for d in days)
        np = sum(d in sources["prelim", y] for d in days)
        key = "%04d-%02d" % (y, m)
        prior = previous.get(key, {})
        if nf != count and np < int(prior.get("dias_preliminar") or 0):
            raise ValueError(f"{key}: redução da cobertura preliminar sem mês final completo.")
        if prior.get("final_completo") and nf != count:
            raise ValueError(f"{key}: listagem perdeu dias finais. Manter auditoria anterior e investigar.")
        loaded = data.get(key, {})
        # Uma série legada CHIRPS v2 não é convertida para CHIRPS v3 por metadados.
        loaded_collection = str(loaded.get("colecao") or "")
        loaded_v3 = loaded_collection == "CHIRPS-v3.0-sat-official" or "CHIRPS/V3/" in loaded_collection.upper()
        if loaded_v3 and loaded.get("v") and not loaded.get("preliminar") and not loaded.get("parcial"):
            processed_status = "definitivo"
        elif loaded_v3 and loaded.get("v"):
            processed_status = "parcial" if loaded.get("parcial") else "preliminar"
        elif loaded.get("v"):
            processed_status = "outra_versao_chirps"
        else:
            processed_status = "sem_dados_municipais"
        available = "final" if nf == count else ("preliminar" if np == count else ("parcial" if np else "indisponivel"))
        needs_update = (
            (nf == count and processed_status != "definitivo")
            or (np > 0 and processed_status in ("outra_versao_chirps", "sem_dados_municipais"))
            or (processed_status in ("preliminar", "parcial") and int(loaded.get("dias_observados") or 0) < np)
        )
        output[key] = {
            "fonte": "CHIRPS v3.0 sat",
            "situacao_na_origem": available,
            "dias_final": nf,
            "dias_preliminar": np,
            "dias_necessarios": count,
            "final_completo": nf == count,
            "preliminar_completo": np == count,
            "situacao_no_site": processed_status,
            "versao_no_site": loaded_collection or None,
            "requer_reprocessamento": needs_update,
            "origem_final": "%s/final/sat/%d/" % (BASE, y),
            "origem_preliminar": "%s/prelim/sat/%d/" % (BASE, y),
        }
    return {
        "_meta": {
            "verificado_em": cp.now_utc().isoformat(timespec="seconds"),
            "data_verificacao": today.isoformat(),
            "fonte": "Climate Hazards Center, CHIRPS v3.0, daily/sat",
            "observacao": "Arquivo final encontrado não implica que os valores municipais já foram recalculados. Versões distintas não são misturadas.",
        },
        "meses": output,
    }


def main():
    state = ROOT / ".state" / "chirps-v3"
    if not cp.may_request(state):
        print("Auditoria adiada: origem CHIRPS em pausa até " + cp.load_control(state)["not_before"], flush=True)
        return
    try:
        result = audit()
        cp.atomic_json(OUT, result)
    except Exception as exc:
        print("ERRO ao verificar CHIRPS: %s" % exc, file=sys.stderr)
        sys.exit(1)
    for key, val in result["meses"].items():
        print("%s: origem=%s final=%d/%d prelim=%d/%d site=%s" %
              (key, val["situacao_na_origem"], val["dias_final"], val["dias_necessarios"],
               val["dias_preliminar"], val["dias_necessarios"], val["situacao_no_site"]), flush=True)


if __name__ == "__main__":
    main()
