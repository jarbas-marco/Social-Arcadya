# Security

[Português](SECURITY.md) · **English**

This dashboard stores keys that can publish and spend in your name. This page covers where they're kept, who can reach them and what this version doesn't solve.

## Found a vulnerability?

Don't open an issue. Use [GitHub's private report](https://github.com/jarbas-marco/Social-Arcadya/security/advisories/new): only the author sees it. Say what happens, how to reproduce it and in which version. Don't send keys, passwords or anyone's data.

The project is maintained by one person and doesn't promise a response time. Only the latest version gets fixes.

## What the dashboard stores, and where

Everything stays on your computer, in Docker's `dados` volume. Nothing is sent to the author.

| What | How it's stored |
|---|---|
| Keys to your accounts on the networks | encrypted with AES-256-GCM, each one tied to its own account |
| The key that unlocks the others | in a file separate from the database, **in the same volume** |
| Your Meta app's secret key (App Secret) and your Postiz key, if you use either one | **unencrypted**, in files only the dashboard reads, in the same volume |
| Each person's password and each agent's key | only a hash, which can't be turned back into the password or the key |
| Posts, photos, comments and the record of who did what | unencrypted |

Encrypting the database protects you if someone copies only the database. Anyone who takes the whole volume takes everything and can open everything. Use your system's disk encryption.

## What's exposed to the internet

Out of the box, nothing. The dashboard (port 3147) and the media port (3148) only answer the computer they run on.

To publish on Instagram, you connect a tunnel to the **media port**. It has its own program, network and folder. It can't reach the database, the keys or the dashboard, and it can't write anywhere. It only serves the copy of what's being published.

- **Anyone with the exact link** can download that photo or video while it's being published: 20 minutes by default, one hour at most. The link is randomly generated and goes only to Meta.
- **Anyone without the link** gets a 404 at any address.
- **Did you withdraw your approval in the dashboard?** The file is gone before the dashboard responds. A download that has already started will finish.

**Never point the tunnel at 3147.** That puts the sign-in screen on the internet.

**Docker Desktop, on Mac and Windows.** There, a container can reach services on the computer itself. Someone who broke into the media port would get to the dashboard's sign-in screen, still without the password. This comes from how Docker Desktop works and wasn't tested here. On Linux, testing showed that the port can't reach it.

## What the agent's key can reach

It works for one agent and one brand, and only sees what that agent proposed. It can read the brand's rules, upload photos and videos, create and redo proposals and read comments.

With that key, the rest of the dashboard answers 403, for any method and address, and new routes are denied from the start. The exceptions don't give anything away: reading `/saude` tells anyone whether the dashboard is up; a malformed media link, or an address that doesn't exist inside the agent's own access, gets a 404; and a request that's too large is rejected first, with a 413. You can revoke the key on the **Agents** screen.

### The limit: the lock is on the key, not on the computer

An agent that runs on your machine with access to the terminal, to Docker or to the browser where you're signed in doesn't need the key. **Anyone who has Docker can change the administrator's password and sign in as you.** No local dashboard can prevent that. Social does tell you: a password changed from the command line triggers a notice to the administrator, on the home screen, until someone responds to it.

If you want real separation, put the dashboard on another machine, or under another system user without access to Docker, and don't give the agent your password.

And read before you approve. Your approval guarantees that exactly that version is what gets published. It doesn't guarantee that the text is right.

## Too many wrong passwords

Five wrong attempts lock sign-in for 15 minutes. But that only applies when the dashboard knows who each attempt comes from. Without a declared proxy, visitors come from the computer itself, from Docker or from your home network, and an address like that can belong to several people. In that case, the lock only kicks in after 50 wrong attempts, inside or outside Docker.

**What's left:** anyone who can reach the dashboard and gets the password wrong 50 times can lock even you out for 15 minutes, if you're in a browser that has never signed in. A browser where you've already signed in keeps working. To unlock it right away:

```bash
docker compose exec painel python -m app.cli liberar-entrada
```

## With a domain

The dashboard requires HTTPS, except at `/saude`, which only says whether it's up. And it only trusts the proxy you declare in `SOCIAL_PROXIES_CONFIAVEIS`, in `.env`. Declare the narrowest address you can: anyone inside it can pass for anyone else. This was tested with nginx, in a lab. It wasn't tested with Cloudflare in front.

## The backup carries the keys

Anyone who opens the [backup](docs/backup.md) can publish and spend as you. Give it a password and keep it off the computer. If the backup leaked, changing the dashboard password isn't enough: generate new keys on Meta and cancel the old ones.

## Known vulnerability in a dependency

Pillow 13.0.0, which reads the images, has [CVE-2026-137940](https://github.com/advisories/GHSA-rr9w-vmjp-9cg9), with no fixed version as of December 24, 2026. It's in ImageMath, a part this code doesn't use.

Every week, the repository checks the Python libraries and flags new vulnerabilities. What comes from Debian in the image, such as ffmpeg, isn't covered by that check: rebuild the image from time to time, with `docker compose build --pull --no-cache`.

## What nobody has checked

There has been no outside audit. Another AI model read the code twice, and that doesn't replace one. The proofs and what's still missing are in [STATUS.md](STATUS.md), in Portuguese only.
