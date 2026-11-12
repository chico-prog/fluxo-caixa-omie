"""
main.py
--------
Site do fluxo de caixa do grupo (FastAPI, pensado pro Render).

O que faz:
  - mostra o ULTIMO relatorio gerado (o mesmo HTML do relatorio_diario.py),
    com uma barra no topo: "Atualizado em ...", botao "Atualizar agora", sair;
  - gera o relatorio puxando direto do Omie, em segundo plano (leva alguns
    minutos, entao a pagina nunca fica esperando): ao ligar o servico, pelo
    botao, e automaticamente em dia util a partir das HORA_ATUALIZACAO;
  - exige login (varios usuarios) - o relatorio tem saldos, atrasos e
    borderô, nao pode ficar aberto na internet.

Plano gratis do Render (sem disco): o servico dorme depois de ~15 min parado
e o relatorio guardado em memoria se perde - ao acordar ele gera de novo
(leva alguns minutos; a pagina avisa). Um "pingador" gratis (ex.: UptimeRobot
batendo em /saude a cada 5 min) evita que ele durma.

Variaveis de ambiente (Render > Environment):
  OMIE_APP_KEY_* / OMIE_APP_SECRET_*  chaves do Omie (ver .env.example)
  USUARIOS         usuarios do site: "chico=senha1;marilia=senha2" (separados por ;;
                   a senha nao pode ter ; nem espacos nas pontas). Opcional: em vez
                   da senha, um hash gerado por gerar_usuario.py
  SESSAO_SEGREDO   texto longo e aleatorio (assina o cookie de login)
  COOKIE_SEGURO    "S" no Render (cookie so em https)
  HORA_ATUALIZACAO opcional, padrao 06:45 (hora de Brasilia, seg a sex)
  INTERVALO_MINIMO_MIN opcional, padrao 10 (minimo entre duas atualizacoes
                   manuais - protege o Omie contra "consumo redundante")
"""

import os
import re
import secrets
import threading
import time
import traceback
from contextlib import asynccontextmanager
from datetime import datetime
from zoneinfo import ZoneInfo

# Fuso ANTES de importar o relatorio: o Render roda em UTC e o relatorio usa
# datetime.now() pra decidir "hoje" e "ontem" - a partir das 21h de Brasilia
# o dia ja viraria no servidor.
os.environ.setdefault("TZ", "America/Sao_Paulo")
if hasattr(time, "tzset"):
    time.tzset()

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from starlette.middleware.sessions import SessionMiddleware

import relatorio_diario
import senhas

BR = ZoneInfo("America/Sao_Paulo")
SAIDA_HTML = os.path.join("saida", "fluxo_caixa.html")
HORA_ATUALIZACAO = os.getenv("HORA_ATUALIZACAO", "06:45")
INTERVALO_MINIMO_MIN = int(os.getenv("INTERVALO_MINIMO_MIN", "10"))
MAX_TENTATIVAS_LOGIN = 5
BLOQUEIO_LOGIN_SEG = 300

_segredo = os.getenv("SESSAO_SEGREDO", "")
if not _segredo:
    # sem segredo fixo o login funciona, mas cai toda vez que o servico reinicia
    _segredo = secrets.token_hex(32)
    print("[AVISO] SESSAO_SEGREDO nao configurado - o login vai expirar a cada reinicio do servico")

@asynccontextmanager
async def _vida(_app):
    # No Render o servico acorda sem relatorio (a memoria some): gera ja.
    if os.getenv("AUTO_AO_LIGAR", "1") == "1":
        _disparar("ao ligar")
    threading.Thread(target=_agendador, daemon=True, name="agendador").start()
    yield


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=_vida)
app.add_middleware(
    SessionMiddleware,
    secret_key=_segredo,
    session_cookie="fluxo_sessao",
    max_age=12 * 3600,
    same_site="lax",
    https_only=os.getenv("COOKIE_SEGURO", "").upper() == "S",
)


