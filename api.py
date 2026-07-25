"""The product-facing edge of the layer. Stdlib only.

    python3 seed.py && python3 api.py     ->  http://localhost:8765

Three endpoints, which is all a semantic layer needs to expose:

    GET  /metadata   what can be asked (drives UIs and agents alike)
    POST /query      {metrics, group_by, filters, limit} -> rows + the SQL used
    GET  /           a two-control dashboard built entirely from /metadata

Tenant identity arrives in the `X-Tenant-Id` header, standing in for whatever
your auth middleware provides. It is never read from the request body — that
distinction is the whole security model.
"""

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from minisem import Layer, Model, Query, SemanticError, connect

HERE = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get("PORT", 8765))

PAGE = """<!doctype html>
<meta charset="utf-8"><title>minisem</title>
<style>
 body{font:15px/1.6 system-ui,sans-serif;margin:3rem auto;max-width:860px;padding:0 1rem;color:#1a1a1a}
 h1{font-size:20px;font-weight:500;margin:0 0 .25rem} p.sub{color:#666;margin:0 0 2rem}
 label{font-size:13px;color:#666;margin-right:.4rem} select{font:inherit;padding:.3rem;margin-right:1.25rem}
 table{border-collapse:collapse;width:100%;margin-top:1.5rem;font-variant-numeric:tabular-nums}
 th,td{text-align:left;padding:.45rem .6rem;border-bottom:1px solid #eee;font-size:14px}
 th{font-weight:500;color:#666;font-size:12px;text-transform:uppercase;letter-spacing:.04em}
 td:not(:first-child),th:not(:first-child){text-align:right}
 pre{background:#f6f6f4;padding:1rem;border-radius:6px;font-size:12.5px;overflow-x:auto;margin-top:2rem}
 .err{background:#fdf0ef;border-left:3px solid #d85a30;padding:.9rem 1rem;font-size:14px;margin-top:1.5rem}
</style>
<h1>minisem</h1>
<p class="sub">Every control on this page was generated from <code>/metadata</code>.</p>
<div>
  <label>Metric</label><select id="metric"></select>
  <label>Group by</label><select id="dim"></select>
  <label>Tenant</label><select id="tenant"><option>1</option><option>2</option></select>
</div>
<div id="out"></div>
<script>
let meta;
const $ = id => document.getElementById(id);
async function boot(){
  meta = await (await fetch('/metadata')).json();
  $('metric').innerHTML = meta.metrics.map(m =>
    `<option value="${m.name}" title="${m.description}">${m.name}</option>`).join('');
  const opts = ['<option value="">(total)</option>'];
  for (const d of meta.dimensions) {
    if (d.granularities) for (const g of d.granularities) opts.push(`<option>${d.ref}.${g}</option>`);
    else opts.push(`<option>${d.ref}</option>`);
  }
  $('dim').innerHTML = opts.join('');
  $('dim').value = 'customers.region';
  for (const el of ['metric','dim','tenant']) $(el).onchange = run;
  run();
}
async function run(){
  const dim = $('dim').value;
  const body = {metrics: [$('metric').value], group_by: dim ? [dim] : [], limit: 50};
  const res = await fetch('/query', {method:'POST',
    headers:{'content-type':'application/json','x-tenant-id':$('tenant').value},
    body: JSON.stringify(body)});
  const data = await res.json();
  if (!res.ok) { $('out').innerHTML = `<div class="err"><b>${data.error}</b><br>${data.message}</div>`; return; }
  const cols = data.rows.length ? Object.keys(data.rows[0]) : [];
  const fmt = v => typeof v === 'number' ? v.toLocaleString(undefined,{maximumFractionDigits:2}) : v;
  $('out').innerHTML =
    `<table><thead><tr>${cols.map(c=>`<th>${c}</th>`).join('')}</tr></thead><tbody>` +
    data.rows.map(r=>`<tr>${cols.map(c=>`<td>${fmt(r[c])}</td>`).join('')}</tr>`).join('') +
    `</tbody></table>` +
    (data.notes.length ? `<div class="err" style="background:#f7f4ec;border-color:#BA7517">${data.notes.join('<br>')}</div>` : '') +
    `<pre>${data.sql}</pre>`;
}
boot();
</script>
"""


class Handler(BaseHTTPRequestHandler):
    layer: Layer

    def _send(self, code, payload, ctype="application/json"):
        body = payload if isinstance(payload, bytes) else json.dumps(payload, indent=2).encode()
        self.send_response(code)
        self.send_header("content-type", ctype)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/":
            return self._send(200, PAGE.encode(), "text/html; charset=utf-8")
        if self.path == "/metadata":
            return self._send(200, self.layer.metadata())
        self._send(404, {"error": "not_found"})

    def do_POST(self):
        if self.path != "/query":
            return self._send(404, {"error": "not_found"})
        length = int(self.headers.get("content-length", 0))
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError as exc:
            return self._send(400, {"error": "bad_json", "message": str(exc)})

        # Identity comes from the transport, not the payload.
        tenant = self.headers.get("x-tenant-id")
        context = {"tenant_id": int(tenant)} if tenant else {}

        try:
            result = self.layer.query(Query.from_dict(payload), context)
        except SemanticError as exc:
            return self._send(422, {"error": "semantic_error", "message": str(exc)})
        except (KeyError, TypeError, ValueError) as exc:
            return self._send(400, {"error": "bad_request", "message": str(exc)})
        self._send(200, result)

    def log_message(self, fmt, *args):
        pass


def main() -> None:
    model = Model.load(os.path.join(HERE, "model.yml"))
    Handler.layer = Layer(model, connect(os.path.join(HERE, "retail.db")))
    print(f"minisem on http://localhost:{PORT}  (ctrl-c to stop)")
    ThreadingHTTPServer(("", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
