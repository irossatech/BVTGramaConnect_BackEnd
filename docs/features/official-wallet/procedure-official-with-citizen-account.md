# Officials' wallet: a person who is both an official and a citizen with a wallet account

| | |
|---|---|
| For | Super Admins (the console) and the backend team |
| Status | Agreed procedure (lead's decision of 2026-12-12, testing-round item 26). No "convert to official" action is built; we build one only if this happens often |
| Related | `requirements.md` (OQ1: one email or mobile number, one wallet), `known-gap-console-confirmation.md` |

## 1. When this happens

A citizen opened a wallet account in the app, and later became an official (or the other way round). One person
may hold one wallet only (OQ1), so the server refuses the overlap:

- The official confirming their email and mobile is told "This email belongs to a citizen's wallet account." or
  "This mobile number belongs to a citizen's wallet account." (`409 duplicate`).
- A citizen signing up with an official's email or mobile gets the help-line message (`belongs_to_official`).

The two accounts are not merged. The person keeps the **official** account, and the citizen account is closed.
Points the citizen account had confirmed are moved to the official's wallet by hand.

## 2. Before starting

1. Make sure it is the same person: the official's admin checks with them, in person or on a call.
2. In the console, **Wallet → Accounts**, search for the citizen account (name, last 4 digits or code).
   Note its **confirmed points**.
3. **Wallet → Referrals**, search the same name or code. If a referral involving this account is still
   **On hold**, wait until it is decided (at most `referral_hold_days`, 7 by default). Deleting the account
   earlier ends that referral as `deleted` on both sides, which also cancels the friend's welcome bonus or the
   inviter's reward.

## 3. Steps (Super Admin, in the console)

1. **Delete the citizen account:** Wallet → Accounts → the account → Delete, with the reason
   "Became an official: moved to the official's wallet". Its name, email and number are removed, its sessions
   end, and the email and number are free again. Its history stays without personal details.
2. **The official confirms their email and mobile** in the app, as usual (6-digit code). Their wallet opens.
3. **Move the points:** Wallet → Officials' wallets → the official → Adjust points, add the confirmed points noted in
   2.2, with the reason "Points moved from their citizen wallet account". The official sees this reason in their
   history. An adjustment is audited (`wallet.adjusted`).
4. Tell the person their citizen login no longer works; they log in with their official username from now on,
   and invite citizens with the official's referral code.

## 4. Notes

- Points on hold in the citizen account are not moved: they were cancelled by the deletion, as for any deleted
  account. Waiting as in 2.3 keeps this to a minimum.
- The citizen account's referral code stops working. Friends who already signed up with it keep their points.
- A deleted account's number and email get no second welcome bonus for a year (`CITIZEN_DELETED_KEEP_DAYS`).
  That does not matter here: officials get no welcome bonus.
- If this comes up often, the lead may ask for a "convert to official" action, which would do steps 1 and 3 in
  one go.
