# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "httpx>=0.27.0",
#     "mcp>=1.0.0",
#     "pydantic>=2.0.0",
#     "python-dotenv>=1.0.0",
#     "truststore>=0.10",
# ]
# ///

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
import ssl
import sys
import json
import asyncio
import httpx
import truststore
from enum import Enum
from pathlib import Path
from pydantic import BaseModel, Field, field_validator, ConfigDict
try:
    from mcp.server.mcpserver import MCPServer  # mcp>=2
except ModuleNotFoundError:  # mcp>=1,<2
    from mcp.server.fastmcp import FastMCP as MCPServer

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
    _TIMEOUT = 5.0
elif _backend == "remote":
    _fhir_base = os.environ.get("FHIR_REMOTE_URL", _REMOTE_DEFAULT).rstrip("/")
    _TIMEOUT = 15.0
else:
    print(
        f"ERROR: Unknown SNOMED_BACKEND '{_backend}'.\n"
        "Set SNOMED_BACKEND to 'remote' or 'local'.",
        file=sys.stderr,
    )
    sys.exit(1)

print(f"SNOMED CT backend: {_backend} → {_fhir_base}", file=sys.stderr)

# Verify TLS against the OS trust store instead of httpx's bundled certifi CAs,
# so that corporate TLS-inspecting proxies (whose root CA is installed in the OS)
# are trusted.
_SSL_CONTEXT = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)

FHIR_EXPAND_URL = f"{_fhir_base}/ValueSet/$expand"
SNOMED_BASE = "http://snomed.info/sct"

FSN_CODE     = "900000000000003001"
SYNONYM_CODE = "900000000000013009"

DEFAULT_COUNT = 10
MAX_COUNT     = 50
MAX_RELATED   = 50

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

mcp = MCPServer("snomed_ct_mcp")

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


class GetRelatedInput(BaseModel):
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


async def _expand(params: dict) -> dict:
    async with httpx.AsyncClient(timeout=_TIMEOUT, verify=_SSL_CONTEXT) as client:
        r = await client.get(FHIR_EXPAND_URL, params=params)
        r.raise_for_status()
        return r.json()


async def _expand_ecl(ecl: str, count: int = MAX_RELATED) -> tuple[list[dict], int | None]:
    """Run an ECL query via _expand, returning (contains_list, total).

    Swallows exceptions and returns ([], None) on failure so that partial
    results from concurrent queries are still usable.
    """
    fhir_url = f"{SNOMED_BASE}?fhir_vs=ecl/{ecl}"
    try:
        data = await _expand({
            "url": fhir_url,
            "count": count,
            "includeDesignations": "true",
            "_format": "json",
        })
        contains = data.get("expansion", {}).get("contains", [])
        total = data.get("expansion", {}).get("total")
        return contains, total
    except Exception:
        return [], None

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


