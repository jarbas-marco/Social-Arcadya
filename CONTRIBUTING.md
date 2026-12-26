# Mexer no código

Conserto pequeno, texto confuso, passo da Meta que mudou de nome: mande direto. Coisa maior, abra uma issue antes, para ninguém trabalhar à toa. Falha de segurança vai pelo [aviso privado](SECURITY.md#achou-uma-falha).

## Rodar os testes

Todos, do jeito que o repositório confere. Leva alguns minutos e não precisa de Python no computador:

```bash
docker build --target testes .
```

Só uma parte, depois de montar essa imagem uma vez:

```bash
docker build --target testes --tag social-testes .
docker run --rm social-testes python -m pytest -q -p no:cacheprovider tests/test_porta_agente_rotas.py
```

O código vai dentro da imagem. Mudou algo, monte de novo.

Teste não sai da máquina: `tests/conftest.py` derruba a conexão. Para as redes, use os simuladores que já existem. Nunca ponha conta, chave ou dado real num teste.

## O que não muda sem conversa

- **O ok é de uma pessoa e vale para uma versão.** Nada publica, liga campanha ou gasta sem ele.
- **A lista do agente** fica em `ACOES`, em `app/porta_agente.py`. Ela propõe e lê. Nada que aprove, agende, publique, gaste ou leia credencial entra ali.
- **As telas não têm JavaScript.** O texto de um agente aparece ao lado do botão de aprovar, e a política da página bloqueia script.
- **Só o próprio computador alcança o painel.** Os `127.0.0.1` do `compose.yaml` ficam.

## Rota nova exige uma decisão

Criou uma rota? Diga quem a alcança, em dois lugares:

- `tests/rotas_decididas.txt`: `pessoa`, `agente` ou `publica`. Quase sempre é `pessoa`.
- a tabela `ROTAS`, em `tests/test_acesso_rotas.py`: que papel, em que marca.

Sem isso os testes falham, de propósito.

## Antes de mandar

- Conserto vem com um teste que falhava antes.
- Texto de tela é em português simples e cabe num celular. Diga o que acontece, sem termo técnico.
- Frase nova passa por `tr`, em português, e ganha o par em `app/idiomas/en/`. Esqueceu? `tests/test_ingles_catalogo.py` ou `tests/test_ingles_telas.py` diz qual. Mudou um guia? O par dele em inglês muda junto.
- Mudou o nome de um botão que um guia cita? `tests/test_guias.py` aponta qual ficou velho.
- Não prometa no README o que não tem prova no [STATUS.md](STATUS.md).

Ao mandar, você aceita que a sua parte saia sob a mesma licença, a [AGPL-3.0](LICENSE).
