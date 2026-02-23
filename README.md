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
  - `"body_structure"` — anatomical structures, organs, body regions (`<<123037004`)
  - `"all"` — search across all domains
- `count` (integer, optional, default `10`, max `50`) — Max results to return

### `snomed_get_by_code`
Fetch full details for a known SNOMED CT concept ID.

**Parameters:**
- `code` (string, required) — Numeric SNOMED CT concept ID, e.g. `"229070002"`

## Configuration

The server supports two backends, controlled by the `SNOMED_BACKEND` environment variable:

| Backend | `SNOMED_BACKEND` | URL variable | Default |
|---------|-----------------|--------------|---------|
| Remote FHIR server | `remote` (default) | `FHIR_REMOTE_URL` | `https://r4.ontoserver.csiro.au/fhir` |
| Local Snowstorm | `local` | `SNOWSTORM_LOCAL_URL` | `http://localhost:8080/fhir` |

Copy `.env.example` and configure:

```bash
cp .env.example .env
```

**Local Snowstorm** (e.g. running on localhost:8080):
```env
SNOMED_BACKEND=local
# SNOWSTORM_LOCAL_URL=http://localhost:8080/fhir  # override if non-default port
```

**Remote server** (default):
```env
SNOMED_BACKEND=remote
FHIR_REMOTE_URL=https://r4.ontoserver.csiro.au/fhir
```

## Installation

```bash
pip install mcp httpx pydantic
```

### Claude Desktop config (`claude_desktop_config.json`)

Using a local Snowstorm instance:
```json
{
  "mcpServers": {
    "snomed-ct": {
      "command": "python",
      "args": ["/absolute/path/to/server.py"],
      "env": {
        "SNOMED_BACKEND": "local"
      }
    }
  }
}
```

Using a remote server:
```json
{
  "mcpServers": {
    "snomed-ct": {
      "command": "python",
      "args": ["/absolute/path/to/server.py"],
      "env": {
        "SNOMED_BACKEND": "remote",
        "FHIR_REMOTE_URL": "https://r4.ontoserver.csiro.au/fhir"
      }
    }
  }
}
```

### Claude Code

```bash
claude mcp add snomed-ct python /absolute/path/to/server.py
```

The server reads its configuration from the `.env` file. You can also pass env vars inline:

```bash
SNOMED_BACKEND=local claude mcp add snomed-ct python /absolute/path/to/server.py
```

## Requirements

- Python 3.10+
- One of:
  - A local [Snowstorm](https://github.com/IHTSDO/snowstorm) instance with SNOMED CT loaded
  - A remote FHIR R4 terminology server with SNOMED CT and ECL support

## Running a local terminology server with Snowstorm

[Snowstorm](https://github.com/IHTSDO/snowstorm) is SNOMED International's open-source terminology server. It provides a FHIR R4 endpoint and full ECL support, making it the recommended local backend for this MCP server.

### Quick start with Docker

The fastest way to get Snowstorm running locally is with Docker Compose. See the [Snowstorm documentation](https://github.com/IHTSDO/snowstorm?tab=readme-ov-file#option-2---use-docker-recommended) for full details.

```bash
git clone https://github.com/IHTSDO/snowstorm.git
cd snowstorm
docker-compose up -d
```

Once Snowstorm is running, you need to import a SNOMED CT release package. You can obtain RF2 release files from [MLDS](https://mlds.ihtsdotools.org/) (Member Licensing & Distribution Service) — a SNOMED International account is required.

After import, verify the FHIR endpoint is available:

```bash
curl http://localhost:8080/fhir/metadata
```

Then configure this MCP server to use it:

```env
SNOMED_BACKEND=local
SNOWSTORM_LOCAL_URL=http://localhost:8080/fhir
```

## Example usage

```
Look up the SNOMED CT code for "exercise therapy"
→ snomed_lookup(term="exercise therapy", domain="procedure")

Get all synonyms for concept 229070002
→ snomed_get_by_code(code="229070002")

Find SNOMED codes for "chest pain"
→ snomed_lookup(term="chest pain", domain="clinical_finding")
```
