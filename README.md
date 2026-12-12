# dfind

Deterministic-first, agentic-fallback CLI for searching local tool and repository catalogs (Python 3.10+ stdlib only).

## Install

```bash
./install.sh
```

Symlinks `bin/dfind` to `~/.local/bin/dfind`.

## Usage

```bash
dfind <query> [--json] [--cap <cap>] [--phase <phase>] [--owner <owner>] \
              [--agentic] [--no-agentic] [--provider auto|claude|agy|cursor] [--top N]
```

### Catalog Resolution

1. `--catalog <path>`
2. `DFIND_CATALOG` environment variable
3. `~/.local/share/dboot/catalog.json`
4. `~/src/swe-skills-2/docs/tool-registry.seed.json`

### Search Modes

- **Deterministic (default):** Scores entries by exact and token matches across `name`, `capabilities`, `tags`, `lifecycle_phases`, `owner`, `remote`, `category`, and `summary`. Returns ranked matches immediately (<100ms, zero LLM calls) when hits exist.
- **Agentic fallback:** Triggered when `--agentic` is set or deterministic top score is `0` (unless `--no-agentic` is set). Invokes the first available local CLI (`agy`, `claude`, `cursor-agent` for `--provider auto`) with a compact top-25 catalog summary and grounds returned names against the catalog.

## Examples

```bash
dfind "windows build vm" --json
dfind --cap kvm --phase build
dfind "semantic code graph" --agentic --provider claude
```

## Tests

```bash
python3 -m unittest discover -s tests -v
```
