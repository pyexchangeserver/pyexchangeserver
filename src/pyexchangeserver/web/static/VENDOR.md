# Browser assets

Webmail serves these scripts and icons from the same host as the page. A browser can load
them without connecting to a public CDN.

The files came from the npm registry on 2026-10-18. Each archive matched the registry's
`sha512` integrity value before extraction. We removed the trailing `//# sourceMappingURL=`
from Squire and DOMPurify because their maps aren't shipped. Everything else is unchanged.

| File (`vendor/`) | Package | Version | Licence | Source in the package | SHA-256 of the file here |
|---|---|---|---|---|---|
| `htmx-2.0.11.min.js` | `htmx.org` | 2.0.11 | 0BSD | `dist/htmx.min.js` | `d6fdc75f204e6bdefa99b69bf1e6d4ac69b8a364f77929f45c13476b4000f717` |
| `htmx-ext-sse-2.2.4.js` | `htmx-ext-sse` | 2.2.4 | 0BSD | `dist/sse.js` | `3b5992a541619babefc4c169505af474df5c3039da51e59b96ccf9241ecd61d2` |
| `squire-2.4.9.js` | `squire-rte` | 2.4.9 | MIT | `dist/squire.js` (sets `window.Squire`) | `24158c57b577a144c11b3f1b13a052cf256c6b637de7546947dd8ce670b7268c` |
| `purify-3.4.17.min.js` | `dompurify` | 3.4.17 | MPL-2.0 OR Apache-2.0 | `dist/purify.min.js` (Squire uses it when present) | `1bb973289c6a99e511f9209b4159384a6020ead799eca059f065cf213b28e1f3` |
| `lucide-sprite-1.59.0.svg` | `lucide-static` | 1.59.0 | ISC | `sprite.svg` (1,891 `<symbol id="…">`, ~93 KB gzipped) | `d79e25ade46c9b35b38ac0557a84215363a8120ad7cd231feacb24f8a4f7211d` |

## Updating a file

Review the packages yearly. Download the new archive from npm, verify its integrity,
then replace the file and check the [licence texts](vendor/licenses/). Update the version,
path and SHA-256 in this table. The tests compare each file in `vendor/` with the recorded
hash. Also check the [project inventory](../../../../THIRD_PARTY.md).
