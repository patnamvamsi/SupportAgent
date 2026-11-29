# 0025. The admin UI stays server-rendered and adds a vendored 3D explorer

- **Status:** accepted (2026-11-29)
- **Date:** 2026-11-29
- **Code PR:** #206 (the Evidence Room), #207 (operating mode in the rail), #208 (kind icons), #209 (explorer filters)
- **Spec sections changed:** ARCHITECTURE.md §16 (API row), tech-spec 02 §3 (admin UI pages and rules), BACKLOG BL-026

## Context

ARCH §16 planned a "FastAPI + HTMX admin (… graph view, no SPA)", and tech-spec 02 §3 allowed "no JavaScript beyond HTMX". HTMX was never loaded (BL-026), so the UI shipped as plain forms and a flat SVG graph.

The maintainer asked for a UI that a newcomer can use to understand the supported system and triage it without reading the docs first (PRODUCT.md, 2026-11-28):

- an interactive knowledge graph with a 3D presentation of the key elements;
- drilling into a node to reveal its neighbours and details;
- showing how the agent made each decision;
- easy log drill-down.

Two constraints stay:

- **Free and open-source dependencies only**, and nothing paid.
- **Offline under the strict CSP.** The CSP is `script-src 'self'; style-src 'self'`, with no CDN and no inline script or style.

## Decision

1. **Server-rendered pages stay.** Jinja renders every page. Forms post to self with a CSRF token, and the approve form still submits the hash of the payload it shows. JavaScript enhances pages and never carries a decision, an approval or an outcome. There is no SPA framework and no client-side router.
2. **Same-origin JavaScript, vendored.** Scripts and fonts are packaged under `entrypoints/api/static/` and served by exact path from `/static/` (any other path is a 404):
   - three.js r147 (the UMD build) and its OrbitControls, MIT licence, licence file shipped beside them;
   - Public Sans as a variable woff2, OFL licence, licence file shipped beside it;
   - two scripts of our own:
     - `graph3d.js`, the system explorer;
     - `ui.js`, the J/K queue and the replay controls.

   The CSP does not change. JavaScript sets dynamic styles through the CSSOM, never through inline `style` attributes.
3. **The explorer reads one JSON endpoint.** `GET /ui/system/graph.json` needs a session and the view permission (401 or 403 otherwise). It returns the same facts the System page already shows: nodes, edges, and each open case's component, severity and RCA exhibit counts. It returns no other data. Every string is set with `textContent`.
4. **The 3D view is an enhancement.** Without WebGL, or if the graph does not load, the page says so and the component list and the flat SVG graph below it still work.
5. **What the explorer shows:**
   - **Kind icons.** Each node is a 3D icon of its kind: a server rack for a service, a screen for a UI, a gear for a job, stacked discs for data, a sheet for a table, a pipe for a topic, a container for a runtime, a cloud for an external.
   - **Proposed facts.** These are drawn as wireframe nodes and dashed edges.
   - **Open cases.** These are marked with a red ring. The agent's single hop from the alert to the case's component is violet. It never adds an edge the graph doesn't have.
   - **Filtering.** The view can be narrowed by kind, status, open cases, relation and technology, from the legend or the Filters panel. Filters are kept in the URL.
6. **The case page tells the decision as a story.** It shows triage's gates in ARCH §4 order, the chain of custody (alert, triage, RCA exhibits, claims with their citations, proposals, comms, sends) and the trace replay. These are read from the decision, the artifacts and the events already stored. Nothing new is recorded.

## Consequences

- Better: a newcomer can learn the system's shape and the agent's reasoning from the UI. Every claim on screen still links to the evidence that backs it.
- Worse:
  - the image carries about 0.7 MB of vendored script and font;
  - three.js is pinned at r147, the last release with the UMD examples build, and moving past it means switching to ES modules;
  - the 3D view needs WebGL.
- Tests:
  - `tests/unit/test_ui_explorer.py` covers the graph endpoint and its permission, the static allowlist, the absence of inline script and style, the gates and timeline, the open-case paths, the rail's operating mode and the legend and filter controls;
  - the existing UI tests cover the server-rendered forms.
- Watch: the size of `graph.json` on a large system. It sends every live fact in one response.
- Design records: PRODUCT.md (who the UI serves) and DESIGN.md (the Evidence Room tokens and components).
