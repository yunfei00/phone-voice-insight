from django.conf import settings
from rest_framework.permissions import SAFE_METHODS, BasePermission
from rest_framework.request import Request

from apps.accounts.models import UserProfile, UserRole


def get_user_role(user: object) -> str:
    if not getattr(user, "is_authenticated", False):
        return ""
    if getattr(user, "is_superuser", False):
        return UserRole.ADMIN
    try:
        return str(user.profile.role)  # type: ignore[attr-defined]
    except UserProfile.DoesNotExist:
        return UserRole.VIEWER


class RoleBasedAccessPermission(BasePermission):
    """所有业务 API 需要登录；非管理员只读访问授权驾驶舱。"""

    def has_permission(self, request: Request, view: object) -> bool:
        if not request.user or not request.user.is_authenticated:
            return False
        if get_user_role(request.user) == UserRole.ADMIN:
            return True
        if request.method not in SAFE_METHODS:
            return False
        # Non-admin accounts may only read the curated dashboard surface. Raw
        # feedback, analysis and collection APIs expose the full internal corpus.
        name = type(view).__name__
        if name == "StructuredAnalysisViewSet":
            return getattr(view, "action", None) == "communication"
        return name in {
            "ProductViewSet",
            "DataSourceViewSet",
            "TaxonomyViewSet",
            "DashboardOverviewView",
            "DashboardMetricEvidenceView",
            "DashboardTrendsView",
            "DashboardCategoriesView",
            "DashboardProductsView",
            "DashboardComparisonView",
            "DashboardIssueListView",
            "DashboardIssueDetailView",
            "DashboardReportListView",
            "DashboardReportDetailView",
            "DashboardOperationsView",
        }


def can_use_assistant(user: object) -> bool:
    return bool(
        getattr(user, "is_authenticated", False)
        and (settings.ASSISTANT_OPEN_TO_ALL or get_user_role(user) == UserRole.ADMIN)
    )


class CanUseAssistant(BasePermission):
    def has_permission(self, request: Request, view: object) -> bool:  # noqa: ARG002
        return can_use_assistant(request.user)


class IsAdministrator(BasePermission):
    def has_permission(self, request: Request, view: object) -> bool:  # noqa: ARG002
        return bool(request.user and request.user.is_authenticated and get_user_role(request.user) == UserRole.ADMIN)


class IsAnalystOrAdministrator(BasePermission):
    def has_permission(self, request: Request, view: object) -> bool:  # noqa: ARG002
        return bool(
            request.user
            and request.user.is_authenticated
            and get_user_role(request.user) in {UserRole.ADMIN, UserRole.ANALYST}
        )
