"""
The only data Claude can query: five datasets built as SQL CTEs that are
prepended to every query.

- Masking happens HERE, before Claude's SQL runs, so a query can't reshape a
  column to get around it (customer names -> "U*** G***", mobiles ->
  "98xxxxx271"). Patient names / test results / documents are not exposed.
- Visibility happens HERE: rows are limited to what the connected CRM user may
  see (all for view-all roles, otherwise their own + their team's), the same
  rule as the dashboard and booking list.
- Times are converted to India time (Asia/Kolkata); `*_date` columns are IST dates.

Raw tables are referenced schema-qualified (public.*); the query runner sets
search_path so an unqualified raw table name in Claude's SQL can't resolve.

Production: the same SELECTs are installed as security-barrier views in schema
`mcp` (migration 0002), read through a dedicated read-only DB role that can
read nothing else (`manage.py claude_connector_dbsetup`). Without that role
(local dev), the same SQL is used as CTEs with the checker as the main guard.
"""
from __future__ import annotations

from typing import Any

IST = "'Asia/Kolkata'"

# Customer names / mobiles are masked; staff names are not (internal users).
_MASK_USER_NAME = (
    "concat_ws(' ', left(nullif(trim(u.first_name), ''), 1) || '***', "
    "left(nullif(trim(u.last_name), ''), 1) || '***')"
)
_MASK_MOBILE = (
    "CASE WHEN length(coalesce({col}, '')) >= 6 "
    "THEN left({col}, 2) || 'xxxxx' || right({col}, 3) ELSE 'xxxxx' END"
)


_MASK_EMAIL = (
    "CASE WHEN coalesce({col}, '') = '' THEN NULL "
    "WHEN position('@' in {col}) > 1 "
    "THEN left(split_part({col}, '@', 1), 1) || '***@' || split_part({col}, '@', 2) "
    "ELSE '***' END"
)


# Free-text staff notes: first 300 chars, digit runs that look like phone numbers masked.
_MASK_NOTES = (
    "nullif(left(regexp_replace(coalesce({col}, ''), '[+]?[0-9][0-9 -]{{8,}}[0-9]', 'xxxxxxxxxx', 'g'), 300), '')"
)


def _staff_for_role(role: str) -> str:
    """Comma-separated names of staff with `role` assigned to booking b."""
    return f"""(
        SELECT string_agg(trim(concat_ws(' ', su.first_name, su.last_name)), ', ')
        FROM public.bookings_booking_assigned_users au
        JOIN public.users_user su ON su.id = au.user_id
        JOIN public.users_role sr ON sr.id = su.role_id
        WHERE au.booking_id = b.id AND sr.name = '{role}'
    )"""


def bookings_select(booking_scope: str) -> str:
    return f"""
        SELECT
            b.ref_id                                   AS ref_id,
            b.user_id                                  AS customer_id,
            b.status                                   AS status,
            b.customer_status                          AS customer_status,
            b.payment_status                           AS payment_status,
            b.payment_method                           AS payment_method,
            b.base_total                               AS base_total,
            b.offer_total                              AS offer_total,
            b.discount_amount                          AS discount_amount,
            b.final_amount                             AS final_amount,
            (b.created_at AT TIME ZONE {IST})          AS created_at_ist,
            (b.created_at AT TIME ZONE {IST})::date    AS created_date,
            b.scheduled_date                           AS scheduled_date,
            b.scheduled_time_slot                      AS time_slot,
            l.city                                     AS city,
            l.state                                    AS state,
            l.pincode                                  AS pincode,
            {_MASK_USER_NAME}                          AS customer_name,
            {_MASK_MOBILE.format(col='u.mobile')}      AS customer_mobile,
            (SELECT count(*) FROM public.bookings_bookingitem bi WHERE bi.booking_id = b.id) AS tests_count,
            (SELECT trim(concat_ws(' ', cu.first_name, cu.last_name))
               FROM public.bookings_bookingactiontracker t
               JOIN public.users_user cu ON cu.id = t.user_id
              WHERE t.booking_id = b.id AND t.action = 'create' ORDER BY t.created_at LIMIT 1) AS created_by,
            {_staff_for_role('Agent')}                 AS agent_name,
            {_staff_for_role('Team Lead')}             AS team_lead_name,
            {_staff_for_role('Root Manager')}          AS root_manager_name,
            {_staff_for_role('Phlebo')}                AS phlebo_name,
            {_staff_for_role('Report Uploader')}       AS report_uploader_name,
            {_staff_for_role('Health Manager')}        AS health_manager_name
        FROM public.bookings_booking b
        LEFT JOIN public.users_user u ON u.id = b.user_id
        LEFT JOIN public.users_address a ON a.id = b.address_id
        LEFT JOIN public.users_location l ON l.id = a.location_id
        WHERE b.is_active AND ({booking_scope})"""


