from __future__ import annotations

import pytest
from fastmcp.client import Client

from jobili.app import create_app
from jobili.tool_descriptors import APP_NAME
from jobili.tools.get_job_detail import get_job_detail
from jobili.tools.search_jobs import search_jobs


def test_distribution_identifier_remains_lowercase() -> None:
    assert APP_NAME == "jobili"


def test_mcp_server_uses_public_display_name() -> None:
    assert create_app().name == "Jobili"


@pytest.mark.asyncio
async def test_mcp_server_instructions_define_cross_tool_workflow() -> None:
    async with Client(create_app()) as client:
        initialize_result = client.initialize_result

    assert initialize_result is not None
    assert initialize_result.instructions == (
        "Use search_jobs to find Canadian jobs, then pass exact opaque jobId values from those results to "
        "get_job_detail. Put role, skill, or employer terms in query and geography in location. Never invent "
        "or derive job IDs; if an ID is invalid or expired, search again for a fresh one. get_job_detail accepts "
        "1-5 IDs and may return successful results alongside per-job failures. Results come from external job "
        "sources; Jobili is read-only."
    )


def test_static_tools_are_top_level_callables() -> None:
    assert callable(search_jobs)
    assert callable(get_job_detail)


@pytest.mark.asyncio
async def test_get_job_detail_uses_snake_case_job_ids_argument() -> None:
    async with Client(create_app()) as client:
        tools = await client.list_tools()

    detail = next(tool for tool in tools if tool.name == "get_job_detail")
    schema = detail.model_dump(mode="json", by_alias=True, exclude_none=True)["inputSchema"]
    properties = schema.get("properties", {})

    assert "job_ids" in properties
    assert "jobIds" not in properties
    assert schema.get("required") == ["job_ids"]


@pytest.mark.asyncio
async def test_tool_descriptors_are_openai_apps_sdk_ready() -> None:
    app = create_app()
    async with Client(app) as client:
        tools = await client.list_tools()

    descriptors = {tool.name: tool.model_dump(mode="json", by_alias=True, exclude_none=True) for tool in tools}

    assert set(descriptors) == {"search_jobs", "get_job_detail"}

    search = descriptors["search_jobs"]
    assert search["title"] == "Search Canadian jobs"
    assert search["description"] == (
        "Search Canadian job listings by role, skill, or employer. Returns ordered results with opaque jobId "
        "values for get_job_detail."
    )
    assert search["outputSchema"]["type"] == "object"
    assert "ctx" not in search["inputSchema"].get("properties", {})
    assert "runtime" not in search["inputSchema"].get("properties", {})
    search_props = search["inputSchema"]["properties"]
    assert search["inputSchema"]["required"] == ["query"]
    assert search_props["query"]["description"] == (
        "Job title, role, skill, or employer keywords. Do not include geography; use location instead. "
        'Wrap an exact phrase in double quotes ("data analyst"). Inline operators are also accepted: '
        '`title:"phrase"` (same as title_only=true) and `sort:post` (same as sort="newest").'
    )
    assert search_props["query"]["examples"] == [
        "research assistant",
        '"data analyst"',
        'title:"research coordinator" sort:post',
    ]
    assert set(search_props) == {"query", "location", "max_results", "sort", "title_only"}
    assert search_props["location"]["description"] == (
        "Optional Canadian geography: city, 'City, Province', province, postal code, or 'Canada'. "
        "This is a search area, not an exact-city filter; nearby municipalities may be returned. "
        "Omit for Canada-wide search."
    )
    assert search_props["location"]["examples"] == [
        "Vancouver",
        "Vancouver, BC",
        "British Columbia",
        "V5K 0A1",
        "Canada",
    ]
    assert search_props["max_results"]["description"] == (
        "Maximum number of results to return (1-100). Use 5-20 for typical searches."
    )
    assert search_props["max_results"]["minimum"] == 1
    assert search_props["max_results"]["maximum"] == 100
    assert search_props["max_results"]["default"] == 20
    assert search["annotations"] == {
        "readOnlyHint": True,
        "destructiveHint": False,
        "openWorldHint": True,
    }
    assert search["_meta"]["securitySchemes"] == [{"type": "noauth"}]
    assert "securitySchemes" not in search
    assert search["_meta"]["openai/toolInvocation/invoking"] == "Searching jobs…"
    assert search["_meta"]["openai/toolInvocation/invoked"] == "Job results ready"
    assert len(search["_meta"]["openai/toolInvocation/invoking"]) <= 64
    assert len(search["_meta"]["openai/toolInvocation/invoked"]) <= 64

    detail = descriptors["get_job_detail"]
    assert detail["title"] == "Get job details"
    assert detail["description"] == (
        "Get full details for one to five jobs using exact jobId values returned by search_jobs. Batch requests "
        "may return successful results alongside per-job failures."
    )
    assert detail["outputSchema"]["type"] == "object"
    detail_props = detail["inputSchema"].get("properties", {})
    assert "ctx" not in detail_props
    assert "runtime" not in detail_props
    assert "job_ids" in detail_props
    assert "jobId" not in detail_props
    assert detail["inputSchema"].get("required") == ["job_ids"]
    assert detail_props["job_ids"]["description"] == (
        "One to five exact opaque jobId values returned by search_jobs. Do not invent or derive IDs."
    )
    assert detail_props["job_ids"]["minItems"] == 1
    assert detail_props["job_ids"]["maxItems"] == 5
    assert detail_props["job_ids"]["items"]["minLength"] == 1
    assert detail["annotations"] == {
        "readOnlyHint": True,
        "destructiveHint": False,
        "openWorldHint": True,
    }
    assert detail["_meta"]["securitySchemes"] == [{"type": "noauth"}]
    assert "securitySchemes" not in detail
    assert detail["_meta"]["openai/toolInvocation/invoking"] == "Loading job details…"
    assert detail["_meta"]["openai/toolInvocation/invoked"] == "Job details ready"
    assert len(detail["_meta"]["openai/toolInvocation/invoking"]) <= 64
    assert len(detail["_meta"]["openai/toolInvocation/invoked"]) <= 64


@pytest.mark.asyncio
async def test_server_does_not_expose_redundant_mcp_prompts() -> None:
    app = create_app()
    async with Client(app) as client:
        prompts = await client.list_prompts()

    assert prompts == []


@pytest.mark.asyncio
async def test_tool_descriptors_do_not_advertise_widget_without_resource() -> None:
    app = create_app()
    async with Client(app) as client:
        tools = await client.list_tools()

    for tool in tools:
        descriptor = tool.model_dump(mode="json", by_alias=True, exclude_none=True)
        meta = descriptor.get("_meta", {})
        assert "openai/outputTemplate" not in meta
        assert "ui" not in meta
        assert "resourceUri" not in meta
