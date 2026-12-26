# Conectar os seus anúncios da Meta

**Português** · [English](connect-meta-ads.md)

O Social leva a campanha para a Meta **sempre pausada**. Ligar, e gastar, é uma decisão à parte, sua.

Para anunciar na **sua** conta, **não precisa de análise da Meta nem de verificação de empresa**. Precisa criar um app seu e **publicá-lo**. Também não precisa de túnel nem de endereço público: a imagem e o vídeo vão direto do seu computador para a Meta.

> **O que foi testado e o que não foi.** Os passos no site da Meta (1 a 5) saíram da documentação oficial, lida em 23/12/2026. Ninguém os refez ainda numa conta nova. Os passos no Social foram testados com uma Meta simulada.

## Antes de começar

- Uma **Página do Facebook** sua.
- Um **portfólio empresarial** na Meta, com a Página e a **conta de anúncios** dentro.
- Conta de anúncios **ativa** e em **reais (BRL)**. O Social recusa outra moeda.
- Autenticação em dois fatores ligada.

## No site da Meta

**1. Cadastre a forma de pagamento.**
Em **Cobrança e pagamentos**, abra **Configurações de pagamento > Adicionar forma de pagamento**. Se a conta for de saldo pré-pago, adicione dinheiro a ela.

**2. Anote o número da conta de anúncios.**
Ele aparece no [Gerenciador de Anúncios](https://adsmanager.facebook.com), nas configurações da conta.

**3. Crie e publique o app.**
- Abra <https://developers.facebook.com/apps/creation/>, dê nome e e-mail e clique em **Next**.
- Na lista de casos de uso, procure o que fala em **anúncios** ou **Marketing API**.
- Escolha o seu portfólio empresarial. Não precisa estar verificado.
- Clique em **Go to dashboard** e abra **Publish**. A tela lista o que falta, como política de privacidade, termos, ícone e categoria. A política e os termos precisam estar numa página pública. Preencha e publique.

Não peça análise (App Review). Mas publique: com o app em desenvolvimento, a Meta recusa o anúncio com o erro 1885183.

**4. Crie o usuário do sistema.**
- Nas **Configurações** do Meta Business Suite, abra **Usuários > Usuários do sistema**.
- Clique em **Adicionar novo usuário do sistema**, dê um nome e confirme.
- Atribua a ele a sua Página e a sua conta de anúncios, com permissão para gerenciar anúncios.

Nem toda empresa tem essa opção. Se não aparecer, veja a [alternativa](#se-não-houver-usuário-do-sistema).

**5. Gere o token.**
- No usuário criado, clique em **Gerar novo token**.
- Escolha o seu app e marque `ads_management`, `ads_read`, `pages_show_list` e `pages_read_engagement`.
- Se a tela perguntar a validade: o que vence dura 60 dias e você troca à mão; o que não vence dá menos trabalho, mas um vazamento dura mais.
- Clique em **Gerar token** e **copie na hora**.

Esse token pode gastar o seu dinheiro. Não cole em conversa, e-mail ou arquivo do projeto, e não entregue ao seu agente.

## No Social

**6. Diga quem libera verba.**
Abra **Anúncios** e clique em **Quem libera verba**. Só o administrador vê esse botão.
- Em **Contas de anúncios da Meta**, ponha o número do passo 2.
- No seu nome, marque **Libera verba** e **Cuida da conta**.
- Em **Sua senha, de novo**, digite a senha do Social e clique em **Salvar**.

Só gasta quem estiver marcado, e só nas contas dessa lista. A mudança vale na hora e fica registrada, com data e autor.

**7. Ligue a leitura da conta.**
Abra **Tráfego** e, nos conectores, **Conectar Meta Ads, TikTok Ads ou Plausible (Token / API Key)**.
- Em **Plataforma**, escolha **Meta Ads (Graph API)**.
- Em **ID da conta ou domínio**, ponha o número com `act_` na frente.
- Cole o token em **Token de leitura ou API Key** e clique em **Salvar conector cifrado**.

**8. Guarde a chave que cria anúncios.**
Volte a **Anúncios**. No fim da página, em **Gateway central de escrita Meta Ads**, cole o mesmo token em **Token System User com ads_management** e clique em **Salvar credencial de escrita**.

**9. Teste sem gastar.**
Clique em **Testar conexão sem gasto**. Nada é criado. A conta precisa aparecer ativa e em BRL.

**10. Escolha a Página.**
Clique em **Escolher página autorizada na Meta**, selecione a marca e a sua Página e clique em **Vincular ao produto**.

**11. Leve a primeira campanha.**
- Crie o rascunho com valor **total**, início e término. Responda se o anúncio fala de crédito, emprego, moradia, política ou tema social.
- Abra o rascunho, clique em **Aprovar publicação pausada** e depois em **Publicar pausada na Meta**.
- No Gerenciador de Anúncios, **confira**: campanha, conjunto e anúncio pausados, com o valor e a data final certos.
- Só então decida se liga: **Aprovar ativação com teto** e **Ativar veiculação na Meta**.

## Se não houver usuário do sistema

Dá para usar um token seu. No [Graph API Explorer](https://developers.facebook.com/tools/explorer), escolha o seu app em **Meta App**, **User Token** em **User or Page**, adicione as permissões do passo 5 e clique em **Generate Access Token**. Depois cole no [Access Token Debugger](https://developers.facebook.com/tools/debug/accesstoken), clique em **Debug** e em **Extend Access Token**. Ele dura cerca de 60 dias, cai se você trocar a senha, e o Social não o renova. Os passos 7 e 8 não foram testados com esse tipo de token.

## Se der erro

| O que aparece | O que fazer |
|---|---|
| “Esta conta não foi habilitada para operação no Social” | O número não está em **Quem libera verba** (passo 6) |
| 1885183, app em modo de desenvolvimento | Publique o app (passo 3) |
| Excesso de chamadas (códigos 17, 613, 80004) | Espere pelo menos 5 minutos. Conta nova tem um teto baixo. **Antes de repetir, veja no Gerenciador o que já foi criado** |
| “Beneficiary/payer is missing” (3858634, 3858636) | A Meta quer a declaração de anunciante e pagador, que o Social **ainda não envia**. Crie a campanha pelo Gerenciador |
| Resultado incerto ou tempo esgotado | Não clique de novo. Use **Inspecionar estado na Meta** |

## Assuntos que o Social não leva

Crédito e serviço financeiro, emprego, moradia, política e tema social têm regra própria na Meta: é preciso declarar o assunto, o público fica limitado e, em política, a Meta pede autorização. O Social não faz essa declaração. Se você responder que sim, ele recusa e explica. Não responda “não” para passar: a Meta pode recusar o anúncio e restringir a conta.

## Para não ter a conta bloqueada

- Todo anúncio passa pela análise da Meta, em geral em até 24 horas. Recusa aparece em **Qualidade da Conta**, onde se pede revisão.
- Evite falha de pagamento e contestação no cartão.
- Não misture anúncios de empresas diferentes na mesma conta.

## O que o Social não faz

Não aumenta o limite da sua conta, não passa pela análise por você e não desfaz gasto. Se algo estiver no ar e não deveria, **pause direto no Gerenciador de Anúncios**.

Google Ads e TikTok Ads são experimentais e não usam a tela **Quem libera verba**.

Fontes, lidas em 23/12/2026: [autorização](https://developers.facebook.com/documentation/ads-commerce/marketing-api/get-started/authorization) · [usuários do sistema](https://www.facebook.com/business/help/503306463479099) · [forma de pagamento](https://www.facebook.com/business/help/132073386867900) · [limites](https://developers.facebook.com/documentation/ads-commerce/marketing-api/overview/rate-limiting) · [erros](https://developers.facebook.com/documentation/ads-commerce/marketing-api/error-reference) · [assuntos com regra própria](https://developers.facebook.com/documentation/ads-commerce/marketing-api/audiences/special-ad-category).
