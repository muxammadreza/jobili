from __future__ import annotations

from typeguard import check_type

import jobili.models as jm
import jobili.providers.eluta.models as eluta_models
import jobili.providers.eluta.parsers as eluta_parsers
import jobili.providers.jobbank.models as jobbank_models
from jobili.providers.jobbank.search import parse_search_page


def test_public_output_contracts_are_runtime_checkable() -> None:
    search = jm.SearchJobsOutput(totalResults=0, results=[])
    detail = jm.JobDetailOutput(jobId="j_test", title="Title", employer="Employer")
    details = jm.JobDetailsOutput(requestedCount=1, totalResults=1, failedCount=0, results=[detail])
    check_type(search, jm.SearchJobsOutput)
    check_type(detail, jm.JobDetailOutput)
    check_type(details, jm.JobDetailsOutput)


def test_jobbank_search_parser_contract() -> None:
    page = parse_search_page("")
    check_type(page, jobbank_models.JobBankSearchPage)


def test_eluta_opensearch_parser_contract() -> None:
    xml = '''<rss version="2.0" xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/"><channel>
    <opensearch:totalResults>1</opensearch:totalResults><opensearch:startIndex>1</opensearch:startIndex>
    <opensearch:itemsPerPage>10</opensearch:itemsPerPage><item><title>Developer</title>
    <link>https://www.eluta.ca/spl/developer-a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6?imo=4</link>
    <guid>a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6</guid></item></channel></rss>'''
    page = eluta_parsers.parse_opensearch(xml)
    check_type(page, eluta_models.ElutaSearchPage)
