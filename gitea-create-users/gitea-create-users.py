#!/usr/bin/env python3
# /// script
# requires-python = ">=3.12"
# dependencies = ["requests>=2.32", "urllib3>=2"]
# ///
"""
Create Gitea accounts for a list of e-mails and optionally add them to a team,
along with the accounts that already exist for e-mails in the list.

Setup (any one of these):
    uv run gitea-create-users.py ...           # reads the dependency block above
    pip install requests                       # in a venv
    apt install python3-requests / pacman -S python-requests

Usage:
    export GITEA_TOKEN=xxxxxxxx                # access token of a site administrator
    python ./gitea-create-users.py emails.txt --url https://gitea.example.com
    python ./gitea-create-users.py emails.txt --url https://gitea.example.com \
        --organization my-org --team my-team --output-format template.txt --dry-run

Token scopes: write:admin and read:user, plus write:organization when a team is given.

Input file: one e-mail per line. Blank lines and lines starting with '#' are ignored,
addresses are lower-cased, duplicates are processed once.

Every account is created like in the web UI's "Create User Account" form with
User Type "User", Authentication Source "Local", visibility "Private" and
"Require user to change password" checked. The password is a random string of
25 letters, digits and -*#_ characters.

The username is the part of the e-mail before the '@', normalized:
    1. lower-cased, every run of characters other than letters and digits replaced by
       one dot, and no dot at either end:
         sOMe.onE@example.com -> some.one, another-one@example.com -> another.one,
         john__doe@example.com -> john.doe
    2. digits at the end dropped, whether they are a part of their own or glued to
       the last one, unless nothing but digits would be left:
         some.one.1@, some.one-1@, some.one_1@ and
         some.one1@example.com -> some.one, but 12345@ -> 12345
    3. two or more one-letter parts in a row merged into one part:
         s.o.m.e.other.person@example.com -> some.other.person,
         while a single initial stays: john.d@example.com -> john.d
Two e-mails that give the same username, such as some.one.1@ and
some.one.2@, are not told apart: the second one is reported as "username taken"
and left for the administrator to handle.

Order of work:
    1. local checks: token, input file, template, created-users.txt must not exist
    2. the token must belong to a site administrator
    3. the organization and the team must exist (when given)
    4. every e-mail is checked before anything is changed:
         e-mail already used by an account     -> "already registered": with a team,
                                                  the account is added to it, unless
                                                  it is not activated or its sign-in
                                                  is disabled (reported, skipped), or
                                                  it is in the team already (reported);
                                                  without a team, it is skipped (and so
                                                  is a second e-mail of the same account)
         nothing left of the username,
         or it is longer than 40 characters    -> "invalid username", skipped
         username already taken by an account,
         or by an earlier e-mail in the list   -> "username taken", skipped
    5. in the order of the list, the existing accounts are added to the team,
       and the new accounts are created and added to it

Problems in steps 1-3, and a token that Gitea refuses in step 4 (401/403), abort
the run before anything is changed. Other errors with a single user are reported,
and the script moves on.

Passwords never go to stdout. They are written to created-users.txt in the current
directory (mode 0600), right after each account is created, and the script refuses
to start when that file already exists. By default a block in that file is

    e-mail: christina.rene.hendricks@example.com
    username: christina.rene.hendricks
    password: ...

--output-format takes a template file instead, in which $EMAIL_PLACEHOLDER,
$USERNAME_PLACEHOLDER and $PASSWORD_PLACEHOLDER are replaced, and each block then
starts with a "# <e-mail>" line. In either format, the blocks are separated by "---"
lines.

--dry-run does steps 1-4 and reports what would be created and added to the team.
It changes nothing, generates no passwords and writes no file.

Output: progress on stderr, the final report on stdout.
Exit code: 0 = done, 1 = some e-mails did not get their account or team membership
(errors, taken or invalid usernames; skipped inactive accounts do not count),
2 = fatal error (nothing was changed, or created-users.txt could not be written),
130 = interrupted with Ctrl+C. Ctrl+C takes effect once the account being created
at that moment is saved to created-users.txt.

Notes:
  * Creating a user is never retried: when Gitea gives no clear answer (a timeout
    or a 5xx error), the account may exist anyway, and the report says to check.
  * Internal / self-signed CA: point REQUESTS_CA_BUNDLE at your CA bundle.
"""

