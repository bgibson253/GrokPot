---
name: incompatible-skill
description: Fixture with requirements that cannot be met.
package:
  format: 1
  id: example.incompatible-skill
  version: 1.0.0
  publisher: GrokPot test publisher
  requires:
    python: ">=99"
    node: ">=99"
    os:
      - windows
    bins:
      - agentdesk-definitely-missing-fixture-bin
    tools:
      - missing-tool
    mcp:
      - missing-mcp
  permissions:
    network: none
    fs: []
    env: []
    secrets: []
    approval: never
---

# Incompatible fixture
