import argparse
from concurrent.futures import ThreadPoolExecutor
import ipaddress
import json
import math
import os
import re
import sys
import threading
import time
from pathlib import Path

import requests

from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode


API_BASE = "https://api.globalping.io/v1"
USER_AGENT = "Globalping-CLI-Test/1.0"


# ============================================================
# Argument Parser
# ============================================================

def compile_regex(pattern, flags=0):
    try:
        return re.compile(pattern, flags)
    except re.error as exc:
        raise argparse.ArgumentTypeError(f"Invalid regex {pattern!r}: {exc}") from exc


def header_regex(pattern):
    return compile_regex(pattern, re.IGNORECASE)


def parse_arguments():
    parser = argparse.ArgumentParser(
        description="Globalping HTTP GET Measurement Tool"
    )

    request_options = parser.add_argument_group("Request options")
    request_options.add_argument(
        "-u",
        metavar="URL",
        help="Target URL including an empty payload parameter"
    )
    request_options.add_argument(
        "-f",
        "--file",
        metavar="FILE",
        help="File containing payload values"
    )
    request_options.add_argument(
        "-H",
        dest="headers",
        action="append",
        default=[],
        metavar="HEADER",
        help='Request header in curl format, e.g. -H "Cookie: test"'
    )

    probe_options = parser.add_argument_group("Probe options")
    probe_options.add_argument(
        "--threads",
        type=int,
        default=30,
        metavar="COUNT",
        help="Number of worker threads (default: 30)"
    )
    probe_options.add_argument(
        "--max-probe-request",
        type=int,
        default=None,
        metavar="COUNT",
        help="Maximum payloads assigned to each probe location group"
    )

    exclude_options = parser.add_argument_group("Exclude filters")
    exclude_options.add_argument(
        "--exclude-response-code",
        action="append",
        type=int,
        default=[],
        metavar="CODE",
        help="Exclude responses with this HTTP status code"
    )
    exclude_options.add_argument(
        "--exclude-response-header",
        action="append",
        type=header_regex,
        metavar="REGEX",
        default=[],
        help="Exclude if response headers match this regex"
    )
    exclude_options.add_argument(
        "--exclude-response-body",
        action="append",
        type=compile_regex,
        metavar="REGEX",
        default=[],
        help="Exclude if response body matches this regex"
    )

    match_options = parser.add_argument_group("Output filters")
    match_options.add_argument(
        "--match-response-header",
        action="append",
        metavar="TEXT",
        default=[],
        help="Print if response headers contain this text"
    )
    match_options.add_argument(
        "--match-response-body",
        action="append",
        metavar="TEXT",
        default=[],
        help="Print if response body contains this text"
    )

    other_options = parser.add_argument_group("Other options")
    other_options.add_argument(
        "--location",
        default="JP",
        metavar="LOCATION",
        help="Probe location filter (default: JP)"
    )
    other_options.add_argument(
        "--location-list",
        action="store_true",
        help="List country codes with online probes and exit"
    )
    other_options.add_argument(
        "--token",
        default=None,
        metavar="TOKEN",
        help="Globalping API token (or set GLOBALPING_TOKEN)"
    )

    args = parser.parse_args()
    if not args.location_list:
        missing = []
        if not args.u:
            missing.append("-u")
        if not args.file:
            missing.append("-f/--file")
        if missing:
            parser.error("the following arguments are required: " + ", ".join(missing))
    return args


# ============================================================
# Utility
# ============================================================

def one_line(message):

    return " ".join(str(message).split())


def get_error_message(exc):

    response = getattr(exc, "response", None)

    if response is not None:

        try:
            data = response.json()

            if isinstance(data, dict):

                error = data.get("error")

                if isinstance(error, dict) and error.get("message"):
                    return error["message"]

                if isinstance(error, str):
                    return error

                if data.get("message"):
                    return data["message"]

        except (ValueError, AttributeError):
            pass

        if response.text:
            return response.text

    return str(exc)


def print_error(message, value):
    print(format_error(message, value))


def format_error(message, value):
    return (
        f"[ERROR] {one_line(message)} "
        f"(PAYLOAD: {one_line(value)})"
    )


def print_warning(message, value=None):
    print(format_warning(message, value))