import argparse
import contextlib
import itertools
import os
import re
import secrets
import signal
import string
import sys
from urllib.parse import quote, urlsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

OUTPUT_FILE = "created-users.txt"

PASSWORD_LENGTH = 25
PASSWORD_SPECIALS = "-*#_"
PASSWORD_CLASSES = (
    string.ascii_lowercase,
    string.ascii_uppercase,
    string.digits,
    PASSWORD_SPECIALS,
)
PASSWORD_ALPHABET = "".join(PASSWORD_CLASSES)

PLACEHOLDERS = ("$EMAIL_PLACEHOLDER", "$USERNAME_PLACEHOLDER", "$PASSWORD_PLACEHOLDER")
PLACEHOLDER = re.compile(r"\$(EMAIL|USERNAME|PASSWORD)_PLACEHOLDER")
# anything that looks like a placeholder, to catch typos such as $USER_PLACEHOLDER
ANY_PLACEHOLDER = re.compile(r"\$[A-Z][A-Z0-9_]*_PLACEHOLDER")
# between the blocks in created-users.txt, in either format, and not after the last one
BLOCK_SEPARATOR = "\n---\n\n"
DEFAULT_TEMPLATE = (
    "e-mail: $EMAIL_PLACEHOLDER\n"
    "username: $USERNAME_PLACEHOLDER\n"
    "password: $PASSWORD_PLACEHOLDER"
)

# In a username, every run of characters other than letters and digits becomes one
# dot (the e-mail is already lower-cased and ASCII). That also satisfies Gitea's own
# rule in modules/validation/helpers.go: a letter or digit first, no separators
# in a row, none at the end. Reserved names (admin, api, ...) are left for the server.
USERNAME_SEPARATORS = re.compile(r"[^a-z0-9]+")
# Digits at the end, glued or as parts of their own (the dots are separators by then).
# What is left ends with a letter, so it still passes Gitea's rule.
USERNAME_TRAILING_DIGITS = re.compile(r"[\d.]+$")
USERNAME_MAX_LENGTH = 40

TIMEOUT = 30  # seconds, per request
PAGE_SIZE = 50  # Gitea's default MAX_RESPONSE_ITEMS

# Connection failures are retried for every method, because the request never reached
# the server. Busy-server responses are retried only for GET and PUT, which are
# idempotent here: retrying a POST that timed out could create the account twice,
# or fail with "e-mail already used" and lose the password of the account that
# was created.
RETRY = Retry(
    total=3,
    connect=3,
    read=0,
    other=0,
    status=3,
    backoff_factor=1,
    status_forcelist=(429, 502, 503, 504),
    allowed_methods=frozenset({"GET", "PUT"}),
    raise_on_status=False,
)


class Fatal(Exception):
    pass


class CredentialsLost(Exception):
    """An account was created, but its password could not be written down."""


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(f"HTTP {status}: {message}")
        self.status = status


class Gitea:
    def __init__(self, url, token):
        self.api = f"{url}/api/v1"
        self.session = requests.Session()
        self.session.headers.update(
            {"Authorization": f"token {token}", "Accept": "application/json"}
        )
        adapter = HTTPAdapter(max_retries=RETRY)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)

    def call(self, method, path, **kwargs):
        # Only GET follows redirects. requests turns a redirected POST or PUT into
        # a GET, which would look like success without creating anything.
        response = self.session.request(
            method,
            self.api + path,
            timeout=TIMEOUT,
            allow_redirects=method == "GET",
            **kwargs,
        )
        if response.is_redirect:
            raise ApiError(
                response.status_code,
                f"redirected to {response.headers.get('Location')}, use that address in --url",
            )
        if response.status_code >= 400:
            raise ApiError(response.status_code, error_message(response))
        return response

    def get(self, path, **params):
        return self.call("GET", path, params=params).json()

    def get_all(self, path, **params):
        """All items of a paginated list."""
        items = []
        for page in itertools.count(1):
            response = self.call(
                "GET", path, params={**params, "page": page, "limit": PAGE_SIZE}
            )
            batch = response.json()
            items.extend(batch)
            total = response.headers.get("X-Total-Count", "")
            # The server may cap the page size below PAGE_SIZE, so a short page does not
            # mean the last one. Stop on an empty page or once the total is reached.
            if not batch or (total.isdigit() and len(items) >= int(total)):
                return items