@app.middleware("http")
async def _cabecalhos(request: Request, call_next):
    resposta = await call_next(request)
    resposta.headers["Cache-Control"] = "no-store"
    resposta.headers["X-Robots-Tag"] = "noindex, nofollow"
    return resposta


# --------------------------------------------------------------------------
# usuarios e login
# --------------------------------------------------------------------------

def _carregar_usuarios():
    usuarios = {}
    for item in os.getenv("USUARIOS", "").replace("\n", ";").split(";"):
        item = item.strip()
        if "=" not in item:
            continue
        nome, guardado = item.split("=", 1)
        if nome.strip():
            usuarios[nome.strip().lower()] = guardado.strip()
    return usuarios


USUARIOS = _carregar_usuarios()
if not USUARIOS:
    print("[AVISO] variavel USUARIOS vazia - ninguem consegue entrar (use gerar_usuario.py)")

_falhas = {}  # chave (usuario ou ip) -> (qtd de erros seguidos, bloqueado ate)
_trava_falhas = threading.Lock()


def _bloqueado(chave):
    with _trava_falhas:
        qtd, ate = _falhas.get(chave, (0, 0))
        return ate > time.time()


def _registrar_falha(chave):
    with _trava_falhas:
        qtd, ate = _falhas.get(chave, (0, 0))
        qtd += 1
        _falhas[chave] = (qtd, time.time() + BLOQUEIO_LOGIN_SEG if qtd >= MAX_TENTATIVAS_LOGIN else 0)


def _limpar_falhas(chave):
    with _trava_falhas:
        _falhas.pop(chave, None)


def _ip(request: Request):
    # atras do proxy do Render o IP real vem em X-Forwarded-For
    enc = request.headers.get("x-forwarded-for", "")
    return (enc.split(",")[0].strip() if enc else (request.client.host if request.client else "?"))


def _usuario_logado(request: Request):
    nome = request.session.get("usuario")
    return nome if nome in USUARIOS else None


# --------------------------------------------------------------------------
# geracao do relatorio (segundo plano)
# --------------------------------------------------------------------------

estado = {"status": "sem_relatorio", "gerado_em": None, "inicio": None, "detalhe": "", "resumo": None, "origem": ""}
_html_cache = None
_ultima_data_ok = None       # "AAAA-MM-DD" da ultima geracao bem sucedida
_ultima_tentativa = 0.0      # time.time() do ultimo disparo (qualquer origem)
_trava_estado = threading.Lock()
_processando = threading.Lock()  # so uma geracao por vez: o Omie bloqueia consulta repetida/simultanea


def _agora():
    return datetime.now(BR)


def _processar(origem):
    global _html_cache, _ultima_data_ok
    try:
        resultado = relatorio_diario.gerar(saida=SAIDA_HTML, rastrear_divergencias=False)
        with open(SAIDA_HTML, encoding="utf-8") as f:
            html_novo = f.read()
        agora = _agora()
        with _trava_estado:
            _html_cache = html_novo
            _ultima_data_ok = agora.strftime("%Y-%m-%d")
            estado.update(
                status="ok", gerado_em=agora.strftime("%d/%m/%Y %H:%M"), detalhe="",
                resumo={k: v for k, v in resultado.items() if k != "saida"},
            )
    except Exception as e:
        traceback.print_exc()
        with _trava_estado:
            estado.update(status="erro", detalhe=f"{type(e).__name__}: {e}"[:300])
    finally:
        _processando.release()


def _disparar(origem):
    """Inicia a geracao em segundo plano. Devolve False se ja tem uma rodando."""
    global _ultima_tentativa
    if not _processando.acquire(blocking=False):
        return False
    _ultima_tentativa = time.time()
    with _trava_estado:
        estado.update(status="gerando", inicio=_agora().strftime("%d/%m/%Y %H:%M"), detalhe="", origem=origem)
    threading.Thread(target=_processar, args=(origem,), daemon=True, name=f"gerar-{origem}").start()
    return True


