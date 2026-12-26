# Connect your Instagram

[Português](conectar-instagram.md) · **English**

You create an app **of your own** on Meta, for **your own** account. To use only your own accounts, **you don't need Meta's app review or business verification**.

> **What was tested and what wasn't.** The steps on Meta's site (1 to 4) and for the tunnels (6) came from the official documentation, read on December 23, 2026. Nobody has gone through them yet with a new account. The steps in Social were tested with a simulated Meta. If a screen shows a different name, go with the closest match and let us know in the repository.

## Before you start

- An Instagram **professional** account (Business or Creator) that's **public**.
- A Facebook account, to sign in to Meta's developer site.
- Two-factor authentication turned on.
- Social running, at <http://127.0.0.1:3147>, on a computer that will be on when the post is published.
- An `https` address where Meta can fetch the photo. Step 6 creates one, for free, without opening the dashboard to the internet.

## On Meta's site

The site changes a lot. The names below come from the documentation.

**1. Register as a developer.**
Open <https://developers.facebook.com/> and sign in. If it's your first time, the site asks you to register.

**2. Create the app.**
Open <https://developers.facebook.com/apps/creation/>.
- Give it a name and a contact email. The name can't contain "Instagram," "Facebook," "Insta" or "FB". Click **Next**.
- In the list of use cases, check **Manage messaging & content on Instagram**. Once added, a use case **can't be removed**.
- When asked about a business portfolio, you can choose **I don't want to connect a business portfolio yet**.
- Keep going until **Go to dashboard**.

**3. Choose Instagram login and the permissions.**
- Click **Customize** on the Instagram use case and open **API setup with Instagram Login** (on some screens, **API setup with Instagram business login**).
- Click **Add all required permissions**.
- In **Permissions and features**, make sure **`instagram_business_content_publish`** has been added. That's the one that allows publishing.

