# Use-case packs

Each pack is a recipe over existing tools — no special modes, nothing to
enable — with a runnable example and the numbers from a real run on the
reference machine (8 GB RAM, CPU-only Windows).

| Pack | The move | Live example |
|---|---|---|
| [QA / bug hunting](qa-bug-hunting.md) | screen recording → fileable bug report with frame + timestamp | `examples/10-structured-extraction/` |
| [Content creators](content-creators.md) | hook score on 4 measured axes + auto-chapters + review page | `examples/10-structured-extraction/` |
| [Learning / research](learning-research.md) | playlist → one queryable library with citations | `examples/12-library-memory/` |
| [Meetings / lectures](meetings-lectures.md) | "what did we decide about X?" across every recording | `examples/12-library-memory/` |

Each pack uses the same core engine endpoints (`watch`, `ask`, `moment`,
`extract`, `library`) over MCP, CLI, REST, or Python.
