"""Push campaign helpers: audience filters, variable replacement, Expo push sending."""
import html
import json
import os
import re

import requests
from django.conf import settings
from django.db import connection
from django.utils import timezone
from django.utils.html import strip_tags

EXPO_PUSH_URL = "https://exp.host/--/api/v2/push/send"
EXPO_BATCH_SIZE = 100

# Profile status -> plan ids (same grouping the admin dashboards use)
PLAN_GROUPS = {
    "free": [7],
    "prospect": [8],
    "offer": [9],
    "paid": [1, 2, 3, 11, 12, 13, 14, 15, 16, 17],
}
# "private" -> plan_name contains "Private";  "others" -> every plan id not listed above

# Profile status shown on screen -> logindetails.status
# Accepts the label ("Hidden Profiles", "newly_registered") or the status code (0-4)
PROFILE_STATUS_CODES = {
    "newlyregistered": 0, "0": 0,
    "approved": 1, "1": 1,
    "pending": 2, "2": 2,
    "hidden": 3, "hiddenprofiles": 3, "3": 3,
    "deleted": 4, "deletedprofiles": 4, "4": 4,
}
DELETED_STATUS = 4


def _status_key(value):
    """'Newly Registered' / 'newly_registered' -> 'newlyregistered'"""
    return re.sub(r"[\s_\-]", "", value.lower())


def _as_list(value):
    if value is None or value == "":
        return []
    items = value if isinstance(value, (list, tuple)) else str(value).split(",")
    return [str(i).strip() for i in items if str(i).strip()]


def build_audience(filters):
    """Users who match the filters AND have a push token. Returns a list of dicts."""
    f = filters or {}
    where = [
        "ld.fcm_token IS NOT NULL",
        "ld.fcm_token <> ''",
    ]
    params = []
    status_codes = []

    profile_ids = _as_list(f.get("profile_ids"))
    if profile_ids:
        # a profile id is given -> send ONLY to those profiles, other filters ignored
        where.append("ld.ProfileId IN (%s)" % ",".join(["%s"] * len(profile_ids)))
        params += profile_ids
    else:
        genders = [g.lower() for g in _as_list(f.get("gender")) if g.lower() in ("male", "female")]
        if genders:
            where.append("LOWER(ld.Gender) IN (%s)" % ",".join(["%s"] * len(genders)))
            params += genders

        selected = _as_list(f.get("profile_status"))
        status_codes = sorted({PROFILE_STATUS_CODES[_status_key(s)] for s in selected
                               if _status_key(s) in PROFILE_STATUS_CODES})
        if status_codes:
            where.append("ld.status IN (%s)" % ",".join(["%s"] * len(status_codes)))
            params += status_codes

        clauses = []
        grouped_ids = [pid for ids in PLAN_GROUPS.values() for pid in ids]
        for key in [s.lower() for s in selected]:
            if key in PLAN_GROUPS:
                ids = PLAN_GROUPS[key]
                clauses.append("ld.Plan_id IN (%s)" % ",".join(["%s"] * len(ids)))
                params += [str(i) for i in ids]
            elif key == "private":
                clauses.append("INSTR(pl.plan_name, 'Private') > 0")
            elif key == "others":
                clauses.append("(ld.Plan_id IS NULL OR ld.Plan_id NOT IN (%s))" % ",".join(["%s"] * len(grouped_ids)))
                params += [str(i) for i in grouped_ids]
        if clauses:
            where.append("(" + " OR ".join(clauses) + ")")

        # a status was sent but none is recognised -> send to nobody, not to everybody
        if selected and not status_codes and not clauses:
            where.append("1 = 0")

        age_expr = "TIMESTAMPDIFF(YEAR, ld.Profile_dob, CURDATE())"
        if str(f.get("age_from") or "").isdigit():
            where.append(f"{age_expr} >= %s")
            params.append(int(f["age_from"]))
        if str(f.get("age_to") or "").isdigit():
            where.append(f"{age_expr} <= %s")
            params.append(int(f["age_to"]))

        if f.get("reg_from"):
            where.append("DATE(ld.DateOfJoin) >= %s")
            params.append(str(f["reg_from"])[:10])
        if f.get("reg_to"):
            where.append("DATE(ld.DateOfJoin) <= %s")
            params.append(str(f["reg_to"])[:10])

        stars = _as_list(f.get("stars"))
        if stars:
            where.append(
                "EXISTS (SELECT 1 FROM profile_horoscope ph WHERE ph.profile_id = ld.ProfileId "
                "AND ph.birthstar_name IN (%s))" % ",".join(["%s"] * len(stars))
            )
            params += stars

    # deleted profiles stay excluded unless "Deleted Profiles" is ticked
    if DELETED_STATUS not in status_codes:
        where.append("(ld.status IS NULL OR ld.status <> 4)")

    sql = (
        "SELECT ld.ProfileId, ld.Profile_name, ld.Profile_city, ld.fcm_token, pl.plan_name, "
        "TIMESTAMPDIFF(YEAR, ld.Profile_dob, CURDATE()) AS age "
        "FROM logindetails ld LEFT JOIN plan_master pl ON pl.id = ld.Plan_id "
        "WHERE " + " AND ".join(where) + " ORDER BY ld.ProfileId"
    )
    with connection.cursor() as cur:
        cur.execute(sql, params)
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]