def error_message(response):
    try:
        data = response.json()
    except ValueError:
        data = None
    if isinstance(data, dict) and data.get("message"):
        message = str(data["message"])
    else:
        message = response.text or response.reason or ""
    return " ".join(message.split())[:200] or "no details"


def describe(exc):
    """One-line description of an API or connection error."""
    if isinstance(exc, requests.RequestException):
        return f"cannot reach Gitea: {exc}"
    return str(exc)


def path_part(name):
    return quote(name, safe="")


class DeferInterrupt:
    """Hold Ctrl+C back until the block is done, then raise KeyboardInterrupt."""

    def __enter__(self):
        self.received = False
        self.previous = signal.signal(signal.SIGINT, self.handler)
        return self

    def handler(self, signum, frame):
        if not self.received:
            progress("Ctrl+C: stopping once the current account is done")
        self.received = True

    def __exit__(self, exc_type, exc_value, traceback):
        signal.signal(signal.SIGINT, self.previous)
        # an exception from the block (a lost password) matters more than Ctrl+C
        if self.received and exc_type is None:
            raise KeyboardInterrupt
        return False


class CredentialsFile:
    """created-users.txt, one block per created account, written as they are created."""

    def __init__(self, file, path, template):
        self.file = file
        self.path = path
        self.template = template
        self.count = 0

    def write(self, email, username, password):
        values = {"EMAIL": email, "USERNAME": username, "PASSWORD": password}

        def fill(template):
            # one pass, so a substituted value is never substituted again
            return PLACEHOLDER.sub(lambda m: values[m[1]], template)

        if self.template is None:
            block = fill(DEFAULT_TEMPLATE) + "\n"
        else:
            block = f"# {email}\n\n{fill(self.template)}\n"
        self.file.write((BLOCK_SEPARATOR if self.count else "") + block)
        self.file.flush()
        self.count += 1


@contextlib.contextmanager
def credentials_file(path, template):
    """Create created-users.txt and yield a CredentialsFile writing to it."""
    # O_EXCL: never overwrite the passwords of an earlier run, even if the file appeared
    # after the check at the start; 0600: only the owner can read them
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError as e:
        raise Fatal(f"cannot create {path}: {e}")
    with open(fd, "w", encoding="utf-8", newline="\n") as f:
        yield CredentialsFile(f, path, template)


def generate_password():
    # Redraw until every character class is present, so that the password passes
    # Gitea's PASSWORD_COMPLEXITY whatever classes the server requires.
    while True:
        password = "".join(
            secrets.choice(PASSWORD_ALPHABET) for _ in range(PASSWORD_LENGTH)
        )
        if all(any(c in chars for c in password) for chars in PASSWORD_CLASSES):
            return password


def username_for(email):
    """The part of the e-mail before the '@', normalized as the docstring at the top says."""
    local = email.partition("@")[0].lower()
    username = USERNAME_SEPARATORS.sub(".", local).strip(".")
    # some.one.1 -> some.one, but a name of nothing but digits is kept
    username = USERNAME_TRAILING_DIGITS.sub("", username) or username
    # s.o.m.e.other.person -> some.other.person: a one-letter part right after
    # another one is glued to it, so a single initial (john.d) stays as it is
    parts = []
    after_initial = False
    for part in username.split("."):
        initial = len(part) == 1 and part.isalpha()
        if initial and after_initial:
            parts[-1] += part
        else:
            parts.append(part)
        after_initial = initial
    return ".".join(parts)


def username_problem(username):
    """Why Gitea would reject this normalized username, or None if it looks fine."""
    if not username:
        return "no letters or digits before the '@'"
    if len(username) > USERNAME_MAX_LENGTH:
        return f"longer than {USERNAME_MAX_LENGTH} characters"
    return None