def format_warning(message, value=None):
    suffix = f" (PAYLOAD: {one_line(value)})" if value is not None else ""
    return f"[WARN] {one_line(message)}{suffix}"


def print_location_table(countries):
    columns = 20
    width = max(2, max(len(country) for country in countries))
    border = "+" + "+".join("-" * (width + 2) for _ in range(columns)) + "+"
    print(border)
    for offset in range(0, len(countries), columns):
        row = countries[offset:offset + columns]
        row += [""] * (columns - len(row))
        print("|" + "|".join(f" {country:<{width}} " for country in row) + "|")
        print(border)


def configure_session(session, token):
    session.headers.update({
        "User-Agent": USER_AGENT,
        "Accept-Encoding": "gzip"
    })
    if token:
        normalized_token = token.strip()
        if normalized_token.lower().startswith("bearer "):
            normalized_token = normalized_token[7:].strip()
        session.headers["Authorization"] = f"Bearer {normalized_token}"


def save_unprocessed_payloads(entries):
    if not entries:
        return None

    timestamp = time.strftime("%Y%m%d_%H%M%S")
    path = Path(f"globalping_unprocessed_{timestamp}.txt")
    suffix = 1
    while path.exists():
        path = Path(
            f"globalping_unprocessed_{timestamp}_{suffix}.txt"
        )
        suffix += 1

    path.write_text(
        "".join(f"{value}\n" for _, value in entries),
        encoding="utf-8"
    )
    return path


# ============================================================
# URL Parser
# ============================================================

def parse_target_url(url):

    parts = urlsplit(url)

    if parts.scheme not in ("http", "https"):
        raise ValueError(
            "Only HTTP and HTTPS URLs are supported."
        )

    if not parts.hostname:
        raise ValueError("Invalid target URL.")

    if parts.username or parts.password:
        raise ValueError("URL credentials are not supported.")

    try:
        port = parts.port
    except ValueError:
        raise ValueError("Invalid target port.")

    if port is None:
        port = 443 if parts.scheme == "https" else 80

    try:
        ipaddress.ip_address(parts.hostname)
        target = parts.hostname
    except ValueError:
        target = parts.hostname.encode("idna").decode("ascii")

    query_items = parse_qsl(
        parts.query,
        keep_blank_values=True
    )

    # Empty query parameter is the payload placeholder.
    placeholders = [
        i
        for i, (key, value) in enumerate(query_items)
        if key and value == ""
    ]

    if len(placeholders) != 1:
        raise ValueError(
            "URL must contain exactly one empty query parameter. "
            "Example: https://example.com/api?payload="
        )

    return {
        "parts": parts,
        "target": target,
        "port": port,
        "protocol": parts.scheme.upper(),
        "path": parts.path or "/",
        "query_items": query_items,
        "placeholder_index": placeholders[0]
    }


# ============================================================
# Header Parser
# ============================================================

def parse_headers(header_list):

    headers = {}

    for item in header_list:

        if ":" not in item:
            raise ValueError(
                f"Invalid header format: {item}"
            )

        name, value = item.split(":", 1)

        name = name.strip()
        value = value.strip()

        if not name:
            raise ValueError("Header name cannot be empty.")

        if "\r" in name or "\n" in name:
            raise ValueError("Invalid header name.")

        if "\r" in value or "\n" in value:
            raise ValueError("Invalid header value.")

        if name.lower() in ("host", "user-agent"):
            raise ValueError(
                f"{name} is reserved by Globalping."
            )

        existing = next(
            (
                key for key in headers
                if key.lower() == name.lower()
            ),
            None
        )

        if existing:

            if name.lower() == "cookie":
                headers[existing] += "; " + value

            else:
                headers[existing] = value

        else:
            headers[name] = value

    return headers


# ============================================================
# Payload File
# ============================================================

def load_values(file_path):

    with open(
        file_path,
        "r",
        encoding="utf-8-sig"
    ) as file:

        values = [
            line.rstrip("\r\n")
            for line in file
            if line.rstrip("\r\n").strip()
        ]

    if not values:
        raise ValueError("Parameter file is empty.")

    return values


# ============================================================
# Globalping Measurement
# ============================================================

