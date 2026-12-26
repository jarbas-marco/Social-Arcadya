# Connect your Meta ads

[Português](conectar-anuncios-meta.md) · **English**

Social **always sends the campaign to Meta paused**. Turning it on, and spending, is a separate decision, and it's yours.

To advertise with **your own** account, **you don't need Meta's app review or business verification**. You do need to create an app of your own and **publish it**. You don't need a tunnel or a public address either: the image and the video go straight from your computer to Meta.

> **What was tested and what wasn't.** The steps on Meta's site (1 to 5) came from the official documentation, read on December 23, 2026. Nobody has gone through them yet with a new account. The steps in Social were tested with a simulated Meta.

## Before you start

- A **Facebook Page** of your own.
- A **business portfolio** on Meta, with the Page and the **ad account** inside it.
- An ad account that is **active** and in **Brazilian reais (BRL)**. Social doesn't accept any other currency.
- Two-factor authentication turned on.

## On Meta's site

**1. Add a payment method.**
In **Billing & payments**, open **Payment settings > Add payment method**. If the account uses a prepaid balance, add funds to it.

**2. Write down the ad account number.**
It's in [Ads Manager](https://adsmanager.facebook.com), in the account settings.

**3. Create and publish the app.**
- Open <https://developers.facebook.com/apps/creation/>, give it a name and an email and click **Next**.
- In the list of use cases, look for the one about **ads** or **Marketing API**.
- Choose your business portfolio. It doesn't have to be verified.
- Click **Go to dashboard** and open **Publish**. The screen lists what's missing, such as a privacy policy, terms, an icon and a category. The policy and the terms have to be on a public page. Fill it in and publish.

Don't ask for App Review. But do publish the app: if it's in development mode, Meta rejects the ad with error 1885183.

**4. Create the system user.**
- In Meta Business Suite **Settings**, open **Users > System users**.
- Add a new system user, give it a name and confirm.
- Assign your Page and your ad account to it, with permission to manage ads.

Not every business has this option. If yours doesn't, see the [alternative](#if-there-is-no-system-user).

**5. Generate the token.**
- On the user you created, click **Generate new token**.
- Choose your app and check `ads_management`, `ads_read`, `pages_show_list` and `pages_read_engagement`.
- If the screen asks how long it should last: one that expires lasts 60 days and you have to replace it yourself; one that doesn't expire is less work, but if it leaks, the exposure lasts longer.
- Generate the token and **copy it right away**.

This token can spend your money. Don't paste it into a conversation, an email or a project file, and don't give it to your agent.

## In Social

**6. Choose who can approve spending.**
Open **Ads** and click **Who can approve spending**. Only the administrator sees this button.
- In **Meta ad accounts**, enter the number from step 2.
- Next to your name, check **Approves spending** and **Manages the account**.
- In **Your password, again**, type your Social password and click **Save**.

Only the people you check can spend, and only on the accounts in that list. The change takes effect immediately and is recorded, with the date and who made it.

**7. Connect read access to the account.**
Open **Traffic** and, among the connectors, find **Connect Meta Ads, TikTok Ads or Plausible (Token / API Key)**.
- In **Platform**, choose **Meta Ads (Graph API)**.
- In **Account ID or domain**, enter the number with `act_` in front.
- Paste the token into **Read token or API Key** and click **Save encrypted connector**.

**8. Save the key that creates ads.**
Go back to **Ads**. At the bottom of the page, in **Central Meta Ads write access**, paste the same token into **System User token with ads_management** and click **Save write credential**.

**9. Test without spending.**
Click **Test connection without spending**. Nothing is created. The account has to show as active and in BRL.

**10. Choose the Page.**
Click **Choose an authorized page on Meta**, select the brand and your Page and click **Link to the product**.

**11. Send your first campaign.**
- Create the draft with a **total** amount, a start and an end. Answer whether the ad is about credit, employment, housing, politics or a social issue.
- Open the draft, click **Approve publishing as paused** and then **Publish on Meta as paused**.
- In Ads Manager, **check it**: the campaign, ad set and ad are paused, with the right amount and end date.
- Only then decide whether to turn it on: **Approve turning it on, with the spending limit** and **Start running on Meta**.

## If there is no system user

You can use a token of your own. In the [Graph API Explorer](https://developers.facebook.com/tools/explorer), choose your app in **Meta App**, **User Token** in **User or Page**, add the permissions from step 5 and click **Generate Access Token**. Then paste it into the [Access Token Debugger](https://developers.facebook.com/tools/debug/accesstoken), click **Debug** and then **Extend Access Token**. It lasts about 60 days, stops working if you change your password, and Social doesn't renew it. Steps 7 and 8 haven't been tested with this kind of token.

## If you get an error

| What appears | What to do |
|---|---|
| "This account hasn't been enabled for use in Social" | The number isn't in **Who can approve spending** (step 6) |
| 1885183, app in development mode | Publish the app (step 3) |
| Too many calls (codes 17, 613, 80004) | Wait at least 5 minutes. A new account has a low limit. **Before you try again, check in Ads Manager what has already been created** |
| "Beneficiary/payer is missing" (3858634, 3858636) | Meta wants the advertiser and payer declaration, which Social **doesn't send yet**. Create the campaign in Ads Manager |
| Uncertain result or timeout | Don't click again. Use **Check status on Meta** |

## Ads Social won't send

Ads about credit and financial services, employment, housing, politics and social issues are special ad categories on Meta: the category must be declared, the audience is restricted and, for politics, Meta requires an authorization. Social doesn't make that declaration. If you answer yes, it won't send the ad and explains why. Don't answer "no" just to get through: Meta may reject the ad and restrict the account.

## To keep your account from being blocked

- Every ad goes through Meta's review, usually within 24 hours. A rejection shows up in **Account Quality**, where you can ask for another review.
- Avoid failed payments and card disputes (chargebacks).
- Don't mix ads from different businesses in the same account.

## What Social doesn't do

It doesn't raise your account's limit, go through review for you or undo spending. If something is live and shouldn't be, **pause it directly in Ads Manager**.

Google Ads and TikTok Ads are experimental and don't use the **Who can approve spending** screen.

Sources, read on December 23, 2026: [authorization](https://developers.facebook.com/documentation/ads-commerce/marketing-api/get-started/authorization) · [system users](https://www.facebook.com/business/help/503306463479099) · [payment method](https://www.facebook.com/business/help/132073386867900) · [limits](https://developers.facebook.com/documentation/ads-commerce/marketing-api/overview/rate-limiting) · [errors](https://developers.facebook.com/documentation/ads-commerce/marketing-api/error-reference) · [special ad categories](https://developers.facebook.com/documentation/ads-commerce/marketing-api/audiences/special-ad-category).
