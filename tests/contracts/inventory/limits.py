"""Coverage boundaries of the declared probes, by script and reference."""

from contracts.inventory.interface_samples import LIMITS as INTERFACE_LIMITS

# These are the observed limits of each probe, not blanket claims about a module.
PROBE_LIMITS = {
    "inbound_profile": (
        "Direct sender names, language preservation and a later update. The Loader requires trusted "
        "account metadata and rejects group, public and substituted identities."
    ),
    "service_discovery": (
        "Own package discovery and imports with local files, repeated lookup and retirement. "
        "No loading from shared server paths."
    ),
    "orm_retry": (
        "Transient SQLite failures in a private read transaction. Writes, expired owners and "
        "cancellation do not qualify for retry."
    ),
    "worker_ports": (
        "Plugin-owned SDK channel with ordered frames, local blobs and registered resources. "
        "No native worker bootstrap, host bot interception or remote service."
    ),
    "db_ports": (
        "SQL parameters, rows, validation and a caller-owned channel with a memory database. "
        "No host database server or replacement of the default engine."
    ),
    "ai_channel": (
        "Explicit tool catalogs, invocation, removal and local knowledge synchronization. "
        "Uses a controlled embedding provider and a private vector database."
    ),
    "ai_migrations": (
        "Private SQL grounding, alias cleanup and migration reports with scoped writes. "
        "No shared database migration or vector backfill."
    ),
    "ai_http_runs": (
        "Session-bound run registration, cancellation, persona selection and local history. "
        "No HTTP listener, authentication server or inference."
    ),
    "ai_turns": (
        "Turn guards, clock, budget, output and tool messages under local authority. "
        "No hosted agent loop or model execution."
    ),
    "ai_task_state": (
        "Private task transitions, authorized approval records, existing templates and trigger parsing. "
        "No scheduler registration, master approval request or background execution."
    ),
    "ai_thread_handles": (
        "Private session selection, thread recall, episode and knowledge handles with scoped storage. "
        "Candidate inputs are controlled. No shared index or live model."
    ),
    "sdk_proxy": (
        "Private catalog fields, local patch callbacks and writeback. Includes removal, replacement and "
        "shutdown. No cross-process delivery, shared settings, file transfer or HTTP routes."
    ),
    "mys_empty_roles": (
        "Synthetic publisher success with an empty role list, no writes on intake or refresh. "
        "Native HTTP and worker reply streams are controlled separately. Loader removes account IDs."
    ),
    "ai_bridge": (
        "In-process schema, argument, extra and context conversion and a generation-local catalog. "
        "No remote installation or RPC dispatch."
    ),
    "sdk_triggers": (
        "An in-process SDK plugin sees text, file, mention and meta events on the native bot "
        "queue and the Loader dispatcher. Includes ties and permission checks, not live adapter traffic."
    ),
    "private_settings": (
        "Plugin-local render groups, own plugin settings and service switches, including "
        "permission checks, persistence and partial updates. No host settings or HTTP access."
    ),
    "scheduler_api": (
        "Local declared jobs, summaries, filters, missing remote targets and authorized actions. "
        "No HTTP endpoints, remote workers or host scheduler control."
    ),
    "service_read": (
        "The same SDK plugins call a JSON service locally on the reference and across two YGL modules. "
        "Private read grants only. Tests cancellation and reuse, undeclared services, denied writes and "
        "provider retirement. Native child-process RPC and arbitrary exception transport are untested."
    ),
    "ai_favorability": (
        "Owner-scoped updates, restore and deduplication with current and legacy schemas. "
        "No global maintenance or background access to other identities."
    ),
    "ai_curation": (
        "Private entity and participant views, SQL mutations and lexical index reconciliation. "
        "Merge checks cover invalid arguments only. No shared WebConsole or remote vector store."
    ),
    "sdk_plugin": (
        "One in-process SDK package, registration, private SQLite writes, local meta services, "
        "unreachable service error, media, group reply and shutdown. Loader also checks restart, "
        "user separation and expiration. No cross-worker channel or live delivery."
    ),
    "sdk_config": (
        "Typed fields, invalid values, catalog and attached proxy patching with an isolated configuration. "
        "No changes to a shared server or push to another process."
    ),
    "sdk_ai": (
        "Offline SDK and legacy tool registration, aliases, hot enable, visibility, local calls and removal. "
        "Invocation requires the authorized tool profile and model SDK. No live provider or approvals."
    ),
    "runtime_views": (
        "Static plugin scans, meta dependencies and configuration round trips in a private directory. "
        "Loader binds the plugin in-process and refuses additional GsCore workers."
    ),
    "registry_retirement": (
        "Same-name registration across two generations, local service and hook cleanup. "
        "Loader checks stale references. No remote installation or control of a different package."
    ),
    "resource_manager": (
        "Asynchronous resource registration, presence and lookup in an isolated cache. "
        "Loader restricts file sources and lifetime to the current package."
    ),
    "task_models": (
        "Authenticated private configuration operations with synthetic model names and in-memory task nodes. "
        "Graph synthesis and overrides only. No public web endpoints or model inference."
    ),
    "database_group": (
        "Private SQLite group counts across adapters, batch limits, partial commit, rollback, retry and unchanged rows."
    ),
    "notification": (
        "Isolated subscriptions and ordered command, scheduled and targeted output. "
        "Includes rejected, stale and unknown delivery. No live platform or remote recipient."
    ),
    "management_web": (
        "Private in-process routes. Tests HTML parts, authenticated button mounting, anonymous rejection, "
        "resource GET/HEAD, file boundaries and retirement. No public server or administrator login."
    ),
    "ai_trigger": (
        "Local opt-in only. Compares tool registration, schema and invocation of real plugin triggers. "
        "A detached tool cannot grant itself a delivery context. The index uses a plugin-owned encoder "
        "and private in-memory Qdrant when installed. No remote model or MCP process."
    ),
    "ai_http": (
        "In-memory HTTP agent events, capture bot, streaming, private history, cancellation and limits. "
        "Does not open a listener or expose sessions."
    ),
    "ai_wire": (
        "Offline request effort and retry decisions. Provider profiles require PydanticAI. No network client."
    ),
    "ai_provider": (
        "Offline local tools with provider SDKs installed. Compares four model factories, task settings, "
        "local provider settings, catalog responses, client rotation and OpenAI requests against an "
        "in-memory transport. No external model calls or WebConsole login."
    ),
    "ai_binding": (
        "Private UID lookup on the active built-in and plugin binding tables. Includes rejection of "
        "retired tables, other users, other adapters and detached tasks. No cross-owner inventory."
    ),
    "ai_web": (
        "Offline parsing, request shaping, key selection, error classification and provider cooldown. "
        "Uses controlled responses. No external search, fetch, credential store or MCP connection."
    ),
    "ai_persona": (
        "Private persona deployment, legacy migration, conflicts, rollback, portrait matching and source metadata. "
        "No remote installation, model inference or host profile access."
    ),
    "ai_bulk": (
        "Private memory counts, batches and authorized deletion with episode FTS maintenance. "
        "No global purge, imported database, shared preferences or external vectors."
    ),
    "ai_nodes": (
        "Authorized graph export, import, attachment lookup and purge in the current delivery. "
        "No global graph, mounted host files or network access."
    ),
    "ai_memory_writes": (
        "Thread assignment, speaker and entity lookup, retention, edge decay and index maintenance "
        "for the current user, receiver and channel. No unscoped maintenance or model extraction."
    ),
    "ai_federation": (
        "Native journal and persona migration, episode privacy, preference updates, delegation context and "
        "archive search within one caller. No production history, model execution or cross-user access."
    ),
    "ai_library": (
        "Managed local images, pending and rejected tags, SQL search, selection, private persona ZIPs "
        "and sanitized deployment settings. No model, remote repository or external tagging worker."
    ),
    "ai_meme_store": (
        "Private SQLite pack membership, image metadata, term matching and pending tag transitions. "
        "No remote image tagging or public store."
    ),
    "ai_lexical": (
        "Private identity FTS5 indexing, search and deletion within the authorized conversation. "
        "No global corpus or cross-group recall."
    ),
    "ai_fts": (
        "Private SQLite FTS5 reconciliation, body search, image demotion, expiry and deletion. "
        "No host backup or background reconciliation."
    ),
    "ai_search": (
        "Native provider request construction, response handling and failures using isolated HTTP "
        "and MCP transports. No external search, provider credentials or live token validation."
    ),
    "ai_output": (
        "Private SQL and file-backed tool results, full-text lookup, cognition links and retention. "
        "Controlled search results. Vector functions cover configuration and the disabled service."
    ),
    "ai_kit": (
        "Offline kit discovery, slot selection, prompt composition, hook lifecycle and local renderers. "
        "Registration does not grant model, scheduler or external storage access."
    ),
    "test_ai_meme": (
        "Loader-only checks of local image normalization, filtering, cache isolation and scoring. "
        "No remote collection, automatic tagging or model inference."
    ),
    **INTERFACE_LIMITS,
    "public_api": (
        "Checks URL, response decoding, error behavior and local cache reuse with HTTPX transports. "
        "No live provider traffic or host delivery."
    ),
    "trace_metadata": (
        "Manual trace and HTTP collector lifecycle, anonymous metadata, private archive "
        "queries and counts. No automatic capture of host requests or plugin messages."
    ),
    "plugin_local": (
        "Local defaults, IP parsing, isolated counters, Ambr tables and browser policy while AI is disabled. "
        "No host authentication, proxy configuration, installations or remote API."
    ),
    "mys_api_surface": (
        "MysApi aliases, method signatures, model types, diagnostics, synthetic request shapes and "
        "private texture bytes. QR helpers check signatures and precedence of the meta-plugin. "
        "Supervisor planning and state transitions only. No signal forwarding, child process, "
        "live payment, QR authentication, external passport or device registration."
    ),
    "history_cache": (
        "Opt-in private non-account deliveries. Raw segments, queue writes, pagination, "
        "session summaries, explicit expiration, disabled retention and reopen. No shared console history."
    ),
    "traffic": (
        "Startup UUID cleanup and a plugin-local WebUser table inside a separate lifecycle database. "
        "No host sign-in, administrator or role grants. "
        "Private command summaries, deltas, rollover, aggregates and traffic across restart. "
        "No host-wide dashboard or autonomous collection."
    ),
    "backup_files": (
        "Private resource copies, same-day replacement, exact date expiry and glob cleanup. "
        "Manifest parsing, entry-name validation and cached plugin directory statistics. "
        "ZIP, preview, skip and overwrite with rollback copies require active management "
        "authority for the plugin's resources. Includes private chunked ZIP uploads and expiry, "
        "excluding host storage and live database replacement. File tree and hints are plugin-scoped."
    ),
    "command_dialogue": (
        "Legacy and SDK handlers with an in-process bot, private command replies and timeouts. "
        "Wrong sender, expired code, reuse and stopping while waiting are YGL checks."
    ),
    "command_reply": (
        "Native and typed command adapters with a known absence of recall IDs. "
        "Group and direct replies, original sender and quote, media and targeted "
        "delivery within the current route. No third-party sends or moderation."
    ),
    "plugin_surface": (
        "Local resource archives, color text, account type hierarchy, token projection and disabled verification. "
        "QR image and offline model message conversion. No master configured. "
        "No login transport or interactive verification. "
        "Message roles with empty host lists, inline media, memory references and eviction. "
        "Host-bound adapter events, HTTP direct replies, slot contention, meta events and dialogue history. "
        "No YGL raw receiver or arbitrary platform delivery. "
        "Pinned group media after eviction. Extra owner isolation is Loader-only. No remote image fetch. "
        "Service prefix keywords, forced identity refresh and command declaration. "
        "Agent hook filtering, capability checks, composition and slot replacement with AI disabled. "
        "Plugin admin page registration, removal and local model aliases without a WebConsole server. "
        "AI-off registration, manual records, check callbacks, entity binding and local embedding plugin. "
        "Mirror classification and non-Git snapshots only. Template markup and decoded image pixels, "
        "local fonts, CSS and Markdown. No Git writes, network rendering, model service or platform delivery."
    ),
    "worker_restart": (
        "0.13.0 supervised startup and scheduler requests only, without notification. "
        "Three isolated interpreters per side, matching shutdown order, rate guard and legacy model resolution. "
        "Trigger index, direct callbacks, default Bot stream hooks and adapter arguments. "
        "No restart of AstrBot, custom shell command or platform delivery."
    ),
    "resource_download": (
        "Offline public mirror, nested indexes, file changes, errors and JSON expiry. "
        "Loader reads declared static resources only and confines JSON caching to the plugin directory."
    ),
    "database_bind": (
        "GsCore 0.13.0 private SQLite binds. Registration, independent same-name tables, startup, "
        "hook order, per-statement migration recovery, late binds, backup selection, savepoints, "
        "queue priority, cancellation, SQL interruption, timeout rollback, explicit sessions, "
        "role and credential reads, schema reflection, qualified table CRUD and CSV across reopen. "
        "Public JSON cache reopen and Loader-only private cache isolation. "
        "Loader uses logical paths and private owner files. Only managed session factory contexts. "
        "No external DSN, unrestricted engine or backup export."
    ),
    "mys_passport": (
        "CN app session and Cookie exchange. Synthetic aliases, versions, incomplete returns, "
        "refusal, restart and isolation. Native HTTP vs a scoped provider operation. "
        "No live credentials, QR login or production provider."
    ),
    "table_management": (
        "Registered plugin tables in isolated SQLite with management authority. Covers metadata, "
        "filters, CRUD, CSV batches, merge, rollback, startup snapshots and legacy statistics. "
        "Excludes host databases, cross-owner restores and WebConsole access."
    ),
    "stored_user": "Synthetic GsUser rows, explicit and omitted adapters, missing fields, invalidation and two process generations. The Loader keeps adapter files separate when native omits the adapter filter.",
    "data_path": "Existing local files, directory creation, cwd-relative targets and reopen across two processes. Loader anchors returned paths to the profile and denies targets outside it.",
    "trigger": "Registered callbacks, ordering and match samples; adapter-specific triggers need a trusted event.",
    "layout": "Pinned ordinary and meta-plugin layouts; cross-profile imports require a host grant.",
    "message": "Wire models, segments and image encoding at two configured JPEG qualities. Conversion uses asyncio.to_thread independently of the shared pool. Delivery acknowledgments depend on the adapter.",
    "orm": "Compared private SQLite models and sessions. Ordered UID lists and role switching were exercised on the pinned WavesBind model, including legacy lists and empty selections. Owner data stays partitioned by actor and adapter.",
    "cache": "Compared built-in and plugin-defined User and Cache policies across reopen. --selection-only checks owner and role isolation, callback order and arguments, deferred writes, errors on either side of the first write savepoint, uniqueness failures and retained rows. Cache methods delegating through super are exercised. Custom SQL inside cache callbacks and writes from account query hooks remain unverified.",
    "cache_maintenance": "Compared GsCache maintenance across restart, transaction errors and cancellation. Native updates all owners; the Loader requires a private GsUser store.",
    "image_tools": "Fixed drawing inputs, pixels, variable font weights, wrapping and cached avatars via "
                   "controlled HTTP. Includes Pillow builds rejecting an isolated newline glyph. "
                   "Live URLs still require media authority.",
    "image_io": "Compared inline references, image types, encoder bytes, frames, cursor positions and errors. Remote and filesystem reads are outside this probe.",
    "mys_exchange_arguments": "Canonical and versioned full_sk, domestic and overseas single-reference results, domestic default ticket and authority errors. The full versioned header requires separate authority.",
    "mys_multi_exchange": (
        "Confirmed overseas sets with versioned cookie, login and session references. "
        "The v2 input probe binds the submitted account alias to the exchange. "
        "The mapped-role probe checks a secondary role and an independently authorized target. "
        "The refresh probe compares a refusal and replacement of all three stored fields after reopening. "
        "Compared cookie field order, role cards, owner isolation and queries after both processes reopened. "
        "After a lost receipt the Loader fences resubmission. Native may submit again. "
        "Domestic device enrollment has a separate probe."
    ),
    "mys_domestic_enrollment": (
        "Original private intake after a confirmed session exchange and role card. "
        "Compares account writes, image pixels, and reopened reads including queryless session GET. "
        "A separate plugin compares typed and direct session reads with a fixed game parameter. "
        "Mapped roles distinguish role reads from reads authorized for the session holder. "
        "The refresh probe uses the actor's stored session with separately granted exchanges. "
        "The v2 probe includes direct sessions and ticket results with an alias supplied on intake. "
        "Only an invocation-local proof intent is supported. Standalone proof strings are unavailable. "
        "Stored profiles cover retained or absent fingerprints, including initialization on "
        "a first session or role read and rejection of an in-flight profile replacement. "
        "Pre-cookie device setup and real device login are outside this probe."
    ),
    "mys_account": "Isolated credentials and controlled HTTP. No production login, signing issuer or service acceptance.",
    "player_delivery": "Original handlers with a private CoreRuntime grant, SQLite and a cooperating loopback issuer. The live scheduler host has no such player issuer. Standalone overseas Star Rail signing remains unavailable.",
    "mys_read_error": "Owner's read-only GET, connection refusal, malformed response, ordered messages, and no-Bot failure. Uncertain requests are not replayed.",
    "account_refresh": (
        "Owner refresh, missing and malformed credentials, stored rows and reopen. "
        "Bulk refresh covers empty and single-owner inventory only. Multi-owner writes are denied. "
        "The SDK issuer rejects the matching native request on first load and reopen. No live exchange."
    ),
    "account_enumeration": "Compared raw lists with a private administrator grant. Ordinary production chat cannot enumerate.",
    "upstream_account": "Original chat callbacks on synthetic inputs. --binding-card compares registered private cards, model fields, footer pixels and GsPush field errors. Shared-role reads retain owner isolation. --account-status also compares callback replacement, ordered badges and registered account counters on explicit read-only snapshots. No production administrator inventory.",
    "mys_cache": (
        "Sync and async cache hits, image conversion, expiration and exceptions in isolated processes. "
        "Loader entries belong to one active lease and retired generations are denied."
    ),
    "mys_models": "Compared pinned model definitions and public endpoint values and regions. A declaration does not authorize network access.",
    "player_json": "Overseas role JSON and dated GET plus mainland and overseas calculation reads. Compared nested records, ordered IDs and provider refusal. Foreign users and revoked grants made no resource calls on Loader. Synthetic data only.",
    "mys_game_session": "Shared plugin compares session profile, independent Cookie consent, role list, owner storage and reopen. Loopback issuer, no live login, mobile signature or device registration equivalence.",
    "mys_game_cookie": "Shared test plugin on both game workers. Two domestic game-token APIs, scalar cookie reference, refusal, owner and input-type separation. No live login or extended response fields.",
    "starrail_profile": "Star Rail mainland profile with three ordered reads on a single role grant. Controlled services, private RGB comparison, changed level on reopen and refusal on the final read.",
    "starrail_roster": "Original Star Rail handler with mainland and overseas signed reads, separate mainland detail grant, privacy refusal, missing overseas detail URL, isolated owner, reopen and private RGB comparison. Controlled services only.",
    "mys_daily_card": "Original overseas daily cards in Genshin and Star Rail. Checked joined role reads, refusal, isolated owner, reopen and exact RGB through the prepared event sender. Controlled services and test event only.",
    "genshin_compute": "Original inventory handler with independent card and calculation grants. Compared full batch fields, device, controlled refusal and unbound actor. Successful inventory rendering and live publisher access are unverified.",
    "mys_cn_note": "Mainland status with default and custom stored device profiles, original game handlers and public GET/JSON calls under bounded multi-path grants. The publisher and issuer are controlled. New device issuance and live sessions remain open.",
    "mys_initial_fingerprint": "No row, role without credentials and overseas pre-session lookup. Signed issuer performs one initialization per consent. No live registration, generated device value or signature comparison.",
    "mys_device_binding": "Native private handler with existing device attributes. Compare parsing, owner queries, shared Cookie across roles, storage, device receipt order, empty account and refusal. A second identical request reuses confirmed receipts. Conflicting sessions and concurrent role changes deny completion. No device generation or live login.",
    "mys_device": "Direct login/save with a stored private Cookie, confirmed session and exact device grant. Controlled acceptance, business refusal, malformed profile and restart. No device generation or live authentication.",
    "mys_history": "Role session metadata, committed reference and paged private GET on both territories. Controlled services. The worker never receives an exportable key. No real login or third-party link export.",
    "mys_role_cookie": "Secondary role cookie issued on both territories, domestic registration handler and two direct GET readers. Checked ordered fields, cookies, error handling and reopen. No live credentials, overseas registration query or collection action.",
    "mys_fixed_get": "Cold domestic and overseas GET JSON reads via the public API and original handler, with distinct proof profiles. Compared role fields, application, success and refusal. No live service, native cache lifetime or signature algorithm comparison.",
    "mys_activity": "Read-only status and rewards in both regions for Genshin and Star Rail. Checked missing credentials, request fields, refusal, malformed success, reopened storage and recovery. No reward claim or live service.",
    "mys_ledger": "Original monthly readers with repeated success, refusal and recovery. Checked regional role fields, device headers, private delivery, other actor and revoked grant. No live publisher, login or check-in.",
    "mys_request_types": "Checked identity of the public request-module imports against their canonical types and endpoints. A plugin used the mapped account classes and request alias in a controlled private game-record GET.",
    "hakush": "Compared all 25 TypedDict models and four public readers in each sealed profile against GsCore. Checked method, URL, user agent, dictionary and non-dictionary results, and malformed JSON. Host detail requests are limited to IDs in the pinned public catalog. Live provider availability and arbitrary private requests remain unverified.",
    "subscribe": "Compared private preferences, privileged owner provisioning and text/options via an isolated bound recipient. No scheduled delivery or live platform transport.",
    "help": "Compared account hints, default-prefix errors, texture files, required help fields, duplicate registration, owner cleanup, rendering, cached output and offline HTML inputs for BBS and HHW. Host projection and live downloads are separate.",
    "scheduler": "Compared job registration and management. See scheduler_timing_contract.py for misfires and retirement.",
    "scheduler_timing": (
        "Worker-local job ordering, callback arguments and results, coalescing, missed runs, "
        "cancellation and replacement. Running synchronous threads may finish after stop. "
        "No scheduled platform delivery."
    ),
    "ai": "Disabled registry, resource directory layout, and seeded string helper samples. Enabled providers and live model calls remain open.",
    "app_life": "In-process ASGI and QR form behavior. Public HTTP exposure and real accounts remain open.",
    "shutdown_event": "Same plugin completed background work at shutdown across two native lifespans and two worker generations.",
    "sign": "Stored owner sessions, expiry, single renewal, failure status, reopen, private and group summaries, and one-owner daily inventory. POST uses an isolated transport. No live account actions or challenge service.",
    "mys_bbs": "Controlled public post and collection responses. The Loader test injects a web proof issuer and omits native mobile headers. Production signing and endpoint acceptance remain open.",
    "genshin_role_records": "Original overseas Genshin and Star Rail handlers with synthetic enrollment, fixed role authorization and a loopback TLS publisher. Star Rail compares the application and device for index, challenge and rogue_tourn. Repeated Genshin index reads revalidate across calls. Domestic and custom devices remain open.",
    "pool": (
        "Generation-owned threads and isolated pure plugin functions with value arguments over a typed pipe. "
        "No host executor, arbitrary object serialization or inherited command context."
    ),
    "inbound_adapter": "Compared controlled adapter frames. Production YGL lacks trusted raw frames and role grants.",
    "bot_identity": "Compared event equality, receiving bot identity, mentions and session keys for adapter frames and command text. Command events have no websocket connection.",
    "core_directory": "Lifecycle database only. Compared native user rows, groups, counts, language, aggregation, cleanup errors and reopen. Private chat cannot enumerate the directory. No platform roster sync.",
    "user_language": "Compared bound-user language, group limits, nickname selection and translation lookup. Other users require another grant.",
    "push_model": "Compared SrPush, UID lookup, mutations and reopening. With --config-switch, maps field hints to actual model writes and checks ordinary/denied owners. No notification delivery.",
    "sqlite_transaction": "Compared first-savepoint durability, rollback, concurrent updates and reopening. Guarded account writes keep an outer transaction. Cross-owner visibility differs.",
    "minigg": "Compared controlled external responses and errors. Live availability depends on the publisher.",
    "minigg_catalog": "Compared finite public catalog queries and success bodies. Core can withhold provider error bodies.",
    "waves_owner_preference": "Compared text-only option replies, including hiding the button action for owned UID lists; rich adapters remain open.",
    "waves_account_lookup": "Compared two upstream account lookup methods on isolated synthetic owner rows before and after reopening, including duplicate and pre-migration rows.",
    "waves_binding_cleanup": "Compared the fixed plugin's call to Bind.delete_uid and its subsequent owner-scoped cleanup, including a repeated removal and a process restart. Record creation is reported separately.",
    "core_config_log": "Compared local configuration and logging. Host-wide configuration changes require host authorization.",
    "native": "Two generations of the same self-owned test plugin, as a directory or a pinned standalone file. Compared replies, service ownership and routing, lifecycle and persisted state. Unexercised event shapes remain open.",
    "service": "Compared local service gates and priority. Cross-profile management requires host authorization.",
    "sv_routing": "Compared prefix resolution, registration snapshots, registry versions and authorized route settings across two generations. Shared cross-plugin dispatch is native-only.",
    "binding": "Compared isolated UID lists, mutations, Cookie field selection, region precedence and local account-derived IDs. GsBind checks include insertion, group reads after reopen, and distinct mapped columns with an explicit profile inventory grant (--only-distinct). Other models and production inventory grants are outside the distinct comparison.",
    "binding_upsert": "Compared GsBind conflict targets, selected columns, chunk commits, cancellation and restart. Explicit IDs require an existing binding owned by the current user and adapter.",
    "config": "Profile-local settings and button callbacks, progress, failure and interruption. No WebConsole server.",
    "config_manager": "Compared profile-local config sets, file operations and cache identity. Shared host ACL is separate.",
    "profile_store": "Profile-local switches, priority, deferred writes, migration and registration. Mutable arguments are shared only within an authorized write scope. ACL fields remain restricted.",
    "target": "Controlled adapter, ordered text/file/image frames and invocation-scoped waiter registries. "
              "Same-route command replies on the worker result path. No live cross-actor grant.",
    "adapter_log": "Four native wire levels, connection replacement and native error behavior. The local adapter retains level counts only.",
    "package_discovery": (
        "Default branch selection, local dependency and manifest planning, cache and store fallback only. "
        "No remote manifests or installation. "
        "Discovery order, circular imports, retry, startup flags, provider binding and legacy settings. "
        "The meta probe checks package exports and symbol identity before registration, "
        "while a provider is active and after removal. No external service requests. "
        "The variant probe covers file and directory layouts, relative imports, cache "
        "identity and chat replies through mode changes in a single profile."
    ),
    "gss": "Compared sync and async connection callbacks, one-target send, a missing target and broadcast with two in-memory adapters. Disconnect retention differs. Live host adapter connections remain unverified.",
    "startup_order": "Compared the scheduler state in startup and shutdown hooks. The worker withholds ready until startup completes.",
    "binding_snapshot": "Compared committed UID reads while a second SQLite connection holds a write transaction, and after commit or rollback.",
    "mys_role_card_loader": "Compared account-level region requests and plugin subclass dispatch with a test identity and controlled service. Game-device authentication is a separate transport contract.",
    "mys_live_exchange": (
        "Overseas single-reference exchange through the public API and original chat handlers. "
        "Checks include issuer failures, rotation, saved-session reads and uncertain submissions. "
        "The native standalone proof is a string. The Loader requires a complete authorized request. "
        "The separate multi-field probe covers compound overseas results."
    ),
}


