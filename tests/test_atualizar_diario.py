"""Regressões locais: não exigem Earth Engine, credenciais nem rede."""
import datetime as dt
import json
import math
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import atualizar_diario as diario


D = dt.date(2026, 11, 18)
CODIGOS = ("5100102", "5100201")


def dia(n=0):
    return D + dt.timedelta(days=n)


def hora_ms(d, h):
    return int((diario.utc_inicio_dia_local(d) + dt.timedelta(hours=h)).timestamp() * 1000)


def imagens(d, horas=range(24), pixels=None):
    if pixels is None:
        pixels = {CODIGOS[0]: [0.0], CODIGOS[1]: [1.0]}
    return [(hora_ms(d, h), pixels) for h in horas]


class Valor:
    def __init__(self, valor, ee, evento):
        self.valor, self.ee, self.evento = valor, ee, evento

    def getInfo(self):
        self.ee.eventos.append(self.evento)
        return self.valor


class Feature:
    def __init__(self, p):
        self.p = p

    def set(self, p):
        return Feature({**self.p, **p})


class Features:
    def __init__(self, ee, linhas):
        self.ee, self.linhas = ee, linhas

    def map(self, func):
        return Features(self.ee, [func(f) for f in self.linhas])

    def merge(self, outro):
        return Features(self.ee, self.linhas + outro.linhas)

    def select(self, campos, retainGeometry=False):
        assert not retainGeometry
        return Features(self.ee, [Feature({k: f.p[k] for k in campos if k in f.p})
                                  for f in self.linhas])

    def getInfo(self):
        self.ee.eventos.append(("reducoes.getInfo",))
        if self.ee.erro_reducao:
            raise RuntimeError("falha real da API")
        return {"features": [{"properties": f.p} for f in self.linhas]}


class Reducer:
    @staticmethod
    def mean():
        return Reducer()

    def setOutputs(self, nomes):
        assert nomes == ["chuva_mm"]
        return self


class Imagem:
    def __init__(self, ee, inicio, pixels):
        self.ee, self.inicio, self.pixels = ee, inicio, pixels

    def eq(self, n):
        return Imagem(self.ee, self.inicio,
                      {c: [x == n for x in v] for c, v in self.pixels.items()})

    def updateMask(self, mask):
        self.ee.eventos.append(("mask", self.inicio))
        return Imagem(self.ee, self.inicio,
                      {c: [x if m else None for x, m in zip(v, mask.pixels[c])]
                       for c, v in self.pixels.items()})

    def rename(self, nome):
        assert nome == "chuva_mm"
        return self

    def reduceRegions(self, collection, reducer, scale, tileScale):
        self.ee.eventos.append(("reduceRegions", self.inicio))
        assert scale == diario.ESCALA_M and tileScale == 4
        if not self.pixels:
            raise RuntimeError("Image.reduceRegions: Image has no bands.")
        linhas = []
        for c in collection:
            validos = [x for x in self.pixels.get(c, []) if x is not None]
            p = {"CD_MUN": c, "NM_MUN": c}
            if validos:
                p["chuva_mm"] = sum(validos) / len(validos)
            linhas.append(Feature(p))
        if self.ee.duplicar:
            linhas.append(linhas[0])
        return Features(self.ee, linhas)


class Colecao:
    def __init__(self, ee, registros, inicio=None):
        self.ee, self.registros, self.inicio = ee, registros, inicio

    def filterDate(self, ini, fim):
        a = int(dt.datetime.fromisoformat(ini.replace("Z", "+00:00")).timestamp() * 1000)
        b = int(dt.datetime.fromisoformat(fim.replace("Z", "+00:00")).timestamp() * 1000)
        return Colecao(self.ee, [(t, p) for t, p in self.registros if a <= t < b], a)

    def size(self):
        return Valor(len(self.registros), self.ee, ("size.getInfo", self.inicio))

    def aggregate_array(self, campo):
        assert campo == "system:time_start"
        return Valor([t for t, _ in self.registros], self.ee, ("horas.getInfo", self.inicio))

    def aggregate_max(self, campo):
        assert campo == "system:time_start"
        return Valor(max((t for t, _ in self.registros), default=None), self.ee, ("max.getInfo",))

    def select(self, banda):
        self.ee.eventos.append(("select", self.inicio))
        assert banda == diario.BANDA_PADRAO
        return self

    def _reduzir_pixels(self, contagem):
        # Simula a soma do EE, que ignora máscaras, e a contagem de horas válidas.
        if not self.registros:
            return Imagem(self.ee, self.inicio, {})
        pix = self.registros[0][1]
        resultado = {}
        for c, valores in pix.items():
            resultado[c] = []
            for i in range(len(valores)):
                validos = [p[c][i] for _, p in self.registros if p[c][i] is not None]
                resultado[c].append(len(validos) if contagem else
                                    (sum(validos) if validos else None))
        return Imagem(self.ee, self.inicio, resultado)

    def sum(self):
        self.ee.eventos.append(("sum", self.inicio))
        return self._reduzir_pixels(False)

    def count(self):
        self.ee.eventos.append(("count", self.inicio))
        return self._reduzir_pixels(True)


