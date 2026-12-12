# Wallets for officials, and double referral points

| | |
|---|---|
| Status | **Backend built** on `dev` (branch `feat/officials-wallet`); the app and the console follow. Decisions from the lead, 2026-12-10. |
| Date | 2026-12-10 |
| Builds on | The citizen wallet ([citizen-wallet/requirements.md](../citizen-wallet/requirements.md), live in production since the Phase 2 release of 2026-12-06) |
| API | `docs/api-contract.md`, sections 1, 2, 3 and 21 (marked **live** (official wallet)) |
| Applies to | Backend API, mobile app, Super Admin console |

## 1. Summary

Officials (Super Admin, District, Mandal and Village Admins, Panchayat members) get a **wallet** and a **referral code**, like citizens. When a citizen signs up with an official's code, the official earns **twice** the normal referral reward. The new citizen gets the normal welcome bonus.

To give officials a wallet, their **email and mobile number become required**. Each must be unique, and the email is confirmed with a code. Officials who do not have both yet add them at their next login.

This replaces the citizen wallet's decision Q7 ("Should officials have wallets? No, in this version") and the rule that an official who wants a wallet opens a separate citizen account (citizen-wallet requirements, section 2 and FR-5).

## 2. Decisions (lead, 2026-12-10)

| # | Question | Decision |
|---|---|---|
| OW1 | Existing officials without an email or a mobile number | At their next login they must add both, and confirm the email with a code, before they can do anything else. In the app and in the console. |
| OW2 | Unique and confirmed? | Each official's email and mobile number are unique. The email is confirmed with a 6-digit code, as for citizens. |
| OW3 | How an official opens the wallet | In the app, after their normal official login. No second login. |
| OW4 | Officials who already have a citizen account | None exist; nothing to merge. |
| OW5 | Which roles get a wallet | Every official role, the Super Admin included. |
| OW6 | Referral code and invite link | Every official gets their own, exactly like citizens. |
| OW7 | The official's reward | **2 × the console's referral points** (`referral_reward_points`). With today's 50, an official earns 100. If the Super Admin changes the setting, officials follow it: 60 gives 120. **Since 2026-12-12 the 2 is itself a console setting** (`official_referral_multiplier`, 1 to 10, default 2). |
| OW8 | Hold and checks | The same rules as citizens: points are held for the holding period, then confirmed only if the new citizen was active and neither side is blocked. |
| OW9 | Other referral rules | The same as citizens and the same console settings: the monthly limit, and no reward when both sides signed up on the same phone. |
| OW10 | The new citizen's points | The normal welcome bonus (`welcome_bonus_points`, today 20). Only the official's reward is doubled. |
| OW11 | Who sees officials' wallets | The Super Admin only, in the console, like citizens' wallets. |

**What happens at the release:** nobody gets points because of the release itself. Existing citizens' wallets, points and referrals stay exactly as they are. Existing officials start with an empty wallet once they have confirmed their email; they earn only from citizens who sign up with their code after that.

## 3. User journeys

### J1. An official's next login after the release
1. The official logs in with their username and password, as today. A temporary password is changed first, as today.
2. If the email or the mobile number is missing, or the email is not confirmed yet, the app (or the console) shows **Add your email and mobile number**. The details the official already has are filled in.
3. The official taps **Send code**. A 6-digit code goes to the email.
4. The official types the code. The email is confirmed, the wallet and the referral code are created, and the app opens as usual.

Until step 4 is done, every other screen is closed to the official, as with a temporary password.

### J2. Inviting citizens
The official opens **Wallet** in their Profile. It shows the referral code, **Invite**, the balance, the points on hold and the history, as for citizens. The invite text says the official gets 2 × the points.

### J3. A citizen signs up with an official's code
The citizen's sign-up is unchanged. The referral starts on hold: the official's reward (2 × referral points) and the citizen's welcome bonus. After the holding period both are confirmed or not, by the same rules as citizens, and both get a push.

