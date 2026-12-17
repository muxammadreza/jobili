from __future__ import annotations

from mcp.types import ToolAnnotations

APP_NAME = "jobili"
MCP_SERVER_NAME = "Jobili"
APP_VERSION_FALLBACK = "0.2.0"
NOAUTH_SECURITY_SCHEMES = [{"type": "noauth"}]
READ_ONLY_OPEN_WORLD_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=True,
    openWorldHint=True,
    destructiveHint=False,
)
SEARCH_TOOL_META = {
    "securitySchemes": NOAUTH_SECURITY_SCHEMES,
    "openai/toolInvocation/invoking": "Searching jobs…",
    "openai/toolInvocation/invoked": "Job results ready",
}
DETAIL_TOOL_META = {
    "securitySchemes": NOAUTH_SECURITY_SCHEMES,
    "openai/toolInvocation/invoking": "Loading job details…",
    "openai/toolInvocation/invoked": "Job details ready",
}
SERVER_INSTRUCTIONS = (
    "Use search_jobs to find Canadian jobs, then pass exact opaque jobId values from those results to "
    "get_job_detail. Put role, skill, or employer terms in query and geography in location. Never invent "
    "or derive job IDs; if an ID is invalid or expired, search again for a fresh one. get_job_detail accepts "
    "1-5 IDs and may return successful results alongside per-job failures. Use browse_page to read public "
    "HTTP/HTTPS pages through configured egress routes. Results come from external job sources; Jobili is read-only."
)
