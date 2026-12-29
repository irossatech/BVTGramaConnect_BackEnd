"""Refile stored audit entries under the new Wallet, Citizens and Services types (console review item 3, 2026-12-29).

Before 0004 every wallet.*, referral.*, citizen.*, distributor.*, service_request.*, service.*, bill.* and product.* entry was
written with type "system", because type_for_action() fell back to it. Only the `type` column changes, nothing the
entry says. One UPDATE per prefix (not per row), through the historical model, so AuditLog.save()'s refusal does not
apply. The map is copied here, not imported, so later changes to apps/audit/models.py cannot change what this did.
Reversing puts these rows back under "system", as they were.
"""

from django.db import migrations

NEW_TYPES = {
    "wallet": "wallet",
    "referral": "wallet",
    "citizen": "citizens",
    "distributor": "citizens",
    "service_request": "services",
    "service": "services",
    "bill": "services",
    "product": "services",
}


def forwards(apps, schema_editor):
    AuditLog = apps.get_model("audit", "AuditLog")
    for prefix, new_type in NEW_TYPES.items():
        AuditLog.objects.filter(type="system", action__startswith=f"{prefix}.").update(type=new_type)


def backwards(apps, schema_editor):
    AuditLog = apps.get_model("audit", "AuditLog")
    AuditLog.objects.filter(type__in=set(NEW_TYPES.values())).update(type="system")


class Migration(migrations.Migration):
    dependencies = [
        ("audit", "0004_audit_types_wallet_citizens_services"),
    ]

    operations = [migrations.RunPython(forwards, backwards)]
