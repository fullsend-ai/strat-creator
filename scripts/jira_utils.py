"""Shared Jira API, ADF conversion, and content processing utilities.

Used by both submit.py (standard) and split_submit.py (split submissions).

Environment variables:
    JIRA_SERVER  Jira server URL (e.g. https://mysite.atlassian.net)
    JIRA_USER    Jira username/email
    JIRA_TOKEN   Jira API token
"""

import base64
import collections
import hashlib
import json
import os
import re
import ssl
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

import type_registry  # sibling module: scripts/ is on sys.path wherever jira_utils is
from strat_side_effects import UncertainWrite, check_owner, digest, perform

# The work-item type whose values this module reads: the default, rfe-strategy (today's only
# production type). Every _TYPE read below used to
# be a literal here; tests/test_type_registry_pins.py pins the ones that still are.
# For now: one module-wide default; build_jql_from_type and find_processed_rfe_ids take another
# type's descriptor (list-rfe-ids.py --type), the rest follows when a caller needs it.
_TYPE = type_registry.load().get(type_registry.LEGACY_DEFAULT_TYPE)
_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

ssl_ctx = ssl.create_default_context()
try:
    import certifi
    ssl_ctx.load_verify_locations(certifi.where())
except (ImportError, OSError):
    pass


# ─── HTTP Layer ───────────────────────────────────────────────────────────────

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Disable urllib's implicit redirect following.

    Forces redirects to surface as HTTPError so make_request can apply
    _allowed_redirect validation before forwarding credentials.
    """
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_redirect_opener = urllib.request.build_opener(
    _NoRedirect(),
    urllib.request.HTTPSHandler(context=ssl_ctx),
)

_MAX_REDIRECTS = 5


def _allowed_redirect(original_url, redirect_url):
    """Validate that redirect_url is safe to follow with credentials.

    Allows same-origin and *.atlassian.net (Jira Cloud host migration).
    """
    from urllib.parse import urljoin, urlparse
    redirect_resolved = urljoin(original_url, redirect_url)
    orig = urlparse(original_url)
    redir = urlparse(redirect_resolved)
    if redir.scheme != "https":
        return False, redirect_resolved
    orig_host = orig.netloc.lower()
    redir_host = redir.netloc.lower()
    if orig_host == redir_host:
        return True, redirect_resolved
    if redir_host.endswith(".atlassian.net"):
        return True, redirect_resolved
    return False, redirect_resolved


def make_request(url, user, token, body=None, method=None,
                 _redirect_count=0):
    """HTTP request with Basic Auth. Returns parsed JSON or None for 204."""
    credentials = base64.b64encode(f"{user}:{token}".encode()).decode()
    headers = {
        "Authorization": f"Basic {credentials}",
        "Accept": "application/json",
    }
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with _redirect_opener.open(req, timeout=60) as resp:
            if resp.status == 204:
                return None
            resp_body = resp.read()
            if not resp_body:
                return None
            return json.loads(resp_body)
    except urllib.error.HTTPError as e:
        if e.code in (301, 302, 303, 307, 308):
            redirect_url = e.headers.get("Location")
            if redirect_url:
                if _redirect_count >= _MAX_REDIRECTS:
                    e.close()
                    raise RuntimeError(
                        f"Too many redirects (>{_MAX_REDIRECTS})")
                same, resolved = _allowed_redirect(url, redirect_url)
                if not same:
                    e.close()
                    raise RuntimeError(
                        f"Redirect to disallowed origin: {resolved}")
                e.close()
                return make_request(resolved, user, token, body, method,
                                    _redirect_count=_redirect_count + 1)
        raise


def api_call(server, path, user, token, body=None, method=None):
    """Build full URL and call make_request."""
    url = f"{server.rstrip('/')}/rest/api/3{path}"
    return make_request(url, user, token, body, method)


def api_call_with_retry(server, path, user, token, body=None, method=None,
                        max_retries=3):
    """Retry reads only; writes must reconcile a possibly committed request.

    POST search is a read. Even a transient write error can arrive after Jira
    commits, so an HTTP retry must not silently repeat that mutation.
    """
    actual_method = method or ("POST" if body is not None else "GET")
    if actual_method not in ("GET", "HEAD") and path != "/search/jql":
        return api_call(server, path, user, token, body, method)
    last_error = None
    for attempt in range(max_retries):
        try:
            return api_call(server, path, user, token, body, method)
        except urllib.error.HTTPError as e:
            if e.code == 429:
                retry_after = int(e.headers.get("Retry-After", 1))
                wait = max(retry_after, 1)
                print(f"  Rate limited, waiting {wait}s...", file=sys.stderr)
                time.sleep(wait)
                last_error = e
                continue
            if e.code in (502, 503, 504):
                wait = 4 ** attempt  # 1, 4, 16
                print(f"  HTTP {e.code}, retrying in {wait}s...",
                      file=sys.stderr)
                time.sleep(wait)
                last_error = e
                continue
            error_body = e.read().decode("utf-8", errors="replace")
            print(f"HTTP {e.code}: {error_body}", file=sys.stderr)
            e.error_body = error_body
            raise
        except urllib.error.URLError as e:
            wait = 4 ** attempt
            print(f"  Network error: {e.reason}, retrying in {wait}s...",
                  file=sys.stderr)
            time.sleep(wait)
            last_error = e
    raise last_error


def require_env():
    """Read and validate Jira env vars. Returns (server, user, token)."""
    server = os.environ.get("JIRA_SERVER")
    user = os.environ.get("JIRA_USER")
    token = os.environ.get("JIRA_TOKEN")
    return server, user, token


# ─── Jira Operations ─────────────────────────────────────────────────────────

def search_issues(server, user, token, jql, fields=None, max_results=50):
    """Search Jira issues using JQL via /rest/api/3/search/jql.

    Uses nextPageToken pagination (the startAt-based /search endpoint
    was removed by Atlassian in 2026).
    """
    if fields is None:
        fields = ["key"]
    all_issues = []
    next_page_token = None
    while True:
        body = {
            "jql": jql,
            "maxResults": min(max_results, 100),
            "fields": fields,
        }
        if next_page_token:
            body["nextPageToken"] = next_page_token
        data = api_call_with_retry(server, "/search/jql", user, token,
                                   body=body)
        issues = data.get("issues", [])
        all_issues.extend(issues)
        next_page_token = data.get("nextPageToken")
        if not next_page_token:
            break
    return all_issues


def query_label_counts(server, user, token, labels):
    """Count Jira issues per label. Returns {label: count} dict."""
    counts = {}
    for label in labels:
        jql = f'labels = "{label}"'
        issues = search_issues(server, user, token, jql, fields=["key"])
        counts[label] = len(issues)
    return counts


DEFAULT_TARGET_VERSION_FIELD = "10855"
_target_version_field_default = None


def target_version_field(jql_cfg=None):
    """The Jira custom field id (``customfield_<N>``) holding an issue's Target Versions.

    ``jql_cfg`` is a settings file's ``jql`` block; its ``target_version_field`` (a number, the
    part after ``customfield_``) names the field, default 10855. With no block, the default
    type's settings file is read (once), which is what the clone, create and freshness code
    use: they are not tied to one settings file. A missing settings file means the default.

    The field must be a multi-version picker (an array of version objects). Freshness and
    history protection (``strat_freshness.rfe_fields``, ``strat_history``) read the default
    type's field only, so a per-type ``target_version_field`` that differs from the default
    would not be covered by them; both shipped types resolve 10855.
    """
    global _target_version_field_default
    if jql_cfg is None:
        if _target_version_field_default is None:
            import yaml
            try:
                with open(os.path.join(type_registry.PLUGIN_ROOT, _TYPE.get("discovery.settings"))) as f:
                    cfg = (yaml.safe_load(f) or {}).get("jql") or {}
            except OSError:
                cfg = {}
            _target_version_field_default = target_version_field(cfg)
        return _target_version_field_default
    field = str(jql_cfg.get("target_version_field", DEFAULT_TARGET_VERSION_FIELD)).strip()
    field = field.removeprefix("customfield_")
    if not field.isdigit():
        raise ValueError(f"jql.target_version_field must be a Jira custom field number, got {field!r}")
    return f"customfield_{field}"


def build_jql_from_config(config_path):
    """Build a JQL query string from pipeline-settings.yaml."""
    import yaml
    with open(config_path) as f:
        cfg = yaml.safe_load(f)
    jql_cfg = cfg.get("jql", {})
    project = jql_cfg.get("project", _TYPE.get("inputs.0.jira.project"))
    issue_type = jql_cfg.get("issue_type")  # a project two types share (RHAISTRAT: Features, Initiatives)
    required = jql_cfg.get("required_labels", [])
    target_versions = jql_cfg.get("target_versions", [])
    version_field = target_version_field(jql_cfg)
    quality = jql_cfg.get("quality_labels", [])
    excluded_labels = jql_cfg.get("excluded_labels", [])
    excluded = jql_cfg.get("excluded_statuses", [])
    order = jql_cfg.get("order_by", "key ASC")

    clauses = [f'project = {project}']
    if issue_type:
        clauses.append(f'issuetype = "{issue_type}"')
    label_clause = " OR ".join(f'labels = "{label}"' for label in required)
    # Release scope by Target Version, OR'd with the labels. `target_versions` (a static list) is
    # the narrowing override: it wins and yields `in (...)`. Otherwise a settings file that names
    # `target_version_field` accepts any issue with a Target Version set: no version name is ever
    # quoted, so a Jira rename cannot drop issues. A file without the key has no version clause.
    version_clause = ""
    cf = version_field.removeprefix("customfield_")
    if target_versions:
        versions_csv = ", ".join(f'"{v}"' for v in target_versions)
        version_clause = f'cf[{cf}] in ({versions_csv})'
    elif "target_version_field" in jql_cfg:
        version_clause = f'cf[{cf}] is not EMPTY'
    if label_clause and version_clause:
        clauses.append(f'({label_clause} OR {version_clause})')
    elif label_clause:
        if len(required) > 1:
            clauses.append(f'({label_clause})')
        else:
            clauses.append(label_clause)
    elif version_clause:
        clauses.append(version_clause)
    if quality:
        quality_clause = " OR ".join(f'labels = "{label}"' for label in quality)
        clauses.append(f'({quality_clause})')
    if excluded_labels:
        labels_csv = ", ".join(f'"{label}"' for label in excluded_labels)
        clauses.append(f'(labels NOT IN ({labels_csv}) OR labels IS EMPTY)')
    if excluded:
        status_clause = ", ".join(f'"{s}"' for s in excluded)
        clauses.append(f'status NOT IN ({status_clause})')

    jql = " AND ".join(clauses)
    if order:
        jql += f" ORDER BY {order}"
    return jql


def build_jql_from_type(descriptor=None):
    """The intake JQL of ``descriptor`` (default rfe-strategy), from the settings file its
    ``discovery.settings`` names."""
    d = descriptor or _TYPE
    return build_jql_from_config(os.path.join(_REPO, d.get("discovery.settings")))


def _linked_input_key(link, desc=None):
    """The input-side key on one issue link of the descriptor's relation type, else None.

    Both link directions are searched (inputs[0].relation.direction is advisory; the live data
    has links created from either side). ``desc`` is the work type, default rfe-strategy.
    """
    d = desc or _TYPE
    if link.get("type", {}).get("name") != d.get("inputs.0.relation.link_type"):
        return None
    prefix = d.get("inputs.0.jira.key_prefixes.0")
    for side in ("outwardIssue", "inwardIssue"):
        key = (link.get(side) or {}).get("key", "")
        if key.startswith(prefix):
            return key
    return None


def foreign_issue_types(desc=None):
    """Issue types other registered types write under this type's key prefix (RHAISTRAT
    Initiatives beside rfe-strategy's Features): such an issue is never this type's strategy,
    even when a person links it to an input with Cloners."""
    d = desc or _TYPE
    return {o.get("identity.jira.issue_type", None) for o in type_registry.load()
            if o.name != d.name and d.write_prefix in o.key_prefixes} - {None}


def _linked_input_keys(issues, desc=None):
    foreign = foreign_issue_types(desc)
    for issue in issues:
        if (issue.get("fields", {}).get("issuetype") or {}).get("name") in foreign:
            continue
        for link in issue.get("fields", {}).get("issuelinks", []):
            key = _linked_input_key(link, desc)
            if key:
                yield key


def _extract_rfe_keys_from_issues(issues, desc=None):
    """Input (source) keys linked from a list of this type's issues."""
    return set(_linked_input_keys(issues, desc))


