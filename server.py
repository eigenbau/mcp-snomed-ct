"""
SNOMED CT MCP Server

Provides SNOMED CT concept lookup via a FHIR R4 terminology server's
ValueSet/$expand API.  Supports two backends:

  - remote : a hosted FHIR terminology server (Ontoserver, HAPI FHIR, etc.)
  - local  : a local Snowstorm instance (default http://localhost:8080/fhir)

Set the SNOMED_BACKEND env var to "remote" or "local", then configure the
corresponding URL.  See .env.example for details.
"""

import os
import sys
import json
import httpx
from enum import Enum
from pathlib import Path
from pydantic import BaseModel, Field, field_validator, ConfigDict
from mcp.server.fastmcp import FastMCP

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).parent / ".env")
except ImportError:
    pass

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_REMOTE_DEFAULT = "https://r4.ontoserver.csiro.au/fhir"
_LOCAL_DEFAULT  = "http://localhost:8080/fhir"

_backend = os.environ.get("SNOMED_BACKEND", "remote").strip().lower()

if _backend == "local":
    _fhir_base = os.environ.get("SNOWSTORM_LOCAL_URL", _LOCAL_DEFAULT).rstrip("/")
elif _backend == "remote":
    _fhir_base = os.environ.get("FHIR_REMOTE_URL", _REMOTE_DEFAULT).rstrip("/")
else:
    print(
        f"ERROR: Unknown SNOMED_BACKEND '{_backend}'.\n"
        "Set SNOMED_BACKEND to 'remote' or 'local'.",
        file=sys.stderr,
    )
    sys.exit(1)

print(f"SNOMED CT backend: {_backend} → {_fhir_base}", file=sys.stderr)

FHIR_EXPAND_URL = f"{_fhir_base}/ValueSet/$expand"
SNOMED_BASE = "http://snomed.info/sct"

FSN_CODE     = "900000000000003001"
SYNONYM_CODE = "900000000000013009"

DEFAULT_COUNT = 10
MAX_COUNT     = 50

# ---------------------------------------------------------------------------
# Full SNOMED CT top-level hierarchy registry (single source of truth)
# ---------------------------------------------------------------------------

SNOMED_HIERARCHIES: dict[str, tuple[str, str]] = {
    #  key                    (concept_id,   label for LLM descriptions)
    "clinical_finding":       ("404684003",  "diseases, signs, symptoms"),
    "procedure":              ("71388002",   "surgeries, therapies, diagnostic tests"),
    "observable_entity":      ("363787002",  "measurements, scores, lab values, vital signs"),
    "body_structure":         ("123037004",  "anatomical structures, organs, body regions"),
    "organism":               ("410607006",  "bacteria, viruses, organisms"),
    "substance":              ("105590001",  "chemicals, dietary substances, biological substances"),
    "pharmaceutical_product": ("373873005",  "medications, vaccines, clinical drugs, biologic products"),
    "specimen":               ("123038009",  "blood samples, tissue specimens"),
    "special_concept":        ("370115009",  "navigational and grouping concepts for browsing"),
    "physical_object":        ("260787004",  "devices, implants, instruments"),
    "physical_force":         ("78621006",   "radiation, thermal, mechanical forces"),
    "event":                  ("272379006",  "accidents, exposures, falls, natural phenomena"),
    "environment":            ("308916002",  "environments, geographical locations, healthcare settings"),
    "social_context":         ("48176007",   "occupations, religions, ethnic groups, family roles, economic status"),
    "situation":              ("243796009",  "findings or procedures with explicit temporal or subject context"),
    "staging_and_scales":     ("254291000",  "tumor staging, grading systems, assessment scales"),
    "qualifier_value":        ("362981000",  "severity, laterality, chronicity, other qualifiers"),
    "record_artifact":        ("419891008",  "clinical documents, reports, orders, consent forms"),
    "snomed_model_component": ("900000000000441003", "metadata and model components"),
}

# ---------------------------------------------------------------------------
# Parse SNOMED_DOMAINS env var
# ---------------------------------------------------------------------------

def _parse_configured_domains() -> list[str]:
    raw = os.environ.get("SNOMED_DOMAINS", "").strip()
    if not raw or raw.lower() == "all":
        return list(SNOMED_HIERARCHIES.keys())

    requested = [d.strip().lower() for d in raw.split(",") if d.strip()]
    valid = []
    for d in requested:
        if d in SNOMED_HIERARCHIES:
            valid.append(d)
        else:
            print(f"WARNING: Unknown SNOMED domain '{d}' — skipping.", file=sys.stderr)

    if not valid:
        print("WARNING: No valid SNOMED domains configured — falling back to all 19.", file=sys.stderr)
        return list(SNOMED_HIERARCHIES.keys())

    return valid

