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

        # ---- Marital status: ids (e.g. "1,2") or names (e.g. "Not married", "Divorce") ----
        marital = _as_list(f.get("marital_status"))
        if marital:
            ids = [m for m in marital if m.isdigit()]
            names = [m.lower() for m in marital if not m.isdigit()]
            parts = []
            if ids:
                parts.append("ld.Profile_marital_status IN (%s)" % ",".join(["%s"] * len(ids)))
                params += ids
            if names:
                parts.append(
                    "EXISTS (SELECT 1 FROM maritalstatusmaster ms WHERE ms.StatusId = ld.Profile_marital_status "
                    "AND LOWER(ms.MaritalStatus) IN (%s))" % ",".join(["%s"] * len(names)))
                params += names
            where.append("(" + " OR ".join(parts) + ")")

        # ---- Location: state (ids or names) and city (text, partial match, several allowed) ----
        states = _as_list(f.get("state"))
        if states:
            ids = [x for x in states if x.isdigit()]
            names = [x.lower() for x in states if not x.isdigit()]
            parts = []
            if ids:
                parts.append("ld.Profile_state IN (%s)" % ",".join(["%s"] * len(ids)))
                params += ids
            if names:
                parts.append(
                    "EXISTS (SELECT 1 FROM masterstate st WHERE st.id = ld.Profile_state "
                    "AND LOWER(st.name) IN (%s))" % ",".join(["%s"] * len(names)))
                params += names
            where.append("(" + " OR ".join(parts) + ")")
        cities = _as_list(f.get("city"))
        if cities:
            where.append("(" + " OR ".join(["LOWER(ld.Profile_city) LIKE %s"] * len(cities)) + ")")
            params += [f"%{c.lower()}%" for c in cities]

        # ---- Plan category: plan ids (e.g. "1,14,2") or plan names (e.g. "Gold", "Gold Plus") ----
        plans = _as_list(f.get("plan_ids")) or _as_list(f.get("plans"))
        if plans:
            ids = [x for x in plans if x.isdigit()]
            names = [x.lower() for x in plans if not x.isdigit()]
            parts = []
            if ids:
                parts.append("ld.Plan_id IN (%s)" % ",".join(["%s"] * len(ids)))
                params += ids
            if names:
                parts.append("LOWER(pl.plan_name) IN (%s)" % ",".join(["%s"] * len(names)))
                params += names
            where.append("(" + " OR ".join(parts) + ")")

        # ---- Family status: ids from masterfamilystatus (e.g. "1,2") ----
        if _as_list(f.get("family_status")):
            ids = [x for x in _as_list(f.get("family_status")) if x.isdigit()]
            if ids:
                where.append(
                    "EXISTS (SELECT 1 FROM profile_familydetails pf WHERE pf.profile_id = ld.ProfileId "
                    "AND pf.family_status IN (%s))" % ",".join(["%s"] * len(ids)))
                params += ids
            else:
                where.append("1 = 0")

        # ---- Education & profession: company, business (partial text), annual income range (ids) ----
        edu, edu_params = [], []
        for column in ("company_name", "business_name"):
            text = str(f.get(column) or "").strip()
            if text:
                edu.append(f"INSTR(LOWER(pe.{column}), %s) > 0")
                edu_params.append(text.lower())
        # highest education: ids are mastereducation.RowId (e.g. "1,2")
        if _as_list(f.get("highest_education")):
            ids = [x for x in _as_list(f.get("highest_education")) if x.isdigit()]
            if ids:
                edu.append("pe.highest_education IN (%s)" % ",".join(["%s"] * len(ids)))
                edu_params += ids
            else:
                edu.append("1 = 0")
        income_min = str(f.get("min_annual_income") or "").strip()
        income_max = str(f.get("max_annual_income") or "").strip()
        if income_min.isdigit() or income_max.isdigit():
            edu.append("CAST(pe.anual_income AS UNSIGNED) > 0")
        if income_min.isdigit():
            edu.append("CAST(pe.anual_income AS UNSIGNED) >= %s")
            edu_params.append(int(income_min))
        if income_max.isdigit():
            edu.append("CAST(pe.anual_income AS UNSIGNED) <= %s")
            edu_params.append(int(income_max))
        if edu:
            where.append("EXISTS (SELECT 1 FROM profile_edudetails pe WHERE pe.profile_id = ld.ProfileId AND "
                         + " AND ".join(edu) + ")")
            params += edu_params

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

