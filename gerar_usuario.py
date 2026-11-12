"""
gerar_usuario.py
----------------
OPCIONAL. O jeito simples e escrever "nome=senha" direto na variavel USUARIOS
do Render (como o APP_PASSWORD do site de pedidos). Use este script so se
quiser guardar a senha EMBARALHADA (hash) em vez de legivel no painel.

Gera a linha de um usuario do site, para colar na variavel USUARIOS do Render.

Como usar (no seu PC, na pasta do projeto):
    python gerar_usuario.py

Ele pergunta o nome e a senha (a senha nao aparece enquanto voce digita) e
imprime uma linha assim:

    marilia=scrypt.16384.8.1.xxxxxxxx.yyyyyyyy

Cole essa linha na variavel USUARIOS (Render > Environment). Para ter varios
usuarios, separe as linhas por ponto e virgula (;) - veja o README.
"""

import getpass

import senhas


def main():
    nome = input("Nome de usuário (sem espaços, ex.: marilia): ").strip().lower()
    if not nome or " " in nome or "=" in nome or ";" in nome:
        print("Nome inválido: use só letras/números, sem espaço, '=' ou ';'.")
        return
    senha = getpass.getpass("Senha (mínimo 8 caracteres): ")
    if len(senha) < 8:
        print("Senha curta demais: use pelo menos 8 caracteres.")
        return
    if senha != getpass.getpass("Repita a senha: "):
        print("As senhas não são iguais. Rode de novo.")
        return
    print("\nCole esta linha na variável USUARIOS do Render:\n")
    print(f"{nome}={senhas.gerar_hash(senha)}\n")


if __name__ == "__main__":
    main()