@mcp.tool(
    name="snomed_get_related",
    annotations={
        "title": "Get Related SNOMED CT Concepts",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def snomed_get_related(params: GetRelatedInput) -> str:
    """Navigate the SNOMED CT hierarchy for a concept.

    Returns the concept's parents (immediate supertypes), children
    (immediate subtypes), and siblings (other children of the same parents).
    Useful for exploring broader, narrower, or alternative concepts.

    NOTE: This tool only walks the IS-A hierarchy. If the user asks for
    conceptually related concepts that may live in different branches or domains
    (e.g., 'quantifiable measures for X', 'procedures related to Y',
    'assessment scales for Z'), use the 'explore_concept' prompt instead —
    it combines hierarchy navigation with targeted semantic searches.

    Args:
        params (GetRelatedInput):
            - code (str): SNOMED CT numeric concept ID (e.g. '229070002')

    Returns:
        str: JSON with keys: query, target, parents[], children[], siblings[], counts, error
    """
    code = params.code

    # Phase 1: self, parents, and children concurrently
    self_res, parents_res, children_res = await asyncio.gather(
        _expand_ecl(code),
        _expand_ecl(f">!{code}"),
        _expand_ecl(f"<!{code}"),
    )

    self_contains, _ = self_res
    parent_contains, parents_total = parents_res
    child_contains, children_total = children_res

    # If the concept itself wasn't found, return an error
    if not self_contains:
        return json.dumps({
            "query": {"code": code},
            "target": None,
            "parents": [],
            "children": [],
            "siblings": [],
            "counts": None,
            "error": {"type": "not_found", "message": f"Concept '{code}' not found. Verify the concept ID."},
        }, indent=2)

    target = _parse_concept(self_contains[0])

    parents = [_parse_concept(c) for c in parent_contains]
    children = [_parse_concept(c) for c in child_contains]

    # Phase 2: siblings = children of each parent, fetched concurrently
    sibling_results = await asyncio.gather(
        *[_expand_ecl(f"<!{c['code']}") for c in parent_contains]
    ) if parent_contains else []

    # Merge and deduplicate, filtering out self
    seen_codes = {code}
    siblings = []
    siblings_total_adj = 0
    siblings_truncated = False
    for sib_contains, sib_total in sibling_results:
        if sib_total is not None:
            # total minus self (which we filter out)
            siblings_total_adj += sib_total - 1
            if sib_total > len(sib_contains):
                siblings_truncated = True
        for c in sib_contains:
            if c["code"] not in seen_codes:
                seen_codes.add(c["code"])
                siblings.append(_parse_concept(c))

    siblings_returned = len(siblings)
    if not any(t is not None for _, t in sibling_results):
        siblings_total_adj = None
        siblings_truncated = False

    return json.dumps({
        "query": {"code": code},
        "target": target,
        "parents": parents,
        "children": children,
        "siblings": siblings,
        "counts": {
            "parents": len(parents),
            "children": len(children),
            "children_total": children_total,
            "children_truncated": children_total is not None and children_total > len(children),
            "siblings": siblings_returned,
            "siblings_total": siblings_total_adj,
            "siblings_truncated": siblings_truncated,
        },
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


@mcp.prompt(name="explore_concept")
def explore_concept(code: str, intent: str) -> str:
    """Multi-step workflow to explore SNOMED CT concepts related to a starting concept,
    guided by the user's semantic intent.

    Goes beyond hierarchy navigation by combining IS-A traversal with targeted
    searches across domains, so that conceptually related concepts in different
    branches of the terminology can be discovered.

    Args:
        code: SNOMED CT concept ID to explore from (e.g. '282097004').
        intent: What the user is looking for — e.g. 'quantifiable measures',
                'related procedures', 'diagnostic tests', 'assessment scales'.
    """
    return (
        f"You are exploring SNOMED CT concepts related to concept {code}, "
        f'guided by this intent: "{intent}"\n\n'
        "Follow these steps:\n\n"
        "**Step 1 — Understand the starting concept**\n"
        "Call snomed_get_by_code to retrieve the full details of the starting concept.\n"
        "Note its preferred term, FSN, and semantic tag "
        "(e.g., observable entity, finding, procedure).\n\n"
        "**Step 2 — Analyze the intent**\n"
        "Determine what kind of exploration the intent requires:\n"
        "- **Hierarchy navigation**: The user wants broader, narrower, or sibling concepts "
        "(e.g., 'parent concepts', 'more specific types', 'alternatives').\n"
        "  → Use snomed_get_related.\n"
        "- **Semantic search**: The user wants conceptually related terms that may live "
        "in different branches or domains "
        "(e.g., 'quantifiable measures', 'related procedures', 'assessment scales').\n"
        "  → Generate clinical search terms and use snomed_lookup.\n"
        "- **Both**: The intent benefits from combining hierarchy traversal with "
        "targeted searches.\n"
        "  → Use both tools.\n\n"
        "**Step 3 — Generate search strategy**\n"
        "Based on the intent, produce:\n"
        "a) 2–4 clinical search terms derived from combining the starting concept's "
        "clinical meaning with the intent. Think about:\n"
        "   - Which SNOMED domain(s) are most relevant "
        "(e.g., 'observable_entity' for measures, 'procedure' for interventions, "
        "'staging_and_scales' for assessment tools)\n"
        "   - Formal clinical terminology for the intent\n"
        "   - Related measurement instruments, procedures, or clinical findings\n"
        "b) Whether hierarchy navigation (snomed_get_related) would also add value.\n\n"
        "**Step 4 — Execute searches**\n"
        f"Active domains: {', '.join(_configured_domains)}.\n"
        "Run your planned searches:\n"
        "- Call snomed_lookup for each generated term (choose the most appropriate domain, "
        "or use domain='all' if unsure).\n"
        "- Call snomed_get_related if hierarchy navigation is part of the strategy.\n"
        "Run independent calls in parallel where possible.\n\n"
        "**Step 5 — Synthesize and present**\n"
        "From all results, select the most relevant concepts that match the intent.\n"
        "Group them logically (e.g., by domain, by relationship type, by clinical use).\n"
        "For each concept, briefly explain why it is relevant to the intent.\n"
        "Flag any concepts where the match is uncertain.\n"
    )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    mcp.run()
