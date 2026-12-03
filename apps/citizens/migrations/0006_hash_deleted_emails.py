"""Deleted wallet accounts keep a keyed hash of their email, never the address (BVTGC-144, G1).

Before this, a deleted account kept its email's canonical form in `deleted_email_key` for
CITIZEN_DELETED_KEEP_DAYS, to stop a repeat welcome bonus. This turns every such address still stored
into the same keyed hash `apps.citizens.services.hash_deleted_email` makes, so the check keeps working.
A hash never contains "@", so rows already hashed are left alone and a second run changes nothing.

Irreversible: a hash cannot be turned back into the address. The reverse step does nothing.
The hash is written out here, not imported, so later code changes cannot change what this migration does.
"""

import hashlib
import hmac

from django.conf import settings
from django.db import migrations

BATCH = 500


def _hash(email_key: str) -> str:
    key = (settings.PHONE_HASH_KEY or settings.SECRET_KEY).encode()
    return hmac.new(key, b"citizen-deleted-email:" + email_key.encode(), hashlib.sha256).hexdigest()


def hash_deleted_emails(apps, schema_editor):
    CitizenAccount = apps.get_model("citizens", "CitizenAccount")
    rows = CitizenAccount.objects.filter(deleted_email_key__contains="@").only("pk", "deleted_email_key")
    batch = []
    for account in rows.iterator(chunk_size=BATCH):
        account.deleted_email_key = _hash(account.deleted_email_key)
        batch.append(account)
        if len(batch) >= BATCH:
            CitizenAccount.objects.bulk_update(batch, ["deleted_email_key"])
            batch = []
    if batch:
        CitizenAccount.objects.bulk_update(batch, ["deleted_email_key"])


class Migration(migrations.Migration):

    dependencies = [
        ("citizens", "0005_citizen_accounts"),
    ]

    operations = [
        migrations.RunPython(hash_deleted_emails, migrations.RunPython.noop),
    ]