_configured_domains: list[str] = _parse_configured_domains()

print(
    f"SNOMED CT domains ({len(_configured_domains)}): {', '.join(_configured_domains)}",
    file=sys.stderr,
)

# ---------------------------------------------------------------------------
# Dynamic SnomedDomain enum
# ---------------------------------------------------------------------------

_enum_members = {d.upper(): d for d in _configured_domains}
_enum_members["ALL"] = "all"
SnomedDomain = Enum("SnomedDomain", _enum_members, type=str)

# ---------------------------------------------------------------------------
# Dynamic descriptions (derived from registry)
# ---------------------------------------------------------------------------

_domain_desc_parts = [
    f"'{d}' ({SNOMED_HIERARCHIES[d][1]})" for d in _configured_domains
]
_domain_description = (
    "SNOMED CT domain: " + ", ".join(_domain_desc_parts) + ". "
    "'all' searches all configured domains."
)

_default_domain = SnomedDomain(_configured_domains[0]) if len(_configured_domains) == 1 else SnomedDomain("all")

# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------

mcp = FastMCP("snomed_ct_mcp")

# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------

class LookupInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, validate_assignment=True, extra="forbid")

    term: str = Field(
        ...,
        description=(
            "A standardized clinical term in formal medical English — NOT patient or lay language. "
            "Before calling this tool, convert informal input into clinical terminology. Examples: "
            "'bad back' → 'low back pain'; "
            "'can't walk on it' → 'inability to bear weight'; "
            "'going from place to place' → 'ambulation'; "
            "'water in the knee' → 'knee joint effusion'. "
            "Expand abbreviations (e.g. 'T2DM' → 'type 2 diabetes mellitus', 'HTN' → 'hypertension'). "
            "Use a single focused concept per search — avoid multi-symptom phrases. "
            "If unsure, generate 2–3 clinical term candidates and search for each separately."
        ),
        min_length=1, max_length=200,
    )
    domain: SnomedDomain = Field(
        default=_default_domain,
        description=_domain_description,
    )
    count: int = Field(default=DEFAULT_COUNT, description=f"Max results (1-{MAX_COUNT})", ge=1, le=MAX_COUNT)

    @field_validator("domain", mode="before")
    @classmethod
    def fuzzy_match_domain(cls, v):
        if isinstance(v, str):
            v = v.strip().lower()
            try:
                return SnomedDomain(v)
            except ValueError:
                pass
            matches = [d for d in _configured_domains if d.startswith(v)]
            if len(matches) == 1:
                return SnomedDomain(matches[0])
        raise ValueError(
            f"Unknown domain '{v}'. Valid domains: {', '.join(_configured_domains)}, all"
        )

    @field_validator("term")
    @classmethod
    def term_not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("term must not be blank")
        return v


class GetByCodeInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, validate_assignment=True, extra="forbid")

    code: str = Field(
        ..., description="SNOMED CT concept ID (e.g. '229070002')",
        min_length=1, max_length=20, pattern=r"^\d+$",
    )

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _domain_to_ecl(domain) -> str:
    if domain.value == "all":
        ecls = [f"<<{SNOMED_HIERARCHIES[d][0]}" for d in _configured_domains]
        return "(" + " OR ".join(ecls) + ")" if len(ecls) > 1 else ecls[0]
    return f"<<{SNOMED_HIERARCHIES[domain.value][0]}"


def _parse_concept(entry: dict) -> dict:
    designations = entry.get("designation", [])
    fsn = next(
        (d["value"] for d in designations if d.get("use", {}).get("code") == FSN_CODE),
        entry.get("display"),
    )
    synonyms = [d["value"] for d in designations if d.get("use", {}).get("code") == SYNONYM_CODE]
    return {
        "code": entry["code"],
        "preferred_term": entry.get("display"),
        "fully_specified_name": fsn,
        "synonyms": synonyms,
        "system": SNOMED_BASE,
    }


