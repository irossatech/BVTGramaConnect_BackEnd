# Officials' wallet: what the app and the console need

| | |
|---|---|
| For | Mobile app (Flutter) and web console (Next.js). The public website needs no change (section 6). |
| Backend | Branch `feat/officials-wallet` (pull request into `dev`). Contract: `docs/api-contract.md`, sections 1, 2, 3 and 21, lines marked **live** (official wallet). |
| Requirements | `docs/features/official-wallet/requirements.md` (decisions OW1 to OW11, OQ1 to OQ4) |
| Decided by | The lead, 2026-12-10 |

## 1. What changes, in short

1. **Every official needs an email and a mobile number, and must confirm the email with a 6-digit code.** Both must be unique: no other official and no citizen wallet account may have them. Existing officials who are missing either one, or who have not confirmed the email, are asked for them at their next login, in the app and in the console. Until they finish, every other screen is closed.
2. **Every official gets a wallet and a referral code**, once the email is confirmed. They invite citizens the way citizens do.
3. **An official earns 2 × the referral points.** When a citizen signs up with an official's code, the official gets `2 × referral_reward_points` (today 100) and the citizen gets the normal welcome bonus (today 20). The hold, the active days, the monthly limit and the same-phone rule are the same as for citizens.
4. **Only an admin changes an official's email or mobile later**, in Users → Edit details. There is no self-service change for officials. A new email has to be confirmed again at the official's next request. The wallet, the code and the points stay.
5. **Adding an official requires an email and a mobile number.**

> **Release together.** As soon as the backend is deployed, every existing official gets `403 contact_details_required` until they confirm their details. The app and the console must ship the new screen in the same release, or officials are locked out.

## 2. API changes

All paths are under `/api/v1/`. Every message the server sends comes in Telugu or English, following `Accept-Language`.

### 2.1 `Me` (from `GET /me/`, the app login and the console session login)

Three new fields:

```jsonc
{
  "...": "...",
  "email": "ravi@gmail.com",
  "mobile": "9848012345",
  "email_verified": false,       // the email is confirmed
  "contact_required": true,      // true while the email or the mobile is missing, or the email is not confirmed
  "wallet": null                 // {"referral_code": "K7QX2MPA", "invite_url": "https://www.gramaconnect.com/app/?ref=K7QX2MPA"}
                                 // once the email is confirmed AND wallet_enabled is on; null otherwise
}
```

**Order at login:**
1. If `must_change_password` is true, show the change-password screen first, as today.
2. Then, if `contact_required` is true, show **Add your email and mobile number** (section 3).
3. Otherwise open the app or the console as usual.

### 2.2 The new error: `403 contact_details_required`

While `contact_required` is true, every endpoint answers `403 contact_details_required` except these:
- `GET /me/`
- `POST /me/contact/` and `POST /me/contact/verify/`
- `POST /auth/password/change/`
- the logouts and `POST /auth/refresh/`

Treat it like `password_change_required` (BVTGC-55): from any screen, on any call, go to the **Add your email and mobile number** screen. It can also appear mid-session, after an admin changes the official's email.

### 2.3 `POST /me/contact/`: save the details and send the code

Request:
```json
{"email": "ravi@gmail.com", "mobile": "98480 12345", "android_id": "a1b2c3d4e5f6a7b8"}
```
- The server accepts the mobile with spaces, dashes or `+91`, and keeps 10 digits.
- `android_id` is optional; the app sends `Settings.Secure.ANDROID_ID`, as at citizen sign-up. It is used for the same-phone rule. The console leaves it out.

Answers:

| HTTP | Body / `code` | Show |
|---|---|---|
| 200 | `{"expires_in": 600, "resend_after": 60, "email_hint": "r***@gmail.com"}` | The code-entry step, with the masked address and "check your spam folder" |
| 400 | `validation_error`, `fields.email` or `fields.mobile` | The message under that field |
| 409 | `duplicate`, `fields.email` or `fields.mobile` | The message under that field (another official, or a citizen account, has it) |
| 409 | `invalid_transition` | Already confirmed: go on to the app (only an admin can change them now) |
| 429 | `code_cooldown` with `retry_after_s` | Countdown on **Send again** |
| 429 | `code_limit` | "Too many codes today" message |
| 503 | `email_unavailable` | "Try again in a few minutes" |
| 403 | `password_change_required` | The change-password screen |

**Send again** is the same call with the same body, after `resend_after` seconds.

### 2.4 `POST /me/contact/verify/`: confirm the email

Request: `{"code": "123456"}`

| HTTP | Body / `code` | Show |
|---|---|---|
| 200 | `Me` with `contact_required: false` | Save the new `Me` and open the app or the console |
| 400 | `code_wrong`, `attempts_left` | The message and the tries left |
| 400 | `code_expired` | "Ask for a new code" (also when the email was changed after the code was sent) |

Codes are 6 digits, valid for 10 minutes, with 5 tries, at most 5 a day: the same rules as citizens' codes.

### 2.5 Adding and editing officials (`POST /users/`, `PATCH /users/{id}/`)

- `POST /users/`: **`email` and `mobile` are now required.**
  - Missing or empty: `400 validation_error` with `fields.email` or `fields.mobile`.
  - Taken by another official or by a citizen account: `409 duplicate` with the field. This is new for `email`.
- `PATCH /users/{id}/`: an email or mobile cannot be set to empty (`400 validation_error`). Taken: `409 duplicate`.
- After an admin changes someone's email, that official sees the confirm screen at their next request. Tell the admin in the form, for example: "They will be asked to confirm the new email."

### 2.6 The official's wallet

