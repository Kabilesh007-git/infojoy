# INFOJOY — Multi-User Security Report

**Date:** 2027-01-02  
**Scope:** Security controls for independent download sessions, ownership verification, path traversal prevention, and sensitive URL protection.

---

## 1. Security Controls Implemented & Verified

1. **Cryptographically Secure Session IDs (`download_engine/sessions.py`):**
   - `generate_download_id()` uses `secrets.token_hex(8)` (16 lowercase hex characters, 64 bits of CSPRNG entropy), validated strictly against `DOWNLOAD_ID_RE = ^[a-f0-9]{16}$`.
   - Movie names and usernames are never used as security tokens.
2. **Strict Ownership Verification (`DownloadSessionManager.get_session_for_owner`):**
   - Every session records `user_id` (`ij_<sha256[:24]>` from signed Flask session cookie `_get_owner_id()`).
   - A `download_id` alone never grants access: cross-user requests to `/<download_id>`, `/api/download/<id>/status`, `/api/download/<id>/metadata`, `/api/download/<id>/file`, and `/api/download/<id>/cancel` all return HTTP **`403`**.
   - Unknown or malformed session IDs return HTTP **`404`**.
3. **Path Traversal & Filename Isolation (`SessionStorageLayout`):**
   - `session_dir()`, `temp_part_path()`, and `session_file_path()` reject `"/"`, `"\\"`, `".."`, and `"\x00"` and verify `os.path.realpath()` stays strictly inside `sessions_root()` or `temp_root()`.
   - Two users downloading different movies with identical titles (`Same Movie Title`) write to separate `sessions/<download_id>/` directories and never overwrite each other.
4. **Private Source URL & Internal Path Redaction:**
   - `metadata.json` and `/api/download/<id>/metadata` never store or return `f_link` / `authorized_source`.
   - Public session responses strip internal `filename` filesystem paths (`result.pop("filename", None)`).
5. **Existing Protections Preserved:**
   - SSRF validation (`security.validate_safe_url`, `assert_safe_url`), rate limiting (`_check_rate_limit`), and cross-origin protections remain active.
