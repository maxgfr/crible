"""Audited Brazil — CVM DFP bulk. The load-bearing rules, each pinned:
ÚLTIMO-only, MIL scaling, consolidated-over-individual, cost negation,
FCA trading-code resolve, multi-year accumulation into ONE raw frame."""

from __future__ import annotations

import io
import zipfile

import duckdb
import pandas as pd
import pytest

from crible.providers.cvm import parse_dfp, resolve_cvm

CNPJ_BB = "00.000.000/0001-91"
CNPJ_IND = "11.111.111/0001-11"

DFP_HEADER = (
    "CNPJ_CIA;DT_REFER;VERSAO;DENOM_CIA;CD_CVM;GRUPO_DFP;MOEDA;ESCALA_MOEDA;"
    "ORDEM_EXERC;DT_INI_EXERC;DT_FIM_EXERC;CD_CONTA;DS_CONTA;VL_CONTA;ST_CONTA_FIXA"
)


# the standard labels of the general chart of accounts
LABELS = {
    "1": "Ativo Total",
    "3.01": "Receita de Venda de Bens e/ou Serviços",
    "3.02": "Custo dos Bens e/ou Serviços Vendidos",
    "3.11": "Lucro/Prejuízo Consolidado do Período",
    "3.11.01": "Atribuído a Sócios da Empresa Controladora",
}


def _dfp_line(cnpj, ordem, period, code, value, escala="MIL", label=None) -> str:
    label = label or LABELS[code]
    return f"{cnpj};{period};1;X;001;DF;REAL;{escala};{ordem};{period[:4]}-01-01;{period};{code};{label};{value};S"


def _zip(members: dict[str, str]) -> io.BytesIO:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as bundle:
        for name, body in members.items():
            bundle.writestr(name, body.encode("latin-1"))
    buf.seek(0)
    return buf


def _no_lines(year) -> dict[str, str]:
    """The ten files every archive of CVM has, without a company in them."""
    members = ("BPA", "BPP", "DRE", "DFC_MD", "DFC_MI")
    return {f"dfp_cia_aberta_{m}_{s}_{year}.csv": DFP_HEADER for m in members for s in ("con", "ind")}


def _dfp_zip(year=2024) -> io.BytesIO:
    dre_con = "\n".join(
        [
            DFP_HEADER,
            _dfp_line(CNPJ_BB, "ÚLTIMO", f"{year}-12-31", "3.01", "1000"),
            _dfp_line(CNPJ_BB, "PENÚLTIMO", f"{year - 1}-12-31", "3.01", "999999"),  # dropped
            _dfp_line(CNPJ_BB, "ÚLTIMO", f"{year}-12-31", "3.02", "-400"),  # negated cost
            _dfp_line(CNPJ_BB, "ÚLTIMO", f"{year}-12-31", "3.11", "50"),
            _dfp_line(CNPJ_BB, "ÚLTIMO", f"{year}-12-31", "3.11.01", "45"),  # outranks 3.11
        ]
    )
    dre_ind = "\n".join(
        [
            DFP_HEADER,
            # BB files consolidated too → this line must lose
            _dfp_line(CNPJ_BB, "ÚLTIMO", f"{year}-12-31", "3.01", "7"),
            # IND-only filer → kept
            _dfp_line(CNPJ_IND, "ÚLTIMO", f"{year}-12-31", "3.01", "111"),
        ]
    )
    bpa_con = "\n".join(
        [
            DFP_HEADER,
            _dfp_line(CNPJ_BB, "ÚLTIMO", f"{year}-12-31", "1", "9000", escala="UNIDADE"),
        ]
    )
    return _zip(
        _no_lines(year)
        | {
            f"dfp_cia_aberta_DRE_con_{year}.csv": dre_con,
            f"dfp_cia_aberta_DRE_ind_{year}.csv": dre_ind,
            f"dfp_cia_aberta_BPA_con_{year}.csv": bpa_con,
            f"dfp_cia_aberta_{year}.csv": "meta;file",  # non-statement member ignored
        }
    )


