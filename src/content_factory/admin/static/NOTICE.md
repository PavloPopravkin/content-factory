# Third-party files in this directory

- `htmx.min.js`: htmx 2.0.4, Zero-Clause BSD (https://github.com/bigskysoftware/htmx). Vendored so the pages load nothing
  from a CDN inside the Postiz iframe (the page CSP allows only our own origin).
- `icons.svg`: a sprite of selected icons from Phosphor Icons 2.1.1 (`@phosphor-icons/core`, regular weight), MIT License,
  Copyright (c) 2020-present Phosphor Icons (https://github.com/phosphor-icons/core). Used as `<use href="/cf/static/icons.svg#ph-NAME">`.
