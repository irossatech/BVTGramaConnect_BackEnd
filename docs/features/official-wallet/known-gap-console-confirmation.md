# Officials' wallet: the console-confirmation gap and how we check it by hand

| | |
|---|---|
| For | The backend team and the Super Admins who review referrals |
| Status | **Closed in code on 2026-12-12** (section 4, backend branch `feat/officials-wallet-decisions`), once the app that sends the phone ID is released. Until then, the manual check in section 3 stays |
| Related | `requirements.md` (OQ3), `frontend-changes.md` |

## 1. The rule this is about

When a citizen signs up with someone's referral code, the person who shared the code earns points (an official
earns 2 × `referral_reward_points`, today 100). The **same-phone rule** refuses that reward when the person who
shared the code and the new citizen are on the same phone, so nobody can invite themselves.

The server compares phone IDs (Android's `android_id`, stored as a hash). It has the new citizen's from sign-up.
It has an official's only if the official confirmed their email and mobile **in the mobile app**, which sends it.

## 2. The gap

A Super Admin can confirm their email and mobile **in the web console**. A browser has no phone ID, so the
server stores none for them, and it never gets one later: once the email is confirmed, the confirm endpoint is
closed. With no phone ID to compare, the same-phone rule is skipped for that Super Admin's referrals.

**Example**

1. Super Admin Ravi logs in to the console and confirms his email and mobile there. He gets a wallet and a
   referral code. The server has no phone ID for him.
2. On his own phone he signs up a citizen account in the app, with another email and another mobile number, and
   uses his own referral code.
3. The server cannot compare phones, so the referral is accepted: Ravi's wallet gets 100 points on hold, the
   citizen account 20.

**What still limits it**

- The citizen account needs a different real email (it is confirmed with a code) and a different mobile number.
- The 100 points stay on hold until the citizen account has been used on enough days.
- The monthly referral limit applies.
- Every referral is listed in the console, marked as an official's, and can be refused while it is on hold.

**Who it affects:**

- Super Admins who confirmed in the console. Other officials use only the app, which sends the phone ID, so
  the rule works for them as for citizens.
- Officials who confirmed on an iPhone: the app sends no phone ID there yet (BVTGC-27 waits for BVTGC-35).

Since the console's and the app's "My wallet" (web 240b164, app build 39), Super Admins see their code and
invite link in both places, so more of them will share it. That makes the review in 3.3 more important.

## 3. Manual check (until the code fix is built)

### 3.1 Prevent it: ask Super Admins to confirm in the app

Tell every Super Admin: when the console or the app asks for your email and mobile number, **do it in the
Grama Connect app, not in the console.** Doing it in the app records the phone.

### 3.2 Find who has no phone recorded

Once the console shows it: **Citizens & wallet → Officials' wallets**, filter **No phone recorded**
(`GET /admin/official-wallets/?phone=missing`, 2026-12-11). It lists every confirmed official the same-phone
rule cannot check, whether they confirmed in the console or on an iPhone.

Until then, console → **Audit log**:

1. Search for the action **"confirmed their email and mobile number"** (`user.contact_confirmed`).
2. Look at the **Via** column. `console` means that official has no phone ID and is not covered by the
   same-phone rule. `app` means they are covered.
3. Keep the list of names with `console`. The CSV export has the same `via` column.

### 3.3 Review their referrals while the points are on hold

Do this at least **once a week**, so it happens before the hold ends.

Console → **Citizens & wallet → Referrals**:

1. Filter **Referred by: Officials**.
2. For each waiting referral from a Super Admin on the list from 3.2, look at the new citizen:
   - Is the name, email or mobile number similar to the Super Admin's own?
   - Did the citizen sign up shortly after the Super Admin confirmed their details?
   - Does the same Super Admin have several new referrals in a short time?
3. If it looks like a self-referral, ask the Super Admin. If it is one, choose **Not confirmed** on that
   referral with a comment, for example "Self-referral: same person". The held points are never released.
4. If the points were already confirmed, use **Adjust points** on the official's wallet (Officials' wallets
   tab) to take them back, with a comment.

### 3.4 Put a Super Admin under the rule after a console confirmation

Another Super Admin edits that Super Admin's email in Users → Edit details. The account then asks to confirm the
details again. The official confirms **in the app**, typing their real email back in, and the app records the
phone. Their wallet, code and points stay. Use this only when the official can do the confirmation right away.

## 4. The code fix (built 2026-12-12, #23)

The wallet and referral code open only once the server has the official's phone ID:

- Confirming in the console still works, and the console keeps working.
- That official's wallet and referral code stay closed until they open the app once. The app then sends the
  phone ID in the background, with no extra screen.
- The app also updates the phone ID when the official logs in on a different phone.

In the API: `Me.wallet` stays `null` and `Me.wallet_needs_app` is true; `GET /wallet/` answers `403 wallet_needs_app`;
a citizen sign-up with that official's code answers `referral_not_open`; the app sends `POST /me/device-id/`
(contract section 3). Officials who were confirmed in the console before this keep their points; their wallet
shows again once they open the app.

After that, sections 3.2 to 3.4 are no longer needed.

**What it does not fix.** These are the normal limits of the same-phone rule, the same as for citizens:

- self-referral from a second phone;
- a phone that was factory-reset;
- iPhones, until we know which ID the app sends there.

The hold, the active days, the monthly limit and the referral review in 3.3 stay the protection there.
