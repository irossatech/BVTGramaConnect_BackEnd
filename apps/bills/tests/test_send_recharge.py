"""BVTGC-260: bills.send_recharge, who may send a bill payment or recharge, each in their own area: the Distributor
and District, Mandal and Village Admins. Not Panchayat members or the Super Admin (who manages the list of bills).
Admins never get bills.make_recharge, the Distributor's mark: they stay out of the village's citizens, product
requests and referral points. Recharges themselves wait for the owner, so the rule is checked through authz and /me.
Expected answers come from the ticket's rules and the map (conftest.inside), not from the code."""

from __future__ import annotations

import pytest

from apps.accounts import authz
from apps.accounts.contact import is_distributor
from apps.citizens.distributors import distributor_of
from apps.geography.areas import AreaRef
from apps.geography.models import AreaLevel
from conftest import OFFICIALS, inside, make_official

pytestmark = pytest.mark.django_db

PERM = "bills.send_recharge"
SENDERS = {"DISTRICT_ADMIN", "MANDAL_ADMIN", "VILLAGE_ADMIN"}
VILLAGES = ["kolakaluru", "nandivelugu", "kaza", "nidamanuru"]


@pytest.mark.parametrize("name", list(OFFICIALS))
@pytest.mark.parametrize("village", VILLAGES)
def test_admins_send_recharges_only_inside_their_own_area(world, name, village):
    role, home = OFFICIALS[name]
    expected = str(role) in SENDERS and inside(village, home)
    area = AreaRef(AreaLevel.VILLAGE, world.ref(village).id)
    assert authz.can(world.users[name], PERM, area) is expected


def test_the_distributor_sends_them_in_their_own_village_only(world):
    distributor = make_official(world, "dist_kolakaluru", "DISTRIBUTOR", "kolakaluru", "9000011111")
    for village in VILLAGES:
        area = AreaRef(AreaLevel.VILLAGE, world.ref(village).id)
        assert authz.can(distributor, PERM, area) is (village == "kolakaluru")


@pytest.mark.parametrize("name, holds", [
    ("va_kolakaluru", True), ("ma_tenali", True), ("da_guntur", True), ("pm_kolakaluru", False), ("super", False),
])
def test_me_lists_it_so_the_app_shows_the_home_row(api, world, name, holds):
    body = api(world.users[name]).get("/api/v1/me/").json()
    assert (PERM in body["permissions"]) is holds
    assert "bills.make_recharge" not in body["permissions"]


def test_an_admin_with_it_is_still_not_the_village_s_distributor(api, world):
    admin = world.users["va_kolakaluru"]
    village = world.ref("kolakaluru").id
    assert not is_distributor(admin)
    assert distributor_of(village) is None
    assert api(admin).get("/api/v1/product-requests/").status_code == 403


def test_an_admin_with_it_still_earns_no_referral_points(world, settings):
    from apps.wallet import services
    from apps.wallet.models import Referral, Wallet
    from apps.wallet.tests.test_referrals import make_citizen

    settings.WALLET_ENABLED = True
    admin = world.users["va_kolakaluru"]
    admin.referral_code = "VAREF001"
    admin.save(update_fields=["referral_code"])
    Wallet.objects.create(holder=admin)
    services.start_referral(make_citizen(world, 1, phone="a"), admin)
    referral = Referral.objects.get()
    assert referral.reward_multiplier == 0
    assert Wallet.objects.get(holder=admin).confirmed_points == 0