def read_emails(path):
    emails, seen, invalid = [], set(), []
    try:
        with open(path, encoding="utf-8-sig") as f:
            lines = f.read().splitlines()
    except (OSError, UnicodeDecodeError) as e:
        raise Fatal(f"cannot read {path}: {e}")
    for number, line in enumerate(lines, 1):
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        email = text.lower()
        local, at, domain = email.partition("@")
        # Gitea rejects non-ASCII e-mail addresses (IsEmailAddressValid)
        if (
            not (local and at and domain)
            or "@" in domain
            or not email.isascii()
            or any(c.isspace() for c in email)
        ):
            invalid.append((f"line {number}", text))
            continue
        if email not in seen:
            seen.add(email)
            emails.append(email)
    return emails, invalid


def read_template(path):
    try:
        with open(path, encoding="utf-8-sig") as f:
            text = f.read()
    except (OSError, UnicodeDecodeError) as e:
        raise Fatal(f"cannot read the template {path}: {e}")
    unknown = sorted(set(ANY_PLACEHOLDER.findall(text)) - set(PLACEHOLDERS))
    if unknown:
        raise Fatal(
            f"the template {path} has unknown placeholders: {', '.join(unknown)} "
            f"(known ones: {', '.join(PLACEHOLDERS)})"
        )
    if "$PASSWORD_PLACEHOLDER" not in text:
        raise Fatal(
            f"the template {path} has no $PASSWORD_PLACEHOLDER, so the passwords would be lost"
        )
    lines = text.splitlines()
    while not lines[0].strip():
        lines.pop(0)
    while not lines[-1].strip():
        lines.pop()
    return "\n".join(lines)


def normalize_url(url):
    url = url.strip().rstrip("/").removesuffix("/api/v1")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise Fatal(f"--url must be an http:// or https:// address, not '{url}'")
    return url


def check_admin(gitea, url):
    """Return the token user's name. Abort unless it is a site administrator."""
    try:
        response = gitea.call("GET", "/user")
    except ApiError as e:
        if e.status == 401:
            raise Fatal("Gitea rejected the token (401): is it valid and not expired?")
        raise Fatal(f"cannot read the token's user: {e}")
    except requests.RequestException as e:
        raise Fatal(describe(e))
    if response.history:
        # POST and PUT do not follow redirects (see Gitea.call), so fail now rather
        # than with the first account
        raise Fatal(f"{url} redirects to {response.url}, use that address in --url")
    try:
        me = response.json()
    except ValueError:
        raise Fatal(f"{url} did not answer like a Gitea API, is --url right?")
    if not me.get("is_admin"):
        raise Fatal(
            f"the token belongs to @{me.get('login')}, who is not a site administrator, "
            "and only an administrator can create accounts"
        )
    return me.get("login")


def find_team(gitea, organization, team_name):
    """Return (organization name, team) or abort if either does not exist."""
    try:
        org = gitea.get(f"/orgs/{path_part(organization)}")
        org_name = org.get("username") or org.get("name") or organization
        teams = gitea.get_all(f"/orgs/{path_part(org_name)}/teams")
    except ApiError as e:
        if e.status == 404:
            raise Fatal(f"organization '{organization}' not found")
        raise Fatal(f"cannot read the organization '{organization}': {e}")
    except requests.RequestException as e:
        raise Fatal(describe(e))
    for team in teams:
        if team["name"].lower() == team_name.lower():
            return org_name, team
    names = ", ".join(sorted(t["name"] for t in teams)) or "none"
    raise Fatal(
        f"team '{team_name}' not found in organization '{org_name}' (its teams: {names})"
    )


def find_email_owner(gitea, email):
    """Return the username of the account using `email`, or None."""
    # The search is a substring match over e-mails, usernames and full names,
    # and it covers secondary e-mails too, so only an exact match counts.
    for entry in gitea.get_all("/admin/emails/search", q=email):
        if (entry.get("email") or "").lower() == email:
            return entry.get("username") or f"user id {entry.get('user_id')}"
    return None