def create_measurement(session, payload):

    response = session.post(
        f"{API_BASE}/measurements",
        json=payload,
        timeout=20
    )

    response.raise_for_status()

    data = response.json()

    measurement_id = data.get("id")

    if not measurement_id:
        raise ValueError(
            "Measurement ID was not returned."
        )

    return measurement_id


def get_measurement_result(session, measurement_id, stop_event=None):

    result_url = (
        f"{API_BASE}/measurements/{measurement_id}"
    )

    deadline = time.monotonic() + 45

    while time.monotonic() < deadline:

        if stop_event is not None and stop_event.is_set():
            return {"status": "stopped", "results": []}

        response = session.get(
            result_url,
            timeout=20
        )

        response.raise_for_status()

        data = response.json()

        if data.get("status") != "in-progress":
            return data

        time.sleep(0.6)

    raise TimeoutError(
        f"Measurement timeout: {measurement_id}"
    )


def get_online_probes(session):
    response = session.get(
        f"{API_BASE}/probes",
        timeout=20
    )
    response.raise_for_status()

    data = response.json()

    if not isinstance(data, list):
        raise ValueError("Globalping returned an invalid probe list.")

    return data


def normalize_location_value(value):
    return " ".join(str(value or "").casefold().split())


def probe_matches_location(probe, location):
    """Match simple Globalping magic filters against probe metadata."""
    terms = [term.strip() for term in location.split("+") if term.strip()]
    probe_location = probe.get("location") or {}
    tags = probe.get("tags") or []

    values = {
        normalize_location_value(probe_location.get("continent")),
        normalize_location_value(probe_location.get("region")),
        normalize_location_value(probe_location.get("country")),
        normalize_location_value(probe_location.get("state")),
        normalize_location_value(probe_location.get("city")),
        normalize_location_value(probe_location.get("network")),
        normalize_location_value(probe_location.get("asn")),
        normalize_location_value(f"AS{probe_location.get('asn', '')}"),
    }
    values.update(normalize_location_value(tag) for tag in tags)
    values.discard("")

    return all(normalize_location_value(term) in values for term in terms)


def build_probe_locations(probes, requested_location, payload_count, per_probe):
    """Build narrow location groups for best-effort payload distribution."""
    if "," in requested_location:
        raise ValueError(
            "--max-probe-request does not support comma-separated locations. "
            "Use one country, city, ASN, or location filter at a time."
        )

    matching = [
        probe for probe in probes
        if probe_matches_location(probe, requested_location)
    ]

    if not matching:
        raise ValueError(
            f"No online probes matched location: {requested_location}"
        )

    groups = {}
    for probe in matching:
        probe_location = probe.get("location") or {}
        key = (
            probe_location.get("country"),
            probe_location.get("city"),
            probe_location.get("state"),
            probe_location.get("asn"),
            probe_location.get("network"),
        )
        groups.setdefault(key, []).append(probe)

    required_groups = math.ceil(payload_count / per_probe)
    # Keep a small fallback pool in case a selected location goes offline.
    desired_groups = required_groups + max(1, math.ceil(required_groups * 0.2))
    selected = sorted(groups.items(), key=lambda item: tuple(
        normalize_location_value(part) for part in item[0]
    ))[:desired_groups]

    locations = []
    for key, group in selected:
        country, city, state, asn, network = key
        location = {
            field: value
            for field, value in (
                ("country", country),
                ("city", city),
                ("state", state),
                ("asn", asn),
                ("network", network),
            )
            if value not in (None, "")
        }
        locations.append({
            "location": location,
            "label": " / ".join(
                str(value) for value in (city, network, asn)
                if value not in (None, "")
            ),
            "probe_count": len(group),
        })

    return locations, len(matching), len(groups), required_groups


def is_private_ip_error(message):
    normalized = normalize_location_value(message)
    return "private ip range" in normalized and "not allowed" in normalized


def is_hourly_rate_limit_error(message):
    normalized = normalize_location_value(message)
    return (
        "hourly rate limit" in normalized
        or "remaining hourly rate limit" in normalized
    )


def build_http_payload(info, location, headers, encoded_query):
    return {
        "type": "http",
        "target": info["target"],
        "locations": [location],
        "limit": 1,
        "timeout": 15,
        "measurementOptions": {
            "protocol": info["protocol"],
            "port": info["port"],
            "request": {
                "method": "GET",
                "path": info["path"],
                "query": encoded_query,
                "headers": headers
            }
        }
    }


