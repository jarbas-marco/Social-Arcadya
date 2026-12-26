# Backup

[Português](copia-de-seguranca.md) · **English**

It's a single file with the database, the settings and every photo and video. You can make one while the dashboard is running.

> **The backup carries the keys to your accounts.** Anyone who opens the file can publish and spend as you. Give it a password and keep it off the computer.

Run the commands in the project folder, in the Linux or macOS terminal. On Windows, use the Linux terminal that Windows installs for you (`wsl --install`).

## Make a backup

```bash
sh ops/copia-criar.sh
```

It asks for a password and saves `social-YYYY-MM-DD-HHMM.copia` in the folder. If you just press Enter, the backup has **no password**. The messages are in English when `.env` has `SOCIAL_IDIOMA=en`.

- **Lose the password, lose the backup.** There's no way to recover it.
- The temporary copies that Instagram fetches aren't included.
- The `.env` file isn't included. If you have one, keep it with the backup.
- It isn't automatic. Make one before you update and whenever you connect a new account.

## Restore

It only works on a copy of Social **that hasn't been used yet**, so it never erases anything. On another computer, download the project, put your `.env` in place and, **before you start the dashboard**, run:

```bash
sh ops/copia-restaurar.sh social-YYYY-MM-DD-HHMM.copia
docker compose up --build --detach --wait
```

It checks every file before putting it in place. If the backup is truncated or altered, or the password is wrong, nothing is restored.

After restoring:

- Sign in again, with the same password as before.
- **A post that was in the publishing queue won't publish on its own.** The backup doesn't know what was published after it was made. Check your profile and decide on each one in **Calendar**.
- **A post that was being published at the moment of the backup** shows as unconfirmed. It may have gone live: check your profile. The dashboard won't publish it again.
- An ad approval that hadn't been used yet has to be given again.
- Review links and agent upload codes stop working. The agent's key still works.
- **Don't leave both computers running with the same account.** The old one would keep publishing what was already approved.

## Without a password

A backup without a password is a regular `.tar`: `tar -tf file` lists what is inside.