def username_taken(gitea, username):
    try:
        user = gitea.get(f"/users/{path_part(username)}")
    except ApiError as e:
        if e.status == 404:
            return False
        raise
    # A former name of a renamed account redirects to its current one. Gitea gives
    # a former name to a new account that asks for it, so only the same login counts.
    return (user.get("login") or "").lower() == username


def account_inactive(gitea, username):
    """Why an existing account must not be added to the team, or None if it is usable."""
    # Gitea includes these two fields for an administrator only, which the token is.
    user = gitea.get(f"/users/{path_part(username)}")
    reasons = []
    if not user.get("active", True):
        reasons.append("not activated")
    if user.get("prohibit_login"):
        reasons.append("sign-in disabled")
    return " and ".join(reasons) or None


def team_member(gitea, team, username):
    """Whether the account is in the team already."""
    # Adding an account that is already in the team succeeds silently,
    # so only this lookup can tell the two apart.
    try:
        gitea.call("GET", f"/teams/{team['id']}/members/{path_part(username)}")
    except ApiError as e:
        if e.status == 404:
            return False
        raise
    return True


def add_to_team(gitea, team, username):
    gitea.call("PUT", f"/teams/{team['id']}/members/{path_part(username)}")


def add_existing_account(gitea, team, email, username, r):
    """Add an account that already exists to the team."""
    try:
        add_to_team(gitea, team, username)
    except (ApiError, requests.RequestException) as e:
        r["errors"].append(
            (email, f"@{username} could not be added to the team: {describe(e)}")
        )
        return f"ERROR adding @{username} to the team: {describe(e)}"
    r["existing_added"].append((email, f"@{username}"))
    return f"added the existing account @{username} to the team"


def create_account(gitea, credentials, team, email, username, r):
    """Create one account, save its password and add it to the team."""
    password = generate_password()
    unknown_outcome = "; the account may have been created anyway, check in the web UI"
    try:
        gitea.call(
            "POST",
            "/admin/users",
            json={
                "username": username,
                "email": email,
                "password": password,
                "source_id": 0,  # Authentication Source: Local
                "visibility": "private",
                "must_change_password": True,
                "send_notify": False,
            },
        )
    except ApiError as e:
        r["errors"].append(
            (email, str(e) + (unknown_outcome if e.status >= 500 else ""))
        )
        return f"ERROR {e}"
    except requests.RequestException as e:
        r["errors"].append((email, describe(e) + unknown_outcome))
        return f"ERROR {describe(e)}"

    try:
        credentials.write(email, username, password)
    except OSError as e:
        r["errors"].append(
            (
                email,
                f"@{username} was created, but its password could not be saved ({e}), reset it in the web UI",
            )
        )
        raise CredentialsLost(e)
    r["created"].append((email, f"@{username}"))

    if team is None:
        return f"created @{username}"
    try:
        add_to_team(gitea, team, username)
    except (ApiError, requests.RequestException) as e:
        r["no_team"].append((email, f"@{username}: {describe(e)}"))
        return f"created @{username}, but NOT added to the team: {describe(e)}"
    return f"created @{username}, added to the team"


def progress(msg):
    print(msg, file=sys.stderr, flush=True)


