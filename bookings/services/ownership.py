"""
A booking's address and every item's patient must belong to the booking's
customer, whoever makes the change (staff included). Patients have a single
owner (Patient.user; family members are patients of the same customer).
"""
from rest_framework.exceptions import ValidationError

ADDRESS_MISMATCH = "This address belongs to a different customer."
PATIENT_MISMATCH = "This patient belongs to a different customer."
UNKNOWN_PATIENT = "Unknown patient."


def item_patient_ids(items) -> set:
    """Patient ids from booking item payloads ({"patient": id | {"id": id}})."""
    ids = set()
    for it in items or []:
        if not isinstance(it, dict):
            continue
        raw = it.get("patient")
        if isinstance(raw, dict):
            raw = raw.get("id")
        if raw in (None, ""):
            continue
        try:
            ids.add(int(raw))
        except (TypeError, ValueError):
            raise ValidationError({"patient": [UNKNOWN_PATIENT]})
    return ids


def check_customer_ownership(customer_id, *, address=None, patient_ids=()):
    """Raise 400 when the address or a patient isn't the customer's."""
    if customer_id is None:
        return
    if address is not None and address.user_id != customer_id:
        raise ValidationError({"address": [ADDRESS_MISMATCH]})
    ids = {int(i) for i in patient_ids if i is not None}
    if not ids:
        return
    from users.models import Patient
    owners = dict(Patient.objects.filter(id__in=ids).values_list("id", "user_id"))
    if set(owners) != ids:
        raise ValidationError({"patient": [UNKNOWN_PATIENT]})
    if any(owner != customer_id for owner in owners.values()):
        raise ValidationError({"patient": [PATIENT_MISMATCH]})
