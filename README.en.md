# Social Arcadya

**Your AI agent drafts the post and the ad. Nothing goes live and no money is spent without your OK.**

> **The dashboard speaks English and Portuguese.** So do the guides, the error messages and what the agent gets back. It opens in your browser's language, and you can switch in the menu. Your captions, titles, rules and comments are never translated. Command, tool and field names stay in Portuguese and are explained where they appear.

It's a dashboard that runs on your computer and sits between the agent and your real accounts. The agent proposes. You look at the picture, read the caption and decide. On Instagram, it publishes at the time you set. On TikTok, it gets the video and the caption ready, and you post them in the app.

[Português](README.md) · **English**

<img src="docs/imagens/en/aprovar.png" width="360" alt="Phone screen with a post waiting for approval: the picture, the caption, a line saying it will be published with the AI label and, below them, the Approve and Request changes buttons">

## Send this link to your agent

```text
https://github.com/jarbas-marco/Social-Arcadya
```

Tell it you want one like this. The instructions are written for agents that run commands on your computer, such as Claude Code, Codex and OpenClaw. They tell the agent to stop only for what's yours: authorizing the installation, the password, the accounts and the approvals.

> **Are you the agent?** Follow [AGENTS.en.md](AGENTS.en.md) from the first line ([plain text](https://raw.githubusercontent.com/jarbas-marco/Social-Arcadya/main/AGENTS.en.md)). Talk to the user in their own language.

## Would you rather install it yourself?

You need git and [Docker](https://docs.docker.com/get-docker/) with Compose.

```bash
git clone https://github.com/jarbas-marco/Social-Arcadya social-arcadya && cd social-arcadya
echo 'SOCIAL_IDIOMA=en' >> .env
docker compose up --build --detach --wait
docker compose logs painel
```

The second line puts the first password message, the first brand and the sample in English, so it has to be there before the first start. The last command shows the username `admin` and the password, generated on the spot. Sign in at <http://127.0.0.1:3147> and change the password by clicking your name in the menu.

To have something to look at without connecting any account:

```bash
docker compose exec painel python -m app.cli demonstracao criar
```

<img src="docs/imagens/en/inicio.png" width="720" alt="Home screen on a computer: the made-up bakery, the posts waiting for approval and the way to the next one">

You get a made-up bakery, with posts waiting for your approval and a draft ad. Approve a post, change one word in it and watch the approval reset. **An approval covers one version.** Change the post and you get a new version, which starts out unapproved.

<img src="docs/imagens/en/ok-caiu.png" width="360" alt="Phone screen saying the approval was reset because the text changed, with the name of the person who had approved it and the changed word highlighted">

## What the agent can and can't do

It signs in with its own key, over MCP or HTTP. Each key works for one brand.

| With the key, it can | If it tries, it gets a 403 |
|---|---|
| read the rules you wrote for the brand | approve |
| upload photos and videos | schedule or publish |
| create posts and draft ads, and redo them when you ask | turn on a campaign or approve spending |
| follow the progress and your comments | touch accounts, users or passwords |

Ads need one more permission: who can approve spending. The campaign reaches Meta paused, with a total spending limit and an end date. Turning it on is a separate decision.

<img src="docs/imagens/en/anuncio.png" width="360" alt="Phone screen with a draft ad: the spending limit, the end date and what's still missing before it can go to Meta">

## What's proven and what's experimental

**This open version hasn't published to a real account yet.** It was tested against simulated networks. It comes from the version I run myself, which has published 23 posts on Instagram and sent dozens of campaigns to Meta. There, I usually give my OK in the conversation, and the agent is the one that records it. The locked-down access that only lets the agent propose is new in this version.

- **Instagram and Meta ads:** in use in the version I run myself, simulated in this one.
- **TikTok, with you doing the posting:** once you approve, the dashboard gets the video and the caption ready, you post them in the app and paste the link. There's no account to connect. The other networks can work this way too.
- **Automatic posting to TikTok and YouTube, Google Ads and TikTok Ads:** experimental. Nothing of mine has gone live through them.

[STATUS.md](STATUS.md), in Portuguese only, has each proof with the command to repeat it, and the list of what still isn't proven.

## What it protects and what it doesn't

- The dashboard only opens on the computer where it's installed. To use it on your phone, you need a domain with HTTPS.
- The keys to your accounts are stored encrypted. The agent's key can't reach any of them.
- The screens don't run JavaScript. A script hidden in a caption can't press the button for you.
- For Instagram to fetch the picture, you point a tunnel at a port that serves only that file, and only while it's being published.

**The lock is on the key, not on the computer.** An agent that can use your terminal, Docker or the browser where you're signed in has other ways in, like any program of yours. Want real separation? Put the dashboard on another machine. The rest is in [SECURITY.en.md](SECURITY.en.md).

## Stop and erase

```bash
docker compose down            # stops, and keeps the data
docker compose down --volumes  # stops, and erases everything
```

To remove only the bakery: `docker compose exec painel python -m app.cli demonstracao apagar`.

## Where to go next

- [Connect your agent](docs/agent.md)
- [Connect Instagram](docs/connect-instagram.md) and [Meta ads](docs/connect-meta-ads.md), with an app of your own and no app review
- [Backup](docs/backup.md)
- [Change the code](CONTRIBUTING.md), in Portuguese only

Version 0.1.0, by Marco André Naves. [AGPL-3.0](LICENSE) license: use it and change it as you like; if you offer it as a service, share your changes too. Third-party credits are in [LICENCAS-DE-TERCEIROS.md](LICENCAS-DE-TERCEIROS.md).
