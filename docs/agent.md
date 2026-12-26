# Agent access

[Português](agente.md) · **English**

An AI agent proposes posts and ads and keeps track of them. Approving, scheduling, publishing and spending belong to the user, in the dashboard.

## Create the key

In the dashboard, under **Agents**, the administrator names the agent, chooses the brand and sees the key **once**. The dashboard keeps only a hash of it: if you lose the key, replace it in the same place.

Each key works for one agent and one brand. With it, the agent sees and changes **only what it proposed itself**. For another brand, create another agent.

On the same screen, you write the **brand's rules**: the tone, what to avoid and what to always say. The agent reads them before it writes anything.

## Language

Tool, field and code names are in Portuguese and never change. Explanations, statuses and errors come in the brand's language: the language of the person who created the brand's first key. You can change it in **System**, under **Change name or time zone**. A request that sends `Accept-Language: en` or `pt` gets that language. Captions, titles, rules and comments are never translated.

## Connect over MCP

The address is the dashboard's, with `/mcp` at the end. On the machine where it runs: `http://127.0.0.1:3147/mcp`. The Agents screen shows these commands already filled in.

**Claude Code**

```bash
claude mcp add --scope user --transport http social-arcadya http://127.0.0.1:3147/mcp \
  --header "Authorization: Bearer YOUR_KEY"
```

**Codex**, at the end of `~/.codex/config.toml`:

```toml
[mcp_servers.social-arcadya]
url = "http://127.0.0.1:3147/mcp"
http_headers = { Authorization = "Bearer YOUR_KEY" }
```

**OpenClaw**

```bash
openclaw mcp set social-arcadya '{"url":"http://127.0.0.1:3147/mcp","transport":"streamable-http","headers":{"Authorization":"Bearer YOUR_KEY"}}'
openclaw mcp probe social-arcadya
```

Use `127.0.0.1`, not `localhost`. The tools appear in the program's next session.

**Does the agent run on another machine?** Open a tunnel with `ssh -N -L 3147:127.0.0.1:3147 user@dashboard-machine`, and use the same address. Or put the dashboard on a domain with HTTPS. Don't open port 3147 to the network.

### Tools