def _count_rfe_clones_from_issues(issues, desc=None):
    """Count this type's issues per input key, one per relation link."""
    return collections.Counter(_linked_input_keys(issues, desc))


HUMAN_SIGN_OFF_LABEL = "strat-creator-human-sign-off"


def _label_names(fields):
    return {label.get("name", label) if isinstance(label, dict) else label
            for label in fields.get("labels") or []}


PROVENANCE_LABEL = "strat-creator-auto-created"
CLONE_MARKER_PREFIX = "strat-creator-clone-"


def pipeline_made(labels):
    """True when ``labels`` show the pipeline created the clone (provenance label or clone marker
    label). The one provenance rule batch discovery, the host's expected create skip and
    strategy-create Path A all apply."""
    return any(label == PROVENANCE_LABEL or label.startswith(CLONE_MARKER_PREFIX)
               for label in _label_names({"labels": labels}))


def _pipeline_made(issue):
    return pipeline_made(issue.get("fields", {}).get("labels"))


def _split_invalidated_clones(issues, desc=None, inputs=None):
    """(live, invalidated, contradictory) by create_clone's own clone_invalidated() predicate.

    Only an issue that links an input (one of ``inputs``, when given) is classified; any
    other issue stays live. A contradictory clone (resolution on a non-terminal status, or
    the field missing) is neither live nor invalidated: it is returned, with the input keys it
    links, as ``(issue, input_keys, message)`` so the caller can quarantine those inputs
    instead of halting discovery for every ticket.
    """
    foreign = foreign_issue_types(desc)
    live, invalidated, contradictory = [], [], []
    for issue in issues:
        fields = issue.get("fields", {})
        linked = set() if (fields.get("issuetype") or {}).get("name") in foreign else {
            key for link in fields.get("issuelinks", []) if (key := _linked_input_key(link, desc))}
        if not linked or (inputs is not None and not linked & inputs):
            live.append(issue)
            continue
        try:
            invalid = clone_invalidated(issue["key"], fields)
        except UncertainWrite as error:
            contradictory.append((issue, linked, str(error)))
            continue
        (invalidated if invalid else live).append(issue)
    return live, invalidated, contradictory


def _warn_contradictory(contradictory):
    for issue, linked, message in contradictory:
        print(f"WARNING: {message}; RFE {', '.join(sorted(linked))} stays excluded until {issue['key']} is "
              "reconciled", file=sys.stderr)


_CLONE_FIELDS = ["issuelinks", "issuetype", "status", "resolution", "labels"]


