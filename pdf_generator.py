"""
pdf_generator.py
------------------
Gera um PDF do relatorio de fluxo de caixa a partir do proprio arquivo
HTML, usando um Chromium headless (Playwright) - a MESMA engine de
renderizacao de um navegador de verdade, entao usa o mesmo CSS de
impressao (@media print, @page A4 paisagem) ja validado manualmente
clicando no botao "Imprimir / Salvar PDF" (ver relatorio_diario.py).

Precisa do Chromium instalado no build do servico - o Build Command no
Render tem que ser:
  pip install -r requirements.txt && playwright install chromium
("--with-deps" NAO funciona no Render nativo - tenta virar root via su
pra instalar libs do sistema, e o ambiente de build nao da esse acesso,
falha com "su: Authentication failure"; sem --with-deps funciona pq o
Chrome for Testing usado pelo Playwright ja vem com a maioria das libs
estaticamente linkadas).

IMPORTANTE - variavel de ambiente PLAYWRIGHT_BROWSERS_PATH=0 (Render >
Environment): sem ela, o Playwright baixa o Chromium num cache fora do
projeto (~/.cache/ms-playwright) que NAO e o mesmo que o ambiente de
EXECUCAO do Render enxerga (so o build ve esse cache) - dava
"Executable doesn't exist" em toda chamada, mesmo com o download tendo
funcionado no build (achado real, 2026-09-25). Com =0, o Chromium e
instalado DENTRO do proprio pacote playwright (site-packages), que faz
parte do artefato deployado de verdade.

Risco conhecido (plano gratis do Render, 512MB de RAM): Chromium
headless consome uns 150-250MB so pra abrir - decisao do Chico,
2026-09-25: tentar mesmo assim. Por isso gerar_pdf roda num PROCESSO
separado com timeout (ver abaixo) - se o Render matar o Chromium sem
aviso (RAM estourada), a gente nao fica travado esperando pra sempre.
"""

import multiprocessing
from pathlib import Path

from playwright.sync_api import sync_playwright


class PdfError(Exception):
    pass


def _gerar_pdf_direto(caminho_html, caminho_pdf):
    """Abre `caminho_html` num Chromium headless e salva o PDF em
    `caminho_pdf`, respeitando o CSS de impressao do proprio relatorio
    (paisagem, A4, fundo colorido das celulas negativas etc)."""
    with sync_playwright() as p:
        browser = p.chromium.launch()
        try:
            page = browser.new_page()
            page.goto(Path(caminho_html).resolve().as_uri())
            page.emulate_media(media="print")
            page.pdf(path=caminho_pdf, print_background=True, prefer_css_page_size=True)
        finally:
            browser.close()


def _worker(caminho_html, caminho_pdf, fila_erro):
    try:
        _gerar_pdf_direto(caminho_html, caminho_pdf)
    except Exception as e:
        fila_erro.put(str(e))


def gerar_pdf(caminho_html, caminho_pdf, timeout=90):
    """Roda _gerar_pdf_direto num PROCESSO separado, com um limite de
    tempo de verdade (timeout, em segundos). Achado real, 2026-09-25: o
    plano gratis do Render (512MB de RAM) as vezes mata o Chromium sem
    aviso nenhum (nem excecao, nem log) quando a memoria estoura - isso
    TRAVAVA o servico inteiro pra sempre, incluindo o envio do email que
    ja tinha sido gerado com sucesso, porque um simples try/except nao
    pega um processo que trava/some sem lançar excecao nenhuma. Rodando
    num processo separado, da pra MATAR A FORCA se passar do timeout,
    garantindo que o servico principal nunca fica preso esperando."""
    fila_erro = multiprocessing.Queue()
    p = multiprocessing.Process(target=_worker, args=(caminho_html, caminho_pdf, fila_erro))
    p.start()
    p.join(timeout)

    if p.is_alive():
        p.terminate()
        p.join(5)
        if p.is_alive():
            p.kill()
            p.join(5)
        raise PdfError(f"gerar PDF passou de {timeout}s sem terminar (provavel falta de memoria do Chromium) - processo encerrado a forca")

    if not fila_erro.empty():
        raise PdfError(f"falha ao gerar PDF: {fila_erro.get()}")
    if p.exitcode != 0:
        raise PdfError(f"processo do PDF terminou com codigo {p.exitcode} (provavel falta de memoria - Chromium morto pelo sistema operacional)")
