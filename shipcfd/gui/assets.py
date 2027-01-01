# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""The service and offline demo share exactly the same interface assets."""

from __future__ import annotations

import base64
import html
import json
from pathlib import Path

from shipcfd import NATIVE_BUILD
from shipcfd import methods as calculation_methods
from shipcfd.scope import FULL_NAME, NAME, SCOPE, SCOPE_ON_EVIDENCE_PAGE

STATIC = Path(__file__).parent / "static"
# The licence, shown in full in the interface's footer from the one file the package carries
LICENCE = STATIC.parents[2] / "LICENSE"


def fragment(*, demo: bool, nonce: str = "", methods: tuple[str, ...] = calculation_methods.METHODS) -> str:
    """``methods`` are the calculation methods the page offers. With one method the page has no Method page."""
    if NATIVE_BUILD:
        if demo:
            raise ValueError("The offline demonstration is separate from the installed application")
        pages = (STATIC / "interface.html").read_text(encoding="utf-8")
        return pages.replace(' nonce="HULLCFD_BUILT_NONCE"', f' nonce="{html.escape(nonce, quote=True)}"' if nonce else "")
    attr = f' nonce="{nonce}"' if nonce else ""
    # The browser upload must match the exact shipped bytes used for the
    # symmetric-example identity check, including any line endings.
    example = json.dumps((STATIC / "wigley-example.obj").read_bytes().decode("utf-8"))
    return (
        f"<style{attr}>\n{(STATIC / 'style.css').read_text()}\n</style>\n"
        # before the page, so that a theme chosen earlier applies before it is drawn
        + f"<script{attr}>\n{(STATIC / 'frame.js').read_text()}\n</script>\n"
        + (STATIC / "page.html").read_text().replace(
            "<!-- OPENNAOE_LOGO -->", (STATIC / "opennaoe-logo.svg").read_text()
        ).replace(
            # the one scope statement, from shipcfd/scope.py
            "<!-- OPENNAOE_SCOPE -->", html.escape(SCOPE, quote=False)
        ).replace(
            "<!-- OPENNAOE_LICENCE -->",
            html.escape(LICENCE.read_text(encoding="utf-8"), quote=False),
        )
        + f"\n<script{attr}>window.shipcfdExample = {example};\n"
        + f"window.shipcfdScope = {json.dumps(SCOPE)};\n"
        + f"window.shipcfdScopeOnEvidencePage = {json.dumps(SCOPE_ON_EVIDENCE_PAGE)};\n"
        + f"window.shipcfdToolName = {json.dumps(FULL_NAME)};\n"
        + f"window.shipcfdMethods = {json.dumps(list(methods))};</script>\n"
        + f"<script{attr}>\n{(STATIC / 'knowledge.js').read_text()}\n</script>\n"
        + f"<script{attr}>\n{(STATIC / 'cases.js').read_text()}\n</script>\n"
        + (f"<script{attr}>\n{(STATIC / 'method-guide.js').read_text()}\n</script>\n" if len(methods) > 1 else "")
        + (f"<script{attr}>\n{(STATIC / 'quick-results.js').read_text()}\n</script>\n" if calculation_methods.QUICK_ESTIMATE in methods else "")
        + f"<script{attr}>\n{(STATIC / 'methods.js').read_text()}\n</script>\n"
        + f"<script{attr}>\n{(STATIC / 'plot.js').read_text()}\n</script>\n"
        + f"<script{attr}>\n{(STATIC / 'results.js').read_text()}\n</script>\n"
        + f"<script{attr}>\n{(STATIC / 'view3d.js').read_text()}\n</script>\n"
        + f"<script{attr}>\n{(STATIC / 'animation.js').read_text()}\n</script>\n"
        + f"<script{attr}>\n{(STATIC / 'view-panel.js').read_text()}\n</script>\n"
        + f"<script{attr}>\n{(STATIC / 'app.js').read_text()}\n</script>\n"
        + f"<script{attr}>\n"
        + (STATIC / ("demo.js" if demo else "local.js")).read_text()
        + "\n</script>\n"
    )


def document(*, demo: bool, nonce: str = "", methods: tuple[str, ...] = calculation_methods.METHODS) -> str:
    # Some file viewers block inline scripts. Keep instructions visible until the app has
    # actually opened, including when scripts are present but cannot finish starting.
    preview_help = ""
    if demo:
        preview_help = (
            '<style>#shipcfd-app:not([data-started]){visibility:hidden}'
            '#shipcfd-app[data-started] ~ #preview-help{display:none}'
            '#preview-help{position:absolute;inset:0;padding:6vh 6vw;font:16px/1.55 system-ui;'
            'color:#182b40;background:white}#preview-help p{max-width:42em}</style>'
            '<section id="preview-help" role="status"><h1>Hull Resistance CFD</h1>'
            '<p>If the controls do not appear, download this HTML file and open it in Edge, '
            'Chrome or Firefox. Extract the file first if you downloaded a ZIP.</p>'
            '<p>The interactive preview needs JavaScript. It runs offline without installing OpenFOAM.</p>'
            '</section>'
        )
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        # The app window's taskbar icon; the page's CSP allows data: images.
        '<link rel="icon" type="image/png" sizes="64x64" href="data:image/png;base64,'
        + base64.b64encode((STATIC / "hullcfd-favicon.png").read_bytes()).decode("ascii")
        + '">'
        f"<title>OpenNAOE · {html.escape(NAME)}</title></head><body class=\"shipcfd-document\">"
        + fragment(demo=demo, nonce=nonce, methods=methods)
        + preview_help
        + "</body></html>\n"
    )
