# Conectar o seu Instagram

**Português** · [English](connect-instagram.md)

Você cria um aplicativo **seu** na Meta, para a **sua** conta. Para usar só as suas contas, **não precisa de análise da Meta nem de verificação de empresa**.

> **O que foi testado e o que não foi.** Os passos no site da Meta (1 a 4) e nos túneis (6) saíram da documentação oficial, lida em 23/12/2026. Ninguém os refez ainda numa conta nova. Os passos no Social foram testados com uma Meta simulada. Se uma tela aparecer com outro nome, siga o sentido e avise no repositório.

## Antes de começar

- Instagram em conta **profissional** (Empresa ou Criador) e **pública**.
- Uma conta no Facebook, para entrar no site de desenvolvedores da Meta.
- Autenticação em dois fatores ligada.
- O Social no ar, em <http://127.0.0.1:3147>, num computador que fique ligado na hora do post.
- Um endereço `https`, por onde a Meta busca a foto. O passo 6 cria um, de graça, sem abrir o painel para a internet.

## No site da Meta

O site muda bastante e pode aparecer traduzido. Os nomes em inglês são os da documentação.

**1. Cadastre-se como desenvolvedor.**
Abra <https://developers.facebook.com/> e entre. Se for a primeira vez, o site pede o cadastro.

**2. Crie o app.**
Abra <https://developers.facebook.com/apps/creation/>.
- Dê um nome e um e-mail de contato. O nome não pode ter “Instagram”, “Facebook”, “Insta” nem “FB”. Clique em **Next**.
- Na lista de casos de uso, marque **Manage messaging & content on Instagram**. Caso de uso adicionado **não pode ser removido**.
- Na pergunta sobre portfólio empresarial, pode escolher **I don't want to connect a business portfolio yet**.
- Avance até **Go to dashboard**.

**3. Escolha o login do Instagram e as permissões.**
- Clique em **Customize** no caso de uso do Instagram e abra **API setup with Instagram Login** (em algumas telas, **API setup with Instagram business login**).
- Clique em **Add all required permissions**.
- Em **Permissions and features**, confira se **`instagram_business_content_publish`** está adicionada. É ela que permite publicar.

