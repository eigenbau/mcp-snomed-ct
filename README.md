# SNOMED CT MCP Server

An MCP server that provides SNOMED CT clinical terminology lookup via any FHIR R4 terminology server that supports SNOMED CT and ECL (Expression Constraint Language).

Compatible servers include [Snowstorm](https://github.com/IHTSDO/snowstorm), [Ontoserver](https://ontoserver.csiro.au), [HAPI FHIR](https://hapifhir.io), and other FHIR-compliant terminology servers.

## Tools

### `snomed_lookup`
Search for SNOMED CT concepts by clinical term.

**Parameters:**
- `term` (string, required) — Clinical term to search, e.g. `"exercise therapy"`, `"diabetes"`, `"appendectomy"`
- `domain` (string, optional, default `"all"`) — Scope the search:
  - `"procedure"` — surgeries, therapies, tests (`<<71388002`)
  - `"clinical_finding"` — diseases, signs, symptoms (`<<404684003`)
  - `"observable"` — measurements, scores, lab values (`<<363787002`)
  - `"all"` — search across all three domains
- `count` (integer, optional, default `10`, max `50`) — Max results to return

### `snomed_get_by_code`
Fetch full details for a known SNOMED CT concept ID.

**Parameters:**
- `code` (string, required) — Numeric SNOMED CT concept ID, e.g. `"229070002"`

## Configuration

The server requires a `FHIR_TERMINOLOGY_SERVER_URL` environment variable pointing to the FHIR base URL of your terminology server.

```bash
export FHIR_TERMINOLOGY_SERVER_URL=https://your-terminology-server.example/fhir
```

Copy `.env.example` and fill in your server URL:

```bash
cp .env.example .env
# edit .env with your FHIR server URL
```

## Installation

```bash
pip install mcp httpx pydantic
```

### Claude Desktop config (`claude_desktop_config.json`)

```json
{
  "mcpServers": {
    "snomed-ct": {
      "command": "python",
      "args": ["/absolute/path/to/server.py"],
      "env": {
        "FHIR_TERMINOLOGY_SERVER_URL": "https://your-terminology-server.example/fhir"
      }
    }
  }
}
```

### Claude Code

```bash
FHIR_TERMINOLOGY_SERVER_URL=https://your-terminology-server.example/fhir claude mcp add snomed-ct python /absolute/path/to/server.py
```

Or add the env var to your shell profile and then:

```bash
claude mcp add snomed-ct python /absolute/path/to/server.py
```

## Requirements

- Python 3.10+
- A FHIR R4 terminology server with SNOMED CT loaded and ECL support
- Network access to your terminology server

## Example usage

```
Look up the SNOMED CT code for "exercise therapy"
→ snomed_lookup(term="exercise therapy", domain="procedure")

Get all synonyms for concept 229070002
→ snomed_get_by_code(code="229070002")

Find SNOMED codes for "chest pain"
→ snomed_lookup(term="chest pain", domain="clinical_finding")
```
