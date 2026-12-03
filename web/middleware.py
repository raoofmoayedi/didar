"""Fresh, request-local catalog membership for efficient public reads."""

from catalog.services.visibility import public_visibility_scope


def catalog_visibility_middleware(get_response):
    def middleware(request):
        if request.method not in {"GET", "HEAD"}:
            return get_response(request)
        path = request.path_info
        public = path == "/" or path.startswith(
            ("/category/", "/search/", "/product/", "/offer/", "/store/", "/compare/",
             "/api/search/", "/api/products/")
        )
        with public_visibility_scope(use_prepared=public):
            return get_response(request)

    return middleware
