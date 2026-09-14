# CLI integrations

GrokPot exposes four optional CLI tools in Settings → Tools (Shell):

- `cli_status`: versions and availability in the selected execution backend.
- `search_files`: ripgrep search with regex, literal and case-insensitive modes.
- `query_json`: jq filters over workspace files or inline JSON values.
- `media_info`: ffprobe format and stream metadata for local media.

The app registers them at backend startup. Restart GrokPot after updating source. No new Python or npm dependency is required. Install the executables on the backend PATH, or inside the configured Docker image. The integrations never download binaries or install packages automatically. `cli_status` probes inside Docker when Docker is selected and never falls back to the host when the sandbox is unavailable.

Commands use the existing sandbox and process-tree timeout/cancellation mechanism, with separate arguments and normal shell approval requirements. Input file paths are resolved against the workspace. Output is limited to 16,000 characters; the underlying command runner captures output before truncating, so very large jq expansions should be avoided. Search skips files above 2 MB and limits per-file matches. jq expressions execute as programs; ffprobe permits local file protocols only. These adapters are subject to the existing shell backend's security boundaries, rather than a new process isolation boundary.

## Upstream selection

Reviewed upstream documentation and licensing on 2026-09-12. Reuse the installed executables rather than adding third-party Python wrappers or duplicating these implementations:

| Implementation | Source | License / dependencies | Selection |
| --- | --- | --- | --- |
| ripgrep | https://github.com/BurntSushi/ripgrep | MIT or Unlicense; external Rust binary | Established maintained search implementation; supports literal arguments, no-config mode and bounded searches. |
| jq | https://github.com/jqlang/jq and https://jqlang.org/manual/ | MIT code; upstream notes decNumber and regex dependencies | Established JSON processor; arguments and stdin avoid shell interpolation. |
| ffprobe | https://ffmpeg.org/ffprobe.html and https://ffmpeg.org/legal.html | FFmpeg LGPL/GPL depending on build configuration; external binary | Established media parser; local protocols only and fixed metadata options. |

No upstream code or binaries are redistributed by this change. Installed builds and their dependencies remain the operator's responsibility. Git, GitHub and Vercel already have dedicated GrokPot integrations, so no duplicate adapters were added.
