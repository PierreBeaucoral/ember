# vendor/

Third-party files served from `/vendor/` (see `server.py`), kept here so Ember
works offline and its page CSP can stay `script-src 'self'`. Each row was
checked byte for byte against the source on 2026-11-26 ("matches"); the one
"differs" is `katex.min.css`, whose `@font-face` rules point at
`/vendor/*.woff2` only (upstream also lists woff and ttf under `fonts/`).

- **pdf.js 6.5.438** (Apache-2.0, `pdfjs-LICENSE.txt`): the *legacy* build,
  polyfilled for WebKit down to Safari 18 (the modern build assumes the
  newest engines). Loaded only when a PDF is opened for comments.
  `jbig2.wasm` (CCITT and JBIG2) and `openjpeg.wasm` (JPEG 2000) are the
  image decoders pdf.js 6 no longer bundles; their notices are in
  `jbig2-LICENSE.txt` and `openjpeg-LICENSE.txt`. npm tarball integrity:
  `sha512-vg8Pw1x+AFKy4AMDvhuWl5cOYV8d698UoEANoFFhc79hqXDnZQqnOXoxw3HG907WHOg1JYOvLhP756boddFxpA==`.
- **xterm.js 5.5.0** and **@xterm/addon-fit 0.10.0** (MIT).
- **KaTeX 0.16.11** (MIT) with its woff2 fonts.
- **Instrument Sans 5.3.0** (variable weight, Latin and Latin Extended) and **IBM Plex Mono 5.3.0**
  (400/500/600, Latin), SIL Open Font License 1.1 (`instrument-sans-LICENSE.txt`,
  `ibm-plex-mono-LICENSE.txt`): the interface and code faces, from the Fontsource npm packages
  (`@fontsource-variable/instrument-sans`, `@fontsource/ibm-plex-mono`), files renamed; added 2026-11-27.
- **Source Serif 4 5.3.1** (variable weight 200–900 and optical size 8–60, roman and italic, Latin) and
  **Public Sans 5.3.0** (variable weight 100–900, Latin), SIL Open Font License 1.1
  (`source-serif-4-LICENSE.txt`, `public-sans-LICENSE.txt`): the reading serif and the interface sans
  for the editor's-desk redesign, from the Fontsource npm packages (`@fontsource-variable/source-serif-4`,
  `@fontsource-variable/public-sans`), files renamed; added 2026-11-27. Fontsource's `opsz` and
  `standard` Source Serif files are byte-identical (both carry wght and opsz); the `opsz` ones are used.

