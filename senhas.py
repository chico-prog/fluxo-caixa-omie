"""
senhas.py
---------
Senha de cada usuario do site. Na variavel de ambiente USUARIOS do Render
(plano gratis nao tem disco pra guardar arquivo), cada usuario pode ter:

    nome=minhasenha                       (simples, como o APP_PASSWORD do site de pedidos)
    nome=scrypt.<n>.<r>.<p>.<sal>.<hash>  (opcional: senha "embaralhada", gerada por gerar_usuario.py)

Quem confere o login e o main.py.
"""

import hashlib
import hmac
import os

_N, _R, _P = 2 ** 14, 8, 1


def gerar_hash(senha):
    sal = os.urandom(16)
    h = hashlib.scrypt(senha.encode("utf-8"), salt=sal, n=_N, r=_R, p=_P, dklen=32)
    return f"scrypt.{_N}.{_R}.{_P}.{sal.hex()}.{h.hex()}"


def conferir(senha, guardado):
    """True se `senha` bate com o valor guardado. Aceita dois formatos:
      - senha direta ("nome=minhasenha"): igual ao APP_PASSWORD do site de
        pedidos - o Render guarda variaveis de ambiente como segredo;
      - hash ("nome=scrypt.16384.8.1.<sal>.<hash>"): gerado por gerar_usuario.py.
    Nunca levanta erro: valor mal formado simplesmente nao confere."""
    if not guardado.startswith("scrypt."):
        return hmac.compare_digest(senha.encode("utf-8"), guardado.encode("utf-8"))
    try:
        _, n, r, p, sal_hex, h_hex = guardado.split(".")
        esperado = bytes.fromhex(h_hex)
        h = hashlib.scrypt(senha.encode("utf-8"), salt=bytes.fromhex(sal_hex), n=int(n), r=int(r), p=int(p), dklen=len(esperado))
        return hmac.compare_digest(h, esperado)
    except Exception:
        return False