CURRENT_LIMITS = {
    "tests/contracts/mys/mys_request_types_contract.py": (
        "Verifies identity for request-module imports from api and models. Exercises a plugin "
        "subclass with controlled records. Importing an endpoint does not authorize its use."
    ),
    "tests/contracts/messaging/sv_routing_contract.py": (
        "Prefix and registry changes across reload. GsCore keeps the original SV owner after "
        "force=True. The Loader also honors revocation by the active package. The comparison "
        "records this stricter gate separately and checks both services after re-enabling."
    ),
    "tests/contracts/media/help_contract.py": (
        "Current pin via --current. Default and custom icon pixels, resource bytes, label truncation, "
        "registration, cleanup, core and plugin help, cached output, chart axes, isolated database "
        "title counts and status components. No host telemetry or full status card. The core help "
        "renderer requires a registered core_command prefix. Loader assets stay inside the profile."
    ),
    "tests/contracts/config/core_config_log_contract.py": (
        "Profile configuration, logger types, severity, binding, plugin labels and exception decoration. "
        "The worker retains only bounded severity and call-site information. Host denials propagate."
    ),
    "tests/contracts/config/config_manager_contract.py": (
        "Private config sets, type aliases, directory layout and dated JSONL indexes, shards, "
        "legacy files, counts and retention. Worker cleanup requires management permission "
        "and rejects unrelated files. No host log access or frontend assets."
    ),
    "tests/contracts/ai/ai_contract.py": (
        "AI disabled. Profile-local provider settings, task registration, graph persistence, "
        "routing and configuration fingerprints. Plugin nodes, tool packs, local trigger replay, "
        "default prompt composition, scope keys, agent profiles, message filtering, "
        "reply plans, private persona edits, local skill discovery and resources, MCP configuration and "
        "tool conversion. Script and installation checks cover rejection only. No named host personas, "
        "live model, background memory ingestion, MCP transport or real delivery."
    ),
    "tests/contracts/messaging/message_contract.py": (
        "Event and message fields, nested forward normalization, indexed previews and "
        "the configured image path. Cache access requires a declared static resource. No uploads."
    ),
    "tests/contracts/runtime/app_life_contract.py": (
        "0.13.0 in-process ASGI alias, router and static requests, empty CORS list, QR bytes, "
        "status replacement and controlled image responses. No listener or live authentication."
    ),
    "tests/contracts/messaging/subscribe_contract.py": (
        "0.13.0 private subscription operations, receiver selection, stale connection writeback and reopen. "
        "In-memory records, paging and events in a single owner partition. Broadcast requires "
        "pre-bound routes to one destination and surfaces delivery errors. Controlled adapter only. "
        "No global history, persistent history cache, AI inbox or live platform delivery."
    ),
    "tests/contracts/mys/mys_domestic_enrollment_contract.py": (
        "Private 0.13.0 handlers with synthetic ticket and v2 session inputs. "
        "Role list, Cookie storage, enrollment image, reopen, owner refresh and refusal. "
        "No real device, issuer or game credentials."
    ),
    "tests/contracts/plugins/package_discovery_contract.py": (
        "--variant parent checks intermediate packages, import precedence and generation cleanup. "
        "--imports covers generation-local module caching, RSS attribution and name normalization. "
        "--meta covers local manifests, provider hooks, model resolution, legacy configuration and "
        "dependency plans with a supplied manifest fetcher and controlled external Git status. "
          "Git queries cover a non-Git directory, an absent entry and supplied commit and mirror records. "
          "Tool selection uses explicit configuration. No host process inspection, Git execution or reloading. "
          "Also checks Python requirement planning and an empty queue flush. The Loader refuses installations. "
        "Plugin page registration, file lookup and in-process ASGI routes include an unauthenticated 401. "
        "No host login, WebConsole listener, cross-profile loading or remote catalog."
    ),
    "tests/contracts/storage/push_model_contract.py": (
        "Private role settings only. --commands dispatches the same bind, switch, read and removal "
        "plugin across process generations. --builtin-only checks model identities and owner isolation. "
        "--config-switch uses the original Star Rail Push model. No scheduled delivery."
    ),
    "tests/contracts/mys/mys_role_card_contract.py::mys_role_card_loader": (
        "Private account requests, argument-sensitive cache identity, custom overrides, headers and "
        "enrolled game devices against a loopback issuer. An unissued device is rejected."
    ),
    "tests/contracts/mys/mys_read_error_contract.py": (
        "Synthetic read replies, malformed completed GETs and exceptions. No retry of an unknown "
        "request outcome and no live challenge service."
    ),
    "tests/contracts/services/gss_contract.py": (
        "Memory adapters only. Connection callbacks, send and broadcast, retained connection "
        "identities, expiry, overlapping reconnect, priority task dispatch, ordered sends, local "
        "receipts and clean shutdown. No host platform registration."
    ),
    "tests/contracts/accounts/upstream_account_contract.py": (
        "Synthetic role writes, table readiness, card pixels, account counters and errors. "
        "Inventory rendering requires the explicit private test snapshot. "
        "Owner isolation differs for a shared role. --ordered-reply checks worker frames, "
        "including direct forward nodes. Transport headers depend on the HTTP client version. "
        "No external authentication or platform receipt."
    ),
}
