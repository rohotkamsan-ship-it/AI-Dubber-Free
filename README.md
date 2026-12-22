# AI Dubber Free

Windows desktop application for Khmer dubbing, subtitles, and batch video processing.

## Release an update

1. Update `App/VERSION` to the next semantic version (for example `1.0.1`).
2. Commit and push the source changes to `main`.
3. Create and push a matching tag such as `v1.0.1`.
4. GitHub Actions builds and publishes `AI-Dubber-Free-Installer.zip` to the GitHub Release.
5. The app's **Update** button checks the latest public GitHub Release and downloads that installer package.

The workflow excludes `App/.venv`, `App/Data`, generated subtitle/audio/video files, and other local runtime data.