# ============================================================
# Response Filter
# ============================================================

def matches_any(patterns, text):
    return any(pattern.search(text) for pattern in patterns)


def should_display(result, args):
    if result.get("statusCode") in args.exclude_response_code:
        return False

    headers = result.get("rawHeaders") or ""
    body = result.get("rawBody") or ""
    if matches_any(args.exclude_response_header, headers) or matches_any(
        args.exclude_response_body, body
    ):
        return False

    if not (args.match_response_header or args.match_response_body):
        return True

    if args.match_response_header:
        folded_headers = headers.casefold()
        if any(text.casefold() in folded_headers for text in args.match_response_header):
            return True

    return any(text in body for text in args.match_response_body)


# ============================================================
# Print Successful Response
# ============================================================

def format_result(result, probe, target_url):
    status_code = result.get("statusCode", "-")
    timings = result.get("timings") or {}
    country = probe.get("country", "-")
    city = probe.get("city", "-")
    headers = (result.get("rawHeaders") or "").rstrip("\r\n")
    body = result.get("rawBody") or ""
    lines = [
        f"[RESULT] HTTP {status_code}",
        f"URL     : {target_url}",
        f"PROBE   : {city}, {country}",
        f"TIME    : {timings.get('total', '-')} ms",
        "-" * 70,
        "[RESPONSE]",
    ]

    if headers:
        lines.append(headers)
    if body:
        if headers:
            lines.append("")
        lines.append(body.rstrip("\n"))

    if result.get("truncated"):
        lines.append("\n[!] Response data was truncated.")

    return "\n".join(lines)


def print_result(result, probe, target_url):
    print("\n" + format_result(result, probe, target_url))