def payments_select(booking_scope: str) -> str:
    return f"""
        SELECT
            p.id::text                                 AS payment_id,
            b.ref_id                                   AS booking_ref,
            p.amount                                   AS amount,
            p.status                                   AS status,
            p.method                                   AS method,
            (p.created_at AT TIME ZONE {IST})          AS created_at_ist,
            (p.created_at AT TIME ZONE {IST})::date    AS created_date,
            (coalesce(p.gateway_payment_id, '') <> '') AS has_gateway_payment_id,
            (coalesce(p.file_url, '') <> '')           AS has_receipt,
            {_MASK_NOTES.format(col='p.remarks')}      AS remarks,
            CASE WHEN p.user_id IS NULL THEN NULL
                 WHEN pu.role_id IS NULL THEN 'Customer'
                 ELSE trim(concat_ws(' ', pu.first_name, pu.last_name)) END AS recorded_by,
            (p.updated_at AT TIME ZONE {IST})          AS updated_at_ist
        FROM public.payments_bookingpayment p
        JOIN public.bookings_booking b ON b.id = p.booking_id
        LEFT JOIN public.users_user pu ON pu.id = p.user_id
        WHERE b.is_active AND ({booking_scope})"""


def booking_history_select(booking_scope: str) -> str:
    """The CRM's booking activity log (one row per action on a booking)."""
    return f"""
        SELECT
            t.id::text                                 AS history_id,
            b.ref_id                                   AS booking_ref,
            CASE t.action
                WHEN 'update_status' THEN 'status_change'
                WHEN 'update_payment' THEN 'payment_update'
                WHEN 'update_agent' THEN 'staff_assigned'
                WHEN 'agent_change' THEN 'staff_assigned'
                ELSE t.action END                      AS action,
            t.action                                   AS raw_action,
            CASE WHEN t.user_id IS NULL THEN 'System'
                 WHEN au.role_id IS NULL THEN 'Customer'
                 ELSE trim(concat_ws(' ', au.first_name, au.last_name)) END AS done_by,
            CASE WHEN t.user_id IS NULL THEN NULL
                 ELSE coalesce(ar.name, 'Customer') END AS done_by_role,
            CASE WHEN starts_with(coalesce(t.notes, ''), 'Following are booked items')
                 THEN '[verification snapshot of booked items - hidden, contains patient names]'
                 ELSE {_MASK_NOTES.format(col='t.notes')} END AS notes,
            nullif(t.from_status, '')                  AS from_status,
            nullif(t.to_status, '')                    AS to_status,
            nullif(t.from_payment_status, '')          AS from_payment_status,
            nullif(t.to_payment_status, '')            AS to_payment_status,
            (t.created_at AT TIME ZONE {IST})          AS created_at_ist,
            (t.created_at AT TIME ZONE {IST})::date    AS created_date
        FROM public.bookings_bookingactiontracker t
        JOIN public.bookings_booking b ON b.id = t.booking_id
        LEFT JOIN public.users_user au ON au.id = t.user_id
        LEFT JOIN public.users_role ar ON ar.id = au.role_id
        WHERE b.is_active AND ({booking_scope})"""


