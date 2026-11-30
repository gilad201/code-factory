# static/

## idiomorph.min.js

Vendored, unedited.

- Package: `idiomorph`, version 0.7.3 (`dist/idiomorph.min.js`)
- Tarball: https://registry.npmjs.org/idiomorph/-/idiomorph-0.7.3.tgz
- npm `dist.integrity` of the tarball: `sha512-YI/L1QQkBRDtiaGZN+/KolIkNoZuIsCgus1ciueosiqdyWz/weeP+ghFgDQpk2vzA3BkX6/M/kY5SCM03LBDkA==`
- sha256 of the file (the same value as `dashboard.IDIOMORPH_SHA256`): `8a7733fadfa0d3dae533fd80483c640885221c93458c1711c940797508f46662`

`dashboard.py` inlines it into every dashboard page, and the page's CSP allows it by that hash. It is never edited
by hand. To upgrade, replace the file and update `IDIOMORPH_VERSION` and `IDIOMORPH_SHA256` in `dashboard.py`
together (`test_the_vendored_idiomorph_is_the_pinned_file` checks them against this file).

### Licence

idiomorph is Zero-Clause BSD (0BSD), Big Sky Software; the text of `package/LICENSE` in the tarball:

```
Zero-Clause BSD
=============

Permission to use, copy, modify, and/or distribute this software for
any purpose with or without fee is hereby granted.

THE SOFTWARE IS PROVIDED “AS IS” AND THE AUTHOR DISCLAIMS ALL
WARRANTIES WITH REGARD TO THIS SOFTWARE INCLUDING ALL IMPLIED WARRANTIES
OF MERCHANTABILITY AND FITNESS. IN NO EVENT SHALL THE AUTHOR BE LIABLE
FOR ANY SPECIAL, DIRECT, INDIRECT, OR CONSEQUENTIAL DAMAGES OR ANY
DAMAGES WHATSOEVER RESULTING FROM LOSS OF USE, DATA OR PROFITS, WHETHER IN
AN ACTION OF CONTRACT, NEGLIGENCE OR OTHER TORTIOUS ACTION, ARISING OUT
OF OR IN CONNECTION WITH THE USE OR PERFORMANCE OF THIS SOFTWARE.
```