def normalize_token(token):
    """DB holds only the inside part of the Expo token -> wrap it. Returns None if it is not an Expo token."""
    t = (token or "").strip()
    if t.startswith("ExponentPushToken[") or t.startswith("ExpoPushToken["):
        return t
    if re.fullmatch(r"[A-Za-z0-9_\-]{10,40}", t):
        return f"ExponentPushToken[{t}]"
    return None


def plain_text(message):
    """Editor sends HTML; push notifications need plain text."""
    text = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>", "\n", message or "")
    return html.unescape(strip_tags(text)).strip()


def render_message(text, row):
    values = {
        "{ProfileName}": row.get("Profile_name") or "",
        "{ProfileID}": row.get("ProfileId") or "",
        "{Age}": "" if row.get("age") is None else str(row.get("age")),
        "{City}": row.get("Profile_city") or "",
        "{MembershipType}": row.get("plan_name") or "",
    }
    for key, val in values.items():
        text = text.replace(key, val)
    return text


def _expo_token():
    return getattr(settings, "EXPO_ACCESS_TOKEN", "") or os.environ.get("EXPO_ACCESS_TOKEN", "")


def send_expo_batch(messages):
    """messages: list of Expo message dicts (max 100). Returns list of (status, error, ticket_id) per message."""
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    if _expo_token():
        headers["Authorization"] = f"Bearer {_expo_token()}"
    try:
        resp = requests.post(EXPO_PUSH_URL, json=messages, headers=headers, timeout=30)
        body = resp.json()
    except Exception as exc:
        return [("failed", f"Request error: {exc}", None)] * len(messages)

    if resp.status_code != 200 or "data" not in body:
        err = json.dumps(body.get("errors") or body)[:500]
        return [("failed", f"Expo error {resp.status_code}: {err}", None)] * len(messages)

    results = []
    for ticket in body["data"]:
        if ticket.get("status") == "ok":
            results.append(("sent", None, ticket.get("id")))
        else:
            detail = (ticket.get("details") or {}).get("error")
            results.append(("failed", (detail or ticket.get("message") or "error")[:500], None))
    while len(results) < len(messages):
        results.append(("failed", "No response from Expo", None))
    return results


def run_campaign(campaign_id):
    """Send one campaign now. Safe to call twice: only draft/scheduled campaigns are claimed."""
    from accounts.models import Campaign, CampaignLog

    claimed = Campaign.objects.filter(pk=campaign_id, status__in=["draft", "scheduled"]).update(status="sending")
    if not claimed:
        return Campaign.objects.get(pk=campaign_id)
    camp = Campaign.objects.get(pk=campaign_id)

    try:
        filters = json.loads(camp.filters or "{}")
    except ValueError:
        filters = {}

    audience = build_audience(filters)
    body_template = plain_text(camp.message)
    messages, logs_meta, invalid = [], [], 0
    for row in audience:
        token = normalize_token(row.get("fcm_token"))
        if not token:
            invalid += 1
            logs_meta.append((row["ProfileId"], row.get("fcm_token"), "failed", "Not an Expo push token", None))
            continue
        messages.append({
            "to": token,
            "title": render_message(camp.title, row),
            "body": render_message(body_template, row),
            "sound": "default",
            "data": {"campaign_id": camp.id},
        })
        logs_meta.append((row["ProfileId"], token, None, None, None))

    # send in batches and attach the results to the right log rows
    send_idx = [i for i, m in enumerate(logs_meta) if m[2] is None]
    for start in range(0, len(messages), EXPO_BATCH_SIZE):
        batch = messages[start:start + EXPO_BATCH_SIZE]
        results = send_expo_batch(batch)
        for offset, (st, err, ticket) in enumerate(results):
            i = send_idx[start + offset]
            pid, tok, _, _, _ = logs_meta[i]
            logs_meta[i] = (pid, tok, st, err, ticket)

    CampaignLog.objects.bulk_create([
        CampaignLog(campaign_id=camp.id, profile_id=pid, push_token=tok, status=st or "failed", error=err, ticket_id=tid)
        for pid, tok, st, err, tid in logs_meta
    ])
    sent = sum(1 for m in logs_meta if m[2] == "sent")
    failed = len(logs_meta) - sent

    camp.total_audience = len(audience)
    camp.sent_count = sent
    camp.failed_count = failed
    camp.sent_at = timezone.now()
    if not audience:
        camp.status, camp.note = "failed", "No matching users with a push token"
    elif sent == 0:
        camp.status, camp.note = "failed", "All sends failed - check campaign logs"
    else:
        camp.status, camp.note = "sent", None
    camp.save()
    return camp