def enquiries_select(enquiry_scope: str) -> str:
    return f"""
        SELECT
            e.id                                       AS enquiry_id,
            concat_ws(' ',
                left(nullif(split_part(trim(e.name), ' ', 1), ''), 1) || '***',
                left(nullif(split_part(trim(e.name), ' ', 2), ''), 1) || '***') AS customer_name,
            {_MASK_MOBILE.format(col='e.mobile')}      AS customer_mobile,
            left(e.enquiry, 300)                       AS enquiry_text,
            CASE WHEN ag.first_name = 'Online' THEN 'Online (website)'
                 ELSE trim(concat_ws(' ', ag.first_name, ag.last_name)) END AS agent_name,
            e.is_active                                AS is_open,
            (e.created_at AT TIME ZONE {IST})          AS created_at_ist,
            (e.created_at AT TIME ZONE {IST})::date    AS created_date
        FROM public.notifications_enquiry e
        LEFT JOIN public.users_user ag ON ag.id = e.agent_id
        WHERE {enquiry_scope}"""


def users_select(user_scope: str) -> str:
    """CRM users. Staff (have a role) shown in full; customers (no role) masked."""
    is_customer = "u.role_id IS NULL"
    return f"""
        SELECT
            u.id                                       AS user_id,
            ({is_customer})                            AS is_customer,
            coalesce(r.name, 'Customer')               AS role,
            CASE WHEN {is_customer} THEN {_MASK_USER_NAME}
                 ELSE trim(concat_ws(' ', u.first_name, u.last_name)) END AS name,
            CASE WHEN {is_customer} THEN {_MASK_MOBILE.format(col='u.mobile')}
                 ELSE u.mobile END                     AS mobile,
            CASE WHEN {is_customer} THEN {_MASK_EMAIL.format(col='u.email')}
                 ELSE u.email END                      AS email,
            CASE WHEN {is_customer} THEN NULL ELSE u.user_code END AS user_code,
            CASE WHEN {is_customer} THEN NULL
                 ELSE trim(concat_ws(' ', pu.first_name, pu.last_name)) END AS reports_to,
            u.is_active                                AS is_active,
            (u.created_at AT TIME ZONE {IST})          AS created_at_ist,
            (u.created_at AT TIME ZONE {IST})::date    AS created_date
        FROM public.users_user u
        LEFT JOIN public.users_role r ON r.id = u.role_id
        LEFT JOIN public.users_user pu ON pu.id = u.parent_id
        WHERE {user_scope}"""


# --- Dev / fallback mode: datasets as CTEs, scope bound as a query parameter ---
def dataset_ctes(visible_user_ids: list[int] | None) -> tuple[str, dict[str, Any]]:
    """
    Return ("WITH bookings AS (...), payments AS (...), booking_history AS (...), ...", params).
    `visible_user_ids` None = see everything (view-all roles).
    Used only when the read-only DB role / views aren't set up (local dev).
    """
    params: dict[str, Any] = {}
    if visible_user_ids is None:
        booking_scope = "TRUE"
        enquiry_scope = "TRUE"
        user_scope = "TRUE"
    else:
        params["mcp_visible_ids"] = list(visible_user_ids)
        booking_scope = (
            "b.id IN (SELECT booking_id FROM public.bookings_booking_assigned_users "
            "WHERE user_id = ANY(%(mcp_visible_ids)s))"
        )
        enquiry_scope = "e.agent_id = ANY(%(mcp_visible_ids)s)"
        # own team (staff) + customers of bookings this user can see
        user_scope = (
            "(u.id = ANY(%(mcp_visible_ids)s) OR u.id IN (SELECT b2.user_id FROM public.bookings_booking b2 "
            "WHERE b2.id IN (SELECT booking_id FROM public.bookings_booking_assigned_users "
            "WHERE user_id = ANY(%(mcp_visible_ids)s))))"
        )
    ctes = [
        f"bookings AS NOT MATERIALIZED ({bookings_select(booking_scope)}\n    )",
        f"payments AS NOT MATERIALIZED ({payments_select(booking_scope)}\n    )",
        f"booking_history AS NOT MATERIALIZED ({booking_history_select(booking_scope)}\n    )",
        f"enquiries AS NOT MATERIALIZED ({enquiries_select(enquiry_scope)}\n    )",
        f"users AS NOT MATERIALIZED ({users_select(user_scope)}\n    )",
    ]
    return "WITH " + ",\n".join(ctes), params


