"""Read-only Jira Cloud integration. This module never writes to Jira."""
import requests
from requests.auth import HTTPBasicAuth
from config import JIRA_BASE_URL, JIRA_EMAIL, JIRA_API_TOKEN, JIRA_PROJECT_KEY, validate_jira_config


def get_jira_auth():
    validate_jira_config()
    return HTTPBasicAuth(JIRA_EMAIL, JIRA_API_TOKEN)


def extract_adf_text(description):
    chunks = []
    def walk(node):
        if isinstance(node, dict):
            if node.get("type") == "text":
                chunks.append(node.get("text", ""))
            elif node.get("type") in {"hardBreak"}:
                chunks.append("\n")
            for child in node.get("content", []) or []:
                walk(child)
        elif isinstance(node, list):
            for child in node:
                walk(child)
    walk(description)
    return " ".join(" ".join(chunks).split())


def extract_issue_links(issue_links):
    result = []
    for link in issue_links or []:
        kind = link.get("type", {})
        for direction, field, relationship_field in (
            ("OUTWARD", "outwardIssue", "outward"),
            ("INWARD", "inwardIssue", "inward"),
        ):
            linked = link.get(field)
            if linked:
                result.append({"linked_issue_key": linked.get("key"),
                    "link_type": kind.get("name", ""), "direction": direction,
                    "relationship": kind.get(relationship_field, "")})
    return result


def fetch_all_jira_issues():
    validate_jira_config()
    url = f"{JIRA_BASE_URL.rstrip('/')}/rest/api/3/search/jql"
    fields = ["summary", "description", "issuetype", "status", "priority", "issuelinks",
              "parent", "labels", "created", "updated"]
    all_issues, token, seen_tokens = [], None, set()
    while True:
        payload = {"jql": f'project = "{JIRA_PROJECT_KEY}" ORDER BY key ASC',
                   "maxResults": 100, "fields": fields}
        if token:
            payload["nextPageToken"] = token
        response = requests.post(url, json=payload, headers={"Accept": "application/json"},
                                 auth=get_jira_auth(), timeout=60)
        response.raise_for_status()
        data = response.json()
        all_issues.extend(data.get("issues", []))
        next_token = data.get("nextPageToken")
        if not next_token:
            break
        if next_token in seen_tokens:
            raise RuntimeError("Jira pagination returned a repeated nextPageToken.")
        seen_tokens.add(next_token)
        token = next_token
    keys = [x.get("key") for x in all_issues]
    if len(keys) != len(set(keys)):
        raise ValueError("Jira returned duplicate issue keys across pages.")
    return all_issues


def process_jira_issues(raw_issues):
    processed = []
    for issue in raw_issues:
        fields = issue.get("fields", {})
        parent = fields.get("parent") or {}
        processed.append({"issue_key": issue.get("key"), "summary": fields.get("summary", ""),
            "issue_type": (fields.get("issuetype") or {}).get("name", ""),
            "description": extract_adf_text(fields.get("description")),
            "priority": (fields.get("priority") or {}).get("name"),
            "status": (fields.get("status") or {}).get("name"),
            "parent_epic": parent.get("key"),
            "linked_issues": [x.get("linked_issue_key") for x in extract_issue_links(fields.get("issuelinks")) if x.get("linked_issue_key")],
            "issue_links": extract_issue_links(fields.get("issuelinks")),
            "labels": fields.get("labels", []), "created": fields.get("created"), "updated": fields.get("updated")})
    return processed


def get_project_issues():
    return process_jira_issues(fetch_all_jira_issues())
