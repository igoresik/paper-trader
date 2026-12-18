// Errors the window itself caught go to the engine, which drops them unless error reports are switched on.

function send(name: string, message: string, source: string, line: number, column: number) {
  fetch("/report-error", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ name: name.slice(0, 60), message: message.slice(0, 200), source: source.slice(0, 200), line, column }),
  }).catch(() => {});
}

export function watchErrors() {
  window.addEventListener("error", (e) => send(e.error?.name ?? "Error", e.message ?? "", e.filename ?? "", e.lineno ?? 0, e.colno ?? 0));
  window.addEventListener("unhandledrejection", (e) => {
    const reason = e.reason;
    send(reason?.name ?? "UnhandledRejection", String(reason?.message ?? ""), "", 0, 0);
  });
}
