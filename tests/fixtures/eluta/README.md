# Eluta contract fixtures

These fixtures are sanitized structural captures derived from live Eluta observations on 2026-08-16. They preserve only the fields and selectors Jobili depends on; employer/title/GUID values are synthetic.

- `opensearch_success.xml`: RSS 2.0 + OpenSearch pagination metadata and one representative result.
- `opensearch_empty.xml`: valid zero-result OpenSearch response.
- `ajax_detail.html`: representative Ajax detail DOM returned from a detail URL with `ajax=1`.

Challenge/sandbox responses are represented directly in unit tests because only final URL and challenge metadata are contractual; no CAPTCHA or verification payload is stored.
