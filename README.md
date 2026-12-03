# fluxo-caixa-omie

Site do **fluxo de caixa do grupo Frutamix**: saldo D-1, previsão de hoje,
atrasos, borderô de aprovação e projeção dos próximos dias, puxados direto
do Omie. Tem login (vários usuários) e um botão **Atualizar agora**.

Roda no Render (plano grátis por enquanto). **Não envia mais e-mail.**

## Como funciona

- Quem entra vê o **último relatório gerado**, com uma barra no topo:
  "Atualizado em …", botão **Atualizar agora**, usuário e **Sair**.
- O relatório é gerado **em segundo plano** (leva alguns minutos, porque
  busca tudo no Omie). A página avisa e se recarrega sozinha quando termina.
- Gera sozinho em **dia útil, a partir das 06:45** (hora de Brasília), e
  também **toda vez que o serviço liga**.
- **Atualizar agora** tem um intervalo mínimo de 10 minutos entre uma
  atualização e outra (o Omie bloqueia consultas repetidas — "consumo
  redundante").
- Regras do relatório: saldo bancário = **saldo atual do Omie** (do momento em
  que o relatório é gerado; até 02/12/2026 era o fechamento de ontem, D-1);
  previsão (a pagar / a receber) = **D+0** (hoje), só títulos ainda em aberto. Pagamento parcial entra
  pelo **saldo que falta**; vendas de loja (cartão/PIX) sem baixa aparecem à
  parte, fora do total de atraso.

## Limites do plano grátis do Render

- O serviço **dorme depois de ~15 min sem acesso**. Ao acordar, ele gera o
  relatório de novo (a memória some), então o primeiro acesso depois de um
  tempo parado espera alguns minutos.
- Solução barata: um "pingador" grátis (ex.: UptimeRobot) chamando
  `https://SEU-SERVICO.onrender.com/saude` a cada 5 minutos mantém o serviço
  acordado.
- Não há disco: o relatório e os logs não ficam guardados entre
  reinícios, e o quadro "Divergências de ontem" não existe aqui.
- Plano pago (~US$ 7/mês) resolve tudo isso e permite cadastrar usuários
  pela própria tela do site (trabalho futuro).

## Usuários do site

Cada pessoa tem **usuário e senha próprios**. A lista fica na variável de
ambiente `USUARIOS` do Render, no mesmo estilo do `APP_PASSWORD` do site de
pedidos: você digita direto no painel, sem script.

```
chico=senha1;marilia=senha2;joao=senha3
```

- Separe as pessoas com `;`.
- A senha **não pode ter `;`** nem espaço no começo/fim.
- Depois de salvar, o Render reinicia sozinho e a pessoa já entra.

**Adicionar** alguém: acrescente `;nome=senha`. **Trocar a senha:** altere o
valor. **Tirar o acesso:** apague o trecho da pessoa (as outras continuam).

Depois de 5 senhas erradas seguidas, o usuário e o IP ficam bloqueados por 5
minutos.

*Opcional — senha embaralhada:* se não quiser deixar a senha legível no
painel, rode `python gerar_usuario.py`, digite nome e senha e cole no lugar a
linha que ele imprimir (`nome=scrypt....`). Os dois jeitos funcionam juntos.

## Variáveis de ambiente (Render → Environment)

| Variável | Para quê |
|---|---|
| `OMIE_APP_KEY_*` / `OMIE_APP_SECRET_*` | chaves do Omie de cada empresa (ver `.env.example`) |
| `USUARIOS` | usuários do site, ex.: `chico=senha1;marilia=senha2` (ver acima) |
| `SESSAO_SEGREDO` | texto longo e aleatório que assina o login (gere com `python -c "import secrets; print(secrets.token_hex(32))"`) |
| `COOKIE_SEGURO` | `S` no Render (cookie só em https) |
| `HORA_ATUALIZACAO` | opcional, padrão `06:45` |
| `INTERVALO_MINIMO_MIN` | opcional, padrão `10` |
| `AUTO_AO_LIGAR` | opcional, padrão `1` (gera ao ligar); `0` desliga |

## Configuração do serviço no Render

- **Build Command:** `pip install -r requirements.txt`
  (não use mais `playwright install` — o PDF e o e-mail foram removidos)
- **Start Command:** `uvicorn main:app --host 0.0.0.0 --port $PORT`
- **Health Check Path (opcional):** `/saude`

## Rotas

| Rota | Quem acessa | O que faz |
|---|---|---|
| `/login`, `/sair` | todos | entrar e sair |
| `/` e `/relatorio` | logado | mostra o relatório (ou a tela "gerando…") |
| `/status` | logado | situação da geração (JSON) |
| `/atualizar` (POST) | logado | dispara uma atualização |
| `/saude` | público, sem dados | pingador / Render |

## Rodar no seu PC (teste)

```
copy .env.example .env      (preencha as chaves do Omie)
pip install -r requirements.txt
uvicorn main:app --port 8000
```

Abra http://localhost:8000 (precisa da variável `USUARIOS` e, de preferência,
`SESSAO_SEGREDO` no `.env`).
