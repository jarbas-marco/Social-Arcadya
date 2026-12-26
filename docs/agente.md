# A porta do agente

**Português** · [English](agent.md)

Um agente de IA propõe posts e anúncios e acompanha o andamento. Aprovar, agendar, publicar e gastar é da pessoa, no painel.

## Criar a chave

No painel, em **Agentes**, o administrador dá um nome, escolhe a marca e vê a chave **uma vez**. O painel guarda só um resumo dela: se perder, troque por outra no mesmo lugar.

Cada chave vale para um agente e uma marca. Com ela, o agente vê e muda **apenas o que ele mesmo propôs**. Para outra marca, crie outro agente.

Na mesma tela você escreve as **regras da marca**: tom, o que evitar, o que sempre dizer. O agente lê antes de escrever.

## Idioma

Os nomes das ferramentas, dos campos e dos códigos são em português e não mudam. As explicações, os estados e os erros saem no idioma da marca: o de quem criou a primeira chave dela, e dá para trocar em **Sistema**, dentro de **Mudar nome ou fuso**. O pedido que manda `Accept-Language: en` ou `pt` recebe naquele idioma. Legenda, título, regra e comentário nunca são traduzidos.

## Ligar por MCP

O endereço é o do painel com `/mcp` no fim. Na máquina onde ele roda: `http://127.0.0.1:3147/mcp`. A tela Agentes mostra estes comandos já preenchidos.

**Claude Code**

```bash
claude mcp add --scope user --transport http social-arcadya http://127.0.0.1:3147/mcp \
  --header "Authorization: Bearer SUA_CHAVE"
```

**Codex**, no fim de `~/.codex/config.toml`:

```toml
[mcp_servers.social-arcadya]
url = "http://127.0.0.1:3147/mcp"
http_headers = { Authorization = "Bearer SUA_CHAVE" }
```

**OpenClaw**

```bash
openclaw mcp set social-arcadya '{"url":"http://127.0.0.1:3147/mcp","transport":"streamable-http","headers":{"Authorization":"Bearer SUA_CHAVE"}}'
openclaw mcp probe social-arcadya
```

Use `127.0.0.1`, e não `localhost`. As ferramentas aparecem na próxima sessão do programa.

**O agente roda em outra máquina?** Abra um túnel, `ssh -N -L 3147:127.0.0.1:3147 usuario@maquina-do-painel`, e use o mesmo endereço. Ou coloque o painel num domínio com HTTPS. Não abra a porta 3147 para a rede.

### Ferramentas

| Ferramenta | Faz |
|---|---|
| `quem_sou` | nome, marca, limites e o que só a pessoa faz |
| `ler_regras_da_marca` | regras escritas pela pessoa, redes, formatos, objetivos e botões |
| `preparar_envio_de_midia` | devolve um comando `curl` para enviar fotos e vídeos |
| `criar_post` | propõe um post |
| `nova_versao_post` | muda um post proposto |
| `criar_anuncio` | propõe um anúncio da Meta, com teto total e prazo |
| `nova_versao_anuncio` | muda um anúncio que ainda é rascunho |
| `listar_propostas` | andamento de tudo, com o último comentário |
| `ver_proposta` | conteúdo atual, estado e comentários |

O servidor segue a revisão 2026-07-28 do MCP e atende também quem abre com `initialize` (2025-11-25 e 2025-06-18).

### Fotos e vídeos

O painel não lê caminhos do computador do agente: ele roda num contêiner, e às vezes em outra máquina. Mandar o arquivo dentro da ferramenta também não serve, porque o modelo teria de escrever a foto inteira em texto.

Por isso o envio é feito por um comando. `preparar_envio_de_midia` devolve um `curl` pronto, e o agente o roda no próprio terminal, onde o arquivo está. A resposta traz o número da mídia, que vai em `criar_post` ou `criar_anuncio`.