def print_report(ctx, r, dry_run, interrupted, credentials):
    out = []
    w = out.append
    w("")
    w(f"Gitea: {ctx['url']} (token user @{ctx['admin']})")
    if ctx["team"]:
        w(f"Team: {ctx['team']}")
    else:
        w("Team: none, new accounts are only created and existing ones are skipped")
    if dry_run:
        w("DRY RUN - nothing was changed")
    if interrupted:
        w("INTERRUPTED - the lists below cover only what was done before Ctrl+C")

    sections = [
        ("registered", "Already registered, skipped"),
        ("inactive", "Already registered, but inactive, so not added to the team"),
        ("existing_member", "Already registered and already in the team"),
        (
            "existing_added",
            "Already registered, would be added to the team"
            if dry_run
            else "Already registered, added to the team",
        ),
        ("taken", "Username already taken, skipped"),
        ("invalid_username", "Invalid username, skipped"),
        ("created", "Would be created" if dry_run else "Created"),
        ("no_team", "Created, but not added to the team"),
        ("errors", "Errors"),
        ("invalid", "Invalid lines in input, ignored"),
    ]
    for key, title in sections:
        items = r[key]
        if not items:
            continue
        w("")
        w(f"{title} ({len(items)}):")
        width = max(len(e) for e, _ in items)
        for email, detail in items:
            w(f"  {email:<{width}}  {detail}" if detail else f"  {email}")

    w("")
    w("Summary")
    rows = [
        ("Unique e-mails in file", len(ctx["emails"])),
        ("Would be created" if dry_run else "Created", len(r["created"])),
    ]
    if ctx["team"]:
        rows += [
            (
                "Existing, would be added" if dry_run else "Existing, added to team",
                len(r["existing_added"]),
            ),
            ("Existing, already in team", len(r["existing_member"])),
            ("Existing, inactive", len(r["inactive"])),
        ]
    rows += [
        ("Already registered, skipped", len(r["registered"])),
        ("Username already taken", len(r["taken"])),
        ("Invalid username", len(r["invalid_username"])),
    ]
    if ctx["team"] and not dry_run:
        rows.append(("Created, not added to team", len(r["no_team"])))
    rows.append(("Errors", len(r["errors"])))
    if r["invalid"]:
        rows.append(("Invalid lines (ignored)", len(r["invalid"])))
    for label, value in rows:
        w(f"  {label + ':':<28} {value}")

    if credentials is not None and credentials.count:
        w("")
        w(
            f"Passwords of the created accounts ({credentials.count}): {credentials.path}"
        )
    elif not dry_run:
        w("")
        w(f"No account was created, so {OUTPUT_FILE} was not written")

    print("\n".join(out))


