# ParserLite provenance and local changes

BotParser includes a namespaced subset of ParserLite under
[`botparser/_vendor/parser_lite`](../botparser/_vendor/parser_lite). It is
based on the following public upstream revision and includes local adaptations.

```text
repository: https://github.com/sokoko-org/nonebot-plugin-parser-lite
baseline branch: standalone
baseline commit: dd33596729691d2fa8a8257d180502d41335ce2a
baseline version: 1.3.3
baseline git tree: bb6edca605e04898f708061a2c5fd8fb40040d0f
baseline published: 2026-08-12T17:11:44Z
reviewed standalone: 36e7624650395f54a298eecbbc45fcafe54955c2
reviewed main: 270f8e75a9ee (1.3.9rc2)
```

The public X backport revisions and recorded hashes are in
[PARSER_LITE_BACKPORTS.json](PARSER_LITE_BACKPORTS.json).

## X evolution and what we adopted

- [#319 / 1c69f87](https://github.com/sokoko-org/nonebot-plugin-parser-lite/commit/1c69f87b225ca412d329e0ae70c220e606b08cbc):
  EasyComment/thread timeline extraction was replaced by X guest activation and
  `TweetResultByRestId`. Adopted the endpoint, public web-client identifier,
  GraphQL features/field toggles and `data.tweetResult` envelope.
- The current standalone branch caches guest tokens for two hours using a
  monotonic clock. Adopted per-instance state and TTL. Added one bounded refresh
  for HTTP 401/403; HTTP 429 and server errors are not retried.
- [#325 / 2155025](https://github.com/sokoko-org/nonebot-plugin-parser-lite/commit/215502549e4786dc86eed5c70ce6eb4fb192d627):
  adopted optional `Views.count`; additionally tolerate an absent views object.
- Current X user responses use `profile_bio` instead of `legacy.description`.
  Adopted that structure while retaining old-response compatibility.
- The upstream note-tweet work (including
  [fe8dd96](https://github.com/sokoko-org/nonebot-plugin-parser-lite/commit/fe8dd9698b824f6ad55a2849534e8a0586ccc9fe))
  prefers complete `note_tweet` text. Adopted that part, without Article models.

These are adaptations into the existing API, not cherry-picks or a branch merge.


X metadata reuses the existing HTTP client with request-scoped headers.
The upstream web-client identifier is not a user credential; guest tokens
remain in memory. The parser does not ship account cookies.

## BotParser adaptations

BotParser's integration code is independently authored. The ParserLite MIT
license covers the vendored ParserLite code, not the rest of BotParser.

`PARSER_LITE_BACKPORTS.json` is retained unchanged. Both X backported files are
identical to their recorded hashes after LF normalization. BotParser does not
claim the original complete upstream Git tree is present. Instead
[`BOTPARSER_CHANGES.json`](BOTPARSER_CHANGES.json) records every included vendor
file's original and migrated SHA-256, plus the exact list modified beyond the
namespace rewrite; `tests/test_provenance.py` verifies the migrated inventory
and unchanged X backport hashes.

Local changes beyond namespacing:

- Bilibili short links route from validated redirect targets without fetching the
  video landing page. Anonymous view, WBI/nav and playurl requests reuse SPI
  device cookies in the existing in-memory client; explicit credentials retain
  precedence. No account login, fingerprint activation or new dependency is added.
- Task-scoped config resolves platform size/duration/retry/quality/cache paths
  through metadata, deferred download and FFmpeg; imported config references
  are preserved. Downloader retries read that config at execution time.
- Core owns bounded result caching and cleanup. Vendor pipeline no longer starts
  browser cleanup or imports rendering on shutdown. Shared HTTP pools close on
  the last Core owner and reopen on subsequent initialization; Bilibili helpers
  resolve the current shared client rather than retaining closed references.
- TLS verification is enabled. Only transport and recoverable HTTP failures
  retry, with no redirect-decorator retry multiplication; X's refresh is intact.
  Stream no-progress deadlines and real byte-size limits apply regardless of
  Content-Length. Failed/cancelled partial files are removed; DASH siblings are
  cancelled and awaited when either transfer fails.
- FFmpeg subprocesses have deadlines, kill/wait on cancellation and remove failed
  outputs; m3u8 remux uses the same execution path. DASH merge remains stream copy;
  LivePhoto composition remains the original implementation with a duration guard.
  Remote-derived output names are sanitized before filesystem writes.
- Core observes all four platforms, hides vendor diagnostic payloads, filters
  HTTPX request URL logs only in Core context, and removes Bilibili's raw-response
  diagnostic file dump. Download wrapper repr no longer reveals its URL. RedNote
  example signature comments are omitted. Douyin keeps fractional duration.
- Rich terminal progress is replaced with the existing no-output callback shape;
  rendering and unused platform dependencies are not declared or installed.
- Internal Core observation imports are relative so the same source works both
  as a standalone package and inside AstrBot's plugin namespace. Plugin ZIPs
  include Core source and this provenance, without a separate Core installation.

## License and attribution

The original ParserLite [MIT license and copyright notices](PARSER_LITE_LICENSE)
are retained and included in the wheel metadata. This license applies to
ParserLite, not to the entire BotParser project. No project-wide license has
been selected.

Interaction reference: the original-message reaction was requested from
[`astrbot_plugin_link_resolver`](https://github.com/vacacia/astrbot_plugin_link_resolver/tree/c1b6c018854212d17e25a969a552944713beef87)
(AGPL-3.0). BotParser independently calls NapCat's `set_msg_emoji_like` API;
no implementation or configuration code from that plugin is copied or bundled.
