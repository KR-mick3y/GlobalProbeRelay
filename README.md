# Globalping HTTP Tool

A Python CLI that sends HTTP GET requests from Globalping's distributed probes using a payload file, then filters responses by status code, headers, or body content.

- Concurrent execution with worker threads
- Request distribution by country, city, and network
- Request attempt limits for each location group
- Response status, header, and body filters
- Automatic stopping and unfinished payload export when the hourly limit is reached
- Country listing based on currently online probes
- Globalping API token authentication

## Installation

Requires Python 3 and `requests`. Run these commands from the downloaded repository directory.

```bash
python3 -m pip install requests
python3 globalping.py --help
```

## Quick start

Create `payloads.txt` with one value per line.

```text
alpha
beta
gamma
```

Leave the payload query parameter empty in the target URL.

```bash
python3 globalping.py \
  -u 'https://example.com/search?query=' \
  -f payloads.txt \
  --location KR \
  --threads 10 \
  --max-probe-request 5
```

Each value is URL-encoded and inserted into `query`.

```text
https://example.com/search?query=alpha
https://example.com/search?query=beta
https://example.com/search?query=gamma
```

The URL must contain exactly one empty query parameter. Other parameters can have fixed values.

```bash
-u 'https://example.com/search?lang=en&query='
```

Use UTF-8 or UTF-8 with a BOM for the payload file. Empty and whitespace-only lines are skipped. Leading and trailing spaces on other lines, as well as duplicate values, are preserved.

## Options

| Option | Description | Default |
| --- | --- | --- |
| `-u URL` | Target URL containing an empty payload query parameter | Required for measurements |
| `-f FILE`, `--file FILE` | Path to the payload file | Required for measurements |
| `-H HEADER` | Request header in `Name: value` format. Repeatable | None |
| `--threads COUNT` | Number of concurrent worker threads, from 1 to 50 | `30` |
| `--max-probe-request COUNT` | Maximum request attempts per location group, from 1 to 50 | Unset |
| `--exclude-response-code CODE` | Hide responses with this HTTP status code | None |
| `--exclude-response-header REGEX` | Hide responses whose headers match this regex | None |
| `--exclude-response-body REGEX` | Hide responses whose body matches this regex | None |
| `--match-response-header TEXT` | Print the full response if its headers contain this text | None |
| `--match-response-body TEXT` | Print the full response if its body contains this text | None |
| `--location LOCATION` | Probe location filter | `JP` |
| `--location-list` | Print available country codes in a 20-column table and exit | — |
| `--token TOKEN` | Globalping API token. Overrides the environment variable | `GLOBALPING_TOKEN` environment variable |
| `-h`, `--help` | Show help | — |

### Request headers

```bash
python3 globalping.py \
  -u 'https://example.com/search?query=' \
  -f payloads.txt \
  -H 'Cookie: session=example' \
  -H 'Accept: application/json'
```

`-H` sets headers sent to the target server. Use `--token` or `GLOBALPING_TOKEN` for Globalping API authentication. This tool rejects custom `Host` and `User-Agent` headers.

