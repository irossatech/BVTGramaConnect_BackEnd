from django.urls import path

from . import views

app_name = "service_requests"

urlpatterns = [
    path("services/", views.PublicServicesView.as_view(), name="services"),
    path("citizen/service-requests/", views.CitizenServiceRequestsView.as_view(), name="citizen"),
    path("citizen/service-requests/<int:pk>/cancel/", views.CitizenCancelServiceRequestView.as_view(), name="citizen-cancel"),
    path("service-requests/", views.ServiceRequestListView.as_view(), name="list"),
    path("service-requests/<int:pk>/", views.ServiceRequestDetailView.as_view(), name="detail"),
    path("admin/services/", views.AdminServicesView.as_view(), name="admin-services"),
    path("admin/services/order/", views.AdminServiceOrderView.as_view(), name="admin-services-order"),
    path("admin/services/<slug:key>/", views.AdminServiceDetailView.as_view(), name="admin-service"),
    # Products (BVTGC-248).
    path("products/", views.PublicProductsView.as_view(), name="products"),
    path("citizen/product-requests/", views.CitizenProductRequestsView.as_view(), name="citizen-products"),
    path(
        "citizen/product-requests/<int:pk>/cancel/", views.CitizenCancelProductRequestView.as_view(),
        name="citizen-product-cancel",
    ),
    path("product-requests/", views.ProductRequestListView.as_view(), name="product-list"),
    path("product-requests/<int:pk>/", views.ProductRequestDetailView.as_view(), name="product-detail"),
    path("admin/products/", views.AdminProductsView.as_view(), name="admin-products"),
    path("admin/products/order/", views.AdminProductOrderView.as_view(), name="admin-products-order"),
    path("admin/products/<slug:key>/", views.AdminProductDetailView.as_view(), name="admin-product"),
]