FCA_HEADER = (
    "CNPJ_Companhia;Data_Referencia;Versao;ID_Documento;Nome_Empresarial;"
    "Valor_Mobiliario;Sigla_Classe_Acao_Preferencial;Classe_Acao_Preferencial;"
    "Codigo_Negociacao;Composicao_BDR_Unit;Mercado;Sigla_Entidade_Administradora;"
    "Entidade_Administradora;Data_Inicio_Negociacao;Data_Fim_Negociacao;Segmento;"
    "Data_Inicio_Listagem;Data_Fim_Listagem"
)


def _fca_zip() -> io.BytesIO:
    rows = "\n".join(
        [
            FCA_HEADER,
            f"{CNPJ_BB};2025-01-01;1;1;BB;Ações;;;BBAS3;;Bolsa;B3;B3;2006-05-31;;NM;1977-07-20;",
            f"{CNPJ_IND};2025-01-01;1;2;IND;Ações;;;INDL4;;Bolsa;B3;B3;2010-01-01;;NM;2010-01-01;",
            # delisted line (Data_Fim_Negociacao set) never matches
            f"{CNPJ_IND};2025-01-01;1;3;IND;Ações;;;DEAD3;;Bolsa;B3;B3;2010-01-01;2020-01-01;NM;;",
        ]
    )
    return _zip({"fca_cia_aberta_valor_mobiliario_2025.csv": rows})


def test_parse_dfp_pins_the_ground_rules(tmp_path) -> None:
    path = tmp_path / "dfp.zip"
    path.write_bytes(_dfp_zip().getvalue())
    frames = parse_dfp(path, {CNPJ_BB, CNPJ_IND})

    income = frames[CNPJ_BB][("income", "annual")].set_index("period")
    assert income.loc["2024-12-31", "TotalRevenue"] == 1_000_000.0  # MIL ×1000, con wins
    assert "2023-12-31" not in income.index  # PENÚLTIMO dropped
    assert income.loc["2024-12-31", "CostOfRevenue"] == 400_000.0  # negated positive
    assert income.loc["2024-12-31", "NetIncome"] == 45_000.0  # 3.11.01 outranks 3.11

    balance = frames[CNPJ_BB][("balance", "annual")].set_index("period")
    assert balance.loc["2024-12-31", "TotalAssets"] == 9000.0  # UNIDADE: no scaling

    ind = frames[CNPJ_IND][("income", "annual")].set_index("period")
    assert ind.loc["2024-12-31", "TotalRevenue"] == 111_000.0  # ind fills con-less filers


def test_parse_dfp_keeps_the_latest_version_of_a_refiled_statement(tmp_path) -> None:
    """A company that refiles its DFP leaves both versions in the yearly
    file: the figure of the highest VERSAO is the one that stands — the first
    row read used to win, i.e. the superseded number whenever v1 came first."""

    def line(version: int, value: str) -> str:
        return f"{CNPJ_BB};2024-12-31;{version};X;001;DF;REAL;MIL;ÚLTIMO;2024-01-01;2024-12-31;3.01;{LABELS['3.01']};{value};S"

    for order in ((1, 2), (2, 1)):  # whatever the order of the rows in the file
        rows = [
            line(order[0], {1: "1000", 2: "1200"}[order[0]]),
            line(order[1], {1: "1000", 2: "1200"}[order[1]]),
        ]
        path = tmp_path / f"dfp-{order[0]}.zip"
        path.write_bytes(_zip({"dfp_cia_aberta_DRE_con_2024.csv": "\n".join([DFP_HEADER, *rows])}).getvalue())
        income = parse_dfp(path, {CNPJ_BB})[CNPJ_BB][("income", "annual")].set_index("period")
        assert income.loc["2024-12-31", "TotalRevenue"] == 1_200_000.0


def _parsed(tmp_path, lines: list[tuple[str, str, str]]) -> dict[str, float]:
    """The figures of one consolidated filing for 2025, given its lines."""
    members: dict[str, list[str]] = {}
    for code, label, value in lines:
        member = {"1": "BPA", "2": "BPP", "3": "DRE"}[code[0]]
        members.setdefault(member, [DFP_HEADER]).append(
            _dfp_line(CNPJ_BB, "ÚLTIMO", "2025-12-31", code, value, label=label)
        )
    path = tmp_path / "dfp.zip"
    path.write_bytes(
        _zip({f"dfp_cia_aberta_{m}_con_2025.csv": "\n".join(rows) for m, rows in members.items()}).getvalue()
    )
    figures: dict[str, float] = {}
    for frame in parse_dfp(path, {CNPJ_BB})[CNPJ_BB].values():
        figures.update(frame.iloc[-1].drop("period").to_dict())
    return figures