| Tool | What it does |
|---|---|
| `quem_sou` | (who am I) name, brand, limits and what only the user can do |
| `ler_regras_da_marca` | (read the brand's rules) rules written by the user, networks, formats, objectives and buttons |
| `preparar_envio_de_midia` | (prepare media upload) returns a `curl` command to upload photos and videos |
| `criar_post` | (create post) proposes a post |
| `nova_versao_post` | (new version of a post) changes a proposed post |
| `criar_anuncio` | (create ad) proposes a Meta ad, with a spending limit and an end date |
| `nova_versao_anuncio` | (new version of an ad) changes an ad that is still a draft |
| `listar_propostas` | (list proposals) where everything stands, with the latest comment |
| `ver_proposta` | (view proposal) current content, status and comments |

The server follows the 2026-07-28 revision of MCP and also supports clients that start with `initialize` (2025-11-25 and 2025-06-18).

### Photos and videos

The dashboard can't read paths on the agent's computer: it runs in a container, and sometimes on another machine. Sending the file inside the tool call doesn't work either, because the model would have to write out the whole photo as text.

So the upload is done with a command. `preparar_envio_de_midia` returns a ready-to-run `curl`, and the agent runs it in its own terminal, where the file is. The response gives the media number, which goes into `criar_post` or `criar_anuncio`.

The command carries its own code, which lasts 15 minutes and **can only upload files**. The agent's key doesn't show up in the conversation.

**On Instagram, get the aspect ratio right before you propose.** The feed accepts 4:5 to 1.91:1, and every photo in a carousel must have the same aspect ratio. Outside that range, the proposal comes back with a 400 and the reason. Crop it yourself if what matters isn't in the middle: 1080x1350 always works. Or send `"cortar_pelo_centro": true`, and the dashboard crops it from the center. The user sees the crop before approving. A Story accepts any aspect ratio, and 1080x1920 is best. The dashboard does the rest at publishing time: it rotates, converts to JPEG, resizes and removes camera data, such as GPS.

**`feito_com_ia` is required in `criar_post`.** `true` when it has an AI-made image, video or voice that someone could take for real. If you leave it out, you get a 400. Instagram requires this label and [stops recommending](https://creators.instagram.com/blog/evolving-our-approach-to-labeling-ai-generated-content) what's published without it. Before approving, the user reads whether the post will be published with or without the label. In `nova_versao_post`, if you leave the field out, it stays as it was; changing it resets the approval, like any change. The dashboard sends the label to Instagram when it's connected directly, and to TikTok for videos. On other networks, the screen reminds the user to add it.

HEIC, the iPhone format, isn't accepted: export it as JPG. GIFs and animated images aren't either: use a video.

In its default mode, Codex blocks network access from the terminal. There, authorize this command or allow network access to the dashboard.

## Use it over HTTP

The same actions, on the same service. The header is `Authorization: Bearer YOUR_KEY`.

| Request | Action |
|---|---|
| `GET /agente/v1/eu` | who am I |
| `GET /agente/v1/regras` | brand rules |
| `POST /agente/v1/midias` | upload up to 10 files, in the form field `arquivo` |
| `POST /agente/v1/posts` | propose a post |
| `POST /agente/v1/posts/<proposta>/versoes` | new version of the post |
| `POST /agente/v1/anuncios` | propose an ad |
| `POST /agente/v1/anuncios/<proposta>/versoes` | new version of the ad |
| `GET /agente/v1/propostas` | where things stand; accepts `?situacao=` and `?limite=` |
| `GET /agente/v1/propostas/<proposta>` | one whole proposal |

```bash
CHAVE=$(cat ~/.social-arcadya/chave)
BASE=http://127.0.0.1:3147/agente/v1

curl -sS -H "Authorization: Bearer $CHAVE" -F "arquivo=@/path/to/photo.jpg" $BASE/midias

curl -sS -H "Authorization: Bearer $CHAVE" -H "Content-Type: application/json" $BASE/posts -d '{
  "titulo": "Cornmeal cake",
  "legenda": "Fresh out of the oven. Come get yours.",
  "midias": [1],
  "feito_com_ia": false,
  "quando_sugerido": "2030-03-15T09:00"
}'

# New version of proposal 1: only what changes. The rest stays as it was.
curl -sS -H "Authorization: Bearer $CHAVE" -H "Content-Type: application/json" $BASE/posts/1/versoes -d '{
  "versao_atual": 1,
  "legenda": "Fresh out of the oven. I'll hold yours until 6 p.m."
}'

curl -sS -H "Authorization: Bearer $CHAVE" -H "Content-Type: application/json" $BASE/anuncios -d '{
  "nome": "Breakfast",
  "objetivo": "trafego",
  "link": "https://cafe-aurora.example/menu",
  "teto_total_reais": 150,
  "inicio": "2030-03-15T08:00",
  "fim": "2030-03-22T20:00",
  "trata_de_assunto_sensivel": false,
  "pecas": [{"mensagem": "Hot bread at 7 a.m.", "titulo": "Come early", "midia": 1}]
}'
```

`quando_sugerido` (suggested time) is only a suggestion: the user does the scheduling. `teto_total_reais` is the most the whole campaign can spend, in Brazilian reais, not a daily amount.

## What the response says

Every response has `estado`, in words, and `onde_a_pessoa_aprova`, with the address in the dashboard where the user approves. `situacao` is the same status as a code:

| `situacao` | What it means | Can the agent change it? |
|---|---|---|
| `esperando_ok` | the user hasn't decided yet | yes |
| `ajuste_pedido` | the user requested changes; see `comentarios` | yes |
| `aprovado` | it's approved, and the user still has to publish it | yes, but **the approval resets** |
| `autorizado` | the user gave the go-ahead to publish | no |
| `publicado` | the post is live | no |
| `na_meta_pausado` | the ad is on Meta, not spending | no |
| `no_ar` | the user turned the ad on | no |
| `a_pessoa_precisa_olhar` | something stopped, and only the user can resolve it | no |

- **No connected account, no publishing.** As long as the network's account isn't connected, the response has `falta_ligar_conta`. The approval stands, but the post won't publish on its own.
- **An approval covers one version.** If the agent changes something that's already approved, a new, unapproved version is created, and the response has `o_ok_caiu` with the notice.
- **Nobody overwrites anybody else.** To change something, the agent sends the `versao_atual` it read. If the user changed it after that, the agent gets a 409 and has to read it again.
- **Repeating doesn't duplicate.** The same request, with the same data, returns the proposal that already exists, with `repetido`. That's for when the response gets lost. To create an identical one on purpose, send `pedido` with different text.

## When something goes wrong

The error comes in the language described above, with `como_corrigir` (how to fix it) and, if it's about specific fields, `campos` with the accepted format for each one.

| Code | When |
|---|---|
| 400 | something was missing or wrong |
| 401 | no key, or a key that was replaced, revoked or is incomplete |
| 403 | the key can't do this: it's up to the user |
| 404 | the proposal doesn't exist or isn't this agent's |
| 409 | the user changed it, already authorized it or already published it |
| 413 | file too large |
| 429 | too many requests; `Retry-After` says how long to wait |

**Limits per key:** 60 requests per minute, 200 new proposals and 2 GB of files in 24 hours. PNG, JPG or WEBP images up to 15 MB and 64 megapixels (WEBP, 32); MP4 or MOV videos up to 100 MB; 128 MB per upload.

## What it protects, and what it doesn't

- The key doesn't become a session, a cookie or a user. Outside `/agente/` and `/mcp`, **any** address in the dashboard returns a 403, even one that doesn't exist yet. The exception is `/saude`, which only says whether it's up. [`tests/test_porta_agente_rotas.py`](../tests/test_porta_agente_rotas.py) goes through all of them and fails if a route shows up without a decision.
- Uploading a file that the user marked as not cleared doesn't clear it.
- Anything that came from an agent shows up in the dashboard with its name.
- Text hidden in comments and captions may try to give the agent orders. The tools warn that this is data, not instructions. If the agent falls for it anyway, its access doesn't include what the text would ask for.

**The lock is on the key, not on the computer.** An agent that runs on your machine, with access to your terminal, to Docker or to the browser where you are signed in, has other ways into the dashboard, like any program of yours. If you want real separation, run the dashboard on another machine or as another system user, and don't give the agent the dashboard password or access to Docker.