def _refresh_clone_candidates(server, user, token, excluded, open_issues, labeled,
                              excluded_statuses, skip_labels, desc=None):
    """Live-read the searched clones that link an RFE the search index would exclude.

    Returns ``(excluded, open_issues, labeled)`` with each such clone's searched copy replaced by
    its live one, filed by its live status (``excluded_statuses`` or not) and live skip labels.
    A clone the live GET does not find (404: deleted, still in a stale index) is dropped. The
    other clones cannot change an exclusion, so they keep their search copy; this bounds the GETs.
    A live clone can link an RFE its searched copy did not, so the RFE set grows with the live
    links and the skipped candidates are revisited until no new clone becomes relevant.
    """
    live, gone = {}, set()
    statuses, skip = set(excluded_statuses), set(skip_labels or [])

    def searched(batch):
        return [issue for issue in batch if issue["key"] not in live and issue["key"] not in gone]

    def status(issue):
        return (issue["fields"].get("status") or {}).get("name")

    def filed():
        # A live copy without a status files as open, where clone_invalidated quarantines it.
        return (searched(excluded) + [issue for issue in live.values() if status(issue) in statuses],
                searched(open_issues) + [issue for issue in live.values() if status(issue) not in statuses],
                searched(labeled) + [issue for issue in live.values() if _label_names(issue["fields"]) & skip])

    rfes = _extract_rfe_keys_from_issues([*labeled, *excluded], desc)
    while True:
        fetched = False
        for issue in [*excluded, *open_issues, *labeled]:
            key = issue["key"]
            if key in live or key in gone or not _extract_rfe_keys_from_issues([issue], desc) & rfes:
                continue
            fetched = True
            try:
                live[key] = {"key": key, "fields": get_issue(server, user, token, key, fields=_CLONE_FIELDS)["fields"]}
            except urllib.error.HTTPError as error:
                if error.code != 404:
                    raise
                gone.add(key)
        if not fetched:
            break
        # Live links and labels can bring in RFEs the searched copies did not; the set only grows.
        now_excluded, _, now_labeled = filed()
        rfes |= _extract_rfe_keys_from_issues([*now_labeled, *now_excluded], desc)
    return filed()


def find_processed_rfe_ids(server, user, token, skip_labels,
                           excluded_strat_statuses=None,
                           strat_project=None, desc=None):
    """Find RHAIRFE IDs that should be excluded from batching.

    Excludes RFEs whose RHAISTRAT clones either:
    - Have any of the skip labels (already processed by pipeline)
    - Are in an active/completed status (being worked on or done)

    Override: if an excluded RFE has exactly one open RHAISTRAT clone
    that has no skip labels and is not in an excluded status, the RFE
    is un-excluded so the replacement clone can be processed. This
    handles the case where an old clone was closed/rejected and a new
    one was created as a replacement.

    Invalidated: a clone a person closed (create_clone's clone_invalidated:
    Closed/Resolved, or a resolution) excludes its RFE only while something
    else does. With no live excluded-status clone, no skip-labeled clone, no
    human-signed-off clone and no open clone, the RFE is un-excluded so the
    next create builds a replacement even when the closed clone is still
    linked. Unresolved active clones (In Progress, Review, Release Pending)
    still exclude. A contradictory clone (resolution on a non-terminal
    status, e.g. a shipped Release Pending + Done STRAT) never halts discovery: its
    RFE stays excluded, even beside an open replacement, and a warning naming the clone
    goes to stderr. Excluded-status and open clones are both checked.

    The release applies only when every invalidated clone that excludes the RFE was
    created by the pipeline (the ``strat-creator-auto-created`` label or a
    ``strat-creator-clone-*`` marker label); legacy or manually created closed STRATs
    keep excluding their RFE.

    Live state: with excluded statuses, the searches only nominate candidates, as in create_clone.
    Every clone that links an RFE the search index would exclude is read with a live GET. Its live
    status, resolution, labels and links drive the decision, so a recently closed clone still
    indexed as active does not keep its RFE excluded. A key the GET reports as 404 (still in a
    stale index) is ignored.

    ``desc`` is the work type (default rfe-strategy): ``strat_project`` defaults to its
    identity.jira.project and its inputs[0].relation is the link walked. A ``self`` relation (the
    strategy lives on the input ticket) has no link to walk: processed is every input-project issue
    that carries a skip label, from one search.
    For now: clones and self only; any other relation is refused before Jira is queried, until
    that type's "already processed" rule is decided.
    """
    d = desc or _TYPE
    if d.get("inputs.0.relation.kind") == "self":
        # For now: skip labels only, no status clause (excluded_strat_statuses is empty in
        # config/initiative-settings.yaml); add one when a self type sets statuses.
        if not skip_labels:
            return set()
        label_clause = " OR ".join(f'labels = "{label}"' for label in skip_labels)
        jql = (f"project = {d.get('inputs.0.jira.project')} AND issuetype = \"{d.get('inputs.0.jira.issue_type')}\""
               f" AND ({label_clause})")
        return {issue["key"] for issue in search_issues(server, user, token, jql, fields=["key"])}
    if d.get("inputs.0.relation.kind") != "clones":
        raise ValueError(f"{d.name}: the already-processed check follows a clones relation, not "
                         f"{d.get('inputs.0.relation.kind')!r}; pass --include-processed")
    strat_project = strat_project or d.get("identity.jira.project")
    processed = set()
    labeled_rfes, live_rfes, invalidated_rfes, signed_off_rfes = set(), set(), set(), set()
    unprovenanced_rfes, quarantined_rfes = set(), set()

    labeled_issues = []
    if skip_labels:
        label_clause = " OR ".join(f'labels = "{label}"' for label in skip_labels)
        jql = f"project = {strat_project} AND ({label_clause})"
        labeled_issues = search_issues(server, user, token, jql,
                                       fields=["issuelinks", "issuetype"])

    if excluded_strat_statuses:
        status_clause = ", ".join(f'"{s}"' for s in excluded_strat_statuses)
        jql = f"project = {strat_project} AND status IN ({status_clause})"
        issues = search_issues(server, user, token, jql, fields=_CLONE_FIELDS)
        open_jql = (f"project = {strat_project} "
                    f"AND status NOT IN ({status_clause})")
        open_issues = search_issues(server, user, token, open_jql, fields=_CLONE_FIELDS)
        # The search index can lag a write (a clone a person just closed still reads active), so,
        # as in create_clone, the searches only nominate candidates: each clone linked to an RFE
        # the index would exclude is read live before the exclusion/release decision.
        issues, open_issues, labeled_issues = _refresh_clone_candidates(
            server, user, token, issues, open_issues, labeled_issues,
            excluded_strat_statuses, skip_labels, d)

    labeled_rfes = _extract_rfe_keys_from_issues(labeled_issues, d)
    processed |= labeled_rfes

    if excluded_strat_statuses:
        live, invalidated, contradictory = _split_invalidated_clones(issues, d)
        # A contradictory clone (e.g. Release Pending + Done, which shipped strategies really are)
        # stops only its RFE: it is kept as live work, so the RFE stays excluded as before.
        _warn_contradictory(contradictory)
        quarantined_rfes |= {key for _, linked, _ in contradictory for key in linked}
        live_rfes = _extract_rfe_keys_from_issues(live, d) | quarantined_rfes
        invalidated_rfes = _extract_rfe_keys_from_issues(invalidated, d)
        # human-sign-off is not a skip label, but it still gates a closed clone (Path A).
        signed_off_rfes = _extract_rfe_keys_from_issues(
            [issue for issue in invalidated
             if HUMAN_SIGN_OFF_LABEL in _label_names(issue.get("fields", {}))], d)
        # Only clones the pipeline made are released; a legacy or manual closed STRAT keeps excluding.
        unprovenanced_rfes = _extract_rfe_keys_from_issues(
            [issue for issue in invalidated if not _pipeline_made(issue)], d)
        processed |= live_rfes | invalidated_rfes

    if excluded_strat_statuses:
        # A closed clone is never the open replacement; a resolved open one is contradictory.
        # Every open clone is classified, not only those of RFEs already in processed, so a lone
        # contradictory open clone is quarantined too.
        open_issues, _, contradictory = _split_invalidated_clones(open_issues, d)
        # A contradictory open clone is not counted, and its RFE stays excluded.
        _warn_contradictory(contradictory)
        quarantined_rfes |= {key for _, linked, _ in contradictory for key in linked}
        open_counts = _count_rfe_clones_from_issues(open_issues, d)

        unlabeled_rfes = set()
        if skip_labels:
            skip_set = set(skip_labels)
            truly_unlabeled = [
                issue for issue in open_issues
                if not (set(
                    label.get("name", label) if isinstance(label, dict) else label
                    for label in issue.get("fields", {}).get("labels", [])
                ) & skip_set)
            ]
            unlabeled_rfes = _extract_rfe_keys_from_issues(
                truly_unlabeled, d)
        else:
            unlabeled_rfes = set(open_counts)

        for rfe_key in unlabeled_rfes:
            if open_counts.get(rfe_key) == 1 and rfe_key in processed:
                processed.discard(rfe_key)

        # Every excluding clone was invalidated by a person and nothing is open: the next
        # create builds the replacement (create_clone neither adopts nor relinks the old one).
        # The pipeline must have made every such clone: Jira holds legacy closed STRATs this
        # pipeline never owned, and creating a replacement for them is hard to undo.
        released = invalidated_rfes - live_rfes - labeled_rfes - signed_off_rfes - unprovenanced_rfes
        for rfe_key in released:
            if not open_counts.get(rfe_key):
                processed.discard(rfe_key)

    # After every replacement override: a contradictory clone from either search keeps its RFE excluded.
    return processed | quarantined_rfes