def test_parse_dfp_reads_a_bank_by_its_own_chart(tmp_path) -> None:
    """Lines of Itaú's 2025 filing. A bank's 2.03 is its deposits and its 3.05
    the result before tax: it was published with 2,351 billion of equity."""
    figures = _parsed(
        tmp_path,
        [
            ("1", "Ativo Total", "3066169000"),
            ("1.01", "Caixa e Equivalentes de Caixa", "37144000"),
            ("2.01", "Passivos Financeiros ao Valor Justo através do Resultado", "71427000"),
            ("2.02.01", "Depósitos", "897937449"),
            ("2.03", "Passivos Financeiros ao Custo Amortizado", "2350901000"),
            ("2.08", "Patrimônio Líquido Consolidado", "215076000"),
            ("2.08.09", "Participação dos Acionistas Não Controladores", "10575000"),
            ("3.01", "Receitas da Intermediação Financeira", "387118000"),
            ("3.05", "Resultado Antes dos Tributos sobre o Lucro", "50250000"),
            ("3.06", "Imposto de Renda e Contribuição Social sobre o Lucro", "-4401000"),
            ("3.07", "Resultado Líquido das Operações Continuadas", "45849000"),
            ("3.08", "Resultado Líquido das Operações Descontinuadas", "0"),
            ("3.09", "Lucro/Prejuízo Consolidado do Período", "45849000"),
            ("3.09.01", "Atribuído a Sócios da Empresa Controladora", "44857000"),
        ],
    )
    # no current assets, current liabilities, borrowings nor operating income:
    # the filing has no such line
    assert figures == {
        "TotalAssets": 3_066_169e6,
        "CashAndCashEquivalents": 37_144e6,
        "StockholdersEquity": 204_501e6,
        "TotalRevenue": 387_118e6,
        "PretaxIncome": 50_250e6,
        "TaxProvision": 4_401e6,
        "NetIncome": 44_857e6,
    }


def test_parse_dfp_reads_an_insurer_by_its_own_chart(tmp_path) -> None:
    """Lines of BB Seguridade's 2025 filing."""
    figures = _parsed(
        tmp_path,
        [
            ("1.01", "Ativo Circulante", "11383437"),
            ("1.01.01", "Caixa e Equivalentes de Caixa", "8855104"),
            ("2.02.01", "Passivo Exigível a Longo Prazo", "3806319"),
            ("2.03", "Patrimônio Líquido Consolidado", "10384393"),
            ("3.05", "Outras Receitas e Despesas Operacionais", "4812035"),
            ("3.07", "Resultado Antes do Resultado Financeiro e dos Tributos", "9865768"),
            ("3.09", "Resultado Antes dos Tributos sobre o Lucro", "10941368"),
            ("3.10", "Imposto de Renda e Contribuição Social sobre o Lucro", "-1924039"),
            ("3.11", "Resultado Líquido das Operações Continuadas", "9017328"),
            ("3.13", "Lucro/Prejuízo Consolidado do Período", "9017329"),
        ],
    )
    assert figures == {
        "CurrentAssets": 11_383_437e3,
        "CashAndCashEquivalents": 8_855_104e3,
        "StockholdersEquity": 10_384_393e3,
        "OperatingIncome": 9_865_768e3,
        "PretaxIncome": 10_941_368e3,
        "TaxProvision": 1_924_039e3,
        "NetIncome": 9_017_329e3,
    }


