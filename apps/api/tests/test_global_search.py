from app.main import app
from app.modules.crm.routes import _like_contains


def test_search_route_is_registered() -> None:
    paths = set(app.openapi()["paths"])
    assert "/api/v1/search" in paths
    params = {p["name"] for p in app.openapi()["paths"]["/api/v1/search"]["get"]["parameters"]}
    assert {"q", "limit"} <= params


def test_search_pattern_escapes_wildcards() -> None:
    assert _like_contains("50%_off") == "%50\\%\\_off%"
    assert _like_contains("a\\b") == "%a\\\\b%"
