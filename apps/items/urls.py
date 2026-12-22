from django.urls import include, path
from rest_framework.routers import DefaultRouter

from .chart_views import ItemTypeDetailView, ItemTypeView

from .views import ItemCategoryViewSet, ItemVariantViewSet, ItemViewSet, SizeRangesAPIView

item_router = DefaultRouter()
variant_router = DefaultRouter()
category_router = DefaultRouter()

item_router.register(r"", ItemViewSet, basename="items")
variant_router.register(r"", ItemVariantViewSet, basename="item-variants")
category_router.register(r"", ItemCategoryViewSet, basename="item-categories")

urlpatterns = [
    path("types/", ItemTypeView.as_view(), name="item-types"),
    path("types/<int:item_type_id>/", ItemTypeDetailView.as_view(), name="item-type"),
    path("categories/", include(category_router.urls)),
    path("", include(item_router.urls)),
    path("variants/", include(variant_router.urls)),
    path(
        "size-ranges",
        SizeRangesAPIView.as_view(),
        name="size-ranges",
    ),
]
