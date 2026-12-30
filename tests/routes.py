"""Which routes an app has, read in a way that every FastAPI version supports."""

from __future__ import annotations

import warnings

from fastapi import FastAPI


def routes_of(app: FastAPI) -> dict[str, set[str]]:
    """Every path the app answers, with its methods. A path parameter reads ``{path}``.

    ``app.routes`` alone is not enough. Newer FastAPI keeps an included router there as
    one entry without a path, so a test that wants a route does not find it, and a test
    that a route is missing passes without having looked. The schema names them all but
    those that are kept out of it, such as the pages that show the schema. They are found
    in ``app.routes``, or one step further down in the router it was included from.
    """
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # the catch-all routes share one operation id
        schema = app.openapi()
    found = {path: {method.upper() for method in operations}
             for path, operations in schema["paths"].items()}
    inside = [route for entry in app.routes
              for route in getattr(getattr(entry, "original_router", None), "routes", ())]
    for route in [*app.routes, *inside]:
        path = getattr(route, "path_format", None)
        if path:
            found.setdefault(path, set()).update(getattr(route, "methods", None) or ())
    return found