# =====================================================================================
# NEW PROFILE MATCHES  (everything below is new - nothing above was changed)
# A newly registered profile -> list the existing profiles it matches -> admin ticks
# some -> manual push -> one log row per person in campaign_match_logs.
#   scenario 1: existing profiles that match what the NEW profile wants
#   scenario 2: existing profiles whose own preferences the NEW profile fits
# =====================================================================================
NEW_MATCH_TITLE = "New Profile Match"
NEW_MATCH_SCENARIOS = (1, 2)
_ID_CHUNK = 500


def default_new_match_message(scenario, new_gender):
    """Sample texts from the requirement; scenario 2 says male/female."""
    who = "female" if str(new_gender or "").lower() == "female" else "male"
    if int(scenario) == 2:
        return (f"Good News! A new {who} profile has recently registered on Vysyamala and matches your "
                "partner preferences. Explore the profile and see if it is the right match for you!")
    return ("Good News! A new profile has been registered that matches your partner preferences. "
            "Log in to Vysyamala and explore the profile now!")


def _rows(sql, params=None):
    with connection.cursor() as cur:
        cur.execute(sql, params or [])
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


def get_new_profile(profile_id):
    rows = _rows(
        "SELECT ProfileId, Profile_name, Gender, Profile_city, status, DateOfJoin, "
        "TIMESTAMPDIFF(YEAR, Profile_dob, CURDATE()) AS age "
        "FROM logindetails WHERE ProfileId = %s LIMIT 1", [profile_id])
    return rows[0] if rows else None


def list_new_profiles(days=30, status=None, search=None, limit=200):
    """Recently registered APPROVED profiles for the 'New Profile Matches' list (date filter = days)."""
    where = ["DATE(ld.DateOfJoin) >= DATE_SUB(CURDATE(), INTERVAL %s DAY)"]
    params = [int(days)]
    where.append("ld.status = 1")                       # Approved profiles only (pending / newly registered excluded)
    if search:
        where.append("(ld.ProfileId LIKE %s OR ld.Profile_name LIKE %s)")
        params += [f"%{search.strip()}%"] * 2
    sql = (
        "SELECT ld.ProfileId, ld.Profile_name, ld.Gender, ld.Profile_city, ld.status, ld.DateOfJoin, "
        "TIMESTAMPDIFF(YEAR, ld.Profile_dob, CURDATE()) AS age, "
        "EXISTS (SELECT 1 FROM profile_partner_pref pp WHERE pp.profile_id = ld.ProfileId) AS has_preferences, "
        "(SELECT COUNT(*) FROM campaign_match_logs l WHERE l.new_profile_id = ld.ProfileId "
        " AND l.status = 'sent') AS sent_count "
        "FROM logindetails ld WHERE " + " AND ".join(where) +
        " ORDER BY ld.DateOfJoin DESC LIMIT %s"
    )
    params.append(int(limit))
    return _rows(sql, params)


def _forward_match_ids(profile_id, gender):
    """Scenario 1 - REUSES the existing matching code (same as the admin 'matching profiles' list)."""
    from accounts.models import Get_profiledata_Matching
    _details, _total, all_ids = Get_profiledata_Matching.get_profile_list(
        gender=gender, profile_id=profile_id, start=0, per_page=1000000)
    return list(dict.fromkeys(all_ids.values()))           # keeps order, no duplicates


# Age window the other person's own preference allows (same rule as the forward matching code):
#   male  looks for a woman born 0..N years AFTER him,  female looks for a man born 0..N years BEFORE her
_REV_AGE_DIFF = "IF(CAST(b.pref_age_differences AS UNSIGNED) > 0, CAST(b.pref_age_differences AS UNSIGNED), 5)"

