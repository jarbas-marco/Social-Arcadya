# Social Arcadya

**Seu agente de IA monta o post e o anúncio. Nada vai pro ar e nada gasta sem o seu ok.**

É um painel que roda no seu computador e fica entre o agente e as contas de verdade. O agente propõe. Você olha a imagem, lê a legenda e decide. No Instagram, ele publica na hora marcada. No TikTok, deixa o vídeo e a legenda prontos, e você posta no app.

**Português** · [English](README.en.md)

<img src="docs/imagens/aprovar.png" width="360" alt="Tela de celular com um post esperando o ok: a imagem, a legenda, a linha que diz que vai com o rótulo de IA e, embaixo, os botões Aprovar e Pedir ajuste">

## Manda este link pro seu agente

```text
https://github.com/jarbas-marco/Social-Arcadya
```

Diga que quer um igual. O caminho está escrito para agentes que rodam comandos no seu computador, como Claude Code, Codex e OpenClaw, e pede que eles só parem no que é seu: autorizar a instalação, a senha, as contas e o ok.

> **Você é o agente?** Siga o [AGENTS.md](AGENTS.md) desde a primeira linha ([texto puro](https://raw.githubusercontent.com/jarbas-marco/Social-Arcadya/main/AGENTS.md)).

## Prefere instalar você mesmo?

Precisa de git e [Docker](https://docs.docker.com/get-docker/) com Compose.

```bash
git clone https://github.com/jarbas-marco/Social-Arcadya social-arcadya && cd social-arcadya
docker compose up --build --detach --wait
docker compose logs painel
```

O último comando mostra o usuário `admin` e a senha, sorteada na hora. Entre em <http://127.0.0.1:3147> e troque a senha tocando no seu nome, no menu.

Para ter o que olhar, sem ligar conta nenhuma:

```bash
docker compose exec painel python -m app.cli demonstracao criar
```

<img src="docs/imagens/inicio.png" width="720" alt="Primeira tela no computador: a padaria inventada, os posts que esperam o ok e o caminho para o próximo">

Aparece uma padaria inventada, com posts esperando o seu ok e um anúncio em rascunho. Aprove um post, troque uma palavra dele e veja o ok cair. **O ok vale para uma versão.** Mudou, nasce outra, e ela começa sem ok.

<img src="docs/imagens/ok-caiu.png" width="360" alt="Tela de celular avisando que o ok caiu porque o texto mudou, com o nome de quem tinha aprovado e a palavra trocada em destaque">

## O que o agente pode, e o que ele não pode

Ele entra com uma chave própria, por MCP ou HTTP. Cada chave vale para uma marca.

| Com a chave, ele faz | Se tentar, recebe 403 |
|---|---|
| lê as regras que você escreveu para a marca | aprovar |
| envia foto e vídeo | agendar ou publicar |
| cria post e rascunho de anúncio, e refaz quando você pede | ligar campanha ou liberar verba |
| acompanha o andamento e os seus comentários | mexer em conta, usuário ou senha |

Anúncio tem uma permissão a mais: quem libera verba. A campanha chega na Meta pausada, com teto total e data para acabar. Ligar é outra decisão.

<img src="docs/imagens/anuncio.png" width="360" alt="Tela de celular com um anúncio em rascunho: o teto total, a data em que ele acaba e o que falta para levá-lo à Meta">

## O que está provado e o que é experimental

**Esta versão aberta ainda não publicou numa conta de verdade.** Ela foi testada com redes simuladas. Saiu da versão que uso em casa, que já publicou 23 posts no Instagram e levou dezenas de campanhas para a Meta. Lá, o ok costuma sair na conversa, e é o agente que o registra. A porta que só deixa propor nasceu aqui.

- **Instagram e anúncios da Meta:** em uso na versão de casa, simulados nesta.
- **TikTok, com você postando:** depois do ok, o painel separa o vídeo e a legenda, você posta no app e cola o link. Não precisa ligar conta. Nas outras redes também funciona assim.
- **Postar sozinho no TikTok e no YouTube, Google Ads e TikTok Ads:** experimentais. Nada meu foi pro ar por eles.

O [STATUS.md](STATUS.md) tem cada prova, com o comando para repetir, e a lista do que falta provar.

## O que protege, e o que não protege

- O painel só abre no computador em que está instalado. Para usar no celular, ele precisa de um domínio com HTTPS.
- As chaves das suas contas ficam cifradas. A chave do agente não alcança nenhuma.
- As telas não rodam JavaScript. Um script escondido numa legenda não aperta o botão por você.
- Para o Instagram buscar a foto, você liga um túnel numa porta que só entrega aquela mídia, e só durante o envio.

**A trava é da chave, e não do computador.** Um agente que usa o seu terminal, o Docker ou o navegador em que você entrou tem outros caminhos, como qualquer programa seu. Quer separação de verdade? Ponha o painel em outra máquina. O resto está no [SECURITY.md](SECURITY.md).

## Parar e apagar

```bash
docker compose down            # para, e guarda os dados
docker compose down --volumes  # para, e apaga tudo
```

Para tirar só a padaria: `docker compose exec painel python -m app.cli demonstracao apagar`.

## Para onde ir depois

- [Ligar o seu agente](docs/agente.md)
- [Conectar o Instagram](docs/conectar-instagram.md) e [os anúncios da Meta](docs/conectar-anuncios-meta.md), com um aplicativo seu, sem passar por análise
- [Cópia de segurança](docs/copia-de-seguranca.md)
- [Mexer no código](CONTRIBUTING.md)

Versão 0.1.0, de Marco André Naves. Licença [AGPL-3.0](LICENSE): use e mude à vontade; se oferecer como serviço, abra as mudanças também. O que é de terceiros está em [LICENCAS-DE-TERCEIROS.md](LICENCAS-DE-TERCEIROS.md).
