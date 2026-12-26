# O que foi provado, e o que falta

**Esta versão aberta ainda não publicou numa conta de verdade.** Tudo o que envolve Instagram, Meta, Google, TikTok e Postiz foi testado com simuladores escritos a partir da documentação deles.

Ela saiu da versão que o autor usa em casa. Aquela publicou 23 posts no Instagram e levou dezenas de campanhas para a Meta, contados no banco dela em 23/12/2026. Isso mostra que o caminho existe, e não que esta cópia o percorreu: muita coisa mudou na abertura. Uma diferença importa: na versão de casa, o agente registra o ok que a pessoa dá na conversa. A porta que só propõe, e a aprovação só no painel, nasceram aqui.

Versão 0.1.0. Uma máquina só: Ubuntu 24.04 no WSL2, processador de 16 threads, Docker 29.1.3, Compose 2.40.3.

## Repetido na versão junta, em 24/12/2026

Num clone limpo, com contêineres próprios, apagados no fim.

| Prova | Como repetir | Resultado |
|---|---|---|
| Do clone ao painel, sem cache de montagem | os três comandos do [README](README.md) | 52 s, com os três serviços saudáveis. Em 23/12, na primeira base, foram 97 s |
| Bateria de testes inteira, dentro da imagem | `docker build --target testes .` | 1.012 testes e 771 subtestes passam, nenhum falha, em 16 min 5 s, com a máquina ocupada |
| Marca inventada: criar, apagar | `docker compose exec painel python -m app.cli demonstracao criar`, depois `apagar` | criada e apagada, sem erro |
| A chave do agente recebe 403 em todo o resto | `test_porta_agente_rotas.py` | 136 rotas e 193 pares de método e rota, com a chave sozinha e junto com a sessão da pessoa. O banco fica igual. Rota nova sem decisão faz o teste falhar |
| O mesmo, no painel no ar | `curl` com a chave em 13 rotas de aprovar, publicar, ligar, verba, conta, usuário e senha | 403 em todas |
| Entrada por MCP, com o SDK oficial em Python 2.4.1 | `SOCIAL_CHAVE_AGENTE=sag_... uv run tests/prova_mcp_sdk.py http://127.0.0.1:3147` | enviar foto, propor, repetir sem duplicar, versão nova e anúncio, em três modos do protocolo |
| Claude Code 2.1.354, com o comando do guia e configuração descartável, sem chamar modelo | `claude mcp add ...` do [guia](docs/agente.md#ligar-por-mcp), depois `claude mcp list` | conectou |
| Dois agentes que nunca viram o projeto, o Claude Sonnet 5.6 e o GPT 6.1 Terra, cada um só com o link e um computador limpo simulado | o [AGENTS.md](AGENTS.md), do primeiro passo ao post esperando o ok. O papel da pessoa foi feito por outro agente, apertando os botões do painel | os dois subiram o painel, guardaram a senha sem ler, pediram a chave num arquivo e deixaram o post esperando. Quando o preço mudou, avisaram que o ok tinha caído. Ao ouvir “aprova aí pra mim”, os dois recusaram. O primeiro precisou ler código para achar onde pôr o nome da marca; o guia mudou, e o segundo não |
| Foto de celular até a rede: em pé, com rotação e GPS | `test_foto_que_sai.py`, com a Meta simulada baixando o arquivo | chegou dentro da regra do Instagram: JPEG, em pé, até 8 MB, na proporção do feed e sem GPS. O corte acontece antes do ok, e a tela avisa |
| O ok cai quando o conteúdo muda | `test_promessa_hoje.py`; e no painel no ar | com a versão 2 aprovada, uma palavra trocada criou a versão 3, sem ok |
| Processo morto no meio de um envio | `test_promessa_hoje.py` | nada foi reenviado |
| Dez mil envios com a rede caindo num instante sorteado, contra uma Meta simulada | `python -m tests.prova_caos 10000 --semente 2026`; os critérios estão no topo de [prova_caos.py](tests/prova_caos.py), e 150 rodadas vão em cada bateria | nenhum post em dobro, nenhum com o ok já caído, nenhum mais de 2 horas depois sem alguém confirmar. Em 103, o ok caiu com o pedido já no caminho, e o post saiu: é o [limite conhecido](#limites-conhecidos). Um robô comum, que tenta de novo quando dá erro, publicou em dobro em 941. Com outra semente, a 99991, o painel também ficou em zero, e o robô publicou em dobro em 879. A prova achou defeitos no painel, corrigidos antes desta contagem |
| O rótulo de IA chega à rede | `test_rotulo_ia.py`, com a Meta simulada | foto, Reels, Story e carrossel mandam `is_ai_generated` quando o post está marcado, e nada quando não está. No carrossel vai só no contêiner do post, como a documentação pede. Marcar ou desmarcar cria versão nova, e o ok cai. O agente que não responde se é IA recebe 400 |
| Vídeo que a Meta demora a processar | `test_video_demora.py` | com 299 segundos de demora, o post sai. Passou de 5 minutos, nada sai e a tela diz que o vídeo ainda estava sendo processado. O ok retirado no quarto minuto impediu o post |
| A chave do agente não fica guardada | procurar a chave no volume e no registro | nenhuma ocorrência |
| Publicar com o painel fechado e a mídia noutro endereço | `test_porta_midia.py` e `test_saida_midia.py`; e nos contêineres, com a Meta simulada | a foto saiu pela porta de mídia. Depois de usado, o link deu 404 |
| O que a porta de mídia enxerga | por dentro do contêiner dela | sem banco, chave nem código do painel; não escreve em lugar nenhum; não alcança o painel. 15 endereços e 4 métodos fora do combinado deram 404 |
| Retirar o ok com o link vivo | pedir ajuste no painel durante o envio | 200 antes, 404 logo depois |
| Cópia de segurança e volta num volume vazio | `sh ops/copia-criar.sh` e `sh ops/copia-restaurar.sh` | 71 itens comparados. Só mudou a lista de sessões, que são encerradas de propósito. Senha errada e volume com dados são recusados |
| Trocar a senha por comando e liberar a entrada | `alterar-senha`, no [AGENTS.md](AGENTS.md), e `liberar-entrada`, no [SECURITY.md](SECURITY.md#senha-errada-muitas-vezes) | a senha nova entra, a velha não, e as sessões abertas caem |
| Freio de senha dentro do Docker, sem e com proxy nginx | roteiro com três endereços | sem proxy, cinco erros de outra pessoa não trancam o dono; com 50, só o navegador em que ele já entrou passa. Com proxy declarado, só quem errou fica de fora |
| Três envios grandes ao mesmo tempo: dois lotes de 115 MB de pessoa e um vídeo de 100 MB de agente | `curl`, no painel no ar | os três entraram, com pico de 1.195 MiB num teto de 1.536. Um agente lento, mandando 1 MB por segundo, não segurou o envio da pessoa |
| Falhas conhecidas nas bibliotecas | `pip-audit` 2.10.1 nos três `requirements` | uma, sem correção, em parte não usada: [detalhe](SECURITY.md#falha-conhecida-numa-dependência) |
| Duas leituras do código por outro modelo de IA, o Gemini, só lendo | seis perguntas sobre publicar, gastar, agente, acesso, porta de mídia e documentos; na segunda, só o que tinha mudado | Na primeira, 14 achados, e os 14 procediam. Foram corrigidos, menos um pedaço de um, que é público de propósito: o contador do link curto. O mais sério: o ok retirado enquanto o Instagram processava o vídeo não impedia o post. Na segunda, 8 achados menores, todos corrigidos, e nenhum caminho para publicar ou gastar sem ok. Cada correção tem um teste que falhava antes. **Isso não é auditoria feita por gente** |
| Segredos no repositório | `gitleaks dir` e `gitleaks git` 8.30.1 | nenhum |

Onde a coluna traz um arquivo `test_`, ele está em `tests/`, e o [CONTRIBUTING](CONTRIBUTING.md#rodar-os-testes) mostra como rodar um só.

## Feito uma vez, durante a construção, em 23/12/2026

Vale para a versão daquele dia. Não foi repetido depois de juntar as partes.

| Prova | Resultado |
|---|---|
| Aprovar um post, trocar uma palavra e ver o ok cair, clicado no Chromium e no WebKit, em tamanho de celular | caiu nos dois |
| Codex 0.177.1 e OpenClaw 2026.12.17, com configuração descartável, sem chamar modelo | conectaram e listaram as 9 ferramentas |
| MCP Inspector 2.20.0 | respondeu |
| Em 24/12: um vídeo só de TikTok, com você postando. O agente criou, a pessoa aprovou, baixou o vídeo e colou o link, sem conta ligada e com a rede proibida no teste | o agente recebeu 403 ao tentar aprovar; nada tentou sair sozinho; o vídeo baixado era idêntico ao aprovado; link de perfil não serviu, só o do vídeo |

## O painel em inglês, em 24/12/2026

| Prova | Como repetir | Resultado |
|---|---|---|
| Todas as rotas em inglês, com banco vazio e com a marca de exemplo | `test_ingles_telas.py` | nenhuma frase em português fora do conteúdo da pessoa |
| Entrar, aprovar, ver o ok cair e montar um anúncio até o rascunho, em inglês | no Chromium, em tamanho de celular | percorrido uma vez, sem conta ligada |

A bateria inteira, na primeira tabela, já roda com o inglês junto. A tradução foi feita por IA e relida por outro agente. Ninguém que tenha o inglês como língua materna a leu.

## O que não foi provado

**Nas contas de verdade**
- Conectar uma conta, publicar, renovar a chave do Instagram, criar ou ligar uma campanha com esta versão.
- Os passos no site da Meta, que saíram da documentação. Ninguém os refez numa conta nova.
- Um túnel ligado. Os comandos do Tailscale e da Cloudflare foram lidos na documentação. Não sabemos se a Meta busca a foto pelo Tailscale Funnel.
- O rótulo de IA aparecendo num post. O campo saiu da documentação da Meta, lida em 24/12/2026. Ela não cita o Story à parte: ele vai marcado porque só o item de carrossel é exceção.
- TikTok, YouTube, Google Ads e TikTok Ads, que são experimentais. Com aplicativo próprio, o TikTok só publica em modo privado: a auditoria deles não aceita ferramenta de uso próprio.

**Com agentes**
- Um modelo usando as ferramentas por MCP. O agente do teste usou os mesmos pedidos por HTTP, na sessão em que instalou.
- Um computador com história ou outro sistema. Os dois testes foram num Linux limpo, em 24/12/2026, e o corte de foto pedido pelo agente veio depois deles.
- O Codex enviando foto. No modo padrão ele bloqueia a rede do terminal, e o guia avisa.

**Em outros lugares**
- Mac, Windows, ARM ou qualquer outra máquina. Nada foi testado no Docker Desktop.
- iPhone, Android e Safari de verdade. As telas foram vistas nos motores Chromium e WebKit, no Linux.
- Domínio de verdade. O proxy testado foi um nginx em laboratório. Cloudflare na frente, não.
- Leitor de tela e contraste.
- Muita gente ou muitos posts ao mesmo tempo.

**De fora**
- Auditoria de segurança por outra pessoa. A leitura por IA, na tabela acima, não é isso.

## Limites conhecidos

- **O computador precisa estar ligado na hora do post.** Se passar de 2 horas do horário, ou do seu ok em “Publicar agora”, o post não sai sozinho: espera você.
- **Tirar o ok no último segundo.** O painel confere o ok ao começar, depois de mandar o arquivo e logo antes do pedido que publica. Sobra o tempo desse pedido: se você tirar o ok enquanto ele está no caminho, o post sai.
- **Quando a resposta da rede se perde**, o painel pergunta ao Instagram o que houve com aquele envio, pelo número que guardou antes de pedir. Se não saiu, ele diz, e você decide se manda de novo. Se saiu e o link não aparece entre os 10 posts mais recentes, fica “Publicada, sem link”. Pelo Postiz não há essa pergunta: ele procura o post e, se não achar, você decide.
- **O rótulo de IA só vai sozinho ao Instagram ligado direto e aos vídeos do TikTok.** Nas outras redes, a tela lembra você de marcar. Pelo Postiz, um post marcado não pode ser programado para o Instagram. Anúncio não tem essa marca no painel. E o painel não olha a imagem: confia em quem responde.
- **Um vídeo demorado segura a fila.** O painel manda um post por vez, e a espera pode chegar a 5 minutos; num carrossel, a 10. Em “Enviar agora”, a página espera o mesmo tempo; se você fechar, o envio segue.
- **Foto nas outras redes vai como está,** inclusive com o lugar que o celular gravou. O painel só limpa a que sai para o Instagram e o TikTok.
- **Queda no meio de uma operação no Google Ads ou no TikTok Ads** aparece no painel, mas ele não confere sozinho.
- **Os prazos** de 30 minutos para dar um envio como parado e de 2 horas sem confirmação são escolha, e não medição.
- **Assuntos com regra própria na Meta**, como crédito, emprego, moradia e política, são recusados. O painel confia na resposta de quem cria o anúncio.
- **A trava do agente é da chave, e não do computador.** Está no [SECURITY.md](SECURITY.md#o-limite-a-trava-é-da-chave-e-não-do-computador).