def process_payload(task, context):
    value = task["value"]
    index = task["index"]
    args = context["args"]
    info = context["info"]
    headers = context["headers"]
    query_items = context["query_items"]
    placeholder = context["placeholder"]
    probe_locations = context["probe_locations"]
    location_usage = context["location_usage"]
    location_lock = context["location_lock"]
    session_local = context["session_local"]
    stop_event = context["stop_event"]
    rate_limit_lock = context["rate_limit_lock"]
    rate_limit_notice = context["rate_limit_notice"]

    def rate_limit_event(message):
        with rate_limit_lock:
            if rate_limit_notice["printed"]:
                return None
            rate_limit_notice["printed"] = True
        return f"[ERROR] {one_line(message)}"

    if stop_event.is_set():
        return {
            "events": [],
            "displayed": 0,
            "errors": 0,
            "retries": 0,
            "attempts": 0,
            "rate_limited": False,
            "completed": False,
        }

    worker_session = getattr(session_local, "session", None)
    if worker_session is None:
        worker_session = requests.Session()
        configure_session(worker_session, args.token)
        session_local.session = worker_session

    current_query = list(query_items)
    key, _ = current_query[placeholder]
    current_query[placeholder] = (key, value)
    encoded_query = urlencode(current_query)
    target_url = urlunsplit((
        info["parts"].scheme,
        info["parts"].netloc,
        info["path"],
        encoded_query,
        ""
    ))

    if probe_locations:
        primary_location = (index - 1) % len(probe_locations)
    else:
        primary_location = None

    attempted_locations = set()
    events = []
    displayed = 0
    errors = 0
    retries = 0
    attempts = 0
    completed = False

    def acquire_location():
        if stop_event.is_set():
            return None, None

        if not probe_locations:
            return None, {"magic": args.location}

        candidate_indexes = [
            primary_location,
            *(
                location_index
                for location_index in range(len(probe_locations))
                if location_index != primary_location
            )
        ]
        with location_lock:
            for location_index in candidate_indexes:
                if (
                    location_index not in attempted_locations
                    and location_usage[location_index]
                    < args.max_probe_request
                ):
                    location_usage[location_index] += 1
                    attempted_locations.add(location_index)
                    return (
                        location_index,
                        probe_locations[location_index]["location"]
                    )

        return None, None

    def has_retry_location():
        if not probe_locations:
            return False
        with location_lock:
            return any(
                location_index not in attempted_locations
                and location_usage[location_index] < args.max_probe_request
                for location_index in range(len(probe_locations))
            )

    while True:
        if stop_event.is_set():
            break

        _, location = acquire_location()
        if stop_event.is_set():
            break

        if location is None:
            break

        attempts += 1
        payload = build_http_payload(
            info,
            location,
            headers,
            encoded_query
        )

        try:
            measurement_id = create_measurement(
                worker_session,
                payload
            )
            measurement = get_measurement_result(
                worker_session,
                measurement_id,
                stop_event
            )
            results = measurement.get("results") or []

            if stop_event.is_set():
                completed = bool(results) and all(
                    (item.get("result") or {}).get("status") == "finished"
                    for item in results
                )
                break

            if not results:
                errors += 1
                events.append(format_error(
                    "No probe results returned.",
                    value
                ))
                break

            retry_message = None
            for item in results:
                result = item.get("result") or {}
                probe = item.get("probe") or {}

                if result.get("status") != "finished":
                    message = (
                        result.get("rawOutput")
                        or result.get("status")
                        or "Measurement failed"
                    )
                    if is_hourly_rate_limit_error(message):
                        stop_event.set()
                        errors += 1
                        event = rate_limit_event(message)
                        if event:
                            events.append(event)
                        return {
                            "events": events,
                            "displayed": displayed,
                            "errors": errors,
                            "retries": retries,
                            "attempts": attempts,
                            "rate_limited": True,
                            "completed": False,
                        }

                    if is_private_ip_error(message):
                        retry_message = message
                        break

                    errors += 1
                    events.append(format_error(message, value))
                    continue

                if should_display(result, args):
                    events.append(format_result(result, probe, target_url))
                    displayed += 1

            if retry_message is None:
                completed = all(
                    (item.get("result") or {}).get("status") == "finished"
                    for item in results
                )
                break

            if not has_retry_location():
                errors += 1
                events.append(format_error(retry_message, value))
                break

            retries += 1
            events.append(format_warning(
                "Probe rejected the request. Retrying with another "
                f"location: {one_line(retry_message)}",
                value
            ))
        except (
            requests.RequestException,
            KeyError,
            ValueError,
            TimeoutError,
            TypeError,
        ) as exc:
            message = get_error_message(exc)
            if is_hourly_rate_limit_error(message):
                stop_event.set()
                errors += 1
                event = rate_limit_event(message)
                if event:
                    events.append(event)
                return {
                    "events": events,
                    "displayed": displayed,
                    "errors": errors,
                    "retries": retries,
                    "attempts": attempts,
                    "rate_limited": True,
                    "completed": False,
                }

            if is_private_ip_error(message) and has_retry_location():
                retries += 1
                events.append(format_warning(
                    "Probe rejected the request. Retrying with another "
                    f"location: {one_line(message)}",
                    value
                ))
                continue

            errors += 1
            events.append(format_error(message, value))
            break

    return {
        "events": events,
        "displayed": displayed,
        "errors": errors,
        "retries": retries,
        "attempts": attempts,
        "rate_limited": False,
        "completed": completed,
    }


# ============================================================
# Main
# ============================================================