def _agendador():
    """Gera sozinho em dia util a partir de HORA_ATUALIZACAO (hora de
    Brasilia), uma vez por dia, e tenta de novo (a cada 20 min) se falhar."""
    h, m = (int(x) for x in HORA_ATUALIZACAO.split(":"))
    while True:
        try:
            agora = _agora()
            ja_hoje = _ultima_data_ok == agora.strftime("%Y-%m-%d")
            passou_hora = agora.hour * 60 + agora.minute >= h * 60 + m
            if agora.weekday() < 5 and passou_hora and not ja_hoje and time.time() - _ultima_tentativa > 20 * 60:
                _disparar("agendado")
        except Exception:
            traceback.print_exc()
        time.sleep(30)


# --------------------------------------------------------------------------
# paginas
# --------------------------------------------------------------------------

_BASE = """<!doctype html>
<html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex,nofollow">
<title>@@TITULO@@</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Asap:ital,wght@0,400;0,500;0,600;1,600&display=swap" rel="stylesheet">
<style>
  :root{--ink:#231F20; --bg:#FBF9F0; --card:#FFFFFF; --linha:#E4DFC9; --destaque:#FEF3C5; --erro:#B3261E;}
  @media (prefers-color-scheme: dark){:root{--ink:#F3EFDF; --bg:#181514; --card:#231F20; --linha:#3A3533; --destaque:#4A4220; --erro:#F2B8B5;}}
  *{box-sizing:border-box}
  body{margin:0; min-height:100vh; display:flex; align-items:center; justify-content:center; padding:16px;
       background:var(--bg); color:var(--ink); font-family:"Asap",system-ui,sans-serif;}
  .cartao{width:100%; max-width:380px; background:var(--card); border:1px solid var(--linha); border-radius:20px; padding:32px 28px;}
  h1{margin:0 0 4px; font-size:22px; font-style:italic; font-weight:600; text-transform:uppercase; letter-spacing:.02em;}
  p.sub{margin:0 0 22px; font-size:14px; opacity:.75;}
  label{display:block; font-size:13px; font-weight:500; margin:14px 0 6px;}
  input{width:100%; padding:12px 14px; border:1px solid var(--linha); border-radius:12px; font:inherit; background:var(--bg); color:var(--ink);}
  input:focus{outline:2px solid var(--ink); outline-offset:1px;}
  button{margin-top:22px; width:100%; padding:13px; border:0; border-radius:12px; background:var(--ink); color:var(--bg); font:inherit; font-weight:600; cursor:pointer;}
  .erro{margin-top:14px; padding:10px 12px; border-radius:10px; background:var(--destaque); color:var(--erro); font-size:13.5px;}
  .giro{width:34px; height:34px; border:4px solid var(--linha); border-top-color:var(--ink); border-radius:50%; margin:0 auto 18px; animation:g 1s linear infinite;}
  @keyframes g{to{transform:rotate(360deg)}}
  .centro{text-align:center}
</style></head><body>@@CORPO@@</body></html>"""


def _pagina(titulo, corpo):
    return HTMLResponse(_BASE.replace("@@TITULO@@", titulo).replace("@@CORPO@@", corpo))