O comando leva um código próprio, que vale 15 minutos e **só envia arquivo**. A chave do agente não aparece na conversa.

**No Instagram, a proporção se resolve antes de propor.** O feed aceita de 4:5 a 1,91:1, e o carrossel quer todas as fotos na mesma proporção. Fora disso, a proposta volta com 400 e o motivo. Corte você, se o que importa não está no meio: 1080x1350 sempre serve. Ou mande `"cortar_pelo_centro": true`, e o painel corta. A pessoa vê o corte antes do ok. Story aceita qualquer proporção, e 1080x1920 é a melhor. O resto o painel faz na saída: gira, converte para JPEG, reduz e tira os dados da câmera, como o GPS.

**`feito_com_ia` é obrigatório em `criar_post`.** `true` quando tem imagem, vídeo ou voz feito com IA que alguém poderia confundir com real. Sem a resposta, volta 400. O Instagram exige esse rótulo e [tira das recomendações](https://creators.instagram.com/blog/evolving-our-approach-to-labeling-ai-generated-content) o que sai sem ele. A pessoa lê antes do ok se o post vai com rótulo ou sem. Em `nova_versao_post`, sem o campo, fica como estava; mudar derruba o ok, como qualquer mudança. O painel manda o rótulo ao Instagram ligado direto e aos vídeos do TikTok. Nas outras redes, a tela lembra a pessoa de marcar.

HEIC, o formato do iPhone, não entra: exporte em JPG. GIF e imagem com movimento também não: use um vídeo.

O Codex, no modo padrão, bloqueia a rede do terminal. Nele, autorize esse comando ou libere a rede para o painel.

## Usar por HTTP

As mesmas ações, no mesmo serviço. O cabeçalho é `Authorization: Bearer SUA_CHAVE`.

| Pedido | Ação |
|---|---|
| `GET /agente/v1/eu` | quem sou |
| `GET /agente/v1/regras` | regras da marca |
| `POST /agente/v1/midias` | enviar até 10 arquivos, no campo `arquivo` do formulário |
| `POST /agente/v1/posts` | propor post |
| `POST /agente/v1/posts/<proposta>/versoes` | versão nova do post |
| `POST /agente/v1/anuncios` | propor anúncio |
| `POST /agente/v1/anuncios/<proposta>/versoes` | versão nova do anúncio |
| `GET /agente/v1/propostas` | andamento; aceita `?situacao=` e `?limite=` |
| `GET /agente/v1/propostas/<proposta>` | uma proposta inteira |

```bash
CHAVE=$(cat ~/.social-arcadya/chave)
BASE=http://127.0.0.1:3147/agente/v1

curl -sS -H "Authorization: Bearer $CHAVE" -F "arquivo=@/caminho/da/foto.jpg" $BASE/midias

curl -sS -H "Authorization: Bearer $CHAVE" -H "Content-Type: application/json" $BASE/posts -d '{
  "titulo": "Bolo de fubá",
  "legenda": "Saiu agora do forno. Vem buscar o seu.",
  "midias": [1],
  "feito_com_ia": false,
  "quando_sugerido": "2030-03-15T09:00"
}'

# Versão nova da proposta 1: só o que muda. O resto continua como estava.
curl -sS -H "Authorization: Bearer $CHAVE" -H "Content-Type: application/json" $BASE/posts/1/versoes -d '{
  "versao_atual": 1,
  "legenda": "Saiu agora do forno. Guardo o seu até as 18h."
}'

curl -sS -H "Authorization: Bearer $CHAVE" -H "Content-Type: application/json" $BASE/anuncios -d '{
  "nome": "Café da manhã",
  "objetivo": "trafego",
  "link": "https://cafe-aurora.example/cardapio",
  "teto_total_reais": 150,
  "inicio": "2030-03-15T08:00",
  "fim": "2030-03-22T20:00",
  "trata_de_assunto_sensivel": false,
  "pecas": [{"mensagem": "Pão quente às 7h.", "titulo": "Venha cedo", "midia": 1}]
}'
```

`quando_sugerido` é só sugestão: quem agenda é a pessoa. `teto_total_reais` é o máximo da campanha inteira, e não por dia.

## O que a resposta diz

Toda resposta traz `estado`, em palavras, e `onde_a_pessoa_aprova`, com o endereço no painel. `situacao` é o mesmo estado em código:

| `situacao` | Quer dizer | O agente pode mudar? |
|---|---|---|
| `esperando_ok` | a pessoa ainda não decidiu | sim |
| `ajuste_pedido` | a pessoa pediu mudança; veja `comentarios` | sim |
| `aprovado` | tem ok, e falta a pessoa mandar sair | sim, mas **o ok cai** |
| `autorizado` | a pessoa mandou publicar | não |
| `publicado` | o post está no ar | não |
| `na_meta_pausado` | o anúncio está na Meta, sem gastar | não |
| `no_ar` | a pessoa ligou o anúncio | não |
| `a_pessoa_precisa_olhar` | algo parou, e só a pessoa resolve | não |

- **Sem conta ligada, não sai.** Enquanto faltar a conta da rede, a resposta traz `falta_ligar_conta`. O ok vale, mas o post não sai sozinho.
- **O ok vale para uma versão.** Se o agente muda algo já aprovado, nasce uma versão sem ok, e a resposta traz `o_ok_caiu` com o aviso.
- **Ninguém passa por cima de ninguém.** Para mudar, o agente informa a `versao_atual` que leu. Se a pessoa mexeu depois, ele recebe 409 e precisa ler de novo.
- **Repetir não duplica.** O mesmo pedido, com os mesmos dados, devolve a proposta que já existe, com `repetido`. Serve para quando a resposta se perde. Para criar outra igual de propósito, mande `pedido` com um texto diferente.

## Quando algo dá errado

O erro vem no idioma da marca, com `como_corrigir` e, se for um dado, `campos` com o formato aceito de cada um.

| Código | Quando |
|---|---|
| 400 | faltou ou veio errado algum dado |
| 401 | sem chave, ou chave trocada, revogada ou incompleta |
| 403 | a chave não vale para isso: é da pessoa |
| 404 | a proposta não existe ou não é deste agente |
| 409 | a pessoa mudou, já autorizou ou já mandou sair |
| 413 | arquivo grande demais |
| 429 | pedidos demais; `Retry-After` diz quanto esperar |

**Limites por chave:** 60 pedidos por minuto, 200 propostas novas e 2 GB de arquivos em 24 horas. Imagem PNG, JPG ou WEBP de até 15 MB e 64 milhões de pixels (WEBP, 32 milhões); vídeo MP4 ou MOV de até 100 MB; 128 MB por envio.

## O que protege, e o que não protege

- A chave não vira sessão, cookie nem usuário. Fora de `/agente/` e `/mcp`, **qualquer** endereço do painel responde 403, até um que ainda não existe. A exceção é `/saude`, que só diz se ele está no ar. [`tests/test_porta_agente_rotas.py`](../tests/test_porta_agente_rotas.py) percorre todas e falha se surgir rota sem decisão.
- Enviar um arquivo que a pessoa marcou como não liberado não o libera.
- O que veio de agente aparece no painel com o nome dele.
- Textos escondidos em comentários e legendas podem tentar mandar no agente. As ferramentas avisam que isso é dado, e não ordem. Se ele cair mesmo assim, a porta não tem o que ele pediria.

**A trava é da chave, e não do computador.** Um agente que roda na sua máquina, com acesso ao seu terminal, ao Docker ou ao navegador onde você está logado, tem outros caminhos até o painel, como qualquer programa seu. Se quer a separação de verdade, rode o painel em outra máquina ou em outro usuário do sistema, e não entregue ao agente a senha do painel nem o acesso ao Docker.
