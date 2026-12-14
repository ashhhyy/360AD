from functools import wraps
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied

INVENTORY = "Inventory Keeper"
PRODUCTION = "Production Operator"


def is_manager(user):
    return user.is_authenticated and user.is_active and user.is_staff


def can_inventory(user):
    return is_manager(user) or (user.is_authenticated and user.is_active and user.groups.filter(name=INVENTORY).exists())


def can_production(user):
    return is_manager(user) or (user.is_authenticated and user.is_active and user.groups.filter(name=PRODUCTION).exists())


def can_operations(user):
    return can_inventory(user) or can_production(user)


def allowed(check):
    def decorator(view):
        @login_required
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            if not check(request.user):
                raise PermissionDenied
            return view(request, *args, **kwargs)
        return wrapped
    return decorator


def navigation(request):
    return {
        "ops_inventory": can_inventory(request.user),
        "ops_production": can_production(request.user),
        "ops_manager": is_manager(request.user),
    }
