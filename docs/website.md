# Website and download hosting

[GrokPot.app](https://GrokPot.app) is the intended public website. `website/` contains the static site for Cloudflare Pages. The installer binaries are hosted on [GitHub Releases](https://github.com/bgibson253/GrokPot/releases); they are too large for individual Pages assets.

Deploy the `website/` directory with no framework build command and no application backend. In the maintained GrokPot website project, the corresponding directory is `public/`. Connect the correct Cloudflare account with Pages access, link the intended Pages project, deploy the static directory, and attach `grokpot.app` as its custom domain. No Cloudflare token, account ID, domain ownership credential or personal project connection is stored in this repository.

`release.json` uses schema version 1 with independent macOS/Linux/Windows entries. Enable a platform only after its public installer exists and its downloaded SHA-256 matches successful native smoke evidence. Unsigned beta details must be visible. The release script validates HTTPS links, uses text-only metadata rendering and leaves unavailable platforms disabled on invalid metadata.

Generate release metadata with `scripts/release_metadata.py`; signed stable releases use `--public`, and an explicitly labeled unsigned beta uses `--prerelease vX.Y.Z-beta.N`. Upload the assets to that exact tag before publishing the metadata. Keep installation and checksum links alongside the downloads. Verify the final domain, all three assets, responsive layout and the project-template interaction after deployment.

The workspace image is a real screenshot of a disposable fresh installation: Concierge and Administrator, no projects, no connected provider, and zero usage. It does not contain an operator's workspace or conversations. The usage demonstration is labeled sample activity.

The verified beta publisher copies generated download metadata into the source archive’s `website/` directory before publication. The tagged Git checkout retains its pre-publication manifest; use the published archive or verified `release.json` when deploying that checkout.
