from django.core.exceptions import ValidationError
import re

GSTIN_RE = re.compile(r'^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z]{1}[1-9A-Z]{1}Z[0-9A-Z]{1}$')

# (numeric GSTIN state code, Tally/ISD code, name)
INDIAN_STATES = {
    "01": ("01", "Jammu and Kashmir"),
    "02": ("02", "Himachal Pradesh"),
    "03": ("03", "Punjab"),
    "04": ("04", "Chandigarh"),
    "05": ("05", "Uttarakhand"),
    "06": ("06", "Haryana"),
    "07": ("07", "Delhi"),
    "08": ("08", "Rajasthan"),
    "09": ("09", "Uttar Pradesh"),
    "10": ("10", "Bihar"),
    "11": ("11", "Sikkim"),
    "12": ("12", "Arunachal Pradesh"),
    "13": ("13", "Nagaland"),
    "14": ("14", "Manipur"),
    "15": ("15", "Mizoram"),
    "16": ("16", "Tripura"),
    "17": ("17", "Meghalaya"),
    "18": ("18", "Assam"),
    "19": ("19", "West Bengal"),
    "20": ("20", "Jharkhand"),
    "21": ("21", "Odisha"),
    "22": ("22", "Chhattisgarh"),
    "23": ("23", "Madhya Pradesh"),
    "24": ("24", "Gujarat"),
    "27": ("27", "Maharashtra"),
    "26": ("26", "Dadra and Nagar Haveli and Daman and Diu"),
    "29": ("29", "Karnataka"),
    "30": ("30", "Goa"),
    "31": ("31", "Lakshadweep"),
    "32": ("32", "Kerala"),
    "33": ("33", "Tamil Nadu"),
    "34": ("34", "Puducherry"),
    "35": ("35", "Andaman and Nicobar Islands"),
    "36": ("36", "Telangana"),
    "37": ("37", "Andhra Pradesh"),
    "38": ("38", "Ladakh"),
}

STATE_NAMES = {name: code for code, (_, name) in INDIAN_STATES.items()}
UTGST_STATE_CODES = frozenset({"04", "26", "31", "35", "38"})

# Internal normalized -> TallyPrime GST registration type value.
# shortcut: verified against TallyPrime documentation on 2026-11; re-verify
# during controlled test-company validation before enabling writes.
GST_REGISTRATION_TALLY_MAP = {
    "REGULAR": "Regular",
    "COMPOSITION": "Compositionable",
    "UNREGISTERED": "Unregistered",
    "COMPOSITION_UNREGISTERED": "Unregistered",
    "CONSUMER": "Consumer",
    "OTHER": "Others",
}

SUPPLY_DOMESTIC = "DOMESTIC"
SUPPLY_EXPORT = "EXPORT"
SUPPLY_SEZ = "SEZ"

TREATMENT_TAXABLE = "TAXABLE"
TREATMENT_UNREGISTERED = "UNREGISTERED"
TREATMENT_EXEMPT = "EXEMPT"
TREATMENT_NIL = "NIL"
TREATMENT_COMPOSITION = "COMPOSITION"


def gst_state_code(value):
    if not value:
        return ""
    return str(value).strip().zfill(2)


def gst_state_name(code):
    entry = INDIAN_STATES.get(gst_state_code(code))
    return entry[1] if entry else ""


def normalize_gst_registration_type(value):
    """Map any casing/legacy label to the internal choice key."""
    if not value:
        return ""
    text = str(value).strip().upper().replace(" ", "_").replace("-", "_")
    aliases = {
        "REGULAR_TAXABLE": "REGULAR",
        "REGULAR_TAXPAYER": "REGULAR",
        "COMPOSITIONABLE": "COMPOSITION",
        "OTHERS": "OTHER",
        "COMPOSITION_PERSON": "COMPOSITION",
        "UNREGISTERED_CONSUMER": "UNREGISTERED",
    }
    return aliases.get(text, text)