Globalping sets the `User-Agent` sent by its probes to the target server. This value is controlled by Globalping and cannot be customized through this tool. Passing `-H 'User-Agent: ...'` cannot override it because Globalping reserves and internally replaces that header. See the [Globalping HTTP request schema](https://github.com/jsdelivr/globalping/blob/master/public/v1/components/schemas.yaml).

The local script's `USER_AGENT` constant identifies requests to the Globalping API. Changing that constant does not change the `User-Agent` that the target server receives from a probe.

### Response filters

```bash
python3 globalping.py \
  -u 'https://example.com/search?query=' \
  -f payloads.txt \
  --exclude-response-code 404 \
  --exclude-response-body 'Access denied|Forbidden' \
  --match-response-header 'X-Example' \
  --match-response-body 'welcome'
```

- Exclusions take precedence. A response matching any exclusion is hidden.
- Match filters use OR logic. In this example, headers containing `X-Example` or a body containing `welcome` qualify for output.
- All filter options are repeatable.
- Header searches are case-insensitive. Body searches are case-sensitive.
- `--match-response-*` performs literal substring searches, including special characters.
- `--exclude-response-header` and `--exclude-response-body` accept regular expressions.
- Without match filters, all completed responses that pass the exclusions are printed.

Filters affect output only. A completed measurement still counts as a success when its response is hidden by a filter.

### Location listing and distribution

```bash
python3 globalping.py --location-list
```

Lists unique, sorted country codes with currently online probes, with 20 entries per row. This command works without `-u` and `-f`.

When `--max-probe-request` is set, the tool fetches online probes before running measurements and groups matching probes by these fields.

```text
Country + City + State + ASN + Network
```

For example, `--location KR --max-probe-request 5` allows up to five request attempts for each group.

```text
KR / Seoul / Korea Telecom / AS4766  -> Up to 5 attempts
KR / Seoul / Microsoft / AS8075     -> Up to 5 attempts
KR / Suwon / Korea Telecom / AS4766 -> Up to 5 attempts
```

The required number of groups is `ceil(payload_count / per_group_limit)`. The tool selects approximately 20% more groups when available and distributes requests across them in rotation. Failed attempts and retries also consume each group's allowance.

A location group can contain multiple physical probes. Globalping selects the actual probe within that group. Groups do not guarantee a one-to-one mapping to probes or public IP addresses. Usage counters reset for each run.

Group discovery uses exact, case-insensitive comparisons against probe metadata. Examples include `KR`, `JP`, `Seoul+KR`, and `AS4766+KR`. This mode does not support comma-separated locations or the full set of aliases and fuzzy matching expressions supported by Globalping.

Without `--max-probe-request`, the tool passes the location filter directly to Globalping without discovering location groups.

### Token authentication

```bash
export GLOBALPING_TOKEN='YOUR_GLOBALPING_TOKEN'

python3 globalping.py \
  -u 'https://example.com/search?query=' \
  -f payloads.txt \
  --location KR
```

Alternatively, pass `--token 'YOUR_GLOBALPING_TOKEN'`. The token is sent to the Globalping API in the `Authorization: Bearer ...` header. Keep your token out of the repository.

## Output and failure handling

Matching responses are printed in the following format. When a body exists, it appears below the headers after a blank line.

```text
[RESULT] HTTP 200
URL     : https://example.com/search?query=alpha
PROBE   : Seoul, KR
TIME    : 125 ms
----------------------------------------------------------------------
[RESPONSE]
Content-Type: application/json

{"message":"welcome"}
```

Requests run concurrently. Results are collected and printed in input order after the workers finish. Only one representative task error is shown, and retry warnings are hidden. Hourly rate limit errors take priority when choosing the representative error.

Automatic retries currently apply to `Private IP ranges are not allowed` errors. With location group distribution enabled, the tool retries the payload using another group that has remaining capacity and has not been tried for that payload. DNS errors and TCP connection timeouts are currently not retried automatically.

When an hourly rate limit error is detected, queued work and further attempts stop. Result polling for active measurements also stops, so some payloads may have been submitted without their completion being confirmed.

### Unprocessed payload file

When eligible unprocessed payloads exist, the tool creates a file in the current working directory.

```text
globalping_unprocessed_YYYYMMDD_HHMMSS.txt
```

The file contains one payload per line, preserving input order and duplicate values. A numeric suffix is added if the filename already exists.

The current export rules are shown below.

| Run outcome | Exported payloads |
| --- | --- |
| An hourly rate limit error occurs | All payloads without confirmed completion, including those exceeding location capacity |
| No hourly rate limit error occurs | Payloads never attempted, including those exceeding location capacity |

If no hourly rate limit error occurs, payloads that were attempted but failed with DNS errors or timeouts count as failures but are currently omitted from this file. The file's line count can therefore differ from the final failure count.

Use the exported file as input for a later run.

```bash
python3 globalping.py \
  -u 'https://example.com/search?query=' \
  -f globalping_unprocessed_YYYYMMDD_HHMMSS.txt \
  --location KR \
  --max-probe-request 5
```

Rerunning a payload whose earlier measurement was submitted without confirmed completion may send the same payload to the target again.

### Summary

```text
[SUMMARY]
Total Payload Count : 100
Success Request     : 80
Fail Request        : 20
```

- `Total Payload Count` is the number of payload entries after empty and whitespace-only lines are removed.
- `Success Request` counts payloads whose HTTP measurements ultimately reach `finished`, including successful retries and responses hidden by filters. HTTP 404 and 500 responses count as successes when the measurement completes.
- `Fail Request` is the total minus successful payloads. It includes final errors, capacity exclusions, and payloads stopped by the hourly limit.

## Limitations

The script inserts payloads into one query parameter of an HTTP or HTTPS GET request. It provides no request body option.

Globalping controls the probe's outgoing `User-Agent`. A custom value cannot be set through `-H` or by changing the script's API client identification.

Increasing the thread count does not increase Globalping's account or IP allowance. The tool does not wait for quota resets or resume stopped work automatically.

A truncation notice is shown when Globalping returns truncated response data. Filters can search only the headers and body actually returned by the API.

This is an independent CLI using the Globalping API. See the [official Globalping documentation](https://globalping.io/docs/api.globalping.io) for service limits and API behavior.
