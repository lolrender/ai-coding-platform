# M2A Stage 1 Implementation Report

Status: **PASS**

Stage 1 only was implemented. No save, Git, editor, vendor, checkpoint, restore, terminal, or AI functionality was added. No dependencies were installed. Protected planning/review documents were not edited.

## Files Changed

- `ai_platform/config.py` — added the planned Stage 1 configuration defaults. Existing M1 defaults were not changed.
- `ai_platform/security.py` — added optional `AppError.details`, defaulting to `None`.
- `ai_platform/http_server.py` — `_send_error()` now includes `details` only when explicitly supplied as a non-`None` value.
- `tests/test_stage1.py` — added focused tests for existing/new configuration defaults, `AppError` compatibility, explicit details preservation, HTTP omission of absent details, and conditional serialization.

## Configuration Defaults

Existing M1 limits remain unchanged, including the 64 KiB global JSON-body limit.

New defaults:

| Setting | Default | Rationale |
| --- | ---: | --- |
| `max_save_body` | 8 MiB | Separate save-body cap from the unchanged 64 KiB global JSON limit, as required by the save contract. |
| `max_git_status_entries` | 2,000 | Bounds status parsing and response size. |
| `max_git_log_entries` | 50 | Bounds log output to a small, useful recent history. |
| `max_diff_files` | 500 | Bounds per-file diff processing. |
| `max_diff_bytes` | 512 KiB | Bounds diff payload before non-truncatable overflow is rejected. |
| `max_git_output_bytes` | 4 MiB | Bounds total Git command output before truncation or failure handling. |
| `max_git_config_bytes` | 256 KiB | Conservative cap for the safety-critical config scan/read; well below the 4 MiB Git output cap so oversized configuration fails closed before parsing. |
| `max_git_config_entries` | 2,000 | Bounds config parsing and matches the status-entry order of magnitude. |
| `git_timeout_seconds` | 15.0 seconds | Bounds Git subprocess execution while allowing normal local repository operations. |

The config-scan/read defaults are intentionally explicit: 256 KiB and 2,000 entries keep the scan bounded without increasing any M1 limit or the global JSON-body limit.

## Test Results

- Stage 1 gate:
  `python -m unittest tests.test_security tests.test_paths tests.test_db tests.test_events tests.test_http -v`
  Result: **44 tests passed**, 0 failures, 0 errors.
- Compile:
  `python -m compileall -q ai_platform tests`
  Result: **exit 0**.
- Full discovery:
  `python -m unittest discover -s tests -v`
  Result: **49 tests passed**, 0 failures, 0 errors (44 M1 tests plus 5 Stage 1 tests).

## Unresolved Issues

None.