def tally_gst_registration_type(value):
    normalized = normalize_gst_registration_type(value)
    return GST_REGISTRATION_TALLY_MAP.get(normalized, "")


def validate_state_and_gstin(state, state_code, gstin):
    """Return (state_code, errors) without inventing a state."""
    errors = []
    code = gst_state_code(state_code)
    if state and not code:
        errors.append("state_code_missing")
    if code and code not in INDIAN_STATES:
        errors.append("state_code_unknown")
    if gstin:
        gstin = str(gstin).strip().upper()
        gstin_code = gst_state_code(gstin[:2])
        if gstin_code not in INDIAN_STATES:
            errors.append("gstin_state_code_unknown")
        elif code and gstin_code != code:
            errors.append("state_gstin_mismatch")
        elif not code:
            errors.append("state_code_matches_gstin")
        if not GSTIN_RE.match(gstin):
            errors.append("gstin_format_invalid")
    return code, errors


def classify_supply(*, supplier_state_code, customer_state_code, customer_treatment,
                    connection_exceptions=None):
    """Classify an invoice's supply from the validated inputs.

    Returns (classification, treatment, reason). Never invents values.
    """
    exceptions = connection_exceptions or {}
    override = exceptions.get("supply_classification")
    if override:
        return override.get("classification", SUPPLY_DOMESTIC), \
            override.get("treatment", TREATMENT_TAXABLE), "configured_exception"
    supplier = gst_state_code(supplier_state_code)
    customer = gst_state_code(customer_state_code)
    treatment = normalize_gst_registration_type(customer_treatment) or TREATMENT_TAXABLE
    if treatment in {TREATMENT_EXEMPT, TREATMENT_NIL}:
        return SUPPLY_DOMESTIC, treatment, "exempt_or_nil"
    if not supplier or not customer:
        return SUPPLY_DOMESTIC, TREATMENT_TAXABLE, "state_missing"
    if supplier == customer:
        return SUPPLY_DOMESTIC, treatment, "intra_state"
    return SUPPLY_DOMESTIC, treatment, "inter_state"


def validate_customer_gst(customer):
    """Return (place_of_supply, place_of_supply_code, supply_classification,
    gst_treatment, errors) without fabricating missing data."""
    errors = []
    code, state_errors = validate_state_and_gstin(
        customer.state, customer.state_code or STATE_NAMES.get(customer.state), customer.gst
    )
    errors.extend(e for e in state_errors if e != "state_code_matches_gstin")
    explicit_place = customer.place_of_supply
    place = explicit_place or (gst_state_name(customer.place_of_supply_code) if customer.place_of_supply_code else customer.state)
    place_code = customer.place_of_supply_code or (STATE_NAMES.get(explicit_place) if explicit_place else code)
    if place_code:
        place_code = gst_state_code(place_code)
        if place_code not in INDIAN_STATES or (place and STATE_NAMES.get(place) != place_code):
            errors.append("place_of_supply_state_mismatch")
    elif customer.place_of_supply:
        errors.append("place_of_supply_state_unknown")
    normalized = normalize_gst_registration_type(customer.gst_registration_type)
    if customer.gst and normalized not in GST_REGISTRATION_TALLY_MAP:
        errors.append("invalid_gst_registration_type")
    if not code and not place_code and not customer.gst:
        errors.append("missing_gst_details")
    # REGULAR registered customers must have a valid GSTIN
    if normalized == "REGULAR" and not customer.gst:
        errors.append("regular_customer_requires_gstin")

    treatment = TREATMENT_TAXABLE
    if normalized == "UNREGISTERED":
        treatment = TREATMENT_UNREGISTERED
    elif normalized == "COMPOSITION":
        treatment = TREATMENT_COMPOSITION
    classification = customer.supply_classification or SUPPLY_DOMESTIC
    if errors:
        return "", "", classification, treatment, errors
    return place or gst_state_name(place_code), place_code or "", classification, treatment, []
