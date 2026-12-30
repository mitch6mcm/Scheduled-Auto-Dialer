# RingAt

A scheduled, hands-free sales dialer.

Leave the dialer page open on your computer. At the time you set, it connects by itself and dials your leads one at a time while you listen to the ringing. There is nothing to answer or press. It hangs up on voicemail, busy signals and no-answers, and moves on by itself.

## What you need
- A paid (not trial) Twilio account with one voice-capable phone number. Trial accounts can only call numbers you have verified.
- A computer with a headset, and Chrome or Edge.
- A GitHub account and a Render account. Any host that runs a Docker container all the time with a permanent disk also works.

## Set it up
1. **Twilio:** buy a number. On the console home page, find your Account SID and Auth Token. Under Voice settings, check that calls to the US are allowed. Register the number for caller ID trust (Trust Hub) so it is less likely to show as spam.
2. **GitHub:** create a **private** repository and upload everything in this folder. Do not upload lead lists or keys.
3. **Render:** choose New, then Blueprint, and pick that repository. Fill in the settings it asks for:

| Setting | What to enter |
|---|---|
| `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN` | From the Twilio console |
| `TWILIO_NUMBER` | The number leads will see |
| `DASHBOARD_PASSWORD` | At least 10 characters |

4. Open the web address Render gives you. Leave the username blank or type anything, and enter your dashboard password.

## Every day you call
1. Before your start time, open the dashboard, go to the **Settings** tab, and click **Connect audio**. Allow the microphone the first time. After that it connects by itself whenever you open the page in that browser, though the browser may ask for one click so it can play sound. Use **Disconnect** if you will be away from the computer. You can move between sections without disconnecting, but closing the tab disconnects.
2. Leave that window open and visible, with the computer plugged in and set not to sleep.
3. Pick your **Microphone** (what they hear) and **Speaker** (what you hear), and use **Play test sound** to check. Your choices are remembered.
4. Be at your desk at the start time. Your microphone is live as soon as a prospect answers. It is only open during a session or a callback, which is when your browser shows its red recording circle on the tab.

If the page is not open and Mobile is off, the server keeps trying for about 5 minutes and then cancels. No leads are called.

The first time you connect, the app creates an API key named "Dialer headset page" in your Twilio account. To use your own instead, set `TWILIO_API_KEY` and `TWILIO_API_SECRET`.

## Campaigns
A campaign says who to call, how many, and when. Make one from a lead list on the **Campaigns** tab, or tick people under **Leads**, Contacts, and add them to one. The number of leads is per session: a daily campaign set to 50 calls up to 50 each day and works through the list, starting with people never called and then whoever was called longest ago. A campaign can also be set to call only people who have not been called before, on any list or campaign. A campaign with no set time is started with **Start now**. Each scheduled campaign has an on/off switch, and the page counts down to the next one that is on. Past results never stop someone from being called again. Each person is called once per session. These are still never called: people who asked not to be, cell phones without consent, and invalid numbers. Calling hours always apply, and leads in Florida, Maryland and Oklahoma get at most 3 calls in 24 hours, which is the limit there.

**Lockdown mode** (a button on each campaign that is on, and a box when you save one) means it cannot be changed, turned off or deleted until its next start, and neither can the list it uses. A one-time campaign is free once it starts. A repeating campaign stays in lockdown mode: it can only be changed while its scheduled session is running (and always for the first 10 minutes after its start time, in case the session could not start), and then it locks again by itself. To end it, click **Turn off lockdown mode** in that time. A session you start by hand does not open the lock. You can always stop a session.

## Dial goals
Under **Settings > Dial goals**, set how many dials you need by certain times, and how much goes to charity if you miss each one. Press **Add** on a row to save it. Your goals are a timeline at the top of **Campaigns**, with the dials left and the money at risk, updated within a few seconds of each dial. Each one gets a check when you reach it. While Dial goals is off, the timeline still shows, but nothing is charged. Dials are the day's total, counted as in Reporting.

