#!/usr/bin/env python3
# /// script
# requires-python = ">=3.9"
# dependencies = ["python-gitlab>=4.0"]
# ///
"""
Add users (listed by e-mail) to a GitLab group through the REST API.

Setup (any one of these):
    uv run gitlab-add-to-group.py ...          # or: pipx run gitlab-add-to-group.py ...
                                               #     (both read the dependency block above)
    pip install python-gitlab                  # in a venv
    apt install python3-gitlab / pacman -S python-gitlab

Usage:
    export GITLAB_TOKEN=glpat-xxxxxxxx        # admin personal access token, scope: api
    python ./gitlab-add-to-group.py emails.txt --url https://gitlab.example.com --group my-org/my-team
    python ./gitlab-add-to-group.py emails.txt --url https://gitlab.example.com --group 42 \
        --access-level reporter --dry-run

    GITLAB_URL can be set instead of passing --url.
    Default access level for new members: guest (10).

Input file: one e-mail per line. Blank lines and lines starting with '#' are ignored,
duplicates (case-insensitive) are processed once.

What happens to each e-mail:
    no user with that e-mail        -> "not registered yet", skipped
    user exists but is not active   -> "not active" (blocked, deactivated, pending approval...), skipped
    already a member of the group   -> skipped, existing membership is left untouched
                                       (counts both direct members and members inherited
                                       from a parent group / shared group)
    otherwise                       -> added with the requested access level

Nothing aborts the run except problems that would make every request fail (bad token,
group not found, unreachable server, unreadable input file). Per-user API errors are
reported and the script moves on. Rate limiting (429) and transient server errors are
retried automatically.

Output: progress on stderr, the final report on stdout.
Exit code: 0 = done, 1 = finished but some users hit errors, 2 = fatal error,
130 = interrupted with Ctrl+C (the report then covers the e-mails processed so far).

Notes:
  * Finding users by a private (non-public) e-mail requires an administrator token.
    With a non-admin token GitLab only matches public e-mails, so registered users
    can show up as "not registered" - the script warns you when that applies.
    Adding members needs Owner rights on the group (an admin has them everywhere).
  * Secondary e-mail addresses are matched too (admin token only, confirmed addresses).
  * Internal / self-signed CA: point REQUESTS_CA_BUNDLE at your CA bundle.
"""

import argparse
import os
import sys

import gitlab
import requests
from gitlab.exceptions import (
    GitlabAuthenticationError,
    GitlabCreateError,
    GitlabError,
    GitlabGetError,
)

ACCESS_LEVELS = {
    "minimal": 5,
    "guest": 10,
    "planner": 15,
    "reporter": 20,
    "developer": 30,
    "maintainer": 40,
    "owner": 50,
}
LEVEL_NAMES = {v: k.capitalize() for k, v in ACCESS_LEVELS.items()}
DEFAULT_ACCESS_LEVEL = ACCESS_LEVELS["guest"]

# python-gitlab retries up to 10 times by default (~100 s of backoff for one
# failing request); cap it so a persistently failing user doesn't stall the run.
MAX_RETRIES = 4


class Fatal(Exception):
    pass


class GitLab(gitlab.Gitlab):
    def http_request(self, *args, max_retries=MAX_RETRIES, **kwargs):
        return super().http_request(*args, max_retries=max_retries, **kwargs)


def describe(exc):
    """One-line description of a python-gitlab / requests exception."""
    if isinstance(exc, GitlabError):
        msg = exc.error_message
        if isinstance(msg, bytes):
            msg = msg.decode("utf-8", "replace")
        msg = str(msg).strip()[:200] or "no details"
        return "HTTP %s: %s" % (exc.response_code, msg) if exc.response_code else msg
    if isinstance(exc, requests.RequestException):
        return "cannot reach GitLab: %s" % exc
    return str(exc)


def find_user(gl, email, is_admin):
    """Return the user owning `email`, or None if nobody has registered with it."""
    users = gl.users.list(search=email, get_all=True)

    # Exact match on primary or public e-mail. (`search` is fuzzy on name/username,
    # so never trust a hit without checking.)
    for u in users:
        a = u.attributes
        if email in ((a.get("email") or "").lower(), (a.get("public_email") or "").lower()):
            return u

    if is_admin:
        # For admins the search also matches confirmed secondary e-mails; find which
        # candidate actually owns this address.
        for u in users[:10]:
            try:
                emails = u.emails.list(get_all=True)
            except GitlabError:
                continue
            if any(
                e.email.lower() == email and e.attributes.get("confirmed_at", True)
                for e in emails
            ):
                return u
        return None

    # Non-admin: GitLab matches public e-mails exactly but may not return the e-mail
    # field, so accept a single unambiguous hit.
    return users[0] if len(users) == 1 else None


