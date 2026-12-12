"""wallet/0003 moves a wallet's and a referral's owner from the citizen account to the user (officials' wallet,
2026-12-10). Production holds real wallets, so this runs the real migrations on a database with a citizen's
wallet, entries and a referral made under the old schema, and checks every id, number and link afterwards, and
that the way back works too."""

from __future__ import annotations

import uuid

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

BEFORE = [("wallet", "0002_wallet_permissions"), ("accounts", "0013_citizen_wallet_permissions"), ("citizens", "0006_hash_deleted_emails")]
AFTER = [("wallet", "0003_wallet_holder_is_the_user"), ("accounts", "0016_official_email_key_unique"), ("citizens", "0007_official_email_codes")]


def migrate(targets):
    executor = MigrationExecutor(connection)
    executor.loader.build_graph()
    executor.migrate(targets)
    return executor.loader.project_state(targets).apps


def migrate_to_latest() -> None:
    """Back to every app's newest migration, not to AFTER: later migrations (accounts/0017, 2026-12-12) exist,
    and the tests after this one on MariaDB and PostgreSQL share this database ("Unknown column contact_due_at")."""
    executor = MigrationExecutor(connection)
    executor.loader.build_graph()
    executor.migrate(executor.loader.graph.leaf_nodes())


# serialized_rollback: the end of a transactional test empties the database; without it Django then sends
# post_migrate, the role sync makes the groups again, and the next serialized test (test_concurrency_threads, on
# MariaDB and PostgreSQL) fails restoring its snapshot on top of them ("Duplicate entry 'Super Admin'").
@pytest.mark.django_db(transaction=True, serialized_rollback=True)
def test_existing_wallets_entries_and_referrals_keep_every_value():
    old = migrate(BEFORE)
    User = old.get_model("accounts", "User")
    Account = old.get_model("citizens", "CitizenAccount")
    Wallet = old.get_model("wallet", "Wallet")
    Referral = old.get_model("wallet", "Referral")
    Entry = old.get_model("wallet", "WalletEntry")
    now = timezone.now()

    def citizen(n):
        user = User.objects.create(id=uuid.uuid4(), username=f"citizen.m{n}", name=f"C{n}", password="!")
        account = Account.objects.create(
            user=user, village_id=1, age_confirmed_at=now, consent_version="v1", consent_at=now,
            email=f"m{n}@gmail.com", email_key=f"m{n}@gmail.com", referral_code=f"MIG0000{n}",
        )
        return user, account, Wallet.objects.create(account=account, held_points=50, confirmed_points=30)

    referrer_user, referrer, referrer_wallet = citizen(1)
    friend_user, friend, _ = citizen(2)
    referral = Referral.objects.create(referrer=referrer, referee=friend, confirm_after=now)
    entry = Entry.objects.create(
        wallet=referrer_wallet, points=50, kind="REFERRAL_REWARD", status="HELD", referral=referral, idempotency_key="k1"
    )

    new = migrate(AFTER)
    Wallet = new.get_model("wallet", "Wallet")
    Referral = new.get_model("wallet", "Referral")
    Entry = new.get_model("wallet", "WalletEntry")
    wallet = Wallet.objects.get(holder_id=referrer_user.id)
    assert (wallet.held_points, wallet.confirmed_points) == (50, 30)
    assert Wallet.objects.filter(holder_id=friend_user.id).exists()
    moved = Referral.objects.get(pk=referral.pk)
    assert (moved.referrer_id, moved.referee_id, moved.referrer_is_official, moved.reward_multiplier) == (
        referrer_user.id, friend.pk, False, 1,
    )
    assert Entry.objects.get(pk=entry.pk).wallet_id == referrer_user.id

    back = migrate(BEFORE)  # the way back, while no official holds a wallet
    assert back.get_model("wallet", "Wallet").objects.get(account_id=referrer.pk).held_points == 50
    migrate_to_latest()