| File | Version | Source | sha256 | Upstream |
|------|---------|--------|--------|----------|
| `instrument-sans-latin-wght.woff2` | @fontsource-variable/instrument-sans 5.3.0 | npm tarball → `files/instrument-sans-latin-wght-normal.woff2` | 2ee17598a98d8a59e4df8152d015bec9ab8e4d5672cc0ab42bef806b568e3971 | matches |
| `instrument-sans-latin-ext-wght.woff2` | @fontsource-variable/instrument-sans 5.3.0 | npm tarball → `files/instrument-sans-latin-ext-wght-normal.woff2` | c4fcfea41f2c1cfeea9211fa43679845454a1d0e0d7e95e069c7e73c4ae302d2 | matches |
| `instrument-sans-LICENSE.txt` | @fontsource-variable/instrument-sans 5.3.0 | npm tarball → `LICENSE` | c27a3c53c3beed7f5c26853afa15991478ff7145d3754a36b0382f84e10c0d03 | matches |
| `ibm-plex-mono-latin-400.woff2` | @fontsource/ibm-plex-mono 5.3.0 | npm tarball → `files/ibm-plex-mono-latin-400-normal.woff2` | 08949f728dc52d528e69b1667d15c89a5686a4ee9a296ff90983985f99c380f7 | matches |
| `ibm-plex-mono-latin-500.woff2` | @fontsource/ibm-plex-mono 5.3.0 | npm tarball → `files/ibm-plex-mono-latin-500-normal.woff2` | 01d285447409c8a588692162439a038b8cbd7871309ee20267b0d2d91c6e8e22 | matches |
| `ibm-plex-mono-latin-600.woff2` | @fontsource/ibm-plex-mono 5.3.0 | npm tarball → `files/ibm-plex-mono-latin-600-normal.woff2` | 0d1f0b8d0722224e32e9f28261bdc86c79115be73444ae5eceb73976a1bcdf83 | matches |
| `ibm-plex-mono-LICENSE.txt` | @fontsource/ibm-plex-mono 5.3.0 | npm tarball → `LICENSE` | 23b0a9d0c6d3f140a0b77e483c5cfa6bba574325ef5cb189ed9f2fec4884533f | matches |
| `source-serif-4-latin-opsz.woff2` | @fontsource-variable/source-serif-4 5.3.1 | npm tarball → `files/source-serif-4-latin-opsz-normal.woff2` | f2ea9c12d2fe9bd3a9589b02ad2c0909da88f30938c91adc838c4f4098f9f9e0 | matches |
| `source-serif-4-latin-opsz-italic.woff2` | @fontsource-variable/source-serif-4 5.3.1 | npm tarball → `files/source-serif-4-latin-opsz-italic.woff2` | 96e6393209728ab93c334ae739af8a040cd2006c82e8614d6465a8084db88f89 | matches |
| `source-serif-4-LICENSE.txt` | @fontsource-variable/source-serif-4 5.3.1 | npm tarball → `LICENSE` | 18aabf190848725e2576eefb5c29ba06aac1029d02132252a7f312eac2e50cf3 | matches |
| `public-sans-latin-wght.woff2` | @fontsource-variable/public-sans 5.3.0 | npm tarball → `files/public-sans-latin-wght-normal.woff2` | 5ed4d31c988e73b258894244f209069ebe77dc7e564861954b21198b6de90d68 | matches |
| `public-sans-LICENSE.txt` | @fontsource-variable/public-sans 5.3.0 | npm tarball → `LICENSE` | 705a497c781f6463ff819abb513bb495f3fb05256f1d20321e3275813c0bafa5 | matches |
| `addon-fit.min.js` | @xterm/addon-fit 0.10.0 | https://cdn.jsdelivr.net/npm/@xterm/addon-fit@0.10.0/lib/addon-fit.min.js | a6a7bbb33569f16aa3e18d71425e34d035fc89a0b7e8cba084f8855f91aa38f1 | matches |
| `jbig2-LICENSE.txt` | pdf.js 6.5.438 | `package/wasm/LICENSE_*` of https://registry.npmjs.org/pdfjs-dist/-/pdfjs-dist-6.5.438.tgz, joined | f5cd6438ce4e99fdbc5c50bd5fe20800f95c1f5f731a2e06b57664fb5a147f25 | notices |
| `jbig2.wasm` | pdf.js 6.5.438 | https://registry.npmjs.org/pdfjs-dist/-/pdfjs-dist-6.5.438.tgz → `wasm/jbig2.wasm` | 466f45c2a61a698152fb5400c27e56ff2ceb73dcb71fde3fc366a502308eaab0 | matches |
| `katex.min.css` | KaTeX 0.16.11 | https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/katex.min.css | 406135a277e6ef5f67ebc292c4d847ef35a5a46ca9daf4b4b84bfa62538053e4 | differs |
| `katex.min.js` | KaTeX 0.16.11 | https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/katex.min.js | e6bfe5deebd4c7ccd272055bab63bd3ab2c73b907b6e6a22d352740a81381fd4 | matches |
| `KaTeX_AMS-Regular.woff2` | KaTeX 0.16.11 | https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/fonts/KaTeX_AMS-Regular.woff2 | 0cdd387c9590a1a9f9794560022dbb59654a7d86f187aa0c81495ad42d3a7308 | matches |
| `KaTeX_Caligraphic-Bold.woff2` | KaTeX 0.16.11 | https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/fonts/KaTeX_Caligraphic-Bold.woff2 | de7701e42cf1f4cf0b766c03fb27977207eee2f4fd5d76fa82188406da43ea4c | matches |
| `KaTeX_Caligraphic-Regular.woff2` | KaTeX 0.16.11 | https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/fonts/KaTeX_Caligraphic-Regular.woff2 | 5d53e70ad607c2352162dec9e0923fb54ecdafaccbf604cd8dcf7d00facb989b | matches |
| `KaTeX_Fraktur-Bold.woff2` | KaTeX 0.16.11 | https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/fonts/KaTeX_Fraktur-Bold.woff2 | 74444efd593c005e3f4573b44524704c0af0a937fe911cca9e94068d0d140d3f | matches |
| `KaTeX_Fraktur-Regular.woff2` | KaTeX 0.16.11 | https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/fonts/KaTeX_Fraktur-Regular.woff2 | 51814d270d06ff0255dba0799994fa4d8c84d11f09951d47595f4abb1f3602dc | matches |
| `KaTeX_Main-Bold.woff2` | KaTeX 0.16.11 | https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/fonts/KaTeX_Main-Bold.woff2 | 0f60d1b897938ec918c8ce073092411baf9438f6739465693ff18b0f9d20b021 | matches |
| `KaTeX_Main-BoldItalic.woff2` | KaTeX 0.16.11 | https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/fonts/KaTeX_Main-BoldItalic.woff2 | 99cd42a3c072d918f2f44984a807cf7aa16e13545fd0875fc07c6c65f99e715b | matches |
| `KaTeX_Main-Italic.woff2` | KaTeX 0.16.11 | https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/fonts/KaTeX_Main-Italic.woff2 | 97479ca6cce906abc961ecac96faa5f9ca2e61b8e7670d475826bcdee9a7c267 | matches |
| `KaTeX_Main-Regular.woff2` | KaTeX 0.16.11 | https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/fonts/KaTeX_Main-Regular.woff2 | c2342cd8b869e01752a9321dc17213fc40d4d04c79688c1d43f2cf316abd7866 | matches |
| `KaTeX_Math-BoldItalic.woff2` | KaTeX 0.16.11 | https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/fonts/KaTeX_Math-BoldItalic.woff2 | dc47344dbb6cb5b655c8460d561f4df5f501b90c804ad3c6cec65fe322351ab1 | matches |
| `KaTeX_Math-Italic.woff2` | KaTeX 0.16.11 | https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/fonts/KaTeX_Math-Italic.woff2 | 7af58c5ec8f132a2ddde9027c6d7814decce4d3b822a11192a42a20e2e973264 | matches |
| `KaTeX_SansSerif-Bold.woff2` | KaTeX 0.16.11 | https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/fonts/KaTeX_SansSerif-Bold.woff2 | e99ae51144bf1232efcc1bfe5add36262c6866b0faab24fa75740e1b98577a62 | matches |
| `KaTeX_SansSerif-Italic.woff2` | KaTeX 0.16.11 | https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/fonts/KaTeX_SansSerif-Italic.woff2 | 00b26ac825e2095056396e0553b8ac26d3f8ad158c3826e28b4c45b385c4714a | matches |
| `KaTeX_SansSerif-Regular.woff2` | KaTeX 0.16.11 | https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/fonts/KaTeX_SansSerif-Regular.woff2 | 68e8c73ef42afd3ccec58bf0fba302cce448938e7fc020a5e31f8a952eee1342 | matches |
| `KaTeX_Script-Regular.woff2` | KaTeX 0.16.11 | https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/fonts/KaTeX_Script-Regular.woff2 | 036d4e95149b69ff9bcc0cd55771efeb25ffa3947293e69acd78d5ac328c684b | matches |
| `KaTeX_Size1-Regular.woff2` | KaTeX 0.16.11 | https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/fonts/KaTeX_Size1-Regular.woff2 | 6b47c40166b6dbe21a5dfca7718413f2147fd2399be1ba605d8ad39cedf25dfe | matches |
| `KaTeX_Size2-Regular.woff2` | KaTeX 0.16.11 | https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/fonts/KaTeX_Size2-Regular.woff2 | d04c54219f9eaec6d4d4fd42dfb28785975a4794d6b2fc71e566b9cd6db842dd | matches |
| `KaTeX_Size3-Regular.woff2` | KaTeX 0.16.11 | https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/fonts/KaTeX_Size3-Regular.woff2 | 73d591271b1604960cb10bb90fee021670af7297017e0e98480b332d11f51995 | matches |
| `KaTeX_Size4-Regular.woff2` | KaTeX 0.16.11 | https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/fonts/KaTeX_Size4-Regular.woff2 | a4af7d414440a1c1790825cfb700cf9cf43b0f2c4b04f0ebc523011ad9853ec0 | matches |
| `KaTeX_Typewriter-Regular.woff2` | KaTeX 0.16.11 | https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/fonts/KaTeX_Typewriter-Regular.woff2 | 71d517d67827787cfabdf186914cc3358eda539e37931941f2b2fd4a21f68c0b | matches |
| `openjpeg-LICENSE.txt` | pdf.js 6.5.438 | `package/wasm/LICENSE_*` of https://registry.npmjs.org/pdfjs-dist/-/pdfjs-dist-6.5.438.tgz, joined | c4801734bf84206bc8c2b409bd1b3eebc1743a576d8326ca9ed54e92517806ba | notices |
| `openjpeg.wasm` | pdf.js 6.5.438 | https://registry.npmjs.org/pdfjs-dist/-/pdfjs-dist-6.5.438.tgz → `wasm/openjpeg.wasm` | 7ea4b2b04613370ad4e9c1162da750cc88b4b176eac0d0c164b3caff23fc0a46 | matches |
| `pdf.min.mjs` | pdf.js 6.5.438 | https://registry.npmjs.org/pdfjs-dist/-/pdfjs-dist-6.5.438.tgz → `legacy/build/pdf.min.mjs` | 522ad2c83bc8a0010e7f0cc60d0892b77c8d2bf2c9702dc12288311d94270f42 | matches |
| `pdf.worker.min.mjs` | pdf.js 6.5.438 | https://registry.npmjs.org/pdfjs-dist/-/pdfjs-dist-6.5.438.tgz → `legacy/build/pdf.worker.min.mjs` | b4c8353ded0d88d2e2009574a29eb4e0c3ff7e942ecdf51ef5f71566a9667f31 | matches |
| `pdfjs-LICENSE.txt` | pdf.js 6.5.438 | https://registry.npmjs.org/pdfjs-dist/-/pdfjs-dist-6.5.438.tgz → `LICENSE` | 0d542e0c8804e39aa7f37eb00da5a762149dc682d7829451287e11b938e94594 | matches |
| `pixelmatch-LICENSE.txt` | pixelmatch 8.0.0 | https://registry.npmjs.org/pixelmatch/-/pixelmatch-8.0.0.tgz → `LICENSE` | cfec0482fb785fe27e3b368a2d9e84bf7a61b275e83ec582bf288e98cd530bb0 | matches |
| `pixelmatch.mjs` | pixelmatch 8.0.0 | https://registry.npmjs.org/pixelmatch/-/pixelmatch-8.0.0.tgz → `index.js` | 5b8583627704b4e1fe4fea472c283c8ca03d10ae4c94e5e029ea3b271a998ee6 | matches |
| `xterm.min.css` | xterm.js 5.5.0 | https://cdn.jsdelivr.net/npm/@xterm/xterm@5.5.0/css/xterm.min.css | f7f724aea2bb620a6482bfb8e4bdecfae1152b0c7facef55fbda61f3b6cfedb2 | matches |
| `xterm.min.js` | xterm.js 5.5.0 | https://cdn.jsdelivr.net/npm/@xterm/xterm@5.5.0/lib/xterm.min.js | 4196e242ef1cf4c2adead8d97f4a772a69576076f70b095e004b4abbb049e7bf | matches |
