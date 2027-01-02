# Changelog

## [0.17.2](https://github.com/mcgeezy/relaytv/compare/v0.17.1...v0.17.2) (2027-01-02)


### Bug Fixes

* validate peer handoff identity against public media view ([#253](https://github.com/mcgeezy/relaytv/issues/253)) ([627a799](https://github.com/mcgeezy/relaytv/commit/627a799db831bb915bb797401b8a080cc3faea66))

## [0.17.1](https://github.com/mcgeezy/relaytv/compare/v0.17.0...v0.17.1) (2027-01-01)


### Features

* add mouse-triggered dismiss button and unified cursor auto-hide ([#250](https://github.com/mcgeezy/relaytv/issues/250)) ([682a8ec](https://github.com/mcgeezy/relaytv/commit/682a8ecaf9feaecbc1fb8287991bccf2ddcb856d))
* add mouse-triggered Qt playback controls bar and track pickers ([#251](https://github.com/mcgeezy/relaytv/issues/251)) ([8970352](https://github.com/mcgeezy/relaytv/commit/89703529024f1406bdb5e8aa6704e60cf2816dec))


### Bug Fixes

* evict forbidden Jellyfin catalog prefixes immediately on HTTP 403 ([abbe745](https://github.com/mcgeezy/relaytv/commit/abbe745077c145c615d3401f5733cf390f68009f))
* fence mpv socket replacements and retire stale playback work ([bd9b6b7](https://github.com/mcgeezy/relaytv/commit/bd9b6b70a187597c1af7444168143ed7b7f93380))
* preserve IPTV favorites across duplicate playlists and cap Plex artwork references ([abbe745](https://github.com/mcgeezy/relaytv/commit/abbe745077c145c615d3401f5733cf390f68009f))
* prevent lock-held I/O stalls and native Qt idle request storm ([bd9b6b7](https://github.com/mcgeezy/relaytv/commit/bd9b6b70a187597c1af7444168143ed7b7f93380))
* render native Qt toast artwork on PySide6 6.7 and 6.12 ([bd9b6b7](https://github.com/mcgeezy/relaytv/commit/bd9b6b70a187597c1af7444168143ed7b7f93380))
* validate and normalize expected playback identity before peer handoff ([206f0cf](https://github.com/mcgeezy/relaytv/commit/206f0cff3f3d39368919cf84f6d8d2a69e69c099))


### Performance Improvements

* cache Seerr configuration by runtime snapshot identity ([abbe745](https://github.com/mcgeezy/relaytv/commit/abbe745077c145c615d3401f5733cf390f68009f))
* compress README screenshots losslessly with optipng ([f6f6f77](https://github.com/mcgeezy/relaytv/commit/f6f6f77a9072f19c8e58dd9045cbe68a84951368))
* cut idle Pi IPC/CPU wakeups and microSD state write amplification ([bd9b6b7](https://github.com/mcgeezy/relaytv/commit/bd9b6b70a187597c1af7444168143ed7b7f93380))
* deduplicate yt-dlp fallbacks, CEC bus probes, Qt cursor sweeps, and soak forks ([bd9b6b7](https://github.com/mcgeezy/relaytv/commit/bd9b6b70a187597c1af7444168143ed7b7f93380))
* eliminate test mDNS timeouts and restore Docker build layer cache ([f6f6f77](https://github.com/mcgeezy/relaytv/commit/f6f6f77a9072f19c8e58dd9045cbe68a84951368))
* eliminate web remote queue DOM churn and harden reconnect/settings refresh flows ([206f0cf](https://github.com/mcgeezy/relaytv/commit/206f0cff3f3d39368919cf84f6d8d2a69e69c099))
* optimize IPTV SQLite WAL concurrency and Plex catalog/auth paths ([abbe745](https://github.com/mcgeezy/relaytv/commit/abbe745077c145c615d3401f5733cf390f68009f))
* optimize TV overlay/idle surfaces, pagination appends, and GPU blur overdraw ([206f0cf](https://github.com/mcgeezy/relaytv/commit/206f0cff3f3d39368919cf84f6d8d2a69e69c099))
* reduce Jellyfin requests and batch unified browse work ([abbe745](https://github.com/mcgeezy/relaytv/commit/abbe745077c145c615d3401f5733cf390f68009f))


### Documentation

* document TV mouse controls and trim completed migration notes ([#252](https://github.com/mcgeezy/relaytv/issues/252)) ([fb1bea1](https://github.com/mcgeezy/relaytv/commit/fb1bea14ad3d7e266a88cb2afdb126943f0207b0))
* explain HDMI-CEC controls, stream quality and playback recovery ([#243](https://github.com/mcgeezy/relaytv/issues/243)) ([1c4e082](https://github.com/mcgeezy/relaytv/commit/1c4e0828d7f7ac542add9c30dd74e0ef9dbcd5c0))
* simplify quick install and update instructions ([#245](https://github.com/mcgeezy/relaytv/issues/245)) ([bb82a47](https://github.com/mcgeezy/relaytv/commit/bb82a47cdaf7aec31fb10917812a0ab6ee2539f5))

## [0.17.0](https://github.com/mcgeezy/relaytv/compare/v0.16.0...v0.17.0) (2026-12-26)


### Features

* control TV power, volume and HDMI inputs from the RelayTV remote ([#242](https://github.com/mcgeezy/relaytv/issues/242)) ([96a15fb](https://github.com/mcgeezy/relaytv/commit/96a15fb26660148bc8eeacb2742951e3abc4acbd))
* customize HDMI-CEC playback actions and protect manual pauses ([#240](https://github.com/mcgeezy/relaytv/issues/240)) ([42b97f2](https://github.com/mcgeezy/relaytv/commit/42b97f241a9847e347edf651f9a49b4b442b220f))


### Bug Fixes

* improve automatic stream selection and Plex/Jellyfin transcode handling ([#241](https://github.com/mcgeezy/relaytv/issues/241)) ([275404f](https://github.com/mcgeezy/relaytv/commit/275404fd1c865d29a276001dba6d9d938b6c0f3b))
* wake standby TVs on play despite cached HDMI-CEC aborts ([#239](https://github.com/mcgeezy/relaytv/issues/239)) ([9afb6a4](https://github.com/mcgeezy/relaytv/commit/9afb6a494bd297e36fffe6dd3131736659aa07ac))


### Documentation

* refresh RelayTV setup and integration guides for v0.15 and v0.16 ([#237](https://github.com/mcgeezy/relaytv/issues/237)) ([d56f953](https://github.com/mcgeezy/relaytv/commit/d56f95347d424bb90744c38c6ad44fd66ce0c73a))

## [0.16.0](https://github.com/mcgeezy/relaytv/compare/v0.15.0...v0.16.0) (2026-12-24)


### Features

* make the Qt dashboard the default for new DRM/KMS installs ([#232](https://github.com/mcgeezy/relaytv/issues/232)) ([eec715b](https://github.com/mcgeezy/relaytv/commit/eec715b8f77a7a3f235b65a636251f138f81eed9))
* show notifications with large thumbnails on DRM/KMS displays ([#231](https://github.com/mcgeezy/relaytv/issues/231)) ([cf97d14](https://github.com/mcgeezy/relaytv/commit/cf97d142811cceeae9fc8a95f5c931b195b9576a))
* upgrade existing DRM consoles to the Qt dashboard by default ([#235](https://github.com/mcgeezy/relaytv/issues/235)) ([70ca719](https://github.com/mcgeezy/relaytv/commit/70ca71960fe80746ede856b0c76b5f2b53f74008))


### Bug Fixes

* preserve playback recovery and safe DRM upgrades in RelayTV 0.16 ([#236](https://github.com/mcgeezy/relaytv/issues/236)) ([2b4d17b](https://github.com/mcgeezy/relaytv/commit/2b4d17b816614945deb191c460e35736022ee14f))
* select compatible Raspberry Pi 4 streams and discover HEVC devices ([#233](https://github.com/mcgeezy/relaytv/issues/233)) ([912a80d](https://github.com/mcgeezy/relaytv/commit/912a80dd98856b80fd71b9900108c08bc4cd4dea))

## [0.15.0](https://github.com/mcgeezy/relaytv/compare/v0.14.1...v0.15.0) (2026-12-22)


### Features

* keep the screen awake during video playback ([#225](https://github.com/mcgeezy/relaytv/issues/225)) ([1af5ec4](https://github.com/mcgeezy/relaytv/commit/1af5ec40511c643e3d73ab010e8e2aa7f6494feb))
* reorganize remote settings and preserve edits across navigation ([#230](https://github.com/mcgeezy/relaytv/issues/230)) ([247eccd](https://github.com/mcgeezy/relaytv/commit/247eccdd26d5638c1dbe628ffd2ae761f16c63e1))
* verify GPU decoding at startup and use it for playback and stream selection ([#229](https://github.com/mcgeezy/relaytv/issues/229)) ([36bed4f](https://github.com/mcgeezy/relaytv/commit/36bed4f793a1ed993b15390a0d7f67ec0fdca4b3))
* verify Pi 4 HEVC hardware decoding before Jellyfin direct play ([#227](https://github.com/mcgeezy/relaytv/issues/227)) ([cf78640](https://github.com/mcgeezy/relaytv/commit/cf78640149190ed5265620417a5e811bd408032f))


### Bug Fixes

* enforce upload quotas before spooling and reclaim expired media on low disk space ([0fa5284](https://github.com/mcgeezy/relaytv/commit/0fa5284c04157e94723733ed1ba08bd7df6beda6))
* improve installer portability, headless display checks and host log filtering ([0fa5284](https://github.com/mcgeezy/relaytv/commit/0fa5284c04157e94723733ed1ba08bd7df6beda6))
* keep desktop input and focus available under idle notifications ([#224](https://github.com/mcgeezy/relaytv/issues/224)) ([2708245](https://github.com/mcgeezy/relaytv/commit/2708245f49549c3dd787a907e1b2894a249cb6f9))
* keep explicit Jellyfin tracks and subtitle preferences consistent across settings saves and item changes ([0fa5284](https://github.com/mcgeezy/relaytv/commit/0fa5284c04157e94723733ed1ba08bd7df6beda6))
* keep Jellyfin status responsive and recover stalled mpv playback ([#228](https://github.com/mcgeezy/relaytv/issues/228)) ([5c4f11d](https://github.com/mcgeezy/relaytv/commit/5c4f11d3e84f6ba30cb9f0b29c5a4b87fda5aa63))
* keep media server retries tied to the original session and bound discovery and IPTV work ([0fa5284](https://github.com/mcgeezy/relaytv/commit/0fa5284c04157e94723733ed1ba08bd7df6beda6))
* preserve playback and queue edits, protect catalog refreshes and deliver startup notifications ([#226](https://github.com/mcgeezy/relaytv/issues/226)) ([b333ce2](https://github.com/mcgeezy/relaytv/commit/b333ce2726ea7b70067c6e27f8a0f6fe6ce02ceb))
* preserve playback and resume state across overlapping requests, stops and restarts ([0fa5284](https://github.com/mcgeezy/relaytv/commit/0fa5284c04157e94723733ed1ba08bd7df6beda6))
* prevent lost settings updates and recover incomplete web UI loads ([0fa5284](https://github.com/mcgeezy/relaytv/commit/0fa5284c04157e94723733ed1ba08bd7df6beda6))
* stabilize Qt shutdown, overlays, live updates and native media artwork ([0fa5284](https://github.com/mcgeezy/relaytv/commit/0fa5284c04157e94723733ed1ba08bd7df6beda6))
* tighten request validation, peer identity checks, media URL handling and log redaction ([0fa5284](https://github.com/mcgeezy/relaytv/commit/0fa5284c04157e94723733ed1ba08bd7df6beda6))


### Documentation

* record the repository review findings and remediation plan ([0fa5284](https://github.com/mcgeezy/relaytv/commit/0fa5284c04157e94723733ed1ba08bd7df6beda6))

## [0.14.1](https://github.com/mcgeezy/relaytv/compare/v0.14.0...v0.14.1) (2026-12-07)


### Bug Fixes

* avoid post-live relay IPv6 blackholes, unblock async teardown, and prevent stale position bleed ([#198](https://github.com/mcgeezy/relaytv/issues/198)) ([1121f9a](https://github.com/mcgeezy/relaytv/commit/1121f9a4f3e26311d06e3cffdbd5e70578a163de))
* deduplicate realtime snapshots, lock status session reconciliation, and fix UI state races ([#201](https://github.com/mcgeezy/relaytv/issues/201)) ([c069dbf](https://github.com/mcgeezy/relaytv/commit/c069dbf3b6d304447524c404be4da9e12b1e2c80))
* eliminate Jellyfin AB-BA lock inversion, fence restart_current, add worker shutdown, and memoize FD/IPTV lookups ([#199](https://github.com/mcgeezy/relaytv/issues/199)) ([b178c8a](https://github.com/mcgeezy/relaytv/commit/b178c8af541086c02f0537347a3ea3d2e2f4aef6))
* fix Pi 4 hwdec deadlock, googlevideo 302 redirects, Jellyfin HLS transcode auth, and browse 404 ([#208](https://github.com/mcgeezy/relaytv/issues/208)) ([211af21](https://github.com/mcgeezy/relaytv/commit/211af213df0e61a57d31758ed94c1ba539388dd5))
* harden container supervision, non-blocking yt-dlp startup, worker shutdown, and dependency parity ([#200](https://github.com/mcgeezy/relaytv/issues/200)) ([9c6d609](https://github.com/mcgeezy/relaytv/commit/9c6d609a9a3175277d99e456869c8bc9b785c998))
* harden Qt shell runtime, ARM engine parity, and supervisor lifecycle ([#193](https://github.com/mcgeezy/relaytv/issues/193)) ([b655b6f](https://github.com/mcgeezy/relaytv/commit/b655b6f72ad5c50ddb9a545c907fecc7d3472c36))
* harden resolver strategy finality, coalesced cancellation, and atomic yt-dlp updates ([#195](https://github.com/mcgeezy/relaytv/issues/195)) ([0d17928](https://github.com/mcgeezy/relaytv/commit/0d17928e61dcb60adc556a07b26d02137aa5bba7))
* harden runtime GPU decode probing, enable default mpv hwdec, and cache device discovery ([#196](https://github.com/mcgeezy/relaytv/issues/196)) ([605ef2c](https://github.com/mcgeezy/relaytv/commit/605ef2c60d6623c811bd8af1f65eecbfd0ada2d4))
* revise Settings menu for operability, live-apply safety, and cohesiveness ([#197](https://github.com/mcgeezy/relaytv/issues/197)) ([d09f08a](https://github.com/mcgeezy/relaytv/commit/d09f08aec2af4ef60c8c6ca75f7bd206022dc2ed))

## [0.14.0](https://github.com/mcgeezy/relaytv/compare/v0.13.2...v0.14.0) (2026-12-04)


### Features

* add multi-language and locale support for UI and TV surfaces ([#188](https://github.com/mcgeezy/relaytv/issues/188)) ([2132fed](https://github.com/mcgeezy/relaytv/commit/2132fed979ce43292604e3600827d502cd91f161))
* complete architecture follow-ups and shared Jellyfin cast attribution ([#190](https://github.com/mcgeezy/relaytv/issues/190)) ([465f863](https://github.com/mcgeezy/relaytv/commit/465f863eae8d5a0d3d06def623c4e2178ff0c5e2))
* complete Track 2 media, catalog, Hebrew RTL, and CJK localization ([#191](https://github.com/mcgeezy/relaytv/issues/191)) ([4de87a7](https://github.com/mcgeezy/relaytv/commit/4de87a76e63e38d1fbdd565528d6ca71b2ecd50e))


### Bug Fixes

* cap opentelemetry-api below 1.46 for FastAPI compatibility ([#192](https://github.com/mcgeezy/relaytv/issues/192)) ([2318d05](https://github.com/mcgeezy/relaytv/commit/2318d05447fa38db526e70c37228e137a831b872))

## [0.13.2](https://github.com/mcgeezy/relaytv/compare/v0.13.1...v0.13.2) (2026-11-27)


### Bug Fixes

* redesign TV overlay toast notifications with electric-blue smoked-glass styling and bezel animations ([#185](https://github.com/mcgeezy/relaytv/issues/185)) ([a736ca1](https://github.com/mcgeezy/relaytv/commit/a736ca1e7a1965405d75d3b4d5739b4306dc243d))
* support in-place installer updates with rollback and refresh docs ([#187](https://github.com/mcgeezy/relaytv/issues/187)) ([631d4bd](https://github.com/mcgeezy/relaytv/commit/631d4bd226410a136b6970bf335d31de70a64b25))

## [0.13.1](https://github.com/mcgeezy/relaytv/compare/v0.13.0...v0.13.1) (2026-11-26)


### Bug Fixes

* fall back to Seerr /_next/image when image caching is disabled ([#183](https://github.com/mcgeezy/relaytv/issues/183)) ([4e1d18a](https://github.com/mcgeezy/relaytv/commit/4e1d18a0a07fe961e082f7cdff1a333757037b4d))
* harden yt-dlp format selection, EJS fallback, JS runtime checks, and persisted pruning ([#181](https://github.com/mcgeezy/relaytv/issues/181)) ([f7e9dfe](https://github.com/mcgeezy/relaytv/commit/f7e9dfe788076809cc10ec80d8e3547c5f00b1f1))

## [0.13.0](https://github.com/mcgeezy/relaytv/compare/v0.12.3...v0.13.0) (2026-11-26)


### Features

* curate viable audio outputs and support NVIDIA CDI GPU reservations ([#175](https://github.com/mcgeezy/relaytv/issues/175)) ([59966d7](https://github.com/mcgeezy/relaytv/commit/59966d770b9c6e6958e01a365c6a9e8129590554))
* support playing shared RTSP and RTSPS stream links ([#179](https://github.com/mcgeezy/relaytv/issues/179)) ([6afce05](https://github.com/mcgeezy/relaytv/commit/6afce0557deab863d9d3318b92ca855c120b9cda))
* **ui:** integrate Android native header bridge for server switcher and app menu ([#176](https://github.com/mcgeezy/relaytv/issues/176)) ([2b2b5b3](https://github.com/mcgeezy/relaytv/commit/2b2b5b351fa570a95a77632b408819da75c44421))


### Bug Fixes

* harden cross-origin auth, outbound SSRF, playback lifecycle, integrations, Android UI, and installer ([#178](https://github.com/mcgeezy/relaytv/issues/178)) ([3b957d7](https://github.com/mcgeezy/relaytv/commit/3b957d725f4ead2c9128612f0d2fda191f6116fa))
* stop post-live reaper on close_all and isolate sleep spies by thread ([#180](https://github.com/mcgeezy/relaytv/issues/180)) ([3024c5f](https://github.com/mcgeezy/relaytv/commit/3024c5f18e6366de5e2f2ea0a25d6f4771c555a3))

## [0.12.3](https://github.com/mcgeezy/relaytv/compare/v0.12.2...v0.12.3) (2026-11-22)


### Bug Fixes

* advance queue when live streams and durationless relays end ([#174](https://github.com/mcgeezy/relaytv/issues/174)) ([60ad6bb](https://github.com/mcgeezy/relaytv/commit/60ad6bb8a865303346910d85063943cf8130846b))
* harden installer portability, .env persistence, and secret redaction ([#170](https://github.com/mcgeezy/relaytv/issues/170)) ([4af97d4](https://github.com/mcgeezy/relaytv/commit/4af97d4f9617dd4907626da79d43c187000d60e1))
* harden resolved stream URLs, subprocess sentinels, and thumbnail cache ([#172](https://github.com/mcgeezy/relaytv/issues/172)) ([e8eaccb](https://github.com/mcgeezy/relaytv/commit/e8eaccb000108e1d542f6baf42f7d1c60c9bace9))
* harden security boundaries, player lifecycle, integrations, installer, and UI ([#173](https://github.com/mcgeezy/relaytv/issues/173)) ([9210593](https://github.com/mcgeezy/relaytv/commit/9210593f08d6f24ba4050f6e0e0e8832ef2fd76b))
* preserve custom headless image remote choice on installer reruns ([#171](https://github.com/mcgeezy/relaytv/issues/171)) ([b2bef96](https://github.com/mcgeezy/relaytv/commit/b2bef96121113f6b85aa3e8d0237c66e17be4228))
* streamline mobile Settings layout, button sizing, and section grouping ([#168](https://github.com/mcgeezy/relaytv/issues/168)) ([cfde462](https://github.com/mcgeezy/relaytv/commit/cfde462a75de5c74cff50827fe5e1611bba09a66))

## [0.12.2](https://github.com/mcgeezy/relaytv/compare/v0.12.1...v0.12.2) (2026-10-24)


### Bug Fixes

* preserve Jellyfin subtitle and audio stream metadata across queue transitions ([#166](https://github.com/mcgeezy/relaytv/issues/166)) ([9f6dfe7](https://github.com/mcgeezy/relaytv/commit/9f6dfe7a583bb371734afd9bbfe1518759d24ab9))

## [0.12.1](https://github.com/mcgeezy/relaytv/compare/v0.12.0...v0.12.1) (2026-10-19)


### Bug Fixes

* enlarge Seerr search bar and tighten UI header spacing ([#165](https://github.com/mcgeezy/relaytv/issues/165)) ([43f1215](https://github.com/mcgeezy/relaytv/commit/43f1215bcd8a8df2445d325f24fa09d681d91772))
* percent-encode Seerr search queries for multi-word terms ([#163](https://github.com/mcgeezy/relaytv/issues/163)) ([9784f01](https://github.com/mcgeezy/relaytv/commit/9784f0125324c070ac44d712e12e1d710ea73ba3))

## [0.12.0](https://github.com/mcgeezy/relaytv/compare/v0.11.2...v0.12.0) (2026-10-18)


### Features

* add unified multi-server browse and friendly header actions ([#157](https://github.com/mcgeezy/relaytv/issues/157)) ([e1351c5](https://github.com/mcgeezy/relaytv/commit/e1351c501f17aa38dc831c93862f2b354a2cea45))
* automatically import shared YouTube playlists ([#158](https://github.com/mcgeezy/relaytv/issues/158)) ([dcc79c8](https://github.com/mcgeezy/relaytv/commit/dcc79c8e56cc135a8e8e20364fec15d97c9f2ef7))
* enable live stream DVR rewind within cache window ([#147](https://github.com/mcgeezy/relaytv/issues/147)) ([a00b78b](https://github.com/mcgeezy/relaytv/commit/a00b78b632e3717f88db77b44884d51dd238a716))


### Bug Fixes

* preserve TV series browse position and enrich Now Playing thumbnails ([#162](https://github.com/mcgeezy/relaytv/issues/162)) ([6eebf22](https://github.com/mcgeezy/relaytv/commit/6eebf221643bcd7a7fd395624d2370684ef25a7c))
* prevent play-now from preserving current item to repeat on skip ([#154](https://github.com/mcgeezy/relaytv/issues/154)) ([a9a19ae](https://github.com/mcgeezy/relaytv/commit/a9a19ae06b37935c1df1df19606634f69d1c8081))
* protect Browse credentials and cancel cleared series imports ([#159](https://github.com/mcgeezy/relaytv/issues/159)) ([bf750c5](https://github.com/mcgeezy/relaytv/commit/bf750c50b4b9f4acd3121acd1345eb12d7fed001))
* recover stalled Qt libmpv VOD playback after audio underrun ([#155](https://github.com/mcgeezy/relaytv/issues/155)) ([a40486b](https://github.com/mcgeezy/relaytv/commit/a40486bbaa291787c33c97cf8e1ec26591352f0e))
* refine browse dashboard order, remove UI latency badges, and honor disabled server state ([#161](https://github.com/mcgeezy/relaytv/issues/161)) ([f80c747](https://github.com/mcgeezy/relaytv/commit/f80c7474089739b7c26cd12a1623e57a5e04d61b))


### Documentation

* balance README personal and shared viewing ([#160](https://github.com/mcgeezy/relaytv/issues/160)) ([30dd14a](https://github.com/mcgeezy/relaytv/commit/30dd14ac852bff68bf554fb7bae1413682db85a6))
* highlight QR access and shared media browsing ([#156](https://github.com/mcgeezy/relaytv/issues/156)) ([568c55e](https://github.com/mcgeezy/relaytv/commit/568c55e729bab20102e0ee145b83d099c9eb2c97))
* update README with web video, Pi hardware profiles, and API token ([#152](https://github.com/mcgeezy/relaytv/issues/152)) ([74546df](https://github.com/mcgeezy/relaytv/commit/74546df15385de6a7518e06f02ef62f598766564))

## [0.11.2](https://github.com/mcgeezy/relaytv/compare/v0.11.1...v0.11.2) (2026-10-10)


### Bug Fixes

* keep libmpv surfaces in Qt composition after renderer recovery ([#151](https://github.com/mcgeezy/relaytv/issues/151)) ([06e087e](https://github.com/mcgeezy/relaytv/commit/06e087e8ab20150fc3e0463decfd7d2046836ccb))
* prevent YouTube playback stalls with bounded range requests ([#149](https://github.com/mcgeezy/relaytv/issues/149)) ([6e48c2a](https://github.com/mcgeezy/relaytv/commit/6e48c2a7dc8092cc64c260e955a7a77c460406cf))
* skip unplayable queued items during auto-advance ([#142](https://github.com/mcgeezy/relaytv/issues/142)) ([e37e3d3](https://github.com/mcgeezy/relaytv/commit/e37e3d31274cfa31d7296c718e9f93589fa7bec3))
* surface upcoming premieres and playback errors via toast notifications ([#143](https://github.com/mcgeezy/relaytv/issues/143)) ([438b5ba](https://github.com/mcgeezy/relaytv/commit/438b5bae157f86e8445be558815fc81568c3822e))


### Dependencies

* bump Deno to 2.9.7 with verified sha256 checksums ([#144](https://github.com/mcgeezy/relaytv/issues/144)) ([6a94698](https://github.com/mcgeezy/relaytv/commit/6a94698682746ecb7dfec31f4b102df85e4abe69))

## [0.11.1](https://github.com/mcgeezy/relaytv/compare/v0.11.0...v0.11.1) (2026-10-07)


### Bug Fixes

* default to configured audio language in mpv and jellyfin playback ([#139](https://github.com/mcgeezy/relaytv/issues/139)) ([f3d66ea](https://github.com/mcgeezy/relaytv/commit/f3d66ea38eea01d5979b6bd94e20155caa68ff62))
* implement model-aware Raspberry Pi 4 vs Pi 5 hardware defaults ([1bdd653](https://github.com/mcgeezy/relaytv/commit/1bdd653803b4ddd8d7e64c8f12d867ac78d41eb7))
* prevent idle dashboard freeze and supervise overlay renderer ([#100](https://github.com/mcgeezy/relaytv/issues/100)) ([94ae36d](https://github.com/mcgeezy/relaytv/commit/94ae36d7d4a3beb5a0caaa03e6c1dbca7aea86b6))
* protect queue moves and Plex lifecycle ([#98](https://github.com/mcgeezy/relaytv/issues/98)) ([8212de5](https://github.com/mcgeezy/relaytv/commit/8212de53edd6368fe703dbf5ae6d7e5f4ea09ddf))


### Performance Improvements

* optimize iptv channel catalog replacement using executemany ([#113](https://github.com/mcgeezy/relaytv/issues/113)) ([23d28e7](https://github.com/mcgeezy/relaytv/commit/23d28e7ad46c3f23fcc97c19b7de5338d12b77d0))
* optimize iptv m3u parsing using precompiled regex ([#133](https://github.com/mcgeezy/relaytv/issues/133)) ([7229e8b](https://github.com/mcgeezy/relaytv/commit/7229e8b2078149c960807ffb60d61eb3355e8f4b))
* optimize reorder_channel batch update using executemany ([#102](https://github.com/mcgeezy/relaytv/issues/102)) ([e0b0364](https://github.com/mcgeezy/relaytv/commit/e0b0364eb29afbf79939f2603cd846c8eb6d4ed1))

## [0.11.0](https://github.com/mcgeezy/relaytv/compare/v0.10.3...v0.11.0) (2026-09-10)


### Features

* add Plex integration ([ed05063](https://github.com/mcgeezy/relaytv/commit/ed0506364394fe84f6e960335e67f8de6d76a1b0))


### Bug Fixes

* harden integration settings and playback ([#95](https://github.com/mcgeezy/relaytv/issues/95)) ([26176f5](https://github.com/mcgeezy/relaytv/commit/26176f5f29bffe951e7cd19d09ac51e41b5eb40c))
* restore recognizable local provider icons ([#90](https://github.com/mcgeezy/relaytv/issues/90)) ([4c95b3a](https://github.com/mcgeezy/relaytv/commit/4c95b3a412ef031ba9e316b01baedd248d219e59))
* send Jellyfin token via Authorization header for login and control socket ([#94](https://github.com/mcgeezy/relaytv/issues/94)) ([2e509b5](https://github.com/mcgeezy/relaytv/commit/2e509b5af6b97f5b20cfbeeb4b2b294198582385))


### Documentation

* add 0.11.0 release highlight ([#96](https://github.com/mcgeezy/relaytv/issues/96)) ([4f60619](https://github.com/mcgeezy/relaytv/commit/4f60619d7466d08dafdba7c7f6037c5ea84e8f45))

## [0.10.3](https://github.com/mcgeezy/relaytv/compare/v0.10.2...v0.10.3) (2026-09-05)


### Bug Fixes

* improve remote, queue, Jellyfin, and idle surfaces ([#88](https://github.com/mcgeezy/relaytv/issues/88)) ([b4d6fa8](https://github.com/mcgeezy/relaytv/commit/b4d6fa852c383ddac1b072dcc61822fa0c4a1c96))

## [0.10.2](https://github.com/mcgeezy/relaytv/compare/v0.10.1...v0.10.2) (2026-08-30)


### Documentation

* align README with redesigned website ([0e7bb3e](https://github.com/mcgeezy/relaytv/commit/0e7bb3eddc404928d93ecd9979a5d86868f6124f))

## [0.10.1](https://github.com/mcgeezy/relaytv/compare/v0.10.0...v0.10.1) (2026-08-30)


### Bug Fixes

* bound thumbnail and metadata caches ([#76](https://github.com/mcgeezy/relaytv/issues/76)) ([16aa93e](https://github.com/mcgeezy/relaytv/commit/16aa93e21aeae0bccfe45e6bb1eefcb3d9e643dc))
* canonicalize URL host parsing ([#70](https://github.com/mcgeezy/relaytv/issues/70)) ([1f46673](https://github.com/mcgeezy/relaytv/commit/1f46673ace1b577563c064753237bac6bbdea737))
* close post-audit concurrency gaps ([#85](https://github.com/mcgeezy/relaytv/issues/85)) ([fc4f669](https://github.com/mcgeezy/relaytv/commit/fc4f6697823d78e1dba426abc50237e307311041))
* configure shared Jellyfin cast identity ([e4b847c](https://github.com/mcgeezy/relaytv/commit/e4b847cb84ea7ccfaf2b27fe0888716d6311e5f3))
* contain upload identifiers ([#71](https://github.com/mcgeezy/relaytv/issues/71)) ([b159fee](https://github.com/mcgeezy/relaytv/commit/b159feed9c9efa086221c52f91a2d1c1b4e53923))
* enforce latest playback intent ([#74](https://github.com/mcgeezy/relaytv/issues/74)) ([4880bc6](https://github.com/mcgeezy/relaytv/commit/4880bc68c7d67b65ea39a6036b1a5070548f342e))
* fall back after stalled queue handoff ([#66](https://github.com/mcgeezy/relaytv/issues/66)) ([1569aab](https://github.com/mcgeezy/relaytv/commit/1569aab68a9a4b8509202890e419ca51cbdb7a10))
* order durable state publication ([#73](https://github.com/mcgeezy/relaytv/issues/73)) ([415fbe2](https://github.com/mcgeezy/relaytv/commit/415fbe21b178f65702c20093d038c07467559454))
* own background service generations ([#72](https://github.com/mcgeezy/relaytv/issues/72)) ([51ac707](https://github.com/mcgeezy/relaytv/commit/51ac707fad5f6ba927410830aeab8100915b02a8))
* protect active media work ([#81](https://github.com/mcgeezy/relaytv/issues/81)) ([b31e568](https://github.com/mcgeezy/relaytv/commit/b31e56840d0551f40bdd0e0c6866e4661ba7b918))
* reject retired service results ([#80](https://github.com/mcgeezy/relaytv/issues/80)) ([fc89141](https://github.com/mcgeezy/relaytv/commit/fc89141b0940ac9085aab58a9de37575050ff0eb))
* reject stale playback telemetry ([#83](https://github.com/mcgeezy/relaytv/issues/83)) ([6ad0932](https://github.com/mcgeezy/relaytv/commit/6ad093246ad4fcb3c9aaea14e643e97df618edeb))
* remove unauthenticated control side effects from GET ([#68](https://github.com/mcgeezy/relaytv/issues/68)) ([47d7e60](https://github.com/mcgeezy/relaytv/commit/47d7e60367fa0c5015c20aa506c5efa9fd891e7e))
* report control and snapshot failures honestly ([#69](https://github.com/mcgeezy/relaytv/issues/69)) ([29c6aaf](https://github.com/mcgeezy/relaytv/commit/29c6aaf68bee6f24040fba3c9111f911027538ad))


### Performance Improvements

* keep upload ingestion off the event loop ([#75](https://github.com/mcgeezy/relaytv/issues/75)) ([a129324](https://github.com/mcgeezy/relaytv/commit/a12932463cf19655a36e8daafe89b5dfe50a0aa4))


### Documentation

* align release highlight with patch version ([#84](https://github.com/mcgeezy/relaytv/issues/84)) ([2e6978a](https://github.com/mcgeezy/relaytv/commit/2e6978a90d35778829f3f9e2c17de8586a543c54))
* plan functionality audit remediation ([#67](https://github.com/mcgeezy/relaytv/issues/67)) ([1db3afa](https://github.com/mcgeezy/relaytv/commit/1db3afaf16827f2c6ffa76428e1e8233a71f7150))
* record testing gates, discipline, and device workflow in AGENTS.md ([#78](https://github.com/mcgeezy/relaytv/issues/78)) ([176c150](https://github.com/mcgeezy/relaytv/commit/176c150e408364e30b8bab8bb63f5e2d976e3dbb))

## [0.10.0](https://github.com/mcgeezy/relaytv/compare/v0.9.2...v0.10.0) (2026-08-26)


### Features

* add native Seerr discovery and requests ([#65](https://github.com/mcgeezy/relaytv/issues/65)) ([f91a90e](https://github.com/mcgeezy/relaytv/commit/f91a90eebddfc899baf9f85d4a4714eb0d0d844e))
* prefer realtime WebSocket connectivity ([#63](https://github.com/mcgeezy/relaytv/issues/63)) ([c59305f](https://github.com/mcgeezy/relaytv/commit/c59305f74f95c7044e3ce31c620ba5f685718268))

## [0.9.2](https://github.com/mcgeezy/relaytv/compare/v0.9.1...v0.9.2) (2026-08-22)


### Bug Fixes

* retry Rumble with browser impersonation ([#62](https://github.com/mcgeezy/relaytv/issues/62)) ([a9fbc83](https://github.com/mcgeezy/relaytv/commit/a9fbc8355d673493f58eb9140df38217eba17e81))


### Documentation

* record the control socket and the missing MPV_* knobs ([#60](https://github.com/mcgeezy/relaytv/issues/60)) ([db4d1c3](https://github.com/mcgeezy/relaytv/commit/db4d1c3f236877b09af1cf195e42da0f738d3635))

## [0.9.1](https://github.com/mcgeezy/relaytv/compare/v0.9.0...v0.9.1) (2026-08-20)


### Bug Fixes

* keep yt-dlp current so playback stops dying on stale extractors ([#57](https://github.com/mcgeezy/relaytv/issues/57)) ([a0e1f2c](https://github.com/mcgeezy/relaytv/commit/a0e1f2c129b5b38dc8120725245ba49c0eda7575))


### Documentation

* correct the yt-dlp update defaults left stale by 0.9.1 ([#59](https://github.com/mcgeezy/relaytv/issues/59)) ([9454ff2](https://github.com/mcgeezy/relaytv/commit/9454ff2517bf371bbc98c9cfed778d200ae9de43))

## [0.9.0](https://github.com/mcgeezy/relaytv/compare/v0.8.0...v0.9.0) (2026-08-08)


### Features

* appear as a Jellyfin cast target ([#54](https://github.com/mcgeezy/relaytv/issues/54)) ([b30839a](https://github.com/mcgeezy/relaytv/commit/b30839a6337a385a36f138c9bbaab02547ff3fe1))
* send playback and the queue to another RelayTV device ([#52](https://github.com/mcgeezy/relaytv/issues/52)) ([606827a](https://github.com/mcgeezy/relaytv/commit/606827a705a5a35223a363448234bc5e362fe91e))


### Bug Fixes

* stop a retired Jellyfin session from driving the player ([#55](https://github.com/mcgeezy/relaytv/issues/55)) ([4620719](https://github.com/mcgeezy/relaytv/commit/462071999c93b57c3aaee65bc0f2cc84cadfa1fb))
* stop the Add URL modal submitting twice ([#56](https://github.com/mcgeezy/relaytv/issues/56)) ([fe21eee](https://github.com/mcgeezy/relaytv/commit/fe21eee8f415e6b3db594a85129b3965e148e872))

## [0.8.0](https://github.com/mcgeezy/relaytv/compare/v0.7.3...v0.8.0) (2026-07-22)


### Features

* add optional IPTV live channels — browse and play live TV alongside the rest of RelayTV, off by default and enabled in Settings ([4516bae](https://github.com/mcgeezy/relaytv/commit/4516baee9bae55bba94a6d53d1d85729ef5c0a74))
* build a curated My Channels home from added channels, with favorites pinned to the top and kept separate from the full catalog ([4516bae](https://github.com/mcgeezy/relaytv/commit/4516baee9bae55bba94a6d53d1d85729ef5c0a74))
* discover channels from custom M3U playlists (URL or pasted) and a built-in free-provider directory (iptv-org and Free-TV), adding the ones you want with a single tap ([4516bae](https://github.com/mcgeezy/relaytv/commit/4516baee9bae55bba94a6d53d1d85729ef5c0a74))
* manage IPTV sources — add, refresh, enable, disable, and remove owner-only playlists stored locally in /data/iptv.sqlite3 ([4516bae](https://github.com/mcgeezy/relaytv/commit/4516baee9bae55bba94a6d53d1d85729ef5c0a74))
* play a live channel now, play next, or add it to the queue, with per-channel availability checks ([4516bae](https://github.com/mcgeezy/relaytv/commit/4516baee9bae55bba94a6d53d1d85729ef5c0a74))
* present IPTV in the RelayTV glass design system across My Channels, Discover, and Sources on phone and desktop ([4516bae](https://github.com/mcgeezy/relaytv/commit/4516baee9bae55bba94a6d53d1d85729ef5c0a74))


### Bug Fixes

* keep live IPTV playback active across short buffering and telemetry gaps instead of ending the session ([4516bae](https://github.com/mcgeezy/relaytv/commit/4516baee9bae55bba94a6d53d1d85729ef5c0a74))
* show a stable LIVE status for live channels instead of flashing rolling HLS segment positions and durations ([4516bae](https://github.com/mcgeezy/relaytv/commit/4516baee9bae55bba94a6d53d1d85729ef5c0a74))


### Documentation

* add IPTV operator guidance and introduce live channels in the README with a My Channels phone mockup ([4516bae](https://github.com/mcgeezy/relaytv/commit/4516baee9bae55bba94a6d53d1d85729ef5c0a74))

## [0.7.3](https://github.com/mcgeezy/relaytv/compare/v0.7.2...v0.7.3) (2026-07-20)


### Bug Fixes

* mount stable Xauthority for Raspberry Pi Wayland installs ([#47](https://github.com/mcgeezy/relaytv/issues/47)) ([4a4e9e9](https://github.com/mcgeezy/relaytv/commit/4a4e9e913c8d2f73453ce27721edf7188a8b4b39))

## [0.7.2](https://github.com/mcgeezy/relaytv/compare/v0.7.1...v0.7.2) (2026-07-20)


### Bug Fixes

* resolve rotating display credentials at runtime ([c288fd3](https://github.com/mcgeezy/relaytv/commit/c288fd31756a9f68be11c7cc2d0f3925cfb6b2d5))

## [0.7.1](https://github.com/mcgeezy/relaytv/compare/v0.7.0...v0.7.1) (2026-07-20)


### Bug Fixes

* harden public playback data for Home Assistant ([#43](https://github.com/mcgeezy/relaytv/issues/43)) ([b477e72](https://github.com/mcgeezy/relaytv/commit/b477e7234f6c3ee52384527a0c0db7d7a2cc1058))

## [0.7.0](https://github.com/mcgeezy/relaytv/compare/v0.6.1...v0.7.0) (2026-07-19)


### Features

* add a visual product overview above generated GitHub Release notes ([3681b20](https://github.com/mcgeezy/relaytv/commit/3681b20fecccc173bc2a5463e36a5a31d8adbf28))
* modernize RelayTV branding and the built-in idle-screen banner ([3681b20](https://github.com/mcgeezy/relaytv/commit/3681b20fecccc173bc2a5463e36a5a31d8adbf28))
* modernize the Jellyfin browsing UI ([#40](https://github.com/mcgeezy/relaytv/issues/40)) ([296044a](https://github.com/mcgeezy/relaytv/commit/296044abc6ef0e7eeffe8454ab09c22eb40185dc))
* redesign the README as a product landing page with current phone and TV visuals ([3681b20](https://github.com/mcgeezy/relaytv/commit/3681b20fecccc173bc2a5463e36a5a31d8adbf28))
* redesign the remote, queue, and now-playing UI as a neon-glass control system with light mode ([d6eb8cf](https://github.com/mcgeezy/relaytv/commit/d6eb8cf12098c408e04c8b9c4988a71f0a7086b9))


### Bug Fixes

* cache-bust UI assets so deploys reach already-installed clients ([d6eb8cf](https://github.com/mcgeezy/relaytv/commit/d6eb8cf12098c408e04c8b9c4988a71f0a7086b9))
* harden the remote UI against silent connection loss on mobile ([d6eb8cf](https://github.com/mcgeezy/relaytv/commit/d6eb8cf12098c408e04c8b9c4988a71f0a7086b9))
* install and validate Docker dependencies on supported Linux hosts ([37fa7f1](https://github.com/mcgeezy/relaytv/commit/37fa7f18e6ac74ac2bee415a03a70bd4fa4f56e3))
* preserve operator environment settings across installer reruns ([37fa7f1](https://github.com/mcgeezy/relaytv/commit/37fa7f18e6ac74ac2bee415a03a70bd4fa4f56e3))
* prevent Compose from creating missing system bind paths ([37fa7f1](https://github.com/mcgeezy/relaytv/commit/37fa7f18e6ac74ac2bee415a03a70bd4fa4f56e3))
* protect user-managed Compose overrides during host detection ([37fa7f1](https://github.com/mcgeezy/relaytv/commit/37fa7f18e6ac74ac2bee415a03a70bd4fa4f56e3))
* publish a cache-safe README banner so GitHub renders the current brand asset ([3681b20](https://github.com/mcgeezy/relaytv/commit/3681b20fecccc173bc2a5463e36a5a31d8adbf28))
* stop the now-playing card flashing to idle every few seconds ([d6eb8cf](https://github.com/mcgeezy/relaytv/commit/d6eb8cf12098c408e04c8b9c4988a71f0a7086b9))


### Documentation

* add a reproducible Playwright workflow for refreshing README imagery ([3681b20](https://github.com/mcgeezy/relaytv/commit/3681b20fecccc173bc2a5463e36a5a31d8adbf28))
* document the native Linux support and Docker installation contract ([37fa7f1](https://github.com/mcgeezy/relaytv/commit/37fa7f18e6ac74ac2bee415a03a70bd4fa4f56e3))

## [0.6.1](https://github.com/mcgeezy/relaytv/compare/v0.6.0...v0.6.1) (2026-07-18)


### Bug Fixes

* a just-ended YouTube stream now plays from the start while YouTube is still processing the replay, instead of being skipped with a "processing" notice — playback begins within seconds, and once the background download completes, seeking and the full timeline switch on mid-playback ([0a6664e](https://github.com/mcgeezy/relaytv/commit/0a6664e50d0527a248369390f264e70dec5c0644))
* still-processing replays restart and auto-resume correctly, never reuse stale stream links, and fall back to the previous skip-with-notice behavior if the relay is disabled (RELAYTV_POSTLIVE_RELAY=0) or unavailable ([0a6664e](https://github.com/mcgeezy/relaytv/commit/0a6664e50d0527a248369390f264e70dec5c0644))
* wait for YouTube media URL availability ([a84b015](https://github.com/mcgeezy/relaytv/commit/a84b015e6f9fca04a4175a53fdb2db4588bf3d8a))


### Documentation

* planning-era architecture and roadmap documents consolidated into permanent ARCHITECTURE.md and POSTLIVE_REPLAY.md operator docs ([0a6664e](https://github.com/mcgeezy/relaytv/commit/0a6664e50d0527a248369390f264e70dec5c0644))

## [0.6.0](https://github.com/mcgeezy/relaytv/compare/v0.5.0...v0.6.0) (2026-07-12)


### Features

* support Emby servers with auto-detected branding, live configuration, capability-aware dashboards, and runtime-gated session restore ([8487d3d](https://github.com/mcgeezy/relaytv/commit/8487d3d1e374153c37efafc3fb856793daa54f85))


### Bug Fixes

* a just-ended YouTube stream now shows "YouTube is processing this live stream" and moves on to the next video instead of playing its final seconds and stopping — the replay plays normally once YouTube finishes processing it ([dc884cd](https://github.com/mcgeezy/relaytv/commit/dc884cd41fe409fac5cc5f388ebd0516bc0631e7))
* live YouTube streams keep your cookies and bot-challenge settings when handed to mpv, so a stream that resolves no longer hits a bot check the moment playback starts ([dc884cd](https://github.com/mcgeezy/relaytv/commit/dc884cd41fe409fac5cc5f388ebd0516bc0631e7))

## [0.5.0](https://github.com/mcgeezy/relaytv/compare/v0.4.0...v0.5.0) (2026-07-05)


### Features

* a machine-checked operations test matrix — every supported host profile (x11, wayland, headless, Raspberry Pi, arm64, external mpv) now has pinned runtime decisions and an operator validation checklist ([#26](https://github.com/mcgeezy/relaytv/issues/26)) ([945656d](https://github.com/mcgeezy/relaytv/commit/945656d5e934840bed35604958daa5928c8196fa))
* a top-to-bottom architecture overhaul — modular routes, a runtime config service, a playback transition service, a dedicated Jellyfin service, and an optional API token for locked-down networks ([#21](https://github.com/mcgeezy/relaytv/issues/21), [#22](https://github.com/mcgeezy/relaytv/issues/22), [#23](https://github.com/mcgeezy/relaytv/issues/23), [#24](https://github.com/mcgeezy/relaytv/issues/24), [#25](https://github.com/mcgeezy/relaytv/issues/25)) ([945656d](https://github.com/mcgeezy/relaytv/commit/945656d5e934840bed35604958daa5928c8196fa))
* deno ships in the image as yt-dlp's JavaScript challenge runtime, so YouTube playback keeps working as YouTube changes things ([945656d](https://github.com/mcgeezy/relaytv/commit/945656d5e934840bed35604958daa5928c8196fa))
* yt-dlp now keeps itself up to date — flip the new "Keep yt-dlp up to date" toggle in Settings and RelayTV checks daily in the background ([945656d](https://github.com/mcgeezy/relaytv/commit/945656d5e934840bed35604958daa5928c8196fa))


### Bug Fixes

* bot-checked YouTube videos are skipped with a friendly heads-up toast instead of being retried forever ([945656d](https://github.com/mcgeezy/relaytv/commit/945656d5e934840bed35604958daa5928c8196fa))
* closing a video glides back to the idle screen instead of flashing your desktop for a few seconds ([945656d](https://github.com/mcgeezy/relaytv/commit/945656d5e934840bed35604958daa5928c8196fa))
* device passthrough is now generated from what your host actually has, so the container starts cleanly on any box ([945656d](https://github.com/mcgeezy/relaytv/commit/945656d5e934840bed35604958daa5928c8196fa))
* live and just-ended YouTube streams now play instead of hanging on a black screen, and any stream that can't start shows a "Can't start stream" toast within 45 seconds instead of leaving you staring at nothing ([7f7d722](https://github.com/mcgeezy/relaytv/commit/7f7d722a621345345dc3b00897dd0ece30ec286d))
* Raspberry Pi 5 installs no longer trip over hardware decode nodes that only exist on the Pi 4 ([945656d](https://github.com/mcgeezy/relaytv/commit/945656d5e934840bed35604958daa5928c8196fa))
* your TV and RelayTV finally talk — turning the TV off or switching inputs pauses playback, and coming back resumes right where you left off (CEC) ([945656d](https://github.com/mcgeezy/relaytv/commit/945656d5e934840bed35604958daa5928c8196fa))
* YouTube bot checks now explain themselves everywhere — the warning toast also appears on direct plays and settings changes, and your current video keeps playing instead of dropping to a black screen ([7f7d722](https://github.com/mcgeezy/relaytv/commit/7f7d722a621345345dc3b00897dd0ece30ec286d))


### Documentation

* close out architecture review and slim agent instructions ([#30](https://github.com/mcgeezy/relaytv/issues/30)) ([fb72af5](https://github.com/mcgeezy/relaytv/commit/fb72af5925e802544dccd2c5e43e95339c652e0a))

## [0.4.0](https://github.com/mcgeezy/relaytv/compare/v0.3.1...v0.4.0) (2026-06-30)


### Features

* modernize settings modal controls ([#20](https://github.com/mcgeezy/relaytv/issues/20)) ([0bc277b](https://github.com/mcgeezy/relaytv/commit/0bc277b2312a8dc88b00b5fb8ec39eb93506be15))


### Bug Fixes

* harden runtime profile and cec defaults ([#17](https://github.com/mcgeezy/relaytv/issues/17)) ([0d86d51](https://github.com/mcgeezy/relaytv/commit/0d86d51680c21086de0aa9a3805e2b23b588af35))
* keep tv cursor persistently hidden ([#19](https://github.com/mcgeezy/relaytv/issues/19)) ([812092a](https://github.com/mcgeezy/relaytv/commit/812092a63302222f7d92d155d2f0d4bca1621e08))

## [0.3.1](https://github.com/mcgeezy/relaytv/compare/v0.3.0...v0.3.1) (2026-06-29)


### Bug Fixes

* address stale codex review findings ([#15](https://github.com/mcgeezy/relaytv/issues/15)) ([4092843](https://github.com/mcgeezy/relaytv/commit/4092843608e748b72a720876979239baa2f7a556))
* keep close from replaying interrupted streams ([#12](https://github.com/mcgeezy/relaytv/issues/12)) ([9bbec4c](https://github.com/mcgeezy/relaytv/commit/9bbec4cdfcf983142f5d829e0bc955ecb13bb1f2))
* persist interrupted close state across reloads ([#14](https://github.com/mcgeezy/relaytv/issues/14)) ([c2a2e79](https://github.com/mcgeezy/relaytv/commit/c2a2e79989a49329ec315b0c1fa0ffaf483542ea))
* prevent closed sessions from priming queued playback ([#16](https://github.com/mcgeezy/relaytv/issues/16)) ([e3eba35](https://github.com/mcgeezy/relaytv/commit/e3eba35bc394c4b386b86ed9625fc32e9831b03d))

## [0.3.0](https://github.com/mcgeezy/relaytv/compare/v0.2.0...v0.3.0) (2026-06-28)


### Features

* start resumed playback at saved position ([#8](https://github.com/mcgeezy/relaytv/issues/8)) ([50a7e2e](https://github.com/mcgeezy/relaytv/commit/50a7e2e45166b475dd21263c0d9a9de064671c72))


### Bug Fixes

* keep idle toasts available without dashboard ([#10](https://github.com/mcgeezy/relaytv/issues/10)) ([985b6cc](https://github.com/mcgeezy/relaytv/commit/985b6ccfa7af32b9819010966923605fe1a72dd4))

## [0.2.0](https://github.com/mcgeezy/relaytv/compare/v0.1.0...v0.2.0) (2026-06-28)


### Features

* add release-aware About version status ([#4](https://github.com/mcgeezy/relaytv/issues/4)) ([85c1d7b](https://github.com/mcgeezy/relaytv/commit/85c1d7beb316ce56576a310079fd1711a508cfc3))


### Bug Fixes

* preserve playback position in UI polling ([#7](https://github.com/mcgeezy/relaytv/issues/7)) ([4f12a0a](https://github.com/mcgeezy/relaytv/commit/4f12a0a643895fa3d24a1423bbad0c175788177d))

## Changelog

Release notes are maintained by Release Please.
