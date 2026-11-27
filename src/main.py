import asyncio
import html
import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse
import httpx
from apify import Actor

US_API_TEMPLATE = "https://api.lever.co/v0/postings/{token}"
EU_API_TEMPLATE = "https://api.eu.lever.co/v0/postings/{token}"


def parse_board_entry(raw_value: str) -> tuple[str, bool]:
    text = raw_value.strip()
    if not text:
        return "", False
    prefer_eu = "eu.lever.co" in text.lower()
    if "://" in text or "lever.co" in text.lower():
        if not text.startswith(("http://", "https://")):
            text = f"https://{text}"
        parsed = urlparse(text)
        parts = [p for p in parsed.path.split("/") if p]
        if not parts:
            return "", prefer_eu
        if parts[0].lower() == "v0" and len(parts) >= 3 and parts[1].lower() == "postings":
            return parts[2].strip().lower(), prefer_eu
        return parts[0].strip().lower(), prefer_eu
    return text.strip("/").lower(), prefer_eu


def clean_html_to_text(raw_html: str) -> str:
    if not raw_html:
        return ""
    unescaped = html.unescape(raw_html)
    without_tags = re.sub(r"<[^>]+>", " ", unescaped)
    cleaned = html.unescape(without_tags)
    return re.sub(r"\s+", " ", cleaned).strip()


def format_timestamp_ms(ts_ms: Any) -> str:
    if not isinstance(ts_ms, (int, float)) or ts_ms <= 0:
        return ""
    try:
        return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OSError, ValueError):
        return ""


def build_description(item: dict[str, Any]) -> str:
    parts: list[str] = []
    intro = str(item.get("descriptionPlain") or "").strip()
    if intro:
        parts.append(intro)

    raw_lists = item.get("lists")
    if isinstance(raw_lists, list):
        for section in raw_lists:
            if not isinstance(section, dict):
                continue
            heading = str(section.get("text") or "").strip()
            body = clean_html_to_text(str(section.get("content") or ""))
            if heading and body:
                parts.append(f"{heading}: {body}")
            elif body:
                parts.append(body)

    closing = str(item.get("additionalPlain") or "").strip()
    if closing:
        parts.append(closing)

    combined = "\n\n".join(parts)
    return re.sub(r"[ \t]+", " ", combined).strip()[:8000]


async def fetch_board_jobs(
    client: httpx.AsyncClient,
    semaphore: asyncio.Semaphore,
    board_token: str,
    prefer_eu: bool,
) -> tuple[str, list[dict[str, Any]]]:
    endpoints = (
        [EU_API_TEMPLATE.format(token=board_token), US_API_TEMPLATE.format(token=board_token)]
        if prefer_eu
        else [US_API_TEMPLATE.format(token=board_token), EU_API_TEMPLATE.format(token=board_token)]
    )
    async with semaphore:
        for url in endpoints:
            try:
                resp = await client.get(url, params={"mode": "json"})
                if resp.status_code == 404:
                    continue
                resp.raise_for_status()
                payload = resp.json()
                if isinstance(payload, list):
                    Actor.log.info(f"Fetched {len(payload)} jobs from Lever board '{board_token}'")
                    return board_token, payload
            except Exception as exc:
                Actor.log.warning(f"Failed to fetch Lever board '{board_token}' from {url}: {exc}")
        Actor.log.warning(f"Lever board not found or empty: '{board_token}'")
        return board_token, []


