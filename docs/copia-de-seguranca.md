# Cópia de segurança

**Português** · [English](backup.md)

Um arquivo só, com o banco, a configuração e todas as fotos e vídeos. Dá para fazer com o painel ligado.

> **A cópia leva as chaves das suas contas.** Quem abrir o arquivo publica e gasta por você. Ponha senha e guarde fora do computador.

Rode os comandos na pasta do projeto, no terminal do Linux ou do macOS. No Windows, use o terminal do Linux que o próprio Windows instala (`wsl --install`).

## Fazer

```bash
sh ops/copia-criar.sh
```

Ele pede uma senha e grava `social-AAAA-MM-DD-HHMM.copia` na pasta. Se você só apertar Enter, a cópia sai **sem senha**.

- **Perdeu a senha, perdeu a cópia.** Não há como recuperar.
- As cópias temporárias que o Instagram busca não entram.
- O arquivo `.env` não entra. Se você tem um, guarde junto.
- A cópia não é automática. Faça uma antes de atualizar e sempre que conectar conta nova.

## Restaurar

Só funciona num Social **ainda não usado**, para nunca apagar nada. Em outro computador, baixe o projeto, ponha o seu `.env` e, **antes de subir o painel**, rode:

```bash
sh ops/copia-restaurar.sh social-AAAA-MM-DD-HHMM.copia
docker compose up --build --detach --wait
```

Ele confere cada arquivo antes de pôr no lugar. Cópia cortada, alterada ou com senha errada não restaura nada.

Depois de restaurar:

- Entre de novo, com a mesma senha de antes.
- **Post que estava na fila não sai sozinho.** A cópia não sabe o que foi publicado depois dela. Olhe o seu perfil e decida cada um em **Agenda**.
- **Post que estava saindo na hora da cópia** aparece como sem confirmação. Ele pode ter ido ao ar: confira no perfil. O painel não envia de novo.
- Ok de anúncio ainda não usado precisa ser dado de novo.
- Links para comentar e códigos de envio de agente param de valer. A chave do agente continua.
- **Não deixe os dois computadores ligados com a mesma conta.** O antigo continuaria publicando o que já tinha ok.

## Sem senha

A cópia sem senha é um `.tar` comum: `tar -tf arquivo` lista o que tem dentro.
