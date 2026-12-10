"""Fill each official's email_key, the canonical form of their email (official wallet, OFR-2).

Officials' emails were not unique before. Where several officials share one email (Gmail variants
included), only the earliest created keeps it as its key; the others get no key, so at their next login
they must give an email of their own (OW1). Nobody's email is confirmed by this step. Reversible: the
reverse clears the keys again. Works in batches (.claude/conventions.md, "Database").
"""

from django.db import migrations

GMAIL_DOMAINS = {"gmail.com", "googlemail.com"}


def canonical(email: str) -> str:
    # A frozen copy of accounts.models.canonical_email: migrations never import live code.
    local, _at, domain = (email or "").strip().lower().rpartition("@")
    if domain in GMAIL_DOMAINS:
        local = local.split("+", 1)[0].replace(".", "")
        domain = "gmail.com"
    return f"{local}@{domain}"


def fill(apps, schema_editor):
    User = apps.get_model("accounts", "User")
    taken: set[str] = set()
    batch = []
    rows = User.objects.exclude(email__isnull=True).exclude(email="").order_by("created_at", "pk")
    for user in rows.iterator(chunk_size=1000):
        key = canonical(user.email)
        if key in taken:
            continue
        taken.add(key)
        user.email_key = key
        batch.append(user)
        if len(batch) >= 1000:
            User.objects.bulk_update(batch, ["email_key"])
            batch = []
    if batch:
        User.objects.bulk_update(batch, ["email_key"])


def clear(apps, schema_editor):
    apps.get_model("accounts", "User").objects.update(email_key=None)


class Migration(migrations.Migration):
    dependencies = [("accounts", "0014_official_wallet_fields")]

    operations = [migrations.RunPython(fill, clear)]