@pytest.mark.parametrize(
    ("lines", "parent"),
    [
        # Cosan: 25.7 of its 31.0 billion belong to other shareholders
        (
            [
                ("2.03", "Patrimônio Líquido Consolidado", "31009632"),
                ("2.03.09", "Participação dos Acionistas Não Controladores", "25705404"),
            ],
            5_304_228e3,
        ),
        # Banco do Brasil: the banks' chart has the line elsewhere
        (
            [
                ("2.03", "Provisões", "38689885"),
                ("2.07", "Patrimônio Líquido Consolidado", "193567416"),
                ("2.07.01", "Patrimônio Líquido Atribuído ao Controlador", "189207675"),
                ("2.07.02", "Patrimônio Líquido Atribuído aos Não Controladores", "4359741"),
            ],
            189_207_675e3,
        ),
    ],
    ids=["general", "bank"],
)
def test_parse_dfp_equity_is_the_parents_share(tmp_path, lines, parent) -> None:
    """Lines of the 2025 filings."""
    assert _parsed(tmp_path, lines) == {"StockholdersEquity": parent}


def test_parse_dfp_a_blank_split_is_not_a_net_income_of_zero(tmp_path) -> None:
    """Sabesp, 2025: a line the company leaves blank ships as 0."""
    figures = _parsed(
        tmp_path,
        [
            ("3.11", "Lucro/Prejuízo Consolidado do Período", "8462059"),
            ("3.11.01", "Atribuído a Sócios da Empresa Controladora", "0"),
            ("3.11.02", "Atribuído a Sócios Não Controladores", "0"),
        ],
    )
    assert figures == {"NetIncome": 8_462_059e3}


def test_resolve_cvm_maps_trading_codes(tmp_path) -> None:
    path = tmp_path / "fca.zip"
    path.write_bytes(_fca_zip().getvalue())
    mapping, unmatched = resolve_cvm(["BBAS3.SA", "INDL4.SA", "DEAD3.SA", "ZZZZ9.SA"], path)
    assert mapping == {"BBAS3.SA": CNPJ_BB, "INDL4.SA": CNPJ_IND}
    assert unmatched == ["DEAD3.SA", "ZZZZ9.SA"]  # delisted line + unknown


class _MultiHttp:
    """URL-keyed fake for fetch_if_stale (the _ZipHttp pattern, several files)."""

    def __init__(self, bodies: dict[str, bytes]) -> None:
        self.bodies = bodies

    def stream(self, method, url, headers=None):
        for fragment, body in self.bodies.items():
            if fragment in url:
                return _Resp(body)
        return _Resp(b"", status=404)


class _Resp:
    def __init__(self, body: bytes, status: int = 200) -> None:
        self.status_code = status
        self._body = body
        self.headers = {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"http {self.status_code}")

    def iter_bytes(self, chunk_size: int = 0):
        yield self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _seed_br_universe(tmp_path, monkeypatch) -> None:
    from crible.universe import bootstrap_universe

    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    con = duckdb.connect(str(tmp_path / "crible.duckdb"))
    bootstrap_universe(
        con,
        pd.DataFrame(
            [
                {
                    "symbol": "BBAS3.SA",
                    "name": "BB",
                    "country": "Brazil",
                    "sector": "F",
                    "industry": "B",
                    "exchange": "SAO",
                    "currency": "BRL",
                    "market_cap": "Large Cap",
                    "isin": None,
                },
            ]
        ),
    )
    con.close()


def test_run_cvm_accumulates_years_into_one_frame(tmp_path, monkeypatch) -> None:
    """Two yearly ZIPs → ONE income frame holding both periods (per-year
    writes would shadow each other in the newest-file raw layer)."""
    from crible.ingest.enrichment import run_cvm

    _seed_br_universe(tmp_path, monkeypatch)
    http = _MultiHttp(
        {
            "fca_cia_aberta": _fca_zip().getvalue(),
            "dfp_cia_aberta_2024": _dfp_zip(2024).getvalue(),
            "dfp_cia_aberta_2025": _dfp_zip(2025).getvalue(),
            "dfp_cia_aberta_2026": _dfp_zip(2026).getvalue(),
        }
    )
    outcome = run_cvm(years=3, limit=10, http=http)
    assert outcome["enriched"] == 1 and outcome["written"] == 1 and outcome["skipped"] is None

    files = sorted(tmp_path.glob("raw/provider=cvm/symbol=BBAS3.SA/income-annual-*.parquet"))
    assert len(files) == 1
    income = pd.read_parquet(files[-1]).set_index("period")
    assert {"2024-12-31", "2025-12-31", "2026-12-31"} <= set(income.index)

    # steady state: identical re-run re-stamps nothing (skip_identical)
    again = run_cvm(years=3, limit=10, http=http)
    assert again["enriched"] == 1 and again["written"] == 0  # current, nothing rewritten
    assert sorted(tmp_path.glob("raw/provider=cvm/symbol=BBAS3.SA/income-annual-*.parquet")) == files


