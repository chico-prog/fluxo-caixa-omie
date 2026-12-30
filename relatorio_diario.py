"""
relatorio_diario.py
---------------------
Gera fluxo_caixa.html: saldo bancario Omie DO MOMENTO (por conta
corrente), previsao de contas a pagar/receber de D+0/hoje (por
conta corrente e por fornecedor/cliente), e uma projecao de caixa
ACUMULADA para os proximos HORIZONTE_DIAS dias comecando hoje - um
quadro consolidado somando as empresas do grupo e um quadro detalhado
com pagar/receber/saldo de cada empresa. No final, um bordero de
aprovacao (empresa/banco/fornecedor/NF/valor) so das contas a pagar
previstas pra hoje - usado pra aprovacao manual dos pagamentos do dia -
e um quadro de divergencias entre o que foi PREVISTO ontem e o que foi
de fato REALIZADO (baixado no Omie) ontem, pra acompanhar padroes de
atraso/pagamento fora do combinado (ver financeiro.
comparar_previsto_realizado e logs/previsto_diario.csv /
logs/divergencias.csv - a previsao de hoje so vira "comparavel" na
execucao de amanha, entao o primeiro dia desse quadro sai vazio).

Pensado pra rodar todo dia sem ninguem olhando (Task Scheduler): grava um
log de uma linha por execucao em logs/relatorio_diario.csv (sucesso ou
erro) - se um dia a extracao falhar, fica registrado, nao só silencioso.

Uso:
  python relatorio_diario.py
  python relatorio_diario.py --saida "G:/Drives compartilhados/EASYICE/FINANCEIRO/fluxo_caixa.html"
"""

import argparse
import csv
import html
import json
import os
import sys
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import config
import financeiro
from omie_client import OmieError

HORIZONTE_DIAS = 15
SAIDA_PADRAO = os.path.join("saida", "fluxo_caixa.html")
LOG_PADRAO = os.path.join("logs", "relatorio_diario.csv")
PREVISTO_LOG = os.path.join("logs", "previsto_diario.csv")
DIVERGENCIAS_LOG = os.path.join("logs", "divergencias.csv")
NOMES_CACHE = os.path.join("logs", "nomes_fornecedores.json")
_DIAS_SEMANA = ["seg", "ter", "qua", "qui", "sex", "sáb", "dom"]
_CAMPOS_PREVISTO = ["data", "tipo", "empresa", "codigo_lancamento_omie", "fornecedor", "numero_documento", "categoria", "valor"]


def _fmt(v, forcar_sinal=False):
    """1234.5 -> '1.234,50' (padrao BR). None -> travessao."""
    if v is None:
        return "—"
    neg = v < 0
    v = abs(v)
    inteiro, frac = f"{v:,.2f}".split(".")
    inteiro = inteiro.replace(",", ".")
    s = f"{inteiro},{frac}"
    return ("-" if neg else ("+" if forcar_sinal else "")) + s


def _esc(s):
    return html.escape(str(s) if s is not None else "", quote=True)


def _consolidar_top(itens, top_n=8):
    """Agrupa por (fornecedor, categoria) - pega repeticoes do mesmo
    fornecedor/categoria (ex: dezenas de baixas pequenas de maquininha)
    como uma linha so - soma valor e conta ocorrencias. Devolve (top_n
    maiores por valor, quantidade dos demais, soma dos demais)."""
    agrupado = {}
    for it in itens:
        chave = (it["fornecedor"], it["categoria"])
        g = agrupado.setdefault(chave, {"fornecedor": it["fornecedor"], "categoria": it["categoria"], "valor": 0.0, "qtd": 0})
        g["valor"] += it["valor"] or 0
        g["qtd"] += 1
    linhas = sorted(agrupado.values(), key=lambda x: -x["valor"])
    top = linhas[:top_n]
    resto = linhas[top_n:]
    return top, len(resto), sum(l["valor"] for l in resto)


def _linhas_conta(dados_conta):
    """<tr> de cada conta corrente de uma empresa (saldo/receber/pagar/
    projetado), destacando negativo. dados_conta: lista filtrada de
    resumo_fluxo_por_conta pra uma unica empresa."""
    html_linhas = []
    outras = None
    for c in dados_conta:
        if c["conta"].startswith("(outras"):
            outras = c
            continue
        classe = "conta negativa" if (c["saldo_projetado"] or 0) < 0 else "conta"
        flag = '<span class="flag">negativo</span>' if classe == "conta negativa" else ""
        html_linhas.append(
            f'<tr class="{classe}"><td>{_esc(c["banco"])}{flag}</td>'
            f'<td>{_fmt(c["saldo_atual"])}</td><td>{_fmt(c["a_receber_previsto"])}</td>'
            f'<td>{_fmt(c["a_pagar_previsto"])}</td><td>{_fmt(c["saldo_projetado"])}</td></tr>'
        )
    if outras:
        html_linhas.append(
            f'<tr class="outras"><td>Outras contas <span class="dash">— não operacionais / outro banco</span></td>'
            f'<td class="dash">—</td><td>{_fmt(outras["a_receber_previsto"])}</td>'
            f'<td>{_fmt(outras["a_pagar_previsto"])}</td><td class="dash">—</td></tr>'
        )
    return "\n".join(html_linhas)


def _bloco_empresa(nome, dados_conta, totais):
    return f"""
  <div class="empresa">
    <div class="empresa-head">
      <h2>{_esc(nome)}</h2>
      <div class="empresa-totais">
        <div class="t"><span class="tl">Saldo atual</span><span class="tv">{_fmt(totais["saldo_atual_omie"])}</span></div>
        <div class="t"><span class="tl">Receber</span><span class="tv">{_fmt(totais["a_receber_previsto"])}</span></div>
        <div class="t"><span class="tl">Pagar</span><span class="tv">{_fmt(totais["a_pagar_previsto"])}</span></div>
        <div class="t"><span class="tl">Projetado</span><span class="tv{' neg' if totais['saldo_projetado'] < 0 else ''}">{_fmt(totais["saldo_projetado"])}</span></div>
      </div>
    </div>
    <div class="tablewrap">
    <table>
      <thead><tr><th>Conta</th><th>Saldo atual</th><th>Receber</th><th>Pagar</th><th>Projetado</th></tr></thead>
      <tbody>
{_linhas_conta(dados_conta)}
      </tbody>
    </table>
    </div>
  </div>"""


def _linhas_lista(itens, top_n=8):
    if not itens:
        return '<div class="list-empty">Nada previsto para hoje.</div>'
    top, resto_qtd, resto_valor = _consolidar_top(itens, top_n)
    linhas = []
    for l in top:
        sufixo = f" · {l['qtd']} títulos" if l["qtd"] > 1 else ""
        linhas.append(
            f'<div class="list-row"><span class="quem">{_esc(l["fornecedor"])}'
            f'<span class="cat">{_esc(l["categoria"])}{sufixo}</span></span>'
            f'<span class="val">{_fmt(l["valor"])}</span></div>'
        )
    if resto_qtd:
        linhas.append(
            f'<div class="list-row mais"><span class="quem">+ {resto_qtd} outros</span>'
            f'<span class="val">{_fmt(resto_valor)}</span></div>'
        )
    return "\n".join(linhas)


def _bloco_lista_empresa(nome, subtotal, itens):
    return f"""
      <div class="list-empresa">
        <div class="list-empresa-head"><span class="nome">{_esc(nome)}</span><span class="subtotal">{_fmt(subtotal)}</span></div>
{_linhas_lista(itens)}
      </div>"""


def _linhas_bordero(itens):
    """Uma linha por titulo a pagar previsto pra hoje (empresa, banco,
    fornecedor, NF, valor) - ordenado por empresa e, dentro dela, por
    banco (e pelo maior valor), pra facilitar a conferencia/aprovacao
    por lote de transferencia. Fecha cada banco com um subtotal, cada
    empresa com um subtotal, e a tabela inteira com o total geral."""
    if not itens:
        return '<tr><td colspan="5" class="dash" style="text-align:center; font-style:italic;">Nada a pagar hoje.</td></tr>'
    ordenados = sorted(itens, key=lambda i: (i["empresa"], i["banco"], -i["valor"]))

    def _linha_subtotal_banco(banco, valor):
        return f'<tr class="subtotal-banco"><td></td><td colspan="3">Subtotal {_esc(banco)}</td><td>{_fmt(valor)}</td></tr>'

    def _linha_subtotal_empresa(empresa, valor):
        return f'<tr class="subtotal"><td colspan="4">Subtotal {_esc(empresa)}</td><td>{_fmt(valor)}</td></tr>'

    linhas = []
    empresa_atual = banco_atual = None
    subtotal_banco = subtotal_empresa = 0.0
    for i in ordenados:
        if i["empresa"] != empresa_atual:
            if empresa_atual is not None:
                linhas.append(_linha_subtotal_banco(banco_atual, subtotal_banco))
                linhas.append(_linha_subtotal_empresa(empresa_atual, subtotal_empresa))
            empresa_atual, banco_atual = i["empresa"], i["banco"]
            subtotal_banco = subtotal_empresa = 0.0
        elif i["banco"] != banco_atual:
            linhas.append(_linha_subtotal_banco(banco_atual, subtotal_banco))
            banco_atual = i["banco"]
            subtotal_banco = 0.0
        subtotal_banco += i["valor"]
        subtotal_empresa += i["valor"]
        linhas.append(
            f'<tr><td>{_esc(i["empresa"])}</td><td>{_esc(i["banco"])}</td>'
            f'<td>{_esc(i["fornecedor"])}</td><td>{_esc(i["nf"])}</td>'
            f'<td>{_fmt(i["valor"])}</td></tr>'
        )
    linhas.append(_linha_subtotal_banco(banco_atual, subtotal_banco))
    linhas.append(_linha_subtotal_empresa(empresa_atual, subtotal_empresa))
    total = sum(i["valor"] for i in itens)
    linhas.append(
        f'<tr class="total"><td colspan="4">Total geral</td><td>{_fmt(total)}</td></tr>'
    )
    return "\n".join(linhas)


def _linhas_horizonte(periodo, nomes_empresas):
    """Uma linha por dia, com Pagar/Receber/Saldo projetado de cada
    empresa (3 colunas por empresa) - tabela larga, rola horizontalmente
    via .tablewrap."""
    linhas = []
    n_dias = len(next(iter(periodo.values()))["dias"])
    for i in range(n_dias):
        dia_ref = periodo[nomes_empresas[0]]["dias"][i]
        cels = [f'<td>{dia_ref["data"]}</td>']
        for nome in nomes_empresas:
            d = periodo[nome]["dias"][i]
            classe = ' class="neg"' if d["saldo_projetado"] < 0 else ""
            cels.append(
                f'<td>{_fmt(d["a_pagar"])}</td><td>{_fmt(d["a_receber"])}</td>'
                f'<td{classe}>{_fmt(d["saldo_projetado"])}</td>'
            )
        linhas.append("<tr>" + "".join(cels) + "</tr>")
    return "\n".join(linhas)


def _parse_data(s):
    try:
        return datetime.strptime(s, "%d/%m/%Y").date()
    except (TypeError, ValueError):
        return None


def _carregar_cache_nomes(empresa):
    """Nomes de fornecedor/cliente ja resolvidos em execucoes anteriores
    (codigo Omie -> nome), por empresa - evita uma chamada ConsultarCliente
    por fornecedor a cada execucao, ja que agora o relatorio abre o nome
    de todos os titulos dos proximos dias e dos atrasados (centenas)."""
    try:
        with open(NOMES_CACHE, encoding="utf-8") as f:
            bruto = json.load(f).get(empresa, {})
    except (OSError, ValueError):
        return {}
    cache = {}
    for k, v in bruto.items():
        try:
            cache[int(k)] = v
        except ValueError:
            continue
    return cache


def _salvar_cache_nomes(caches_por_empresa):
    """Grava no disco so os nomes realmente resolvidos (nao o codigo
    usado como reserva quando a consulta falha)."""
    try:
        with open(NOMES_CACHE, encoding="utf-8") as f:
            total = json.load(f)
    except (OSError, ValueError):
        total = {}
    for empresa, cache in caches_por_empresa.items():
        atual = total.setdefault(empresa, {})
        for codigo, nome in cache.items():
            if nome and nome != str(codigo):
                atual[str(codigo)] = nome
    os.makedirs(os.path.dirname(NOMES_CACHE) or ".", exist_ok=True)
    with open(NOMES_CACHE, "w", encoding="utf-8") as f:
        json.dump(total, f, ensure_ascii=False)


def _numero_nf(t):
    """Numero da nota do titulo, sem zeros a esquerda e sem o sufixo de
    parcela (ex.: "00039214" -> "39214", "000082363/001" -> "82363").
    Vazio se o titulo nao tem nota (ex.: adiantamento)."""
    bruto = str(t.get("numero_documento_fiscal") or t.get("numero_documento") or "").split("/")[0].strip()
    if not any(c.isdigit() for c in bruto):
        return ""
    return bruto.lstrip("0") or "0"


def _agrupar_fornecedor(itens):
    """Soma os titulos por fornecedor/cliente (varias empresas e categorias
    podem aparecer no mesmo nome) - maior valor primeiro."""
    grupos = {}
    for it in itens:
        nome = it["fornecedor"]
        g = grupos.setdefault(nome, {
            "fornecedor": nome, "valor": 0.0, "qtd": 0,
            "empresas": set(), "categorias": set(), "desde": None, "nfs": [],
        })
        g["valor"] += it["valor"] or 0
        g["qtd"] += 1
        g["empresas"].add(it["empresa"])
        g["categorias"].add(it["categoria"])
        nf = it.get("nf")
        if nf and nf not in g["nfs"]:
            g["nfs"].append(nf)
        dt = _parse_data(it.get("previsao"))
        if dt and (g["desde"] is None or dt < g["desde"]):
            g["desde"] = dt
    return sorted(grupos.values(), key=lambda g: -g["valor"])


