# Segurança

**Português** · [English](SECURITY.en.md)

Este painel guarda chaves que publicam e gastam no seu nome. Aqui está onde elas ficam, quem as alcança e o que esta versão não resolve.

## Achou uma falha?

Não abra uma issue. Use o [aviso privado do GitHub](https://github.com/jarbas-marco/Social-Arcadya/security/advisories/new): só o autor vê. Diga o que acontece, como repetir e em que versão. Não mande chave, senha nem dado de ninguém.

O projeto é mantido por uma pessoa e não promete prazo de resposta. Só a versão mais nova recebe correção.

## O que o painel guarda, e onde

Tudo fica no seu computador, no volume `dados` do Docker. Nada é mandado ao autor.

| O quê | Como fica |
|---|---|
| Chaves das suas contas nas redes | cifradas com AES-256-GCM, cada uma presa à própria conta |
| Chave que abre as outras | num arquivo à parte do banco, **no mesmo volume** |
| Chave secreta do seu aplicativo da Meta (App Secret) e chave do Postiz, se você usar um deles | **sem cifra**, em arquivos que só o painel lê, no mesmo volume |
| Senha de cada pessoa e chave de cada agente | só um resumo, que não volta a ser a senha nem a chave |
| Posts, fotos, comentários e registro de quem fez o quê | sem cifra |

Cifrar o banco protege contra uma cópia só do banco. Quem leva o volume inteiro leva tudo e abre tudo. Use a cifra de disco do sistema.

## O que fica na internet

De fábrica, nada. O painel (porta 3147) e a porta de mídia (3148) só atendem o próprio computador.

Para publicar no Instagram, você liga um túnel na **porta de mídia**. Ela tem programa, rede e pasta próprios. Não alcança o banco, as chaves nem o painel, e não escreve em lugar nenhum. Ela só entrega a cópia do que está sendo publicado.

- **Quem tem o link exato** baixa aquela foto ou aquele vídeo enquanto o envio dura: 20 minutos de fábrica, uma hora no máximo. O link é sorteado e vai só para a Meta.
- **Quem não tem o link** recebe 404 em qualquer endereço.
- **Você retirou o ok pelo painel?** O arquivo some antes de o painel responder. Um download já começado termina.

**Nunca aponte o túnel para a 3147.** Isso põe a tela de entrar na internet.

**Docker Desktop, no Mac e no Windows.** Nele, um contêiner pode alcançar serviços do próprio computador. Quem invadisse a porta de mídia chegaria à tela de entrar do painel, ainda sem a senha. Isso saiu do modo como o Docker Desktop funciona e não foi testado aqui. No Linux, o teste mostrou que ela não alcança.

## O que a chave do agente alcança

Ela vale para um agente e uma marca, e só vê o que aquele agente propôs. Serve para ler as regras da marca, enviar foto e vídeo, criar e refazer propostas e ler comentários.

Com ela, o resto do painel responde 403, em qualquer método e endereço, e rota nova já nasce negada. As exceções não entregam nada: ler `/saude` diz a qualquer um se o painel está no ar; link de mídia malfeito, ou endereço que não existe dentro da própria porta, dá 404; e pedido grande demais é recusado antes, com 413. Você revoga a chave na tela **Agentes**.

### O limite: a trava é da chave, e não do computador

Um agente que roda na sua máquina com acesso ao terminal, ao Docker ou ao navegador em que você entrou não precisa da chave. **Quem tem o Docker troca a senha do administrador e entra como você.** Nenhum painel local impede isso. O Social conta: senha trocada por comando vira um aviso ao administrador, na primeira tela, até alguém responder.

Se quer a separação de verdade, ponha o painel em outra máquina, ou em outro usuário do sistema sem acesso ao Docker, e não entregue ao agente a sua senha.

E leia antes de aprovar. O ok garante que sai exatamente aquela versão. Não garante que o texto está certo.

## Senha errada muitas vezes

Cinco erros seguram a entrada por 15 minutos. Mas isso só vale quando o painel sabe de quem é cada tentativa. Sem um proxy declarado, quem chega vem do próprio computador, do Docker ou da rede da casa, e um endereço desses pode ser de várias pessoas. Aí o freio só age com 50 erros, dentro ou fora do Docker.

**A sobra:** quem alcança o painel e erra 50 vezes tranca, por 15 minutos, até você, se estiver num navegador que nunca entrou. O navegador em que você já entrou continua funcionando. Para liberar na hora:

```bash
docker compose exec painel python -m app.cli liberar-entrada
```

## Com um domínio

O painel exige HTTPS, menos em `/saude`, que só diz se ele está no ar. E só acredita no proxy que você declarar em `SOCIAL_PROXIES_CONFIAVEIS`, no `.env`. Declare o menor endereço possível: quem estiver nele se passa por qualquer um. Isso foi testado com nginx, em laboratório. Com a Cloudflare na frente, não.

## A cópia de segurança leva as chaves

Quem abre a [cópia](docs/copia-de-seguranca.md) publica e gasta por você. Ponha senha nela e guarde fora do computador. Se a cópia vazou, trocar a senha do painel não basta: gere chaves novas na Meta e cancele as antigas.

## Falha conhecida numa dependência

O Pillow 13.0.0, que lê as imagens, tem a [CVE-2026-137940](https://github.com/advisories/GHSA-rr9w-vmjp-9cg9), sem versão corrigida em 24/12/2026. Ela é do ImageMath, uma parte que este código não usa.

Toda semana o repositório confere as bibliotecas Python e acusa falha nova. O que vem do Debian na imagem, como o ffmpeg, fica fora dessa conferência: monte a imagem de novo de tempos em tempos, com `docker compose build --pull --no-cache`.

## O que ninguém conferiu

Não houve auditoria de fora. Outro modelo de IA leu o código duas vezes, e isso não a substitui. As provas e o que falta estão no [STATUS.md](STATUS.md).