Every goal is real money, donated through [Pledge](https://www.pledge.to/products/apis). Before you can turn Dial goals on:

1. Make a Pledge account, add a payment method, and copy your API key from its Impact Hub.
2. Set `PLEDGE_API_KEY` on the server. With a key for Pledge's test system, also set `PLEDGE_SANDBOX` to `yes`, and nothing is charged.
3. In Settings, choose a charity (clicking **Find a charity** shows popular ones) and enter your name and email.

- The server checks each goal, so it counts even if your computer is off. If the server itself was down for more than 10 minutes after a goal was due, a missed goal is not counted.
- While Dial goals are on, goals, days and limits can only be changed, and Dial goals turned off, after the last goal of the day and before midnight. Days without goals are open all day. Changes start the next day. The time zone is locked with them.
- A daily and a monthly limit are optional. A missed goal that would go over either one is not donated.
- A donation is never sent again by itself if Pledge may already have it. Campaigns asks you to check instead.

## Making a campaign
During a session, and for an hour after it, the Campaigns page also shows **Recent calls** beside or under the call, the same list as in Inbox, so you can change the result of an earlier call while you dial.

**New campaign** on the Campaigns page opens a popup with four steps: the campaign, **Dialing mode**, **Dial goals**, and **Mobile**. The last three are the same sections as in Settings, so they apply to every campaign, and changes there are saved right away. The campaign itself is saved at the end.

## Dialing modes
Choose one on the **Settings** tab, under Dispositions, before a session starts. Turning one on turns the other off.

- **Autopilot** dials the next lead by itself after every call, and hangs up on voicemail.
- **Manual** has no voicemail detection. After each call it waits until you mark a result, then dials the next lead. On a phone, use the keypad. The keys are listed on the **Settings** tab.

## Dispositions
On the **Settings** tab, turn results on or off and add up to 12 of your own. Do not call always stays on. Deleting one keeps it on past calls and in Reporting. Your own get the free phone keys in order, so more than nine in total means some are only on the computer.

In Autopilot, calls are marked by themselves as No answer, Busy, Voicemail, Answered (under 1 minute) or Conversation (1 minute or more). A result you pick is kept instead. You can change the disposition of a past call later, in the contact's profile, their History, or Recent calls in the **Inbox**. Reporting also shows how many calls lasted a minute or more, whatever they were marked.

### Music
Under **Settings > Music**, **Connect Spotify** pauses your music when a lead picks up and starts it again when the call ends. It needs Spotify Premium. The owner of RingAt registers it once:

1. Create an app in the [Spotify dashboard](https://developer.spotify.com/dashboard) with **Web API** ticked and the redirect URI `PUBLIC_URL/music/callback`.
2. Set `SPOTIFY_CLIENT_ID` and `SPOTIFY_CLIENT_SECRET` on the server.

**Ringing sound** turns off the ringing you hear on your computer while a lead's phone rings. Only the ringing tone is taken out of the sound (`static/ring.js`), so voices come through from the first word. **Ding when someone answers** plays a ding once the music is off, and then their first word.

Spotify limits new apps to 5 people and non-commercial use, so this is not something to sell without their approval.

### Google Sheet
Under **Reporting > Google Sheet**, **Connect Google Sheets**, then **Make a new sheet**, makes one sheet in your Google Drive and fills in one row per day at the time you choose. **Choose a sheet** uses one you already have instead: RingAt reads its headings, matches them to its numbers, and you can change any match under **Columns**. It only changes matched columns, leaves formulas alone and adds new days under the last date. RingAt can only open the sheet it made or the one you picked. Keep the headings, because RingAt finds its columns by name.

Each row has dials, first and last dial, 1+ minute talks, dials per hour, the rates (unanswered, answer, conversation, not interested, interested), the dials per each of those in the same order, then every disposition. On a day without dials, the rates stay empty. The rate columns are added once, next to RingAt's other numbers, and past days are filled in. A sheet you pick yourself gets them only when you click **Add columns**.

RingAt has to be registered with Google once. This is done by the owner of RingAt, never by the people who use it. Until then the button is greyed out.

1. Create a project called RingAt in [Google Cloud](https://console.cloud.google.com/projectcreate).
2. Search for **Google Sheets API** and click **Enable**. Do the same for **Google Calendar API** and **Google Tasks API**, for the Calendar section, and for **Google Picker API**, which shows your sheets inside RingAt. If its window says the developer key is invalid, create an API key and set it as `GOOGLE_API_KEY`.
3. Open **Google Auth Platform**, enter the app name and your email, and choose **External**.
4. Under **Audience**, click **Publish app**. Otherwise connections stop after 7 days.
5. Under **Clients**, create a **Web application** client with the redirect URI `PUBLIC_URL/google/callback`.
6. Set `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` on the server.

## Opportunities
**Opportunities** holds your pipelines. A pipeline is a row of stages with any names you like, and each contact is a card. Drag a card to another stage, or use its three-dot menu, which also works on a phone. Click a name for the full profile. Make as many pipelines as you want and switch between them at the top. The first one is already there. Click a stage's name to change it, drag it to move the whole stage, and **+ Add stage** at the end of the row for another. The three-dot menu on a stage moves or deletes it, and the one beside the pipeline's name renames or deletes the pipeline. Cards in a deleted stage move to the one before it.

**Upload contacts** puts contacts in a stage: leads already in RingAt, by list, by search or all at once, or a new CSV file, which also goes under Leads. The upload form under Leads has the same choice, and you can tick contacts you already have and add them to a stage. A person is in each pipeline at most once, by phone number. Deleting a pipeline or a card never deletes the contact.

**Automated pipeline changes**, beside the title, moves cards by themselves. Pick a disposition, a pipeline, and the stages to move from and to. It applies whenever a call gets that disposition, in Autopilot, in Manual, or when you change someone's latest call later. It only moves contacts already in that pipeline. If a call's disposition is changed, the last one decides: the card moves from where it was before the call.

## Calendar
**Calendar** has a day and a week view with all 24 hours, and a month view. Click a time or a day to add a task, and click a task to change it, mark it done or delete it. A task without a time shows at the top of its day. Campaigns that are switched on show up to when they start. Times are in your time zone from Settings, and weeks start on Sunday.

**Connect Google Calendar** joins it with Google in both directions. Every calendar that is ticked in Google Calendar shows here, and so do Google Tasks (their day only, because Google does not give other apps the time). New tasks, your earlier RingAt tasks and campaigns that are switched on go to your main Google calendar. Change campaigns in RingAt. Events with guests, or from calendars that are not yours, can only be changed in Google.

## Contacts
Your CSV file can have any columns. Only a phone column is needed; RingAt also uses name, company, state and consent. After you pick a file, RingAt lists its columns with an example of each, and only the ones you tick are uploaded. The magnifying glass beside each value searches Google for it in a new tab. They show on the call screen under **Contact information** and in each profile.

Under **Lead lists**, click a list name to see its contacts, or its **CSV file** to see the file you uploaded. **Open** shows the file itself in a new browser tab.

**Contacts**, on the **Leads** tab, shows everyone you uploaded, how many times each was called, and when. Click a name for their full profile: everything from your file, totals for each result, every call, and any time they called back. **History** shows just the calls. Drag the contact information by its labels to put it in any order. That one order is used for every contact and on the call screen. To delete people, tick them and click **Delete**, or use **Delete this contact** at the bottom of a profile. They leave your campaigns and pipelines. Their past calls still count in Reporting, and do-not-call numbers stay blocked. The file you uploaded is not changed.

Each profile has a notes box for the person and one for every call. During a session, the call screen shows the person's notes and has a box for notes on that call. Notes save by themselves. The downloaded call log includes the call notes. Counts go by phone number, so they survive deleting a list and uploading it again. Calls that never went through are listed but not counted.

## Reporting
The **Reporting** tab shows totals (dials, unanswered, answered, conversations, not interested, interested) and each outcome for a day, week (Monday to Sunday), month or all time, with a dated row for every day, including the time of the first and last dial. Days use the dashboard time zone. Calls that never went through are not counted as dials. Every dial has one outcome, so the outcomes always add up to the total. It also shows dials per hour, and the rate and dials per lead for answers, unanswered dials, interested, not interested and every other disposition. An answer is a person picking up, not voicemail. Dials per hour counts from the first dial of each session to the end of its last call, so breaks between sessions are left out.

## Payments
**Settings**, at the bottom, shows what is left on your Twilio account, what this month cost, your donations through Pledge, and a link to each billing page. Cards are kept by Twilio, Pledge and Render on their own sites. They have no way for RingAt to add one, and RingAt never asks for card details.

## Billing for customers
Customers put one card into RingAt, and it covers their phone numbers, calls and donations. They never open Twilio or Pledge. Off until you turn it on under **Settings > Billing**. Your own RingAt does not change.

1. Make a [Stripe](https://dashboard.stripe.com/register) account and set its secret key as `STRIPE_SECRET_KEY` on the server. A key that starts with `sk_test_` uses pretend cards.
2. Under **Settings > Billing**, turn on **Let customers use RingAt**. Under **Extra charges** you can add a monthly price or a percentage on top of Twilio's prices. Both start at 0, so you cover Stripe's card fees yourself.
3. Enter someone's name and email and send them the link. They choose a password, put in their card on Stripe's page, and get their own RingAt at your address. They sign in at `/login`.

- Each customer has their own copy of RingAt in the same process (`customers.py`), with their own database under `DATA_DIR/customers` and their own Twilio subaccount. Your Twilio account pays for all of them, and your Pledge account sends their donations.
- The card fills a wallet. The monthly price, Twilio usage plus your markup, and donations come out of it. Dialing stops when it is under $1. A card is charged by itself at most 4 times in 24 hours.
- Money from test cards and real cards is kept apart.
- Not included yet: registering a customer's numbers against spam labels, sales tax, and taking money out of a wallet by itself after a refund or dispute in Stripe. Use **Manage > Change wallet** for that.
- Before other people call through your Twilio account, check with Twilio and a lawyer about your duties, and have terms your customers agree to.

## Phone numbers
Under **Settings**, open **Manage phone numbers**.

- **Buy and release** US numbers on your Twilio account.
- **Pools** spread calls evenly: each call uses the number that dialed least in the last 24 hours. With area matching on, a number with the lead's area code is used first, then one from the same state, then any. Pick a default pool, or choose a pool or a single number for each campaign under **Call from**.
- **Callbacks** (the calls you miss are in the **Inbox**) rings RingAt on your computer when someone calls a number back, with their name, notes and past calls, and buttons to answer or decline. That needs the page open with audio connected. During a call or a session it shows in the corner with a quiet beep. Answering then puts the call you are on on hold (they hear silence) and pauses dialing until you hang up. With two calls already going, or without the page, or if you do not answer within 20 seconds, it rings the phone confirmed under **Mobile**. Callers can press 9 to stop getting calls. A session that is due while you are on one of these calls waits until it ends. Turn it on for every number you call from: US rules expect the number you show to be one people can call back.
- **Registrations** sends SHAKEN/STIR, Voice Integrity and CNAM (caller ID name) to Twilio. It shows Twilio's own status for each one (Draft, Pending Review, In Review, Twilio Approved or Twilio Rejected), when it was submitted, and how long reviews usually take. The Voice Integrity form asks for a little at a time, with a check of your answers at the end. It registers every number you own when you submit it, and numbers you buy later get an **Add this number** button. It has everything Twilio asks for: business information, address, EIN or DUNS number, representative and your calls. New or changed business information is reviewed by Twilio first, and RingAt then submits Voice Integrity by itself. RingAt does not keep the EIN. Only two things are on Twilio's site: starting your very first Business Profile, once, and Branded Calling.
- Reminder calls to your own mobile always come from the main number, `TWILIO_NUMBER`.

## Mobile calls
On the dashboard, enter a mobile number under **Mobile** on the **Settings** tab. That phone gets one call, and whoever answers presses 1 to agree. After that, if the computer is not connected when a session starts, the dialer calls the phone instead: press 1 and leads start ringing on the same call.

- Not picked up, or 1 not pressed: calls again 30 seconds later.
- Hung up partway: calls right back, within about 5 seconds.
- It stops when no leads can be called, at 9 PM dashboard time, or when you use Stop on the dashboard. There is no cancel key on the phone.
- Use the On/Off switch at any time. The number is kept.
- If voicemail answers, Twilio charges about a minute each time.

## Test it before calling real leads
1. Put two phones you control into `sample-leads.csv`, and keep `consent` as `yes`.
2. Connect audio, upload the list and press **Start now**. Answer one phone, and let the other go to voicemail.
3. Check that you hear ringing, that voicemail is hung up, and that **Hang up and move on** works.
4. Schedule a session a few minutes ahead and check that it starts by itself.


## Lead list
A CSV file whose first row has headings. Only `phone` is required.

| Column | Notes |
|---|---|
| `phone` | US or Canada numbers in any format |
| `name`, `company` | Shown in the call log |
| `state` | Sets calling hours. Without it, a lead is only called when it is an allowed hour everywhere in the US, which is about 2 to 8 PM Eastern in winter |
| `consent` | `yes` only if this person gave written consent to be autodialed |

## Optional settings
Calling hours, ring time, wait times and the time zone can be changed on the **Settings** tab. What you save there is used instead of the values below. The rest are set on your server.

| Setting | Default | What it does |
|---|---|---|
| `SKIP_CELLS_WITHOUT_CONSENT` | `yes` | Looks up each number's line type (small Twilio fee) and skips cell phones without consent. Get legal advice before turning this off |
| `CONNECT_BY` | `computer` | `phone` calls `MY_PHONE` instead of using your computer audio. In that mode, `*` skips a lead |
| `MY_PHONE` | none | Only for phone mode |
| `PRESS_KEY_TO_START` | `yes` | Only for phone mode. `no` starts as soon as your line answers. Only use it with an auto-answer softphone that has no voicemail, or leads could be connected to your voicemail |
| `CALL_HOUR_START`, `CALL_HOUR_END` | `9`, `20` | Hours in the lead's time zone. Cannot go outside 8 to 21 |
| `RING_SECONDS` | `25` | How long a lead rings. Twilio adds about 5 seconds |
| `WRAP_SECONDS` | `4` | Time to mark a result after a conversation. `0` dials the next lead right away |
| `TIMEZONE` | `America/New_York` | Times shown on the dashboard |
| `PUBLIC_URL` | Set by Render | Your https address, if you host elsewhere |
| `ALERT_EMAIL`, `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD` | none | Emails you when a session is cancelled |

## What it does not do
- It does not check the National Do Not Call Registry. Do that before you upload.
- It does not know state-specific rules such as holiday or Sunday bans, or telemarketer registration.
- Voicemail detection is not perfect. It will sometimes hang up on a person or leave you on a greeting. Use **Hang up and move on** to skip.
- It does not record calls.
- Do not redeploy during a session, and always run exactly one copy.

Run the tests with `pip install pytest` and then `python -m pytest`.