def main():

    args = parse_arguments()
    args.token = args.token or os.getenv("GLOBALPING_TOKEN")

    if args.location_list:
        try:
            with requests.Session() as session:
                configure_session(session, args.token)
                probes = get_online_probes(session)
            countries = sorted({
                country.strip().upper()
                for probe in probes
                if isinstance(probe, dict)
                for country in [(probe.get("location") or {}).get("country")]
                if isinstance(country, str) and country.strip()
            })
        except (requests.RequestException, ValueError, TypeError) as exc:
            sys.exit(f"[ERROR] Unable to list locations: {one_line(get_error_message(exc))}")
        if countries:
            print_location_table(countries)
        else:
            print_warning("No countries with online probes are currently available.")
        return

    # Argument Validation
    if args.max_probe_request is not None and not 1 <= args.max_probe_request <= 50:
        sys.exit(
            "[ERROR] max-probe-request must be between 1 and 50."
        )

    if not 1 <= args.threads <= 50:
        sys.exit(
            "[ERROR] threads must be between 1 and 50."
        )

    # Initialize
    try:

        info = parse_target_url(args.u)

        headers = parse_headers(args.headers)

        values = load_values(args.file)

    except (ValueError, OSError) as e:
        sys.exit(f"[ERROR] {one_line(e)}")

    parts = info["parts"]

    query_items = info["query_items"]

    placeholder = info["placeholder_index"]

    # Globalping API Session
    session = requests.Session()
    configure_session(session, args.token)

    total = len(values)
    values_to_process = values
    probe_locations = None
    skipped_values = []

    if args.max_probe_request is not None:
        try:
            online_probes = get_online_probes(session)
            (
                probe_locations,
                _matching_probe_count,
                location_group_count,
                required_group_count,
            ) = build_probe_locations(
                online_probes,
                args.location,
                total,
                args.max_probe_request,
            )
        except (requests.RequestException, ValueError, TypeError) as e:
            sys.exit(f"[ERROR] Unable to prepare probe locations: {one_line(e)}")

        capacity = len(probe_locations) * args.max_probe_request
        if total > capacity:
            values_to_process = values[:capacity]
            skipped_values = values[capacity:]

        print(f"[*] Location : {args.location}")
        print(f"[*] Location groups       : {location_group_count}")
        print(f"[*] Probe locations used  : {len(probe_locations)}")
        print(f"[*] Max per location      : {args.max_probe_request}")
        print(f"[*] Estimated capacity    : {capacity}")
        if len(probe_locations) < required_group_count:
            print_warning(
                "Fewer location groups are available than required. "
                f"Only {capacity} payloads can be submitted."
            )

    else:
        print(f"[*] Location : {args.location}")

    location_usage = [0] * len(probe_locations) if probe_locations else []

    print(f"[*] Target   : {args.u}")

    worker_context = {
        "args": args,
        "info": info,
        "headers": headers,
        "query_items": query_items,
        "placeholder": placeholder,
        "probe_locations": probe_locations,
        "location_usage": location_usage,
        "location_lock": threading.Lock(),
        "session_local": threading.local(),
        "stop_event": threading.Event(),
        "rate_limit_lock": threading.Lock(),
        "rate_limit_notice": {"printed": False},
    }

    worker_count = min(args.threads, len(values_to_process))

    tasks = [
        {"index": index, "value": value}
        for index, value in enumerate(values_to_process, start=1)
    ]
    unprocessed_entries = []
    task_results = []
    rate_limit_hit = False
    all_events = []

    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        futures = [
            executor.submit(process_payload, task, worker_context)
            for task in tasks
        ]

        # Print in input order so concurrent responses remain easy to follow.
        for task, future in zip(tasks, futures):
            result = future.result()
            task_results.append(result)
            all_events.extend(result["events"])
            rate_limit_hit = rate_limit_hit or result["rate_limited"]

    error_events = [
        event for event in all_events if event.startswith("[ERROR] ")
    ]
    representative_error = next(
        (event for event in error_events if is_hourly_rate_limit_error(event)),
        error_events[0] if error_events else None,
    )
    error_printed = False
    for event in all_events:
        if event.startswith("[RESULT] "):
            print("\n" + event)
        elif event == representative_error and not error_printed:
            print("\n" + event)
            error_printed = True

    if rate_limit_hit:
        unprocessed_entries.extend(
            (task["index"], task["value"])
            for task, result in zip(tasks, task_results)
            if not result["completed"]
        )
    else:
        unprocessed_entries.extend(
            (task["index"], task["value"])
            for task, result in zip(tasks, task_results)
            if result["attempts"] == 0
        )

    unprocessed_entries.extend(
        (len(values_to_process) + offset, value)
        for offset, value in enumerate(skipped_values, start=1)
    )

    unprocessed_entries.sort(key=lambda entry: entry[0])
    try:
        unprocessed_path = save_unprocessed_payloads(unprocessed_entries)
    except OSError as exc:
        unprocessed_path = None
        print_warning(f"Could not save unprocessed payloads: {exc}")

    if unprocessed_path:
        print(f"[WARN] Unprocessed payloads saved to: {unprocessed_path}")

    # Count each payload once using its final measurement outcome.
    success_count = sum(result["completed"] for result in task_results)
    fail_count = total - success_count

    print("\n" + "=" * 70)
    print("[SUMMARY]")
    print(f"Total Payload Count : {total}")
    print(f"Success Request     : {success_count}")
    print(f"Fail Request        : {fail_count}")
    print("=" * 70)


if __name__ == "__main__":

    main()
