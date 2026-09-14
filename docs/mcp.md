# MCP export and conformance

GrokPot's prepared backend has no certified inbound MCP server. Exporting
GrokPot tools such as `run_shell`, `use_skill` or `recall` through an inbound
server is unsupported. The existing MCP integration is an outbound client; the
HTTP backend CLI is not an MCP server command.

The standalone utilities below accept an explicitly supplied external server
configuration. They do not provide, activate or certify a GrokPot server.

Provide an explicit JSON object with a `servers` array. Each entry has `name`,
exact `version`, absolute `command`, optional `args` string array, `env` mapping,
`transport: stdio` and `enabled: true`. Use that server's published command
and authorization arguments; exporting a config does not expose or enable a server.
For `npx`/`uvx`, the executable package must itself carry the declared version.

`npm run mcp:export -- --config /path/servers.json --output /path/new-client-config`
creates `.mcp.json`, `claude_desktop_config.json` and `mcp-lock.json` in a new
directory. Review/merge into your client yourself. Existing client configuration
is never overwritten. Secret environment variables must be `${NAME}` references;
the exporter never expands or prints them. Client interpolation support varies;
use that client's supported credential mechanism before enabling its entry.

`npm run mcp:check -- --config /path/servers.json --probe`
starts only the explicitly supplied commands, initializes MCP, pages through
`tools/list`, validates unique names and input schemas, and reports tool count and
latency. Add `--expect <name>` only for names in that server's published contract.
No tool is called. Commands inherit no credentials except declared env
references. Checks run with new HOME/data directories and bounded timeouts, and
terminate their process groups. Omit `--probe` to validate configuration only
(exit 3, explicitly incomplete). Probe failures exit 5; config errors exit 2.
Absolute paths inside command arguments can override backend data-dir choices:
use the external server's documented disposable-data invocation for checks.
No GrokPot inbound command, version, authentication configuration or exported
input schemas are certified in this candidate.

The conformance transport follows the [MCP stdio specification](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports).
Authenticated HTTP and server-side approval enforcement remain Backend-owned.
