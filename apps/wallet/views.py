"""GET /wallet/: the citizen's or the official's balance and history (contract section 21; BVTGC-126; official
wallet, lead's decision of 2026-12-10)."""

from __future__ import annotations

from drf_spectacular.utils import extend_schema, inline_serializer
from rest_framework import serializers
from rest_framework.pagination import CursorPagination
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.permissions import HasPerm
from apps.citizens.services_account import require_wallet

from . import services, stay_bonus
from .models import Referral, WalletEntry
from .serializers import MyReferralSerializer, StayBonusSerializer, WalletEntrySerializer


def check_official_wallet(user) -> None:
    """A citizen's wallet exists from sign-up; an official's opens with the confirmed email and the phone ID (#23).
    Checked here too: an old app build is not stopped by contact_details_required (2026-12-12)."""
    if services.citizen_of(user) is not None:
        return
    from apps.accounts.authentication import contact_details_required
    from apps.accounts.contact import is_distributor, wallet_closed, wallet_open

    # A Distributor's wallet opens with the role (BVTGC-232): it does not wait for the email step.
    if user.contact_required and not is_distributor(user):
        raise contact_details_required()
    if not wallet_open(user):
        raise wallet_closed()


class HistoryPagination(CursorPagination):
    ordering = ("-created_at", "-id")
    page_size = 20


class WalletView(APIView):
    """The cursor list of section 1, with the balance as sibling keys on every page."""

    permission_classes = [HasPerm("wallet.use_wallet")]

    def initial(self, request, *args, **kwargs):
        require_wallet()
        super().initial(request, *args, **kwargs)

    @extend_schema(
        summary="The citizen's or official's wallet: balance, points on hold and the history, newest first",
        responses=inline_serializer(
            "WalletPage",
            {
                "confirmed_points": serializers.IntegerField(),
                "held_points": serializers.IntegerField(),
                "next_release_at": serializers.DateTimeField(allow_null=True),
                "stay_bonus": StayBonusSerializer(allow_null=True),
                "next": serializers.CharField(allow_null=True),
                "previous": serializers.CharField(allow_null=True),
                "results": WalletEntrySerializer(many=True),
            },
        ),
    )
    def get(self, request):
        check_official_wallet(request.user)
        wallet = services.ensure_wallet(request.user)
        paginator = HistoryPagination()
        entries = WalletEntry.objects.filter(wallet=wallet).select_related("referral")  # release_at, no query per row
        page = paginator.paginate_queryset(entries, request, view=self)
        return Response(
            {
                **services.summary(wallet),
                "stay_bonus": stay_bonus.card(request.user),  # BVTGC-217; null for officials and the not invited
                "next": paginator.get_next_link(),
                "previous": paginator.get_previous_link(),
                "results": WalletEntrySerializer(page, many=True).data,
            }
        )


class ReferralsPagination(CursorPagination):
    ordering = ("-pending_at", "-id")
    page_size = 20


class MyReferralsView(APIView):
    """GET /wallet/referrals/ (#20, 2026-12-12): the inviter's own referrals, newest first, with the friend's name
    masked. A citizen's wallet account or an official with an open wallet; only their own rows."""

    permission_classes = [HasPerm("wallet.use_wallet")]

    def initial(self, request, *args, **kwargs):
        require_wallet()
        super().initial(request, *args, **kwargs)

    @extend_schema(
        summary="My referrals: the citizens who signed up with my code, newest first",
        responses=inline_serializer(
            "MyReferralsPage",
            {
                "next": serializers.CharField(allow_null=True),
                "previous": serializers.CharField(allow_null=True),
                "results": MyReferralSerializer(many=True),
            },
        ),
    )
    def get(self, request):
        check_official_wallet(request.user)
        paginator = ReferralsPagination()
        rows = Referral.objects.filter(referrer=request.user).select_related("referee__user")
        page = paginator.paginate_queryset(rows, request, view=self)
        context = {
            "request": request,
            "_progress": services.hold_progress_many(r for r in page if r.status == Referral.Status.PENDING),
            # The inviter's reward entry of each referral: its points, and whether it was paid (a CANCELLED entry,
            # such as same_phone, paid nothing although the referral is CONFIRMED).
            "_entries": {
                entry.referral_id: entry
                for entry in WalletEntry.objects.filter(
                    referral__in=page, kind=WalletEntry.Kind.REFERRAL_REWARD, wallet__holder=request.user,
                ).only("referral_id", "points", "status", "reason_key", "reason")
            },
        }
        return Response(
            {
                "next": paginator.get_next_link(),
                "previous": paginator.get_previous_link(),
                "results": MyReferralSerializer(page, many=True, context=context).data,
            }
        )
