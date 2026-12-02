"""Fresh, request-local catalog membership for efficient public reads."""

from catalog.services.visibility import public_visibility_scope


def catalog_visibility_middleware(get_response):
    def middleware(request):
        if request.method not in {"GET", "HEAD"}:
            return get_response(request)
        with public_visibility_scope():
            return get_response(request)

    return middleware