def _handle_error(e: Exception) -> str:
    if isinstance(e, httpx.HTTPStatusError):
        s = e.response.status_code
        if s == 400: return "Error 400: Bad request — check query parameters or ECL syntax."
        if s == 404: return "Error 404: FHIR terminology server endpoint not found."
        if s == 429: return "Error 429: Rate limited — please wait and retry."
        if s >= 500: return f"Error {s}: Terminology server error — try again later."
        return f"Error {s}: Unexpected HTTP error."
    if isinstance(e, httpx.TimeoutException):
        return "Error: Request timed out — try again."
    if isinstance(e, httpx.ConnectError):
        return f"Error: Cannot reach terminology server at {_fhir_base}. Check network access."
    return f"Error: {type(e).__name__}: {e}"


_TIMEOUT = 5.0 if _backend == "local" else 15.0


async def _expand(params: dict) -> dict:
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        r = await client.get(FHIR_EXPAND_URL, params=params)
        r.raise_for_status()
        return r.json()

# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

@mcp.tool(
    name="snomed_lookup",
    annotations={
        "title": "SNOMED CT Concept Lookup",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def snomed_lookup(params: LookupInput) -> str:
    """Search SNOMED CT for concepts matching a clinical term.

    IMPORTANT — INPUT MUST BE CLINICAL TERMINOLOGY:
    The underlying FHIR API uses prefix matching, not semantic or fuzzy search.
    Lay language, patient descriptions, and colloquial terms will return no results.

    Before calling this tool:
    1. Translate informal input into standardized clinical English.
       Examples: 'bad back' → 'low back pain', 'can't walk' → 'inability to bear weight',
       'water in the knee' → 'knee joint effusion', 'going from place to place' → 'ambulation'.
    2. Expand all abbreviations (T2DM → type 2 diabetes mellitus, SOB → dyspnoea).
    3. If the clinical concept is ambiguous, generate 2–3 candidate terms and call
       this tool separately for each, then compare results.
    4. For a structured multi-step normalization workflow, use the
       'normalize_clinical_term' prompt (available as a slash command).

    Uses the FHIR ValueSet/$expand API scoped to the specified clinical domain.
    Returns concept codes, preferred terms, FSNs, and synonyms.

    Args:
        params (LookupInput):
            - term (str): Standardized clinical term (see instructions above)
            - domain (str): """ + " | ".join(f"'{d}'" for d in _configured_domains) + """ | 'all'
            - count (int): Max results (default 10, max 50)

    Returns:
        str: JSON with keys: query, results[], config, error
    """
    ecl = _domain_to_ecl(params.domain)
    fhir_url = f"{SNOMED_BASE}?fhir_vs=ecl/{ecl}"
    config_meta = {"active_domains": list(_configured_domains)}

    try:
        data = await _expand({
            "url": fhir_url,
            "filter": params.term,
            "count": params.count,
            "includeDesignations": "true",
            "_format": "json",
        })
    except Exception as e:
        return json.dumps({
            "query": {"term": params.term, "ecl": ecl, "domain": params.domain, "total_matches": None, "returned": 0},
            "config": config_meta,
            "results": [],
            "error": {"type": "api_error", "message": _handle_error(e)},
        }, indent=2)

    contains = data.get("expansion", {}).get("contains", [])
    total    = data.get("expansion", {}).get("total")

    if not contains:
        no_results_steps = [
            "1. Rephrase as formal clinical terminology and retry "
            "(e.g. 'bad back' → 'low back pain', 'can't walk' → 'inability to bear weight', "
            "'going from place to place' → 'ambulation' or 'locomotion').",
            "2. Try a shorter or more specific term "
            "(e.g. 'pain' instead of 'chronic musculoskeletal pain syndrome').",
        ]
        if len(_configured_domains) > 1:
            no_results_steps.append("3. Try domain='all' to search all configured domains.")
        no_results_steps.extend([
            f"{'4' if len(_configured_domains) > 1 else '3'}. Consider synonyms: eponyms, Latin/Greek roots, British/American spelling variants.",
            f"{'5' if len(_configured_domains) > 1 else '4'}. Use the 'normalize_clinical_term' prompt for a systematic multi-candidate workflow.",
        ])
        return json.dumps({
            "query": {"term": params.term, "ecl": ecl, "domain": params.domain, "total_matches": 0, "returned": 0},
            "config": config_meta,
            "results": [],
            "error": {
                "type": "no_results",
                "message": (
                    f"No SNOMED CT concepts found for '{params.term}' in domain '{params.domain}'. "
                    "The FHIR terminology server uses prefix matching only — lay or colloquial terms will not match. "
                    "Suggested actions for the calling LLM:\n"
                    + "\n".join(no_results_steps)
                ),
            },
        }, indent=2)

    return json.dumps({
        "query": {"term": params.term, "ecl": ecl, "domain": params.domain, "total_matches": total, "returned": len(contains)},
        "config": config_meta,
        "results": [_parse_concept(c) for c in contains],
        "error": None,
    }, indent=2)


@mcp.tool(
    name="snomed_get_by_code",
    annotations={
        "title": "Get SNOMED CT Concept by Code",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def snomed_get_by_code(params: GetByCodeInput) -> str:
    """Fetch full details for a known SNOMED CT concept ID.

    Returns the preferred term, fully specified name, and all synonyms
    for the given concept code.

    Args:
        params (GetByCodeInput):
            - code (str): SNOMED CT numeric concept ID (e.g. '229070002')

    Returns:
        str: JSON with keys: query, results[], error
    """
    fhir_url = f"{SNOMED_BASE}?fhir_vs=ecl/{params.code}"

    try:
        data = await _expand({"url": fhir_url, "includeDesignations": "true", "_format": "json"})
    except Exception as e:
        return json.dumps({
            "query": {"code": params.code},
            "results": [],
            "error": {"type": "api_error", "message": _handle_error(e)},
        }, indent=2)

    contains = data.get("expansion", {}).get("contains", [])

    if not contains:
        return json.dumps({
            "query": {"code": params.code},
            "results": [],
            "error": {"type": "no_results", "message": f"Concept '{params.code}' not found. Verify the concept ID."},
        }, indent=2)

    return json.dumps({
        "query": {"code": params.code},
        "results": [_parse_concept(c) for c in contains],
        "error": None,
    }, indent=2)


# ---------------------------------------------------------------------------
# Prompts
# ---------------------------------------------------------------------------

@mcp.prompt(name="normalize_clinical_term")
def normalize_clinical_term(raw_input: str, clinical_context: str = "") -> str:
    """Multi-step workflow to normalize fuzzy natural language input to a SNOMED CT concept.

    Instructs the calling LLM to generate candidate clinical terms, search each via
    snomed_lookup, and select the best match with confidence scoring and PENDING-REVIEW
    flagging for low-confidence results.

    Args:
        raw_input: The original user input in any language or format (lay, clinical, abbreviated).
        clinical_context: Optional clinical domain hint to narrow the search
                          (e.g. 'musculoskeletal', 'cardiology', 'lower limb').
    """
    context_note = f" Clinical context hint: {clinical_context}." if clinical_context else ""
    return (
        f"You are normalizing a natural language clinical term to a SNOMED CT concept.\n\n"
        f'Raw input: "{raw_input}"{context_note}\n\n'
        "Follow these steps exactly:\n\n"
        "**Step 1 — Parse**\n"
        "Identify the core clinical concept. Strip severity, duration, and negation modifiers.\n"
        "If multiple concepts are present, list them separately and process each one.\n\n"
        "**Step 2 — Expand abbreviations**\n"
        "Replace any medical abbreviations with their full clinical terms.\n"
        "(e.g. HTN → hypertension, SOB → dyspnoea, T2DM → type 2 diabetes mellitus)\n\n"
        "**Step 3 — Generate candidates**\n"
        "Produce 3–5 candidate clinical terms in formal medical English.\n"
        "Include: preferred SNOMED term (if known), Latin/Greek roots, synonyms,\n"
        "British and American spelling variants. Format as a numbered list.\n\n"
        "**Step 4 — Search**\n"
        f"Active domains: {', '.join(_configured_domains)}.\n"
        "Call snomed_lookup for each candidate term (use domain='all' unless clinical_context\n"
        "restricts the domain). Collect all results.\n"
        "If a search returns no results, apply the retry suggestions in the error message\n"
        "and attempt reformulated searches before moving on.\n\n"
        "**Step 5 — Select and report**\n"
        "From all search results, identify the best-matching SNOMED CT concept.\n"
        "Output a structured result with the following fields:\n"
        "- code: <SNOMED concept code>\n"
        "- preferred_term: <preferred term>\n"
        "- fully_specified_name: <FSN>\n"
        "- confidence: high | medium | low\n"
        "- reasoning: <1–2 sentences explaining the match>\n"
        "- status: ACCEPTED | PENDING-REVIEW\n"
        "  (use PENDING-REVIEW if confidence is low or no strong match was found)\n"
    )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    mcp.run()