def transform_job(board_token: str, item: dict[str, Any], include_description: bool) -> dict[str, Any]:
    cats = item.get("categories") if isinstance(item.get("categories"), dict) else {}
    raw_all_locs = cats.get("allLocations")
    all_locations = [str(loc).strip() for loc in raw_all_locs if loc] if isinstance(raw_all_locs, list) else []
    primary_location = str(cats.get("location") or "").strip()
    if not primary_location and all_locations:
        primary_location = all_locations[0]

    salary = item.get("salaryRange") if isinstance(item.get("salaryRange"), dict) else {}
    salary_min = salary.get("min") if isinstance(salary.get("min"), (int, float)) else None
    salary_max = salary.get("max") if isinstance(salary.get("max"), (int, float)) else None

    description_text = build_description(item) if include_description else ""

    return {
        "jobId": str(item.get("id") or ""),
        "companyBoard": board_token,
        "title": str(item.get("text") or "").strip(),
        "location": primary_location,
        "allLocations": all_locations,
        "workplaceType": str(item.get("workplaceType") or ""),
        "department": str(cats.get("department") or "").strip(),
        "team": str(cats.get("team") or "").strip(),
        "commitment": str(cats.get("commitment") or "").strip(),
        "country": str(item.get("country") or "").strip(),
        "salaryMin": salary_min,
        "salaryMax": salary_max,
        "salaryCurrency": str(salary.get("currency") or "").strip(),
        "salaryInterval": str(salary.get("interval") or "").strip(),
        "salaryDescription": str(item.get("salaryDescriptionPlain") or "").strip(),
        "createdAt": format_timestamp_ms(item.get("createdAt")),
        "jobUrl": str(item.get("hostedUrl") or ""),
        "applyUrl": str(item.get("applyUrl") or ""),
        "description": description_text,
    }


async def main() -> None:
    async with Actor:
        actor_input = await Actor.get_input() or {}

        raw_boards = actor_input.get("companyBoards")
        if not isinstance(raw_boards, list) or not raw_boards:
            raw_boards = ["palantir", "zoox", "plaid", "spotify"]

        boards: list[tuple[str, bool]] = []
        seen: set[str] = set()
        for entry in raw_boards:
            token, prefer_eu = parse_board_entry(str(entry))
            if token and token not in seen:
                seen.add(token)
                boards.append((token, prefer_eu))

        if not boards:
            raise ValueError("Please provide at least one valid Lever company slug or URL.")

        keyword = str(actor_input.get("keyword") or "").strip().lower()
        location_query = str(actor_input.get("location") or "").strip().lower()
        dept_query = str(actor_input.get("department") or "").strip().lower()
        workplace_query = str(actor_input.get("workplaceType") or "All").strip().lower()
        commitment_query = str(actor_input.get("commitment") or "").strip().lower()
        include_description = bool(actor_input.get("includeDescription", True))
        max_items = max(1, min(int(actor_input.get("maxItems") or 100), 10000))

        headers = {"User-Agent": "Lever-Jobs-Board-Extractor/1.0"}
        semaphore = asyncio.Semaphore(5)

        async with httpx.AsyncClient(timeout=30.0, follow_redirects=True, headers=headers) as client:
            tasks = [
                fetch_board_jobs(client, semaphore, token, prefer_eu)
                for token, prefer_eu in boards
            ]
            board_results = await asyncio.gather(*tasks)

        records: list[dict[str, Any]] = []
        for board_token, jobs in board_results:
            for item in jobs:
                if not isinstance(item, dict):
                    continue
                record = transform_job(board_token, item, include_description)

                if workplace_query and workplace_query != "all":
                    if record["workplaceType"].strip().lower() != workplace_query:
                        continue

                if commitment_query and commitment_query not in record["commitment"].lower():
                    continue

                if location_query:
                    loc_blob = " ".join([record["location"], " ".join(record["allLocations"]), record["country"]]).lower()
                    if location_query not in loc_blob:
                        continue

                if dept_query:
                    dept_blob = " ".join([record["department"], record["team"]]).lower()
                    if dept_query not in dept_blob:
                        continue

                if keyword:
                    search_blob = " ".join([
                        record["title"],
                        record["department"],
                        record["team"],
                        record["location"],
                        record["description"],
                    ]).lower()
                    if keyword not in search_blob:
                        continue

                records.append(record)

        records.sort(key=lambda r: r.get("createdAt") or "", reverse=True)
        final_records = records[:max_items]

        chunk_size = 200
        for i in range(0, len(final_records), chunk_size):
            await Actor.push_data(final_records[i : i + chunk_size])

        Actor.log.info(
            f"Extraction complete: scanned {len(boards)} Lever boards, matched {len(records)} jobs, exported {len(final_records)} records."
        )
