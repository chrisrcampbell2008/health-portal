// Runs the portal's Python code in a background thread of the page, so the screen never freezes.
var PYODIDE = "https://cdn.jsdelivr.net/pyodide/v0.26.4/full/";
importScripts(PYODIDE + "pyodide.js");
var py = null, boot = null, queue = Promise.resolve();
var FILES = ["ai.py", "analysis.py", "export.py", "server.py", "store.py", "boot.py"];
function syncfs(populate) { return new Promise(function (res, rej) { py.FS.syncfs(populate, function (e) { e ? rej(e) : res(); }); }); }
async function init(extraEnv) {
  py = await loadPyodide({ indexURL: PYODIDE });
  await py.loadPackage("sqlite3");
  py.FS.mkdirTree("/data");
  py.FS.mount(py.FS.filesystems.IDBFS, {}, "/data");
  await syncfs(true);
  py.FS.mkdirTree("/app");
  for (var f of FILES) {
    var r = await fetch("py/" + f, { cache: "no-cache" });
    if (!r.ok) throw new Error("Could not load " + f);
    py.FS.writeFile("/app/" + f, await r.text());
  }
  if (extraEnv) py.runPython("import os\nos.environ.update(" + JSON.stringify(extraEnv) + ")");
  py.runPython("import sys\nsys.path.insert(0, \"/app\")");
  boot = py.pyimport("boot");
  py.runPython("import server\nserver.get_store()");
}
async function run(m) {
  var bodyPath = "";
  if (m.body && m.body.byteLength) { bodyPath = "/tmp/req" + m.id + ".bin"; py.FS.writeFile(bodyPath, new Uint8Array(m.body)); }
  var out = JSON.parse(boot.handle(m.method, m.path, JSON.stringify(m.headers || {}), bodyPath));
  var data = py.FS.readFile("/tmp/resp.bin");
  if (m.method !== "GET") await syncfs(false); // saved to the phone's storage before the page is told it worked
  return { status: out.status, headers: out.headers, body: data.buffer.slice(data.byteOffset, data.byteOffset + data.byteLength) };
}
onmessage = function (e) {
  var m = e.data;
  if (m.type === "init") {
    init(m.env).then(function () { postMessage({ type: "ready" }); }, function (err) { postMessage({ type: "failed", error: String(err && err.message || err) }); });
    return;
  }
  queue = queue.then(function () {
    return run(m).then(function (r) { postMessage({ type: "reply", id: m.id, status: r.status, headers: r.headers, body: r.body }, [r.body]); },
      function (err) { postMessage({ type: "reply", id: m.id, status: 500, headers: { "content-type": "application/json" }, body: new TextEncoder().encode(JSON.stringify({ error: "Something went wrong inside the app: " + (err && err.message || err) })).buffer }); });
  });
};