_REVERSE_SQL = """
SELECT DISTINCT a.ProfileId
FROM logindetails a
JOIN profile_partner_pref b ON b.profile_id = a.ProfileId
JOIN logindetails n ON n.ProfileId = %s
JOIN profile_edudetails fn ON fn.profile_id = n.ProfileId
JOIN profile_familydetails c_n ON c_n.profile_id = n.ProfileId
JOIN profile_horoscope hn ON hn.profile_id = n.ProfileId
LEFT JOIN profile_familydetails c ON c.profile_id = a.ProfileId
LEFT JOIN mastergothram_names_single mgs_a ON mgs_a.id = c.suya_gothram_admin
LEFT JOIN mastergothram_names_single mgs_n ON mgs_n.id = c_n.suya_gothram_admin
WHERE LOWER(a.Gender) IN ('male', 'female')
  AND LOWER(a.Gender) <> LOWER(n.Gender)
  AND a.ProfileId <> n.ProfileId
  AND a.status = 1

  -- age
  AND (
        (LOWER(a.Gender) = 'male'
            AND n.Profile_dob BETWEEN a.Profile_dob AND DATE_ADD(a.Profile_dob, INTERVAL {age} YEAR))
     OR (LOWER(a.Gender) = 'female'
            AND n.Profile_dob BETWEEN DATE_SUB(a.Profile_dob, INTERVAL {age} YEAR) AND a.Profile_dob)
  )
  -- height
  AND (b.pref_height_from IS NULL OR b.pref_height_from IN ('', '0')
       OR CAST(n.Profile_height AS DECIMAL(10,2)) >= CAST(b.pref_height_from AS DECIMAL(10,2)))
  AND (b.pref_height_to IS NULL OR b.pref_height_to IN ('', '0')
       OR CAST(n.Profile_height AS DECIMAL(10,2)) <= CAST(b.pref_height_to AS DECIMAL(10,2)))
  -- marital status
  AND (b.pref_marital_status IS NULL OR b.pref_marital_status = ''
       OR FIND_IN_SET(n.Profile_marital_status, b.pref_marital_status) > 0)
  -- education
  AND (b.pref_education IS NULL OR b.pref_education = ''
       OR FIND_IN_SET(fn.highest_education, b.pref_education) > 0)
  -- annual income: min only, max only or both (profile with no income is not excluded, like the forward code)
  AND (fn.anual_income IS NULL OR fn.anual_income = ''
       OR (
            (b.pref_anual_income IS NULL OR b.pref_anual_income IN ('', '0', 'null')
                OR CAST(fn.anual_income AS UNSIGNED) >= CAST(b.pref_anual_income AS UNSIGNED))
        AND (b.pref_anual_income_max IS NULL OR b.pref_anual_income_max IN ('', '0', 'null')
                OR CAST(fn.anual_income AS UNSIGNED) <= CAST(b.pref_anual_income_max AS UNSIGNED))
       ))
  -- chevvai dosham
  AND (LOWER(IFNULL(b.pref_chevvai, '')) NOT IN ('yes', 'no')
       OR (LOWER(b.pref_chevvai) = 'yes' AND (LOWER(hn.calc_chevvai_dhosham) IN ('yes', 'true', '1')
            OR hn.calc_chevvai_dhosham IS NULL OR hn.calc_chevvai_dhosham = ''))
       OR (LOWER(b.pref_chevvai) = 'no' AND (LOWER(hn.calc_chevvai_dhosham) IN ('no', 'false', '2')
            OR hn.calc_chevvai_dhosham IS NULL OR hn.calc_chevvai_dhosham = '')))
  -- ragu / kethu dosham
  AND (LOWER(IFNULL(b.pref_ragukethu, '')) NOT IN ('yes', 'no')
       OR (LOWER(b.pref_ragukethu) = 'yes' AND (LOWER(hn.calc_raguketu_dhosham) IN ('yes', 'true', '1')
            OR hn.calc_raguketu_dhosham IS NULL OR hn.calc_raguketu_dhosham = ''))
       OR (LOWER(b.pref_ragukethu) = 'no' AND (LOWER(hn.calc_raguketu_dhosham) IN ('no', 'false', '2')
            OR hn.calc_raguketu_dhosham IS NULL OR hn.calc_raguketu_dhosham = '')))
  -- foreign interest
  AND (LOWER(IFNULL(b.pref_foreign_intrest, '')) NOT IN ('yes', 'no')
       OR (LOWER(b.pref_foreign_intrest) = 'yes'
            AND ((fn.work_country <> '1' AND fn.work_country IS NOT NULL AND fn.work_country <> '')
              OR (n.Profile_country <> '1' AND n.Profile_country IS NOT NULL AND n.Profile_country <> '')))
       OR (LOWER(b.pref_foreign_intrest) = 'no'
            AND n.Profile_country = '1'
            AND (fn.work_country = '1' OR fn.work_country IS NULL OR fn.work_country = '')))
  -- family status
  AND (b.pref_family_status IS NULL OR b.pref_family_status = ''
       OR c_n.family_status IS NULL OR c_n.family_status = ''
       OR FIND_IN_SET(c_n.family_status, b.pref_family_status) > 0)
  -- state
  AND (b.pref_state IS NULL OR b.pref_state = ''
       OR n.Profile_state IS NULL OR n.Profile_state = ''
       OR FIND_IN_SET(fn.work_state, b.pref_state) > 0
       OR FIND_IN_SET(n.Profile_state, b.pref_state) > 0)
  -- star - rasi
  AND (b.pref_porutham_star_rasi IS NULL OR b.pref_porutham_star_rasi = ''
       OR FIND_IN_SET(CONCAT(hn.birthstar_name, '-', hn.birth_rasi_name), b.pref_porutham_star_rasi) > 0)
  -- degree / field of study
  AND (b.degree IS NULL OR b.degree = '' OR fn.degree IS NULL OR fn.degree = ''
       OR fn.degree IN ('0', '86') OR FIND_IN_SET(fn.degree, b.degree) > 0)
  AND (b.pref_fieldof_study IS NULL OR b.pref_fieldof_study = ''
       OR FIND_IN_SET(fn.field_ofstudy, b.pref_fieldof_study) > 0)
  -- same gothram is not a match (same rule as the forward code; it is symmetric)
  AND (CASE
         WHEN c_n.suya_gothram_admin IS NOT NULL AND CAST(c_n.suya_gothram_admin AS CHAR) NOT IN ('', '0') THEN
              (CAST(c_n.suya_gothram_admin AS CHAR) = '103'
               OR c.suya_gothram_admin IS NULL OR CAST(c.suya_gothram_admin AS CHAR) = ''
               OR CAST(c.suya_gothram_admin AS CHAR) = '334'
               OR mgs_a.gothram_id IS NULL OR mgs_n.gothram_id IS NULL
               OR mgs_a.gothram_id <> mgs_n.gothram_id)
         WHEN c_n.suya_gothram IS NOT NULL AND c_n.suya_gothram <> '' THEN
              (c.suya_gothram IS NULL OR c.suya_gothram = '' OR c.suya_gothram <> c_n.suya_gothram)
         ELSE 1
       END)
ORDER BY a.ProfileId
""".format(age=_REV_AGE_DIFF)


