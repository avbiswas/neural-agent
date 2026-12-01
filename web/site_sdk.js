// window.site: what a page can do with the harness. Added to every HTML page
// the sites server serves; a page with its own server can load /_site.js itself.
//
//   await site.save("answers", {...})     keep an entry (sites-data/<site>/answers.jsonl)
//   await site.load("answers")            every entry so far: [{at, data}, ...]
//   await site.get("board")               one shared JSON document (sites-data/<site>/board.json)
//   await site.set("board", {...})        replace it (the agent can write it too)
//   await site.notify("Form submitted", {...})   wake the agent with a message
(() => {
  const name = location.pathname.split("/")[1];
  const call = async (path, body) => {
    const response = await fetch(`/${name}/${path}`, body === undefined ? {} : {
      method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body),
    });
    if (!response.ok) throw new Error(`${path}: ${response.status} ${response.statusText}`);
    return response.json();
  };
  window.site = {
    name,
    save: (key, data) => call(`_data/${key}`, data ?? null),
    load: (key) => call(`_data/${key}`),
    get: (key) => call(`_state/${key}`),
    set: (key, value) => call(`_state/${key}`, value ?? null),
    notify: (message, data) => call("_notify", {message, data}),
  };
})();