def _painel_fornecedores(titulo, itens, mostrar_desde=False):
    """Painel (lista de fornecedores/clientes com valor) usado nas linhas
    que se abrem ao clicar - um dia da projecao ou uma empresa em atraso."""
    if not itens:
        return (
            f'<div class="painel"><div class="painel-head"><span>{_esc(titulo)}</span><span class="pv dash">—</span></div>'
            '<div class="list-empty">Nada previsto.</div></div>'
        )
    total = sum(i["valor"] or 0 for i in itens)
    linhas = []
    for g in _agrupar_fornecedor(itens):
        cats = sorted(g["categorias"])
        cat_txt = cats[0] if len(cats) == 1 else f"{cats[0]} +{len(cats) - 1}"
        partes = [" / ".join(sorted(g["empresas"])), cat_txt]
        if g["qtd"] > 1:
            partes.append(f'{g["qtd"]} títulos')
        if mostrar_desde and g["desde"]:
            partes.append("desde " + g["desde"].strftime("%d/%m/%Y"))
        nfs = sorted(g["nfs"], key=lambda x: (not x.isdigit(), int(x) if x.isdigit() else 0, x))
        txt_nf = ""
        if nfs:
            txt_nf = "NF " + " · ".join(nfs[:8]) + (f" · +{len(nfs) - 8}" if len(nfs) > 8 else "")
        linhas.append(
            f'<div class="list-row"><span class="quem">{_esc(g["fornecedor"])}'
            f'<span class="cat">{_esc(" · ".join(partes))}</span>'
            + (f'<span class="nfs">{_esc(txt_nf)}</span>' if txt_nf else "")
            + '</span>'
            f'<span class="val">{_fmt(g["valor"])}</span></div>'
        )
    return (
        f'<div class="painel"><div class="painel-head"><span>{_esc(titulo)} · {len(itens)} título(s)</span>'
        f'<span class="pv">{_fmt(total)}</span></div><div class="painel-corpo">' + "\n".join(linhas) + "</div></div>"
    )


def _linhas_consolidado_grupo(periodo, nomes_empresas, detalhe_dia=None):
    """Uma linha por dia com Pagar/Receber/Saldo projetado somados de
    TODAS as empresas do grupo - visao unica do caixa consolidado. Com
    detalhe_dia ({"pagar": {data: [itens]}, "receber": {...}}), cada dia
    que tem titulos vira clicavel e abre, logo abaixo, a lista por
    fornecedor/cliente (pagar e receber lado a lado)."""
    detalhe_dia = detalhe_dia or {"pagar": {}, "receber": {}}
    linhas = []
    n_dias = len(next(iter(periodo.values()))["dias"])
    for i in range(n_dias):
        dia_ref = periodo[nomes_empresas[0]]["dias"][i]
        data = dia_ref["data"]
        pagar = sum(periodo[nome]["dias"][i]["a_pagar"] for nome in nomes_empresas)
        receber = sum(periodo[nome]["dias"][i]["a_receber"] for nome in nomes_empresas)
        saldo = sum(periodo[nome]["dias"][i]["saldo_projetado"] for nome in nomes_empresas)
        classe = "cs neg" if saldo < 0 else "cs"
        dt = _parse_data(data)
        semana = f' <span class="dsem">{_DIAS_SEMANA[dt.weekday()]}</span>' if dt else ""
        its_p = detalhe_dia["pagar"].get(data, [])
        its_r = detalhe_dia["receber"].get(data, [])
        # classes cp/cr/cs e data-dia: o filtro por cliente/fornecedor (JS_FILTRO)
        # recalcula essas celulas dia a dia
        valores = f'<td class="cp">{_fmt(pagar)}</td><td class="cr">{_fmt(receber)}</td><td class="{classe}">{_fmt(saldo)}</td>'
        if not (its_p or its_r):
            linhas.append(f'<tr data-dia="{data}"><td>{data}{semana}</td>{valores}</tr>')
            continue
        alvo = "det-" + data.replace("/", "-")
        botao = (
            f'<label class="dia-btn"><input type="checkbox" class="chk" aria-label="Ver fornecedores de {data}">'
            f'<span class="chev">▸</span>{data}{semana}</label>'
        )
        linhas.append(f'<tr class="toggle-linha" data-alvo="{alvo}" data-dia="{data}"><td>{botao}</td>{valores}</tr>')
        linhas.append(
            f'<tr class="detalhe" id="{alvo}"><td colspan="4"><div class="painel-grid">'
            f'{_painel_fornecedores("A pagar em " + data[:5], its_p)}'
            f'{_painel_fornecedores("A receber em " + data[:5], its_r)}'
            "</div></td></tr>"
        )
    return "\n".join(linhas)