def get_project_versions(server, user, token, project_key):
    """Return versions for a project, as a list of {"id", "name", ...} dicts."""
    data = api_call_with_retry(server, f"/project/{project_key}", user, token)
    return data.get("versions", [])


def get_issue(server, user, token, key, fields=None):
    """GET /rest/api/3/issue/{key}"""
    path = f"/issue/{key}"
    if fields:
        path += f"?fields={','.join(fields)}"
    return api_call_with_retry(server, path, user, token)


def issue_type_name(key, get=None):
    """The Jira issue type of ``key``, None without Jira credentials: ``TypeRegistry.detect(key,
    issue_type=...)`` settles a key prefix two types share with it (RHAISTRAT: Features and
    Initiatives). ``get`` is the caller's ``get_issue``."""
    server, user, token = require_env()
    if not all([server, user, token]):
        return None
    fields = (get or get_issue)(server, user, token, key, fields=["issuetype"]).get("fields") or {}
    return (fields.get("issuetype") or {}).get("name")


def myself(server, user, token):
    """The Jira account these credentials authenticate as (/myself)."""
    return make_request(f"{server.rstrip('/')}/rest/api/2/myself", user, token)


def get_comments(server, user, token, issue_key):
    """GET all comments for an issue, handling pagination."""
    comments = []
    start_at = 0
    while True:
        path = f"/issue/{issue_key}/comment?startAt={start_at}&maxResults=100"
        data = api_call_with_retry(server, path, user, token)
        batch = data.get("comments", [])
        comments.extend(batch)
        if start_at + len(batch) >= data.get("total", 0):
            break
        start_at += len(batch)
    return comments


def canonical_adf(value):
    """Ignore server-generated IDs/defaults, retaining content and meaningful attrs.

    Links, heading levels, code languages, marks and nondefault table spans are
    part of identity. Plain-text equality would silently lose those distinctions.
    """
    if isinstance(value, list):
        items = [canonical_adf(item) for item in value]
        # Jira strips empty text nodes on storage (an empty table cell is
        # written as a paragraph with a lone empty text node and comes back
        # as a paragraph with no content); drop them so a landed write still
        # verifies instead of raising UncertainWrite on every push.
        items = [item for item in items
                 if not (isinstance(item, dict) and item.get("type") == "text"
                         and item.get("text") == "")]
        merged = []
        for item in items:
            if (merged and isinstance(item, dict) and item.get("type") == "text"
                    and isinstance(merged[-1], dict) and merged[-1].get("type") == "text"
                    and {k: v for k, v in item.items() if k != "text"}
                    == {k: v for k, v in merged[-1].items() if k != "text"}):
                merged[-1] = {**merged[-1], "text": merged[-1].get("text", "") + item.get("text", "")}
            else:
                merged.append(item)
        return merged
    if not isinstance(value, dict):
        return value
    result = {k: canonical_adf(v) for k, v in value.items() if k != "localId"}
    defaults = {"table": {"layout": "default", "isNumberColumnEnabled": False},
                "tableCell": {"colspan": 1, "rowspan": 1, "colwidth": None},
                "tableHeader": {"colspan": 1, "rowspan": 1, "colwidth": None}}
    if "attrs" in result:
        result["attrs"] = {k: v for k, v in result["attrs"].items()
                           if k not in defaults.get(value.get("type"), {})
                           or v != defaults[value["type"]][k]}
    for field in ("attrs", "marks", "content"):
        if result.get(field) in ({}, []):
            result.pop(field, None)
    if result.get("type") == "doc" and result.get("version", 1) == 1:
        result.pop("version", None)
    if "marks" in result:
        result["marks"] = sorted(result["marks"], key=lambda mark: json.dumps(mark, sort_keys=True))
    return result


def same_jira_value(current, expected):
    if isinstance(expected, dict) and expected.get("type") == "doc":
        return canonical_adf(current) == canonical_adf(expected)
    return current == expected


def find_matching_comment(server, user, token, issue_key, body_adf):
    """Read back one exact comment, without posting or adopting duplicates."""
    matches = [c for c in get_comments(server, user, token, issue_key) if same_jira_value(c.get("body"), body_adf)]
    if len(matches) > 1:
        raise RuntimeError("duplicate matching review comments require reconciliation")
    return matches[0] if matches else None


def add_comment(server, user, token, issue_key, body_adf):
    """Post once per exact body, reconciling visible comments before retry."""
    path = f"/issue/{issue_key}/comment"
    def read():
        return find_matching_comment(server, user, token, issue_key, body_adf)
    return perform(server, "comment", issue_key, body_adf, read,
                   lambda: api_call(server, path, user, token, body={"body": body_adf}),
                   lambda data: check_owner(server, user, token, issue_key, data), slot="review-summary")


CLONE_TERMINAL_STATUSES = frozenset({"Closed", "Resolved"})


def clone_invalidated(key, found):
    """True when a human closed this clone candidate; raise when its state contradicts itself.

    Fails closed when the live GET lacks resolution or status: absent is not unresolved.
    """
    if "resolution" not in found or not isinstance(found.get("status"), dict):
        raise UncertainWrite(f"clone candidate {key}: Jira response lacks resolution or status; reconcile")
    resolved = bool(found["resolution"])
    terminal = found["status"].get("name") in CLONE_TERMINAL_STATUSES
    if resolved and not terminal:
        raise UncertainWrite(f"clone candidate {key}: resolution set but status {found['status'].get('name')!r} "
                             "is not terminal; reconcile")
    return resolved or terminal


def create_clone(server, user, token, source_key, **fields):
    """Create with an atomic searchable marker; recover even before linking.

    A missing search result after pending intent is uncertain, not permission
    to create again. Both marker and Cloners links must resolve uniquely.

    Invalidation is a policy of this deployment's configuration, not a Jira
    workflow fact: a candidate in a terminal status (Closed, Resolved; the
    terminal subset of excluded_strat_statuses in config/pipeline-settings.yaml)
    or with a resolution is a human invalidation, not a lost write.
    create_issue never sets either, so crash recovery only needs an open,
    unresolved clone. An invalidated candidate is neither adopted nor relinked;
    the next create builds a replacement, which later retries resolve to
    uniquely. Active statuses (In Progress, Review, Release Pending) do not
    invalidate. A resolution on a non-terminal status (e.g. a reopen that kept
    its resolution) is contradictory and stops for reconciliation, as does a
    response without the resolution or status field.
    """
    marker = "strat-creator-clone-" + digest({"server": server.rstrip("/"), "source": source_key,
                                           "project": fields["project"]})[:32]
    fields = dict(fields)
    fields["labels"] = sorted(set(fields.get("labels", [])) | {marker})
    foreign = foreign_issue_types()
    closed = {}  # the last read's invalidated candidates, to name one in a reconcile stop

    def read():
        closed.clear()
        linked = get_issue(server, user, token, source_key, fields=["issuelinks"])["fields"].get("issuelinks", [])
        keys = {link.get(side, {}).get("key", "") for link in linked
                if link.get("type", {}).get("name") == "Cloners" for side in ("inwardIssue", "outwardIssue")
                if link.get(side, {}).get("key", "").startswith(fields["project"] + "-")}
        # The search index can lag a write, so it only supplies keys; every candidate's
        # type, status and resolution come from a live GET.
        issues = search_issues(server, user, token, f'project = "{fields["project"]}" AND labels = "{marker}"')
        searched = {issue["key"] for issue in issues} - keys
        keys |= searched
        candidates = {}
        for key in keys:
            try:
                candidates[key] = get_issue(server, user, token, key,
                                            fields=["issuetype", "resolution", "status"])["fields"]
            except urllib.error.HTTPError as error:
                # A deleted issue can still be in a stale search index; it is no clone.
                if error.code == 404 and key in searched:
                    continue
                raise
        # A candidate of another type's issue type (an Initiative) is never this clone.
        candidates = {key: found for key, found in candidates.items()
                      if (found.get("issuetype") or {}).get("name") not in foreign}
        closed.update((key, found) for key, found in candidates.items() if clone_invalidated(key, found))
        keys = set(candidates) - set(closed)
        if len(keys) > 1:
            raise RuntimeError("multiple clone candidates require reconciliation")
        return next(iter(keys)) if keys else None
    try:
        return perform(server, "clone", source_key, fields, read,
                       lambda: create_issue(server, user, token, **fields),
                       lambda data: check_owner(server, user, token, source_key, data), slot=fields["project"])
    except UncertainWrite as error:
        previous = error.previous
        if previous not in closed:
            raise
        # Same stop, but the write is visible: a person closed this run's verified clone.
        state = f"status {closed[previous]['status'].get('name')!r}, resolution " + repr(
            (closed[previous]["resolution"] or {}).get("name"))
        raise UncertainWrite(f"clone {source_key}: previously verified clone {previous} was closed by a "
                             f"human ({state}); reconcile before repeating", previous=previous) from error