# --- Production mode: real views in schema `mcp`, scope from a session setting ---
# The runner sets `mcp.visible_ids` per query (SET LOCAL via set_config) to
# 'all' or a comma-separated list of CRM user ids. Unset/empty -> no rows (fail closed).
VIEW_VISIBLE_IDS = "string_to_array(nullif(nullif(current_setting('mcp.visible_ids', true), ''), 'all'), ',')::int[]"
VIEW_IS_ALL = "coalesce(current_setting('mcp.visible_ids', true), '') = 'all'"
VIEW_BOOKING_SCOPE = (
    f"({VIEW_IS_ALL} OR b.id IN (SELECT booking_id FROM public.bookings_booking_assigned_users "
    f"WHERE user_id = ANY({VIEW_VISIBLE_IDS})))"
)
VIEW_ENQUIRY_SCOPE = f"({VIEW_IS_ALL} OR e.agent_id = ANY({VIEW_VISIBLE_IDS}))"
VIEW_USER_SCOPE = (
    f"({VIEW_IS_ALL} OR u.id = ANY({VIEW_VISIBLE_IDS}) OR u.id IN (SELECT b2.user_id FROM public.bookings_booking b2 "
    f"WHERE b2.id IN (SELECT booking_id FROM public.bookings_booking_assigned_users "
    f"WHERE user_id = ANY({VIEW_VISIBLE_IDS}))))"
)


def create_views_sql() -> str:
    """SQL creating schema `mcp` and its three security-barrier views."""
    return "\n".join([
        "CREATE SCHEMA IF NOT EXISTS mcp;",
        f"CREATE OR REPLACE VIEW mcp.bookings WITH (security_barrier = true) AS {bookings_select(VIEW_BOOKING_SCOPE)};",
        f"CREATE OR REPLACE VIEW mcp.payments WITH (security_barrier = true) AS {payments_select(VIEW_BOOKING_SCOPE)};",
        f"CREATE OR REPLACE VIEW mcp.booking_history WITH (security_barrier = true) AS {booking_history_select(VIEW_BOOKING_SCOPE)};",
        f"CREATE OR REPLACE VIEW mcp.enquiries WITH (security_barrier = true) AS {enquiries_select(VIEW_ENQUIRY_SCOPE)};",
        f"CREATE OR REPLACE VIEW mcp.users WITH (security_barrier = true) AS {users_select(VIEW_USER_SCOPE)};",
    ])


DROP_VIEWS_SQL = "DROP VIEW IF EXISTS mcp.bookings, mcp.payments, mcp.booking_history, mcp.enquiries, mcp.users; DROP SCHEMA IF EXISTS mcp;"


DATASET_NAMES = {"bookings", "payments", "booking_history", "enquiries", "users"}

