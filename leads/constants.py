"""Lead management constants. The CRM mirrors these exactly (src/utils/leads.ts)."""

SALES_ROLES = ["Admin", "Super Manager", "Manager", "Team Lead", "Agent"]   # may access leads / be assignees
# Optional allow-list of user ids on top of SALES_ROLES. [] = every sales role
# (open access, PLAN_leads_open_access.md BE-2). settings.LEADS_ALLOWED_USER_IDS
# still overrides this, so access can be narrowed again (e.g. [1]) without a deploy
# of this file.
LEADS_ALLOWED_USER_IDS_DEFAULT = []
ASSIGNER_ROLES = ["Admin", "Super Manager", "Manager", "Team Lead"]           # may (re)assign to others
DELETE_ROLES = ["Admin"]

STATUS_CHOICES = [("new", "New"), ("contacted", "Contacted"), ("interested", "Interested"),
                  ("converted", "Converted"), ("lost", "Lost")]
OPEN_STATUSES = ["new", "contacted", "interested"]

SOURCE_CHOICES = [("inbound_call", "Inbound call"), ("outbound_call", "Outbound call"),
                  ("whatsapp", "WhatsApp"), ("website", "Website"), ("enquiry", "Enquiry"),
                  ("walk_in", "Walk-in"), ("referral", "Referral"), ("campaign", "Campaign"),
                  ("old_data", "Old data"), ("other", "Other")]

LOST_REASON_CHOICES = [("not_interested", "Not interested"), ("price_high", "Price too high"),
                       ("booked_elsewhere", "Booked elsewhere"), ("not_reachable", "Not reachable"),
                       ("invalid_number", "Invalid number"), ("out_of_service_area", "Out of service area"),
                       ("duplicate", "Duplicate"), ("other", "Other")]

CALL_OUTCOME_CHOICES = [("connected", "Connected"), ("no_answer", "No answer"), ("busy", "Busy"),
                        ("switched_off", "Switched off / unreachable"), ("wrong_number", "Wrong number"),
                        ("call_back_later", "Asked to call back")]

ACTIVITY_KIND_CHOICES = [("created", "Created"), ("note", "Note"), ("call", "Call"),
                         ("follow_up", "Follow-up set"), ("status_change", "Status changed"),
                         ("assignment", "Assigned"), ("edit", "Edited"), ("converted", "Converted"),
                         ("lost", "Marked lost"), ("reopened", "Reopened")]

PRODUCT_TYPE_CHOICES = [("lab_test", "Lab test"), ("lab_package", "Lab package")]
MAX_ITEMS = 20

GENDER_VALUES = ["", "Male", "Female", "Other"]

# List "view" tabs (§4.1 / §4.2)
VIEW_KEYS = ["open", "follow_ups", "overdue", "due_today", "upcoming", "no_follow_up",
             "converted", "lost", "all"]
FOLLOW_UP_VIEWS = ["follow_ups", "overdue", "due_today", "upcoming"]

STATUS_VALUES = [k for k, _ in STATUS_CHOICES]
SOURCE_VALUES = [k for k, _ in SOURCE_CHOICES]
LOST_REASON_VALUES = [k for k, _ in LOST_REASON_CHOICES]
CALL_OUTCOME_VALUES = [k for k, _ in CALL_OUTCOME_CHOICES]
ACTIVITY_KIND_LABELS = dict(ACTIVITY_KIND_CHOICES)
CALL_OUTCOME_LABELS = dict(CALL_OUTCOME_CHOICES)