Não apareceu essa opção? Use o [token que não vence](#token-que-não-vence).

**4. Gere o token.**
- Em **Generate access tokens**, clique em **Add account**, entre no Instagram e confirme.
- Se aparecer convite de testador, aceite no Instagram pela web: **Settings > Website permissions > Apps and websites > Tester Invites**.
- Ao lado da sua conta, clique em **Generate token** e **copie**. Ele começa com `IGA`.

Esse token é a chave da sua conta. Não cole em conversa, e-mail ou arquivo do projeto, e não entregue ao seu agente.

## No Social

**5. Cole o token.**
Abra **Redes**. No cartão do Instagram, abra **Conectar com token ou Unified Login**.
- Escolha a marca.
- Cole em **Token da Meta** e deixe **ID da conta Instagram** vazio.
- Clique em **Conectar Instagram**.

O seu `@usuario` aparece em **Contas vinculadas**. Conectar não publica nada.

**6. Ligue o endereço de mídia.**
A Meta não recebe a foto do seu computador: ela **busca** num endereço público `https`. O painel continua fechado; você abre só uma porta que entrega mídia e mais nada.

Essa porta já está no ar em `127.0.0.1:3148`. Ela é um programa separado, que **não enxerga o banco, as chaves nem o painel**: só uma pasta com a cópia do que está sendo publicado agora. A cópia entra na hora do envio e sai quando o post é publicado, quando você retira o ok ou, no máximo, em uma hora. Qualquer outro endereço responde “não encontrado”. Falta ligar um túnel até ela. Escolha um:

<details>
<summary><strong>Não tenho domínio: Tailscale Funnel</strong></summary>

1. Crie uma conta e instale o Tailscale: <https://tailscale.com/download>. No Linux, depois de instalar, rode `sudo tailscale up`.
2. Ligue o Funnel **na porta de mídia**:

   ```bash
   tailscale funnel --bg 3148
   ```

   No Linux, se faltar permissão, use `sudo`. Na primeira vez ele mostra um link: abra e autorize.
3. Ele responde com o seu endereço, como `https://seu-computador.seu-nome.ts.net`. Copie. Com `--bg` ele volta sozinho quando o computador reinicia.

Para ver: `tailscale funnel status`. Para desligar: `tailscale funnel --https=443 off`.

O Funnel existe em todos os planos, está em beta e tem limite de banda. O nome pode levar até 10 minutos para funcionar.

</details>

<details>
<summary><strong>Tenho um domínio na Cloudflare: Cloudflare Tunnel</strong></summary>

1. No painel da Cloudflare, abra **Networking > Tunnels** e clique em **Create a tunnel**. Dê um nome e clique em **Create Tunnel**.
2. Escolha o seu sistema, copie o comando de instalação e rode no seu computador. Espere conectar e clique em **Continue**.
3. Abra o túnel e, em **Routes**, clique em **Add route > Published application**.
4. Preencha um subdomínio só para isso, como `midia`, e escolha o seu domínio. Em **Service URL**, ponha `http://localhost:3148`.
5. Clique em **Add route**. O seu endereço é `https://midia.seudominio.com.br`.

Não ponha tela de login (Access) nem desafio contra robôs nesse endereço: a Meta não passa por eles.

O túnel rápido (`trycloudflare.com`) não serve: o endereço muda a cada vez.

</details>

> **Nunca aponte o túnel para a porta 3147.** Ela é o painel. A de mídia é a **3148**.

Agora conte o endereço ao Social. Na pasta do projeto, crie o arquivo `.env` (ou edite o seu) com esta linha:

```bash
SOCIAL_MEDIA_PUBLIC_URL=https://o-endereco-que-voce-copiou
```

E aplique:

```bash
docker compose up --detach --wait
```

**7. Teste o endereço.**
- Em **Redes**, no bloco **Endereço de mídia**, clique em **Testar endereço de mídia**. O Social põe ali uma imagem de um ponto, busca pela internet e apaga.
- Depois abra o endereço **no celular, sem o Wi-Fi**. Página em branco ou “não encontrada” é o certo. Se aparecer a tela de entrar do Social, desligue o túnel: ele está na porta errada.

**8. Publique o primeiro post.**
Aprove um post, abra **Publicação** e programe. Depois veja o seu perfil **numa janela anônima**.
- Apareceu: pronto.
- Só você vê: publique o app no menu **Publish** do site da Meta. A tela diz o que falta. Publicar o app não é pedir análise.

O computador precisa estar ligado na hora do post, com o Social e o túnel no ar. Se passar de 2 horas do horário, o Social não publica sozinho: ele pergunta.

## A chave se renova sozinha

O token do passo 4 vale 60 dias. O Social pede a renovação à Meta depois do primeiro dia e, dali em diante, sempre que faltam 30 dias. Você não faz nada.

Se a Meta recusar, aparece um aviso na primeira tela e em **Redes**. Refaça os passos 4 e 5. Isso acontece se você trocar a senha do Instagram ou tirar a permissão, ou se o computador ficar desligado até a chave vencer.

## Token que não vence

Para quem tem um **portfólio empresarial**: ligue o app e a conta do Instagram ao portfólio, crie um **usuário do sistema**, atribua a conta a ele e gere o token com `instagram_basic` e `instagram_content_publish`. Os cliques estão nos passos 4 e 5 de [Conectar os anúncios](conectar-anuncios-meta.md). Ele começa com `EAA` e vai no mesmo campo do passo 5. O Social não tenta renovar esse token. Conforme a conta estiver ligada, a Meta também pede uma Página do Facebook e `pages_read_engagement`.

O **Unified Login**, que aparece na mesma tela, só funciona com o painel num domínio com HTTPS.

## Limites da Meta

- Há um máximo de publicações a cada 24 horas. A Meta escreve 50 numa página e 100 em outra, então o Social **pergunta a ela antes de cada envio**. Acabou, o post espera e o painel avisa.
- Foto em JPEG até 8 MB, no feed com proporção entre 4:5 e 1,91:1. O Social cuida disso:
  - **Corte:** foto alta ou larga demais é cortada pelo centro quando você salva no Estúdio, e a tela do post avisa. Confira antes do ok. No carrossel, todas seguem a primeira. Story não é cortado.
  - **Na saída:** vira JPEG de até 1440x2560, em pé e sem os dados da câmera, como o lugar onde foi tirada.
  - **Não entram:** foto acima de 64 milhões de pixels (WEBP, 32 milhões) e HEIC, do iPhone: exporte em JPG. GIF e imagem com movimento também não: use um vídeo.
- Carrossel até 20 itens. Reel de 3 segundos a 15 minutos, até 300 MB. Story em vídeo de 3 a 60 segundos, até 100 MB.
- **Vídeo demora.** Depois que recebe o arquivo, a Meta leva até uns 5 minutos processando. O Social espera. Passou disso, o post não sai e o painel pergunta a você o que fazer.
- **Feito com IA e parece real?** Marque a caixa no Estúdio, e o post vai com o rótulo de IA. Quem esconde [sai das recomendações](https://creators.instagram.com/blog/evolving-our-approach-to-labeling-ai-generated-content). Pelo Postiz o rótulo não vai: nesse caso, o Social não deixa programar.
- Story não leva figurinha, link nem enquete.
- App sem uso por 90 dias fica inativo e perde os tokens.

## Para não ter a conta bloqueada

- Use só este caminho oficial. Nada de robô que entra com a sua senha.
- Publique em ritmo de gente e não repita o mesmo conteúdo em massa.
- Não compre nem troque curtidas ou seguidores.

Fontes, lidas em 23/12/2026: [publicação](https://developers.facebook.com/documentation/instagram-platform/content-publishing) · [limite diário](https://developers.facebook.com/documentation/instagram-platform/instagram-graph-api/reference/ig-user/content_publishing_limit) · [níveis de acesso](https://developers.facebook.com/documentation/instagram-platform/overview) · [token](https://developers.facebook.com/documentation/instagram-platform/instagram-api-with-instagram-login/get-started) · [renovação](https://developers.facebook.com/documentation/instagram-platform/reference/refresh_access_token) · [Tailscale Funnel](https://tailscale.com/docs/features/tailscale-funnel) · [comando do Funnel](https://tailscale.com/docs/reference/tailscale-cli/funnel) · [Cloudflare Tunnel](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/get-started/create-remote-tunnel/).
