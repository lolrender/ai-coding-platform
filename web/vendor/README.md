# Vendored CodeMirror

- Package: codemirror 5.65.21 (MIT)
- Upstream: https://registry.npmjs.org/codemirror/-/codemirror-5.65.21.tgz
- Source: pinned npm registry tarball (no npm/package.json/lockfile used)
- Purpose: static browser assets only; not Python dependencies
- Included: LICENSE, AUTHORS, codemirror.js, codemirror.css, python.js, javascript.js (6 files)
- Verification: archive SHA-512 integrity and SHA-1 shasum verified against registry values; archive SHA-256 verified; each vendored file SHA-256 verified against plan values; tar inspected for absolute paths/.. traversal/symlinks/hardlinks
- Update procedure: repeat provenance verification against the new pinned values, re-verify hashes, update MANIFEST.json, and update this README. Never add a bundler/npm/node_modules.