Don't see that option? Use the [token that doesn't expire](#token-that-doesnt-expire).

**4. Generate the token.**
- In **Generate access tokens**, click **Add account**, sign in to Instagram and confirm.
- If a tester invitation shows up, accept it on Instagram's website: **Settings > Website permissions > Apps and websites > Tester Invites**.
- Next to your account, click **Generate token** and **copy** it. It starts with `IGA`.

This token is the key to your account. Don't paste it into a conversation, an email or a project file, and don't give it to your agent.

## In Social

**5. Paste the token.**
Open **Networks**. On the Instagram card, open **Connect with a token or Unified Login**.
- Choose the brand.
- Paste it into **Meta token** and leave **Instagram account ID** empty.
- Click **Connect Instagram**.

Your `@username` appears in **Linked accounts**. Connecting publishes nothing.

**6. Connect the media address.**
Meta doesn't receive the photo from your computer: it **fetches** it from a public `https` address. The dashboard stays closed; you only open a port that serves media and nothing else.

That port is already running at `127.0.0.1:3148`. It's a separate program that **can't see the database, the keys or the dashboard**: only a folder with a copy of what's being published right now. The copy goes in when publishing starts and is removed when the post is published, when you withdraw your approval or after one hour at most. Any other address responds "not found." All that's missing is a tunnel to it. Choose one:

<details>
<summary><strong>I don't have a domain: Tailscale Funnel</strong></summary>

1. Create an account and install Tailscale: <https://tailscale.com/download>. On Linux, after installing, run `sudo tailscale up`.
2. Turn on Funnel **on the media port**:

   ```bash
   tailscale funnel --bg 3148
   ```

   On Linux, if you don't have permission, use `sudo`. The first time, it shows a link: open it and authorize.
3. It responds with your address, such as `https://your-computer.your-name.ts.net`. Copy it. With `--bg`, it comes back on its own when the computer restarts.

To check it: `tailscale funnel status`. To turn it off: `tailscale funnel --https=443 off`.

Funnel is available on every plan, is in beta and has a bandwidth limit. The address can take up to 10 minutes to start working.

</details>

<details>
<summary><strong>I have a domain on Cloudflare: Cloudflare Tunnel</strong></summary>

1. In the Cloudflare dashboard, open **Networking > Tunnels** and click **Create a tunnel**. Give it a name and click **Create Tunnel**.
2. Choose your system, copy the installation command and run it on your computer. Wait for it to connect and click **Continue**.
3. Open the tunnel and, in **Routes**, click **Add route > Published application**.
4. Enter a subdomain just for this, such as `media`, and choose your domain. In **Service URL**, enter `http://localhost:3148`.
5. Click **Add route**. Your address is `https://media.yourdomain.com`.

Don't put a login screen (Access) or a bot challenge on this address: Meta can't get past them.

The quick tunnel (`trycloudflare.com`) won't work here: the address changes every time.

</details>

> **Never point the tunnel at port 3147.** That's the dashboard. The media port is **3148**.

Now tell Social the address. In the project folder, create the `.env` file (or edit yours) with this line:

```bash
SOCIAL_MEDIA_PUBLIC_URL=https://the-address-you-copied
```

And apply it:

```bash
docker compose up --detach --wait
```

**7. Test the address.**
- In **Networks**, in the **Media address** block, click **Test media address**. Social puts a one-pixel image there, fetches it over the internet and deletes it.
- Then open the address **on your phone, with Wi-Fi off**. A blank page or "not found" is what you want. If Social's sign-in screen shows up, turn the tunnel off: it's on the wrong port.

**8. Publish the first post.**
Approve a post, open **Publishing** and schedule it. Then look at your profile **in a private window**.
- It's there: you're done.
- Only you can see it: publish the app in the **Publish** menu on Meta's site. The screen says what's missing. Publishing the app isn't the same as asking for review.

The computer has to be on when the post is published, with Social and the tunnel running. If it's more than 2 hours past the scheduled time, Social won't publish on its own: it asks you first.

## The key renews itself

The token from step 4 lasts 60 days. Social asks Meta to renew it after the first day and, from then on, whenever 30 days are left. You don't have to do anything.

If Meta rejects the renewal, a notice appears on the home screen and in **Networks**. Repeat steps 4 and 5. This happens if you change your Instagram password or remove the permission, or if the computer stays off until the key expires.

## Token that doesn't expire

If you have a **business portfolio**: connect the app and the Instagram account to the portfolio, create a **system user**, assign the account to it and generate the token with `instagram_basic` and `instagram_content_publish`. The clicks are in steps 4 and 5 of [Connect your ads](connect-meta-ads.md). It starts with `EAA` and goes in the same field as in step 5. Social doesn't try to renew this token. Depending on how the account is connected, Meta also asks for a Facebook Page and `pages_read_engagement`.

**Unified Login**, which appears on the same screen, only works if the dashboard is on a domain with HTTPS.

## Meta's limits

- There's a maximum number of posts every 24 hours. Meta says 50 on one page and 100 on another, so Social **asks Meta before publishing each post**. When you hit the limit, the post waits and the dashboard tells you.
- JPEG photos up to 8 MB, with an aspect ratio between 4:5 and 1.91:1 in the feed. Social takes care of it:
  - **Crop:** a photo that is too tall or too wide is cropped from the center when you save it in Studio, and the post's screen says so. Check it before you approve. In a carousel, all the photos follow the first one. Stories aren't cropped.
  - **At publishing time:** it becomes a JPEG of up to 1440x2560, right side up and without camera data, such as where it was taken.
  - **Not accepted:** photos over 64 megapixels (WEBP, 32) and HEIC, the iPhone format: export it as JPG. GIFs and animated images aren't either: use a video.
- Carousels: up to 20 items. Reels: 3 seconds to 15 minutes, up to 300 MB. Video Stories: 3 to 60 seconds, up to 100 MB.
- **Video takes time.** After it receives the file, Meta takes up to about 5 minutes to process it. Social waits. If it takes longer than that, the post isn't published and the dashboard asks you what to do.
- **Made with AI and looks real?** Check the box in Studio, and the post is published with the AI label. If you hide it, [Instagram stops recommending your content](https://creators.instagram.com/blog/evolving-our-approach-to-labeling-ai-generated-content). The label doesn't go through Postiz: in that case, Social doesn't let you schedule.
- Stories can't have stickers, links or polls.
- An app that goes unused for 90 days becomes inactive and loses its tokens.

## To keep your account from being blocked

- Use only this official route. No bots that sign in with your password.
- Publish at a human pace and don't repeat the same content in bulk.
- Don't buy or trade likes or followers.

Sources, read on December 23, 2026: [publishing](https://developers.facebook.com/documentation/instagram-platform/content-publishing) · [daily limit](https://developers.facebook.com/documentation/instagram-platform/instagram-graph-api/reference/ig-user/content_publishing_limit) · [access levels](https://developers.facebook.com/documentation/instagram-platform/overview) · [token](https://developers.facebook.com/documentation/instagram-platform/instagram-api-with-instagram-login/get-started) · [renewal](https://developers.facebook.com/documentation/instagram-platform/reference/refresh_access_token) · [Tailscale Funnel](https://tailscale.com/docs/features/tailscale-funnel) · [Funnel command](https://tailscale.com/docs/reference/tailscale-cli/funnel) · [Cloudflare Tunnel](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/get-started/create-remote-tunnel/).