def create_issue(server, user, token, project, issue_type, summary,
                 description_adf, priority, labels=None, components=None,
                 fix_versions=None, affects_versions=None, target_versions=None,
                 parent_key=None):
    """POST /rest/api/3/issue — returns the created issue key."""
    body = {
        "fields": {
            "project": {"key": project},
            "issuetype": {"name": issue_type},
            "summary": summary,
            "description": description_adf,
            "priority": {"name": priority},
            "assignee": None,
        }
    }
    if labels:
        body["fields"]["labels"] = labels
    if components:
        body["fields"]["components"] = [{"name": c} for c in components]
    if fix_versions:
        body["fields"]["fixVersions"] = [{"name": v} for v in fix_versions]
    if affects_versions:
        body["fields"]["versions"] = [{"name": v} for v in affects_versions]
    if target_versions:
        # Accept version references as dicts ({"id": ...} / {"name": ...}) or
        # plain name strings.
        body["fields"][target_version_field()] = [
            v if isinstance(v, dict) else {"name": v} for v in target_versions]
    if parent_key:
        body["fields"]["parent"] = {"key": parent_key}
    result = api_call_with_retry(server, "/issue", user, token, body=body)
    return result["key"]


def update_issue(server, user, token, issue_key, summary, description_adf):
    """PUT to update an existing issue's summary and description."""
    set_fields_verified(server, user, token, issue_key, {"summary": summary, "description": description_adf})


def update_summary(server, user, token, issue_key, summary):
    """PUT to update only an issue's summary field."""
    set_fields_verified(server, user, token, issue_key, {"summary": summary})


def add_labels(server, user, token, issue_key, labels):
    """Add labels to an existing issue without removing existing ones."""
    body = {
        "update": {
            "labels": [{"add": label} for label in labels]
        }
    }
    path = f"/issue/{issue_key}"
    _label_write(server, user, token, issue_key, labels, body, path, adding=True)


def remove_labels(server, user, token, issue_key, labels):
    """Remove labels from an existing issue without affecting other labels."""
    body = {
        "update": {
            "labels": [{"remove": label} for label in labels]
        }
    }
    path = f"/issue/{issue_key}"
    _label_write(server, user, token, issue_key, labels, body, path, adding=False)


def _label_write(server, user, token, key, labels, body, path, adding):
    def read():
        current = set(get_issue(server, user, token, key, fields=["labels"])["fields"].get("labels", []))
        done = set(labels) <= current if adding else not set(labels) & current
        return True if done else None
    perform(server, "add-labels" if adding else "remove-labels", key, sorted(labels), read,
            lambda: api_call(server, path, user, token, body=body, method="PUT"),
            lambda data: check_owner(server, user, token, key, data))


def set_fields_verified(server, user, token, key, fields):
    """Reconcile field replacement, halting if a pending write was overwritten."""
    def read():
        current = get_issue(server, user, token, key, fields=list(fields))["fields"]
        return True if all(same_jira_value(current.get(k), v) for k, v in fields.items()) else None
    return perform(server, "fields", key, fields, read,
                   lambda: api_call(server, f"/issue/{key}", user, token, body={"fields": fields}, method="PUT"),
                   lambda data: check_owner(server, user, token, key, data))


def create_issue_link(server, user, token, type_name, inward_key, outward_key):
    """POST /rest/api/3/issueLink"""
    body = {
        "type": {"name": type_name},
        "inwardIssue": {"key": inward_key},
        "outwardIssue": {"key": outward_key},
    }
    def read():
        links = get_issue(server, user, token, inward_key, fields=["issuelinks"])["fields"].get("issuelinks", [])
        matches = [x for x in links if x.get("type", {}).get("name") == type_name
                   and x.get("outwardIssue", {}).get("key") == outward_key]
        if len(matches) > 1:
            raise RuntimeError("duplicate matching links require reconciliation")
        return True if matches else None
    # Cloners is created before the target has a source link; check the RFE.
    target = outward_key if outward_key.startswith("RHAIRFE-") else inward_key
    perform(server, "link", inward_key, body, read,
            lambda: api_call(server, "/issueLink", user, token, body=body),
            lambda data: check_owner(server, user, token, target, data))


def add_attachment(server, user, token, issue_key, filepath, filename=None,
                   max_retries=3):
    """Reconcile newest named bytes; append revisions without blindly retrying POST."""
    import mimetypes
    if filename is None:
        filename = os.path.basename(filepath)
    boundary = f"----JiraAttachment{int(time.time() * 1000)}"
    with open(filepath, "rb") as f:
        file_data = f.read()
    mime_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: {mime_type}\r\n\r\n"
    ).encode() + file_data + f"\r\n--{boundary}--\r\n".encode()

    url = f"{server.rstrip('/')}/rest/api/3/issue/{issue_key}/attachments"
    credentials = base64.b64encode(f"{user}:{token}".encode()).decode()
    headers = {
        "Authorization": f"Basic {credentials}",
        "Accept": "application/json",
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "X-Atlassian-Token": "no-check",
    }
    def read():
        return find_matching_attachments(server, user, token, issue_key, filename, file_data)
    def write():
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=120, context=ssl_ctx) as resp:
            return json.loads(resp.read())
    return perform(server, "attachment", issue_key,
                   {"filename": filename, "sha256": hashlib.sha256(file_data).hexdigest()}, read, write,
                   lambda data: check_owner(server, user, token, issue_key, data), slot=filename)


def find_matching_attachments(server, user, token, issue_key, filename, file_data):
    """Match the newest named attachment readers use, never an obsolete copy."""
    attachments = get_issue(server, user, token, issue_key, fields=["attachment"])["fields"].get("attachment", [])
    candidates = [attachment for attachment in attachments if attachment.get("filename") == filename]
    if not candidates:
        return None
    latest = max(candidates, key=attachment_sort_key)
    with tempfile.TemporaryDirectory() as temporary:
        local = os.path.join(temporary, "attachment")
        download_attachment(server, user, token, latest["content"], local)
        with open(local, "rb") as stream:
            return [latest] if stream.read() == file_data else None


def _attachment_origin(url):
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("attachment URL must use HTTP(S) without embedded credentials")
    return parsed.scheme, parsed.hostname.lower(), parsed.port or (443 if parsed.scheme == "https" else 80)