### J4. Super Admin
- Sees officials' wallets next to citizens' in **Citizens & wallet**, can correct an official's points with a reason, and sees in the referrals list whether the referrer is an official.
- When adding an official, the email and the mobile number are required.
- When an admin changes an official's email, the official confirms the new email at their next login.

## 4. Functional requirements

### Officials' contact details
- **OFR-1** Adding an official (console and app) requires the name, username, email and mobile number. Editing cannot remove either.
- **OFR-2** An email belongs to one official only, and so does a mobile number. Gmail addresses that differ only by dots, or by a `+` part, count as the same email (as for citizens).
- **OFR-3** An official whose email or mobile is missing, or whose email is not confirmed, can only add and confirm them, see their own profile, change a temporary password and log out (OW1).
- **OFR-4** The email is confirmed with a 6-digit code: valid 10 minutes, 5 tries, a new code after 60 seconds, at most 5 a day. The same rules as citizens' codes.
- **OFR-5** An admin who changes an official's email makes it unconfirmed; the official confirms it at their next login (OFR-3). Changing the mobile number needs no code, as for citizens until the later stage (citizen-wallet D17).

### Wallet and referrals
- **OFR-6** Once the email is confirmed, the official gets a wallet and a referral code (8 letters and digits). Codes are unique across citizens and officials.
- **OFR-7** A citizen may enter an official's code at sign-up, as a citizen's code. The same refusals apply: no such code, the citizen's own mobile number or email, or a blocked official.
- **OFR-8** The official's reward is `official_referral_multiplier × referral_reward_points` (2 × by default), fixed at the moment the referral starts (OW7). A later change of the setting does not change referrals already on hold.
- **OFR-9** Holding period, active days, monthly limit and the same-phone rule apply as for citizens (OW8, OW9). For the same-phone rule, the app sends the phone's Android ID when the official confirms the email.
- **OFR-10** The new citizen's welcome bonus is unchanged (OW10).
- **OFR-11** Officials are never referred: they do not sign up, so they get no welcome bonus.
- **OFR-12** A blocked official's referrals on hold are not confirmed (reason `blocked`), as for citizens.
- **OFR-13** Pushes about the official's points go to the official's phone, in their language, with the same templates as citizens'.
- **OFR-14** While the wallet is switched off (`wallet_enabled`), the official's wallet is hidden and their code is refused at sign-up, as for citizens. The contact details stay required.

### Super Admin
- **OFR-15** The console lists officials' wallets (name, roles, last 4 digits, masked email, referral code, points), opens an official's history and corrects their points with a reason.
- **OFR-16** The referrals list shows whether the referrer is an official, and can be filtered by it. The wallet entries list and its export show it too.
- **OFR-17** Every action is audited; no full email or mobile number in the audit log, a URL, a log or an export.

### Language
- **OFR-18** Every new screen, message, push and email is in Telugu (default) and English.

## 5. Further questions (all decided on 2026-12-10)

| # | Question | Decision |
|---|---|---|
| OQ1 | May a citizen account use an email or mobile number that an official has? | **Decided 2026-12-10: No.** Citizen sign-up, and changing a citizen's email or mobile, answer `email_in_use` / `mobile_in_use`, so one person cannot hold two wallets and earn twice. |
| OQ2 | May an official change their own email or mobile later? | **Decided 2026-12-10: only through their admin**, who edits the official's details (Users → Edit details). The wallet uses these same details, so it follows the change; the wallet, its code and its points stay. The official confirms a new email at the next login (OFR-5). No self-service change for officials. |
| OQ3 | Super Admins who only use the console have no phone ID | **Decided 2026-12-10: accepted as a small gap for now.** The same-phone rule cannot apply to their referrals until they open the wallet in the app; the hold and the active-days check still apply. |
| OQ4 | Officials have so far received nothing by email (owner's decision of 2026-10-21) | **Decided 2026-12-10:** only the confirmation code is emailed. Login and passwords stay as they are: no password reset by email for officials. |

## 6. Not in this version
- Officials spending points (comes with Bills & Recharges, as for citizens).
- A different multiplier per role. (A console setting for the multiplier was added on 2026-12-12: one value for every official.)
- Confirming officials' mobile numbers by WhatsApp or SMS (with the citizens' later stage).
- Referrals between officials.