def test_run_cvm_register_fallback_is_not_an_outage(tmp_path, monkeypatch) -> None:
    """January: this year's FCA register is not published yet and last year's
    serves. The stage worked — it used to keep the first 404 as its outage,
    so the status view showed CVM down every January."""
    from datetime import date

    from crible.ingest.enrichment import run_cvm

    _seed_br_universe(tmp_path, monkeypatch)
    year = date.today().year
    http = _MultiHttp(
        {
            f"fca_cia_aberta_{year - 1}": _fca_zip().getvalue(),
            f"dfp_cia_aberta_{year}": _dfp_zip(year).getvalue(),
            f"dfp_cia_aberta_{year - 1}": _dfp_zip(year - 1).getvalue(),
        }
    )
    outcome = run_cvm(years=1, limit=10, http=http)
    assert outcome["enriched"] == 1
    assert outcome["outage"] is None

    # no register at all is still an outage
    (tmp_path / "mirror" / "cvm" / f"fca_{year - 1}.zip").unlink()
    down = run_cvm(years=1, limit=10, http=_MultiHttp({}))
    assert down["outage"] and down["enriched"] == 0


def test_run_cvm_an_unpublished_current_year_is_not_an_outage(tmp_path, monkeypatch) -> None:
    """Early in the year the current DFP file does not exist yet: the closed
    years load and the stage is healthy. A closed year that cannot be fetched
    is a real outage."""
    from datetime import date

    from crible.ingest.enrichment import run_cvm

    _seed_br_universe(tmp_path, monkeypatch)
    year = date.today().year
    bodies = {
        "fca_cia_aberta": _fca_zip().getvalue(),
        f"dfp_cia_aberta_{year - 1}": _dfp_zip(year - 1).getvalue(),
        f"dfp_cia_aberta_{year - 2}": _dfp_zip(year - 2).getvalue(),
    }
    outcome = run_cvm(years=2, limit=10, http=_MultiHttp(bodies))
    assert outcome["years"] == [year - 1, year - 2]
    assert outcome["outage"] is None and outcome["enriched"] == 1

    for stale in (tmp_path / "mirror" / "cvm").glob("dfp_*"):
        stale.unlink()
    del bodies[f"dfp_cia_aberta_{year - 2}"]
    broken = run_cvm(years=2, limit=10, http=_MultiHttp(bodies))
    assert broken["outage"] and str(year - 2) in broken["outage"]


def test_run_cvm_limit_zero_is_a_pure_noop(tmp_path, monkeypatch) -> None:
    from crible.ingest.enrichment import run_cvm

    monkeypatch.setenv("CRIBLE_DATA_DIR", str(tmp_path))
    assert run_cvm(limit=0) == {
        "enriched": 0,
        "written": 0,
        "unmatched": 0,
        "outage": None,
        "skipped": "limit 0",
    }
    assert not (tmp_path / "mirror").exists()


def _refiled(tmp_path, order: tuple[int, int], members: dict[str, dict[int, list[tuple[str, str]]]]):
    """The frames of one company for 2025 whose yearly file holds two revisions,
    given {member: {version: [(code, value)]}}, the rows in ``order``."""
    bodies: dict[str, str] = {}
    for member, versions in members.items():
        rows = [DFP_HEADER]
        for version in order:
            for code, value in versions.get(version, []):
                line = _dfp_line(CNPJ_BB, "ÚLTIMO", "2025-12-31", code, value)
                rows.append(line.replace(";1;X;", f";{version};X;"))
        bodies[f"dfp_cia_aberta_{member}_2025.csv"] = "\n".join(rows)
    path = tmp_path / f"dfp-{order[0]}.zip"
    path.write_bytes(_zip(bodies).getvalue())
    return parse_dfp(path, {CNPJ_BB})[CNPJ_BB]


