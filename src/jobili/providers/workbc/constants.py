from __future__ import annotations

from typing import Final

BASE_URL: Final = "https://workbc-jb.a55eb5-prod.stratus.cloud.gov.bc.ca"
PUBLIC_BASE_URL: Final = "https://www.workbc.ca"
JOB_SEARCH_URL: Final = f"{BASE_URL}/api/Search/JobSearch"
JOB_DETAIL_URL: Final = f"{BASE_URL}/api/Search/GetJobDetail"
PUBLIC_DETAIL_URL: Final = f"{PUBLIC_BASE_URL}/search-and-prepare-job/find-jobs#/job-details/{{job_id}}"
ITEMS_PER_PAGE: Final = 20
# WorkBC JobSearch ``SortOrder`` values (verified against the live API): 11 is the job board's
# relevance order and 1 is date posted, newest first.
WORKBC_SORT_RELEVANCE: Final = 11
WORKBC_SORT_NEWEST: Final = 1
REQUEST_TIMEOUT_SECONDS: Final = 15.0

DEFAULT_HEADERS: Final[dict[str, str]] = {
    "Accept": "application/json",
    "Content-Type": "application/json",
    "User-Agent": "jobili-workbc-provider/1.0",
}

DEFAULT_FILTERS: Final[dict[str, object]] = {
    "Page": 1,
    "PageSize": ITEMS_PER_PAGE,
    "Keyword": "",
    "SearchInField": "all",
    "StartDate": None,
    "EndDate": None,
    "SearchJobTypeFullTime": False,
    "SearchJobTypePartTime": False,
    "SearchJobTypeLeadingToFullTime": False,
    "SearchJobTypePermanent": False,
    "SearchJobTypeTemporary": False,
    "SearchJobTypeCasual": False,
    "SearchJobTypeSeasonal": False,
    "SearchJobTypeDay": False,
    "SearchJobTypeEarly": False,
    "SearchJobTypeEvening": False,
    "SearchJobTypeFlexible": False,
    "SearchJobTypeMorning": False,
    "SearchJobTypeNight": False,
    "SearchJobTypeOnCall": False,
    "SearchJobTypeOvertime": False,
    "SearchJobTypeShift": False,
    "SearchJobTypeTbd": False,
    "SearchJobTypeWeekend": False,
    "SearchJobTypeOnSite": False,
    "SearchJobTypeHybrid": False,
    "SearchJobTypeTravelling": False,
    "SearchJobTypeVirtual": False,
    "SearchDateSelection": "0",
    "SearchJobEducationLevel": [],
    "SalaryType": 4,
    "SalaryMin": None,
    "SalaryMax": None,
    "SalaryBracket1": False,
    "SalaryBracket2": False,
    "SalaryBracket3": False,
    "SalaryBracket4": False,
    "SalaryBracket5": False,
    "SalaryBracket6": False,
    "SearchSalaryUnknown": False,
    "SearchSalaryConditions": [],
    "SearchLocationDistance": -1,
    "SearchLocations": [],
    "SearchIndustry": [],
    "SortOrder": WORKBC_SORT_RELEVANCE,
    "SearchIsApprentice": False,
    "SearchIsVeterans": False,
    "SearchIsIndigenous": False,
    "SearchIsMatureWorkers": False,
    "SearchIsNewcomers": False,
    "SearchIsPeopleWithDisabilities": False,
    "SearchIsStudents": False,
    "SearchIsVisibleMinority": False,
    "SearchIsYouth": False,
    "SearchIsPostingsInEnglish": True,
    "SearchIsPostingsInEnglishAndFrench": False,
    "SearchNocField": None,
    "NocCode": None,
    "SearchJobSource": "0",
    "SearchExcludePlacementAgencyJobs": False,
    "SearchNjbJobsFirst": False,
}

FILTER_KEYS: Final[frozenset[str]] = frozenset(DEFAULT_FILTERS)