def _reverse_match_ids(profile_id):
    """Scenario 2 - NEW: existing profiles whose own partner preferences the new profile satisfies."""
    return [r["ProfileId"] for r in _rows(_REVERSE_SQL, [profile_id])]


def _recipient_rows(ids):
    """Display + token info for a list of profile ids (chunked). Token is returned only for internal use."""
    out = {}
    for i in range(0, len(ids), _ID_CHUNK):
        chunk = ids[i:i + _ID_CHUNK]
        sql = (
            "SELECT ld.ProfileId, ld.Profile_name, ld.Profile_city, ld.fcm_token, ld.status, pl.plan_name, "
            "TIMESTAMPDIFF(YEAR, ld.Profile_dob, CURDATE()) AS age "
            "FROM logindetails ld LEFT JOIN plan_master pl ON pl.id = ld.Plan_id "
            "WHERE ld.ProfileId IN (%s)" % ",".join(["%s"] * len(chunk))
        )
        for r in _rows(sql, chunk):
            out[r["ProfileId"]] = r
    return out


def _last_log_map(new_profile_id, scenario, ids):
    """recipient_id -> latest log row (for 'already notified' + who received / who did not)."""
    from accounts.models import CampaignMatchLog
    last = {}
    qs = CampaignMatchLog.objects.filter(new_profile_id=new_profile_id, scenario=scenario,
                                         recipient_id__in=ids).order_by("id")
    for lg in qs:
        last[lg.recipient_id] = lg
    return last


def get_new_profile_matches(new_profile_id, scenario):
    """Returns (matches, error). Option B: EVERY match is listed, with push Yes/No."""
    me = get_new_profile(new_profile_id)
    if not me:
        return None, "Profile not found"
    has_pref = _rows("SELECT 1 AS x FROM profile_partner_pref WHERE profile_id = %s LIMIT 1", [new_profile_id])
    if scenario == 1 and not has_pref:
        return [], "This profile has no partner preferences yet"

    ids = _forward_match_ids(new_profile_id, me["Gender"]) if scenario == 1 else _reverse_match_ids(new_profile_id)
    info = _recipient_rows(ids)
    last = _last_log_map(new_profile_id, scenario, ids)

    matches = []
    for pid in ids:
        r = info.get(pid)
        if not r:
            continue
        has_token = normalize_token(r.get("fcm_token")) is not None
        lg = last.get(pid)
        matches.append({
            "profile_id": pid,
            "profile_name": r.get("Profile_name"),
            "age": r.get("age"),
            "city": r.get("Profile_city"),
            "plan": r.get("plan_name"),
            "has_push_token": has_token,                 # false -> grey out, cannot be ticked
            "push": "Yes" if has_token else "No",
            "already_notified": bool(lg and lg.status == "sent"),
            "last_status": lg.status if lg else None,    # sent / failed / not_sent / None (never tried)
            "last_error": lg.error if lg else None,
            "last_sent_at": lg.created_at.isoformat() if lg and lg.created_at else None,
        })
    return matches, None