@pytest.mark.parametrize("order", [(1, 2), (2, 1)])
def test_parse_dfp_a_line_left_blank_never_falls_back_on_the_superseded_revision(tmp_path, order) -> None:
    """Revision 1 gave the parent 80 of a profit of 100. Revision 2 says 120 and
    leaves the split blank (written 0): its own total stands, not the old 80."""
    revisions = {1: [("3.11", "100"), ("3.11.01", "80")], 2: [("3.11", "120"), ("3.11.01", "0")]}
    income = _refiled(tmp_path, order, {"DRE_con": revisions})[("income", "annual")]
    assert income["NetIncome"].tolist() == [120_000.0]


@pytest.mark.parametrize("order", [(1, 2), (2, 1)])
def test_parse_dfp_a_line_left_out_never_comes_from_the_superseded_revision(tmp_path, order) -> None:
    revisions = {1: [("3.01", "1000"), ("3.02", "-400")], 2: [("3.01", "900")]}
    income = _refiled(tmp_path, order, {"DRE_con": revisions})[("income", "annual")]
    assert income["TotalRevenue"].tolist() == [900_000.0]
    assert "CostOfRevenue" not in income.columns


@pytest.mark.parametrize("order", [(1, 2), (2, 1)])
def test_parse_dfp_a_revision_without_consolidated_figures_supersedes_them(tmp_path, order) -> None:
    members = {"DRE_con": {1: [("3.01", "1000")]}, "DRE_ind": {1: [("3.01", "300")], 2: [("3.01", "310")]}}
    income = _refiled(tmp_path, order, members)[("income", "annual")]
    assert income["TotalRevenue"].tolist() == [310_000.0]


def test_run_cvm_reads_a_closed_year_again_within_a_month(tmp_path, monkeypatch) -> None:
    """CVM rebuilds the files of closed years as companies file again: a copy
    kept for a year served the superseded figures for a year."""
    import json
    import time
    from datetime import date

    from crible.ingest.enrichment import run_cvm

    _seed_br_universe(tmp_path, monkeypatch)
    year = date.today().year
    bodies = {f"dfp_cia_aberta_{y}": _dfp_zip(y).getvalue() for y in range(year - 2, year + 1)}
    bodies["fca_cia_aberta"] = _fca_zip().getvalue()
    run_cvm(years=3, limit=10, http=_MultiHttp(bodies))

    meta = tmp_path / "mirror" / "cvm" / f"dfp_{year - 2}.zip.meta.json"
    aged = time.time() - 31 * 24 * 3600
    meta.write_text(json.dumps(json.loads(meta.read_text()) | {"fetched_at": aged}))
    run_cvm(years=3, limit=10, http=_MultiHttp(bodies))
    assert json.loads(meta.read_text())["fetched_at"] > aged


def test_run_cvm_keeps_the_years_whose_archive_was_not_read(tmp_path, monkeypatch) -> None:
    """A clean runner holds no yearly file. When only the newest one came down
    (the budget ran out, an archive answered an error), its single year took
    the place of the five of the published history."""
    import shutil
    from datetime import date

    from crible.ingest.enrichment import run_cvm

    _seed_br_universe(tmp_path, monkeypatch)
    year = date.today().year
    bodies = {f"dfp_cia_aberta_{y}": _dfp_zip(y).getvalue() for y in range(year - 3, year)}
    bodies["fca_cia_aberta"] = _fca_zip().getvalue()

    def night(**served) -> dict[str, float]:
        shutil.rmtree(tmp_path / "mirror", ignore_errors=True)
        outcome = run_cvm(years=3, limit=10, http=_MultiHttp(served))
        assert outcome["enriched"] == 1
        files = sorted(tmp_path.glob("raw/provider=cvm/symbol=BBAS3.SA/income-annual-*.parquet"))
        frame = pd.read_parquet(files[-1])
        assert not frame["period"].duplicated().any()
        return dict(zip(frame["period"], frame["TotalRevenue"]))

    ends = [f"{y}-12-31" for y in range(year - 3, year)]
    assert sorted(night(**bodies)) == ends
    for lost in (year - 3, year - 2):
        assert sorted(night(**{k: v for k, v in bodies.items() if str(lost) not in k})) == ends

    # a year that WAS read says all there is to say about it: a company that
    # took its report back does not keep the figures of the run before
    line = _dfp_line(CNPJ_BB, "ÚLTIMO", f"{year - 1}-12-31", "3.01", "2000")
    bodies[f"dfp_cia_aberta_{year - 1}"] = _zip(
        _no_lines(year - 1) | {f"dfp_cia_aberta_DRE_con_{year - 1}.csv": f"{DFP_HEADER}\n{line}"}
    ).getvalue()
    bodies[f"dfp_cia_aberta_{year - 2}"] = _zip(_no_lines(year - 2)).getvalue()
    assert night(**bodies) == {ends[0]: 1_000_000.0, ends[2]: 2_000_000.0}