def current_membership(group, user_id):
    """Return (kind, access_level) if the user is already a member, else None."""
    try:
        m = group.members.get(user_id)
        return "direct", m.access_level
    except GitlabGetError as e:
        if e.response_code != 404:
            raise
    try:
        m = group.members_all.get(user_id)  # inherited / shared-group membership
        return "inherited", m.access_level
    except GitlabGetError:
        return None


def add_member(group, user_id, access_level):
    """Return 'added', 'already' or 'queued'. Raise on any other failure."""
    try:
        m = group.members.create({"user_id": user_id, "access_level": access_level})
    except GitlabCreateError as e:
        if e.response_code == 409:  # "Member already exists"
            return "already"
        raise
    if "queued" in str(m.attributes.get("message", "")).lower():
        return "queued"  # instance requires admin approval for role promotions
    return "added"


def read_emails(path):
    emails, seen, invalid = [], set(), []
    try:
        with open(path, encoding="utf-8-sig") as f:
            lines = f.readlines()
    except OSError as e:
        raise Fatal("cannot read %s: %s" % (path, e))
    for n, line in enumerate(lines, 1):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        e = s.lower()
        if "@" not in e or " " in e:
            invalid.append(("line %d" % n, s))
            continue
        if e not in seen:
            seen.add(e)
            emails.append(e)
    return emails, invalid


def parse_access_level(value):
    v = value.strip().lower()
    if v in ACCESS_LEVELS:
        return ACCESS_LEVELS[v]
    if v.isdigit() and int(v) in LEVEL_NAMES:
        return int(v)
    raise argparse.ArgumentTypeError(
        "use one of %s or the numeric value" % ", ".join(ACCESS_LEVELS)
    )


def level_name(level):
    return LEVEL_NAMES.get(level, str(level))


def progress(msg):
    print(msg, file=sys.stderr, flush=True)


def print_report(ctx, r, dry_run, interrupted):
    out = []
    w = out.append
    w("")
    w("GitLab group: %s (id %s) on %s" % (ctx["group_path"], ctx["group_id"], ctx["url"]))
    w("Access level for new members: %s (%s)" % (level_name(ctx["level"]), ctx["level"]))
    if dry_run:
        w("DRY RUN - nothing was changed")
    if interrupted:
        w("INTERRUPTED - processed %d of %d e-mails" % (ctx["processed"], ctx["total"]))

    sections = [
        ("not_registered", "Not registered yet"),
        ("inactive", "Registered but not active, skipped"),
        ("already", "Already in the group"),
        ("added", "Would be added" if dry_run else "Added"),
        ("queued", "Queued for administrator approval"),
        ("errors", "Errors"),
        ("invalid", "Invalid lines in input, ignored"),
    ]
    for key, title in sections:
        items = r[key]
        if not items:
            continue
        w("")
        w("%s (%d):" % (title, len(items)))
        width = max(len(e) for e, _ in items)
        for email, detail in items:
            w("  %-*s  %s" % (width, email, detail) if detail else "  " + email)

    inherited = sum(1 for _, d in r["already"] if d.startswith("inherited"))
    already = "%d" % len(r["already"])
    if inherited:
        already += "   (%d inherited from a parent or shared group)" % inherited

    w("")
    w("Summary")
    rows = [
        ("Unique e-mails in file", str(ctx["total"])),
        ("Would be added" if dry_run else "Added to the group", str(len(r["added"]))),
        ("Already in the group", already),
        ("Not registered yet", str(len(r["not_registered"]))),
        ("Registered but not active", str(len(r["inactive"]))),
    ]
    if r["queued"]:
        rows.append(("Queued for admin approval", str(len(r["queued"]))))
    rows.append(("Errors", str(len(r["errors"]))))
    if r["invalid"]:
        rows.append(("Invalid lines (ignored)", str(len(r["invalid"]))))
    for label, value in rows:
        w("  %-28s %s" % (label + ":", value))

    print("\n".join(out))


