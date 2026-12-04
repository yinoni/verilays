// The look-back core in the browser's Python (Pyodide). Shared by the page and the engine test (Node).
// Files are written to Python's in-memory disk; nothing is sent anywhere.

export const PYODIDE_VERSION = "314.0.8";
export const PYODIDE_URL = `https://cdn.jsdelivr.net/pyodide/v${PYODIDE_VERSION}/full/`;

const toJs = (proxy) => {
  const value = proxy.toJs({ dict_converter: Object.fromEntries });
  proxy.destroy();
  return value;
};

export class Engine {
  // py: a loaded Pyodide. readFile(name): the bytes of engine/lookback/<name> (fetch in a page, fs in Node).
  static async start(py, manifest, readFile) {
    await py.loadPackage(["pyyaml", "tzdata"], { messageCallback: () => {} });
    py.FS.mkdirTree("/engine/lookback");
    for (const name of manifest.python) {
      py.FS.writeFile(`/engine/lookback/${name}`, await readFile(name));
    }
    py.runPython("import sys\nsys.path.insert(0, '/engine')\nimport lookback.page");
    return new Engine(py);
  }

  constructor(py) {
    this.py = py;
    this.page = py.pyimport("lookback.page");
    this.excel = false;
  }

  // Keeps the file's name, so the reader can tell a .csv from a .json or an .ics.
  async put(slot, name, bytes) {
    const safe = name.replace(/[^A-Za-z0-9._-]/g, "_") || "file";
    const dir = `/work/${slot}`;
    if (this.py.FS.analyzePath(dir).exists) {
      for (const old of this.py.FS.readdir(dir)) if (old !== "." && old !== "..") this.py.FS.unlink(`${dir}/${old}`);
    }
    this.py.FS.mkdirTree(dir);
    if (/\.xls[xm]$/i.test(safe) && !this.excel) {
      // Excel needs openpyxl, fetched from the Python package index the first time: code, not your file.
      await this.py.loadPackage("micropip", { messageCallback: () => {} });
      await this.py.pyimport("micropip").install("openpyxl");
      this.excel = true;
    }
    this.py.FS.writeFile(`${dir}/${safe}`, bytes);
    return `${dir}/${safe}`;
  }

  propose(actionsPath, recordsPath) {
    return this.#call(() => this.page.propose(actionsPath, recordsPath));
  }

  check(actionsPath, recordsPath, tools, checkedAt) {
    const toolsPy = this.py.toPy(tools);
    try {
      return this.#call(() => {
        if (!checkedAt) return this.page.check(actionsPath, recordsPath, toolsPy);
        const when = this.py.runPython(
          `import datetime\ndatetime.datetime.fromisoformat(${JSON.stringify(checkedAt)})`);
        return this.page.check(actionsPath, recordsPath, toolsPy, when);
      });
    } finally {
      toolsPy.destroy();
    }
  }

  // An error inside Python is shown in words, not as a crashed page.
  #call(run) {
    try {
      return toJs(run());
    } catch (error) {
      const last = String(error.message || error).trim().split("\n").pop();
      return { ok: false, error: `couldn't read the files (${last})` };
    }
  }
}