def test_run_cvm_does_not_keep_the_years_of_another_company(tmp_path, monkeypatch) -> None:
    import shutil
    from datetime import date

    from crible.ingest.enrichment import run_cvm

    _seed_br_universe(tmp_path, monkeypatch)
    year = date.today().year
    register = _fca_zip().getvalue()
    bodies = {f"dfp_cia_aberta_{y}": _dfp_zip(y).getvalue() for y in (year - 2, year - 1)}
    run_cvm(years=2, limit=10, http=_MultiHttp({**bodies, "fca_cia_aberta": register}))

    shutil.rmtree(tmp_path / "mirror")
    row = f"{CNPJ_IND};2025-01-01;1;2;IND;Ações;;;BBAS3;;Bolsa;B3;B3;2010-01-01;;NM;2010-01-01;"
    register = _zip({"fca_cia_aberta_valor_mobiliario_2025.csv": f"{FCA_HEADER}\n{row}"}).getvalue()
    del bodies[f"dfp_cia_aberta_{year - 2}"]
    run_cvm(years=2, limit=10, http=_MultiHttp({**bodies, "fca_cia_aberta": register}))
    (file,) = tmp_path.glob("raw/provider=cvm/symbol=BBAS3.SA/income-annual-*.parquet")
    assert pd.read_parquet(file)["period"].tolist() == [f"{year - 1}-12-31"]


def test_run_cvm_retires_a_statement_that_was_withdrawn(tmp_path, monkeypatch) -> None:
    """The archive was read and the only balance sheet of the company is not
    in it any more: no file replaced it, so the old one stayed the newest."""
    import shutil
    from datetime import date

    from crible.ingest.enrichment import run_cvm
    from crible.ingest.raw import RawInventory

    _seed_br_universe(tmp_path, monkeypatch)
    year = date.today().year - 1
    register = _fca_zip().getvalue()
    income = f"{DFP_HEADER}\n{_dfp_line(CNPJ_BB, 'ÚLTIMO', f'{year}-12-31', '3.01', '1000')}"
    names = {kind: f"dfp_cia_aberta_{kind}_con_{year}.csv" for kind in ("DRE", "BPA")}

    def night(archive: bytes) -> set[str]:
        shutil.rmtree(tmp_path / "mirror", ignore_errors=True)
        run_cvm(
            years=1,
            limit=10,
            http=_MultiHttp({f"dfp_cia_aberta_{year}": archive, "fca_cia_aberta": register}),
        )
        return {kind for kind, _ in RawInventory.scan(tmp_path).files("cvm", "BBAS3.SA")}

    assert night(_dfp_zip(year).getvalue()) == {"income", "balance"}
    # an archive that came without one of the files withdraws nothing of them
    whole = _no_lines(year) | {names["DRE"]: income}
    for member in ("BPA_con", "BPP_con", "BPP_ind"):
        cut = {name: body for name, body in whole.items() if member not in name}
        assert night(_zip(cut).getvalue()) == {"income", "balance"}, member
    assert night(_zip(whole).getvalue()) == {"income"}


