"""Console API: dashboard and reports (section 8), Telugu name suggestions (section 19). Under /api/v1/."""

from django.urls import path

from . import api

app_name = "web_admin_api"

urlpatterns = [
    path("admin/dashboard/", api.DashboardView.as_view(), name="dashboard"),
    path("admin/reports/summary/", api.ReportView.as_view(report="summary"), name="report-summary"),
    path("admin/reports/posts-by-area/", api.ReportView.as_view(report="posts-by-area"), name="report-posts-by-area"),
    path("admin/reports/review-time/", api.ReportView.as_view(report="review-time"), name="report-review-time"),
    path("admin/reports/admin-activity/", api.ReportView.as_view(report="admin-activity"), name="report-admin-activity"),
    # Wallet, referrals and banners (2026-12-17): web_admin/growth_reports.py.
    path("admin/reports/wallet/", api.ReportView.as_view(report="wallet"), name="report-wallet"),
    path("admin/reports/referrals-by-area/", api.ReportView.as_view(report="referrals-by-area"), name="report-referrals-by-area"),
    path("admin/reports/top-referrers/", api.ReportView.as_view(report="top-referrers"), name="report-top-referrers"),
    path("admin/reports/banners/", api.ReportView.as_view(report="banners"), name="report-banners"),
    path("admin/reports/<slug:report>/export/", api.ReportExportView.as_view(), name="report-export"),
    path("admin/transliterate/", api.TransliterateView.as_view(), name="transliterate"),
]