# Plain-English schema handed to Claude by the `describe_data` tool.
DESCRIPTION = """
DrPathCare CRM data (read-only, PostgreSQL syntax). Query ONLY these five tables.
All *_date columns are India-time (IST) dates, and the session runs in IST,
so CURRENT_DATE / NOW() are India's today / now.
Deactivated (admin-removed) bookings are excluded from bookings, payments and
booking_history.
Customer (no-role user) names, mobiles and emails are masked everywhere; staff details
are shown. Patient details are not available.

TABLE bookings  (one row per booking)
  ref_id               booking reference, e.g. dp2612050066
  customer_id          = users.user_id of the customer who booked
  status               workflow stage: open, rescheduled, verified, root_manager,
                       phlebo, sample_collected, payment_collected, report_uploaded,
                       health_manager, dietitian, completed, cancelled
  customer_status      status shown to the customer (registered, verified,
                       payment_collected, sample_collected, report_uploaded, cancelled …)
  payment_status       pending, initiated, success, failed, refunded, not_required
  payment_method       cash, upi, online (null until paid / link sent)
  base_total           list price before offers (₹)
  offer_total          price after test offers (₹)
  discount_amount      total discount (coupon + admin) (₹)
  final_amount         amount the customer pays (₹)  <- use this for revenue
  created_at_ist       when the booking was created (IST timestamp)
  created_date         IST date the booking was created
  scheduled_date       date of the home collection
  time_slot            collection time slot text
  city, state, pincode collection location
  customer_name        masked, e.g. "U*** G***"
  customer_mobile      masked, e.g. "98xxxxx271"
  tests_count          number of tests/profiles/packages in the booking
  created_by           staff member who created it
  agent_name, team_lead_name, root_manager_name, phlebo_name,
  report_uploader_name, health_manager_name
                       staff currently assigned in that role (comma-separated)

TABLE payments  (one row per payment attempt / record)
  payment_id, booking_ref (= bookings.ref_id)
  amount (₹), status (pending, initiated, success, failed, refunded),
  method (cash, upi, online), created_at_ist, created_date,
  has_gateway_payment_id (online payment confirmed by Razorpay), has_receipt,
  remarks (staff note, first 300 chars), recorded_by (staff who recorded it;
  'Customer' = paid online by the customer), updated_at_ist (last change)

TABLE booking_history  (the CRM's activity log: one row per action on a booking)
  history_id, booking_ref (= bookings.ref_id)
  action               status_change (booking moved to another stage), payment_update,
                       staff_assigned, bulk_update (CRM bulk action: status /
                       reassign / reschedule), add_remark, create, cancel,
                       reschedule, add_item, remove_item, item_update, update, other
  raw_action           the action code exactly as stored
  done_by              staff member who did it ('System' = automatic,
                       'Customer' = customer via website/app)
  done_by_role         that staff member's role
  notes                remark typed with the action (first 300 chars; phone numbers
                       masked)
  from_status, to_status, from_payment_status, to_payment_status
                       the change made by that action, NULL when the action changed
                       nothing or the row is older than this feature (before
                       2026-12-19 on the local copy; live: before its deploy date).
                       Use them for stage timings, e.g. time from phlebo →
                       sample_collected.
  created_at_ist, created_date (IST)
  Use it for: who handled a booking and when, how many status changes / payment
  updates someone made per day, time between creation and later actions.

TABLE enquiries  (callback / lead requests)
  enquiry_id, customer_name (masked), customer_mobile (masked),
  enquiry_text (first 300 chars), agent_name ("Online (website)" = website form),
  is_open (true = still pending), created_at_ist, created_date

TABLE users  (CRM users: staff and customers)
  user_id              join key (bookings.customer_id = users.user_id)
  is_customer          true = customer (no CRM role); false = staff member
  role                 staff role (Admin, Manager, Team Lead, Agent, Verifier, Root Manager,
                       Phlebo, Report Uploader, Health Manager, Dietitian, Super Manager)
                       or 'Customer'
  name, mobile, email  staff: shown in full; customers: masked ("U*** G***",
                       "98xxxxx271", "j***@gmail.com")
  user_code            staff agent/employee code (null for customers)
  reports_to           staff member's manager / parent (null for customers)
  is_active, created_at_ist, created_date
  Staff names here match the *_name columns in bookings (e.g. bookings.agent_name).

Business rules (match the CRM dashboard):
- "Bookings for a date/range" in the dashboard = created_date OR scheduled_date
  in the range. Say which one you used.
- Completed revenue = sum(final_amount) of non-cancelled bookings with status in
  (payment_collected, sample_collected, report_uploaded, health_manager,
  dietitian, completed). Potential revenue = other non-cancelled, non-open bookings.
  Prefer the booking_metrics tool for these headline numbers.
- Paid bookings: payment_status = 'success'.
Limits: one SELECT per call, max 500 rows returned, 5-second time limit.
"""
