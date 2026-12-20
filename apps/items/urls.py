from django.urls import include, path
from rest_framework.routers import DefaultRouter

from .chart_views import ItemTypeView

from .views import ItemVariantViewSet, ItemViewSet, SizeRangesAPIView

item_router = DefaultRouter()
variant_router = DefaultRouter()

item_router.register(r"", ItemViewSet, basename="items")
variant_router.register(r"", ItemVariantViewSet, basename="item-variants")

urlpatterns = [
    path("types/", ItemTypeView.as_view(), name="item-types"),
    path("types/<int:item_type_id>/", ItemTypeView.as_view(), name="item-type"),
    path("", include(item_router.urls)),
    path("variants/", include(variant_router.urls)),
    path(
        "size-ranges",
        SizeRangesAPIView.as_view(),
        name="size-ranges",
    ),
]