class EE:
    Reducer = Reducer

    def __init__(self, registros=(), duplicar=False, erro_reducao=False):
        self.registros = list(registros)
        self.duplicar = duplicar
        self.erro_reducao = erro_reducao
        self.eventos = []

    def ImageCollection(self, colecao):
        return Colecao(self, self.registros)

    def FeatureCollection(self, linhas):
        return Features(self, linhas)


def lote(ee, dias):
    return diario.calcular_lote(ee, diario.COLECAO_PADRAO, diario.BANDA_PADRAO, CODIGOS, dias)


class TestLote(unittest.TestCase):
    def test_lote_misto_so_reduz_dia_completo(self):
        ee = EE(imagens(dia(1), range(23)) + imagens(dia(2)) +
                imagens(dia(3), list(range(24)) + [0]) +
                imagens(dia(4), list(range(23)) + [0]))
        datas = [dia(i) for i in range(5)]
        vals, counts = lote(ee, datas)
        self.assertEqual(counts, dict(zip(map(dt.date.isoformat, datas), [0, 23, 24, 25, 24])))
        self.assertEqual(vals, {dia(2).isoformat(): {CODIGOS[0]: 0.0, CODIGOS[1]: 24.0}})
        t = hora_ms(dia(2), 0)
        self.assertEqual([e for e in ee.eventos if e[0] == "reduceRegions"], [("reduceRegions", t)])
        self.assertLess(ee.eventos.index(("size.getInfo", t)), ee.eventos.index(("sum", t)))
        self.assertLess(ee.eventos.index(("horas.getInfo", t)), ee.eventos.index(("sum", t)))
        self.assertEqual(ee.eventos.count(("reducoes.getInfo",)), 1)
        self.assertEqual([e for e in ee.eventos if e[0] == "select"], [("select", t)])

    def test_lote_so_incompletos_nao_avalia_reducao(self):
        ee = EE(imagens(dia(1), [0]))
        self.assertEqual(lote(ee, [dia(), dia(1)]), ({}, {str(dia()): 0, str(dia(1)): 1}))
        self.assertEqual([e[0] for e in ee.eventos], ["size.getInfo", "size.getInfo"])

    def test_lote_sem_datas(self):
        ee = EE()
        self.assertEqual(lote(ee, []), ({}, {}))
        self.assertEqual(ee.eventos, [])

    def test_dois_dias_completos_em_uma_reducao_final(self):
        ee = EE(imagens(dia()) + imagens(dia(1), pixels={CODIGOS[0]: [2.0], CODIGOS[1]: [3.0]}))
        vals, counts = lote(ee, [dia(), dia(1)])
        self.assertEqual(vals[str(dia())][CODIGOS[0]], 0.0)
        self.assertEqual(vals[str(dia(1))][CODIGOS[0]], 48.0)
        self.assertEqual(counts, {str(dia()): 24, str(dia(1)): 24})
        self.assertEqual(ee.eventos.count(("reducoes.getInfo",)), 1)

    def test_fronteira_utc4(self):
        ee = EE(imagens(dia(), range(-1, 25)))
        self.assertEqual(diario.iso_utc(diario.utc_inicio_dia_local(dia())), "2026-11-18T04:00:00Z")
        self.assertEqual(lote(ee, [dia()])[1], {str(dia()): 24})

    def test_hora_fora_da_grade_nao_compensa_ausencia(self):
        reg = imagens(dia(), range(23))
        reg.append((hora_ms(dia(), 23) + 60_000, reg[0][1]))
        ee = EE(reg)
        self.assertEqual(lote(ee, [dia()]), ({}, {str(dia()): 24}))
        self.assertFalse(any(e[0] == "reduceRegions" for e in ee.eventos))

    def test_mascara_horaria_zero_real_e_total_parcial(self):
        reg = imagens(dia(), range(23), {CODIGOS[0]: [0.0, 8.0], CODIGOS[1]: [0.0]})
        reg += imagens(dia(), [23], {CODIGOS[0]: [0.0, None], CODIGOS[1]: [None]})
        ee = EE(reg)
        vals, _ = lote(ee, [dia()])
        self.assertEqual(vals, {str(dia()): {CODIGOS[0]: 0.0}})
        self.assertIn(("mask", hora_ms(dia(), 0)), ee.eventos)

    def test_nao_aceita_nan_infinito_negativo_ou_ausente(self):
        for invalido in (float("nan"), float("inf"), -1.0, None):
            with self.subTest(invalido=invalido):
                ee = EE(imagens(dia(), pixels={CODIGOS[0]: [0.0], CODIGOS[1]: [invalido]}))
                self.assertEqual(lote(ee, [dia()])[0], {str(dia()): {CODIGOS[0]: 0.0}})

    def test_municipio_duplicado_invalida_dia(self):
        ee = EE(imagens(dia()), duplicar=True)
        self.assertEqual(lote(ee, [dia()]), ({}, {str(dia()): 24}))

    def test_ultimo_dia_completo_rejeita_duplicatas(self):
        ee = EE(imagens(dia()) + imagens(dia(1), list(range(23)) + [0]))
        ultimo = diario.ultimo_instante(ee, diario.COLECAO_PADRAO)
        self.assertEqual(diario.ultimo_dia_completo(ee, diario.COLECAO_PADRAO, ultimo), dia())

    def test_ultimo_dia_sem_completo(self):
        ee = EE(imagens(dia(), [0]))
        self.assertIsNone(diario.ultimo_dia_completo(ee, diario.COLECAO_PADRAO,
                                                  diario.ultimo_instante(ee, diario.COLECAO_PADRAO)))
        self.assertEqual(sum(e[0] == "size.getInfo" for e in ee.eventos), 10)