def test_run_cvm_keeps_the_liabilities_an_archive_came_without(tmp_path, monkeypatch) -> None:
    """The assets and the liabilities are two files of one statement: with the
    first alone the balance sheet passed for read, and lost its equity."""
    import shutil
    from datetime import date

    from crible.compute.snapshot import latest_raw_frames
    from crible.ingest.enrichment import run_cvm

    _seed_br_universe(tmp_path, monkeypatch)
    year = date.today().year - 1

    def line(code: str, label: str, value: str) -> str:
        return _dfp_line(CNPJ_BB, "ÚLTIMO", f"{year}-12-31", code, value, label=label)

    assets = f"{DFP_HEADER}\n{line('1', 'Ativo Total', '9000')}"
    equity = f"{DFP_HEADER}\n{line('2.03', 'Patrimônio Líquido', '4000')}"
    whole = _no_lines(year) | {
        f"dfp_cia_aberta_BPA_con_{year}.csv": assets,
        f"dfp_cia_aberta_BPP_con_{year}.csv": equity,
    }
    cut = {name: body for name, body in whole.items() if "BPP" not in name}
    for archive in (whole, cut):
        shutil.rmtree(tmp_path / "mirror", ignore_errors=True)
        body = _zip(archive).getvalue()
        run_cvm(
            years=1,
            limit=10,
            http=_MultiHttp({f"dfp_cia_aberta_{year}": body, "fca_cia_aberta": _fca_zip().getvalue()}),
        )
        (row,) = latest_raw_frames(tmp_path, "BBAS3.SA", provider="cvm")[("balance", "annual")].to_dict(
            "records"
        )
        assert row["TotalAssets"] == 9e6 and row["StockholdersEquity"] == 4e6


def test_run_cvm_an_archive_without_the_consolidated_accounts_replaces_none(tmp_path, monkeypatch) -> None:
    """The individual ones of the same archive took their place: a revenue of
    45 billion for one of 88, and nothing said."""
    import shutil
    from datetime import date

    from crible.compute.snapshot import latest_raw_frames
    from crible.ingest.enrichment import run_cvm

    _seed_br_universe(tmp_path, monkeypatch)
    year = date.today().year - 1

    def night(cut: str) -> tuple[dict, list]:
        shutil.rmtree(tmp_path / "mirror", ignore_errors=True)
        with zipfile.ZipFile(_dfp_zip(year)) as archive:
            body = _zip({n: archive.read(n).decode("latin-1") for n in archive.namelist() if cut not in n})
        http = _MultiHttp(
            {f"dfp_cia_aberta_{year}": body.getvalue(), "fca_cia_aberta": _fca_zip().getvalue()}
        )
        outcome = run_cvm(years=1, limit=10, http=http)
        frame = latest_raw_frames(tmp_path, "BBAS3.SA", provider="cvm")[("income", "annual")]
        return outcome, frame["TotalRevenue"].tolist()

    outcome, revenue = night("no file")
    assert outcome["outage"] is None and revenue == [1e6]
    outcome, revenue = night("DRE_con")
    assert revenue == [1e6] and str(year) in outcome["outage"]


def test_run_cvm_a_new_company_that_filed_nothing_leaves_none_of_the_former(tmp_path, monkeypatch) -> None:
    import shutil
    from datetime import date

    from crible.ingest.enrichment import run_cvm
    from crible.ingest.raw import RawInventory
    from crible.tenure import read_issuers

    _seed_br_universe(tmp_path, monkeypatch)
    year = date.today().year
    bodies = {f"dfp_cia_aberta_{y}": _dfp_zip(y).getvalue() for y in (year - 2, year - 1)}
    run_cvm(years=2, limit=10, http=_MultiHttp({**bodies, "fca_cia_aberta": _fca_zip().getvalue()}))

    row = "22.222.222/0001-22;2025-01-01;1;2;NEW;Ações;;;BBAS3;;Bolsa;B3;B3;2010-01-01;;NM;2010-01-01;"
    bodies["fca_cia_aberta"] = _zip(
        {"fca_cia_aberta_valor_mobiliario_2025.csv": f"{FCA_HEADER}\n{row}"}
    ).getvalue()
    for served, kept in (
        ({k: v for k, v in bodies.items() if str(year - 2) not in k}, True),
        (bodies, False),
    ):
        shutil.rmtree(tmp_path / "mirror")
        run_cvm(years=2, limit=10, http=_MultiHttp(served))
        assert any(tmp_path.glob("raw/provider=cvm/symbol=BBAS3.SA/*.parquet")) is kept
        # nobody reads them until then
        assert not RawInventory.scan(tmp_path).files("cvm", "BBAS3.SA")
        assert read_issuers(tmp_path)["next_issuer"].notna().any() == kept