def run(args):
    token = os.environ.get("GITEA_TOKEN", "").strip()
    if not token:
        raise Fatal(
            "set the GITEA_TOKEN environment variable (a site administrator's access token)"
        )
    url = normalize_url(args.url)
    if bool(args.organization) != bool(args.team):
        raise Fatal("--organization and --team go together, give both or neither")
    emails, invalid = read_emails(args.file)
    template = read_template(args.output_format) if args.output_format else None
    output_path = os.path.abspath(OUTPUT_FILE)
    if os.path.lexists(output_path):
        raise Fatal(
            f"{output_path} already exists. It may hold the passwords of accounts "
            "created earlier, so move it away first"
        )

    gitea = Gitea(url, token)
    admin = check_admin(gitea, url)
    org_name = team = None
    if args.team:
        org_name, team = find_team(gitea, args.organization, args.team)

    ctx = {
        "url": url,
        "admin": admin,
        "team": f"{org_name}/{team['name']} (id {team['id']})" if team else None,
        "emails": emails,
    }
    r = {
        k: []
        for k in (
            "registered",
            "inactive",
            "existing_member",
            "existing_added",
            "taken",
            "invalid_username",
            "created",
            "no_team",
            "errors",
        )
    }
    r["invalid"] = invalid
    credentials = None
    interrupted = lost = False

    try:
        # Step 4: check everything before creating anything.
        candidates = []  # (e-mail, username, whether the account exists already)
        existing_owners = {}  # lower-cased username of an existing account -> e-mail
        username_owners = {}
        width = len(str(len(emails)))
        for i, email in enumerate(emails, 1):
            prefix = f"[{i:>{width}}/{len(emails)}] {email}:"
            username = username_for(email)
            try:
                owner = find_email_owner(gitea, email)
                if owner:
                    seen = existing_owners.get(owner.lower())
                    if seen:
                        detail = f"@{owner}, the same account as {seen}"
                        r["registered"].append((email, detail))
                        progress(f"{prefix} already registered as {detail}")
                    elif team is None:
                        r["registered"].append((email, f"@{owner}"))
                        progress(f"{prefix} already registered as @{owner}")
                    elif inactive := account_inactive(gitea, owner):
                        r["inactive"].append((email, f"@{owner}, {inactive}"))
                        progress(
                            f"{prefix} already registered as @{owner}, {inactive}, "
                            "not added to the team"
                        )
                    elif team_member(gitea, team, owner):
                        r["existing_member"].append((email, f"@{owner}"))
                        progress(
                            f"{prefix} already registered as @{owner}, already in the team"
                        )
                    else:
                        candidates.append((email, owner, True))
                        if args.dry_run:
                            r["existing_added"].append((email, f"@{owner}"))
                        action = "would be" if args.dry_run else "to be"
                        progress(
                            f"{prefix} already registered as @{owner}, {action} added to the team"
                        )
                    existing_owners.setdefault(owner.lower(), email)
                    continue
                problem = username_problem(username)
                if problem:
                    detail = f"'{username}': {problem}" if username else problem
                    r["invalid_username"].append((email, detail))
                    progress(f"{prefix} invalid username, {detail}")
                    continue
                if username in username_owners:
                    detail = f"@{username} is the username of {username_owners[username]} too"
                    r["taken"].append((email, detail))
                    progress(f"{prefix} {detail}")
                    continue
                username_owners[username] = email
                if username_taken(gitea, username):
                    r["taken"].append(
                        (email, f"@{username} belongs to an existing account")
                    )
                    progress(f"{prefix} username @{username} is already taken")
                    continue
            except ApiError as e:
                if e.status in (401, 403):
                    # the token itself, so every other e-mail would fail the same way
                    raise Fatal(
                        f"Gitea refused to look up {email}: {e}. Does the token have "
                        "the write:admin and read:user scopes, plus write:organization "
                        "for a team?"
                    )
                r["errors"].append((email, str(e)))
                progress(f"{prefix} ERROR {e}")
                continue
            except requests.RequestException as e:
                r["errors"].append((email, describe(e)))
                progress(f"{prefix} ERROR {describe(e)}")
                continue
            candidates.append((email, username, False))
            if args.dry_run:
                r["created"].append((email, f"@{username}"))
                progress(f"{prefix} would be created as @{username}")
            else:
                progress(f"{prefix} to be created as @{username}")

        # Step 5: add the existing accounts to the team and create the new ones.
        if candidates and not args.dry_run:
            # created-users.txt only when there is a password to write into it
            creating = not all(existing for _, _, existing in candidates)
            with (
                credentials_file(output_path, template)
                if creating
                else contextlib.nullcontext()
            ) as credentials:
                width = len(str(len(candidates)))
                for i, (email, username, existing) in enumerate(candidates, 1):
                    with DeferInterrupt():
                        if existing:
                            outcome = add_existing_account(
                                gitea, team, email, username, r
                            )
                        else:
                            outcome = create_account(
                                gitea, credentials, team, email, username, r
                            )
                        progress(f"[{i:>{width}}/{len(candidates)}] {email}: {outcome}")
    except KeyboardInterrupt:
        interrupted = True
    except CredentialsLost:
        lost = True
    if credentials is not None and credentials.count == 0:
        os.remove(output_path)  # the first account failed, so the file stayed empty

    print_report(ctx, r, args.dry_run, interrupted, credentials)
    if lost:
        return 2
    if interrupted:
        return 130
    return (
        1 if r["errors"] or r["taken"] or r["invalid_username"] or r["no_team"] else 0
    )


def main():
    p = argparse.ArgumentParser(
        description="Create Gitea accounts for a list of e-mails and optionally add them "
        "to a team, along with the accounts that already exist for e-mails in the list. "
        f"The token is read from GITEA_TOKEN, the generated passwords are saved to {OUTPUT_FILE}."
    )
    p.add_argument("file", help="text file with one e-mail address per line")
    p.add_argument(
        "--url", required=True, help="Gitea base URL, e.g. https://gitea.example.com"
    )
    p.add_argument("--organization", help="organization of the --team")
    p.add_argument(
        "--team",
        help="team in --organization to add the new and the existing accounts to",
    )
    p.add_argument(
        "--output-format",
        metavar="TEMPLATE",
        help=f"template file for the blocks in {OUTPUT_FILE}, using {', '.join(PLACEHOLDERS)} "
        "(default: e-mail, username and password lines)",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="check everything, but change nothing and write no file",
    )
    args = p.parse_args()

    try:
        sys.exit(run(args))
    except Fatal as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