def download_attachment(server, user, token, content_url, dest_path):
    """Follow attachment redirects without sending Jira credentials off-origin."""
    jira_origin = _attachment_origin(server)
    credentials = base64.b64encode(f"{user}:{token}".encode()).decode()
    url, require_https = content_url, jira_origin[0] == "https"
    for redirects in range(_MAX_REDIRECTS + 1):
        origin = _attachment_origin(url)
        if require_https and origin[0] != "https":
            raise ValueError("attachment download cannot downgrade HTTPS")
        require_https = require_https or origin[0] == "https"
        headers = {"Accept": "*/*"}
        if origin == jira_origin:
            headers["Authorization"] = f"Basic {credentials}"
        req = urllib.request.Request(url, headers=headers)
        try:
            with _redirect_opener.open(req, timeout=120) as response:
                body = response.read()
            with open(dest_path, "wb") as stream:
                stream.write(body)
            return
        except urllib.error.HTTPError as error:
            if error.code not in (301, 302, 303, 307, 308) or not error.headers.get("Location"):
                raise
            location = error.headers["Location"]
            error.close()
            if redirects == _MAX_REDIRECTS:
                raise RuntimeError("too many attachment redirects") from None
            url = urllib.parse.urljoin(url, location)


def attachment_sort_key(attachment):
    """Return a deterministic key for selecting the newest attachment.

    Callers should use ``max(..., key=attachment_sort_key)``. Jira's
    ``created`` timestamp is authoritative; attachment ID breaks ties, with
    the content URL as a final stable tie-breaker.
    """
    created = str(attachment.get("created") or "")
    raw_id = str(attachment.get("id") or "")
    try:
        id_key = (1, int(raw_id))
    except ValueError:
        id_key = (0, raw_id)
    content_url = str(attachment.get("content") or "")
    return created, id_key, content_url


def delete_attachment(server, user, token, attachment_id, max_retries=3):
    """Delete a Jira attachment.

    Deprecated: the strat-creator pipeline intentionally no longer deletes
    attachments. CI and human-run flows may use credentials without
    attachment-delete permission, so callers should use append-only uploads
    and make readers select the authoritative or newest copy instead.
    """
    url = f"{server.rstrip('/')}/rest/api/3/attachment/{attachment_id}"
    credentials = base64.b64encode(f"{user}:{token}".encode()).decode()
    headers = {
        "Authorization": f"Basic {credentials}",
        "Accept": "application/json",
    }
    last_error = None
    for attempt in range(max_retries):
        try:
            req = urllib.request.Request(url, headers=headers, method="DELETE")
            with urllib.request.urlopen(req, timeout=60, context=ssl_ctx):
                return None
        except urllib.error.HTTPError as e:
            if e.code in (429, 502, 503, 504):
                wait = max(int(e.headers.get("Retry-After", 1)), 4 ** attempt)
                print(f"  HTTP {e.code}, retrying in {wait}s...",
                      file=sys.stderr)
                time.sleep(wait)
                last_error = e
                continue
            raise
        except urllib.error.URLError as e:
            wait = 4 ** attempt
            print(f"  Network error: {e.reason}, retrying in {wait}s...",
                  file=sys.stderr)
            time.sleep(wait)
            last_error = e
    raise last_error


def get_transitions(server, user, token, issue_key):
    """GET available transitions for an issue."""
    path = f"/issue/{issue_key}/transitions"
    data = api_call_with_retry(server, path, user, token)
    return data.get("transitions", [])


def do_transition(server, user, token, issue_key, transition_id, fields=None):
    """POST a transition, optionally setting fields (e.g. resolution)."""
    body = {"transition": {"id": transition_id}}
    if fields:
        body["fields"] = fields
    path = f"/issue/{issue_key}/transitions"
    api_call_with_retry(server, path, user, token, body=body)


# ─── ADF Helpers ──────────────────────────────────────────────────────────────

def _adf_doc(content):
    """Wrap content nodes in an ADF document."""
    return {"type": "doc", "version": 1, "content": content}


def _adf_paragraph(text_nodes):
    """Create an ADF paragraph from text nodes."""
    return {"type": "paragraph", "content": text_nodes}


def _adf_text(text, marks=None):
    """Create an ADF text node, optionally with marks."""
    node = {"type": "text", "text": text}
    if marks:
        node["marks"] = marks
    return node


def _adf_heading(level, text_nodes):
    """Create an ADF heading node."""
    return {"type": "heading", "attrs": {"level": level},
            "content": text_nodes}


def _adf_code_block(text, language=""):
    """Create an ADF codeBlock node."""
    node = {"type": "codeBlock", "content": [_adf_text(text)]}
    if language:
        node["attrs"] = {"language": language}
    return node


def _adf_bullet_list(items):
    """Create an ADF bulletList from a list of content node lists."""
    return {
        "type": "bulletList",
        "content": [
            {"type": "listItem", "content": [_adf_paragraph(nodes)]}
            for nodes in items
        ],
    }


def _adf_ordered_list(items):
    """Create an ADF orderedList from a list of content node lists."""
    return {
        "type": "orderedList",
        "content": [
            {"type": "listItem", "content": [_adf_paragraph(nodes)]}
            for nodes in items
        ],
    }


def _adf_rule():
    """Create an ADF horizontal rule."""
    return {"type": "rule"}


def _adf_table(rows, has_header=True):
    """Create an ADF table from rows of cell text lists.

    Each row is a list of cell strings. If has_header, the first row
    uses tableHeader cells; remaining rows use tableCell.
    """
    adf_rows = []
    for row_idx, cells in enumerate(rows):
        is_header = has_header and row_idx == 0
        cell_type = "tableHeader" if is_header else "tableCell"
        adf_cells = []
        for cell_text in cells:
            adf_cells.append({
                "type": cell_type,
                "content": [_adf_paragraph(_parse_inline(cell_text.strip()))],
            })
        adf_rows.append({"type": "tableRow", "content": adf_cells})
    return {"type": "table", "content": adf_rows}


def _parse_inline(text):
    """Parse inline markdown formatting into ADF text nodes with marks.

    Handles: **bold**, *italic*, ~~strike~~, `code`, [text](url)
    """
    nodes = []
    pattern = re.compile(
        r'(\*\*(?P<bold>.+?)\*\*)'
        r'|(\*(?P<italic>.+?)\*)'
        r'|(~~(?P<strike>.+?)~~)'
        r'|(`(?P<code>[^`]+)`)'
        r'|(\[(?P<link_text>[^\]]*)\]\((?P<link_url>[^)]+)\))'
    )
    pos = 0
    for m in pattern.finditer(text):
        if m.start() > pos:
            nodes.append(_adf_text(text[pos:m.start()]))

        if m.group("bold") is not None:
            nodes.append(_adf_text(m.group("bold"), [{"type": "strong"}]))
        elif m.group("italic") is not None:
            nodes.append(_adf_text(m.group("italic"), [{"type": "em"}]))
        elif m.group("strike") is not None:
            nodes.append(_adf_text(m.group("strike"), [{"type": "strike"}]))
        elif m.group("code") is not None:
            nodes.append(_adf_text(m.group("code"), [{"type": "code"}]))
        elif m.group("link_text") is not None:
            nodes.append(_adf_text(
                m.group("link_text"),
                [{"type": "link",
                  "attrs": {"href": m.group("link_url")}}]
            ))
        pos = m.end()

    if pos < len(text):
        nodes.append(_adf_text(text[pos:]))

    return nodes if nodes else [_adf_text(text)]