def _dados_filtro(detalhe_dia):
    """JSON (dentro de <script type="application/json">) com, por dia, os
    fornecedores/clientes e o valor (somado por nome) - e o que o filtro da
    tabela consolidada le pra recalcular A pagar / A receber de um nome so."""
    saida = {}
    for tipo, chave in (("pagar", "p"), ("receber", "r")):
        for data, itens in detalhe_dia[tipo].items():
            soma = {}
            for it in itens:
                nome = it["fornecedor"]
                soma[nome] = soma.get(nome, 0.0) + (it["valor"] or 0)
            saida.setdefault(data, {"p": [], "r": []})[chave] = [[n, round(v, 2)] for n, v in sorted(soma.items())]
    # "</" dentro do JSON fecharia a tag <script> antes da hora
    return json.dumps(saida, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")


_TIPOS_DOC_LOJA = ("CRC", "CRD", "PIX", "DIN", "CRT")


def _eh_venda_loja(t):
    """Venda de loja (cupom NFC-e pago em cartao/PIX/dinheiro, importada do
    PDV): fica 'em aberto' no Omie so por falta de baixa/conciliacao e nao
    tem cliente a cobrar. Achado real (2026-11-11): eram ~2.260 titulos
    (R$ 141 mil) inflando o 'a receber em atraso' da Matriz - o painel do
    Omie nao conta esses."""
    return t.get("codigo_tipo_documento") in _TIPOS_DOC_LOJA and t.get("id_origem") == "APIR"


def _celula_atraso(itens, hoje, loja=None, classe=""):
    """`loja` = (qtd, valor) das vendas de loja sem baixa, mostradas a parte
    e FORA do total da celula. `classe` (ap/ar) marca a celula pro filtro por
    cliente/fornecedor (JS_FILTRO_ATRASO) recalcular."""
    nota_loja = ""
    if loja and loja[0]:
        nota_loja = (
            f'<div class="s loja-nota">+ {loja[0]} venda(s) de loja (cartão/PIX) sem baixa, '
            f'{_fmt(loja[1])} — fora do total</div>'
        )
    if not itens:
        return f'<td class="dash {classe}">—{nota_loja}</td>'
    total = sum(i["valor"] or 0 for i in itens)
    datas = [d for d in (_parse_data(i.get("previsao")) for i in itens) if d]
    mais_antigo = f" · mais antigo há {(hoje - min(datas)).days} dias" if datas else ""
    return (
        f'<td class="{classe}"><div class="v">{_fmt(total)}</div>'
        f'<div class="s">{len(itens)} título(s){mais_antigo}</div>{nota_loja}</td>'
    )


def _dados_filtro_atraso(atrasados, nomes_empresas, hoje):
    """JSON pro filtro da tabela de atrasos: por empresa, os nomes (somados)
    com valor, qtd de titulos e ha quantos dias o mais antigo esta atrasado.
    Fica de fora a venda de loja (ja e mostrada a parte, fora do total)."""
    saida = {}
    for nome in nomes_empresas:
        saida[nome] = {}
        for tipo, chave in (("pagar", "p"), ("receber", "r")):
            grupos = {}
            for i in atrasados.get(nome, {}).get(tipo, []):
                if i.get("loja"):
                    continue
                g = grupos.setdefault(i["fornecedor"], [0.0, 0, None])
                g[0] += i["valor"] or 0
                g[1] += 1
                d = _parse_data(i.get("previsao"))
                if d and (g[2] is None or d < g[2]):
                    g[2] = d
            saida[nome][chave] = [
                [n, round(g[0], 2), g[1], (hoje - g[2]).days if g[2] else 0] for n, g in sorted(grupos.items())
            ]
    return json.dumps(saida, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")


def _linhas_atrasados(atrasados, nomes_empresas, hoje):
    """Uma linha por empresa com o A PAGAR e o A RECEBER em atraso (titulo
    em aberto com data de previsao anterior a hoje - o mesmo criterio do
    status ATRASADO do Omie). Clicando na empresa abre a lista por
    fornecedor/cliente. Fecha com o total do grupo."""
    linhas = []
    tot_p, tot_r, n_p, n_r = 0.0, 0.0, 0, 0
    n_loja, tot_loja = 0, 0.0
    for nome in nomes_empresas:
        its_p = atrasados.get(nome, {}).get("pagar", [])
        todos_r = atrasados.get(nome, {}).get("receber", [])
        its_r = [i for i in todos_r if not i.get("loja")]
        its_loja = [i for i in todos_r if i.get("loja")]
        tot_p += sum(i["valor"] or 0 for i in its_p)
        tot_r += sum(i["valor"] or 0 for i in its_r)
        n_p += len(its_p)
        n_r += len(its_r)
        n_loja += len(its_loja)
        tot_loja += sum(i["valor"] or 0 for i in its_loja)
        loja = (len(its_loja), sum(i["valor"] or 0 for i in its_loja))
        celulas = f'{_celula_atraso(its_p, hoje, None, "ap")}{_celula_atraso(its_r, hoje, loja, "ar")}'
        if not (its_p or its_r):
            linhas.append(f'<tr data-emp="{_esc(nome)}"><td>{_esc(nome)}</td>{celulas}</tr>')
            continue
        alvo = "atr-" + "".join(c if c.isalnum() else "-" for c in nome)
        botao = (
            f'<label class="dia-btn"><input type="checkbox" class="chk" aria-label="Ver fornecedores de {_esc(nome)}">'
            f'<span class="chev">▸</span>{_esc(nome)}</label>'
        )
        linhas.append(f'<tr class="toggle-linha" data-alvo="{alvo}" data-emp="{_esc(nome)}"><td>{botao}</td>{celulas}</tr>')
        linhas.append(
            f'<tr class="detalhe" id="{alvo}"><td colspan="3"><div class="painel-grid">'
            f'{_painel_fornecedores("A pagar em atraso", its_p, mostrar_desde=True)}'
            f'{_painel_fornecedores("A receber em atraso", its_r, mostrar_desde=True)}'
            "</div></td></tr>"
        )
    linhas.append(
        f'<tr class="total"><td>Total do grupo</td>'
        f'<td class="ap"><div class="v">{_fmt(tot_p)}</div><div class="s">{n_p} título(s)</div></td>'
        f'<td class="ar"><div class="v">{_fmt(tot_r)}</div><div class="s">{n_r} título(s)</div>'
        + (f'<div class="s loja-nota">+ {n_loja} venda(s) de loja sem baixa, {_fmt(tot_loja)} — fora do total</div>' if n_loja else "")
        + "</td></tr>"
    )
    return "\n".join(linhas)


CSS_EXTRA = """
  .dica{font-size:12.5px; color:var(--ink-muted); margin:-4px 0 12px;}
  .dia-btn{all:unset; cursor:pointer; display:inline-flex; align-items:center; gap:7px; font:inherit; color:inherit;}
  .chk{position:absolute; opacity:0; width:1px; height:1px; margin:0;}
  .dia-btn:has(.chk:focus-visible){outline:2px solid var(--accent); outline-offset:3px; border-radius:4px;}
  .chev{display:inline-block; width:10px; font-size:10px; color:var(--accent); transition:transform .15s;}
  tr.toggle-linha{cursor:pointer;}
  tr.toggle-linha:hover td{background:var(--accent-soft);}
  tr.toggle-linha:has(.chk:checked) .chev{transform:rotate(90deg);}
  tr.toggle-linha:has(.chk:checked) td{background:var(--accent-soft);}
  .dsem{font-family:"IBM Plex Sans", sans-serif; font-size:10.5px; color:var(--ink-faint); text-transform:uppercase; letter-spacing:.04em;}
  tr.detalhe{display:none;}
  tr.toggle-linha:has(.chk:checked) + tr.detalhe{display:table-row;}
  table.horizon tr.detalhe > td, table.atraso tr.detalhe > td{padding:14px 18px 18px; background:var(--surface-2); text-align:left; font-family:"IBM Plex Sans", sans-serif; white-space:normal; color:var(--ink);}
  .painel-grid{display:grid; grid-template-columns:1fr 1fr; gap:16px;}
  .painel{background:var(--surface); border:1px solid var(--line); border-radius:8px; overflow:hidden;}
  .painel-head{display:flex; justify-content:space-between; align-items:baseline; gap:12px; padding:9px 14px; background:var(--surface); border-bottom:1px solid var(--line); font-size:11.5px; font-weight:600; text-transform:uppercase; letter-spacing:.04em; color:var(--ink-muted);}
  .painel-head .pv{font-family:"IBM Plex Mono", monospace; font-size:12.5px; color:var(--ink); letter-spacing:0;}
  .painel-corpo{max-height:340px; overflow-y:auto;}
  .painel .list-row{padding:6px 14px; border-top:1px solid var(--line);}
  .painel .list-row:first-child{border-top:none;}
  .painel .list-row .nfs{display:block; margin-top:2px; font-family:"IBM Plex Mono", monospace; font-size:10.5px; color:var(--ink-muted); line-height:1.4; word-break:break-word;}
  table.atraso{margin-bottom:34px;}
  table.atraso th, table.atraso td{text-align:right;}
  table.atraso th:first-child, table.atraso td:first-child{text-align:left; font-family:"IBM Plex Sans", sans-serif; font-size:13.5px; color:var(--ink);}
  table.atraso td .v{font-family:"IBM Plex Mono", monospace; font-variant-numeric:tabular-nums; font-weight:600; color:var(--critical);}
  table.atraso td .s{font-family:"IBM Plex Sans", sans-serif; font-size:10.5px; color:var(--ink-faint); margin-top:2px;}
  table.atraso tr.total td{border-top:2px solid var(--line-strong); font-weight:700; background:var(--surface-2);}
  .filtro{display:flex; flex-wrap:wrap; align-items:center; gap:10px 12px; margin:0 0 14px;}
  .filtro[hidden]{display:none;}
  .filtro input{flex:1 1 260px; max-width:440px; padding:9px 16px; border:1px solid var(--line-strong); border-radius:999px; background:var(--surface); color:var(--ink); font-family:"IBM Plex Sans", sans-serif; font-size:13.5px;}
  .filtro input:focus{outline:2px solid var(--accent); outline-offset:2px;}
  .filtro button{padding:8px 16px; border:1px solid var(--line-strong); border-radius:999px; background:var(--surface); color:var(--ink-muted); font-family:"IBM Plex Sans", sans-serif; font-size:12.5px; cursor:pointer;}
  .filtro-info{flex-basis:100%; font-family:"IBM Plex Sans", sans-serif; font-size:12.5px; color:var(--ink-muted); line-height:1.5;}
  table.filtrando .loja-nota{display:none;}
  tr.detalhe.oculto{display:none !important;}
  table.filtrando td.cs{color:var(--ink-faint); font-weight:400;}
  .painel .list-row .entra{flex:none; align-self:center; margin:0; accent-color:var(--accent); cursor:pointer;}
  .painel .list-row .entra + .quem{flex:1;}
  .painel .list-row.fora .quem, .painel .list-row.fora .val{opacity:.45; text-decoration:line-through;}
  .painel .list-row.fora.movido .quem{opacity:1; text-decoration:none;}
  .painel .list-row.vindo{background:var(--warning-soft);}
  .painel .list-row .mov-nota{display:block; font-size:10.5px; font-weight:600; color:var(--warning);}
  .painel .list-row .mov-nota[hidden]{display:none;}
  .painel .list-row .mv{display:inline-block; margin:3px 10px 0 0; padding:0; border:0; background:none; color:var(--accent); font-family:"IBM Plex Sans", sans-serif; font-size:11px; text-decoration:underline; cursor:pointer;}
  .painel .list-row .mv-data{display:block; margin-top:4px; padding:3px 8px; border:1px solid var(--line-strong); border-radius:6px; background:var(--surface); color:var(--ink); font-family:"IBM Plex Sans", sans-serif; font-size:12px;}
  .painel .list-empty[hidden]{display:none;}
  tr.recebeu td:first-child .dsem::after{content:" ↷"; color:var(--warning); font-weight:700;}
  table.bordero input.aprovado{margin:0 8px 0 0; vertical-align:-2px; accent-color:var(--accent); cursor:pointer;}
  table.bordero tr.ok td{background:var(--accent-soft);}
  .bordero-resumo{margin:0 0 10px; font-family:"IBM Plex Sans", sans-serif; font-size:13px; font-weight:600; color:var(--ink-muted);}
  .fora-resumo{display:flex; flex-wrap:wrap; gap:8px; align-items:center; margin:0 0 14px; padding:12px 16px; background:var(--warning-soft); border:1px solid var(--line-strong); border-left:3px solid var(--warning); border-radius:8px; font-family:"IBM Plex Sans", sans-serif;}
  .fora-resumo[hidden]{display:none;}
  .fora-resumo .fora-tit{flex-basis:100%; font-size:13px; font-weight:600; color:var(--ink);}
  .fora-resumo button{padding:5px 12px; border:1px solid var(--line-strong); border-radius:999px; background:var(--surface); color:var(--ink); font-family:"IBM Plex Sans", sans-serif; font-size:12px; cursor:pointer;}
  .fora-resumo button.tudo{font-weight:600; color:var(--accent);}
  @media (max-width:760px){ .painel-grid{grid-template-columns:1fr;} }
  @media print{ .entra, .mv, .mv-data{display:none !important;} }
  @media print{ .chev{display:none;} .dica{display:none;} .filtro{display:none;} }
"""

JS_TOGGLE = """
(function () {
  document.querySelectorAll("tr.toggle-linha").forEach(function (linha) {
    linha.addEventListener("click", function (e) {
      if (e.target.closest("label")) return;
      var c = linha.querySelector(".chk");
      if (c) c.checked = !c.checked;
    });
  });
})();
"""

# Com o filtro ativo, a lista de clientes/fornecedores que abre ao clicar numa linha
# (dia ou empresa) continua funcionando e mostra so os nomes que casam com o filtro,
# com o titulo e o total do painel recalculados. Usado pelos dois filtros abaixo.
JS_PAINEIS = r"""
(function () {
  var fmt = new Intl.NumberFormat("pt-BR", {minimumFractionDigits: 2, maximumFractionDigits: 2});
  function norm(s) { return s.normalize("NFD").replace(/[̀-ͯ]/g, "").toLowerCase(); }
  function num(s) { return parseFloat(s.replace(/\./g, "").replace(",", ".")) || 0; }
  // Cada palavra do filtro precisa aparecer no nome; "%" vale por "qualquer texto"
  // (ex.: bonis%mang acha BONISSIMA MANGABEIRAS). Compartilhado pelos dois filtros.
  var regexes = {};
  function casa(n, tokens) {
    for (var i = 0; i < tokens.length; i++) {
      var t = tokens[i];
      if (t.indexOf("%") < 0) {
        if (n.indexOf(t) < 0) return false;
      } else {
        var re = regexes[t];
        if (!re) {
          re = regexes[t] = new RegExp(t.split("%").map(function (x) {
            return x.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
          }).join(".*"));
        }
        if (!re.test(n)) return false;
      }
    }
    return true;
  }
  window.casaFiltro = casa;
  function paineis(tab, fn) {
    Array.prototype.forEach.call(tab.querySelectorAll("tr.detalhe .painel"), function (p) {
      var cab = p.querySelector(".painel-head"), corpo = p.querySelector(".painel-corpo");
      var spans = cab ? cab.querySelectorAll("span") : [];
      if (!corpo || spans.length < 2) return;   // painel "Nada previsto": nao tem lista
      if (p._tit === undefined) { p._tit = spans[0].textContent; p._val = spans[1].textContent; }
      fn(p, spans, corpo);
    });
  }
  window.filtroPaineis = {
    aplicar: function (tab, tokens) {
      paineis(tab, function (p, spans, corpo) {
        var soma = 0, titulos = 0, visiveis = 0;
        Array.prototype.forEach.call(corpo.querySelectorAll(".list-row"), function (r) {
          var q = r.querySelector(".quem");
          var ok = casa(norm(q && q.firstChild ? q.firstChild.textContent : ""), tokens);
          r.style.display = ok ? "" : "none";
          if (!ok) return;
          visiveis++;
          if (r.classList.contains("fora")) return;
          soma += num(r.querySelector(".val").textContent);
          var cat = r.querySelector(".cat"), m = /(\d+) títulos/.exec(cat ? cat.textContent : "");
          titulos += m ? parseInt(m[1], 10) : 1;
        });
        spans[0].textContent = p._tit.split(" · ")[0] + " · " + titulos + " título(s)";
        spans[1].textContent = visiveis ? fmt.format(soma) : "—";
        var vazio = p.querySelector(".filtro-vazio");
        if (!visiveis && !vazio) {
          vazio = document.createElement("div");
          vazio.className = "list-empty filtro-vazio";
          vazio.textContent = "Nenhum título deste nome.";
          p.appendChild(vazio);
        }
        if (vazio) vazio.style.display = visiveis ? "none" : "";
      });
      this.sincronizar(tab);
    },
    restaurar: function (tab) {
      paineis(tab, function (p, spans, corpo) {
        spans[0].textContent = p._tit;
        spans[1].textContent = p._val;
        Array.prototype.forEach.call(corpo.querySelectorAll(".list-row"), function (r) { r.style.display = ""; });
        var vazio = p.querySelector(".filtro-vazio");
        if (vazio) vazio.style.display = "none";
      });
      this.sincronizar(tab);
    },
    // a linha de detalhe de um dia/empresa escondido pelo filtro tambem some
    sincronizar: function (tab) {
      Array.prototype.forEach.call(tab.querySelectorAll("tr.toggle-linha"), function (tr) {
        var d = tr.nextElementSibling;
        if (d && d.classList.contains("detalhe")) d.classList.toggle("oculto", tr.hidden);
      });
    }
  };
})();
"""

# Filtro por cliente/fornecedor da tabela "Situacao consolidada": recalcula A pagar
# e A receber de cada dia so com os nomes que casam com o texto digitado. Tudo no
# navegador (sem chamar o Omie); le o JSON de _dados_filtro. r"""...""" por causa
# das barras invertidas do JS.
JS_FILTRO = r"""
(function () {
  var tag = document.getElementById("dados-filtro");
  var tab = document.getElementById("tab-consolidado");
  var barra = document.getElementById("filtro-barra");
  if (!tag || !tab || !barra) return;
  var dados;
  try { dados = JSON.parse(tag.textContent); } catch (e) { return; }
  var campo = document.getElementById("filtro-nome");
  var info = document.getElementById("filtro-info");
  var limpar = document.getElementById("filtro-limpar");
  var fmt = new Intl.NumberFormat("pt-BR", {minimumFractionDigits: 2, maximumFractionDigits: 2});
  function norm(s) { return s.normalize("NFD").replace(/[̀-ͯ]/g, "").toLowerCase(); }
  Object.keys(dados).forEach(function (d) {
    ["p", "r"].forEach(function (k) {
      dados[d][k].forEach(function (it) { it.push(norm(it[0])); });
    });
  });
  var linhas = Array.prototype.slice.call(tab.querySelectorAll("tbody tr[data-dia]"));
  linhas.forEach(function (tr) {
    ["cp", "cr", "cs"].forEach(function (c) {
      var td = tr.querySelector("." + c);
      td.setAttribute("data-orig", td.textContent);
    });
    if (tr.querySelector(".cs").classList.contains("neg")) tr.setAttribute("data-neg", "1");
  });
  function casa(nomeNorm, tokens) { return window.casaFiltro(nomeNorm, tokens); }
  function restaurar() {
    tab.classList.remove("filtrando");
    linhas.forEach(function (tr) {
      tr.hidden = false;
      ["cp", "cr", "cs"].forEach(function (c) {
        var td = tr.querySelector("." + c);
        td.textContent = td.getAttribute("data-orig");
      });
      if (tr.getAttribute("data-neg")) tr.querySelector(".cs").classList.add("neg");
    });
    filtroPaineis.restaurar(tab);
    info.textContent = "";
  }
  function aplicar() {
    var q = norm(campo.value).trim();
    if (!q) { restaurar(); return; }
    var tokens = q.split(/\s+/);
    tab.classList.add("filtrando");
    var totP = 0, totR = 0, nomes = {}, dias = 0;
    linhas.forEach(function (tr) {
      var d = dados[tr.getAttribute("data-dia")] || {p: [], r: []};
      var p = 0, r = 0;
      var tem = false;
      if (window.itensDia) d = window.itensDia(tr.getAttribute("data-dia"));   // considera ajustes do usuario
      d.p.forEach(function (it) { if (casa(it[2], tokens)) { tem = true; nomes[it[0]] = 1; if (it[3] !== false) p += it[1]; } });
      d.r.forEach(function (it) { if (casa(it[2], tokens)) { tem = true; nomes[it[0]] = 1; if (it[3] !== false) r += it[1]; } });
      tr.querySelector(".cp").textContent = fmt.format(p);
      tr.querySelector(".cr").textContent = fmt.format(r);
      var cs = tr.querySelector(".cs");
      cs.textContent = "—";
      cs.classList.remove("neg");
      var vazio = !tem;
      tr.hidden = vazio;
      if (!vazio) dias++;
      totP += p; totR += r;
    });
    filtroPaineis.aplicar(tab, tokens);
    var lista = Object.keys(nomes);
    if (!lista.length) {
      info.textContent = "Nada encontrado para “" + campo.value.trim() + "” nos próximos dias.";
      return;
    }
    info.textContent = lista.length + " nome(s): " + lista.slice(0, 5).join(", ") +
      (lista.length > 5 ? " e mais " + (lista.length - 5) : "") +
      " · no período: a pagar R$ " + fmt.format(totP) + " · a receber R$ " + fmt.format(totR) +
      " · " + dias + " dia(s) com movimento (os demais ficam ocultos; o saldo projetado não se aplica a um nome só).";
  }
  var espera = null;
  campo.addEventListener("input", function () { clearTimeout(espera); espera = setTimeout(aplicar, 120); });
  campo.addEventListener("keydown", function (e) { if (e.key === "Escape") { campo.value = ""; aplicar(); } });
  limpar.addEventListener("click", function () { campo.value = ""; aplicar(); campo.focus(); });
  barra.hidden = false;
})();
"""

# Filtro por cliente/fornecedor da tabela "Em atraso": recalcula, por empresa, o A pagar
# e o A receber em atraso so com os nomes que casam, e o total do grupo. Le o JSON de
# _dados_filtro_atraso (venda de loja fica de fora, como no total).
JS_FILTRO_ATRASO = r"""
(function () {
  var tag = document.getElementById("dados-filtro-atraso");
  var tab = document.getElementById("tab-atraso");
  var barra = document.getElementById("filtro-atraso-barra");
  if (!tag || !tab || !barra) return;
  var dados;
  try { dados = JSON.parse(tag.textContent); } catch (e) { return; }
  var campo = document.getElementById("filtro-atraso-nome");
  var info = document.getElementById("filtro-atraso-info");
  var limpar = document.getElementById("filtro-atraso-limpar");
  var fmt = new Intl.NumberFormat("pt-BR", {minimumFractionDigits: 2, maximumFractionDigits: 2});
  function norm(s) { return s.normalize("NFD").replace(/[̀-ͯ]/g, "").toLowerCase(); }
  Object.keys(dados).forEach(function (emp) {
    ["p", "r"].forEach(function (k) {
      (dados[emp][k] || []).forEach(function (it) { it.push(norm(it[0])); });
    });
  });
  var linhas = Array.prototype.slice.call(tab.querySelectorAll("tbody tr[data-emp]"));
  var total = tab.querySelector("tbody tr.total");
  var celulas = Array.prototype.slice.call(tab.querySelectorAll("tbody td.ap, tbody td.ar"));
  celulas.forEach(function (td) { td._html = td.innerHTML; td._classe = td.className; });
  function casa(nomeNorm, tokens) { return window.casaFiltro(nomeNorm, tokens); }
  function escrever(td, valor, qtd, dias) {
    td.textContent = "";
    if (!qtd) { td.className = "dash " + td._classe.replace("dash", "").trim(); td.textContent = "—"; return; }
    td.className = td._classe.replace("dash", "").trim();
    var v = document.createElement("div"); v.className = "v"; v.textContent = fmt.format(valor);
    var s = document.createElement("div"); s.className = "s";
    s.textContent = qtd + " título(s)" + (dias === null ? "" : " · mais antigo há " + dias + " dias");
    td.appendChild(v); td.appendChild(s);
  }
  function restaurar() {
    tab.classList.remove("filtrando");
    linhas.forEach(function (tr) { tr.hidden = false; });
    celulas.forEach(function (td) { td.innerHTML = td._html; td.className = td._classe; });
    filtroPaineis.restaurar(tab);
    info.textContent = "";
  }
  function aplicar() {
    var q = norm(campo.value).trim();
    if (!q) { restaurar(); return; }
    var tokens = q.split(/\s+/);
    tab.classList.add("filtrando");
    var nomes = {}, totP = 0, totR = 0, nP = 0, nR = 0;
    linhas.forEach(function (tr) {
      var emp = tr.getAttribute("data-emp"), d = dados[emp] || {p: [], r: []};
      var res = {p: [0, 0, 0], r: [0, 0, 0]};
      ["p", "r"].forEach(function (k) {
        (d[k] || []).forEach(function (it) {
          if (!casa(it[4], tokens)) return;
          nomes[it[0]] = 1;
          res[k][0] += it[1]; res[k][1] += it[2]; res[k][2] = Math.max(res[k][2], it[3]);
        });
      });
      escrever(tr.querySelector("td.ap"), res.p[0], res.p[1], res.p[2]);
      escrever(tr.querySelector("td.ar"), res.r[0], res.r[1], res.r[2]);
      tr.hidden = !(res.p[1] || res.r[1]);
      totP += res.p[0]; totR += res.r[0]; nP += res.p[1]; nR += res.r[1];
    });
    if (total) {
      escrever(total.querySelector("td.ap"), totP, nP, null);
      escrever(total.querySelector("td.ar"), totR, nR, null);
    }
    filtroPaineis.aplicar(tab, tokens);
    var lista = Object.keys(nomes);
    info.textContent = lista.length
      ? lista.length + " nome(s): " + lista.slice(0, 5).join(", ") + (lista.length > 5 ? " e mais " + (lista.length - 5) : "") +
        " · em atraso: a pagar R$ " + fmt.format(totP) + " · a receber R$ " + fmt.format(totR) +
        " (venda de loja sem baixa fica fora do filtro)."
      : "Nada em atraso para “" + campo.value.trim() + "”.";
  }
  var espera = null;
  campo.addEventListener("input", function () { clearTimeout(espera); espera = setTimeout(aplicar, 120); });
  campo.addEventListener("keydown", function (e) { if (e.key === "Escape") { campo.value = ""; aplicar(); } });
  limpar.addEventListener("click", function () { campo.value = ""; aplicar(); campo.focus(); });
  barra.hidden = false;
})();
"""


# Escolher o que entra na conta (pedido do Chico, 2026-12-30): caixinha em cada lancamento da tabela
# consolidada (desmarcado = fora), "mudar data" (joga o lancamento para outro dia) e botao para tirar um
# nome de todos os dias. So muda a tela deste navegador (localStorage); nao grava nada no Omie.
JS_ESCOLHA = r"""
(function () {
  var tag = document.getElementById("dados-filtro");
  var tab = document.getElementById("tab-consolidado");
  var barra = document.getElementById("filtro-barra");
  if (!tag || !tab || !barra) return;
  var dados;
  try { dados = JSON.parse(tag.textContent); } catch (e) { return; }
  var atraso = {};
  try { atraso = JSON.parse(document.getElementById("dados-filtro-atraso").textContent); } catch (e) {}
  var campo = document.getElementById("filtro-nome");
  var limpar = document.getElementById("filtro-limpar");
  var fmt = new Intl.NumberFormat("pt-BR", {minimumFractionDigits: 2, maximumFractionDigits: 2});
  var CHAVE = "fluxo_fora_v1", CHAVE_M = "fluxo_mover_v1", fora = {}, mover = {};
  try { fora = JSON.parse(localStorage.getItem(CHAVE)) || {}; } catch (e) { fora = {}; }
  try { mover = JSON.parse(localStorage.getItem(CHAVE_M)) || {}; } catch (e) { mover = {}; }
  function norm(s) { return s.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase(); }
  function num(s) { return parseFloat(String(s).replace(/\./g, "").replace(",", ".")) || 0; }
  function chave(d, t, n) { return d + "|" + t + "|" + n; }
  function partes(k) { var x = k.split("|"); return {d: x[0], t: x[1], n: x.slice(2).join("|")}; }
  function ord(d) { return d.slice(6) + d.slice(3, 5) + d.slice(0, 2); }
  function iso(d) { return d.slice(6) + "-" + d.slice(3, 5) + "-" + d.slice(0, 2); }
  function br(v) { return v.slice(8) + "/" + v.slice(5, 7) + "/" + v.slice(0, 4); }
  function titulos(cat) { var m = /(\d+) títulos/.exec(cat || ""); return m ? parseInt(m[1], 10) : 1; }
  function estaFora(d, t, n) { return !!(fora[chave(d, t, n)] || fora[chave("*", t, n)]); }
  function movido(d, t, n) { return !!mover[chave(d, t, n)] && !estaFora(d, t, n); }
  function salvar() {
    try {
      localStorage.setItem(CHAVE, JSON.stringify(fora));
      localStorage.setItem(CHAVE_M, JSON.stringify(mover));
    } catch (e) {}
  }

  var linhas = Array.prototype.slice.call(tab.querySelectorAll("tbody tr[data-dia]"));
  var datas = {}, porData = {};
  linhas.forEach(function (tr) {
    datas[tr.getAttribute("data-dia")] = 1;
    porData[tr.getAttribute("data-dia")] = tr;
    ["cp", "cr", "cs"].forEach(function (c) {
      var td = tr.querySelector("." + c);
      td.setAttribute("data-base", td.textContent);
    });
  });
  var primeiro = linhas[0].getAttribute("data-dia");
  var ultimo = linhas[linhas.length - 1].getAttribute("data-dia");
  function valorNoDia(d, t, n) {
    var achado = null;
    ((dados[d] || {})[t] || []).forEach(function (it) { if (it[0] === n) achado = it[1]; });
    return achado;
  }

  // escolhas de um dia que ja saiu da tabela sao descartadas; as de "todos os dias" ficam
  Object.keys(fora).forEach(function (k) {
    var d = k.split("|")[0];
    if (d !== "*" && !datas[d]) delete fora[k];
  });
  // mudanca de data: vale enquanto o destino nao passou e o titulo continua em aberto. Depois que o dia
  // original passa, o titulo so continua valendo se o mesmo nome ainda aparece no quadro "Em atraso".
  var emAtraso = {};
  Object.keys(atraso).forEach(function (emp) {
    ["p", "r"].forEach(function (t) {
      (atraso[emp][t] || []).forEach(function (it) { emAtraso[t + "|" + it[0]] = (emAtraso[t + "|" + it[0]] || 0) + it[1]; });
    });
  });
  Object.keys(mover).sort().forEach(function (k) {
    var x = partes(k), m = mover[k];
    if (ord(m.para) < ord(primeiro)) { delete mover[k]; return; }
    if (datas[x.d]) {
      if (valorNoDia(x.d, x.t, x.n) === null) delete mover[k];
      return;
    }
    var c = x.t + "|" + x.n;
    if ((emAtraso[c] || 0) >= m.valor - 0.01) emAtraso[c] -= m.valor; else delete mover[k];
  });
  salvar();

  function valorMovido(k) {
    var x = partes(k), v = datas[x.d] ? valorNoDia(x.d, x.t, x.n) : null;
    return v === null ? mover[k].valor : v;
  }
  // [nome, valor, nome normalizado, entra na conta, veio de outra data]
  function itensDia(data) {
    var res = {p: [], r: []};
    ["p", "r"].forEach(function (t) {
      ((dados[data] || {})[t] || []).forEach(function (it) {
        res[t].push([it[0], it[1], norm(it[0]), !(estaFora(data, t, it[0]) || movido(data, t, it[0])), false]);
      });
    });
    Object.keys(mover).forEach(function (k) {
      var x = partes(k);
      if (mover[k].para !== data || estaFora(x.d, x.t, x.n)) return;
      res[x.t].push([x.n, valorMovido(k), norm(x.n), true, true]);
    });
    return res;
  }
  window.itensDia = itensDia;

  function elemento(tagName, classe, texto) {
    var e = document.createElement(tagName);
    if (classe) e.className = classe;
    if (texto !== undefined) e.textContent = texto;
    return e;
  }
  function botao(texto, classe, acao) {
    var b = elemento("button", classe, texto);
    b.type = "button";
    b.addEventListener("click", acao);
    return b;
  }
  function caixinha(nome, data, acao) {
    var cx = elemento("input", "entra");
    cx.type = "checkbox";
    cx.title = "Marcado = entra na conta neste dia";
    cx.setAttribute("aria-label", "Considerar " + nome + " em " + data);
    cx.addEventListener("change", function () { acao(cx.checked); });
    return cx;
  }
  function pedirData(quem, atual, escolher) {
    var antigo = quem.querySelector(".mv-data");
    if (antigo) { antigo.remove(); return; }
    var inp = elemento("input", "mv-data");
    inp.type = "date";
    inp.min = iso(primeiro);
    inp.value = iso(atual);
    inp.setAttribute("aria-label", "Nova data");
    // digitando pelo teclado o navegador avisa "mudou" no meio da data: espera a pessoa terminar
    var espera = null, feito = false;
    function aplicar() {
      clearTimeout(espera);
      if (feito || !inp.value || inp.value < inp.min) return;
      feito = true;
      var escolhida = br(inp.value);
      inp.remove();
      escolher(escolhida);
    }
    inp.addEventListener("change", function () { clearTimeout(espera); espera = setTimeout(aplicar, 900); });
    inp.addEventListener("keydown", function (e) {
      if (e.key === "Enter") aplicar();
      if (e.key === "Escape") { feito = true; clearTimeout(espera); inp.remove(); }
    });
    inp.addEventListener("blur", aplicar);
    quem.appendChild(inp);
    inp.focus();
    if (inp.showPicker) { try { inp.showPicker(); } catch (e) {} }
  }
  function definirData(d, t, n, para, cat, valor) {
    var k = chave(d, t, n);
    delete fora[k];
    if (para === d) delete mover[k]; else mover[k] = {para: para, valor: valor, cat: cat};
    salvar();
    atualizar();
  }

  function incluir(data, tipo, nome) {
    if (fora[chave("*", tipo, nome)]) {   // estava fora em todos os dias: volta so este
      delete fora[chave("*", tipo, nome)];
      Object.keys(dados).forEach(function (d) {
        if (d !== data && dados[d][tipo].some(function (it) { return it[0] === nome; })) fora[chave(d, tipo, nome)] = 1;
      });
    }
    delete fora[chave(data, tipo, nome)];
  }
  function marcar(data, tipo, nome, entra) {
    delete mover[chave(data, tipo, nome)];
    if (entra) incluir(data, tipo, nome); else fora[chave(data, tipo, nome)] = 1;
    salvar();
    atualizar();
  }

  var caixas = [], paineis = [];
  function prepararPainel(p) {
    var spans = p.querySelectorAll(".painel-head span");
    p._base = spans[0].textContent.split(" · ")[0];
    paineis.push(p);
  }
  linhas.forEach(function (tr) {
    var det = tr.nextElementSibling;
    if (!det || !det.classList.contains("detalhe")) return;
    var data = tr.getAttribute("data-dia");
    Array.prototype.forEach.call(det.querySelectorAll(".painel"), function (p, i) {
      var tipo = i === 0 ? "p" : "r";
      prepararPainel(p);
      Array.prototype.forEach.call(p.querySelectorAll(".list-row"), function (row) {
        var q = row.querySelector(".quem");
        var nome = q.firstChild.textContent;
        var cat = q.querySelector(".cat") ? q.querySelector(".cat").textContent : "";
        var cx = caixinha(nome, data, function (marcado) { marcar(data, tipo, nome, marcado); });
        var nota = elemento("span", "mov-nota");
        nota.hidden = true;
        row.insertBefore(cx, q);
        q.appendChild(nota);
        q.appendChild(botao("mudar data", "mv", function () {
          var k = chave(data, tipo, nome);
          pedirData(q, mover[k] ? mover[k].para : data, function (para) {
            definirData(data, tipo, nome, para, cat, valorNoDia(data, tipo, nome));
          });
        }));
        caixas.push({cx: cx, row: row, nota: nota, data: data, tipo: tipo, nome: nome});
      });
    });
  });

  // dia sem nenhum lancamento (ex.: fim de semana) passa a abrir quando recebe um de outra data
  function detalheDe(data) {
    var tr = porData[data], det = tr.nextElementSibling;
    if (det && det.classList.contains("detalhe")) return det;
    var td = tr.cells[0], label = elemento("label", "dia-btn"), chk = elemento("input", "chk");
    chk.type = "checkbox";
    chk.setAttribute("aria-label", "Ver fornecedores de " + data);
    label.appendChild(chk);
    label.appendChild(elemento("span", "chev", "▸"));
    while (td.firstChild) label.appendChild(td.firstChild);
    td.appendChild(label);
    tr.classList.add("toggle-linha");
    tr.addEventListener("click", function (e) { if (!e.target.closest("label")) chk.checked = !chk.checked; });
    det = elemento("tr", "detalhe");
    var celula = elemento("td"), grade = elemento("div", "painel-grid");
    celula.colSpan = 4;
    ["A pagar em ", "A receber em "].forEach(function (titulo) {
      var p = elemento("div", "painel"), cab = elemento("div", "painel-head");
      cab.appendChild(elemento("span", "", titulo + data.slice(0, 5)));
      cab.appendChild(elemento("span", "pv", "—"));
      p.appendChild(cab);
      p.appendChild(elemento("div", "list-empty", "Nada previsto."));
      grade.appendChild(p);
      prepararPainel(p);
    });
    celula.appendChild(grade);
    det.appendChild(celula);
    tr.parentNode.insertBefore(det, tr.nextSibling);
    return det;
  }

  function linhaVinda(k) {
    var x = partes(k), m = mover[k];
    var p = detalheDe(m.para).querySelectorAll(".painel")[x.t === "p" ? 0 : 1];
    var corpo = p.querySelector(".painel-corpo");
    if (!corpo) { corpo = elemento("div", "painel-corpo"); p.appendChild(corpo); }
    var row = elemento("div", "list-row vindo"), q = elemento("span", "quem");
    var cx = caixinha(x.n, m.para, function () { marcar(x.d, x.t, x.n, false); });
    cx.checked = true;
    q.appendChild(document.createTextNode(x.n));
    q.appendChild(elemento("span", "cat", m.cat || ""));
    q.appendChild(elemento("span", "mov-nota", "veio de " + x.d.slice(0, 5)));
    q.appendChild(botao("mudar data", "mv", function () {
      pedirData(q, m.para, function (para) { definirData(x.d, x.t, x.n, para, m.cat, valorMovido(k)); });
    }));
    q.appendChild(botao("desfazer", "mv", function () { delete mover[k]; salvar(); atualizar(); }));
    row.appendChild(cx);
    row.appendChild(q);
    row.appendChild(elemento("span", "val", fmt.format(valorMovido(k))));
    corpo.insertBefore(row, corpo.firstChild);
  }

  var resumo = elemento("div", "fora-resumo");
  resumo.hidden = true;
  barra.parentNode.insertBefore(resumo, barra.nextSibling);

  function montarResumo(totP, totR) {
    var chaves = Object.keys(fora).sort(), movidos = Object.keys(mover).sort();
    resumo.textContent = "";
    resumo.hidden = !(chaves.length || movidos.length);
    if (resumo.hidden) return;
    var texto = [];
    if (chaves.length) texto.push("fora da conta: a pagar R$ " + fmt.format(totP) + " · a receber R$ " + fmt.format(totR));
    if (movidos.length) texto.push("mudados de data: " + movidos.length);
    resumo.appendChild(elemento("div", "fora-tit", "Seus ajustes — " + texto.join(" · ") + ". O saldo projetado abaixo já considera isso."));
    chaves.forEach(function (k) {
      var x = partes(k);
      var rotulo = x.n + " — " + (x.t === "p" ? "a pagar" : "a receber") + " " +
        (x.d === "*" ? "(todos os dias)" : x.d.slice(0, 5)) + "  ✕";
      resumo.appendChild(botao(rotulo, "chip", function () { delete fora[k]; salvar(); atualizar(); }));
    });
    movidos.forEach(function (k) {
      var x = partes(k), para = mover[k].para;
      var rotulo = x.n + " — " + (x.t === "p" ? "a pagar" : "a receber") + " R$ " + fmt.format(valorMovido(k)) + ": " +
        x.d.slice(0, 5) + " → " + para.slice(0, 5) + (ord(para) > ord(ultimo) ? " (depois do período)" : "") +
        (datas[x.d] ? "" : " (ainda em aberto no Omie)") + "  ✕";
      resumo.appendChild(botao(rotulo, "chip", function () { delete mover[k]; salvar(); atualizar(); }));
    });
    resumo.appendChild(botao("Desfazer tudo", "tudo", function () { fora = {}; mover = {}; salvar(); atualizar(); }));
  }

  function atualizar() {
    var ajuste = 0, totP = 0, totR = 0;
    Array.prototype.forEach.call(tab.querySelectorAll(".list-row.vindo"), function (r) { r.remove(); });
    Object.keys(mover).forEach(function (k) {
      var x = partes(k);
      if (datas[mover[k].para] && !estaFora(x.d, x.t, x.n)) linhaVinda(k);
    });
    linhas.forEach(function (tr) {
      var data = tr.getAttribute("data-dia"), d = itensDia(data);
      var sai = {p: 0, r: 0}, entra = {p: 0, r: 0};
      ["p", "r"].forEach(function (t) {
        d[t].forEach(function (it) {
          if (it[4]) entra[t] += it[1];
          else if (!it[3]) sai[t] += it[1];
        });
        ((dados[data] || {})[t] || []).forEach(function (it) {
          if (!estaFora(data, t, it[0])) return;
          if (t === "p") totP += it[1]; else totR += it[1];
        });
      });
      ajuste += sai.p - entra.p - sai.r + entra.r;
      var cp = tr.querySelector(".cp"), cr = tr.querySelector(".cr"), cs = tr.querySelector(".cs");
      var saldo = num(cs.getAttribute("data-base")) + ajuste;
      [[cp, num(cp.getAttribute("data-base")) - sai.p + entra.p],
       [cr, num(cr.getAttribute("data-base")) - sai.r + entra.r], [cs, saldo]].forEach(function (x) {
        var txt = fmt.format(Math.abs(x[1]) < 0.005 ? 0 : x[1]);
        x[0].setAttribute("data-orig", txt);
        x[0].textContent = txt;
      });
      cs.classList.toggle("neg", saldo < -0.005);
      if (saldo < -0.005) tr.setAttribute("data-neg", "1"); else tr.removeAttribute("data-neg");
      tr.classList.toggle("recebeu", entra.p > 0 || entra.r > 0);
    });
    caixas.forEach(function (c) {
      var saiu = estaFora(c.data, c.tipo, c.nome), mudou = movido(c.data, c.tipo, c.nome);
      c.cx.checked = !(saiu || mudou);
      c.row.classList.toggle("fora", saiu || mudou);
      c.row.classList.toggle("movido", mudou);
      c.nota.hidden = !mudou;
      c.nota.textContent = mudou ? "movido para " + mover[chave(c.data, c.tipo, c.nome)].para.slice(0, 5) : "";
    });
    paineis.forEach(function (p) {
      var soma = 0, n = 0, todas = p.querySelectorAll(".list-row");
      Array.prototype.forEach.call(todas, function (r) {
        if (r.classList.contains("fora")) return;
        soma += num(r.querySelector(".val").textContent);
        var cat = r.querySelector(".cat");
        n += titulos(cat ? cat.textContent : "");
      });
      var vazio = p.querySelector(".list-empty:not(.filtro-vazio)");
      if (vazio) vazio.hidden = todas.length > 0;
      p._tit = p._base + (todas.length ? " · " + n + " título(s)" : "");
      p._val = todas.length ? fmt.format(soma) : "—";
      var spans = p.querySelectorAll(".painel-head span");
      spans[0].textContent = p._tit;
      spans[1].textContent = p._val;
    });
    montarResumo(totP, totR);
    if (campo.value.trim()) campo.dispatchEvent(new Event("input"));
  }

  // com um nome digitado no filtro: tirar (ou voltar) esse nome em todos os dias
  function doFiltro() {
    var tokens = norm(campo.value).trim().split(/\s+/), achados = [], visto = {};
    Object.keys(dados).forEach(function (d) {
      ["p", "r"].forEach(function (t) {
        dados[d][t].forEach(function (it) {
          if (!visto[t + "|" + it[0]] && window.casaFiltro(norm(it[0]), tokens)) {
            visto[t + "|" + it[0]] = 1;
            achados.push([t, it[0]]);
          }
        });
      });
    });
    return achados;
  }
  var tirar = botao("Tirar da conta (todos os dias)", "", function () {
    doFiltro().forEach(function (x) { fora[chave("*", x[0], x[1])] = 1; });
    salvar();
    atualizar();
  });
  var voltar = botao("Voltar para a conta", "", function () {
    doFiltro().forEach(function (x) {
      Object.keys(fora).forEach(function (k) {
        if (k.slice(k.indexOf("|") + 1) === x[0] + "|" + x[1]) delete fora[k];
      });
    });
    salvar();
    atualizar();
  });
  var info = document.getElementById("filtro-info");
  barra.insertBefore(tirar, info);
  barra.insertBefore(voltar, info);
  function mostrarBotoes() { tirar.hidden = voltar.hidden = !campo.value.trim(); }
  campo.addEventListener("input", mostrarBotoes);
  campo.addEventListener("keydown", function () { setTimeout(mostrarBotoes, 0); });
  limpar.addEventListener("click", mostrarBotoes);
  mostrarBotoes();
  atualizar();
})();
"""

# Borderô: caixinha para ir marcando o que ja foi aprovado no banco. De proposito NAO guarda nada: ao
# atualizar a pagina as marcas somem (pedido do Chico, 2026-12-30), para nao parecer registro de aprovacao.
JS_BORDERO = r"""
(function () {
  var tab = document.querySelector("table.bordero");
  if (!tab) return;
  var itens = Array.prototype.filter.call(tab.querySelectorAll("tbody tr"), function (tr) {
    return !tr.className && tr.cells.length === 5;
  });
  if (!itens.length) return;
  var fmt = new Intl.NumberFormat("pt-BR", {minimumFractionDigits: 2, maximumFractionDigits: 2});
  function num(s) { return parseFloat(String(s).replace(/\./g, "").replace(",", ".")) || 0; }
  var resumo = document.createElement("div");
  resumo.className = "bordero-resumo";
  resumo.setAttribute("aria-live", "polite");
  tab.parentNode.insertBefore(resumo, tab);
  var caixas = [];
  function contar() {
    var n = 0, feito = 0, total = 0;
    itens.forEach(function (tr, i) {
      var v = num(tr.cells[4].textContent), ok = caixas[i].checked;
      total += v;
      if (ok) { n++; feito += v; }
      tr.classList.toggle("ok", ok);
    });
    resumo.textContent = "Marcados: " + n + " de " + itens.length + " · R$ " + fmt.format(feito) +
      " · falta R$ " + fmt.format(Math.abs(total - feito) < 0.005 ? 0 : total - feito) + " (as marcas somem ao atualizar a página)";
  }
  itens.forEach(function (tr) {
    var cx = document.createElement("input");
    cx.type = "checkbox";
    cx.className = "aprovado";
    cx.autocomplete = "off";
    cx.checked = false;
    cx.setAttribute("aria-label", "Aprovado: " + tr.cells[2].textContent + " " + tr.cells[4].textContent);
    tr.cells[0].insertBefore(cx, tr.cells[0].firstChild);
    caixas.push(cx);
  });
  // "contar" mexe na classe da linha: os itens ja foram escolhidos acima, antes de ganharem classe
  caixas.forEach(function (cx) { cx.addEventListener("change", contar); });
  contar();
})();
"""


TEMPLATE = """<!doctype html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Fluxo de Caixa</title>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Archivo:wght@500;700;800&family=IBM+Plex+Sans:wght@400;500;600&family=IBM+Plex+Mono:wght@400;500;600&display=swap">
<style>
  :root{{
    --bg:#f5f7f5; --surface:#ffffff; --surface-2:#eef2ef;
    --ink:#12231d; --ink-muted:#5c6e66; --ink-faint:#8a9a92;
    --line:#dbe4de; --line-strong:#c3d0c8;
    --accent:#0b6b53; --accent-soft:#e3f1ec;
    --critical:#a92419; --critical-soft:#fbeae8; --critical-line:#e7b8b1;
    --warning:#93590a; --warning-soft:#fbf1de;
  }}
  @media (prefers-color-scheme: dark){{
    :root:not([data-theme="light"]){{
      --bg:#0d1512; --surface:#131e19; --surface-2:#17231d;
      --ink:#e9efeb; --ink-muted:#98a89f; --ink-faint:#657168;
      --line:#243129; --line-strong:#324338;
      --accent:#3fcb9c; --accent-soft:#16342a;
      --critical:#ff7a6b; --critical-soft:#33170f; --critical-line:#5c2c22;
      --warning:#e8b34a; --warning-soft:#2e2510;
    }}
  }}
  :root[data-theme="dark"]{{
    --bg:#0d1512; --surface:#131e19; --surface-2:#17231d;
    --ink:#e9efeb; --ink-muted:#98a89f; --ink-faint:#657168;
    --line:#243129; --line-strong:#324338;
    --accent:#3fcb9c; --accent-soft:#16342a;
    --critical:#ff7a6b; --critical-soft:#33170f; --critical-line:#5c2c22;
    --warning:#e8b34a; --warning-soft:#2e2510;
  }}
  *{{box-sizing:border-box;}}
  body{{background:var(--bg); color:var(--ink); font-family:"IBM Plex Sans", ui-sans-serif, system-ui, sans-serif; padding:40px 20px 64px; margin:0;}}
  .page{{max-width:1000px;margin:0 auto;}}
  .eyebrow{{font-family:"IBM Plex Mono", ui-monospace, monospace; font-size:11.5px; letter-spacing:.12em; text-transform:uppercase; color:var(--accent); font-weight:600; display:flex; align-items:center; gap:8px;}}
  .eyebrow::before{{content:""; width:7px;height:7px;border-radius:50%; background:var(--accent); display:inline-block;}}
  header{{display:flex; justify-content:space-between; align-items:flex-end; gap:24px; flex-wrap:wrap; border-bottom:1px solid var(--line-strong); padding-bottom:22px; margin-bottom:28px;}}
  h1{{font-family:"Archivo", ui-sans-serif, sans-serif; font-weight:800; font-size:clamp(28px,4vw,38px); letter-spacing:-0.01em; text-wrap:balance; margin:6px 0 0; color:var(--ink);}}
  .subline{{font-size:13.5px; color:var(--ink-muted); max-width:46ch; line-height:1.5;}}
  .asof{{text-align:right; font-family:"IBM Plex Mono", monospace; font-size:12px; color:var(--ink-faint); line-height:1.6;}}
  .asof b{{color:var(--ink-muted); font-weight:600;}}
  .kpis{{display:grid; grid-template-columns:repeat(4,1fr); gap:1px; background:var(--line); border:1px solid var(--line); border-radius:10px; overflow:hidden; margin-bottom:34px;}}
  .kpi{{background:var(--surface); padding:18px 20px; display:flex; flex-direction:column; gap:6px;}}
  .kpi .label{{font-size:11.5px; text-transform:uppercase; letter-spacing:.08em; color:var(--ink-faint); font-weight:600;}}
  .kpi .value{{font-family:"IBM Plex Mono", monospace; font-weight:600; font-size:22px; font-variant-numeric:tabular-nums; letter-spacing:-0.01em;}}
  .kpi.negative .value{{color:var(--critical);}}
  .kpi .hint{{font-size:11.5px; color:var(--ink-faint);}}
  .empresa{{margin-bottom:26px; background:var(--surface); border:1px solid var(--line); border-radius:10px; overflow:hidden;}}
  .empresa-head{{display:flex; justify-content:space-between; align-items:center; gap:16px; padding:14px 20px; background:var(--surface-2); border-bottom:1px solid var(--line); flex-wrap:wrap;}}
  .empresa-head h2{{font-family:"Archivo", sans-serif; font-size:16px; font-weight:700; margin:0; letter-spacing:-0.005em;}}
  .empresa-totais{{display:flex; gap:22px; font-family:"IBM Plex Mono", monospace; font-size:13px; font-variant-numeric:tabular-nums;}}
  .empresa-totais .t{{display:flex; flex-direction:column; align-items:flex-end; gap:2px;}}
  .empresa-totais .t .tl{{font-family:"IBM Plex Sans", sans-serif; font-size:10px; text-transform:uppercase; letter-spacing:.06em; color:var(--ink-faint); font-weight:600;}}
  .empresa-totais .t .tv{{font-weight:600;}}
  .empresa-totais .t .tv.neg{{color:var(--critical);}}
  table{{width:100%; border-collapse:collapse;}}
  .tablewrap{{overflow-x:auto;}}
  th{{text-align:right; font-size:10.5px; text-transform:uppercase; letter-spacing:.06em; color:var(--ink-faint); font-weight:600; padding:10px 20px 8px; white-space:nowrap;}}
  th:first-child{{text-align:left;}}
  td{{padding:11px 20px; font-size:13.5px; border-top:1px solid var(--line); white-space:nowrap;}}
  td:not(:first-child){{text-align:right; font-family:"IBM Plex Mono", monospace; font-variant-numeric:tabular-nums;}}
  tr.negativa{{background:var(--critical-soft);}}
  tr.negativa td{{border-top-color:var(--critical-line);}}
  tr.negativa td:last-child{{color:var(--critical); font-weight:600;}}
  tr.outras td{{color:var(--ink-faint); font-style:italic;}}
  tr.outras td:not(:first-child){{font-style:normal;}}
  .dash{{color:var(--ink-faint);}}
  .flag{{display:inline-flex; align-items:center; gap:5px; font-family:"IBM Plex Sans", sans-serif; font-size:10.5px; font-weight:600; letter-spacing:.02em; color:var(--critical); background:var(--critical-soft); border:1px solid var(--critical-line); padding:2px 7px 2px 6px; border-radius:20px; margin-left:9px; vertical-align:1px;}}
  .flag::before{{content:""; width:5px;height:5px;border-radius:50%; background:var(--critical);}}
  .section-title{{font-family:"Archivo", sans-serif; font-size:13px; font-weight:700; text-transform:uppercase; letter-spacing:.06em; color:var(--ink-muted); margin:38px 0 14px; display:flex; align-items:center; gap:10px;}}
  .section-title::after{{content:""; flex:1; height:1px; background:var(--line-strong);}}
  .detail-grid{{display:grid; grid-template-columns:1fr 1fr; gap:18px; margin-bottom:8px;}}
  .listcard{{background:var(--surface); border:1px solid var(--line); border-radius:10px; overflow:hidden;}}
  .listcard-head{{padding:13px 18px; background:var(--surface-2); border-bottom:1px solid var(--line); display:flex; justify-content:space-between; align-items:baseline;}}
  .listcard-head h3{{font-family:"Archivo", sans-serif; font-size:14.5px; font-weight:700; margin:0;}}
  .listcard-head .kind{{font-family:"IBM Plex Mono", monospace; font-size:11px; color:var(--ink-faint);}}
  .list-empresa{{border-bottom:1px solid var(--line);}}
  .list-empresa:last-child{{border-bottom:none;}}
  .list-empresa-head{{display:flex; justify-content:space-between; align-items:baseline; padding:10px 18px 4px;}}
  .list-empresa-head .nome{{font-size:11.5px; font-weight:600; text-transform:uppercase; letter-spacing:.04em; color:var(--ink-muted);}}
  .list-empresa-head .subtotal{{font-family:"IBM Plex Mono", monospace; font-size:12.5px; font-weight:600; font-variant-numeric:tabular-nums;}}
  .list-row{{display:flex; justify-content:space-between; align-items:baseline; gap:14px; padding:7px 18px;}}
  .list-row .quem{{font-size:13px; line-height:1.35;}}
  .list-row .cat{{display:block; font-size:10.5px; color:var(--ink-faint); margin-top:1px;}}
  .list-row .val{{font-family:"IBM Plex Mono", monospace; font-size:13px; font-variant-numeric:tabular-nums; white-space:nowrap; font-weight:500;}}
  .list-row.mais{{padding-top:6px; padding-bottom:10px;}}
  .list-row.mais .quem, .list-row.mais .val{{color:var(--ink-faint); font-style:italic; font-size:12px;}}
  .list-empty{{padding:12px 18px 16px; font-size:12.5px; color:var(--ink-faint); font-style:italic;}}
  table.horizon{{margin-bottom:34px;}}
  table.horizon td, table.horizon th{{text-align:right;}}
  table.horizon td:first-child, table.horizon th:first-child{{text-align:left; font-family:"IBM Plex Mono",monospace; font-size:12px; color:var(--ink-muted);}}
  table.horizon thead tr:first-child th{{border-bottom:1px solid var(--line);}}
  table.horizon thead tr:last-child th:first-child{{text-align:right; font-family:"IBM Plex Mono", monospace; font-size:10.5px; color:var(--ink-faint);}}
  table.horizon td.neg{{color:var(--critical); font-weight:600;}}
  table.bordero{{margin-bottom:34px; table-layout:fixed;}}
  table.bordero th:nth-child(3), table.bordero td:nth-child(3){{white-space:normal; word-break:break-word; width:32%;}}
  table.bordero th:nth-child(1), table.bordero td:nth-child(1){{width:15%;}}
  table.bordero th:nth-child(2), table.bordero td:nth-child(2){{width:14%;}}
  table.bordero th:nth-child(4), table.bordero td:nth-child(4){{width:19%; white-space:normal; word-break:break-word;}}
  table.bordero th:nth-child(5), table.bordero td:nth-child(5){{width:20%;}}
  table.bordero tr.subtotal-banco td{{border-top:1px dashed var(--line-strong); font-weight:500; color:var(--ink-faint); font-style:italic; font-size:12px; padding-top:7px; padding-bottom:7px;}}
  table.bordero tr.subtotal td{{border-top:1px solid var(--line-strong); font-weight:600; color:var(--ink-muted); font-style:italic;}}
  table.bordero tr.total td{{border-top:2px solid var(--line-strong); font-weight:700; background:var(--surface-2);}}
  table.divergencias{{margin-bottom:34px;}}
  table.divergencias td.status{{font-weight:600; text-align:left;}}
  table.divergencias td.status.neg{{color:var(--critical);}}
  table.divergencias td.status.warn{{color:var(--warning);}}
  .callout{{margin:28px 0; padding:16px 20px; background:var(--warning-soft); border:1px solid color-mix(in srgb, var(--warning) 35%, var(--line)); border-left:3px solid var(--warning); border-radius:8px; font-size:13.5px; line-height:1.6; color:var(--ink);}}
  .callout b{{color:var(--warning);}}
  footer{{margin-top:36px; padding-top:18px; border-top:1px solid var(--line); display:grid; gap:8px;}}
  footer p{{font-size:12px; color:var(--ink-faint); line-height:1.6; margin:0; max-width:70ch;}}
  footer p b{{color:var(--ink-muted);}}
  @media (max-width:760px){{ .detail-grid{{grid-template-columns:1fr;}} }}
  @media (max-width:640px){{ .kpis{{grid-template-columns:repeat(2,1fr);}} .empresa-totais{{display:none;}} header{{flex-direction:column; align-items:flex-start;}} .asof{{text-align:left;}} .print-btn{{position:static; margin-bottom:16px; width:100%;}} }}
  .print-btn{{
    position:fixed; top:20px; right:20px; z-index:50;
    font-family:"IBM Plex Sans", sans-serif; font-size:12.5px; font-weight:600;
    padding:9px 18px; border-radius:8px; border:1px solid var(--accent);
    background:var(--accent); color:#fff; cursor:pointer;
    box-shadow:0 2px 10px rgba(0,0,0,.18);
  }}
  .print-btn:hover{{ filter:brightness(1.08); }}
{css_extra}
  @media print{{
    @page{{ size:A4 landscape; margin:10mm; }}
    :root{{
      --bg:#f5f7f5; --surface:#ffffff; --surface-2:#eef2ef;
      --ink:#12231d; --ink-muted:#5c6e66; --ink-faint:#8a9a92;
      --line:#dbe4de; --line-strong:#c3d0c8;
      --accent:#0b6b53; --accent-soft:#e3f1ec;
      --critical:#a92419; --critical-soft:#fbeae8; --critical-line:#e7b8b1;
      --warning:#93590a; --warning-soft:#fbf1de;
    }}
    .print-btn{{display:none !important;}}
    body{{background:#fff; padding:0; font-size:11px;}}
    .page{{max-width:none;}}
    header{{padding-bottom:12px; margin-bottom:16px;}}
    h1{{font-size:22px; margin-top:4px;}}
    .subline{{font-size:11px;}}
    .kpis{{margin-bottom:16px;}}
    .kpi{{padding:10px 12px;}}
    .kpi .value{{font-size:16px;}}
    .empresa{{margin-bottom:14px;}}
    .section-title{{margin:16px 0 8px;}}
    /* .tablewrap tinha rolagem horizontal pra tela - em papel nao tem
       "rolar", so corta o que passar da largura, por isso e essencial
       desligar aqui e compensar com fonte/espacamento bem menores. */
    .tablewrap{{overflow-x:visible !important;}}
    table{{font-size:10px;}}
    th{{padding:5px 8px 4px; font-size:8.5px;}}
    td{{padding:5px 8px; font-size:10px;}}
    .empresa-totais{{font-size:10.5px; gap:14px;}}
    table.horizon{{table-layout:fixed;}}
    table.horizon th, table.horizon td{{font-size:8px !important; padding:2px 3px; overflow:hidden;}}
    table.bordero td:nth-child(3), table.bordero td:nth-child(4){{white-space:normal;}}
    .listcard-head, .list-empresa-head{{padding:8px 12px 3px;}}
    .list-row{{padding:4px 12px;}}
    footer{{margin-top:16px; padding-top:10px;}}
    footer p{{font-size:9.5px;}}
    tr{{break-inside:avoid;}}
    .empresa{{break-inside:avoid;}}
    .section-title{{break-after:avoid;}}
    .empresa-head{{break-after:avoid;}}
  }}
</style>
</head>
<body>
<div class="page">

  <button class="print-btn" type="button" onclick="window.print()">Imprimir / Salvar PDF</button>

  <header>
    <div>
      <div class="eyebrow">Grupo Frutamix · Fluxo de caixa</div>
      <h1>Previsão para hoje</h1>
      <p class="subline">Saldo bancário do Omie no momento da geração cruzado com as contas a pagar e a receber ainda em aberto previstas para hoje, por conta corrente.</p>
    </div>
    <div class="asof">
      Gerado em <b>{gerado_em}</b><br>
      Saldo apurado em <b>{saldo_em}</b> · previsão <b>{data_previsao}</b><br>
      {n_empresas} empresas · {n_bancos} bancos
    </div>
  </header>

  <div class="kpis">
    <div class="kpi"><div class="label">Saldo atual (operacional)</div><div class="value">{saldo_total}</div><div class="hint">saldo do Omie agora, contas operacionais</div></div>
    <div class="kpi"><div class="label">A receber hoje</div><div class="value">{receber_total}</div><div class="hint">previsão de recebimento</div></div>
    <div class="kpi"><div class="label">A pagar hoje</div><div class="value">{pagar_total}</div><div class="hint">previsão de pagamento</div></div>
    <div class="kpi{kpi_proj_classe}"><div class="label">Saldo projetado</div><div class="value">{projetado_total}</div><div class="hint">{n_negativas_texto}</div></div>
  </div>

  <div class="section-title">Em atraso — a pagar e a receber, por empresa</div>
  <p class="dica">Títulos em aberto com previsão anterior a hoje (não entram na projeção abaixo). Pagamento parcial entra só pelo saldo que falta; vendas de loja (cartão/PIX) sem baixa aparecem à parte. Clique na empresa para ver os fornecedores e clientes, ou digite um nome no campo abaixo para ver só o que está em atraso dele (o <b>%</b> vale por qualquer texto: <i>bonis%mang</i>).</p>
  <div class="filtro" id="filtro-atraso-barra" hidden>
    <input id="filtro-atraso-nome" type="search" placeholder="Filtrar por cliente ou fornecedor… (% = qualquer texto)" autocomplete="off" aria-label="Filtrar atrasos por cliente ou fornecedor">
    <button type="button" id="filtro-atraso-limpar">Limpar</button>
    <div id="filtro-atraso-info" class="filtro-info" aria-live="polite"></div>
  </div>
  <div class="tablewrap">
  <table class="atraso" id="tab-atraso">
    <thead><tr><th>Empresa</th><th>A pagar em atraso</th><th>A receber em atraso</th></tr></thead>
    <tbody>
{linhas_atrasados}
    </tbody>
  </table>
  </div>
  <script type="application/json" id="dados-filtro-atraso">{dados_filtro_atraso}</script>

{blocos_empresa}

  <div class="section-title">Detalhamento de hoje, por fornecedor/cliente</div>

  <div class="detail-grid">
    <div class="listcard">
      <div class="listcard-head"><h3>Principais contas a pagar</h3><span class="kind">{pagar_total}</span></div>
{listas_pagar}
    </div>
    <div class="listcard">
      <div class="listcard-head"><h3>Principais contas a receber</h3><span class="kind">{receber_total}</span></div>
{listas_receber}
    </div>
  </div>

  <div class="section-title">Situação consolidada do grupo (acumulada)</div>
  <p class="dica">Clique em um dia para ver os fornecedores e clientes a pagar e a receber. Para ver só um cliente ou fornecedor, digite o nome no campo abaixo (o <b>%</b> vale por qualquer texto: <i>bh%contagem</i>). Desmarque a caixinha de um lançamento para tirá-lo da conta (vale só neste navegador; não muda nada no Omie). Em <b>mudar data</b> você joga o lançamento para outro dia.</p>
  <div class="filtro" id="filtro-barra" hidden>
    <input id="filtro-nome" type="search" placeholder="Filtrar por cliente ou fornecedor… (% = qualquer texto)" autocomplete="off" aria-label="Filtrar por cliente ou fornecedor">
    <button type="button" id="filtro-limpar">Limpar</button>
    <div id="filtro-info" class="filtro-info" aria-live="polite"></div>
  </div>
  <div class="tablewrap">
  <table class="horizon" id="tab-consolidado">
    <thead><tr><th>Dia</th><th>A pagar</th><th>A receber</th><th>Saldo projetado</th></tr></thead>
    <tbody>
{linhas_consolidado}
    </tbody>
  </table>
  </div>
  <script type="application/json" id="dados-filtro">{dados_filtro}</script>

  <div class="section-title">Borderô de aprovação — contas a pagar de hoje</div>
  <div class="tablewrap">
  <table class="bordero">
    <thead><tr><th>Empresa</th><th>Banco</th><th>Fornecedor</th><th>NF</th><th>Valor a pagar</th></tr></thead>
    <tbody>
{linhas_bordero}
    </tbody>
  </table>
  </div>

  <div class="section-title">Divergências de ontem — previsto × realizado ({data_saldo})</div>
  <div class="tablewrap">
  <table class="divergencias">
    <thead><tr><th>Empresa</th><th>Tipo</th><th>Fornecedor</th><th>NF</th><th>Previsto</th><th>Realizado</th><th>Status</th></tr></thead>
    <tbody>
{linhas_divergencias}
    </tbody>
  </table>
  </div>

  <footer>
    <p><b>Saldo atual do Omie</b> — é o saldo do momento em que o relatório foi gerado (inclui os lançamentos de hoje já feitos no Omie, conciliados ou não). A previsão de pagar/receber é de hoje (D+0) e considera só os títulos ainda em aberto, então o que já foi pago ou recebido hoje não conta duas vezes.</p>
    <p><b>Saldo Omie, não saldo bancário confirmado</b> — reflete as baixas lançadas no Omie; a conciliação bancária histórica ainda diverge e não deve ser usada como referência.</p>
    <p><b>Contas operacionais</b> excluem aplicações/investimentos (CDB, Rende Fácil e afins), contas de maquininha/marketplace (PDV) e contas inativas.</p>
    <p><b>Projeção acumulada</b> soma/subtrai dia a dia a partir do saldo atual — cada dia já inclui o efeito dos anteriores, não é o resultado isolado daquele dia. O quadro consolidado soma as {n_empresas} empresas do grupo; o quadro por empresa detalha pagar/receber/saldo de cada uma.</p>
  </footer>

</div>
<script>{js_toggle}</script>
</body>
</html>
"""


def gerar(saida=SAIDA_PADRAO, horizonte_dias=HORIZONTE_DIAS, codigos_banco=None, rastrear_divergencias=True):
    """Uma UNICA coleta por empresa (financeiro.coletar_dados_empresa),
    usada pra derivar as 3 visoes do relatorio (saldo por conta de hoje,
    detalhe por fornecedor de hoje, projecao dos proximos horizonte_dias
    dias) - evita repetir a mesma busca de titulos 3x, importante pra
    rodar todo dia sem ninguem olhando.

    Regra de datas (pedido do Chico, 2026-12-03, por mudanca no fluxo de
    aprovacao): saldo = saldo do MOMENTO no Omie (financeiro.buscar_saldo_atual/
    nSaldoAtual, com os lancamentos de hoje ja feitos). Antes (2026-09-21 a
    2026-12-02) era D-1, o fechamento de ontem (nSaldoAnterior) - ver o
    parametro do_momento de buscar_saldo_atual. Previsao (pagar/receber/
    projetado) = D+0 (hoje), so titulos ainda em aberto, entao o que ja foi
    pago/recebido hoje nao conta duas vezes. O horizonte acumulado comeca
    em D+0 (hoje) e vai ate D+horizonte_dias-1.

    rastrear_divergencias=False pula o log de previsto (logs/previsto_diario.csv)
    e o quadro "Divergencias de ontem" - usado no site da nuvem, que nao tem
    disco persistente."""
    entidades = config.entidades_configuradas()
    if not entidades:
        raise RuntimeError("nenhuma conta com credenciais preenchidas no .env")
    if codigos_banco is None:
        codigos_banco = set(config.BANCOS.keys())

    hoje = datetime.now().date()
    hoje_str = hoje.strftime("%d/%m/%Y")
    data_saldo_str = (hoje - timedelta(days=1)).strftime("%d/%m/%Y")
    datas_horizonte = [(hoje + timedelta(days=i)).strftime("%d/%m/%Y") for i in range(0, horizonte_dias)]
    previsao = datas_horizonte[0]

    blocos = []
    listas_pagar = []
    listas_receber = []
    totais_por_empresa = {}
    periodo = {}
    n_negativas = 0
    bordero_pagar = []
    previsto_hoje = []
    divergencias_ontem = []
    previsto_ontem_por_empresa = _carregar_previsto(PREVISTO_LOG, data_saldo_str) if rastrear_divergencias else {}

    def _processar_empresa(ent):
        """Coleta e processa os dados de UMA empresa - roda em paralelo
        entre empresas (ver ThreadPoolExecutor abaixo), ja que cada uma
        bate numa conta Omie diferente (credenciais separadas) e nao tem
        NENHUMA dependencia entre si. Motivo: em serie, a extracao
        completa (5 empresas) passou de 8 minutos no servico na nuvem
        (achado real, 2026-09-25). Em paralelo, o tempo total fica perto
        do tempo da empresa MAIS LENTA, nao da soma de todas."""
        nome = ent["nome"]
        print(f"--- {nome} ---")
        dados = financeiro.coletar_dados_empresa(ent, corrigir_parciais=False)
        client = dados["client"]
        cache_fornecedor = _carregar_cache_nomes(nome)
        banco_por_ncc = {c["nCodCC"]: config.BANCOS.get(c.get("codigo_banco"), c.get("codigo_banco")) for c in dados["contas"]}
        contas_correntes_desc = {c["nCodCC"]: c.get("descricao", "") for c in dados["contas"]}

        contas_op = [
            c for c in dados["contas"]
            if c.get("inativo") == "N" and c.get("codigo_banco") in codigos_banco
            and financeiro._e_conta_operacional(c.get("descricao"))
        ]
        # Etapa 2 (desempenho, 2026-12-15): 3 grupos de chamadas de METODOS diferentes rodam ao mesmo tempo:
        # (a) saldo parcial dos titulos PAGTO PARCIAL (ListarMovimentos), (b) nomes dos fornecedores/clientes
        # (ConsultarCliente ou listagem em lote) e (c) saldo de cada conta (ListarExtrato).
        datas_set = set(datas_horizonte)
        codigos_nome = set()
        for abertos in (dados["pagar_abertos"], dados["receber_abertos"]):
            for t in abertos:
                d_ = t.get("data_previsao")
                if d_ in datas_set or d_ == previsao:
                    codigos_nome.add(t.get("codigo_cliente_fornecedor"))
                else:
                    dt_ = _parse_data(d_)
                    if dt_ and dt_ < hoje:
                        codigos_nome.add(t.get("codigo_cliente_fornecedor"))

        def _parciais():
            financeiro.corrigir_parciais(client, "pagar", dados["pagar_abertos"])
            financeiro.corrigir_parciais(client, "receber", dados["receber_abertos"])

        def _saldos():
            out = {}
            for c in contas_op:
                try:
                    out[c["nCodCC"]] = financeiro.buscar_saldo_atual(client, c["nCodCC"], hoje_str)
                except OmieError as e:
                    print(f"  [AVISO {nome}/{c.get('descricao')}] {e}")
                    out[c["nCodCC"]] = None
            return out
        with ThreadPoolExecutor(max_workers=3) as ex2:
            f_parc = ex2.submit(_parciais)
            f_nomes = ex2.submit(financeiro.completar_nomes, client, codigos_nome, cache_fornecedor)
            f_saldos = ex2.submit(_saldos)
            f_parc.result()
            f_nomes.result()
            saldos_contas = f_saldos.result()

        contas_info = {}
        for c in contas_op:
            saldo = saldos_contas.get(c["nCodCC"])
            contas_info[c["nCodCC"]] = {
                "banco": config.BANCOS.get(c.get("codigo_banco"), c.get("codigo_banco")),
                "conta": c.get("descricao", ""),
                "saldo": saldo or 0.0,
                "a_pagar": 0.0,
                "a_receber": 0.0,
            }
        saldo_empresa = sum(v["saldo"] for v in contas_info.values())

        outras_pagar_hoje = 0.0
        outras_receber_hoje = 0.0
        itens_pagar_hoje = []
        itens_receber_hoje = []
        pagar_por_dia = {}
        receber_por_dia = {}
        bordero_pagar_empresa = []
        previsto_hoje_empresa = []

        for t in dados["pagar_abertos"]:
            d = t.get("data_previsao")
            valor = t.get("valor_documento") or 0
            pagar_por_dia[d] = pagar_por_dia.get(d, 0) + valor
            if d == previsao:
                ncc = t.get("id_conta_corrente")
                if ncc in contas_info:
                    contas_info[ncc]["a_pagar"] += valor
                else:
                    outras_pagar_hoje += valor
                categoria = dados["categorias_por_codigo"].get(t.get("codigo_categoria") or "", {})
                categoria_desc = categoria.get("descricao") or t.get("codigo_categoria") or "(sem categoria)"
                fornecedor = financeiro.resolver_nome_fornecedor(client, t.get("codigo_cliente_fornecedor"), cache_fornecedor)
                nf = t.get("numero_documento") or "-"
                itens_pagar_hoje.append({
                    "fornecedor": fornecedor,
                    "categoria": categoria_desc,
                    "valor": valor,
                })
                bordero_pagar_empresa.append({
                    "empresa": nome,
                    "banco": banco_por_ncc.get(ncc, "-"),
                    "fornecedor": fornecedor,
                    "nf": nf,
                    "valor": valor,
                })
                previsto_hoje_empresa.append({
                    "data": previsao, "tipo": "pagar", "empresa": nome,
                    "codigo_lancamento_omie": t.get("codigo_lancamento_omie") or "",
                    "fornecedor": fornecedor, "numero_documento": nf,
                    "categoria": categoria_desc, "valor": valor,
                })

        for t in dados["receber_abertos"]:
            d = t.get("data_previsao")
            valor = t.get("valor_documento") or 0
            receber_por_dia[d] = receber_por_dia.get(d, 0) + valor
            if d == previsao:
                ncc = t.get("id_conta_corrente")
                if ncc in contas_info:
                    contas_info[ncc]["a_receber"] += valor
                else:
                    outras_receber_hoje += valor
                categoria = dados["categorias_por_codigo"].get(t.get("codigo_categoria") or "", {})
                categoria_desc = categoria.get("descricao") or t.get("codigo_categoria") or "(sem categoria)"
                fornecedor = financeiro.resolver_nome_fornecedor(client, t.get("codigo_cliente_fornecedor"), cache_fornecedor)
                itens_receber_hoje.append({
                    "fornecedor": fornecedor,
                    "categoria": categoria_desc,
                    "valor": valor,
                })
                previsto_hoje_empresa.append({
                    "data": previsao, "tipo": "receber", "empresa": nome,
                    "codigo_lancamento_omie": t.get("codigo_lancamento_omie") or "",
                    "fornecedor": fornecedor, "numero_documento": t.get("numero_documento") or "-",
                    "categoria": categoria_desc, "valor": valor,
                })

        # Detalhe por fornecedor/cliente dos dias do horizonte (linha clicavel
        # na projecao consolidada) e dos titulos em atraso (previsao < hoje).
        datas_horizonte_set = set(datas_horizonte)
        detalhe_dia = {"pagar": {}, "receber": {}}
        atrasados_empresa = {"pagar": [], "receber": []}
        for tipo, abertos in (("pagar", dados["pagar_abertos"]), ("receber", dados["receber_abertos"])):
            for t in abertos:
                d = t.get("data_previsao")
                if d in datas_horizonte_set:
                    destino = detalhe_dia[tipo].setdefault(d, [])
                else:
                    dt = _parse_data(d)
                    if not dt or dt >= hoje:
                        continue
                    destino = atrasados_empresa[tipo]
                categoria = dados["categorias_por_codigo"].get(t.get("codigo_categoria") or "", {})
                destino.append({
                    "empresa": nome,
                    "fornecedor": financeiro.resolver_nome_fornecedor(client, t.get("codigo_cliente_fornecedor"), cache_fornecedor),
                    "categoria": categoria.get("descricao") or t.get("codigo_categoria") or "(sem categoria)",
                    "valor": t.get("valor_documento") or 0,
                    "previsao": d,
                    "loja": _eh_venda_loja(t),
                    "nf": _numero_nf(t),
                })

        divergencias_empresa = []
        previsto_ontem_empresa = previsto_ontem_por_empresa.get(nome)
        if previsto_ontem_empresa:
            try:
                divergencias_empresa = financeiro.comparar_previsto_realizado(
                    client, nome, data_saldo_str, previsto_ontem_empresa,
                    contas_correntes_desc, dados["categorias_por_codigo"],
                )
            except OmieError as e:
                print(f"  [AVISO {nome}] nao consegui comparar previsto x realizado de ontem ({e})")

        a_pagar_hoje = sum(v["a_pagar"] for v in contas_info.values()) + outras_pagar_hoje
        a_receber_hoje = sum(v["a_receber"] for v in contas_info.values()) + outras_receber_hoje
        totais = {
            "saldo_atual_omie": saldo_empresa,
            "a_pagar_previsto": a_pagar_hoje,
            "a_receber_previsto": a_receber_hoje,
            "saldo_projetado": saldo_empresa + a_receber_hoje - a_pagar_hoje,
        }

        contas_ent = [
            {
                "conta": info["conta"], "banco": info["banco"], "saldo_atual": info["saldo"],
                "a_pagar_previsto": info["a_pagar"], "a_receber_previsto": info["a_receber"],
                "saldo_projetado": info["saldo"] + info["a_receber"] - info["a_pagar"],
            }
            for info in contas_info.values()
        ]
        n_negativas_empresa = sum(1 for c in contas_ent if c["saldo_projetado"] < 0)
        if outras_pagar_hoje or outras_receber_hoje:
            contas_ent.append({
                "conta": "(outras contas - nao operacionais/outro banco)", "banco": "",
                "saldo_atual": None, "a_pagar_previsto": outras_pagar_hoje,
                "a_receber_previsto": outras_receber_hoje, "saldo_projetado": None,
            })

        running = saldo_empresa
        dias_linha = []
        for d in datas_horizonte:
            ap = pagar_por_dia.get(d, 0.0)
            ar = receber_por_dia.get(d, 0.0)
            running = running + ar - ap
            dias_linha.append({"data": d, "a_pagar": ap, "a_receber": ar, "saldo_projetado": running})

        return {
            "nome": nome,
            "totais": totais,
            "bloco_html": _bloco_empresa(nome, contas_ent, totais),
            "lista_pagar_html": _bloco_lista_empresa(nome, a_pagar_hoje, itens_pagar_hoje),
            "lista_receber_html": _bloco_lista_empresa(nome, a_receber_hoje, itens_receber_hoje),
            "n_negativas": n_negativas_empresa,
            "bordero_pagar": bordero_pagar_empresa,
            "previsto_hoje": previsto_hoje_empresa,
            "divergencias": divergencias_empresa,
            "periodo": {"saldo_inicial": saldo_empresa, "dias": dias_linha},
            "detalhe_dia": detalhe_dia,
            "atrasados": atrasados_empresa,
            "cache_nomes": cache_fornecedor,
        }

    with ThreadPoolExecutor(max_workers=len(entidades)) as executor:
        resultados = list(executor.map(_processar_empresa, entidades))

    try:
        _salvar_cache_nomes({r["nome"]: r["cache_nomes"] for r in resultados})
    except OSError as e:
        print(f"  [AVISO] nao consegui gravar o cache de nomes ({e})")

    atrasados = {}
    detalhe_dia_grupo = {"pagar": {}, "receber": {}}
    for r in resultados:
        nome = r["nome"]
        totais_por_empresa[nome] = r["totais"]
        blocos.append(r["bloco_html"])
        listas_pagar.append(r["lista_pagar_html"])
        listas_receber.append(r["lista_receber_html"])
        n_negativas += r["n_negativas"]
        bordero_pagar.extend(r["bordero_pagar"])
        previsto_hoje.extend(r["previsto_hoje"])
        divergencias_ontem.extend(r["divergencias"])
        periodo[nome] = r["periodo"]
        atrasados[nome] = r["atrasados"]
        for tipo in ("pagar", "receber"):
            for d, itens_dia in r["detalhe_dia"][tipo].items():
                detalhe_dia_grupo[tipo].setdefault(d, []).extend(itens_dia)
        for div in r["divergencias"]:
            _log(DIVERGENCIAS_LOG, {
                "data": div["data"], "tipo": div["tipo"], "empresa": div["empresa"],
                "fornecedor": div["fornecedor"], "numero_documento": div["numero_documento"],
                "valor_previsto": div["valor"], "valor_realizado": div["valor_realizado"],
                "status": div["status"],
            })

    if rastrear_divergencias:
        _registrar_previsto(PREVISTO_LOG, previsto_hoje)
    linhas_divergencias = _linhas_divergencias(divergencias_ontem, bool(previsto_ontem_por_empresa))

    nomes_empresas = [ent["nome"] for ent in entidades]
    linhas_consolidado = _linhas_consolidado_grupo(periodo, nomes_empresas, detalhe_dia_grupo)
    dados_filtro = _dados_filtro(detalhe_dia_grupo)
    linhas_atrasados = _linhas_atrasados(atrasados, nomes_empresas, hoje)
    dados_filtro_atraso = _dados_filtro_atraso(atrasados, nomes_empresas, hoje)

    saldo_total = sum(t["saldo_atual_omie"] for t in totais_por_empresa.values())
    pagar_total = sum(t["a_pagar_previsto"] for t in totais_por_empresa.values())
    receber_total = sum(t["a_receber_previsto"] for t in totais_por_empresa.values())
    projetado_total = saldo_total + receber_total - pagar_total
    bancos_alvo = codigos_banco

    html_final = TEMPLATE.format(
        gerado_em=datetime.now().strftime("%d/%m/%Y %H:%M"),
        data_saldo=data_saldo_str,
        saldo_em=datetime.now().strftime("%d/%m/%Y %H:%M"),
        data_previsao=previsao,
        n_empresas=len(entidades),
        n_bancos=len(bancos_alvo),
        saldo_total="R$ " + _fmt(saldo_total),
        receber_total="R$ " + _fmt(receber_total),
        pagar_total="R$ " + _fmt(pagar_total),
        projetado_total="R$ " + _fmt(projetado_total),
        kpi_proj_classe=" negative" if projetado_total < 0 else "",
        n_negativas_texto=(
            "nenhuma conta negativa hoje" if n_negativas == 0
            else f"1 conta fica negativa hoje" if n_negativas == 1
            else f"{n_negativas} contas ficam negativas hoje"
        ),
        blocos_empresa="\n".join(blocos),
        listas_pagar="\n".join(listas_pagar),
        listas_receber="\n".join(listas_receber),
        linhas_consolidado=linhas_consolidado,
        dados_filtro=dados_filtro,
        linhas_atrasados=linhas_atrasados,
        dados_filtro_atraso=dados_filtro_atraso,
        css_extra=CSS_EXTRA,
        js_toggle=JS_TOGGLE + JS_PAINEIS + JS_FILTRO + JS_ESCOLHA + JS_FILTRO_ATRASO + JS_BORDERO,
        linhas_bordero=_linhas_bordero(bordero_pagar),
        linhas_divergencias=linhas_divergencias,
    )

    os.makedirs(os.path.dirname(saida) or ".", exist_ok=True)
    with open(saida, "w", encoding="utf-8") as f:
        f.write(html_final)

    return {
        "saida": os.path.abspath(saida),
        "saldo_total": saldo_total,
        "pagar_total": pagar_total,
        "receber_total": receber_total,
        "n_negativas": n_negativas,
        "n_divergencias": len(divergencias_ontem),
    }


def _log(caminho, linha):
    novo = not os.path.exists(caminho)
    os.makedirs(os.path.dirname(caminho) or ".", exist_ok=True)
    with open(caminho, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(linha.keys()))
        if novo:
            w.writeheader()
        w.writerow(linha)


def _registrar_previsto(caminho, linhas):
    """Acrescenta ao log historico (logs/previsto_diario.csv) o que foi
    previsto pra hoje - vira o "previsto" contra o qual a proxima execucao
    (amanha) compara o que foi de fato baixado (financeiro.
    comparar_previsto_realizado). Uma linha por titulo, nao por empresa -
    precisa do codigo_lancamento_omie individual pra casar depois."""
    for linha in linhas:
        _log(caminho, linha)


def _carregar_previsto(caminho, data):
    """Le do log historico as linhas previstas pra `data` (DD/MM/AAAA),
    agrupadas por empresa - usadas pra comparar contra o realizado dessa
    mesma data. Devolve {} se o log ainda nao existe (primeira execucao,
    nada pra comparar ainda) ou nao tem nada pra essa data."""
    if not os.path.exists(caminho):
        return {}
    por_empresa = {}
    with open(caminho, newline="", encoding="utf-8") as f:
        for linha in csv.DictReader(f):
            if linha.get("data") != data:
                continue
            linha["valor"] = float(linha["valor"]) if linha.get("valor") not in (None, "") else 0.0
            por_empresa.setdefault(linha["empresa"], []).append(linha)
    return por_empresa


def _linhas_divergencias(itens, existiam_dados_ontem):
    """Uma linha por divergencia entre o previsto (log de ontem) e o
    realizado (baixas de ontem no Omie) - ver financeiro.
    comparar_previsto_realizado. So aparece o que NAO bateu certinho."""
    if not existiam_dados_ontem:
        return (
            '<tr><td colspan="7" class="dash" style="text-align:center; font-style:italic;">'
            "Ainda não há previsão registrada de ontem pra comparar — a partir de amanhã esse quadro já aparece preenchido.</td></tr>"
        )
    if not itens:
        return (
            '<tr><td colspan="7" style="text-align:center; font-style:italic; color:var(--accent);">'
            "Nenhuma divergência ontem — tudo que estava previsto bateu com o que foi baixado no Omie.</td></tr>"
        )
    rotulo_status = {
        "NAO_REALIZADO": "Não baixado",
        "VALOR_DIFERENTE": "Valor diferente",
        "FORA_DA_PREVISAO": "Fora da previsão",
    }
    ordenados = sorted(itens, key=lambda i: (i["empresa"], i["status"], -(i["valor"] or i["valor_realizado"] or 0)))
    linhas = []
    for i in ordenados:
        classe = " neg" if i["status"] in ("NAO_REALIZADO", "VALOR_DIFERENTE") else " warn"
        linhas.append(
            f'<tr><td>{_esc(i["empresa"])}</td><td>{_esc(i["tipo"].capitalize())}</td>'
            f'<td>{_esc(financeiro._desfazer_entidades_html(i["fornecedor"]))}</td><td>{_esc(i["numero_documento"] or "-")}</td>'
            f'<td>{_fmt(i["valor"]) if i["valor"] not in (None, "") else "—"}</td>'
            f'<td>{_fmt(i["valor_realizado"]) if i["valor_realizado"] not in (None, "") else "—"}</td>'
            f'<td class="status{classe}">{rotulo_status.get(i["status"], i["status"])}</td></tr>'
        )
    return "\n".join(linhas)


def main():
    ap = argparse.ArgumentParser(description="Gera o relatorio diario de fluxo de caixa (fluxo_caixa.html).")
    ap.add_argument("--saida", default=SAIDA_PADRAO)
    ap.add_argument("--horizonte", type=int, default=HORIZONTE_DIAS)
    ap.add_argument("--log", default=LOG_PADRAO)
    args = ap.parse_args()

    inicio = datetime.now()
    try:
        resultado = gerar(args.saida, args.horizonte)
        _log(args.log, {
            "quando": inicio.strftime("%Y-%m-%d %H:%M:%S"),
            "status": "ok",
            "arquivo": resultado["saida"],
            "saldo_total": resultado["saldo_total"],
            "pagar_total": resultado["pagar_total"],
            "receber_total": resultado["receber_total"],
            "contas_negativas": resultado["n_negativas"],
            "erro": "",
        })
        print(f"OK - relatorio gerado em {resultado['saida']}")
    except Exception as e:
        _log(args.log, {
            "quando": inicio.strftime("%Y-%m-%d %H:%M:%S"),
            "status": "erro",
            "arquivo": "",
            "saldo_total": "",
            "pagar_total": "",
            "receber_total": "",
            "contas_negativas": "",
            "erro": f"{e}",
        })
        print(f"ERRO: {e}", file=sys.stderr)
        traceback.print_exc()
        sys.exit(1)


if __name__ == "__main__":
    main()
