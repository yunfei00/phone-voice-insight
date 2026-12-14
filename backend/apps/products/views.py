from rest_framework.permissions import SAFE_METHODS
from rest_framework.viewsets import ModelViewSet

from apps.accounts.models import UserRole
from apps.accounts.permissions import IsAdministrator, RoleBasedAccessPermission, get_user_role

from apps.products.models import Brand, Product
from apps.products.serializers import BrandSerializer, ProductSerializer


class ProductViewSet(ModelViewSet):
    queryset = Product.objects.select_related("brand").prefetch_related("aliases", "variants")
    serializer_class = ProductSerializer
    filterset_fields = ("brand", "series", "is_active", "show_in_dashboard")
    search_fields = ("name", "normalized_name", "model_code", "aliases__alias")
    ordering_fields = ("name", "release_date", "created_at")

    def get_permissions(self):  # type: ignore[no-untyped-def]
        return [RoleBasedAccessPermission()] if self.request.method in SAFE_METHODS else [IsAdministrator()]

    def get_queryset(self):  # type: ignore[no-untyped-def]
        queryset = super().get_queryset()
        if get_user_role(self.request.user) != UserRole.ADMIN:
            queryset = queryset.filter(is_active=True, show_in_dashboard=True)
        return queryset


class BrandViewSet(ModelViewSet):
    queryset = Brand.objects.all()
    serializer_class = BrandSerializer
    permission_classes = (IsAdministrator,)