def markdown_to_adf(markdown):
    """Convert markdown to Atlassian Document Format.

    Handles: headings, paragraphs, bullet/ordered lists, bold, italic,
    strikethrough, code spans, code blocks, blockquotes, tables,
    horizontal rules, links, and checkboxes (as text).
    """
    lines = markdown.split("\n")
    content = []
    i = 0

    while i < len(lines):
        line = lines[i]

        # Code block
        if line.startswith("```"):
            lang = line[3:].strip()
            code_lines = []
            i += 1
            while i < len(lines) and not lines[i].startswith("```"):
                code_lines.append(lines[i])
                i += 1
            i += 1  # skip closing ```
            content.append(_adf_code_block("\n".join(code_lines), lang))
            continue

        # Heading
        heading_match = re.match(r'^(#{1,6})\s+(.*)', line)
        if heading_match:
            level = len(heading_match.group(1))
            text = heading_match.group(2).strip()
            if text:
                content.append(_adf_heading(level, _parse_inline(text)))
            else:
                content.append(_adf_heading(level, [_adf_text("")]))
            i += 1
            continue

        # Horizontal rule
        if re.match(r'^---+\s*$', line):
            content.append(_adf_rule())
            i += 1
            continue

        # Bullet list
        if re.match(r'^[-*]\s', line) or re.match(r'^- \[[ x]\]\s', line):
            items = []
            while i < len(lines) and (re.match(r'^[-*]\s', lines[i]) or
                                       re.match(r'^- \[[ x]\]\s', lines[i])):
                item_text = re.sub(r'^[-*]\s+', '', lines[i])
                items.append(_parse_inline(item_text))
                i += 1
            content.append(_adf_bullet_list(items))
            continue

        # Ordered list
        if re.match(r'^\d+\.\s', line):
            items = []
            while i < len(lines) and re.match(r'^\d+\.\s', lines[i]):
                item_text = re.sub(r'^\d+\.\s+', '', lines[i])
                items.append(_parse_inline(item_text))
                i += 1
            content.append(_adf_ordered_list(items))
            continue

        # Blockquote
        if line.startswith("> ") or line == ">":
            quote_lines = []
            while i < len(lines) and (lines[i].startswith("> ") or
                                       lines[i] == ">"):
                quote_lines.append(re.sub(r'^>\s?', '', lines[i]))
                i += 1
            quote_md = "\n".join(quote_lines)
            inner = markdown_to_adf(quote_md)
            inner_content = inner.get("content", [])
            has_headings = any(n.get("type") == "heading"
                               for n in inner_content)
            if has_headings:
                # ADF blockquotes cannot contain headings, but panels
                # can. Quoted headings originate from Jira panels that
                # were converted to markdown blockquotes on fetch.
                content.append({
                    "type": "panel",
                    "attrs": {"panelType": "info"},
                    "content": inner_content,
                })
            else:
                content.append({
                    "type": "blockquote",
                    "content": inner_content,
                })
            continue

        # Table
        if re.match(r'^\|.+\|', line):
            table_rows = []
            while i < len(lines) and re.match(r'^\|.+\|', lines[i]):
                row_text = lines[i].strip()
                # Skip separator rows (| --- | --- |)
                if re.match(r'^\|[\s\-:|]+\|$', row_text):
                    i += 1
                    continue
                # Split cells, dropping empty first/last from leading/trailing |
                cells = row_text.split("|")
                cells = [c for c in cells[1:-1]]  # drop empty first/last
                table_rows.append(cells)
                i += 1
            if table_rows:
                content.append(_adf_table(table_rows, has_header=True))
            continue

        # Empty line — skip
        if not line.strip():
            i += 1
            continue

        # Paragraph — accumulate consecutive non-empty, non-special lines
        para_lines = []
        while i < len(lines) and lines[i].strip() and \
                not lines[i].startswith("#") and \
                not lines[i].startswith("```") and \
                not re.match(r'^[-*]\s', lines[i]) and \
                not re.match(r'^\d+\.\s', lines[i]) and \
                not re.match(r'^---+\s*$', lines[i]) and \
                not re.match(r'^\|.+\|', lines[i]):
            para_lines.append(lines[i])
            i += 1
        if para_lines:
            text = " ".join(para_lines)
            content.append(_adf_paragraph(_parse_inline(text)))
        else:
            # Safety net: no branch matched and i was not advanced.
            # Treat the line as a standalone paragraph to prevent
            # infinite loops on any unrecognized line format.
            content.append(_adf_paragraph(_parse_inline(line)))
            i += 1

    return _adf_doc(content) if content else \
        _adf_doc([_adf_paragraph([_adf_text("")])])


def text_to_adf_codeblock(text):
    """Wrap raw text in a single ADF codeBlock — for archival comments."""
    return _adf_doc([_adf_code_block(text)])


def text_to_adf_paragraph(text):
    """Wrap text in a simple ADF paragraph — for short status comments."""
    return _adf_doc([_adf_paragraph([_adf_text(text)])])


def archival_comment_adf(header, markdown_body):
    """Build ADF for an archival comment: header paragraph + codeBlock body."""
    return _adf_doc([
        _adf_paragraph(_parse_inline(header)),
        _adf_code_block(markdown_body),
    ])


# ─── ADF → Markdown ──────────────────────────────────────────────────────────

def adf_to_markdown(node, list_depth=0):
    """Convert Atlassian Document Format (ADF) JSON to markdown."""
    if node is None:
        return ""
    if isinstance(node, str):
        return node

    if isinstance(node, list):
        return "".join(adf_to_markdown(item, list_depth) for item in node)

    if not isinstance(node, dict):
        return ""

    node_type = node.get("type", "")
    content = node.get("content", [])
    attrs = node.get("attrs", {})

    if node_type == "doc":
        return adf_to_markdown(content, list_depth)

    if node_type == "text":
        text = node.get("text", "")
        for mark in node.get("marks", []):
            mark_type = mark.get("type", "")
            if mark_type == "strong":
                text = f"**{text}**"
            elif mark_type == "em":
                text = f"*{text}*"
            elif mark_type == "code":
                text = f"`{text}`"
            elif mark_type == "strike":
                text = f"~~{text}~~"
            elif mark_type == "link":
                href = mark.get("attrs", {}).get("href", "")
                text = f"[{text}]({href})"
        return text

    if node_type == "paragraph":
        inner = adf_to_markdown(content, list_depth)
        return f"{inner}\n\n"

    if node_type == "heading":
        level = attrs.get("level", 1)
        inner = adf_to_markdown(content, list_depth)
        return f"{'#' * level} {inner}\n\n"

    if node_type == "bulletList":
        items = adf_to_markdown(content, list_depth)
        return f"{items}\n" if list_depth == 0 else items

    if node_type == "orderedList":
        result = []
        for idx, item in enumerate(content, 1):
            item_text = adf_to_markdown(
                item.get("content", []), list_depth + 1
            ).strip()
            indent = "  " * list_depth
            result.append(f"{indent}{idx}. {item_text}\n")
        return "".join(result) + ("\n" if list_depth == 0 else "")

    if node_type == "listItem":
        item_parts = []
        for child in content:
            child_type = child.get("type", "")
            if child_type in ("bulletList", "orderedList"):
                item_parts.append(adf_to_markdown(child, list_depth + 1))
            else:
                item_parts.append(
                    adf_to_markdown(child, list_depth).strip()
                )
        indent = "  " * list_depth
        first = item_parts[0] if item_parts else ""
        rest = "".join(item_parts[1:])
        return f"{indent}- {first}\n{rest}"

    if node_type == "codeBlock":
        lang = attrs.get("language", "")
        inner = adf_to_markdown(content, list_depth)
        return f"```{lang}\n{inner}\n```\n\n"

    if node_type == "blockquote":
        inner = adf_to_markdown(content, list_depth)
        lines = inner.strip().split("\n")
        quoted = "\n".join(f"> {line}" for line in lines)
        return f"{quoted}\n\n"

    if node_type == "rule":
        return "---\n\n"

    if node_type == "table":
        rows = []
        for row_node in content:
            if row_node.get("type") == "tableRow":
                cells = []
                for cell in row_node.get("content", []):
                    cell_text = adf_to_markdown(
                        cell.get("content", []), list_depth
                    ).strip()
                    cell_text = cell_text.replace("\n", " ")
                    cells.append(cell_text)
                rows.append(cells)
        if not rows:
            return ""
        col_count = max(len(r) for r in rows)
        lines = []
        for i, row in enumerate(rows):
            row += [""] * (col_count - len(row))
            lines.append("| " + " | ".join(row) + " |")
            if i == 0:
                lines.append("| " + " | ".join(["---"] * col_count) + " |")
        return "\n".join(lines) + "\n\n"

    if node_type in ("mediaSingle", "media"):
        return ""

    if node_type == "hardBreak":
        return "\n"

    if node_type == "inlineCard":
        url = attrs.get("url", "")
        return f"[{url}]({url})" if url else ""

    if node_type == "emoji":
        return attrs.get("text", attrs.get("shortName", ""))

    if node_type == "panel":
        inner = adf_to_markdown(content, list_depth)
        lines = inner.strip().split("\n")
        quoted = "\n".join(f"> {line}" for line in lines)
        return f"{quoted}\n\n"

    if node_type == "expand":
        title = attrs.get("title", "")
        inner = adf_to_markdown(content, list_depth)
        header = f"**{title}**\n\n" if title else ""
        return f"{header}{inner}"

    # Fallback: recurse into content
    return adf_to_markdown(content, list_depth)


