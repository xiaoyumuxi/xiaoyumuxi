#!/usr/bin/env python3

import argparse
import json
import os
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from xml.sax.saxutils import escape


API_ROOT = "https://api.github.com"
MAX_PROFILE_LANGUAGES = 5
MAX_ATTEMPTS = 4
RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}

PR_LANGUAGES_QUERY = """
query($username: String!, $cursor: String) {
  user(login: $username) {
    pullRequests(
      states: [MERGED]
      first: 100
      after: $cursor
      orderBy: {field: CREATED_AT, direction: DESC}
    ) {
      pageInfo {
        hasNextPage
        endCursor
      }
      nodes {
        number
        repository {
          nameWithOwner
        }
        files(first: 100) {
          pageInfo {
            hasNextPage
            endCursor
          }
          nodes {
            path
            additions
          }
        }
      }
    }
  }
}
"""

PR_FILES_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      files(first: 100, after: $cursor) {
        pageInfo {
          hasNextPage
          endCursor
        }
        nodes {
          path
          additions
        }
      }
    }
  }
}
"""

LANGUAGE_COLORS = {
    "C": "#A8B9CC",
    "C#": "#512BD4",
    "C++": "#00599C",
    "CSS": "#1572B6",
    "Go": "#00ADD8",
    "HTML": "#E34F26",
    "Java": "#ED8B00",
    "JavaScript": "#F7DF1E",
    "Kotlin": "#7F52FF",
    "Lua": "#2C2D72",
    "Python": "#3776AB",
    "Rust": "#DEA584",
    "Shell": "#89E051",
    "Swift": "#F05138",
    "TypeScript": "#3178C6",
    "Vue": "#42B883",
}

EXTENSION_LANGUAGE = {
    ".c": "C",
    ".cc": "C++",
    ".cpp": "C++",
    ".cxx": "C++",
    ".hpp": "C++",
    ".cs": "C#",
    ".css": "CSS",
    ".go": "Go",
    ".htm": "HTML",
    ".html": "HTML",
    ".java": "Java",
    ".js": "JavaScript",
    ".jsx": "JavaScript",
    ".kt": "Kotlin",
    ".kts": "Kotlin",
    ".lua": "Lua",
    ".py": "Python",
    ".rs": "Rust",
    ".bash": "Shell",
    ".sh": "Shell",
    ".swift": "Swift",
    ".ts": "TypeScript",
    ".tsx": "TypeScript",
    ".vue": "Vue",
}


def github_headers(token=None):
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "xiaoyumuxi-profile-card-generator",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def send_request(request, description):
    for attempt in range(MAX_ATTEMPTS):
        try:
            with urlopen(request, timeout=60) as response:
                return json.load(response)
        except HTTPError as error:
            details = error.read().decode("utf-8", errors="replace")
            message = (
                f"GitHub API returned {error.code} for {description}: {details}"
            )
            if error.code not in RETRYABLE_STATUS_CODES or attempt == MAX_ATTEMPTS - 1:
                raise RuntimeError(message) from error
            delay = 2 ** attempt
            print(
                f"Warning: GitHub API returned {error.code} for {description}; "
                f"retrying in {delay}s"
            )
        except URLError as error:
            message = (
                f"Could not reach GitHub API for {description}: {error.reason}"
            )
            if attempt == MAX_ATTEMPTS - 1:
                raise RuntimeError(message) from error
            delay = 2 ** attempt
            print(
                f"Warning: could not reach GitHub API for {description}: "
                f"{error.reason}; retrying in {delay}s"
            )
        time.sleep(delay)

    raise RuntimeError(f"GitHub API request failed for {description}")


def github_get(path, token=None):
    request = Request(f"{API_ROOT}{path}", headers=github_headers(token))
    return send_request(request, path)


def github_graphql(query, variables, token=None):
    headers = github_headers(token)
    headers["Content-Type"] = "application/json"
    request = Request(
        f"{API_ROOT}/graphql",
        data=json.dumps({"query": query, "variables": variables}).encode("utf-8"),
        headers=headers,
        method="POST",
    )

    for attempt in range(MAX_ATTEMPTS):
        result = send_request(request, "GraphQL query")
        errors = result.get("errors")
        if not errors:
            return result["data"]

        details = "; ".join(
            error.get("message", str(error)) for error in errors
        )
        transient = any(
            "something went wrong" in error.get("message", "").lower()
            for error in errors
        )
        if transient and attempt < MAX_ATTEMPTS - 1:
            delay = 2 ** attempt
            print(
                f"Warning: GitHub GraphQL API returned a transient error; "
                f"retrying in {delay}s"
            )
            time.sleep(delay)
            continue
        raise RuntimeError(f"GitHub GraphQL API returned errors: {details}")

    raise RuntimeError("GitHub GraphQL API request failed")


def github_search_count(query, token=None):
    params = urlencode({"q": query, "per_page": 1})
    result = github_get(f"/search/issues?{params}", token)
    return result["total_count"]


def language_from_filename(filename):
    return EXTENSION_LANGUAGE.get(Path(filename).suffix.lower())


def load_display_languages(path):
    path = Path(path)
    if not path.exists():
        print(f"Warning: language config not found: {path}; falling back to Top 5.")
        return []

    selected = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        lowered = line.lower()
        if not (lowered.startswith("- [x] ") or lowered.startswith("* [x] ")):
            continue

        language = line[6:].strip()
        if language and language not in selected:
            selected.append(language)

    if len(selected) > MAX_PROFILE_LANGUAGES:
        print(
            f"Warning: {len(selected)} languages are checked; "
            f"only the first {MAX_PROFILE_LANGUAGES} are used on the profile card."
        )

    return selected[:MAX_PROFILE_LANGUAGES]


def add_file_languages(languages, files):
    for changed_file in files:
        language = language_from_filename(changed_file["path"])
        if not language:
            continue

        additions = changed_file.get("additions", 0)
        languages[language] = languages.get(language, 0) + additions


def collect_pr_languages(username, token=None):
    languages = {}
    merged_pull_requests = 0
    cursor = None

    while True:
        data = github_graphql(
            PR_LANGUAGES_QUERY,
            {"username": username, "cursor": cursor},
            token,
        )
        connection = (data.get("user") or {}).get("pullRequests")
        if not connection:
            break

        for pull_request in connection["nodes"]:
            merged_pull_requests += 1
            files = pull_request["files"]
            add_file_languages(languages, files["nodes"])

            file_page_info = files["pageInfo"]
            owner, name = pull_request["repository"]["nameWithOwner"].split("/", 1)
            while file_page_info["hasNextPage"]:
                file_data = github_graphql(
                    PR_FILES_QUERY,
                    {
                        "owner": owner,
                        "name": name,
                        "number": pull_request["number"],
                        "cursor": file_page_info["endCursor"],
                    },
                    token,
                )
                pull_request_files = file_data["repository"]["pullRequest"]["files"]
                add_file_languages(languages, pull_request_files["nodes"])
                file_page_info = pull_request_files["pageInfo"]

        page_info = connection["pageInfo"]
        if not page_info["hasNextPage"]:
            break
        cursor = page_info["endCursor"]

    return languages, merged_pull_requests


def collect_profile(username, token=None):
    user = github_get(f"/users/{username}", token)
    repos = github_get(
        f"/users/{username}/repos?type=owner&sort=updated&per_page=100",
        token,
    )
    owned_repos = [
        repo
        for repo in repos
        if not repo["fork"]
        and repo["owner"]["login"].lower() == username.lower()
    ]

    languages, pull_requests_merged = collect_pr_languages(username, token)

    pull_requests_opened = github_search_count(f"is:pr author:{username}", token)
    external_pull_requests = github_search_count(
        f"is:pr author:{username} -user:{username}", token
    )
    external_pull_requests_merged = github_search_count(
        f"is:pr author:{username} is:merged -user:{username}", token
    )

    return {
        "name": user.get("name") or username,
        "username": username,
        "public_repos": user["public_repos"],
        "followers": user["followers"],
        "stars": sum(repo["stargazers_count"] for repo in owned_repos),
        "pull_requests_opened": pull_requests_opened,
        "pull_requests_merged": pull_requests_merged,
        "external_pull_requests": external_pull_requests,
        "external_pull_requests_merged": external_pull_requests_merged,
        "since": user["created_at"][:4],
        "languages": languages,
    }


def format_number(value):
    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f}m"
    if value >= 1_000:
        return f"{value / 1_000:.1f}k"
    return str(value)


def language_breakdown(profile):
    languages = sorted(
        profile["languages"].items(),
        key=lambda item: item[1],
        reverse=True,
    )
    total = sum(additions for _, additions in languages)
    rows = [
        {
            "language": language,
            "additions": additions,
            "percentage": additions / total * 100 if total else 0.0,
        }
        for language, additions in languages
    ]
    return rows, total


def choose_display_languages(profile, configured_languages):
    rows, total = language_breakdown(profile)

    if total == 0:
        return [("No language data", 1)], 1

    additions_by_language = {
        row["language"]: row["additions"]
        for row in rows
    }

    displayed = []
    if configured_languages:
        for language in configured_languages:
            additions = additions_by_language.get(language)
            if additions is None:
                print(
                    f'Warning: checked language "{language}" has no contribution data; skipping.'
                )
                continue
            displayed.append((language, additions))

    if not displayed:
        displayed = [
            (row["language"], row["additions"])
            for row in rows[:MAX_PROFILE_LANGUAGES]
        ]

    displayed_total = sum(additions for _, additions in displayed)
    other_size = total - displayed_total
    if other_size > 0:
        displayed.append(("Other", other_size))

    return displayed, total


def svg_shell(body, title, description, width=495, height=195):
    return f'''<svg width="{width}" height="{height}" viewBox="0 0 {width} {height}" fill="none" xmlns="http://www.w3.org/2000/svg" role="img" aria-labelledby="title desc">
  <title id="title">{escape(title)}</title>
  <desc id="desc">{escape(description)}</desc>
  <defs>
    <linearGradient id="card" x1="0" y1="0" x2="{width}" y2="{height}" gradientUnits="userSpaceOnUse">
      <stop stop-color="#0B1020"/>
      <stop offset="1" stop-color="#172554"/>
    </linearGradient>
    <linearGradient id="line" x1="28" y1="0" x2="360" y2="0" gradientUnits="userSpaceOnUse">
      <stop stop-color="#2DD4BF"/>
      <stop offset="0.55" stop-color="#58A6FF"/>
      <stop offset="1" stop-color="#A78BFA"/>
    </linearGradient>
  </defs>
  <rect x="1" y="1" width="{width - 2}" height="{height - 2}" rx="15" fill="url(#card)" stroke="#334155" stroke-width="2"/>
  {body}
</svg>
'''


def render_stats(profile):
    stats = [
        ("REPOSITORIES", profile["public_repos"]),
        ("STARS EARNED", profile["stars"]),
        ("PRS OPENED", profile["pull_requests_opened"]),
        ("PRS MERGED", profile["pull_requests_merged"]),
        ("EXTERNAL PRS", profile["external_pull_requests"]),
        ("EXTERNAL MERGED", profile["external_pull_requests_merged"]),
    ]
    stat_blocks = []
    for index, (label, value) in enumerate(stats):
        column = index % 3
        row = index // 3
        x = 30 + column * 153
        y = 91 + row * 58
        stat_blocks.append(
            f'<text x="{x}" y="{y}" fill="#F8FAFC" font-family="-apple-system, BlinkMacSystemFont, Segoe UI, sans-serif" font-size="25" font-weight="700">{format_number(value)}</text>'
            f'<text x="{x}" y="{y + 20}" fill="#94A3B8" font-family="ui-monospace, SFMono-Regular, Menlo, Consolas, monospace" font-size="9" font-weight="600" letter-spacing="1">{label}</text>'
        )

    body = f'''
  <text x="28" y="37" fill="#F8FAFC" font-family="-apple-system, BlinkMacSystemFont, Segoe UI, sans-serif" font-size="18" font-weight="700">GitHub signals</text>
  <text x="467" y="36" text-anchor="end" fill="#64748B" font-family="ui-monospace, SFMono-Regular, Menlo, Consolas, monospace" font-size="11">since {profile['since']}</text>
  <rect x="28" y="52" width="326" height="3" rx="1.5" fill="url(#line)"/>
  {''.join(stat_blocks)}'''
    return svg_shell(
        body,
        f"{profile['name']}'s GitHub statistics",
        "Public repositories, stars, pull requests opened and merged, including contributions to repositories owned by others",
    )


def render_languages(profile, configured_languages):
    displayed_languages, total = choose_display_languages(
        profile,
        configured_languages,
    )

    segments = []
    labels = []
    offset = 28.0
    bar_width = 439.0

    for index, (language, size) in enumerate(displayed_languages):
        percentage = size / total
        width = bar_width * percentage
        color = LANGUAGE_COLORS.get(language, "#94A3B8")
        segments.append(
            f'<rect x="{offset:.2f}" y="58" width="{width:.2f}" height="10" fill="{color}"/>'
        )
        offset += width

        column = index % 2
        row = index // 2
        x = 30 + column * 225
        y = 98 + row * 34
        labels.append(
            f'<circle cx="{x + 5}" cy="{y - 4}" r="5" fill="{color}"/>'
            f'<text x="{x + 18}" y="{y}" fill="#CBD5E1" font-family="-apple-system, BlinkMacSystemFont, Segoe UI, sans-serif" font-size="12" font-weight="600">{escape(language)}</text>'
            f'<text x="{x + 190}" y="{y}" text-anchor="end" fill="#64748B" font-family="ui-monospace, SFMono-Regular, Menlo, Consolas, monospace" font-size="11">{percentage * 100:.1f}%</text>'
        )

    body = f'''
  <text x="28" y="37" fill="#F8FAFC" font-family="-apple-system, BlinkMacSystemFont, Segoe UI, sans-serif" font-size="18" font-weight="700">Contribution footprint</text>
  <text x="467" y="36" text-anchor="end" fill="#64748B" font-family="ui-monospace, SFMono-Regular, Menlo, Consolas, monospace" font-size="11">merged pull requests</text>
  <clipPath id="bar"><rect x="28" y="58" width="439" height="10" rx="5"/></clipPath>
  <g clip-path="url(#bar)">{''.join(segments)}</g>
  {''.join(labels)}'''
    return svg_shell(
        body,
        f"{profile['name']}'s contribution languages",
        "Language distribution across additions in merged pull requests",
    )


def render_language_report(profile):
    rows, total = language_breakdown(profile)
    lines = [
        "# Contribution language report",
        "",
        f"Source-code additions from merged pull requests authored by [`@{profile['username']}`](https://github.com/{profile['username']}).",
        "",
        f"- Merged pull requests: **{profile['pull_requests_merged']:,}**",
        f"- Total source-code additions: **{total:,} lines**",
        "",
        "| Language | Added lines | Share |",
        "| --- | ---: | ---: |",
    ]

    if rows:
        for row in rows:
            lines.append(
                f"| {row['language']} | {row['additions']:,} | {row['percentage']:.2f}% |"
            )
        lines.append(f"| **Total** | **{total:,}** | **100.00%** |")
    else:
        lines.append("| No language data | 0 | 0.00% |")

    lines.extend(
        [
            "",
            "> Generated automatically by `.github/workflows/profile-cards.yml`. "
            "Only file extensions mapped as source-code languages are counted; documentation and configuration files are ignored.",
            "",
        ]
    )
    return "\n".join(lines)


def render_language_json(profile):
    rows, total = language_breakdown(profile)
    payload = {
        "username": profile["username"],
        "scope": "source-code additions in merged pull requests",
        "merged_pull_requests": profile["pull_requests_merged"],
        "total_additions": total,
        "languages": [
            {
                "language": row["language"],
                "additions": row["additions"],
                "percentage": round(row["percentage"], 4),
            }
            for row in rows
        ],
    }
    return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"


def write_if_changed(path, content):
    if path.exists() and path.read_text(encoding="utf-8") == content:
        print(f"Unchanged: {path}")
        return False

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    print(f"Updated: {path}")
    return True


def main():
    parser = argparse.ArgumentParser(
        description="Generate self-hosted profile cards and contribution reports."
    )
    parser.add_argument("--username", required=True)
    parser.add_argument("--output-dir", default="profile")
    parser.add_argument(
        "--language-config",
        default=".github/profile-languages.md",
        help="Markdown task-list file controlling languages shown on the profile card.",
    )
    args = parser.parse_args()

    token = os.getenv("GITHUB_TOKEN")
    profile = collect_profile(args.username, token)
    configured_languages = load_display_languages(args.language_config)
    output_dir = Path(args.output_dir)

    write_if_changed(output_dir / "stats.svg", render_stats(profile))
    write_if_changed(
        output_dir / "top-langs.svg",
        render_languages(profile, configured_languages),
    )
    write_if_changed(
        output_dir / "contribution-languages.md",
        render_language_report(profile),
    )
    write_if_changed(
        output_dir / "contribution-languages.json",
        render_language_json(profile),
    )


if __name__ == "__main__":
    main()
