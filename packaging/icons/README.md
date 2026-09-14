# Installer icon

`icon.png` is a transparent 1024×1024 raster export of the application's original
`frontend/public/grokpot-mascot.svg`. It was rendered with the project's existing
Playwright/Chromium installation, with no new artwork or remote image input.
Electron-builder converts it to platform icon formats during native packaging.
Regenerate this export when the source vector changes and visually inspect it at
small sizes before packaging.