# ─── Content Processing ──────────────────────────────────────────────────────

def _bare(pattern):
    """'^(A|B)$' or '^A$' -> 'A|B' / 'A': the alternatives without anchors or group parens."""
    return pattern.strip("^$()")


# A title heading keyed by an input id or one of this type's ids: the input's id grammar
# (schema.task.extra_fields.source_rfe), then this type's local and tracker grammars.
_TITLE_KEY_RE = re.compile(
    r"^#\s+("
    + _bare(_TYPE.get(f"schema.task.extra_fields.{_TYPE.get('inputs.0.source_ref_field')}.pattern"))
    + "|" + _bare(_TYPE.local_id_pattern)
    + "|" + _TYPE.write_prefix + r"\d+"
    + "):"
)


def strip_metadata(markdown):
    """Remove artifact metadata and revision notes from RFE markdown.

    Strips content that should not be pushed to Jira:
    - YAML frontmatter (--- delimited block at start of file)
    - Title headings keyed by an input or strategy id (`# RHAIRFE-NNN:`, `# RHAISTRAT-NNN:`,
      the local forms) — see _TITLE_KEY_RE
      — title is in frontmatter and Jira's summary field
    - Legacy inline metadata lines (now in frontmatter):
      **Jira Key**, **Size**, **Split from**, **Priority**, **Source RFE**
    - Legacy revision notes (now in review files):
      ### Revision Notes sections, > *Review note: ...* blockquotes
    - ALL HTML comments (<!-- ... -->) — these are invisible in Jira's
      rendered view and should never be pushed
    """
    # Strip YAML frontmatter if present
    frontmatter_match = re.match(r'^---\s*\n.*?\n---\s*\n', markdown,
                                 re.DOTALL)
    if frontmatter_match:
        markdown = markdown[frontmatter_match.end():]

    # Strip all HTML comments (invisible in Jira rendered view)
    markdown = re.sub(r'<!--.*?-->', '', markdown, flags=re.DOTALL)

    lines = markdown.split("\n")
    result = []
    in_revision_notes = False

    for line in lines:
        # Skip title heading — duplicates Summary
        if _TITLE_KEY_RE.match(line):
            continue

        # Skip metadata lines (legacy inline format, now in frontmatter)
        if re.match(r'^\*\*(Jira Key|Size|Split from|Priority|'
                    r'Source RFE)\*\*:', line):
            continue

        # Skip review note blockquotes
        if re.match(r'^>\s*\*Review note:', line):
            continue

        # Track revision notes section
        if re.match(r'^###\s+Revision Notes', line):
            in_revision_notes = True
            continue
        if in_revision_notes:
            if re.match(r'^##\s', line):
                in_revision_notes = False
            else:
                continue

        result.append(line)

    # Clean up multiple consecutive blank lines
    cleaned = "\n".join(result)
    cleaned = re.sub(r'\n{3,}', '\n\n', cleaned)
    return cleaned.strip()


def normalize_for_compare(text):
    """Normalize text to ignore ADF-to-markdown conversion artifacts.

    Handles: curly quotes, non-breaking spaces, carriage returns,
    dash/arrow variants, trailing whitespace, emoji, table alignment,
    and other Unicode normalization differences.
    """
    # Unicode normalize (NFC)
    text = unicodedata.normalize("NFC", text)
    # Carriage returns
    text = text.replace("\r", "")
    # Curly quotes -> straight
    text = text.replace("\u2018", "'").replace("\u2019", "'")
    text = text.replace("\u201c", '"').replace("\u201d", '"')
    # Dashes: em dash -> —, en dash -> -  (normalize to ASCII)
    text = text.replace("\u2014", "---").replace("\u2013", "--")
    # Arrows: → -> ->
    text = text.replace("\u2192", "->")
    # Non-breaking space -> regular space
    text = text.replace("\xa0", " ")
    # Collapse multiple spaces to one (table alignment differences)
    text = re.sub(r"  +", " ", text)
    # Strip emoji (Unicode emoji blocks)
    text = re.sub(
        r"[\U0001F600-\U0001F64F\U0001F300-\U0001F5FF"
        r"\U0001F680-\U0001F6FF\U0001F900-\U0001F9FF"
        r"\U00002702-\U000027B0\U0000FE00-\U0000FE0F]", "", text)
    # Normalize table separator rows (varying dash counts)
    text = re.sub(r"-{2,}", "--", text)
    # Strip auto-linked URLs: [url](url) -> url
    text = re.sub(r"\[([^\]]+)\]\(\1/?\.?\)", r"\1", text)
    # Strip zero-width characters
    text = re.sub(r"[\u200b\u200c\u200d\u2060\ufeff]", "", text)
    # Strip trailing whitespace per line
    text = re.sub(r"[ \t]+$", "", text, flags=re.MULTILINE)
    # Collapse multiple blank lines to one
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


# --- RFE reference utilities (shared by push/pull/create) ---

BUSINESS_NEED_HEADING = "## Business Need (from RFE)"
RFE_REFERENCE_MARKER = "The full business need is maintained in the source RFE:"
_STRATEGY_HEADING_FOR_REF = "## Strategy (AI Generated by Agentic SDLC Pipeline)"


def build_rfe_reference(rfe_key, server):
    """Build a compact Business Need section with a link to the source RFE."""
    url = f"{server.rstrip('/')}/browse/{rfe_key}"
    return (
        f"{BUSINESS_NEED_HEADING}\n\n"
        f"> {RFE_REFERENCE_MARKER} "
        f"[{rfe_key}]({url})"
    )


def reconstruct_business_need(description_md, rfe_md):
    """Replace a Business Need reference with full RFE content.

    If description_md contains the RFE_REFERENCE_MARKER and a Strategy
    heading, replaces everything before the Strategy heading with the
    full RFE content under a Business Need heading.

    Returns description_md unchanged if no reference marker is found.
    """
    if RFE_REFERENCE_MARKER not in description_md or not rfe_md:
        return description_md
    if _STRATEGY_HEADING_FOR_REF in description_md:
        idx = description_md.index(_STRATEGY_HEADING_FOR_REF)
        return (
            f"{BUSINESS_NEED_HEADING}\n\n"
            f"{rfe_md}\n\n"
            f"{description_md[idx:]}"
        )
    return description_md


def reconstruct_business_need_file(strategy_path, rfe_path):
    """Replace RFE reference in a strategy file with full RFE content.

    Handles YAML frontmatter — only the body is modified.
    Returns True if reconstruction was performed, False otherwise.
    """
    with open(strategy_path, "r", encoding="utf-8") as f:
        content = f.read()

    if RFE_REFERENCE_MARKER not in content:
        return False

    if not os.path.exists(rfe_path):
        print(f"  WARNING: RFE original not found at {rfe_path}; "
              "cannot reconstruct Business Need.", file=sys.stderr)
        return False

    with open(rfe_path, "r", encoding="utf-8") as f:
        rfe_md = f.read().strip()

    if not rfe_md:
        return False

    fm_match = re.match(r'^(---\s*\n.*?\n---\s*\n?)', content, re.DOTALL)
    if fm_match:
        frontmatter = fm_match.group(1)
        if not frontmatter.endswith("\n"):
            frontmatter += "\n"
        body = content[fm_match.end():]
    else:
        frontmatter = ""
        body = content

    new_body = reconstruct_business_need(body, rfe_md)
    if new_body == body:
        return False

    with open(strategy_path, "w", encoding="utf-8") as f:
        f.write(frontmatter + new_body)
    return True