def _esc(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;"))


def _pagina_login(mensagem=""):
    aviso = f'<div class="erro">{_esc(mensagem)}</div>' if mensagem else ""
    return _pagina("Fluxo de caixa · entrar", f"""
<form class="cartao" method="post" action="/login">
  <h1>Fluxo de caixa</h1>
  <p class="sub">Grupo Frutamix · acesso restrito</p>
  <label for="usuario">Usuário</label>
  <input id="usuario" name="usuario" autocomplete="username" autocapitalize="none" required autofocus>
  <label for="senha">Senha</label>
  <input id="senha" name="senha" type="password" autocomplete="current-password" required>
  <button type="submit">Entrar</button>
  {aviso}
</form>""")


def _pagina_aguarde():
    return _pagina("Fluxo de caixa · gerando", """
<div class="cartao centro">
  <div class="giro"></div>
  <h1>Gerando o relatório</h1>
  <p class="sub" id="msg">Buscando os dados direto do Omie. Leva alguns minutos; esta página atualiza sozinha.</p>
  <p class="sub"><a href="/sair" style="color:inherit">Sair</a></p>
</div>
<script>
(function poll(){
  fetch('/status',{credentials:'same-origin'}).then(function(r){
    if(r.status===401){location='/login';return null;} return r.json();
  }).then(function(s){
    if(!s) return;
    if(s.status==='ok'){location.reload();return;}
    if(s.status==='erro'){document.getElementById('msg').textContent='Não foi possível gerar agora ('+s.detalhe+'). Tentando de novo em instantes.';}
    setTimeout(poll,5000);
  }).catch(function(){setTimeout(poll,8000);});
})();
</script>""")


_BARRA = """
<style>
  .barra-site{position:fixed; top:0; left:0; right:0; z-index:99999; display:flex; flex-wrap:wrap; align-items:center; gap:6px 14px;
    padding:8px 16px; background:#231F20; color:#FEF3C5; font:500 13px/1.3 "Asap",system-ui,sans-serif;}
  .barra-site .esp{flex:1}
  .barra-site button{padding:6px 14px; border:0; border-radius:999px; background:#FEF3C5; color:#231F20; font:600 13px "Asap",system-ui,sans-serif; cursor:pointer}
  .barra-site button:disabled{opacity:.55; cursor:default}
  .barra-site a{color:#FEF3C5}
  #bs-espaco{height:44px}
  .print-btn{top:58px !important}  /* botao fixo do proprio relatorio: desce pra nao ficar embaixo da barra */
  @media print{.barra-site,#bs-espaco{display:none}}
</style>
<div class="barra-site" id="bs-barra">
  <span id="bs-info">@@INFO@@</span><span class="esp"></span>
  <span>@@USUARIO@@</span>
  <button id="bs-btn" type="button">Atualizar agora</button>
  <a href="/sair">Sair</a>
</div>
<div id="bs-espaco"></div>
<script>
(function(){
  var barra=document.getElementById("bs-barra"), espaco=document.getElementById("bs-espaco");
  function ajusta(){espaco.style.height=barra.offsetHeight+"px";}
  window.addEventListener("resize",ajusta); window.addEventListener("load",ajusta); ajusta();
  var info=document.getElementById('bs-info'), btn=document.getElementById('bs-btn');
  var geradoEm=@@GERADO@@;
  function atualizando(){info.textContent='Atualizando… leva alguns minutos; a página recarrega sozinha.'; btn.disabled=true; ajusta();}
  function poll(){
    fetch('/status',{credentials:'same-origin'}).then(function(r){
      if(r.status===401){location='/login';return null;} return r.json();
    }).then(function(s){
      if(!s) return;
      if(s.status==='gerando'){atualizando(); setTimeout(poll,4000); return;}
      btn.disabled=false;
      if(s.gerado_em && s.gerado_em!==geradoEm){location.reload(); return;}
      if(s.status==='erro'){info.textContent='Falha ao atualizar ('+s.detalhe+'). Mostrando o relatório anterior, de '+geradoEm+'.';}
    }).catch(function(){setTimeout(poll,8000);});
  }
  btn.onclick=function(){
    btn.disabled=true;
    fetch('/atualizar',{method:'POST',credentials:'same-origin'}).then(function(r){
      if(r.status===401){location='/login';return null;} return r.json();
    }).then(function(j){
      if(!j) return;
      if(j.status==='recente'){info.textContent=j.mensagem; btn.disabled=false; return;}
      atualizando(); setTimeout(poll,2500);
    });
  };
  if(@@GERANDO@@){atualizando(); poll();}
})();
</script>
"""


def _com_barra(html_relatorio, usuario):
    with _trava_estado:
        gerado, status = estado["gerado_em"], estado["status"]
    info = f"Atualizado em {gerado}" if gerado else "Relatório"
    barra = (
        _BARRA.replace("@@INFO@@", _esc(info))
        .replace("@@USUARIO@@", _esc(usuario))
        .replace("@@GERADO@@", "'" + (gerado or "") + "'")
        .replace("@@GERANDO@@", "true" if status == "gerando" else "false")
    )
    achou = re.search(r"<body[^>]*>", html_relatorio, flags=re.I)
    if not achou:
        return barra + html_relatorio
    return html_relatorio[: achou.end()] + barra + html_relatorio[achou.end():]


# --------------------------------------------------------------------------
# rotas
# --------------------------------------------------------------------------

@app.get("/saude")
def saude():
    """Publica e sem dados - pro Render e pra pingadores gratis (UptimeRobot)."""
    return PlainTextResponse("ok")


@app.get("/robots.txt")
def robots():
    return PlainTextResponse("User-agent: *\nDisallow: /\n")


@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request):
    if _usuario_logado(request):
        return RedirectResponse("/relatorio", status_code=303)
    return _pagina_login("" if USUARIOS else "Nenhum usuário configurado no servidor.")


