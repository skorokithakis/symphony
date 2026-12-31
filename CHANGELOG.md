# Changelog

## [0.15.0](https://github.com/skorokithakis/symphony/compare/v0.14.0...v0.15.0) (2026-12-31)


### Features

* Add project secrets management to the agent API ([a11bf11](https://github.com/skorokithakis/symphony/commit/a11bf11eff3bdd201578f258e7b9a75df2bc5d08))
* Auto-send voice mode replies after a 5 second countdown ([ac407e5](https://github.com/skorokithakis/symphony/commit/ac407e52cb294e13b09792ebed4b846ee381c3ab))
* Generate a reply's spoken summary on demand through the agent API (SYM-784) ([4583af1](https://github.com/skorokithakis/symphony/commit/4583af16c8a546c4e05da0e56470c0735724b13c))
* Make built-in tickets reference projects by id ([6cd1e1a](https://github.com/skorokithakis/symphony/commit/6cd1e1a74bbe1d78e59676fc1aa72b58f232da71))
* Store and share both agent reply summaries (SYM-654) ([98e3e38](https://github.com/skorokithakis/symphony/commit/98e3e38d14cf094e064db4c8d5ca8cec82e7620f))
* Store built-in project secrets in the workspace database ([1c87098](https://github.com/skorokithakis/symphony/commit/1c87098482251f535afc0828ac03b8049f8b5bde))


### Bug Fixes

* Keep a concurrent stop's park when a turn ends at the same moment ([d0349c9](https://github.com/skorokithakis/symphony/commit/d0349c96aa888ba41fe46a2023dd543b00efe431))
* Keep the input of a stopped turn for the next turn ([b7c2265](https://github.com/skorokithakis/symphony/commit/b7c226514c277ed2ee591df02454d3cc270dca8a))
* Persist a stop's park and trigger cursor before the stop notice ([0e2aaab](https://github.com/skorokithakis/symphony/commit/0e2aaabe15c4d9e0b169fb8da786ba37fe35c0af))
* Stop telling agents that every ticket is on Linear (SYM-702) ([77fa689](https://github.com/skorokithakis/symphony/commit/77fa689e145649a9fd0a7c25867018b45103c6fc))

## [0.14.0](https://github.com/skorokithakis/symphony/compare/v0.13.0...v0.14.0) (2026-12-22)


### Features

* Add MCP tools to attach files to a Draft through one-time upload URLs ([33cc9a9](https://github.com/skorokithakis/symphony/commit/33cc9a9a971edd4d13cbeae694319f294262560f))
* Add per-installation agent instructions from the workspace AGENTS.md ([c9d00dc](https://github.com/skorokithakis/symphony/commit/c9d00dc02deadf06862a75d5b7e263531372078b))
* Ask for confirmation before removing a project ([7492e91](https://github.com/skorokithakis/symphony/commit/7492e91fc6ad33960499f1ccc8bf7654cd71e97c))
* Create web UI tickets from Sentry issue alerts (SYM-595) ([9cb7838](https://github.com/skorokithakis/symphony/commit/9cb78380d3ef491d20181265bcf6b28b951c00e8))
* Light 3D models with a soft studio environment ([4ed6518](https://github.com/skorokithakis/symphony/commit/4ed6518ab610330d858d04fcb64616eb96a3e8da))
* Link to the project's secrets page from the ticket page ([25f43ab](https://github.com/skorokithakis/symphony/commit/25f43ab59d7e39fe4b66ac49109523e87710b715))
* Make No project an option in the editor's Project list (SYM-605) ([c0f3114](https://github.com/skorokithakis/symphony/commit/c0f3114848d6e2586357694e539ebe1689f889c8))
* Migrate workspace state to SQLite (SYM-443) ([bb2f9af](https://github.com/skorokithakis/symphony/commit/bb2f9af7bc4590bebb1030fd3fd5589072094ce1))
* Play uploaded video inline ([72567fc](https://github.com/skorokithakis/symphony/commit/72567fc6e8e0921700810ea10605e186d5aa4774))
* Queue a reply until the running turn succeeds (SYM-627) ([1b9e362](https://github.com/skorokithakis/symphony/commit/1b9e362871bd7dcedad27e128b6d275c95956d46))
* Raise the default turn timeout to 3 hours (SYM-631) ([b8bbbda](https://github.com/skorokithakis/symphony/commit/b8bbbda2f02d49c65027629c2d76751ea93aaefd))
* Render STL files in the 3D model viewer ([bf30950](https://github.com/skorokithakis/symphony/commit/bf30950882399daf7706d402d59a12e134273132))
* Show project names in neutral pills on ticket lists (SYM-570) ([a02e2b9](https://github.com/skorokithakis/symphony/commit/a02e2b9c887973503c098729239216a182904e7b))
* Step through ticket images with the arrow keys in the lightbox ([1e5c251](https://github.com/skorokithakis/symphony/commit/1e5c2517d3a5740c1e6c6cfc6cf86eba4efdcdaf))
* Support No project sessions in the built-in tracker (SYM-602) ([e90e1ee](https://github.com/skorokithakis/symphony/commit/e90e1eee5f29b9368acecad4bf5d79cbaafa3bba))


### Bug Fixes

* Highlight the latest project, not No project, when the picker opens (SYM-605) ([2f6e03d](https://github.com/skorokithakis/symphony/commit/2f6e03d582c62c8cb6d3488019fe727b1e3a4b47))
* Keep the state menu inside the column on narrow screens ([0477d64](https://github.com/skorokithakis/symphony/commit/0477d64e529f5ceda2bfebbc7ab72291f8c42c39)), refs [#31](https://github.com/skorokithakis/symphony/issues/31)
* Learn no default model from a fallback or a cancelled turn ([c751791](https://github.com/skorokithakis/symphony/commit/c751791b7fc5d0c4edd5e76c0d02254f2b8158c8))
* Let No project agents use Git, and push only with confirmation (SYM-607) ([f5a17ec](https://github.com/skorokithakis/symphony/commit/f5a17ec651dfae74710f9472f1bea7baa7238789))
* Post every OpenCode response of a run and report stopped turns to the agent ([4c9d30e](https://github.com/skorokithakis/symphony/commit/4c9d30eca3f80ec226d653bba6d2dd0fec93d619))
* Send the agent's default model when a ticket returns to Default (SYM-467) ([43df65b](https://github.com/skorokithakis/symphony/commit/43df65b1402b9df53be3a3d05c127a44fc47119a))
* Stop OpenCode replies repeating themselves after a background wake ([14fa327](https://github.com/skorokithakis/symphony/commit/14fa3271e1d7ec192db7322ec79f6b2199462ebc))
* Stop password managers offering logins on non-credential fields (SYM-458) ([c0b2019](https://github.com/skorokithakis/symphony/commit/c0b201929f4cb8bfd0ed2d29759574cb6a607fb0))
* Stop replies being dropped because of a reused send token (SYM-613) ([fd0da4a](https://github.com/skorokithakis/symphony/commit/fd0da4ab604dc54b8c59edbff69a244dbab6a7f7))


### Reverts

* Remove per-installation agent instructions ([8ebcde6](https://github.com/skorokithakis/symphony/commit/8ebcde6bf0d160eeddd618392f5bbb51200b9a10))

## [0.13.0](https://github.com/skorokithakis/symphony/compare/v0.12.4...v0.13.0) (2026-12-11)


### Features

* Add a soft ground shadow under models in the 3D viewer ([59bc694](https://github.com/skorokithakis/symphony/commit/59bc694c175252fbbaeaf6b16bdfad7199adfe56))
* Draw a measured grid floor under models in the 3D viewer ([02e2c39](https://github.com/skorokithakis/symphony/commit/02e2c390f356286ef0265371eae7ab17234de45a))
* Make the 3D viewer's grid floor look like a CAD grid ([8eae9ed](https://github.com/skorokithakis/symphony/commit/8eae9ed2cd6424094f8f763708153d98a16843fd))
* Move the model field below the ticket text and drop the project from the editor heading ([d26e863](https://github.com/skorokithakis/symphony/commit/d26e863d7aa1d70077aedb4775f7a3ed6e2c18f5))
* Pass a failed .symphony/setup to the first agent turn instead of blocking the ticket ([f646aec](https://github.com/skorokithakis/symphony/commit/f646aec4038b19f2516e29f59779987d55a888f7))
* Report relative links in agent replies as not attached ([df3b414](https://github.com/skorokithakis/symphony/commit/df3b414020f86535cd718e6006cae5dd9b841725))
* Show .glb files as interactive 3D models in the document viewer ([2f363bd](https://github.com/skorokithakis/symphony/commit/2f363bdbc09c3296050c47ab2fb742b82768b39b))
* Show the project field above the ticket text in the editor on phones ([3a4b116](https://github.com/skorokithakis/symphony/commit/3a4b1167e70110c74f11ddbbb2775354a7667703))


### Bug Fixes

* Allow model-viewer's shadow stylesheet on the model page ([e2fbbff](https://github.com/skorokithakis/symphony/commit/e2fbbffd38617e9ba2f2cf4e2e7e77a8531ca68f))
* Cap the 3D viewer's zoom-out at 150% ([bd58981](https://github.com/skorokithakis/symphony/commit/bd589811c6b5f1e6344094e2f33aab54ac3bd20c))
* Cap the 3D viewer's zoom-out at 200% ([70a0303](https://github.com/skorokithakis/symphony/commit/70a03031da309fb29be33800be56a2909ebef0cb))
* Cap the 3D viewer's zoom-out at 250% ([97f421d](https://github.com/skorokithakis/symphony/commit/97f421defbd2b8fd8a120ada1407e37f7a757a35))
* Keep the hero phone's top row inside the screen's rounded corners ([00aec21](https://github.com/skorokithakis/symphony/commit/00aec21cc52816ded47bf54dc528e553ae9bbfbc))
* Let a vertical drag rotate the 3D model ([61a33b7](https://github.com/skorokithakis/symphony/commit/61a33b74ec58a411e37cd153d3b95fa2716cdae4))
* Lighten the 3D viewer's grid and allow zooming further out ([d89e1b4](https://github.com/skorokithakis/symphony/commit/d89e1b47baf645d7b6c7460518356c4181348da8))
* Make the 3D viewer's ground shadow visible and tidy its header ([b0435ac](https://github.com/skorokithakis/symphony/commit/b0435ac8ec02691320e8fafc54163adc475874d7))
* Show the secret value while typing it on the secrets page ([6a6cade](https://github.com/skorokithakis/symphony/commit/6a6cade5d915c25a187f3bdda98c797c698800fc))


### Documentation

* Show reply notes on the project page and in the README ([ce84630](https://github.com/skorokithakis/symphony/commit/ce84630becc2f5883d8b23629e051b9d79a4344a))

## [0.12.4](https://github.com/skorokithakis/symphony/compare/v0.12.3...v0.12.4) (2026-12-11)


### Features

* Add a Parked state to the web UI tracker ([e23e3de](https://github.com/skorokithakis/symphony/commit/e23e3de248b234732a738eb88183ed00cf20685d))
* Add a Voice mode link to the ticket page ([f4ee9f8](https://github.com/skorokithakis/symphony/commit/f4ee9f86b0743487733218a2e7c4fd2f68474f22))
* Add an MCP endpoint to the agent API ([369ef1b](https://github.com/skorokithakis/symphony/commit/369ef1bad8ddfc540ba6d5c5285493b36c940704))
* Add notes on passages of agent replies ([d7b42bc](https://github.com/skorokithakis/symphony/commit/d7b42bc86173c688c4752b1068d35a325f909294))
* Add unread state, speech clips and dictation keys to the agent API ([2d3a25d](https://github.com/skorokithakis/symphony/commit/2d3a25d131ced3b02449f1ec302d1a750c3de730))
* Open the project picker from the editor's Project field and filter the Projects page ([f1881c1](https://github.com/skorokithakis/symphony/commit/f1881c10669bc8b8da51dbd6dd3d834acdf1ba10))
* Outline agent replies and flatten their sections ([1013511](https://github.com/skorokithakis/symphony/commit/101351112a1fbedd23c9244969b63f887c8ddc57))
* Save a reply note with Ctrl+Enter ([08a6d52](https://github.com/skorokithakis/symphony/commit/08a6d52da6ef53b7fc99762c55b0b759c548661a))
* Use the logo and wordmark as the OpenGraph image ([35e1a0d](https://github.com/skorokithakis/symphony/commit/35e1a0d49225bcee5ae6a33705235e158a09aac0))


### Bug Fixes

* Attach outbox files linked by host path and flag broken local links ([d8a04a2](https://github.com/skorokithakis/symphony/commit/d8a04a28ccdab2603b88d019e547e5bf690796ef))
* Keep the voice mode ticket when a step fails behind a locked screen ([54f96ac](https://github.com/skorokithakis/symphony/commit/54f96aca1fd5874ea62ef8058fd596f6134ff6fc))
* Rank shorter project names first in the picker ([9147cb6](https://github.com/skorokithakis/symphony/commit/9147cb64e5432562ac7300304b81e2e8e330e8ff))


### Documentation

* Match the OG and Twitter titles to the OG image tagline ([7070ae7](https://github.com/skorokithakis/symphony/commit/7070ae7792df16491e0c8dac97283033da4d7c02))
* Match the project page title to the OG image tagline ([af287c4](https://github.com/skorokithakis/symphony/commit/af287c4b1e0d937dd3b60db982f091ea45cec9b3))

## [0.12.3](https://github.com/skorokithakis/symphony/compare/v0.12.2...v0.12.3) (2026-12-06)


### Features

* Add a copy button to settings secrets and make reveal an eye icon ([d337fbc](https://github.com/skorokithakis/symphony/commit/d337fbcae51a44a030bd5d3ef1b99ea8750f8a3e))
* Add a copy button to web UI code blocks ([9af9fc7](https://github.com/skorokithakis/symphony/commit/9af9fc7cddedaa7e8580465dfa0c54a8df636add))
* Add a wrap toggle and full width to the diff and text viewer ([54059fc](https://github.com/skorokithakis/symphony/commit/54059fcbd8bbb933c0940e0c941a556ddec419a3))
* Add a write-only secrets page for each project in the web UI ([3268ca1](https://github.com/skorokithakis/symphony/commit/3268ca15b1e131749be4f4647b809e062a26bbf8))
* Add optional .symphony/stop, run when a ticket's QA ends ([ba4a64c](https://github.com/skorokithakis/symphony/commit/ba4a64c52477c815676560cef1ccfe16cb9937d3))
* Add the g v shortcut for voice mode ([e5ce43e](https://github.com/skorokithakis/symphony/commit/e5ce43e527284acc8be33623f36575c4efc81648))
* Add voice mode for answering replies by voice ([95a9ee9](https://github.com/skorokithakis/symphony/commit/95a9ee9523df8392ffec967c72f1931a6e57e9a3))
* Enlarge the logo and wordmark in the desktop rail ([5c289f7](https://github.com/skorokithakis/symphony/commit/5c289f709bb26eadc17c1436a3d604203b882fe1))
* Keep the phone screen on while a reply is read aloud ([3027e6c](https://github.com/skorokithakis/symphony/commit/3027e6c66530f93c0d6c4d84f51d2c0da4cebda9))
* Keep the phone screen on while dictating ([8287dce](https://github.com/skorokithakis/symphony/commit/8287dce1b498b65a775d85166e1220a2bb2c9dc7))
* Keep the ticket header above the conversation below 1504 px ([7da53af](https://github.com/skorokithakis/symphony/commit/7da53af8d54a9e8261209aa73cd8ce69ebebcf2b))
* Move a ticket to Done or QA from voice mode ([f8af69b](https://github.com/skorokithakis/symphony/commit/f8af69b0ec9585f578ea196134fcf7b108edbd6d))
* Move the voice mode button next to New ticket ([826646b](https://github.com/skorokithakis/symphony/commit/826646bef09575edbd8f23accd0b8b46cdd1f8bc))
* Open the ticket page from the voice mode title ([b99aecc](https://github.com/skorokithakis/symphony/commit/b99aecc113ee7339e90de12006efa4c11fb5dd43))
* Reload open web UI pages after the daemon restarts ([7dd6635](https://github.com/skorokithakis/symphony/commit/7dd6635ab099becb0abd4961064c87517f2a1266))
* Replace the rail's Search link with a search field ([af3cfed](https://github.com/skorokithakis/symphony/commit/af3cfedeb2735cb86b3624043b549352ed0e71fb))
* Select the rail search text when g f focuses it ([5b00ec6](https://github.com/skorokithakis/symphony/commit/5b00ec60a857642957e53129df9c93e53e9abbe1))
* Show a conversation outline beside the ticket thread ([5d4f241](https://github.com/skorokithakis/symphony/commit/5d4f2414751e2f4547c937ff1f27448240d4a1eb))
* Show audio players for audio files in the web UI ([58aca2a](https://github.com/skorokithakis/symphony/commit/58aca2a62566ede84f6e8767c4841a40e17f81b1))
* Show uploaded text documents in a viewer page ([3515b09](https://github.com/skorokithakis/symphony/commit/3515b09e3abd6656653934124c1994583e2a0fb4))
* Speak the project before the ticket title in voice mode ([614bf7f](https://github.com/skorokithakis/symphony/commit/614bf7f7c278a180efa54bfa55631fc8a9cc9f71))
* Stop dictation when the text box is tapped or typed in ([407c496](https://github.com/skorokithakis/symphony/commit/407c496baf272f0f55ef8117b5a8c62e5059c77c))
* Stop preselecting recommended answers in question cards ([f102999](https://github.com/skorokithakis/symphony/commit/f102999e8b97a0e383a0a8ec889a093b49a615ef))
* Stop reply dictation automatically after a pause in speech ([3f753ab](https://github.com/skorokithakis/symphony/commit/3f753abf5c79907ddc5a41c2e361bd82a74ab926))
* Tell agents that audio attachments play inline ([88ae109](https://github.com/skorokithakis/symphony/commit/88ae1094a543fc28b2fb1b725ccd379e48f95758))
* Tell the agent about the .symphony scripts when QA is on ([5d3d5a5](https://github.com/skorokithakis/symphony/commit/5d3d5a524facca86bb99540139ecb67c4d64d9c2))
* Widen the desktop rail and enlarge its wordmark and controls ([9b00184](https://github.com/skorokithakis/symphony/commit/9b001849280df19044bbe04d5603e5ed025078af))


### Bug Fixes

* Keep the Reopen button on the right on phones ([fe51373](https://github.com/skorokithakis/symphony/commit/fe513730960aaf749bf23d852376241ef4445542))
* Make the read-aloud summary speak in the first person ([940c29e](https://github.com/skorokithakis/symphony/commit/940c29e5f663c88e9cc9bc0c33ec3e5325a70c45))
* Measure the dictation pause from changes in the recognised text ([975a9d5](https://github.com/skorokithakis/symphony/commit/975a9d590ccdf6bfa62dbb175c1a744b321dce48))
* Pass USER and LOGNAME to sandboxed processes ([112d41f](https://github.com/skorokithakis/symphony/commit/112d41fb0ac266d317f140442b745df89c196524)), closes [#26](https://github.com/skorokithakis/symphony/issues/26)
* Put the caret back in the field after the Ctrl+K project picker ([ef99029](https://github.com/skorokithakis/symphony/commit/ef9902934aa4c2f18c3615545c9b2eab1725bbe9))
* Read failed tickets' unread replies in voice mode ([1cff627](https://github.com/skorokithakis/symphony/commit/1cff6279b5c2640d71e79acb35f1f5f40cf4fea2))
* Return focus to the description after the Ctrl+K project picker ([cdfb841](https://github.com/skorokithakis/symphony/commit/cdfb841f27e4a7a55e2e1d05ac7bbaa3b42c15b9))
* Say why voice mode is waiting when nothing is unread ([c7e4944](https://github.com/skorokithakis/symphony/commit/c7e4944e7cfb9e62579e9ebd8ef9a1ed499ca7cb))
* Stop short ticket pages scrolling in the installed web app ([9afd460](https://github.com/skorokithakis/symphony/commit/9afd460135d31918ca57d677e906cbb3cb7a0740))
* Write the read-aloud prompt in the second person ([b6eb4c8](https://github.com/skorokithakis/symphony/commit/b6eb4c86b1f296a35521b01ad0d32d79d68c2f4c))
* Write the reply summary in the first person ([710e500](https://github.com/skorokithakis/symphony/commit/710e5006125886e2929be3c11815091b3cf465cc))


### Documentation

* Make commit and push the default when work is done ([d68c5d9](https://github.com/skorokithakis/symphony/commit/d68c5d9f000742fa1282aa2aeb9cc36ba384d9ad))
* Record the ticket header column breakpoint decision ([f7c5a8c](https://github.com/skorokithakis/symphony/commit/f7c5a8cdd8bead67ca5a4903476ab49e1f587c83))

## [0.12.2](https://github.com/skorokithakis/symphony/compare/v0.12.1...v0.12.2) (2026-12-02)


### Features

* Add Claude Code as a coding agent ([faba6d9](https://github.com/skorokithakis/symphony/commit/faba6d92c3e8834e7f80ef473e7003cbaac043d7))
* Add ticket search to the web UI ([145b89b](https://github.com/skorokithakis/symphony/commit/145b89b4b330fb876dc04fba974b5eeaa2e18bbf))
* Link bare http, https and mailto URLs in web UI Markdown ([8aff823](https://github.com/skorokithakis/symphony/commit/8aff823a5027c6a6e910d4d2f66627fc8882c5f2))


### Bug Fixes

* Keep the space before a code span when removing the recommended marker ([f905029](https://github.com/skorokithakis/symphony/commit/f9050295af4abb6a55319a84b300178ad90b404e))
* Render a question with mixed plain and checkbox options as a choose-many card ([d01cb62](https://github.com/skorokithakis/symphony/commit/d01cb62d187df5b80960545905f9580f490ab7ce))
* Skip the ssh_config.d mask when the directory is missing ([9615542](https://github.com/skorokithakis/symphony/commit/96155426ddcfc5262e57438c0fe51e4199093b25)), closes [#24](https://github.com/skorokithakis/symphony/issues/24)
* Use the dark page colour for the installed app's gesture bar ([30ee9f9](https://github.com/skorokithakis/symphony/commit/30ee9f93d6b8294b0b93131c84264576a4dd3d9e))


### Documentation

* Record the ticket search design decisions ([a3f34c7](https://github.com/skorokithakis/symphony/commit/a3f34c7a06d8d3219633d08a7d3a708d06415f08))
* State that the sandbox defends against mistakes, not hostile code ([84a0324](https://github.com/skorokithakis/symphony/commit/84a0324698fb609ef41083a6a22c56efd3dea198))

## [0.12.1](https://github.com/skorokithakis/symphony/compare/v0.12.0...v0.12.1) (2026-11-30)


### Features

* Accept and return project as the ticket field in the agent API ([7c5ae51](https://github.com/skorokithakis/symphony/commit/7c5ae517d13870f904b8c6cb982da6864f53352c))
* Add /api/v1/projects as the preferred path for the managed list ([f57eeef](https://github.com/skorokithakis/symphony/commit/f57eeefe355ad1e9e726b515e662793dd590ed24))
* Add a footer linking to the project site with the running version ([4b0676f](https://github.com/skorokithakis/symphony/commit/4b0676f17ee0d7ed574273cfa797debb61259c76))
* Call a project's URL its repo URL and add repo_url to the agent API ([248e05b](https://github.com/skorokithakis/symphony/commit/248e05b9ad2a450296e54b5e52c76f42c9da46f8))
* Name the agent API ticket field repo_url instead of project ([c8651a2](https://github.com/skorokithakis/symphony/commit/c8651a2a1e224604d7e0956f4c4b0808e2ec7304))
* Rename repositories to projects in the web UI ([341f02c](https://github.com/skorokithakis/symphony/commit/341f02c35567eab624f30dc105e7522681b7aa95))
* Show the selected repository in the editor heading ([68e61b8](https://github.com/skorokithakis/symphony/commit/68e61b859d3cc2700fec0852c5c7f9eb17bb033a))


### Documentation

* Document the alias conflict rule and the files field in API examples ([ad4cfdc](https://github.com/skorokithakis/symphony/commit/ad4cfdca0758e69b2a862a05b5b3e4b23822afc3))
* Mention the Symphony Capture Chrome extension ([aff1afe](https://github.com/skorokithakis/symphony/commit/aff1afe644d8f89a26f0d0e106ac223a8e96e396))
* Quote the renamed editor option in comments ([040c574](https://github.com/skorokithakis/symphony/commit/040c57432f5ad5179172b3b9452e8db46fa30dea))
* Say Symphony was not tested on Windows instead of unsupported ([882795c](https://github.com/skorokithakis/symphony/commit/882795c3b9134d56023329efd123e3e9fc98459c))

## [0.12.0](https://github.com/skorokithakis/symphony/compare/v0.11.0...v0.12.0) (2026-11-30)


### Features

* Add a settings page that edits config.yaml and restarts the daemon ([f2019c0](https://github.com/skorokithakis/symphony/commit/f2019c0f048920aae583ba5f0f8706ac6b306dc5))
* Add file upload, download and delete to the agent API ([848e224](https://github.com/skorokithakis/symphony/commit/848e22452856aa9f651e9cfe5a4cf4b98de0b8aa))
* Ignore the API title when automatic titles are on ([aaede67](https://github.com/skorokithakis/symphony/commit/aaede67e54306b34445033df0729ec6e14fdd6e0))
* Let the agent attach files to web UI replies ([0cc5c4f](https://github.com/skorokithakis/symphony/commit/0cc5c4ff95f1e031a8e7839bdedf92008eb00eb0))
* Show the state menu while an s shortcut sequence is armed ([417b9eb](https://github.com/skorokithakis/symphony/commit/417b9eb55d09ebb431bd52750cef81a40d426e6c))


### Bug Fixes

* Capitalise Symphony in the wordmark and page titles ([cc8b044](https://github.com/skorokithakis/symphony/commit/cc8b04490d0d01565ce18386734582e4ea11ed42))
* Show the settings link in the dock on desktop and as a gear on phones ([dcc90b1](https://github.com/skorokithakis/symphony/commit/dcc90b10bdd633cb7e70bb085e928b3dddd32a68))
* Use one font size for all live update steps ([f43375d](https://github.com/skorokithakis/symphony/commit/f43375d5ebf26d95b17d73b253a32a02af5fc5fe))


### Documentation

* Add a screenshot of inline images in tickets ([bb60589](https://github.com/skorokithakis/symphony/commit/bb60589dfa4f06cfd5e2401dadbc9cfa2425ab89))

## [0.11.0](https://github.com/skorokithakis/symphony/compare/v0.10.0...v0.11.0) (2026-11-29)


### Features

* Add a speak button that reads a summary of an agent reply aloud ([30f9f68](https://github.com/skorokithakis/symphony/commit/30f9f683c62cb35df274b25c9f6f4f4b81b001b6))
* Add optional webui.tts_speed and webui.tts_voice settings ([23b8a8e](https://github.com/skorokithakis/symphony/commit/23b8a8e4b42f7318f9bda56fb5b35810eac66570))
* Add previous and next message controls to the ticket page ([ae721f4](https://github.com/skorokithakis/symphony/commit/ae721f469452f09e6431bf2ada5ce1220933b178))
* Add Prometheus metrics served at /metrics on the web UI ([8aed62d](https://github.com/skorokithakis/symphony/commit/8aed62d65e94a132285b04d5ae564b19a175733f))
* Advance on re-tapping a chosen answer and add a Next button to question tabs ([9812f26](https://github.com/skorokithakis/symphony/commit/9812f26506fc909cc28d7fdd57e3cbf5bae0fd17))
* Keep a chosen Other answer on re-tap and advance to the next question ([7b188e6](https://github.com/skorokithakis/symphony/commit/7b188e6153b2ec280522e48a531402043e456847))
* Move ticket state actions into a Change state menu and Retry into the error message ([13059ce](https://github.com/skorokithakis/symphony/commit/13059ce9ab5fc126fe1dd03c6c6bf98221778df5))
* Play spoken replies while Soniox generates them, and add a Soniox region setting ([dbab832](https://github.com/skorokithakis/symphony/commit/dbab832bcd25038af4a48926bbb32df33a8df53e))
* Raise the limit of parallel turns from five to ten ([1929847](https://github.com/skorokithakis/symphony/commit/1929847a68b3bc772ed78672145ad139bbc33ac3))
* Rename the PyPI package to symphony-agent ([2ac2153](https://github.com/skorokithakis/symphony/commit/2ac2153f48c237315a31d1f0570999e2677b056c))
* Send the first Android Back from a notification-opened ticket to the ticket list ([696899a](https://github.com/skorokithakis/symphony/commit/696899a1987ec80216e8635497fa2a10ec1322e5))
* Separate the composing tools from the ticket controls in the composer ([139c79b](https://github.com/skorokithakis/symphony/commit/139c79bc25ade4d0ab9a5feb356ee52ff55cfa13))
* Show model colours as emoji in the Model select and draw its chevron ([908cc8f](https://github.com/skorokithakis/symphony/commit/908cc8f493e9fcd286ce095e248e5ba9db7ff2a5))
* Show one updating line for each run of tool calls in the live view ([54202a4](https://github.com/skorokithakis/symphony/commit/54202a4b316773c1cb636ecf3d80c619033ef8c6))
* Show Stop in Send's place while the agent works and keep the composer height stable ([21b60d4](https://github.com/skorokithakis/symphony/commit/21b60d407267792a05b78db26f835ed38d669001))
* Show the model as a coloured dot in the agent header and composer ([eda4f15](https://github.com/skorokithakis/symphony/commit/eda4f15d673320e5e407694a7bc6ef0f747330b9))
* Show the newest agent reply's context size in the ticket Details panel ([e0f4c80](https://github.com/skorokithakis/symphony/commit/e0f4c804ecf40786fce571fbe81eb55f9d5b2f01))
* Show the running turn's steps on the web UI ticket page ([f59ef2f](https://github.com/skorokithakis/symphony/commit/f59ef2f315c80f9b208ab1d91e51a94a85a5864a))
* Tell the agent where its repo secrets file is ([1676de7](https://github.com/skorokithakis/symphony/commit/1676de761627311194b395c80595eb208ce9935c))


### Bug Fixes

* Activate a new web push service worker at once instead of waiting for the app to close ([b6dba0b](https://github.com/skorokithakis/symphony/commit/b6dba0b3bd31e588a212375bcc4fd33b62819b89))
* Correct the license metadata to AGPL-3.0-only ([b424803](https://github.com/skorokithakis/symphony/commit/b424803d983af3bd5a5535f1164d14aa5d228e88))
* Count stash entries and detached HEAD commits as unsaved work ([7f77607](https://github.com/skorokithakis/symphony/commit/7f7760710ef27f42263b8f84bf79aca46a650132))
* Draw the copy and speak icons at composer size and put icons one icon width apart ([4db6094](https://github.com/skorokithakis/symphony/commit/4db6094a8646b1c36598e497c6b8b05e5532a166))
* Edit and send the whole question-card option, not only its bold label ([1a13740](https://github.com/skorokithakis/symphony/commit/1a1374076fbba5a2df9c442bdff37b6384572a4b))
* Even out the gaps around the composer's tool separator ([51bbcdc](https://github.com/skorokithakis/symphony/commit/51bbcdc261399936c078b36ae69600df31ad974d))
* Hide the recommended pill on an option being edited or already edited ([a5b822e](https://github.com/skorokithakis/symphony/commit/a5b822ec7991525545ccf6a424d0d6e0cc47de5f))
* Let Enter finish typing in question-card text fields ([c4b6ef0](https://github.com/skorokithakis/symphony/commit/c4b6ef0bb59855cf2aa8bca3d036b5cd0896f297))
* Put the copy and speak icons on agent replies closer together ([d5b13ee](https://github.com/skorokithakis/symphony/commit/d5b13ee9d9f299f2f31820656ff90bebdf08a464))
* Remove the composer answer count and the reserved second action line on phones ([6dc772f](https://github.com/skorokithakis/symphony/commit/6dc772f34b43664b02a211996398d9e72faa9222))
* Shorten the token count in the agent reply header ([028bfec](https://github.com/skorokithakis/symphony/commit/028bfec3755c496f3650557e3c04179c4e61c80f))
* Show the speak button's busy state with reduced motion and a warning icon on failure ([87cdfcb](https://github.com/skorokithakis/symphony/commit/87cdfcb8637c3a0ea85bb0e47c723a5eef200f86))
* Space the composer tools 32 px apart ([ad6c34a](https://github.com/skorokithakis/symphony/commit/ad6c34a1f59a544fbc5f19e0522427c588c78eb2))
* Stop hidden labels from adding a second scroll bar on the desktop ticket page ([814a13c](https://github.com/skorokithakis/symphony/commit/814a13c5213188d0f5d83527c9c57e9870074c3c))
* Stop OpenCode turns that only wait on background shell jobs ([433bb14](https://github.com/skorokithakis/symphony/commit/433bb14ba8a319149bfb683cc852d836c3c777b0))
* Stop running git on the host inside ticket checkouts ([78f24e3](https://github.com/skorokithakis/symphony/commit/78f24e331d5c2c9f53b98ebc98efdfd1d170b67b))
* Wrap text in Markdown table cells at every width ([1ad3a79](https://github.com/skorokithakis/symphony/commit/1ad3a79ac3df6e6973348e5d292662bfb707afcc))


### Documentation

* Add the project page at symphony.stavros.io ([6d9b058](https://github.com/skorokithakis/symphony/commit/6d9b058b503e0574834a82e719efa45064d73d69))
* Record question-card Enter key decisions ([9627bdc](https://github.com/skorokithakis/symphony/commit/9627bdc37d8bc2874458cd2e4d80bcd062c1bd96))
* Record the symphony-agent rename in gnosis ([04bdad2](https://github.com/skorokithakis/symphony/commit/04bdad2418b9472f217c057668f94fa23c9fb273))
* Say that only the sandbox needs Linux and that Symphony runs on a Mac without it ([a097277](https://github.com/skorokithakis/symphony/commit/a097277af936e8077af7c90859d310299e344d94))
* Stop the project page from saying that Symphony needs Linux ([ba5c825](https://github.com/skorokithakis/symphony/commit/ba5c8259cb49ba44d0ef778d00dbbe7d328f04b5))
* Use the Oxford comma on the project page and drop the turn limit from it ([4faeb3d](https://github.com/skorokithakis/symphony/commit/4faeb3d0a115d846f2e7e6b04d3c12e40ca438bb))

## [0.10.0](https://github.com/skorokithakis/symphony/compare/v0.9.0...v0.10.0) (2026-11-27)


### ⚠ BREAKING CHANGES

* Remove webui.username from config.yaml.

### Features

* Add CORS to the /api/v1 agent API ([1493955](https://github.com/skorokithakis/symphony/commit/14939554e04ed66d5401f8787f660704d6947a27))
* Allow OPTIONS and a one-day preflight cache on /api/v1, and document the Caddy setup ([5354180](https://github.com/skorokithakis/symphony/commit/53541803c43bb10801c5a0329dcbf882c920939f))
* Answer question cards on the ticket page and send the answers with the reply ([ddca681](https://github.com/skorokithakis/symphony/commit/ddca6812f70cc6c655125a9dd46c9874285b054a))
* Ask the agent to write questions as callouts on the web UI backend ([f06ba9c](https://github.com/skorokithakis/symphony/commit/f06ba9c9328a6a27187f7f0ca7f2a5ede0b898c1))
* Check only the password in web UI Basic auth ([01e2a40](https://github.com/skorokithakis/symphony/commit/01e2a40a8567a52c93abbfbe5e0fb2af43f1d68a))
* Drop the separator before a question option's detail in /api/v1 ([fc46ab5](https://github.com/skorokithakis/symphony/commit/fc46ab5be8ca1c30ddfe5d9f9e1855d7c9a45034))
* Expose question cards in the /api/v1 agent API ([b7e78db](https://github.com/skorokithakis/symphony/commit/b7e78db5bcfd7ef939fb2220eef5604c9475d9a2))
* Label the open all and close all section buttons [+] and [-] ([8a528e6](https://github.com/skorokithakis/symphony/commit/8a528e625df76c4dddaa75a7f5156d1dce18ee13))
* List an agent reply's questions at its top when its cards form several groups ([c958cf1](https://github.com/skorokithakis/symphony/commit/c958cf1138cb41dc8fc876fce9651d680ca22586))
* Open a question panel on its first question while the recommended answers are untouched ([ca98595](https://github.com/skorokithakis/symphony/commit/ca985955d67a5a0677ec91bc5ebc2b87fe4bc358))
* Preview each agent reply section's first paragraph and count its questions ([22c2156](https://github.com/skorokithakis/symphony/commit/22c2156693048a3c56ff298b3660478e297af5bc))
* Reveal a compact ticket header on scroll up on the phone ([3a72bf6](https://github.com/skorokithakis/symphony/commit/3a72bf69e0bbdbd162e73995404e9dbf1989d024))
* Run without bwrap for a web UI trial started from a terminal ([a52bf22](https://github.com/skorokithakis/symphony/commit/a52bf221ce0124cc373a2ba0ad09f167f51124bd))
* Scroll to the bottom after Send or Retry ([6cd28bf](https://github.com/skorokithakis/symphony/commit/6cd28bf14aa7f43912db57d019d669d2f6e6872e))
* Serve the /api/v1 guide without a bearer token ([850f5c9](https://github.com/skorokithakis/symphony/commit/850f5c9bd212da31b9b92d4502b280c9db7b882c))
* Show adjacent question cards as tabs and answer them with number keys ([c024519](https://github.com/skorokithakis/symphony/commit/c02451972cdb0f67690407ae8bbc395631b028b3))
* Show an agent reply's question list at the end of the reply ([2b9f4b4](https://github.com/skorokithakis/symphony/commit/2b9f4b4b6f5cad5a930062cda5482613b7ed2b10))
* Show question callouts in agent replies as cards ([3ac915e](https://github.com/skorokithakis/symphony/commit/3ac915ef5821c6114fe74f40067e23eaad7a6a25))
* Show the agent's recommended option on question cards and select it by default ([73c35bb](https://github.com/skorokithakis/symphony/commit/73c35bbc5c7009d9ae7ed2bf2695b7435a812de7))
* Show the new repository form at the top of the repos page ([77a56a3](https://github.com/skorokithakis/symphony/commit/77a56a3aca4cc234fff9238303447a52059a813c))
* Show the ticket title in the compact header and move the ID to Details ([628c1ad](https://github.com/skorokithakis/symphony/commit/628c1ad0123749948c1c0c925791fd7f27badfa6))
* Show the waiting ticket count beside the Tickets link ([4b2cdee](https://github.com/skorokithakis/symphony/commit/4b2cdeef30162c350dfe620c22b5242a929625e2))
* Start the web UI with no setup on the first run ([c74b53e](https://github.com/skorokithakis/symphony/commit/c74b53e649f2f3322177cb71d8a6c220ff6ee5e4))


### Bug Fixes

* Do not reload web UI templates from disk while running ([321f658](https://github.com/skorokithakis/symphony/commit/321f65817c3a81b5b78ed18348b8df0f076aaecf))
* Draw the web UI behind the Android gesture bar ([e22c3e5](https://github.com/skorokithakis/symphony/commit/e22c3e575840ae88390087bcdafb1fd7481a77fa))
* Drop the duplicate working time from list rows and narrow the repo column ([828326a](https://github.com/skorokithakis/symphony/commit/828326a3b1ea752cf1442d015a2bf74a83f4ba4b))
* Give Markdown quotes a bar and muted text in the web UI ([55ad622](https://github.com/skorokithakis/symphony/commit/55ad6223ad5a86eb5248e7d828735e643a9e0e8e))
* Keep the reply composer above the keyboard on Android ([d4b5e4f](https://github.com/skorokithakis/symphony/commit/d4b5e4fa33d84042a95ac8b0c8db177e2c63de39))
* Remove the underline from the [+] and [-] section buttons ([60abae5](https://github.com/skorokithakis/symphony/commit/60abae5f691cfaa5debf4a0b8b1e94f8756f707f))


### Documentation

* Record the question list placement decision ([d874929](https://github.com/skorokithakis/symphony/commit/d8749299202cd9e2cd0ba6bf24754d9935252dd4))
* Record the reading-aid decisions ([64c73bd](https://github.com/skorokithakis/symphony/commit/64c73bd0e23fa83b852ae9b7659867a675fedb33))
* Record why /api/v1 allows any origin ([534afff](https://github.com/skorokithakis/symphony/commit/534afff070ab056e820510d0ed9e5aaf7c3a45dc))
* Rewrite the README around the web UI and move the reference to docs/ ([dc9473d](https://github.com/skorokithakis/symphony/commit/dc9473d51ecdacb69a92242cc0bdb5ad199f4e49))

## [0.9.0](https://github.com/skorokithakis/symphony/compare/v0.8.0...v0.9.0) (2026-11-25)


### ⚠ BREAKING CHANGES

* The webui.ntfy config block is no longer accepted and fails validation. Remove it from config.yaml.

### Features

* Add a bearer-authenticated agent API at /api/v1 ([3dbab99](https://github.com/skorokithakis/symphony/commit/3dbab99aecd5ea76e84dda8dfd6a815485804544))
* Add a built-in tracker with a web UI ([0a3b80b](https://github.com/skorokithakis/symphony/commit/0a3b80bd56c9d9c122888c4aa3ef882716e07da6))
* Add a copy Markdown button to ticket page messages ([6ff13b7](https://github.com/skorokithakis/symphony/commit/6ff13b738a41b38d6bfeeb5999450a509f4b2898))
* Add a Needs Input dot and keyboard shortcuts to the web UI ([d5b7a97](https://github.com/skorokithakis/symphony/commit/d5b7a971d35234214bb5cfc5a13a0899a8016eb6))
* Add a rule after each ticket group heading in the web UI ([dfd7ba3](https://github.com/skorokithakis/symphony/commit/dfd7ba3102f3884523c69863bf7916f89df86cf1))
* Add a shortcuts help dialog and a Ctrl+K repository picker to the web UI ([a710b1a](https://github.com/skorokithakis/symphony/commit/a710b1a110786460e3277b4819c11806577ac77b))
* Add a Symphony icon to ntfy notifications and the web UI ([c9dba4e](https://github.com/skorokithakis/symphony/commit/c9dba4e7e2240871201dd2cc6cb43634fd0dbc0f))
* Add configurable Anthropic base URL for automatic titles ([0e69a0b](https://github.com/skorokithakis/symphony/commit/0e69a0bfcc0980e152417f475b8b0eb3b0cc1b52))
* Add model and repository dropdowns to the web UI editor ([c4c6b4f](https://github.com/skorokithakis/symphony/commit/c4c6b4f3906b31c2430e3376d9a6a0edecc424b5))
* Add navigation and next Needs Input shortcuts to the web UI ([897f76b](https://github.com/skorokithakis/symphony/commit/897f76bd87e137fff497c7a7040830d6d653d109))
* Add Soniox microphone dictation to the web UI ([e2e2fea](https://github.com/skorokithakis/symphony/commit/e2e2fea73b002336d2c3e316b4cb85e9dbe59a34))
* Add Web Push notifications to the web UI ([ac03750](https://github.com/skorokithakis/symphony/commit/ac03750ebb3811967b1d2f8819bbe7fd2ff52fd9))
* Adopt the new web UI stylesheet ([7e64851](https://github.com/skorokithakis/symphony/commit/7e648517a39546d7d4abc1e8c16fa35666a68e3b))
* Cache-bust web UI static files ([e4d6dca](https://github.com/skorokithakis/symphony/commit/e4d6dca98e4baa53c1a64fd1f28839b46078b382))
* Change the icon and re-tint the web UI to match it ([9cd7ca2](https://github.com/skorokithakis/symphony/commit/9cd7ca2e2aea21d44ee0e05c2cfc03c1a85dec37))
* Focus the ticket text input on the new ticket page ([49cea6e](https://github.com/skorokithakis/symphony/commit/49cea6e1ac1ab029c719c8bc945907e6b07bf716))
* Improve web UI Markdown images and list editing ([e78d521](https://github.com/skorokithakis/symphony/commit/e78d5212e5a2a8f25b48843aba700e6c51ed8276))
* Make the web UI installable as a PWA ([b0ad1ec](https://github.com/skorokithakis/symphony/commit/b0ad1ecdc02fb4bfadd01564c6bc81ec15933df0))
* Replace the c new-ticket shortcut with g n on every page ([5cdc8a6](https://github.com/skorokithakis/symphony/commit/5cdc8a6150b16719ec5592cf5993267698f69908))
* Send ntfy notifications when a web UI ticket needs input ([1c95368](https://github.com/skorokithakis/symphony/commit/1c953689ad57e0659f186868c85c87ab0d45678e))
* Show last agent output, add Retry and a per-turn model choice, and summarise replies in the web UI ([79c31f4](https://github.com/skorokithakis/symphony/commit/79c31f4bfec276480efa1e32ca1a2693a97d303f))
* Show reply summaries in full on the home page ([3be8d92](https://github.com/skorokithakis/symphony/commit/3be8d9246aac6cf44eee5b0e57e85e05fa8954cb))
* Show whole reply summaries up to 500 characters ([7571488](https://github.com/skorokithakis/symphony/commit/7571488bc501113f5a7936865e6d8dc7c24f5efc))
* Skip the Needs Input push while the ticket page is being watched ([78545ff](https://github.com/skorokithakis/symphony/commit/78545ffbbd69de1c5e95c4cc8d37c2107fcf9285))
* Sort the editor's repository list by name and add a Recent group ([8bec91d](https://github.com/skorokithakis/symphony/commit/8bec91ddd108210c83d33903941e91791f9dedc0))
* Start dictation immediately and allow sending while recording ([ea38f03](https://github.com/skorokithakis/symphony/commit/ea38f03f8fb9522174d0667905db2e9cef93c11b))
* Type into the reply box on unrecognised keys in the ticket page ([4291158](https://github.com/skorokithakis/symphony/commit/42911582b1a437b6f652396310ac4a167c17a154))
* Use letter state shortcuts and show key badges while a prefix is armed ([f2a4785](https://github.com/skorokithakis/symphony/commit/f2a4785b976d400386f8f162d78ffc7a4bc2321a))


### Bug Fixes

* Always right-align the ticket composer buttons ([1829aea](https://github.com/skorokithakis/symphony/commit/1829aeaf2a4186dc85a9213bfbc0b4c9c90b2857))
* Delete ticket dirs that contain read-only directory trees ([8d82ad5](https://github.com/skorokithakis/symphony/commit/8d82ad548f5857226181502437a30eeba0b1ec20))
* Disable thinking in Anthropic calls so reply summaries get text ([3c5705c](https://github.com/skorokithakis/symphony/commit/3c5705c4da38baa5776886bd45d69d06d2f212b9))
* Don't create a Draft from the editor until it has text ([7696f09](https://github.com/skorokithakis/symphony/commit/7696f099512ddc1d17069942aee0c6078213c214))
* Keep the editor out of history after Start or Discard ([edf506f](https://github.com/skorokithakis/symphony/commit/edf506f7cee4274c07e7f4b3e2822dfd07843259))
* Keep the editor's Start enabled during dictation ([c46fcd3](https://github.com/skorokithakis/symphony/commit/c46fcd3f44357b9dd27be5c262a1c0cd15087d03))
* Keep the push bell on the wordmark row in the desktop rail ([f088193](https://github.com/skorokithakis/symphony/commit/f088193799304ebe860cf74cec8c66f5e32e48c0))
* Keep ticket actions blocked during dictation across refreshes ([3fce850](https://github.com/skorokithakis/symphony/commit/3fce850cafaddc85953a939c8680609ad81a779e))
* Make OpenCode's lock directory writable inside the sandbox ([756b515](https://github.com/skorokithakis/symphony/commit/756b515840e138aa941e1ab6b5bfc2bf504cbef9))
* Remove the double focus outline on the reply box ([fc20adb](https://github.com/skorokithakis/symphony/commit/fc20adba2c863319a14800629df38d0a0fe0949b))
* Serve the ntfy icon from GitHub instead of an unauthenticated route ([ea22a5c](https://github.com/skorokithakis/symphony/commit/ea22a5c166edd5c60d5e8547668019ddd0b5f392))
* Show saved repository names in the web UI ticket list and ticket page ([acb9952](https://github.com/skorokithakis/symphony/commit/acb9952cef563aff722197a7b9aa123457f3d5f9))
* Sort the repository list by name everywhere ([ae210d8](https://github.com/skorokithakis/symphony/commit/ae210d8e95cc9dc93edc3785ff1cadf2f5487401))
* Stop cutting reply summaries mid-sentence ([5aa8f86](https://github.com/skorokithakis/symphony/commit/5aa8f8666911f3abf85de9345e1879f71a92f5b0))


### Documentation

* Describe the agent API's capabilities and limits in the README ([b2ce17c](https://github.com/skorokithakis/symphony/commit/b2ce17cc86cbbe60139afa440f5f42939b032f80))
* List the editor Ctrl+Enter shortcut in the web UI help dialog ([38d182c](https://github.com/skorokithakis/symphony/commit/38d182cac3b871e2204bdd776d35fcaf6332cff6))


### Code Refactoring

* Remove ntfy notifications ([2ffdcc0](https://github.com/skorokithakis/symphony/commit/2ffdcc0013fa5a2060a383b9c2e27c8692205cde))

## [0.8.0](https://github.com/skorokithakis/symphony/compare/v0.7.0...v0.8.0) (2026-10-16)


### ⚠ BREAKING CHANGES

* OpenCode V1 is no longer supported.

### Features

* Add a project-wide default model ([bc8772a](https://github.com/skorokithakis/symphony/commit/bc8772a16e54b4dcb87bd4a7125301fff07cbf83))
* Add OMP as a selectable coding agent alongside OpenCode ([b5a1a6d](https://github.com/skorokithakis/symphony/commit/b5a1a6d25effb6afb0030d0893964bfc74d0d300))
* Add per-repo secrets files for sandbox launches ([795ae3c](https://github.com/skorokithakis/symphony/commit/795ae3c04171f9389dce56c97e89d278f1181394))
* Add pi as a selectable coding agent ([36a3d8f](https://github.com/skorokithakis/symphony/commit/36a3d8fa4dfa5fd67af5341040f02e10f1df3d6f))
* Add sandbox.dir_map for per-ticket and shared bind mounts ([7424d9a](https://github.com/skorokithakis/symphony/commit/7424d9a217d9baf489b6a43f0b1fa63cbce324b3))
* Download non-image file attachments into the sandbox ([f8b9d0d](https://github.com/skorokithakis/symphony/commit/f8b9d0d3f5a3d47b0ecd505d3c9a9b771ebce449))
* Log auto-restart state and deferred restarts ([f9b3241](https://github.com/skorokithakis/symphony/commit/f9b32414c0351918cfc5f4d384acf06d75559aed))
* Make the Linear trigger label optional ([3eb911c](https://github.com/skorokithakis/symphony/commit/3eb911c6a0c6f3dd5aea7c8ae248e4ae851c5783))
* Prepare workspace and run setup when a new ticket starts in QA ([873ed23](https://github.com/skorokithakis/symphony/commit/873ed237bb65529bf0499f96411aa23f1188c6d5))
* Restart the daemon automatically when its git checkout changes ([251cbd3](https://github.com/skorokithakis/symphony/commit/251cbd387dc352db8f6dd5e4ffa0bdb9d6a9801f))
* Stop the running agent turn and say so when a ticket leaves In Progress ([3ab3701](https://github.com/skorokithakis/symphony/commit/3ab37012920d851db5c62308a041e56442ddb5ec))


### Bug Fixes

* Detect pi-family mid-turn failures despite a zero exit code ([1f0f1ba](https://github.com/skorokithakis/symphony/commit/1f0f1ba42d88c8176828d35d181a1822674f962b))
* Keep a QA-interrupted ticket reachable by comment ([2ea5f07](https://github.com/skorokithakis/symphony/commit/2ea5f07798976207821a0050381f5fb91c702b93))
* Keep tickets in QA after a QA move stops a running turn ([c03950b](https://github.com/skorokithakis/symphony/commit/c03950b90b252bc245476ef3a313607a0c8ddefc))
* Log tracker transitions and move resumed tickets to In Progress first ([2bf4b92](https://github.com/skorokithakis/symphony/commit/2bf4b922d76a1d2baab95c275b1fba21d23c2b21))
* Move new tickets to In Progress before cloning the workspace ([200cf90](https://github.com/skorokithakis/symphony/commit/200cf909d66c2a7d5e2c0ea6fa54c0cb7dc2ca51))
* Post a single Restored comment when resuming a session from Done ([49f20fb](https://github.com/skorokithakis/symphony/commit/49f20fb29cc8918b73db54b126b0757ef7e7c6f6))
* Retry transient errors when posting the final reply ([bba4e90](https://github.com/skorokithakis/symphony/commit/bba4e904b2d9652cf7166c5cec370cd6dce35414))
* Retry transient tracker errors on pipeline state transitions ([34ae6d9](https://github.com/skorokithakis/symphony/commit/34ae6d975c760fab04a75c728b78b4cb20a695fb))
* Stop the running agent turn when a ticket is moved out of In Progress ([bc8456b](https://github.com/skorokithakis/symphony/commit/bc8456b73ac431ff796536c56350e4fb53f0459a))
* Stop the sandboxed agent reading daemon credentials ([#16](https://github.com/skorokithakis/symphony/issues/16)) ([34cf7a4](https://github.com/skorokithakis/symphony/commit/34cf7a4f0d58f8d5f3450b5f34f50a5ef535f2d8))
* Support OpenCode V2 CLI ([d155e66](https://github.com/skorokithakis/symphony/commit/d155e66f30d3177abcde90f61814bf68e1f91c4c))
* Tell the user when a mid-turn comment is ignored ([e4da13a](https://github.com/skorokithakis/symphony/commit/e4da13a3cd49751f0f02402a46eeea9ff9a617a6))


### Documentation

* Document trigger_label: null in the example config ([7a67339](https://github.com/skorokithakis/symphony/commit/7a67339091b4ccb87bef6d3741205756b09756f6))
* Explain how the secrets file path is derived from the repo URL ([23c7ca6](https://github.com/skorokithakis/symphony/commit/23c7ca651bf317227724964473a2713571dbc6ae))
* Record QA stop comment-anchor decision ([b16c2a4](https://github.com/skorokithakis/symphony/commit/b16c2a4dba1653f540ca8d569bb0150041a18b47))
* Record tracker transition retry decision ([54bfc02](https://github.com/skorokithakis/symphony/commit/54bfc02d9ed3f790baf7d90f2b04270e2f6c60e1))

## [0.7.0](https://github.com/skorokithakis/symphony/compare/v0.6.0...v0.7.0) (2026-08-22)


### Features

* Add per-issue model override via Model labels ([c7ad2e3](https://github.com/skorokithakis/symphony/commit/c7ad2e3cd4ce981989dfd7753fb6ca8a4a2e2546))
* Reject malformed model ids at config load ([e92838d](https://github.com/skorokithakis/symphony/commit/e92838d89fe9a8ce0615cbb0a3c67ebb52f81943))
* Trim tracker comments to the agent's closing reply ([b33d183](https://github.com/skorokithakis/symphony/commit/b33d18328700a37b406183e0b23f35d7928aa3ed))


### Bug Fixes

* Move failed tickets to Needs Input ([2682e1d](https://github.com/skorokithakis/symphony/commit/2682e1d7a329a2d4144310571f97b977ad2c2c8e))
* Report the tail of OpenCode stderr on failure ([0492f8d](https://github.com/skorokithakis/symphony/commit/0492f8d1c6b429baf283adb9ec1917b68f59a9fb))
* Skip the misleading rehydrate message when a comment is pending ([bc0d4ce](https://github.com/skorokithakis/symphony/commit/bc0d4ce34a9d60eabf07826f61141c2baf2c14b0))


### Documentation

* Clarify systemd configuration for sandbox PATH and SSH agent ([7e0f474](https://github.com/skorokithakis/symphony/commit/7e0f4745c4538855cf94707d348dad6228067718))

## [0.6.0](https://github.com/skorokithakis/symphony/compare/v0.5.0...v0.6.0) (2026-08-12)


### ⚠ BREAKING CHANGES

* The per-ticket on-disk layout changed from <root>/<id> plus <root>/.attachments/<id> to <root>/<id>/{repo,attachments,tmp}. Existing workspaces are not migrated — drain or wipe workspace_root before upgrading.

### Features

* Bind per-ticket tmp dir at /tmp inside the bwrap sandbox ([eb462c8](https://github.com/skorokithakis/symphony/commit/eb462c8597e31d6e991225e97fa6d79465ba881e))
* Restructure per-ticket layout to &lt;root&gt;/&lt;id&gt;/{repo,attachments,tmp} ([e1de8ba](https://github.com/skorokithakis/symphony/commit/e1de8ba537d6e4edc090b494098378bfc5029e84))
* Stop OpenCode turns hanging forever, and add an idle watchdog ([97df7c3](https://github.com/skorokithakis/symphony/commit/97df7c3039854db117a070b774c2a834b3800814))


### Bug Fixes

* Re-run the interrupted turn after a daemon restart ([6471b43](https://github.com/skorokithakis/symphony/commit/6471b438ea855acff820881bc5b616ac3cb6f592))


### Documentation

* Update docs for the per-ticket directory layout and sandbox /tmp ([c5b1af4](https://github.com/skorokithakis/symphony/commit/c5b1af49e263fc7f15077db47c61d1ed68247fdc))

## [0.5.0](https://github.com/skorokithakis/symphony/compare/v0.4.0...v0.5.0) (2026-08-08)


### Features

* Pass ticket images to OpenCode as file attachments ([a58f700](https://github.com/skorokithakis/symphony/commit/a58f7009454e9606af75be6d46e89609479dfc1e))
* Post partial output and salvage session id on turn timeout ([4d043ab](https://github.com/skorokithakis/symphony/commit/4d043ab4fdc6abe6a1462c1dc3f52b84139d79ef))
* Refuse to delete a workspace that has uncommitted work ([2e05798](https://github.com/skorokithakis/symphony/commit/2e05798b4ea1226799b4b01fdbefea82ec2f314e))


### Bug Fixes

* Break QA serve retry loop when serve fails to start ([e455005](https://github.com/skorokithakis/symphony/commit/e455005d48ffc9cd72df64fab4645e46594071bc))
* Preserve OpenCode session across workspace cleanup and re-trigger ([3b45d2d](https://github.com/skorokithakis/symphony/commit/3b45d2d4236633c94eac67afbdb379af45fabdee))
* Quiet transient errors in poll-loop issue fetch ([392f979](https://github.com/skorokithakis/symphony/commit/392f97992601652a241168b0f3fdf6f1f65e8d69))
* Run the full initial prompt when a ticket has no session ([9ec2b58](https://github.com/skorokithakis/symphony/commit/9ec2b589f27ec801d48b0754de3ffa472ef413bb))

## [0.4.0](https://github.com/skorokithakis/symphony/compare/v0.3.0...v0.4.0) (2026-05-24)


### ⚠ BREAKING CHANGES

* The 'bot_user_email' field in the Linear config section has been removed. Configs that still set it will fail to load.

### Features

* Add clone_protocol option to GitHub backend for HTTPS cloning ([54b9612](https://github.com/skorokithakis/symphony/commit/54b961257d91f344bdc4fc45a341c631e4244fa1))
* add optional webhook receiver to wake the poll loop on Linear updates ([571f5e8](https://github.com/skorokithakis/symphony/commit/571f5e8e8de1c26600577cc4e05c07b492d628cb))
* Append context-tokens footer to tracker comments ([cdf6c34](https://github.com/skorokithakis/symphony/commit/cdf6c347023ed414535461d277be9eed34292893))
* Identify daemon comments by sentinel instead of bot user identity ([e5fc532](https://github.com/skorokithakis/symphony/commit/e5fc53248baa20aa7913f4d7d5e608d9ac051958))


### Bug Fixes

* Auto-recover workspace on git fetch failure when clean ([d9394f0](https://github.com/skorokithakis/symphony/commit/d9394f08a6fad7b5f061f7a635ac8af89a676c16))
* Baseline last_seen_comment_id when error comment post fails ([2983210](https://github.com/skorokithakis/symphony/commit/298321057c8d088ff782c82af06b4bfaf9b61c5d))
* Tolerate per-item GraphQL errors when listing GitHub project items ([336161a](https://github.com/skorokithakis/symphony/commit/336161a4278cc7da28894dd7ea60b90a2305185d))


### Documentation

* Document clone_protocol option in config.yaml.example ([f7deceb](https://github.com/skorokithakis/symphony/commit/f7deceb1570821920956c8d99582de4eb076d8c4))
* Note pre-commit tooling in AGENTS.md ([d05a97e](https://github.com/skorokithakis/symphony/commit/d05a97e2f0f5d8443d95dfd73456317fb05fb03d))
* Require capitalized description in commit messages ([4d0053f](https://github.com/skorokithakis/symphony/commit/4d0053faed8adfecc131abe7ecf250fa890e8f6a))

## [0.3.0](https://github.com/skorokithakis/symphony/compare/v0.2.0...v0.3.0) (2026-05-15)


### Features

* Add experimental support for GitHub Projects v2 as an issue tracker ([112076c](https://github.com/skorokithakis/symphony/commit/112076c7eff100edc4214e29c69248dd632a0fc0))
* Sandbox: enable SSH functionality with opt-in configuration ([f3bb111](https://github.com/skorokithakis/symphony/commit/f3bb1111d220c43dd1389abbe6172778f87a760f))

## [0.2.0](https://github.com/skorokithakis/symphony/compare/v0.1.0...v0.2.0) (2026-05-14)


### ⚠ BREAKING CHANGES

* The default trigger label has been renamed from "agent" to "Agent" to match Linear canonical capitalization. Existing deployments that use the lowercase "agent" label must either rename their Linear label to "Agent" or set `trigger_label: agent` in their config.yaml to preserve current behaviour.

### Features

* Add screenshot to README ([ac7b65f](https://github.com/skorokithakis/symphony/commit/ac7b65ff918add6104acfc251c0c76f0aa95072d))
* auto-provision Linear trigger label on daemon startup ([9a087e0](https://github.com/skorokithakis/symphony/commit/9a087e01b7006dbe567af904a377cb0df0007da4))
* rename default trigger label from "agent" to "Agent" ([33dec8d](https://github.com/skorokithakis/symphony/commit/33dec8d69deb9e51344e9d44bea89ae534c62dd6))


### Documentation

* Add new screenshot to README ([2cb4c91](https://github.com/skorokithakis/symphony/commit/2cb4c915bf02df979ad66bbaeed2aab6dc9ce9f0))

## 0.1.0 (2026-05-13)


### ⚠ BREAKING CHANGES

* the 'symphony' command no longer exists. Update any scripts, aliases, or service units to use 'symphony-linear' instead.

### Features

* Add symphony setup script for environment bootstrapping ([acf12f6](https://github.com/skorokithakis/symphony/commit/acf12f69ff5cf003975cb81020ad5f923e4e182f))
* rename CLI entry point from 'symphony' to 'symphony-linear' ([5606bd9](https://github.com/skorokithakis/symphony/commit/5606bd981489e94717f0d722f5e4e43ef0879ee3))


### Bug Fixes

* correct release-please bootstrap config ([c98511f](https://github.com/skorokithakis/symphony/commit/c98511f1f861ddbd61712fa6607a6ac86cb2ada1))
* resolve pre-commit failures ([04ef96d](https://github.com/skorokithakis/symphony/commit/04ef96d5d3fa851a6ae4864dbb2b5636dab8057f))


### Documentation

* rewrite README for v1.0 release ([9feefaa](https://github.com/skorokithakis/symphony/commit/9feefaa1ecf6bc7817c9cf7e893cc5dd02a76a61))