- `GET /wallet/` now also works with an official's token or console session. It has the **same shape as for citizens**: `confirmed_points`, `held_points`, `next_release_at` and the cursor list of entries. While `wallet_enabled` is off: `404`.
- Referral code and invite link: from `Me.wallet` (`null` while the wallet is off).
- `GET /app-config/` adds **`official_referral_multiplier`** (2). For an official, the reward is `referral_reward_points × official_referral_multiplier`. For example: "100 Grama points for you and 20 for your friend".
- Pushes: `referral_joined`, `points_confirmed` and `points_not_confirmed` (data `{"type": "WALLET", "event", "referral_id"}`) now also reach officials' phones, on the device registered at the official's login. Open the wallet, as for citizens.
- Officials **cannot** use the citizen account endpoints (`/citizen/account/`, its password, email, mobile and delete): they get `403 permission_denied`. Do not show Change email, Change mobile or Delete account in an official's wallet.

### 2.7 Super Admin (console)

**New: `GET /admin/official-wallets/`** (`wallet.view_wallets`, Super Admin only). Query: `q` (name, Telugu name, username, last 4 digits or referral code), `page`, `page_size`. Rows:

```jsonc
{"id": "0b8e…",                 // user id: use it with /admin/wallets/{id}/ and /adjust/
 "name": "Suresh Babu",
 "roles": ["VILLAGE_ADMIN"],
 "mobile_last4": "2345",
 "email_hint": "s***@gmail.com",
 "email_verified": true,
 "referral_code": "K7QX2MPA",    // null until the email is confirmed
 "confirmed_points": 100, "held_points": 200,
 "status": "ACTIVE",
 "allowed_actions": ["adjust"]}  // empty until the official has a wallet
```

**Changed:**
- `GET /admin/wallets/{id}/` and `POST /admin/wallets/{id}/adjust/` also take an official's id.
  - An official without a confirmed email: the history comes back empty with 0 points.
  - Adjusting before the official has a wallet: `409 invalid_transition`.
- `GET /admin/referrals/`:
  - new filter `referrer_type=official|citizen`;
  - `referrer` gets `is_official`;
  - each row gets `reward_multiplier` (1 or 2);
  - `q` also finds officials' referral codes.
- `GET /admin/wallet/entries/`: the `citizen` object of each row gets `is_official`. The key keeps its name.
- CSV exports: referrals add the columns `referrer_official` and `reward_multiplier`; entries add `official` ("yes" or "no").

## 3. Mobile app (Flutter)

1. **Add your email and mobile number** screen, for every official role:
   - Fields: email and mobile, prefilled from `Me.email` and `Me.mobile`, both required.
   - **Send code** → the code-entry step: 6 digits, the masked address, **Send again** after 60 seconds, **Change email** to go back.
   - Shown after the password change, when `Me.contact_required` is true or any call answers `403 contact_details_required`. Only **Log out** leads elsewhere.
   - On success, save the returned `Me` and continue to Home.
2. **Wallet for officials**, in the official's Profile:
   - Reuse the citizen Wallet and Invite friends screens.
   - Data: `GET /wallet/`, and the code and link from `Me.wallet`.
   - Invite text: the official's points (`referral_reward_points × official_referral_multiplier`) and the friend's welcome points.
   - Hide the entry while `Me.wallet` is null (wallet off).
   - No Change email, Change mobile or Delete account for officials.
3. **Pushes:** the `WALLET` pushes open the wallet for an official too.
4. **Add user / Edit details** (officials who manage users): make email and mobile required, and show `409 duplicate` on the email field too.
5. Telugu and English for every new text.

## 4. Web console (Next.js)

1. **The same "Add your email and mobile number" screen** for Super Admins, after the password change, on `Me.contact_required` or any `403 contact_details_required` (the console has no `android_id`).
2. **Users → Add user and Edit details:**
   - email and mobile required;
   - `409 duplicate` on email;
   - a note when the email changes ("They will be asked to confirm the new email").
3. **Citizens & wallet → a new "Officials' wallets" tab:**
   - `GET /admin/official-wallets/`, with search and pages;
   - open a row → the history (`GET /admin/wallets/{id}/`) and **Adjust points** when `allowed_actions` has `adjust`.
4. **Referrals tab:**
   - a filter "Referred by: Anyone / Officials / Citizens" (`referrer_type`);
   - an "Official" mark on the referrer;
   - "× 2" when `reward_multiplier` is 2.
5. **Wallet entries tab:** an "Official" mark when `citizen.is_official` is true.
6. Notification texts: no new templates. The wallet pushes are the existing ones.

## 5. Things that do not change

- Citizens' sign-up, login and wallet. One new case only: a citizen whose email or mobile belongs to an official gets the existing `409 email_in_use` / `mobile_in_use`. The current handling is enough, because the server sends the message.
- Officials' username and password login, and their password rule.
- The officials' `PATCH /me/` (name, Telugu name, language) still cannot change the email or mobile.

## 6. Public website

No change expected. The invite link `/app/?ref=<code>` works with officials' codes, which have the same format: 8 letters and digits. Please check that the website's code display does not reject them.

## 7. How to test (on qa, once the backend is deployed there)

1. Log in as an existing official. The **Add your email and mobile number** screen appears. Every other screen is closed until the details are confirmed.
2. Give an email already used by another official → the error shows under the email. Do the same with a mobile number.
3. Send the code, type a wrong one (tries left shown), then the right one → the app opens, and Profile shows the wallet and the referral code.
4. With a citizen phone, sign up using the official's invite link → the official's wallet shows 100 on hold, the citizen's 20.
5. Super Admin console → Officials' wallets: the official is listed with 100 on hold. Adjust +10 → the official's wallet history shows it.
6. Super Admin edits the official's email → the official's app asks to confirm the new email at once. After confirming, the wallet and the points are unchanged.
7. Add user without an email or mobile → the form refuses it.
8. Do all of this in Telugu and English.