@app.post("/login")
def login(request: Request, usuario: str = Form(""), senha: str = Form("")):
    nome = usuario.strip().lower()
    chaves = (f"u:{nome}", f"ip:{_ip(request)}")
    if any(_bloqueado(c) for c in chaves):
        return _pagina_login("Muitas tentativas erradas. Aguarde alguns minutos e tente de novo.")
    guardado = USUARIOS.get(nome)
    # confere sempre (mesmo usuario inexistente) pra nao denunciar quem existe pelo tempo de resposta
    ok = senhas.conferir(senha, guardado if guardado is not None else "-") and guardado is not None
    if not ok:
        for c in chaves:
            _registrar_falha(c)
        return _pagina_login("Usuário ou senha incorretos.")
    for c in chaves:
        _limpar_falhas(c)
    request.session.clear()
    request.session["usuario"] = nome
    return RedirectResponse("/relatorio", status_code=303)


@app.get("/sair")
def sair(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


@app.get("/")
def raiz():
    return RedirectResponse("/relatorio", status_code=303)


@app.get("/relatorio", response_class=HTMLResponse)
def relatorio(request: Request):
    usuario = _usuario_logado(request)
    if not usuario:
        return RedirectResponse("/login", status_code=303)
    if _html_cache is None:
        return _pagina_aguarde()
    return HTMLResponse(_com_barra(_html_cache, usuario))


@app.get("/status")
def status(request: Request):
    if not _usuario_logado(request):
        return JSONResponse({"erro": "nao autenticado"}, status_code=401)
    with _trava_estado:
        return dict(estado)


@app.post("/atualizar")
def atualizar(request: Request):
    if not _usuario_logado(request):
        return JSONResponse({"erro": "nao autenticado"}, status_code=401)
    with _trava_estado:
        gerando = estado["status"] == "gerando"
    if gerando:
        return {"status": "gerando", "mensagem": "Já está atualizando."}
    espera = INTERVALO_MINIMO_MIN * 60 - (time.time() - _ultima_tentativa)
    if _html_cache is not None and espera > 0:
        return {
            "status": "recente",
            "mensagem": f"Atualizado há pouco. Para não sobrecarregar o Omie, aguarde {int(espera // 60) + 1} min para atualizar de novo.",
        }
    if not _disparar("manual"):
        return {"status": "gerando", "mensagem": "Já está atualizando."}
    return {"status": "gerando", "mensagem": "Atualizando…"}