def run(args):
    token = os.environ.get("GITLAB_TOKEN")
    if not token:
        raise Fatal("set the GITLAB_TOKEN environment variable (personal access token, scope: api)")
    url = args.url or os.environ.get("GITLAB_URL")
    if not url:
        raise Fatal("pass --url or set GITLAB_URL")

    emails, invalid = read_emails(args.file)
    gl = GitLab(url.rstrip("/"), private_token=token, timeout=30, retry_transient_errors=True)

    try:
        gl.auth()
    except GitlabAuthenticationError:
        raise Fatal("GitLab rejected the token (401) - is it valid, unexpired, with the 'api' scope?")
    except (GitlabError, requests.RequestException) as e:
        raise Fatal(describe(e))
    is_admin = bool(gl.user.attributes.get("is_admin"))
    if not is_admin:
        progress(
            "WARNING: token user '%s' is not an administrator. GitLab will only match PUBLIC "
            "e-mail addresses, so some registered users may be reported as not registered."
            % gl.user.username
        )

    try:
        group = gl.groups.get(args.group, with_projects=False)
    except GitlabGetError as e:
        if e.response_code == 404:
            raise Fatal("group '%s' not found (or the token can't see it)" % args.group)
        raise Fatal("cannot read group: %s" % describe(e))
    except (GitlabError, requests.RequestException) as e:
        raise Fatal("cannot read group: %s" % describe(e))

    ctx = {
        "url": url.rstrip("/"),
        "group_id": group.id,
        "group_path": group.attributes.get("full_path", args.group),
        "level": args.access_level,
        "total": len(emails),
        "processed": 0,
    }
    r = {k: [] for k in ("added", "already", "not_registered", "inactive", "queued", "errors")}
    r["invalid"] = invalid

    interrupted = False
    try:
        for i, email in enumerate(emails, 1):
            prefix = "[%*d/%d] %s:" % (len(str(len(emails))), i, len(emails), email)
            try:
                user = find_user(gl, email, is_admin)
                if user is None:
                    r["not_registered"].append((email, ""))
                    progress("%s not registered" % prefix)
                    continue

                who = "@" + user.attributes.get("username", str(user.id))
                state = user.attributes.get("state", "active")
                if state != "active":
                    r["inactive"].append((email, "%s, state: %s" % (who, state)))
                    progress("%s %s is %s - skipped" % (prefix, who, state))
                    continue

                existing = current_membership(group, user.id)
                if existing:
                    kind, lvl = existing
                    r["already"].append((email, "%s, %s (%s)" % (kind, level_name(lvl), who)))
                    progress("%s %s already a member (%s, %s)" % (prefix, who, kind, level_name(lvl)))
                    continue

                if args.dry_run:
                    r["added"].append((email, who))
                    progress("%s %s would be added" % (prefix, who))
                    continue

                result = add_member(group, user.id, args.access_level)
                if result == "already":  # became a member between check and add
                    r["already"].append((email, "direct (%s)" % who))
                else:
                    r[result].append((email, who))
                progress("%s %s %s" % (prefix, who, {
                    "added": "added",
                    "already": "already a member",
                    "queued": "queued for administrator approval",
                }[result]))
            except (GitlabError, requests.RequestException) as e:
                r["errors"].append((email, describe(e)))
                progress("%s ERROR %s" % (prefix, describe(e)))
            finally:
                ctx["processed"] = i
    except KeyboardInterrupt:
        interrupted = True

    print_report(ctx, r, args.dry_run, interrupted)
    if interrupted:
        return 130
    return 1 if r["errors"] else 0


def main():
    p = argparse.ArgumentParser(
        description="Add users listed by e-mail to a GitLab group (skips unregistered users "
        "and existing members). Token is read from GITLAB_TOKEN."
    )
    p.add_argument("file", help="text file with one e-mail address per line")
    p.add_argument("--group", required=True, help="group ID or full path, e.g. my-org/my-team")
    p.add_argument("--url", help="GitLab base URL, e.g. https://gitlab.example.com (default: $GITLAB_URL)")
    p.add_argument(
        "--access-level",
        type=parse_access_level,
        default=DEFAULT_ACCESS_LEVEL,
        # the default is spelled out from DEFAULT_ACCESS_LEVEL, so the help can't drift from it
        help="role for new members: %s, or a number (default: %s = %d)" % (
            ", ".join(ACCESS_LEVELS),
            level_name(DEFAULT_ACCESS_LEVEL).lower(),
            DEFAULT_ACCESS_LEVEL,
        ),
    )
    p.add_argument("--dry-run", action="store_true", help="look everything up, change nothing")
    args = p.parse_args()

    try:
        sys.exit(run(args))
    except Fatal as e:
        print("ERROR: %s" % e, file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
