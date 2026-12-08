from __future__ import annotations


def test_all_modules_import():
    import vela  # noqa: F401
    import vela.api.admin  # noqa: F401
    import vela.api.auth  # noqa: F401
    import vela.api.candidate  # noqa: F401
    import vela.api.company  # noqa: F401
    import vela.api.jobs  # noqa: F401
    import vela.api.mcp  # noqa: F401
    import vela.demo  # noqa: F401
    import vela.ingest.runner  # noqa: F401
    import vela.main  # noqa: F401
    import vela.matching.digest  # noqa: F401
    import vela.matching.explain  # noqa: F401
    import vela.matching.shortlist  # noqa: F401
    import vela.workers.digest  # noqa: F401


def test_openapi_paths_exist():
    from vela.main import app

    paths = set(app.openapi()["paths"])
    for expected in [
        "/health",
        "/v1/auth/otp/request",
        "/v1/auth/otp/verify",
        "/v1/me",
        "/v1/me/resume",
        "/v1/me/matches",
        "/v1/me/introductions/{intro_id}/respond",
        "/v1/jobs",
        "/v1/jobs/{job_id}",
        "/v1/orgs/{org_id}/requisitions",
        "/v1/orgs/{org_id}/requisitions/{requisition_id}/shortlist",
        "/v1/orgs/{org_id}/introductions/{intro_id}/hired",
        "/v1/admin/sources",
        "/mcp",
    ]:
        assert expected in paths, expected


def test_mcp_has_no_apply_tool():
    from vela.api.mcp import FORBIDDEN_TOOLS, TOOLS

    names = {tool["name"] for tool in TOOLS}
    assert names.isdisjoint(FORBIDDEN_TOOLS)
    assert "apply" not in names
