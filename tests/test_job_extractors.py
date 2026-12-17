from __future__ import annotations

from decimal import Decimal

from jobili.extractors.html import extract_description_text, extract_labeled_blocks
from jobili.extractors.job_posting import compensation_to_display, job_posting_facts
from jobili.extractors.structured_data import extract_job_postings
from jobili.job_facts import EmploymentType

JSON_LD_HTML = """
<html><head>
<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "JobPosting",
  "title": "Medical Office Assistant",
  "employmentType": ["FULL_TIME", "PART_TIME"],
  "baseSalary": {
    "@type": "MonetaryAmount",
    "currency": "CAD",
    "value": {
      "@type": "QuantitativeValue",
      "minValue": 22.00,
      "maxValue": 24.00,
      "unitText": "HOUR"
    }
  }
}
</script>
</head><body></body></html>
"""


MICRODATA_HTML = """
<html><body>
<main itemscope itemtype="https://schema.org/JobPosting">
  <h1 itemprop="title">Registered Nurse</h1>
  <span itemprop="employmentType">PART_TIME</span>
  <div itemprop="hiringOrganization" itemscope itemtype="https://schema.org/Organization">
    <span itemprop="name">Example Health</span>
  </div>
</main>
</body></html>
"""


def test_extract_job_postings_uses_standard_structured_formats() -> None:
    json_ld = extract_job_postings(JSON_LD_HTML)
    microdata = extract_job_postings(MICRODATA_HTML)

    assert json_ld[0]["title"] == "Medical Office Assistant"
    assert json_ld[0]["employmentType"] == ["FULL_TIME", "PART_TIME"]
    assert json_ld[0]["baseSalary"]["value"]["minValue"] == 22.0
    assert microdata[0]["title"] == "Registered Nurse"
    assert microdata[0]["employmentType"] == "PART_TIME"

    facts = job_posting_facts(json_ld[0])
    assert facts.employment_types == [EmploymentType.FULL_TIME, EmploymentType.PART_TIME]
    assert facts.compensation is not None
    assert facts.compensation.min_amount == Decimal("22.0")
    assert facts.compensation.max_amount == Decimal("24.0")
    assert facts.compensation.currency == "CAD"
    assert facts.compensation.unit == "HOUR"
    assert compensation_to_display(facts.compensation) == "CAD 22–24 per hour"


def test_description_extraction_preserves_explicit_labeled_blocks() -> None:
    fragment = """
    <div class="ajax-description-content">
      <p><strong>Job Type:</strong> Part Time</p>
      <p><b>Workplace Type:</b> On-site only</p>
      <p>Salary: $22.00 - $24.00 CAD per hour</p>
      <p>Work with a collaborative clinical team.</p>
    </div>
    """

    text = extract_description_text(fragment)
    blocks = extract_labeled_blocks(fragment)

    assert "Job Type" in text
    assert "Work with a collaborative clinical team." in text
    assert [(block.label, block.value) for block in blocks] == [
        ("Job Type", "Part Time"),
        ("Workplace Type", "On-site only"),
        ("Salary", "$22.00 - $24.00 CAD per hour"),
    ]