BELL_TYPE = "new_profile_match"


def _create_bells(new_profile_id, scenario, logs, resend):
    """In-app bell for every ticked person (with or without a push token). Reuses profile_notifications."""
    from authentication.models import Profile_notification

    have = set()
    # a retry after a failed push (same match type) must not add the same bell twice
    retry = [] if resend else [
        i for i, lg in _last_log_map(new_profile_id, scenario, [lg["recipient_id"] for lg in logs]).items()
        if lg.status == "failed"]
    if retry:
        have = set(Profile_notification.objects.filter(
            from_profile_id=new_profile_id, notification_type=BELL_TYPE,
            profile_id__in=retry,
        ).values_list("profile_id", "to_message"))

    Profile_notification.objects.bulk_create([
        Profile_notification(profile_id=lg["recipient_id"], from_profile_id=new_profile_id,
                             notification_type=BELL_TYPE, message_titile=lg["title"],
                             to_message=lg["message"], is_read=False, is_clear=0)
        for lg in logs if (lg["recipient_id"], lg["message"]) not in have
    ])


def send_new_profile_push(new_profile_id, scenario, recipient_ids, message=None, title=None,
                          sent_by=None, resend=False):
    """Manual push to the ticked matches only. Always writes one campaign_match_logs row per person tried."""
    from accounts.models import CampaignMatchLog

    me = get_new_profile(new_profile_id)
    if not me:
        return None, "Profile not found"

    matches, err = get_new_profile_matches(new_profile_id, scenario)
    if err and not matches:
        return None, err
    allowed = {m["profile_id"]: m for m in matches}

    wanted = list(dict.fromkeys(str(i).strip() for i in recipient_ids if str(i).strip()))
    not_a_match = [p for p in wanted if p not in allowed]           # never send to anyone outside the match list
    chosen = [p for p in wanted if p in allowed]
    already = [p for p in chosen if allowed[p]["already_notified"]] if not resend else []
    chosen = [p for p in chosen if p not in already]

    title = (title or "").strip() or NEW_MATCH_TITLE
    body_template = plain_text(message) or default_new_match_message(scenario, me["Gender"])
    info = _recipient_rows(chosen)

    logs, to_send = [], []                                          # to_send: (index in logs, expo message)
    for pid in chosen:
        row = info.get(pid) or {}
        token = normalize_token(row.get("fcm_token"))
        body = render_message(body_template, row)
        ttl = render_message(title, row)
        if not token:
            logs.append(dict(recipient_id=pid, push_token=row.get("fcm_token"), status="not_sent",
                             error="No push token", ticket_id=None, title=ttl, message=body))
            continue
        logs.append(dict(recipient_id=pid, push_token=token, status=None, error=None, ticket_id=None,
                         title=ttl, message=body))
        to_send.append((len(logs) - 1, {
            "to": token, "title": ttl, "body": body, "sound": "default",
            "data": {"type": "new_profile_match", "new_profile_id": new_profile_id, "scenario": scenario},
        }))

    # bell goes to everybody ticked; for people without a token it is their only notification
    _create_bells(new_profile_id, scenario, logs, resend)
    for lg in logs:
        if lg["status"] == "not_sent":
            lg.update(status="sent", error="Bell only (no push token)")

    for start in range(0, len(to_send), EXPO_BATCH_SIZE):
        batch = to_send[start:start + EXPO_BATCH_SIZE]
        results = send_expo_batch([m for _, m in batch])
        for (idx, _), (st, e, ticket) in zip(batch, results):
            logs[idx].update(status=st, error=e, ticket_id=ticket)

    CampaignMatchLog.objects.bulk_create([
        CampaignMatchLog(new_profile_id=new_profile_id, scenario=scenario, sent_by=sent_by, **lg)
        for lg in logs
    ])

    def _count(s):
        return sum(1 for lg in logs if lg["status"] == s)

    return {
        "new_profile_id": new_profile_id,
        "scenario": scenario,
        "selected": len(wanted),
        "sent": _count("sent"),
        "failed": _count("failed"),
        "not_sent_no_token": _count("not_sent"),
        "bell_only": len(logs) - len(to_send),
        "skipped_already_notified": already,
        "ignored_not_in_match_list": not_a_match,
        "results": [{"profile_id": lg["recipient_id"], "status": lg["status"], "error": lg["error"]} for lg in logs],
    }, None