class TestArquivo(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.arq = Path(self.tmp.name) / "diario.json"
        self.addCleanup(patch.stopall)
        patch.object(diario, "ARQ_SAIDA", str(self.arq)).start()
        patch.object(diario, "DIAS_INICIAIS", 4).start()
        patch.object(diario, "DIAS_RECALCULAR", 4).start()
        patch.object(diario, "log").start()
        self.feats = [{"properties": {"CD_MUN": c}} for c in CODIGOS]
        patch.object(diario, "carregar_malha", return_value=(self.feats, CODIGOS)).start()

    def registro(self, v=7.0):
        return {"v": {c: v for c in CODIGOS}, "n": 2, "n_imagens": 24,
                "fonte": "anterior", "banda": diario.BANDA_PADRAO, "preliminar": True}

    def salvar(self, dias):
        self.arq.write_text(json.dumps({"_meta": {"extra": 1}, "dias": dias,
                                        "outro_campo": "preservar"}), encoding="utf-8")
        return self.arq.read_bytes()

    def rodar(self, ee):
        with patch.object(diario, "iniciar_ee", return_value=ee):
            diario.main()

    def ler(self):
        return json.loads(self.arq.read_text(encoding="utf-8"))

    def test_colecao_vazia_preserva_bytes(self):
        antes = self.salvar({str(dia()): self.registro()})
        self.rodar(EE())
        self.assertEqual(self.arq.read_bytes(), antes)

    def test_primeira_execucao_sem_dados_nao_cria_json(self):
        self.rodar(EE())
        self.assertFalse(self.arq.exists())

    def test_fonte_sem_dias_completos_preserva_bytes(self):
        antes = self.salvar({str(dia()): self.registro()})
        self.rodar(EE(imagens(dia(1), range(23))))
        self.assertEqual(self.arq.read_bytes(), antes)

    def test_lacuna_nao_inserida_e_recalculo_incompleto_nao_apaga(self):
        antigo = self.registro()
        self.salvar({str(dia()): antigo})
        ee = EE(imagens(dia(), range(23)) + imagens(dia(2)))
        self.rodar(ee)
        resultado = self.ler()
        self.assertEqual(resultado["dias"][str(dia())], antigo)
        self.assertNotIn(str(dia(1)), resultado["dias"])
        self.assertEqual(resultado["dias"][str(dia(2))]["v"][CODIGOS[0]], 0.0)
        self.assertEqual(resultado["_meta"]["ultimo_dia_completo_local"], str(dia(2)))
        self.assertEqual(resultado["_meta"]["extra"], 1)
        self.assertEqual(resultado["outro_campo"], "preservar")
        self.assertIn(dia(1), diario.datas_para_calcular(resultado, dia(2)))

    def test_municipio_sem_dados_nao_substitui_dia(self):
        antes = self.salvar({str(dia()): self.registro()})
        self.rodar(EE(imagens(dia(), pixels={CODIGOS[0]: [0.0], CODIGOS[1]: [None]})))
        self.assertEqual(self.arq.read_bytes(), antes)

    def test_codigos_incorretos_mesma_quantidade_nao_substituem(self):
        antes = self.salvar({str(dia()): self.registro()})
        with patch.object(diario, "calcular_lote", return_value=(
                {str(dia()): {CODIGOS[0]: 0.0, "9999999": 2.0}}, {str(dia()): 24})):
            self.rodar(EE(imagens(dia())))
        self.assertEqual(self.arq.read_bytes(), antes)

    def test_exige_os_142_codigos_corretos(self):
        codigos = [str(5100000 + i) for i in range(142)]
        feats = [{"properties": {"CD_MUN": c}} for c in codigos]
        valores = {c: [0.0] for c in codigos}
        with patch.object(diario, "carregar_malha", return_value=(feats, codigos)):
            self.rodar(EE(imagens(dia(), pixels=valores)))
        gravado = self.ler()["dias"][str(dia())]
        self.assertEqual(gravado["n"], 142)
        self.assertEqual(gravado["v"], {c: 0.0 for c in codigos})

    def test_fonte_atrasada_nao_apaga_dia_posterior(self):
        antigo = self.registro()
        self.salvar({str(dia(2)): antigo})
        self.rodar(EE(imagens(dia())))
        resultado = self.ler()
        self.assertEqual(resultado["dias"][str(dia(2))], antigo)
        self.assertEqual(resultado["_meta"]["ultimo_dia_completo_local"], str(dia(2)))
        self.assertEqual(resultado["_meta"]["ultimo_dia_completo_na_fonte_local"], str(dia()))

    def test_fonte_muito_atrasada_nao_adiciona_dias_fora_da_janela(self):
        novo = dia() + dt.timedelta(days=400)
        antes = self.salvar({str(novo): self.registro()})
        self.rodar(EE(imagens(dia())))
        self.assertEqual(self.arq.read_bytes(), antes)

    def test_retencao_avanca_so_com_dia_validado(self):
        antigo = self.registro()
        fora = dia(2) - dt.timedelta(days=400)
        limite = dia(2) - dt.timedelta(days=399)
        self.salvar({str(fora): antigo, str(limite): antigo, str(dia()): antigo})
        # A fonte tem 24 imagens de d+2, mas um município está sem dados.
        self.rodar(EE(imagens(dia()) + imagens(dia(2), pixels={CODIGOS[0]: [0.0], CODIGOS[1]: [None]})))
        self.assertIn(str(fora), self.ler()["dias"])
        self.rodar(EE(imagens(dia(2))))
        resultado = self.ler()["dias"]
        self.assertNotIn(str(fora), resultado)
        self.assertEqual(resultado[str(limite)], antigo)
        self.assertIn(str(dia(2)), resultado)

    def test_json_corrompido_nao_e_sobrescrito(self):
        self.arq.write_text('{"dias":', encoding="utf-8")
        antes = self.arq.read_bytes()
        with self.assertRaises(json.JSONDecodeError):
            self.rodar(EE(imagens(dia())))
        self.assertEqual(self.arq.read_bytes(), antes)

    def test_formato_invalido_nao_e_sobrescrito(self):
        for conteudo in ('[]', '{}', '{"_meta":{},"dias":[]}'):
            with self.subTest(conteudo=conteudo):
                self.arq.write_text(conteudo, encoding="utf-8")
                with self.assertRaises(ValueError):
                    self.rodar(EE(imagens(dia())))
                self.assertEqual(self.arq.read_text(), conteudo)

    def test_serializacao_falha_sem_substituir_original(self):
        antes = self.salvar({str(dia()): self.registro()})
        with self.assertRaises(ValueError):
            diario.gravar_saida({"valor": math.nan})
        self.assertEqual(self.arq.read_bytes(), antes)
        self.assertEqual(list(self.arq.parent.glob(".diario-*.tmp")), [])

    def test_erro_real_da_api_nao_e_engolido(self):
        antes = self.salvar({str(dia()): self.registro()})
        with self.assertRaisesRegex(RuntimeError, "falha real da API"):
            self.rodar(EE(imagens(dia()), erro_reducao=True))
        self.assertEqual(self.arq.read_bytes(), antes)

    def test_falha_em_lote_posterior_nao_grava_resultado_parcial(self):
        antes = self.salvar({str(dia()): self.registro()})
        with patch.object(diario, "LOTE_DIAS", 1), patch.object(diario, "calcular_lote", side_effect=[
                ({str(dia(-2)): {c: 0.0 for c in CODIGOS}}, {str(dia(-2)): 24}),
                RuntimeError("falha real da API")]):
            with self.assertRaisesRegex(RuntimeError, "falha real da API"):
                self.rodar(EE(imagens(dia(1))))
        self.assertEqual(self.arq.read_bytes(), antes)


if __name__ == "__main__":
    unittest.main()
