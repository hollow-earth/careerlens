from collections.abc import Callable
from datetime import datetime, timezone
from random import uniform
from re import search
from sqlite3 import Connection
from time import sleep
from typing import Any

from playwright.sync_api import Page
from rich.text import Text

import database
from scrapers.scraper_utilities import (
    CompanyEntry,
    CompanyTrustStatus,
    JobEntry,
    JobFilters,
    JobSource,
    JobStatus,
)

PAGE_DELAY = uniform(3.0, 5.0)
MAX_RETRIES = 3

ProgressCallback = Callable[[Text], None]

def linkedin_scrape_urls(conn: Connection, page: Page, config: dict[str, Any], progress_callback: ProgressCallback) -> None:
    current_retries = 0
    # TODO: put that in scraper_utilities
    keywords = " OR ".join(f'"{item}"' for item in config["search"]["keywords"])
    location = config["linkedin"]["location"]
    time_filter = config["linkedin"]["time_filter"]
    distance = config["linkedin"]["distance"]

    # TODO: maybe rewrite this with urllib instead
    search_url = "https://www.linkedin.com/jobs/search?"
    if keywords:
        search_url += f"keywords={keywords}&"
    if location:
        search_url += f"location={location}&"
    if time_filter:
        search_url += f"f_TPR=r{time_filter}&"
    if distance or distance == 0:
        search_url += f"distance={distance}&"
    if search_url == "https://www.linkedin.com/jobs/search?":
        raise Exception("You need at least one search term for LinkedIn!")

    _ = page.goto(search_url, wait_until="domcontentloaded")

    # Close the annoying pop ups
    dismiss_button = page.get_by_role("button", name="Dismiss")
    if dismiss_button.count() and dismiss_button.is_visible():
        dismiss_button.click()
    reject_button = page.get_by_role("button", name="Reject")
    if reject_button.count() and reject_button.is_visible():
        reject_button.click()
    # page.get_by_role("button", name="Close").click()

    job_cards = page.locator("ul.jobs-search__results-list > li")
    count = job_cards.count()
    i = 0
    while i < count:
        scraped_url = ""
        dismiss_button = page.get_by_role("button", name="Dismiss")
        if dismiss_button.count() and dismiss_button.is_visible():
            dismiss_button.click()
        current_job = job_cards.nth(i)
        current_job.click()

        # Scrape URL first, remove the subdomain and text after jobs/view/{numerical_id}

        try:
            scraped_url = current_job.locator(".base-card__full-link").get_attribute("href")
        except:
            progress_callback(Text(f"Scraping attempt failed"))
            current_retries += 1
            if current_retries >= 3:
                break
            continue
        # TODO: assert has to be reaplced in the future with proper exceptions
        assert scraped_url is not None, (
            "Expected href attribute to be a string, but got None"
        )
        match = search(r"jobs/view/(?:.+\-)?(\d+)/?", scraped_url)
        assert match is not None, (
            f"Regex failed to extract a Job ID from the URL: {scraped_url}"
        )
        job_id = match.group(1).strip()
        scraped_url = f"https://www.linkedin.com/jobs/view/{job_id}"

        # If it already exists in ingest, staging, or jobs, skip adding to ingest
        job = JobEntry(JobSource.LINKEDIN, job_id, scraped_url)
        if not database.job_exists_in_pipeline(conn, job):
            with conn:
                database.write_job_to_ingest(conn, job)
            progress_callback(Text(f"Scraped job with job_id {job_id}"))
        else:
            progress_callback(Text(f"Job with job_id {job_id} already in database!"))

        # Load more jobs if needed, then update the current list of jobs, then grab the next
        show_more_jobs_button = page.locator(".infinite-scroller__show-more-button")
        if show_more_jobs_button.count() and show_more_jobs_button.is_visible() and count - i <= 5:
            if dismiss_button.count() and dismiss_button.is_visible() and count - i <= 5:
                dismiss_button.click()
                sleep(PAGE_DELAY)
            show_more_jobs_button.click()
            sleep(PAGE_DELAY)
        job_cards = page.locator("ul.jobs-search__results-list > li")
        count = job_cards.count()
        i += 1
        sleep(PAGE_DELAY)


def linkedin_extract_url_contents(conn: Connection, page: Page, filters:JobFilters, progress_callback: ProgressCallback) -> None:
    while True:
        job = database.get_next_ingest(conn, JobSource.LINKEDIN)
        if job is None:
            break

        _ = page.goto(job.url, wait_until="domcontentloaded")
        dismiss_button = page.get_by_role("button", name="Dismiss")
        if dismiss_button.count() and dismiss_button.is_visible():
            dismiss_button.click()
        posting = page.locator(".details")

        job.title = posting.locator(".top-card-layout__title").inner_text().strip()
        job.company = posting.locator(".topcard__org-name-link").inner_text().strip()
        job.location = (
            posting.locator(".topcard__flavor-row")
            .locator(".topcard__flavor--bullet")
            .first.inner_text()
            .strip()
        )
        job.description = (
            posting.locator(".show-more-less-html__markup").inner_text().strip()
        )
        job.status = JobStatus.READY
        # TODO: change back to JobStatus.PENDING once dedup is implemented with >1 scraper

        progress_callback(Text(f"Found job {job.title} at {job.company} with job ID {job.job_id}"))
        candidate_company = database.get_company(conn, job.company)
        if candidate_company is not None and candidate_company.trust_status.value == CompanyTrustStatus.BLOCKED.value:
            job.discard_reason = "Match in blacklisted_companies"
            progress_callback(Text("\t Job discarded due to match in blacklisted_companies"))
        elif filters.is_title_blacklisted(job.title):
            job.discard_reason = "Match in blacklisted_terms"
            progress_callback(Text("\t Job discarded due to match in blacklisted_terms"))

        if job.discard_reason:
            job.created_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            job.discarded_at = job.created_at
            job.status = JobStatus.DISCARDED
            with conn:
                database.write_job_to_discarded(conn, job)
                database.delete_from_ingest(conn, job)
            sleep(PAGE_DELAY)

        else:
            try:
                with conn:
                    database.write_job_to_staging(conn, job)
                    database.delete_from_ingest(conn, job)
                    database.write_company_to_companies(conn, CompanyEntry(job.company))
            except:
                raise Exception("Couldn't move row from ingest to staging!")
            sleep(PAGE_DELAY)

def linkedin_scraper(conn: Connection, config: dict[str, object], filters: JobFilters, page: Page, callback: ProgressCallback) -> None:
    callback(Text("Scraping LinkedIn URLs...", style="#f52bfb"))
    linkedin_scrape_urls(conn, page, config, callback)
    callback(Text("Finished scraping LinkedIn URLs.", style="#f52bfb"))

    callback(Text("Extracting LinkedIn job contents...", style="#f52bfb"))
    linkedin_extract_url_contents(conn, page, filters, callback)
    callback(Text("Finished extracting LinkedIn job contents.", style="#f52bfb"))