## 7. Acceptance criteria
- An official without a confirmed email and a mobile number cannot open any screen except adding them; after confirming, the app opens as before.
- Two officials cannot have the same email or mobile number; an admin cannot add an official without both.
- A citizen who signs up with an official's code shows 20 on hold; the official shows 2 × the referral setting on hold. After the hold both are confirmed or both are not, with the reason.
- Changing `referral_reward_points` changes the official's reward for new referrals only.
- Existing citizens' wallets, points and referrals are unchanged by the release.
- The Super Admin sees officials' wallets and can correct them; District, Mandal and Village Admins and Panchayat members see no one else's wallet.

## 8. Technical design

### 8.1 Data
- **User** (officials) gets `email_key` (the canonical email, unique while set, as `CitizenAccount.email_key`), `email_verified_at`, `referral_code` (unique while set) and `wallet_android_id_hash`. `mobile` is already unique.
- **Wallet** and **Referral.referrer** change their owner from the citizen account to the user. A citizen account's primary key is its user's id, so every stored id stays the same: no rows move. The database column names stay (`account_id`, `referrer_id`).
- **Referral** gets `referrer_is_official` and `reward_multiplier` (1 or 2), kept at the moment it starts, for the console and the history.
- **VerificationCode** gets a third owner, the official (`user`), and the purpose `CONFIRM_EMAIL`.
- Referral codes are unique across both tables: the code generator checks both, and the sign-up looks a code up in both.

### 8.2 Migrations (production has live wallets)
1. Schema: new nullable fields and the code owner; no uniqueness yet.
2. Data: fill `email_key` from each official's email. Where two officials share an email, only the oldest keeps it as its key; the others must give a different email at the next login. Nobody's email is confirmed yet. Reversible.
3. Schema: the unique constraints; the Wallet and Referral owner change.

Schema and data steps are separate migrations (conventions, "Database"). Tested on SQLite, MariaDB and PostgreSQL; a production copy check on qa before the release.

### 8.3 Server rules
- `apps.accounts`: the next-login check (`contact_details_required`, after `password_change_required`), `POST /me/contact/` and `POST /me/contact/verify/`, the required fields on `POST /users/` and `PATCH /users/{id}/`.
- `apps.wallet.services`: the reward is `referral_reward_points × 2` when the referrer is an official; everything else (hold, active days, monthly limit, same phone, decisions, pushes, the daily check) is shared.
- `apps.accounts.role_matrix`: every official group gets `wallet.use_wallet`; `docs/authorization.md` updated.
- `apps.citizens`: a citizen sign-up or change with an official's email or mobile is refused (OQ1).
- Audit: `user.contact_confirmed` (masked email), plus the existing `referral.*` and `wallet.*` actions.

### 8.4 Tests
- Permission matrix: `GET /wallet/` for every official group and the citizen; `GET /admin/official-wallets/` and the other wallet endpoints for every group (only the Super Admin).
- The next-login check on every official endpoint, app and console.
- Uniqueness, the Gmail rule and the duplicate-email migration.
- Rewards: 2 × for an official, 1 × for a citizen, a setting change mid-hold, the monthly limit, the same phone, a blocked official.
- Migrations on a copy with existing wallets: every balance and entry unchanged.

### 8.5 Work for the other teams
- **App:** the **Add your email and mobile number** screen with the code; Wallet and Invite in the official's Profile (reusing the citizen screens, the invite text with 2 ×); required fields in Add user and Edit details.
- **Console:** the same next-login screen for Super Admins; required fields in Add user and Edit details; officials' wallets in Citizens & wallet; the official mark in referrals and wallet entries.
